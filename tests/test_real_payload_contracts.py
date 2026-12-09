"""Contract tests replaying sanitized real-shape provider payloads through EventEdge parsers.

Mocks ONLY the HTTP transport boundary (``httpx_request``) with live sockets
denied so every test exercises the real parser, validation, normalization,
freshness, and strategy-boundary logic offline.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock
import zipfile
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tests.fixtures.real_payloads.replay import (
    MARKET_TAPE_DIR,
    RealWireReplay,
)
from tradingagents.strategies import http_client, llm_utils
from tradingagents.strategies.config import CohortConfig, GenerationConfig
from tradingagents.strategies.data_sources import (
    cftc_source,
    drought_monitor_source,
    enrichment_source,
    finnhub_source,
    finra_query,
    fred_source,
    noaa_yearly_source,
    prediction_markets,
    request_policy,
    sec_issuer_crosswalk,
    usaspending_source,
    usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.models import CorporateAction
from tradingagents.strategies.execution.price_source import (
    AlpacaSIPPriceSource,
    YahooActionsBenchmarksSource,
)
from tradingagents.strategies.experiments import _common
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "real_payloads"
MAX_FIXTURE_BYTES = 50 * 1024
MAX_MARKET_TAPE_BYTES = 250 * 1024
CI_MAX_TRACKED_BYTES = 500 * 1024
_REAL_PROVIDER_LIMITS = dict(request_policy.PROVIDER_LIMITS)
_ET = ZoneInfo("America/New_York")
_SECRET_PATTERNS: dict[str, re.Pattern[bytes]] = {
    "google_api_key": re.compile(rb"AIza[0-9A-Za-z_-]{10,}"),
    "alpaca_pk": re.compile(rb"\bPK[A-Z0-9]{16,}\b"),
    "apca_header": re.compile(rb"APCA-API-(?:KEY-ID|SECRET-KEY)"),
    "token_qs": re.compile(rb"[?&]token=[A-Za-z0-9._-]{4,}"),
    "api_key_qs": re.compile(rb"[?&]api_key=[A-Za-z0-9._-]{4,}"),
    "opt_data": re.compile(rb"/opt/data"),
    "home_hermes": re.compile(rb"/home/hermes"),
    "email": re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "discord_snowflake": re.compile(rb"\b[0-9]{17,20}\b"),
}


def _load_json(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _load_bytes(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()


def _zip_csv_bytes(member_name: str, csv_bytes: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, csv_bytes)
    return buf.getvalue()


@pytest.fixture
def real_policy() -> None:
    """Marker fixture: retain real ``request_policy.PROVIDER_LIMITS`` (virtual sleep via RealWireReplay)."""
    return None


@pytest.fixture(autouse=True)
def _offline_isolation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Block live sockets; disable sleeps only for legacy non-RealWireReplay unit tests."""
    deny_live_sockets(monkeypatch)
    if "real_policy" not in request.fixturenames:
        monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
        monkeypatch.setattr("time.sleep", lambda _: None)


