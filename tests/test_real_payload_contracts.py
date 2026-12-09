"""Contract tests replaying sanitized real-shape provider payloads through EventEdge parsers.

Mocks ONLY the HTTP transport boundary (``httpx_request``) with live sockets
denied so every test exercises the real parser, validation, normalization,
freshness, and strategy-boundary logic offline.
"""
from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock
import zipfile

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tradingagents.strategies import http_client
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
    usaspending_source,
    usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.experiments import _common
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "real_payloads"
MAX_FIXTURE_BYTES = 50 * 1024


def _load_json(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _load_bytes(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()


def _zip_csv_bytes(member_name: str, csv_bytes: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, csv_bytes)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _offline_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block live sockets and disable rate-limit sleeps for deterministic runs."""
    deny_live_sockets(monkeypatch)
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
    files = sorted(p for p in FIXTURE_DIR.iterdir() if p.is_file())
    assert files, "expected real-payload fixture files"
    readme = (FIXTURE_DIR / "README.md").read_text(encoding="utf-8")
    for path in files:
        size = path.stat().st_size
        assert 0 < size < MAX_FIXTURE_BYTES, f"{path.name} size {size} exceeds {MAX_FIXTURE_BYTES}"
        if path.name != "README.md":
            assert path.name in readme, f"{path.name} missing from README.md"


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


def test_usaspending_partial_crosswalk_budget4_admitting_unresolved_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Admitting the unresolved ALPHA award (analysis_budget=4) must still fail closed."""
    _signals, record = _run_usaspending_mixed_daily_screen(
        monkeypatch, tmp_path, analysis_budget=4
    )

    assert record.status == "data_failure"
    assert record.evidence["provider_errors"]["analysis"] == "required_evidence_unavailable"
    assert record.evidence["non_actionable_reasons"] == [
        "unverified_recipient_issuer",
        "verified_no_listed_target",
    ]
    assert record.evidence["actionable_candidate_count"] == 2
    assert record.evidence["admitted_count"] == 4
    assert record.evidence["excluded_count"] == 0

    usa_cov = record.evidence["source_coverage"]["usaspending"]
    assert usa_cov["complete"] is True
    assert usa_cov["issuer_attribution"]["complete"] is False
    assert usa_cov["issuer_attribution"]["lookup_failures"] == 0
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
