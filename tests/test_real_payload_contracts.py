"""Contract tests replaying sanitized real-shape provider payloads & RealWireReplay cassettes."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tests.fixtures.real_payloads.replay import MARKET_TAPE_DIR, RealWireReplay
from tests.helpers.pipeline_harness import json_resp, real_price_source
from tradingagents.strategies.config import CohortConfig, GenerationConfig
from tradingagents.strategies.data_sources import (
    cftc_source, drought_monitor_source, enrichment_source, finnhub_source,
    fred_source, http_client, llm_utils, noaa_yearly_source, request_policy,
    sec_issuer_crosswalk, usaspending_source, usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.models import CorporateAction
from tradingagents.strategies.execution.price_source import AlpacaCorporateActionsSource, AlpacaSIPPriceSource
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "real_payloads"
MAX_FIXTURE_BYTES, MAX_MARKET_TAPE_BYTES, CI_MAX_TRACKED_BYTES = 50 * 1024, 250 * 1024, 500 * 1024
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


@pytest.fixture
def real_policy() -> None:
    return None


@pytest.fixture(autouse=True)
def _offline_isolation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)
    if "real_policy" not in request.fixturenames:
        monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
        monkeypatch.setattr("time.sleep", lambda _: None)


def _mock_http(monkeypatch: pytest.MonkeyPatch, handler: Callable[..., httpx.Response]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def _wrapped(method: str, url: str, **kwargs: Any) -> httpx.Response:
        calls.append((method.upper(), url))
        return handler(method.upper(), url, **kwargs)

    monkeypatch.setattr(http_client, "httpx_request", _wrapped)
    monkeypatch.setattr(finnhub_source, "httpx_request", _wrapped)
    return calls


def test_fixture_manifests_sha256_size_and_secret_hygiene() -> None:
    assert_worktree_import(usaspending_source)
    readme = (FIXTURE_DIR / "README.md").read_text(encoding="utf-8")
    for path in sorted(p for p in FIXTURE_DIR.iterdir() if p.is_file() and not p.name.endswith(".pyc")):
        assert 0 < path.stat().st_size < MAX_FIXTURE_BYTES
        if path.name != "README.md":
            assert path.name in readme

    for directory, max_bytes in ((FIXTURE_DIR, MAX_FIXTURE_BYTES), (MARKET_TAPE_DIR, MAX_MARKET_TAPE_BYTES)):
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        mfiles = manifest["files"]
        assert mfiles and manifest["file_count"] == len(mfiles)
        for fname, meta in mfiles.items():
            raw = (directory / fname).read_bytes()
            assert len(raw) == meta["bytes"] and 0 < len(raw) < max_bytes and len(raw) < CI_MAX_TRACKED_BYTES
            assert hashlib.sha256(raw).hexdigest() == meta["sha256"] and meta.get("observed_at") and meta.get("provider")
        for path in sorted(p for p in directory.iterdir() if p.is_file() and not p.name.endswith((".pyc", ".py"))):
            assert "gen011" not in path.name.lower()
            raw = path.read_bytes()
            blobs = [raw, gzip.decompress(raw)] if path.name.endswith(".gz") else [raw]
            for blob in blobs:
                for label, pat in _SECRET_PATTERNS.items():
                    assert pat.search(blob) is None, f"secret match ({label}) in {path.name}"


def test_usaspending_mixed_crosswalk_scope_skip_and_lookup_failure_contracts(monkeypatch, tmp_path: Path) -> None:
    search_doc = _load_json("usaspending_search_mixed.json")
    detail_doc = _load_json("usaspending_award_detail_unverified.json")
    monkeypatch.setattr(usaspending_source, "current_session_date", lambda: "2026-11-30")

    calls = _mock_http(monkeypatch, lambda m, u, **_kw: httpx.Response(200, json=search_doc) if m == "POST" else httpx.Response(200, json=detail_doc))
    src = usaspending_source.USASpendingSource()
    acq = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: src if n == "usaspending" else None))
    usa_ok = acq.fetch_usaspending_data("2026-11-30")
    assert [m for m, _ in calls] == ["POST", "GET"] and "error" not in usa_ok
    contracts = usa_ok["data"]["contracts"]
    by_id = {c["award_id"]: c for c in contracts}
    assert by_id["FA868227C0011"]["issuer_attribution"]["ticker"] == "LMT"
    assert by_id["36C10G27K0099"]["issuer_attribution"]["status"] == "verified_no_listed_target"
    assert by_id["70B01C27F00000215"]["issuer_attribution"]["reason"] == "unverified_recipient_issuer"

    # Both budget=3 and budget=4 stay healthy ('signals') when unresolved award is cleanly fetched.
    for budget in (3, 4):
        strat = GovtContractsStrategy()
        base_p = strat.get_default_params
        monkeypatch.setattr(strat, "get_default_params", lambda horizon="3m", b=budget, bp=base_p: {**bp(horizon=horizon), "analysis_budget": b})
        cohort = CohortConfig("c_3m_100k", str(tmp_path / f"c{budget}"), "3m", "100k", use_llm=False, committee_mode="formula")
        with DailyRunner([cohort], GenerationConfig(enabled_strategies=("govt_contracts",)), generation_id=f"g{budget}", generation_commit="a" * 40, state_dir=tmp_path / f"s{budget}", price_source=MagicMock(), data_acquisition=acq, strategies=[strat]) as r:
            r._epoch_id = f"e{budget}"
            sigs, _, hlth = r._screen_for_horizon({"usaspending": usa_ok}, "2026-11-30", "3m")
        assert {s["ticker"] for s in sigs} == {"LMT", "GD"} and hlth[0].status == "signals" and "provider_errors" not in hlth[0].evidence

    # Detail 500 -> lookup_failures=1 fails closed; identity_mismatches fails closed even without top-level error.
    _mock_http(monkeypatch, lambda m, _u, **_kw: httpx.Response(200, json=search_doc) if m == "POST" else httpx.Response(500, json={"detail": "err"}))
    usa_fail = acq.fetch_usaspending_data("2026-11-30")
    assert "error" in usa_fail and usa_fail["data"]["coverage"]["issuer_attribution"]["lookup_failures"] == 1
    cohort_f = CohortConfig("c_3m_100k", str(tmp_path / "cf"), "3m", "100k", use_llm=False, committee_mode="formula")
    with DailyRunner([cohort_f], GenerationConfig(enabled_strategies=("govt_contracts",)), generation_id="gf", generation_commit="a" * 40, state_dir=tmp_path / "sf", price_source=MagicMock(), data_acquisition=acq, strategies=[GovtContractsStrategy()]) as rf:
        rf._epoch_id = "ef"
        assert rf._screen_for_horizon({"usaspending": usa_fail}, "2026-11-30", "3m")[2][0].status == "data_failure"
        cov_mm = {**usa_fail["data"]["coverage"], "issuer_attribution": {**usa_fail["data"]["coverage"]["issuer_attribution"], "identity_mismatches": 1}}
        h2 = rf._screen_for_horizon({"usaspending": {"data": {**usa_fail["data"], "coverage": cov_mm}, "coverage": cov_mm}}, "2026-11-30", "3m")[2][0]
        assert h2.status == "data_failure" and h2.evidence["provider_errors"]["analysis"] == "required_evidence_unavailable"

    # Null obligation field fails closed with partial_data.
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=_load_json("usaspending_search_missing_obligation.json")))
    with pytest.raises(SourceFetchError) as exc:
        src.search_contracts(date_from="2026-11-01", date_to="2026-11-30")
    assert exc.value.reason_code == "invalid_response" and len(exc.value.partial_data["contracts"]) == 1


def test_cftc_fred_usdm_noaa_usda_and_finnhub_captured_contracts(monkeypatch) -> None:
    # CFTC rollover Thu -> Fri 15:30 ET + malformed/duplicate/truncated edges
    cftc_all5 = _load_json("cftc_72hh_3qpy_all5.json")
    _mock_http(monkeypatch, lambda _m, _u, **_kw: httpx.Response(200, json=cftc_all5))
    for as_of, acq_t, exp_obs in (
        ("2026-12-03", "2026-12-03T23:00:00+00:00", "2026-11-24"),
        ("2026-12-04", "2026-12-04T20:29:59+00:00", "2026-11-24"),
        ("2026-12-04", "2026-12-04T20:30:00+00:00", "2026-12-01"),
    ):
        monkeypatch.setattr(cftc_source, "current_session_date", lambda d=as_of: d)
        monkeypatch.setattr(cftc_source, "acquisition_time", lambda t=acq_t: t)
        res = cftc_source.CFTCSource().fetch({"method": "cot_positioning", "lookback_weeks": 12, "as_of": as_of})
        assert res["coverage"]["expected_observation_date"] == exp_obs
    edges = _load_json("cftc_72hh_3qpy_edge_cases.json")
    for k in ("malformed_position", "conflicting_duplicate", "missing_required_field"):
        _mock_http(monkeypatch, lambda *_a, rows=edges[k], **_kw: httpx.Response(200, json=rows))
        with pytest.raises(SourceFetchError) as exc:
            cftc_source.CFTCSource()._fetch_raw_report("disaggregated_futures", lookback_weeks=12, as_of="2026-12-04")
        assert exc.value.reason_code == "invalid_response"
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=[dict(cftc_all5[0]) for _ in range(cftc_source.MAX_ROWS)]))
    with pytest.raises(SourceFetchError):
        cftc_source.CFTCSource()._fetch_raw_report("disaggregated_futures", lookback_weeks=12, as_of="2026-12-04")

    # FRED ordered & out-of-order with '.' missing marker
    fred_doc = _load_json("fred_vintage_observations.json")
    for key in ("ordered_with_holiday_dot", "out_of_order_with_dot"):
        _mock_http(monkeypatch, lambda *_a, p=fred_doc[key], **_kw: httpx.Response(200, json=p))
        s = fred_source.FREDSource("k").fetch_series("DCOILWTICO", "2026-11-24", "2026-12-01", as_of="2026-12-01")
        assert s.index.is_monotonic_increasing and s.iloc[-1] == pytest.approx(3.21)

    # Drought Monitor categorical ok, cumulative rejected
    dm_doc = _load_json("drought_monitor_categorical.json")
    monkeypatch.setattr(drought_monitor_source, "current_session_date", lambda: "2026-12-05")
    monkeypatch.setattr(drought_monitor_source, "acquisition_time", lambda: "2026-12-05T15:00:00+00:00")
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=dm_doc["categorical"]))
    dm = drought_monitor_source.DroughtMonitorSource()
    assert dm.fetch_drought_severity(end="2026-12-05")["IA"]["statistics_type"] == "categorical"
    assert 0.0 < dm.fetch({"method": "composite_score", "date": "2026-12-05"})["composite_score"] < 4.0
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=dm_doc["cumulative_invalid"]))
    with pytest.raises(SourceFetchError):
        dm.fetch_drought_severity(["IA"], start="2026-12-01", end="2026-12-05")

    # NOAA April active vs Dec off-season
    csv_b = (FIXTURE_DIR / "noaa_ncei_april_daily.csv").read_bytes()
    noaa_calls = _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, content=csv_b, headers={"Content-Length": str(len(csv_b))}))
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-04-30")
    ns = noaa_yearly_source.NOAAYearlySource()
    apr = ns.fetch_ag_weather_summary("2026-04-30", lookback_days=7)
    assert apr["in_growing_season"] is True and apr["frost_events"] >= 1 and apr["coverage"]["exclusions"] == {"quality_flag": 1, "missing_value": 1}
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-12-05")
    assert ns.fetch_ag_weather_summary("2026-12-05", lookback_days=7)["off_season_skipped"] is True and len(noaa_calls) == 1

    # USDA active vs suppressed '(D)' vs Dec off-season
    usda_doc = _load_json("usda_nass_crop_condition.json")
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-07-14")
    monkeypatch.setattr(usda_source, "acquisition_time", lambda: "2026-07-14T18:00:00+00:00")
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=usda_doc["active_corn"]))
    us = usda_source.USDASource(api_key="k")
    assert len(us.fetch_crop_progress("CORN", 2026, as_of="2026-07-14")) == 20
    _mock_http(monkeypatch, lambda *_a, **_kw: httpx.Response(200, json=usda_doc["suppressed_edge"]))
    with pytest.raises(SourceFetchError):
        us.fetch_crop_progress("CORN", 2026, states="IA", as_of="2026-07-14")
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-12-05")
    assert DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: us if n == "usda" else None)).fetch_usda_data("2026-12-05")["off_season_skipped"] is True

    # Finnhub earnings + news + peers -> EarningsCallStrategy numeric_surprise_only vs numeric_and_news
    fh_doc = _load_json("finnhub_earnings_news_peers.json")
    _mock_http(monkeypatch, lambda _m, u, **kw: httpx.Response(200, json=(
        fh_doc["earnings_calendar"] if u.endswith("/calendar/earnings")
        else fh_doc["company_news"].get(str((kw.get("params") or {})["symbol"]), fh_doc["company_news"]["DEFAULT_SC"]) if u.endswith("/company-news")
        else fh_doc["stock_peers"].get(str((kw.get("params") or {})["symbol"]), ["NVDA"])
    )))
    fh_src = finnhub_source.FinnhubSource(api_key="k", sleep_fn=lambda _: None, jitter_fn=lambda _: 0.0)
    acq_fh = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["NVDA"], "finnhub_acquisition": {"earnings_news_budget": 10}}}, registry=SimpleNamespace(get=lambda n: fh_src if n == "finnhub" else None)).fetch_finnhub_data("2026-12-01")
    by_tk = {c.ticker: c for c in EarningsCallStrategy().screen({"finnhub": acq_fh}, "2026-12-01", EarningsCallStrategy().get_default_params())}
    assert by_tk["ACME"].metadata["evidence_mode"] == "numeric_surprise_only" and by_tk["NEWS"].metadata["evidence_mode"] == "numeric_and_news"


def test_real_wire_replay_cassettes_and_boundaries(real_policy: None, tmp_path: Path) -> None:
    import asyncio, curl_cffi, socket

    assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf0"):
        with pytest.raises(AssertionError, match="Unmatched offline HTTP"):
            http_client.httpx_request("GET", "https://example.invalid/unmatched")
        with pytest.raises(AssertionError, match="Async HTTP"):
            async def _go():
                async with httpx.AsyncClient() as c:
                    await c.get("https://example.invalid/async")
            asyncio.run(_go())
        with pytest.raises(AssertionError, match="Live network socket"):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(AssertionError, match="curl_cffi"):
            curl_cffi.Curl().perform()

    # 3-page Alpaca SIP pagination
    now7 = datetime(2026, 12, 7, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    syms = ["AAPL", "BAH", "BA", "BIL", "DBA", "GLD", "LMT", "MDLN", "MSFT", "GD", "SPY", "VTI", "VT", "NVDA", "SLV"]
    with RealWireReplay(alpaca_paginated=True, session_date="2026-12-07", now=now7, cache_dir=tmp_path / "yf1") as rp:
        res = AlpacaHistoricalSIPSource().fetch_daily_bars(syms, date(2026, 12, 7), now=now7)
        assert len(rp.requests) == 3 and all(res[s].bar is not None and res[s].pagination_complete for s in syms)
        assert len(AlpacaSIPPriceSource(now=lambda: now7).get_daily_bars(syms, date(2026, 12, 7), date(2026, 12, 7))) == 15

    # Alpaca /v1/corporate-actions dividend payable-date enrichment (0 yfinance)
    ex_s, now_ca = date(2025, 11, 10), datetime(2025, 11, 10, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    live_ca = _load_json("alpaca_corporate_actions_live.json")
    with RealWireReplay(session_date="2025-11-10", now=now_ca, cache_dir=tmp_path / "yf2",
                        http_override=lambda req: json_resp(req, live_ca) if req.url.path == "/v1/corporate-actions" else None) as rp:
        enr = AlpacaCorporateActionsSource(now=lambda: now_ca).enrich_dividend_payment_terms(
            [CorporateAction("ca1", "AAPL", ex_s, "cash_dividend", None, Decimal("0.26"), "alpaca-corporate-actions-v1", now_ca, True)], session=ex_s
        )
        assert enr[0].payment_date == date(2025, 11, 13) and rp.yfinance_calls == []

    # SEC crosswalk + Gemini 4 thought filtering + all captured providers
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf3") as rp:
        doc = sec_issuer_crosswalk.build_sec_legal_name_crosswalk(sec_issuer_crosswalk.fetch_sec_company_tickers(), reviewed_on="2026-12-08")
        assert {"AAPL", "LMT", "GD", "MDLN"} <= {v["ticker"] for v in doc["verified_legal_name_issuers"].values()}
        client = llm_utils.GeminiClient.from_env()
        for model, eff in (("gemini-4-neon", "xhigh"), ("gemini-4-hydrogen", "medium")):
            prov: dict[str, Any] = {}
            txt = llm_utils.call_analysis_model(client, model=model, system="Be concise.", prompt="17*23", max_tokens=1024, temperature=0.2, effort=eff, provenance=prov)
            assert "391" in txt and "Multiplying 17 by 23" not in txt and prov["effective_output_limit"] >= 65535
        for sid in ("BAMLH0A0HYM2", "VIXCLS", "DCOILWTICO"):
            assert len(fred_source.FREDSource().fetch_series(sid, "2025-06-01", "2026-12-08", as_of="2026-12-08")) >= 15
        assert len(finnhub_source.FinnhubSource().fetch_recent_earnings("2026-12-01", "2026-12-08")) >= 10
        assert rp.yfinance_calls == []


def test_real_wire_full_pipeline_winter_spring_and_fall_replay(real_policy: None, tmp_path: Path) -> None:
    def _gem(_m: str, _b: dict[str, Any]) -> str:
        return json.dumps({"direction": "long", "conviction": 0.78, "rationale": "Captured wire thesis.", "evidence_claim": "Verified payload."})

    # Winter Dec 2026: all 5 active strategies + enrichment + Gemini 4 + 0 Yahoo calls
    dec_now = datetime(2026, 12, 8, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    dec_ps = real_price_source(dec_now)
    with RealWireReplay(session_date="2026-12-08", now=dec_now, cache_dir=tmp_path / "dec", gemini_responder=_gem) as rp:
        acq = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL", "LMT"]}}, price_source=dec_ps)
        shared = acq.fetch_all_data("2026-09-01", "2026-12-08")
        for k in ("yfinance", "fred", "finnhub", "usaspending", "cftc", "drought_monitor", "noaa", "usda"):
            assert "error" not in shared[k], f"{k}: {shared[k]}"
        cohort = CohortConfig("c_3m_100k", str(tmp_path / "c_dec"), "3m", "100k", use_llm=True, committee_mode="formula")
        cfg = GenerationConfig(enabled_strategies=("earnings_call", "supply_chain", "govt_contracts", "weather_ag", "commodity_macro"))
        with DailyRunner([cohort], cfg, generation_id="g_dec", generation_commit="b" * 40, state_dir=tmp_path / "s_dec", price_source=dec_ps, data_acquisition=acq) as r:
            r._epoch_id = "e_dec"
            sigs, reg, hlth = r._screen_for_horizon(shared, "2026-12-08", "3m")
        assert reg["overall_regime"] in {"benign", "normal", "stressed"}
        assert all(h.status in {"signals", "legitimate_no_event"} for h in hlth)
        assert any(s["strategy"] == "govt_contracts" and s["ticker"] == "MDLN" for s in sigs)
        assert enrichment_source.EnrichmentSource().fetch_profiles(["AAPL", "SPY"])["errors"] == {}
        assert rp.clock.slept_seconds >= 1.0 and rp.yfinance_calls == []

    # Spring May 2026 (active NOAA) & Fall Oct 2026 (active USDA + weather_ag signals)
    spr_now = datetime(2026, 5, 5, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(session_date="2026-05-05", now=spr_now, cache_dir=tmp_path / "spr", gemini_responder=_gem) as rp_s:
        s_spr = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL"]}}, price_source=real_price_source(spr_now)).fetch_all_data("2026-02-01", "2026-05-05", needed_sources={"yfinance", "fred", "noaa", "drought_monitor", "finnhub"})
        assert s_spr["noaa"]["in_growing_season"] is True and s_spr["noaa"]["frost_events"] >= 1 and rp_s.yfinance_calls == []

    oct_now = datetime(2026, 10, 4, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    oct_ps = real_price_source(oct_now)
    with RealWireReplay(session_date="2026-10-04", now=oct_now, cache_dir=tmp_path / "oct", gemini_responder=_gem) as rp_o:
        acq_o = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL"]}}, price_source=oct_ps)
        s_oct = acq_o.fetch_all_data("2026-07-01", "2026-10-04", needed_sources={"yfinance", "fred", "noaa", "usda", "drought_monitor", "finnhub"})
        assert not s_oct["usda"].get("off_season_skipped")
        with DailyRunner([CohortConfig("c_3m_100k", str(tmp_path / "c_oct"), "3m", "100k", use_llm=True, committee_mode="formula")], GenerationConfig(enabled_strategies=("weather_ag", "earnings_call")), generation_id="g_oct", generation_commit="c" * 40, state_dir=tmp_path / "s_oct", price_source=oct_ps, data_acquisition=acq_o) as ro:
            ro._epoch_id = "e_oct"
            oct_sigs, _, oct_hlth = ro._screen_for_horizon(s_oct, "2026-10-04", "3m")
        assert {h.strategy: h.status for h in oct_hlth}["weather_ag"] == "signals" and any(s["strategy"] == "weather_ag" for s in oct_sigs) and rp_o.yfinance_calls == []