def _install_httpx_mock(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[..., httpx.Response],
) -> list[tuple[str, str, dict[str, Any]]]:
    """Patch all ``httpx_request`` binding sites to replay offline fixtures."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _wrapped(method: str, url: str, **kwargs: Any) -> httpx.Response:
        calls.append((method.upper(), url, kwargs))
        return handler(method.upper(), url, **kwargs)

    monkeypatch.setattr(http_client, "httpx_request", _wrapped)
    monkeypatch.setattr(finra_query, "httpx_request", _wrapped)
    monkeypatch.setattr(_common, "httpx_request", _wrapped)
    monkeypatch.setattr(finnhub_source, "httpx_request", _wrapped)
    return calls


# ---------------------------------------------------------------------------
# Fixture hygiene & repository invariants
# ---------------------------------------------------------------------------


def test_real_payload_fixtures_exist_and_under_size_limit() -> None:
    assert_worktree_import(usaspending_source)
    files = sorted(p for p in FIXTURE_DIR.iterdir() if p.is_file() and not p.name.endswith(".pyc"))
    assert files, "expected real-payload fixture files"
    readme = (FIXTURE_DIR / "README.md").read_text(encoding="utf-8")
    for path in files:
        size = path.stat().st_size
        assert 0 < size < MAX_FIXTURE_BYTES, f"{path.name} size {size} exceeds {MAX_FIXTURE_BYTES}"
        assert size < CI_MAX_TRACKED_BYTES
        if path.name != "README.md":
            assert path.name in readme, f"{path.name} missing from README.md"


def test_real_payload_and_tape_manifests_sha256_and_secret_hygiene() -> None:
    """Verify SHA-256 digests, size ceilings, and zero secrets/PII/private paths in raw + decompressed fixtures."""
    for directory, max_bytes in ((FIXTURE_DIR, MAX_FIXTURE_BYTES), (MARKET_TAPE_DIR, MAX_MARKET_TAPE_BYTES)):
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        manifest_files = manifest["files"]
        assert manifest_files, f"empty manifest in {directory}"
        assert manifest["file_count"] == len(manifest_files)
        for fname, meta in manifest_files.items():
            fpath = directory / fname
            assert fpath.is_file(), f"manifest entry missing: {fpath}"
            raw = fpath.read_bytes()
            assert len(raw) == meta["bytes"], f"byte size mismatch for {fname}"
            assert 0 < len(raw) < max_bytes, f"{fname} size {len(raw)} >= {max_bytes}"
            assert len(raw) < CI_MAX_TRACKED_BYTES, f"{fname} exceeds CI 500 KiB limit"
            assert hashlib.sha256(raw).hexdigest() == meta["sha256"], f"sha256 mismatch for {fname}"
            assert meta.get("observed_at"), f"missing observed_at for {fname}"
            assert meta.get("provider"), f"missing provider for {fname}"

        for path in sorted(p for p in directory.iterdir() if p.is_file() and not p.name.endswith((".pyc", ".py"))):
            assert "gen011" not in path.name.lower(), "VPS SQLite dumps must never be committed"
            raw_bytes = path.read_bytes()
            assert len(raw_bytes) < CI_MAX_TRACKED_BYTES
            blobs = [("raw", raw_bytes)]
            if path.name.endswith(".gz"):
                blobs.append(("decompressed", gzip.decompress(raw_bytes)))
            for kind, blob in blobs:
                for label, pattern in _SECRET_PATTERNS.items():
                    hit = pattern.search(blob)
                    assert hit is None, f"secret/PII match ({label}) in {path.name} [{kind}]: {hit.group(0)!r}"


# ---------------------------------------------------------------------------
# 1. USASpending
# ---------------------------------------------------------------------------


def _install_usaspending_mixed_mock(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    """Install offline HTTP mock for the mixed USASpending search + detail fixtures."""
    search_payload = _load_json("usaspending_search_mixed.json")
    detail_payload = _load_json("usaspending_award_detail_unverified.json")

    def _handle(method: str, url: str, **_kwargs: Any) -> httpx.Response:
        if method == "POST" and url.endswith("/search/spending_by_award/"):
            return httpx.Response(200, json=search_payload)
        if method == "GET" and "/awards/CONT_AWD_70B01C27F00000215_7014_-NONE-_-NONE-/" in url:
            return httpx.Response(200, json=detail_payload)
        raise AssertionError(f"unexpected USASpending HTTP call: {method} {url}")

    calls = _install_httpx_mock(monkeypatch, _handle)
    monkeypatch.setattr(usaspending_source, "current_session_date", lambda: "2026-11-30")
    return calls


def _run_usaspending_mixed_daily_screen(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    analysis_budget: int | None = None,
) -> tuple[list[dict[str, Any]], Any]:
    """Replay mixed USASpending fixtures through acquisition and DailyRunner._screen_for_horizon."""
    _install_usaspending_mixed_mock(monkeypatch)
    src = usaspending_source.USASpendingSource()
    acq = DataAcquisitionService(
        {},
        registry=SimpleNamespace(get=lambda name: src if name == "usaspending" else None),
    )
    usa_payload = acq.fetch_usaspending_data("2026-11-30")
    assert "error" not in usa_payload

    strategy = GovtContractsStrategy()
    if analysis_budget is not None:
        base_get_default_params = strategy.get_default_params
        monkeypatch.setattr(
            strategy,
            "get_default_params",
            lambda horizon="3m": {**base_get_default_params(horizon=horizon), "analysis_budget": analysis_budget},
        )

    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    cfg = GenerationConfig(enabled_strategies=("govt_contracts",))
    with DailyRunner(
        [cohort],
        cfg,
        generation_id="gen_contract",
        generation_commit="a" * 40,
        state_dir=tmp_path / "state",
        price_source=MagicMock(),
        data_acquisition=acq,
        strategies=[strategy],
    ) as runner:
        runner._epoch_id = "epoch_contract"
        signals, _regime, health = runner._screen_for_horizon({"usaspending": usa_payload}, "2026-11-30", "3m")
    assert len(health) == 1
    assert health[0].strategy == "govt_contracts"
    return signals, health[0]


def test_usaspending_mixed_crosswalk_private_and_unverified_parent_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _install_usaspending_mixed_mock(monkeypatch)

    src = usaspending_source.USASpendingSource()
    contracts = src.search_contracts(date_from="2026-11-01", date_to="2026-11-30")
    assert len(contracts) == 4
    # Only the unverified contractor triggers a detail GET; reviewed listed/private skip detail lookups.
    assert [m for m, _, _ in calls] == ["POST", "GET"]

    by_id = {c["award_id"]: c for c in contracts}
    assert by_id["FA868227C0011"]["issuer_attribution"]["status"] == "verified_listed_target"
    assert by_id["FA868227C0011"]["issuer_attribution"]["ticker"] == "LMT"
    assert by_id["FA868227C0011"]["last_modified_date"] == "2026-11-18"

    assert by_id["36C10G27K0099"]["issuer_attribution"]["status"] == "verified_no_listed_target"
    assert by_id["36C10G27K0099"]["start_date"] == ""
    assert by_id["36C10G27K0099"]["last_modified_date"] == "2026-11-21"

    unverified = by_id["70B01C27F00000215"]
    assert unverified["recipient_identity_status"] == "native_award_verified"
    assert unverified["parent_recipient_name"] == "ALPHA PRIVATE HOLDINGS GROUP LLC"
    assert unverified["parent_recipient_uei"] == ""
    assert unverified["issuer_attribution"]["status"] == "unresolved"
    assert unverified["issuer_attribution"]["reason"] == "unverified_recipient_issuer"

    assert contracts.coverage["issuer_attribution"]["verified"] == 2
    assert contracts.coverage["issuer_attribution"]["verified_no_listed_target"] == 1
    assert contracts.coverage["issuer_attribution"]["unresolved"] == 1
    assert contracts.coverage["issuer_attribution"]["detail_lookups_performed"] == 1

    strat = GovtContractsStrategy()
    params = {**strat.get_default_params(), "analysis_budget": 10}
    candidates = strat.screen(
        {"usaspending": {"data": {"contracts": contracts}}},
        "2026-11-30",
        params,
    )
    assert {c.ticker for c in candidates if not c.journal_only} == {"LMT", "GD"}
    journal_only = [c for c in candidates if c.journal_only]
    assert {c.metadata.get("non_actionable_reason") for c in journal_only} == {
        "verified_no_listed_target",
        "unverified_recipient_issuer",
    }


def test_usaspending_partial_crosswalk_budget3_daily_runner_healthy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Partial crosswalk with excluded unresolved award must remain healthy ('signals') at budget=3."""
    signals, record = _run_usaspending_mixed_daily_screen(monkeypatch, tmp_path)

    assert {s["ticker"] for s in signals} == {"LMT", "GD"}
    assert record.status == "signals"
    assert "provider_errors" not in record.evidence
    assert record.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
    assert record.evidence["actionable_candidate_count"] == 2
    assert record.evidence["admitted_count"] == 3
    assert record.evidence["excluded_count"] == 1

    usa_cov = record.evidence["source_coverage"]["usaspending"]
    assert usa_cov["complete"] is True
    assert usa_cov["issuer_attribution"]["complete"] is False
    assert usa_cov["issuer_attribution"]["lookup_failures"] == 0
    assert usa_cov["issuer_attribution"]["unresolved"] == 1


def test_usaspending_partial_crosswalk_budget4_clean_unresolved_is_scope_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Cleanly-fetched admitted unverified_recipient_issuer (analysis_budget=4) is a non-degrading scope skip."""
    signals, record = _run_usaspending_mixed_daily_screen(
        monkeypatch, tmp_path, analysis_budget=4
    )

    assert {s["ticker"] for s in signals} == {"LMT", "GD"}
    assert record.status == "signals"
    assert "provider_errors" not in record.evidence
    assert record.evidence["non_actionable_reasons"] == [
        "unverified_recipient_issuer",
        "verified_no_listed_target",
    ]
    assert record.evidence["unreviewed_award_count"] == 1
    assert record.evidence["unreviewed_award_ids"] == ["70B01C27F00000215"]
    assert record.evidence["actionable_candidate_count"] == 2
    assert record.evidence["admitted_count"] == 4
    assert record.evidence["excluded_count"] == 0

    usa_cov = record.evidence["source_coverage"]["usaspending"]
    assert usa_cov["complete"] is True
    assert usa_cov["issuer_attribution"]["complete"] is False
    assert usa_cov["issuer_attribution"]["lookup_failures"] == 0
    assert usa_cov["issuer_attribution"]["unresolved"] == 1


def test_usaspending_partial_crosswalk_budget4_lookup_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When detail lookup fails (lookup_failures=1 / lookup_failed), admitting unresolved ALPHA still fails closed."""
    search_payload = _load_json("usaspending_search_mixed.json")

    def _handle(method: str, url: str, **_kwargs: Any) -> httpx.Response:
        if method == "POST" and url.endswith("/search/spending_by_award/"):
            return httpx.Response(200, json=search_payload)
        if method == "GET" and "/awards/CONT_AWD_70B01C27F00000215_7014_-NONE-_-NONE-/" in url:
            return httpx.Response(500, json={"detail": "upstream error"})
        raise AssertionError(f"unexpected USASpending HTTP call: {method} {url}")

    _install_httpx_mock(monkeypatch, _handle)
    monkeypatch.setattr(usaspending_source, "current_session_date", lambda: "2026-11-30")
    src = usaspending_source.USASpendingSource()
    acq = DataAcquisitionService(
        {},
        registry=SimpleNamespace(get=lambda name: src if name == "usaspending" else None),
    )
    usa_payload = acq.fetch_usaspending_data("2026-11-30")
    assert "error" in usa_payload
    assert usa_payload["data"]["coverage"]["issuer_attribution"]["lookup_failures"] == 1

    strategy = GovtContractsStrategy()
    base_get_default_params = strategy.get_default_params
    monkeypatch.setattr(
        strategy,
        "get_default_params",
        lambda horizon="3m": {**base_get_default_params(horizon=horizon), "analysis_budget": 4},
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    with DailyRunner(
        [cohort],
        GenerationConfig(enabled_strategies=("govt_contracts",)),
        generation_id="gen_contract_fail",
        generation_commit="a" * 40,
        state_dir=tmp_path / "state_fail",
        price_source=MagicMock(),
        data_acquisition=acq,
        strategies=[strategy],
    ) as runner:
        runner._epoch_id = "epoch_contract_fail"
        _signals, _regime, health = runner._screen_for_horizon({"usaspending": usa_payload}, "2026-11-30", "3m")
        assert len(health) == 1
        assert health[0].status == "data_failure"
        assert "usaspending" in health[0].evidence["provider_errors"]

        # Even without top-level "error", lookup_failures=1 / lookup_failed fails closed at analysis gate.
        usa_data_only = {
            "data": usa_payload["data"],
            "coverage": usa_payload["data"]["coverage"],
        }
        _signals2, _regime2, health2 = runner._screen_for_horizon({"usaspending": usa_data_only}, "2026-11-30", "3m")

    assert len(health2) == 1
    record = health2[0]
    assert record.status == "data_failure"
    assert record.evidence["provider_errors"]["analysis"] == "required_evidence_unavailable"
    usa_cov = record.evidence["source_coverage"]["usaspending"]
    assert usa_cov["issuer_attribution"]["lookup_failures"] == 1
    assert usa_cov["issuer_attribution"]["unresolved"] == 1


def test_usaspending_missing_null_obligation_fields_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_payload = _load_json("usaspending_search_missing_obligation.json")
    _install_httpx_mock(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=bad_payload))
    monkeypatch.setattr(usaspending_source, "current_session_date", lambda: "2026-11-30")

    src = usaspending_source.USASpendingSource()
    with pytest.raises(SourceFetchError) as exc:
        src.search_contracts(date_from="2026-11-01", date_to="2026-11-30")
    assert exc.value.reason_code == "invalid_response"
    assert len(exc.value.partial_data["contracts"]) == 1
    assert exc.value.partial_data["contracts"][0]["award_id"] == "FA868227C0099"


# ---------------------------------------------------------------------------
# 2. CFTC Socrata 72hh-3qpy.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("as_of", "acq_time", "expected_obs_date"),
    [
        ("2026-12-03", "2026-12-03T23:00:00+00:00", "2026-11-24"),  # Thu evening ET -> prior Tue
        ("2026-12-04", "2026-12-04T20:29:59+00:00", "2026-11-24"),  # Fri 15:29:59 ET -> prior Tue
        ("2026-12-04", "2026-12-04T20:30:00+00:00", "2026-12-01"),  # Fri 15:30:00 ET -> new Tue
    ],
)
def test_cftc_socrata_all5_rollover_thu_to_fri_1530_et(
    monkeypatch: pytest.MonkeyPatch,
    as_of: str,
    acq_time: str,
    expected_obs_date: str,
) -> None:
    payload = _load_json("cftc_72hh_3qpy_all5.json")
    _install_httpx_mock(
        monkeypatch,
        lambda _m, url, **_kw: httpx.Response(200, json=payload)
        if "72hh-3qpy.json" in url
        else (_ for _ in ()).throw(AssertionError(url)),
    )
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: as_of)
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: acq_time)

    src = cftc_source.CFTCSource()
    res = src.fetch({"method": "cot_positioning", "lookback_weeks": 12, "as_of": as_of})
    assert "error" not in res
    assert res["coverage"]["complete"] is True
    assert res["coverage"]["expected_observation_date"] == expected_obs_date

    for commodity in cftc_source.COMMODITY_CODES:
        assert res[commodity]["observation_date"] == expected_obs_date
        assert res[commodity]["lookback_observations"] == 12
    if expected_obs_date == "2026-12-01":
        # Exact numeric string "92294" - "83360" on 2026-12-01 nat_gas row.
        assert res["nat_gas"]["net_position"] == 92294.0 - 83360.0


def test_cftc_socrata_malformed_duplicate_and_truncated_edge_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edges = _load_json("cftc_72hh_3qpy_edge_cases.json")
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2026-12-04")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2026-12-04T21:00:00+00:00")

    for case_name in ("malformed_position", "conflicting_duplicate", "missing_required_field"):
        _install_httpx_mock(
            monkeypatch, lambda *_a, rows=edges[case_name], **_kw: httpx.Response(200, json=rows)
        )
        src = cftc_source.CFTCSource()
        with pytest.raises(SourceFetchError) as exc:
            src._fetch_raw_report("disaggregated_futures", lookback_weeks=12, as_of="2026-12-04")
        assert exc.value.reason_code == "invalid_response", case_name

    # Truncated response at MAX_ROWS (2000) boundary.
    all5 = _load_json("cftc_72hh_3qpy_all5.json")
    truncated = [dict(all5[0]) for _ in range(cftc_source.MAX_ROWS)]
    _install_httpx_mock(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=truncated))
    with pytest.raises(SourceFetchError) as exc:
        cftc_source.CFTCSource()._fetch_raw_report("disaggregated_futures", lookback_weeks=12, as_of="2026-12-04")
    assert exc.value.reason_code == "invalid_response"


# ---------------------------------------------------------------------------
# 3. Prediction Markets (Kalshi & Polymarket)
# ---------------------------------------------------------------------------


def test_kalshi_unfiltered_filters_mve_sentinels_and_keeps_binary_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kalshi_payload = _load_json("kalshi_markets_unfiltered.json")
    _install_httpx_mock(
        monkeypatch,
        lambda _m, url, **_kw: httpx.Response(200, json=kalshi_payload)
        if "kalshi.com" in url
        else (_ for _ in ()).throw(AssertionError(url)),
    )

    batch = prediction_markets.fetch_kalshi_markets()
    assert batch.errors == ()
    assert len(batch.rejections) == 2
    assert {r["market_id"] for r in batch.rejections} == {
        "KXMVECROSSCATEGORY-S2026DEC01-0001",
        "KXMVECROSSCATEGORY-S2026DEC01-0002",
    }
    assert all("sentinel" in r["reason"] for r in batch.rejections)

    by_id = {q.market_id: q for q in batch.quotes}
    assert set(by_id) == {"KXFED-26DEC-T4.25", "KXWTI-26DEC-T75"}
    assert (by_id["KXFED-26DEC-T4.25"].yes_bid, by_id["KXFED-26DEC-T4.25"].yes_ask) == (0.61, 0.63)
    assert by_id["KXFED-26DEC-T4.25"].yes_mid == 0.62
    assert by_id["KXFED-26DEC-T4.25"].topic == "fed_rates"
    assert by_id["KXWTI-26DEC-T75"].yes_mid == 0.40
    assert by_id["KXWTI-26DEC-T75"].topic == "crude_oil"


def test_polymarket_gamma_clob_stringified_json_reversed_and_missing_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm_payload = _load_json("polymarket_gamma_and_clob.json")

    def _handle(_method: str, url: str, **kwargs: Any) -> httpx.Response:
        params = kwargs.get("params") or {}
        if "gamma-api.polymarket.com" in url:
            return httpx.Response(200, json=pm_payload["gamma_markets"])
        if url.endswith("/book"):
            tok = str(params["token_id"])
            return httpx.Response(200, json=pm_payload["clob_books"][tok])
        if url.endswith("/midpoint"):
            tok = str(params["token_id"])
            if tok in pm_payload["clob_midpoints"]:
                return httpx.Response(200, json=pm_payload["clob_midpoints"][tok])
            return httpx.Response(404, json={"error": "No orderbook exists"})
        raise AssertionError(f"unexpected Polymarket URL: {url}")

    _install_httpx_mock(monkeypatch, _handle)

    batch = prediction_markets.fetch_polymarket_markets(enrich_clob=True, filter_mapped_only=True)
    assert batch.errors == ()
    assert batch.rejected_count == 0
    assert len(batch.quotes) == 3

    by_topic = {q.topic: q for q in batch.quotes}
    # Standard ["Yes", "No"] with full CLOB book
    fed = by_topic["fed_rates"]
    assert (fed.yes_bid, fed.yes_ask, fed.yes_mid, fed.spread) == (0.63, 0.65, 0.64, 0.02)
    assert fed.token_id == "100001"

    # Reversed ["No", "Yes"] -> YES token 200002, one-sided CLOB book + /midpoint
    cpi = by_topic["us_cpi"]
    assert cpi.token_id == "200002"
    assert (cpi.yes_bid, cpi.yes_ask, cpi.yes_mid, cpi.spread) == (0.27, None, 0.28, None)

    # Empty CLOB book + /midpoint 404 -> falls back to stringified outcomePrices[0]
    gold = by_topic["gold_price"]
    assert (gold.yes_bid, gold.yes_ask, gold.yes_mid, gold.spread) == (None, None, 0.47, None)

    enrichment = prediction_markets.build_prediction_market_enrichment(batch, tickers=["TLT", "GLD"])
    assert set(enrichment["by_ticker"]) == {"GLD", "TLT"}
    assert len(enrichment["macro"]) == 2  # fed_rates + us_cpi are macro


# ---------------------------------------------------------------------------
# 4. Ken French CSV
# ---------------------------------------------------------------------------


def test_ken_french_csv_multi_table_copyright_and_blank_separators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_bytes = _zip_csv_bytes("F-F_Research_Data_Factors.csv", _load_bytes("ken_french_factors.csv"))
    _install_httpx_mock(
        monkeypatch,
        lambda _m, url, **_kw: httpx.Response(
            200, content=zip_bytes, headers={"Content-Length": str(len(zip_bytes))}
        )
        if "ken.french" in url
        else (_ for _ in ()).throw(AssertionError(url)),
    )
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-12-01T00:00:00+00:00")

    src = enrichment_source.EnrichmentSource()
    res = src.fetch_fama_french("3")
    assert "error" not in res
    assert res["factors"]["observation_date"] == "2026-10-31"
    assert res["factors"]["Mkt-RF"] == pytest.approx(0.0112)
    assert res["factors"]["RF"] == pytest.approx(0.0039)
    assert list(res["history"]) == ["2026-07-31", "2026-08-31", "2026-09-30", "2026-10-31"]


def test_ken_french_csv_missing_data_sentinels_not_treated_as_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zip_bytes = _zip_csv_bytes(
        "F-F_Research_Data_Factors.csv", _load_bytes("ken_french_factors_sentinel.csv")
    )
    _install_httpx_mock(
        monkeypatch,
        lambda *_a, **_kw: httpx.Response(
            200, content=zip_bytes, headers={"Content-Length": str(len(zip_bytes))}
        ),
    )
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-12-01T00:00:00+00:00")

    res = enrichment_source.EnrichmentSource().fetch_fama_french("3")
    assert res.get("status") == "unavailable" or "2026-09-30" not in res.get("history", {})


# ---------------------------------------------------------------------------
# 5. FINRA Consolidated Short Interest POST
# ---------------------------------------------------------------------------


def test_finra_short_interest_post_headers_and_settlement_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _load_json("finra_short_interest_post.json")

    def _handle(method: str, url: str, **kwargs: Any) -> httpx.Response:
        assert method == "POST" and url == finra_query.ENDPOINT
        req_limit = kwargs["json"]["limit"]
        headers = {**payload["headers"], "Record-Limit": str(req_limit)}
        return httpx.Response(200, json=payload["rows"], headers=headers)

    calls = _install_httpx_mock(monkeypatch, _handle)
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-10-31T12:00:00+00:00")

    src = enrichment_source.EnrichmentSource()
    batch = src.fetch_short_interest(["AAPL", "ADM", "CCJ", "DE"], as_of=date(2026, 10, 31))
    assert batch["errors"] == {}
    assert set(batch["short_interest"]) == {"AAPL", "ADM", "CCJ", "DE"}
    assert batch["short_interest"]["AAPL"] == {
        "short_interest": 131591865.0,
        "short_pct_of_float": None,
        "days_to_cover": 3.71,
        "date": "2026-10-15",
    }
    # When daysToCoverQuantity is null, finra_query computes currentShortPositionQuantity / averageDailyVolumeQuantity.
    assert batch["short_interest"]["DE"]["days_to_cover"] == pytest.approx(2.5)
    assert calls[0][2]["json"]["compareFilters"] == [
        {"fieldName": "settlementDate", "fieldValue": "2026-10-15", "compareType": "EQUAL"}
    ]


def test_finra_short_interest_header_total_mismatch_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _load_json("finra_short_interest_post.json")

    def _handle(_method: str, _url: str, **kwargs: Any) -> httpx.Response:
        headers = {
            **payload["headers"],
            "Record-Total": "99",
            "Record-Limit": str(kwargs["json"]["limit"]),
        }
        return httpx.Response(200, json=payload["rows"], headers=headers)

    _install_httpx_mock(monkeypatch, _handle)
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-10-31T12:00:00+00:00")

    res = enrichment_source.EnrichmentSource().fetch_short_interest(
        ["AAPL", "ADM", "CCJ", "DE"], as_of=date(2026, 10, 31)
    )
    assert res["short_interest"] == {}
    assert res["errors"]["AAPL"]["reason_code"] == "invalid_response"


# ---------------------------------------------------------------------------
# 6. FRED Vintage Observations
# ---------------------------------------------------------------------------


def test_fred_vintage_ordered_with_dot_missing_value(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _load_json("fred_vintage_observations.json")["ordered_with_holiday_dot"]
    _install_httpx_mock(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload))

    series = fred_source.FREDSource("test-fred-key").fetch_series(
        "DCOILWTICO", "2026-11-24", "2026-12-01", as_of="2026-12-01"
    )
    assert len(series) == 4
    assert series.isna().tolist() == [False, True, False, False]
    assert series.iloc[0] == pytest.approx(3.14)
    assert series.iloc[-1] == pytest.approx(3.21)
    assert series.attrs["observation_records"][1]["value"] is None


def test_fred_vintage_out_of_order_observations_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _load_json("fred_vintage_observations.json")["out_of_order_with_dot"]
    _install_httpx_mock(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload))

    series = fred_source.FREDSource("test-fred-key").fetch_series(
        "DCOILWTICO", "2026-11-24", "2026-12-01", as_of="2026-12-01"
    )
    assert series.index.is_monotonic_increasing
    assert series.iloc[-1] == pytest.approx(3.21)


# ---------------------------------------------------------------------------
# 7. Drought Monitor, NOAA NCEI, and USDA NASS
# ---------------------------------------------------------------------------


def test_drought_monitor_categorical_and_cumulative_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _load_json("drought_monitor_categorical.json")
    monkeypatch.setattr(drought_monitor_source, "current_session_date", lambda: "2026-12-05")
    monkeypatch.setattr(drought_monitor_source, "acquisition_time", lambda: "2026-12-05T15:00:00+00:00")

    _install_httpx_mock(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload["categorical"]))
    src = drought_monitor_source.DroughtMonitorSource()
    states = src.fetch_drought_severity(end="2026-12-05")
    assert set(states) == set(drought_monitor_source.DEFAULT_AG_STATES)
    assert states["IA"]["observation_date"] == "2026-12-01"
    assert states["IA"]["statistics_type"] == "categorical"
    score = src.fetch_composite_score(date="2026-12-05")
    assert 0.0 < score < 4.0

    src.clear_cache()
    _install_httpx_mock(
        monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload["cumulative_invalid"])
    )
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_drought_severity(["IA"], start="2026-12-01", end="2026-12-05")
    assert exc.value.reason_code == "invalid_response"


def test_noaa_ncei_april_active_vs_december_off_season(monkeypatch: pytest.MonkeyPatch) -> None:
    csv_bytes = _load_bytes("noaa_ncei_april_daily.csv")
    calls = _install_httpx_mock(
        monkeypatch,
        lambda _m, url, **_kw: httpx.Response(
            200, content=csv_bytes, headers={"Content-Length": str(len(csv_bytes))}
        )
        if "ncei.noaa.gov" in url
        else (_ for _ in ()).throw(AssertionError(url)),
    )

    # Active April growing-season summary (includes frost > Apr 15, trace precip, -9999/Q exclusions)
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-04-30")
    src = noaa_yearly_source.NOAAYearlySource()
    april = src.fetch_ag_weather_summary("2026-04-30", lookback_days=7)
    assert april["coverage"]["complete"] is True
    assert april["in_growing_season"] is True
    assert april["states_reporting"] == 10
    assert april["frost_events"] >= 1
    assert april["coverage"]["trace_retained"] > 0
    assert april["coverage"]["exclusions"] == {"quality_flag": 1, "missing_value": 1}
    assert len(calls) == 1

    # December off-season skip (zero HTTP calls)
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-12-05")
    dec = src.fetch_ag_weather_summary("2026-12-05", lookback_days=7)
    assert dec["off_season_skipped"] is True
    assert dec["in_growing_season"] is False
    assert dec["coverage"]["complete"] is True
    assert len(calls) == 1


def test_usda_nass_active_corn_vs_december_off_season(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _load_json("usda_nass_crop_condition.json")
    calls = _install_httpx_mock(
        monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload["active_corn"])
    )

    # Active July season
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-07-14")
    monkeypatch.setattr(usda_source, "acquisition_time", lambda: "2026-07-14T18:00:00+00:00")
    src = usda_source.USDASource(api_key="test-usda-key")
    rows = src.fetch_crop_progress("CORN", 2026, as_of="2026-07-14")
    assert rows.coverage["complete"] is True
    assert len(rows) == 20  # 10 states x 2 weeks
    assert rows[-1]["good_pct"] + rows[-1]["excellent_pct"] == 62
    assert all(r["survey_active"] is True for r in rows)
    assert len(calls) == 1

    # Suppressed "(D)" cell rejects instead of manufacturing decline
    src.clear_cache()
    _install_httpx_mock(
        monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=payload["suppressed_edge"])
    )
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_crop_progress("CORN", 2026, states="IA", as_of="2026-07-14")
    assert exc.value.reason_code == "invalid_response"
    assert exc.value.partial_data["crop_progress"]["CORN"][0]["condition_valid"] is False

    # December off-season via DataAcquisitionService (zero HTTP calls)
    off_calls = _install_httpx_mock(
        monkeypatch,
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no HTTP call in Dec off-season")),
    )
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-12-05")
    acq = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda name: src if name == "usda" else None))
    dec = acq.fetch_usda_data("2026-12-05")
    assert dec["off_season_skipped"] is True
    assert dec["_coverage"] == {"status": "ok", "reason": "outside_declared_comparison_season"}
    assert off_calls == []


# ---------------------------------------------------------------------------
# 8. Finnhub Earnings Calendar, News, and Peers
# ---------------------------------------------------------------------------


def test_finnhub_earnings_calendar_news_and_peers_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _load_json("finnhub_earnings_news_peers.json")

    def _handle(_method: str, url: str, **kwargs: Any) -> httpx.Response:
        params = kwargs.get("params") or {}
        if url.endswith("/calendar/earnings"):
            return httpx.Response(200, json=payload["earnings_calendar"])
        if url.endswith("/company-news"):
            sym = str(params["symbol"])
            articles = payload["company_news"].get(sym, payload["company_news"]["DEFAULT_SC"])
            return httpx.Response(200, json=articles)
        if url.endswith("/stock/peers"):
            sym = str(params["symbol"])
            peers = payload["stock_peers"].get(sym, [sym])
            return httpx.Response(200, json=peers)
        raise AssertionError(f"unexpected Finnhub URL: {url}")

    _install_httpx_mock(monkeypatch, _handle)

    src = finnhub_source.FinnhubSource(
        api_key="test-finnhub-key",
        sleep_fn=lambda _: None,
        jitter_fn=lambda _: 0.0,
    )

    # Raw earnings parser skips epsActual=null (WAIT) while retaining epsEstimate=null (NOEST).
    reported = src.fetch_recent_earnings("2026-11-24", "2026-12-01")
    assert [r["symbol"] for r in reported] == ["ACME", "NOEST", "NEWS"]

    # End-to-end acquisition + EarningsCallStrategy screening
    acq = DataAcquisitionService(
        {"autoresearch": {"supply_chain_universe": ["NVDA"], "finnhub_acquisition": {"earnings_news_budget": 10}}},
        registry=SimpleNamespace(get=lambda name: src if name == "finnhub" else None),
    )
    acquired = acq.fetch_finnhub_data("2026-12-01")
    assert "error" not in acquired
    assert acquired["coverage"]["contract"] == "finnhub-acquisition-v2"
    assert acquired["coverage"]["earnings_discovered"] == 3
    # ACME + NEWS emitted; NOEST (epsEstimate=null) skipped cleanly.
    assert [t["symbol"] for t in acquired["transcripts"]] == ["ACME", "NEWS"]
    assert acquired["supply_chains"] == {"NVDA": ["NVDA", "AMD", "INTC", "AVGO"]}
    assert len(acquired["disruption_news"]) == 1
    assert acquired["disruption_news"][0]["published_at"].endswith("+00:00")

    strat = EarningsCallStrategy()
    candidates = strat.screen({"finnhub": acquired}, "2026-12-01", strat.get_default_params())
    by_ticker = {c.ticker: c for c in candidates}
    assert set(by_ticker) == {"ACME", "NEWS"}

    # Zero-news valid numeric surprise -> numeric_surprise_only
    acme = by_ticker["ACME"]
    assert acme.metadata["evidence_mode"] == "numeric_surprise_only"
    assert acme.metadata["news_count"] == 0
    assert acme.metadata["has_news_text"] is False
    assert acme.metadata["needs_llm_analysis"] is False

    # News-backed earnings surprise -> numeric_and_news
    news = by_ticker["NEWS"]
    assert news.metadata["evidence_mode"] == "numeric_and_news"
    assert news.metadata["news_count"] == 1
    assert news.metadata["has_news_text"] is True
    assert news.metadata["needs_llm_analysis"] is True


# ---------------------------------------------------------------------------
# 9. Genuine Captured Wire Cassettes via RealWireReplay (real request_policy)
# ---------------------------------------------------------------------------


def test_real_wire_replay_fail_closed_boundaries(real_policy: None, tmp_path: Path) -> None:
    """RealWireReplay keeps real PROVIDER_LIMITS, denies unmatched URLs, async HTTP, and curl_cffi."""
    import asyncio
    import curl_cffi
    import socket

    assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf"):
        assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
        with pytest.raises(AssertionError, match="Unmatched offline HTTP request"):
            http_client.httpx_request("GET", "https://example.invalid/unmatched")
        with pytest.raises(AssertionError, match="Async HTTP transport forbidden"):
            async def _call_async() -> None:
                async with httpx.AsyncClient() as client:
                    await client.get("https://example.invalid/async")
            asyncio.run(_call_async())
        with pytest.raises(AssertionError, match="Live network socket"):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(AssertionError, match="curl_cffi"):
            curl_cffi.Curl().perform()


def test_real_wire_alpaca_sip_23_5_three_page_pagination(real_policy: None, tmp_path: Path) -> None:
    """Genuine 3-page Alpaca SIP bars cassette (limit=10, real next_page_token, ET-midnight Z)."""
    now = datetime(2026, 12, 7, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    symbols = ["AAPL", "BAH", "BA", "BIL", "DBA", "GLD", "LMT", "MDLN", "MSFT", "GD", "SPY", "VTI", "VT", "NVDA", "SLV"]
    with RealWireReplay(alpaca_paginated=True, session_date="2026-12-07", now=now, cache_dir=tmp_path / "yf") as replay:
        sip = AlpacaHistoricalSIPSource()
        results = sip.fetch_daily_bars(symbols, date(2026, 12, 7), now=now)
        assert len(replay.requests) == 3
        assert "page_token=" not in replay.requests[0][1]
        assert "page_token=R0R8RHwxNzk2NjE5NjAwMDAwMDAwMDAw" in replay.requests[1][1]
        assert "page_token=TlZEQXxEfDE3OTY2MTk2MDAwMDAwMDAwMDA%3D" in replay.requests[2][1]
        for sym in symbols:
            res = results[sym]
            assert res.failure is None, f"{sym} failed: {res.failure} ({res.reason_code})"
            assert res.bar is not None and res.bar.close > 0
            assert res.pagination_complete is True
            assert res.bar_timestamp == datetime(2026, 12, 7, 0, 0, tzinfo=_ET)

        # Also validate through AlpacaSIPPriceSource.get_daily_bars
        price_src = AlpacaSIPPriceSource(now=lambda: now)
        bars = price_src.get_daily_bars(symbols, date(2026, 12, 7), date(2026, 12, 7))
        assert len(bars) == 15
        assert bars[("MDLN", date(2026, 12, 7))].source == "alpaca-sip-1d-raw"


def test_real_wire_alpaca_corporate_actions_dividend_enrichment(real_policy: None, tmp_path: Path) -> None:
    """Genuine Alpaca /v1/corporate-actions response enriches Yahoo cash dividend payable date."""
    ex_session = date(2025, 11, 10)
    now = datetime(2025, 11, 10, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    live_ca = _load_json("alpaca_corporate_actions_live.json")
    assert len(live_ca["corporate_actions"]["cash_dividends"]) >= 1
    assert {s["symbol"] for s in live_ca["corporate_actions"]["forward_splits"]} == {"CRWD", "XLE"}
    assert {s["symbol"] for s in live_ca["corporate_actions"]["reverse_splits"]} == {"AGL", "WEAT"}

    def _serve_live_ca(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "data.alpaca.markets" and req.url.path == "/v1/corporate-actions":
            body = json.dumps(live_ca).encode("utf-8")
            return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(body))}, content=body, request=req)
        return None

    with RealWireReplay(session_date="2025-11-10", now=now, cache_dir=tmp_path / "yf", http_override=_serve_live_ca):
        src = YahooActionsBenchmarksSource(now=lambda: now)
        raw_div = CorporateAction(
            action_id="ca_aapl_20251110",
            ticker="AAPL",
            session=ex_session,
            action_type="cash_dividend",
            ratio=None,
            cash_per_share=Decimal("0.26"),
            source="yfinance",
            fetched_at=now,
            verified=True,
        )
        enriched = src.enrich_dividend_payment_terms([raw_div], session=ex_session)
        assert len(enriched) == 1
        assert enriched[0].payment_date == date(2025, 11, 13)
        assert enriched[0].payment_source == "alpaca-corporate-actions-v1"
        assert enriched[0].payment_reference == "add7c6e4-96ca-45a3-8de6-51a2e36db7d7"


def test_real_wire_sec_company_tickers_crosswalk(real_policy: None, tmp_path: Path) -> None:
    """Genuine SEC company_tickers.json slice builds and hashes legal-name crosswalk outside repo."""
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf") as replay:
        raw = sec_issuer_crosswalk.fetch_sec_company_tickers()
        assert len(raw) == 32
        doc = sec_issuer_crosswalk.build_sec_legal_name_crosswalk(raw, reviewed_on="2026-12-08")
        assert doc["metadata"]["contains_ueis"] is False
        assert doc["metadata"]["rows_seen"] == 32
        tickers_found = {v["ticker"] for v in doc["verified_legal_name_issuers"].values()}
        assert {"AAPL", "LMT", "GD", "BAH", "ACN", "OMC", "BA", "NVDA", "CBRL", "MDLN"} <= tickers_found
        out_path, sha_path, digest = sec_issuer_crosswalk.write_sec_crosswalk(doc, tmp_path / "sec_cw.json")
        assert out_path.is_file() and sha_path.is_file() and len(digest) == 64
        assert any("data.sec.gov/files/company_tickers.json" in u for _, u in replay.requests)


def test_real_wire_gemini4_thought_filtering_and_request_contract(real_policy: None, tmp_path: Path) -> None:
    """Genuine Gemini 4 neon + hydrogen HTTP 200 responses with thought:true parts & strict request contract."""
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf") as replay:
        client = llm_utils.GeminiClient.from_env()
        for model, effort in (("gemini-4-neon", "xhigh"), ("gemini-4-hydrogen", "medium")):
            prov: dict[str, Any] = {}
            text = llm_utils.call_analysis_model(
                client,
                model=model,
                system="Be concise.",
                prompt="Compute 17 * 23.",
                max_tokens=1024,
                temperature=0.2,
                effort=effort,
                provenance=prov,
            )
            assert "391" in text
            assert "Multiplying 17 by 23" not in text
            assert "My Calculation" not in text
            assert prov["configured_model"] == model
            assert prov["returned_model"] == model
            assert prov["effective_output_limit"] >= 65535
            assert prov["response_id"]
        assert len(replay.requests) == 2


def test_real_wire_usaspending_dec2026_mixed_and_lookup_failure_fail_closed(
    real_policy: None, tmp_path: Path
) -> None:
    """Genuine Dec 2026 USASpending 10-award batch + real award detail through DailyRunner."""
    day = "2026-12-08"
    now = datetime(2026, 12, 8, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(session_date=day, now=now, cache_dir=tmp_path / "yf") as replay:
        src = usaspending_source.USASpendingSource()
        acq = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: src if n == "usaspending" else None))
        usa_payload = acq.fetch_usaspending_data(day)
        assert "error" not in usa_payload
        contracts = usa_payload["data"]["contracts"]
        assert len(contracts) == 10
        attr_cov = usa_payload["data"]["coverage"]["issuer_attribution"]
        assert attr_cov["verified"] == 1
        assert attr_cov["verified_no_listed_target"] == 7
        assert attr_cov["unresolved"] == 2
        assert attr_cov["lookup_failures"] == 0
        # Real usaspending PROVIDER_LIMITS (1 req / 0.5s) triggered virtual sleep (0ms wall time)
        assert replay.clock.slept_seconds >= 1.0

        by_id = {c["award_id"]: c for c in contracts}
        assert by_id["36C10X27K0129"]["issuer_attribution"]["ticker"] == "MDLN"
        assert by_id["47PB5227C0001"]["recipient_identity_status"] == "native_award_verified"
        assert by_id["47PB5227C0001"]["parent_recipient_uei"] == "LPUNTBN4CNK3"
        assert by_id["47PB5227C0001"]["issuer_attribution"]["status"] == "unresolved"

        cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
        cfg = GenerationConfig(enabled_strategies=("govt_contracts",))
        with DailyRunner(
            [cohort], cfg, generation_id="gen_dec26", generation_commit="a" * 40,
            state_dir=tmp_path / "state_ok", price_source=MagicMock(), data_acquisition=acq,
            strategies=[GovtContractsStrategy()],
        ) as runner:
            runner._epoch_id = "epoch_dec26"
            signals, _, health = runner._screen_for_horizon({"usaspending": usa_payload}, day, "3m")
        assert {s["ticker"] for s in signals} == {"MDLN"}
        assert health[0].status == "signals"

    # Explicit lookup_failures=1 fail-closed case (detail GET returns 500 -> admitted unresolved fails closed)
    def _fail_detail(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.usaspending.gov" and "/awards/" in req.url.path:
            return httpx.Response(500, json={"detail": "upstream error"}, request=req)
        return None

    with RealWireReplay(session_date=day, now=now, cache_dir=tmp_path / "yf2", http_override=_fail_detail):
        src2 = usaspending_source.USASpendingSource()
        acq2 = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: src2 if n == "usaspending" else None))
        usa_fail = acq2.fetch_usaspending_data(day)
        assert usa_fail["data"]["coverage"]["issuer_attribution"]["lookup_failures"] >= 1
        strat = GovtContractsStrategy()
        base_params = strat.get_default_params
        strat.get_default_params = lambda horizon="3m": {**base_params(horizon=horizon), "analysis_budget": 10}  # type: ignore[method-assign]
        cohort2 = CohortConfig("c_3m_100k", str(tmp_path / "c2"), "3m", "100k", use_llm=False, committee_mode="formula")
        with DailyRunner(
            [cohort2], GenerationConfig(enabled_strategies=("govt_contracts",)),
            generation_id="gen_dec26_fail", generation_commit="a" * 40,
            state_dir=tmp_path / "state_fail", price_source=MagicMock(), data_acquisition=acq2,
            strategies=[strat],
        ) as runner:
            runner._epoch_id = "epoch_dec26_fail"
            _, _, health_fail = runner._screen_for_horizon({"usaspending": usa_fail}, day, "3m")
        assert health_fail[0].status == "data_failure"


def test_real_wire_all_other_captured_providers(real_policy: None, tmp_path: Path) -> None:
    """Exercise genuine captured CFTC, FRED, NOAA, USDA, USDM, Finnhub, FINRA, Ken French, Kalshi, Polymarket."""
    # CFTC 55-week Socrata
    with RealWireReplay(session_date="2026-12-04", now=datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc), cache_dir=tmp_path / "yf"):
        cftc = cftc_source.CFTCSource().fetch({"method": "cot_positioning", "lookback_weeks": 52, "as_of": "2026-12-04"})
        assert "error" not in cftc and cftc["coverage"]["complete"] is True
        assert all(cftc[c]["lookback_observations"] == 52 for c in cftc_source.COMMODITY_CODES)

    # FRED all 12 SERIES_MAP series (18 months, preserving '.' holiday rows)
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf"):
        fs = fred_source.FREDSource()
        for sid in ("BAMLH0A0HYM2", "BAMLC0A4CBBB", "FEDFUNDS", "T10Y2Y", "UNRATE", "CPIAUCSL",
                    "PAYEMS", "ICSA", "VIXCLS", "DCOILWTICO", "NASDAQQGLDI", "PCOPPUSDM"):
            s = fs.fetch_series(sid, "2025-06-01", "2026-12-08", as_of="2026-12-08")
            assert len(s) >= 15
        hy = fs.fetch_series("BAMLH0A0HYM2", "2025-06-01", "2026-12-08", as_of="2026-12-08")
        assert int(hy.isna().sum()) >= 1

    # NOAA 35-day Apr-May 2026 Access v1 CSV (22 stations, 128 trace flags)
    with RealWireReplay(session_date="2026-05-05", cache_dir=tmp_path / "yf"):
        noaa = noaa_yearly_source.NOAAYearlySource().fetch_ag_weather_summary("2026-05-05", lookback_days=30)
        assert noaa["coverage"]["complete"] is True
        assert noaa["in_growing_season"] is True
        assert noaa["states_reporting"] == 10
        assert noaa["coverage"]["trace_retained"] >= 100

    # USDA CORN / SOYBEANS / WHEAT 2026 season
    for comm, day in (("CORN", "2026-11-08"), ("SOYBEANS", "2026-11-01"), ("WHEAT", "2026-08-30")):
        with RealWireReplay(session_date=day, cache_dir=tmp_path / "yf"):
            rows = usda_source.USDASource().fetch_crop_progress(comm, 2026, as_of=day)
            assert rows.coverage["complete"] is True and len(rows) >= 50

    # USDM 52-week camelCase
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf"):
        dm = drought_monitor_source.DroughtMonitorSource()
        states = dm.fetch_drought_severity(end="2026-12-08")
        assert set(states) == set(drought_monitor_source.DEFAULT_AG_STATES)
        assert states["IA"]["observation_date"] == "2026-12-01"
        assert 0.0 <= dm.fetch_composite_score(date="2026-12-08") <= 4.0

    # Finnhub earnings + news + peers, Kalshi, Polymarket
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf"):
        fh = finnhub_source.FinnhubSource()
        assert len(fh.fetch_recent_earnings("2026-12-01", "2026-12-08")) >= 10
        assert len(fh.fetch_company_news("AAPL", "2026-12-01", "2026-12-08")) == 10
        assert "RTX" in {p["ticker"] for p in fh.fetch_supply_chain("LMT")}
        kal = prediction_markets.fetch_kalshi_markets()
        assert kal.errors == () and len(kal.rejections) == 4
        pm = prediction_markets.fetch_polymarket_markets(enrich_clob=True, filter_mapped_only=False)
        assert pm.errors == () and len(pm.quotes) == 4

    # FINRA + Ken French 3F & 5F
    with RealWireReplay(session_date="2026-11-25", cache_dir=tmp_path / "yf"):
        es = enrichment_source.EnrichmentSource()
        si = es.fetch_short_interest(["AAPL", "ACN", "DE", "GD"], as_of=date(2026, 11, 25))
        assert si["errors"] == {} and set(si["short_interest"]) == {"AAPL", "ACN", "DE", "GD"}
        assert si["short_interest"]["AAPL"]["date"] == "2026-11-13"
        ff3 = es.fetch_fama_french("3")
        ff5 = es.fetch_fama_french("5")
        assert ff3["factors"]["observation_date"] == "2026-10-31"
        assert ff5["factors"]["observation_date"] == "2026-10-31"
        assert "RMW" in ff5["factors"] and "CMA" in ff5["factors"]


def test_real_wire_full_pipeline_winter_and_growing_season_replay(
    real_policy: None, tmp_path: Path
) -> None:
    """End-to-end DataAcquisitionService.fetch_all_data -> DailyRunner._screen_for_horizon across all 5 strategies."""
    assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
    aliases = {"GIS": "ADM", "KO": "BG", "MDLZ": "ADM", "MOO": "DBA", "PEP": "BG"}

    def _gemini_responder(_model: str, _body: dict[str, Any]) -> str:
        return json.dumps({
            "direction": "long",
            "conviction": 0.78,
            "rationale": "Real wire replay grounded in captured provider payload.",
            "evidence_claim": "Captured live wire payload supports thesis.",
        })

    # 1. Winter Dec 2026: all 5 active strategies + enrichment + Gemini 4 (real request_policy enabled)
    dec_day = "2026-12-08"
    dec_now = datetime(2026, 12, 8, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(
        session_date=dec_day, now=dec_now, cache_dir=tmp_path / "yf_dec",
        ticker_aliases=aliases, gemini_responder=_gemini_responder,
    ) as replay:
        acq = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL", "LMT"]}})
        shared = acq.fetch_all_data("2026-09-01", dec_day)
        for src_key in ("yfinance", "fred", "finnhub", "usaspending", "cftc", "drought_monitor", "noaa", "usda"):
            assert "error" not in shared[src_key], f"{src_key} failed: {shared[src_key]}"
        assert shared["noaa"]["off_season_skipped"] is True
        assert shared["usda"]["off_season_skipped"] is True

        cohort = CohortConfig("c_3m_100k", str(tmp_path / "c_dec"), "3m", "100k", use_llm=True, committee_mode="formula")
        cfg = GenerationConfig(
            enabled_strategies=("earnings_call", "supply_chain", "govt_contracts", "weather_ag", "commodity_macro")
        )
        with DailyRunner(
            [cohort], cfg, generation_id="gen_full_dec", generation_commit="b" * 40,
            state_dir=tmp_path / "state_dec", price_source=MagicMock(), data_acquisition=acq,
        ) as runner:
            runner._epoch_id = "epoch_full_dec"
            signals, regime, health = runner._screen_for_horizon(shared, dec_day, "3m")

        assert regime["overall_regime"] in {"benign", "normal", "stressed"}
        by_strat = {h.strategy: h for h in health}
        assert set(by_strat) == {"earnings_call", "supply_chain", "govt_contracts", "weather_ag", "commodity_macro"}
        for name, rec in by_strat.items():
            assert rec.status in {"signals", "legitimate_no_event"}, f"{name}: {rec.status} {rec.evidence}"
            assert "provider_errors" not in rec.evidence
        assert {s["strategy"] for s in signals} >= {"earnings_call", "govt_contracts", "weather_ag", "commodity_macro"}
        assert any(s["strategy"] == "govt_contracts" and s["ticker"] == "MDLN" for s in signals)
        assert any("generativelanguage.googleapis.com" in u for _, u in replay.requests)
        assert replay.clock.slept_seconds >= 1.0

        # Enrichment sources in the same offline replay
        es = enrichment_source.EnrichmentSource()
        profiles = es.fetch_profiles(["AAPL", "LMT", "SPY", "DBA"])
        assert profiles["errors"] == {} and set(profiles["profiles"]) == {"AAPL", "LMT", "SPY", "DBA"}
        assert es.fetch_fama_french("3")["factors"]["observation_date"] == "2026-10-31"

    # 2. Spring Apr-May 2026: active NOAA Access v1 growing-season weather_ag replay
    spring_day = "2026-05-05"
    spring_now = datetime(2026, 5, 5, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(
        session_date=spring_day, now=spring_now, cache_dir=tmp_path / "yf_spr",
        ticker_aliases=aliases, gemini_responder=_gemini_responder,
    ):
        acq_spr = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL", "LMT"]}})
        shared_spr = acq_spr.fetch_all_data(
            "2026-02-01", spring_day, needed_sources={"yfinance", "fred", "noaa", "drought_monitor", "finnhub"}
        )
        assert "error" not in shared_spr["noaa"]
        assert shared_spr["noaa"]["in_growing_season"] is True
        assert shared_spr["noaa"]["states_reporting"] == 10
        assert shared_spr["noaa"]["frost_events"] >= 1
        assert shared_spr["noaa"]["coverage"]["trace_retained"] >= 100

    # 3. Late-season Oct 2026: active USDA CORN/SOYBEANS + USDM through DailyRunner._screen_for_horizon
    oct_day = "2026-10-04"
    oct_now = datetime(2026, 10, 4, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(
        session_date=oct_day, now=oct_now, cache_dir=tmp_path / "yf_oct",
        ticker_aliases=aliases, gemini_responder=_gemini_responder,
    ):
        acq_oct = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL", "LMT"]}})
        shared_oct = acq_oct.fetch_all_data(
            "2026-07-01", oct_day, needed_sources={"yfinance", "fred", "noaa", "usda", "drought_monitor", "finnhub"}
        )
        assert "error" not in shared_oct["usda"] and not shared_oct["usda"].get("off_season_skipped")
        cohort_oct = CohortConfig("c_3m_100k", str(tmp_path / "c_oct"), "3m", "100k", use_llm=True, committee_mode="formula")
        with DailyRunner(
            [cohort_oct], GenerationConfig(enabled_strategies=("weather_ag", "earnings_call")),
            generation_id="gen_full_oct", generation_commit="c" * 40,
            state_dir=tmp_path / "state_oct", price_source=MagicMock(), data_acquisition=acq_oct,
        ) as runner:
            runner._epoch_id = "epoch_full_oct"
            oct_signals, _, oct_health = runner._screen_for_horizon(shared_oct, oct_day, "3m")
        oct_by_strat = {h.strategy: h for h in oct_health}
        assert oct_by_strat["weather_ag"].status == "signals"
        assert "provider_errors" not in oct_by_strat["weather_ag"].evidence
        assert any(s["strategy"] == "weather_ag" for s in oct_signals)
