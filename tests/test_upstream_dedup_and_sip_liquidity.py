"""Real-wire tests for SIP liquidity pre-filter, upstream dedup, and SIP close-history probes."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pandas as pd
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tests.helpers.pipeline_harness import alpaca_bar, json_resp, real_price_source, trailing_sessions
from tradingagents.strategies.event_identity import canonical_event_key
from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaHistoricalSIPSource,
    CloseHistoryResult,
    LIQUIDITY_LOOKBACK_SESSIONS,
    MIN_EARNINGS_ACTIVE_BARS,
    MIN_EARNINGS_MEDIAN_20D_DOLLAR_VOL,
    MIN_EARNINGS_PRICE,
    LiquidityCheckResult,
    LiquidityMetrics,
)
from tradingagents.strategies.execution.price_source import (
    AlpacaSIPPriceSource,
    LiquidityCheckResult as PriceSourceLiquidityCheckResult,
    LiquidityMetrics as PriceSourceLiquidityMetrics,
)
from tradingagents.strategies.modules.admission import CandidatePopulation, admit_candidates
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy, _eps_surprise_magnitude
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    apply_cap_normalization,
    load_govt_contracts_crosswalk,
)
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.modules.weather_ag import WeatherAgStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, _StagingOutageAbort
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

SESSION = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)  # 17:00 ET


class TestAlpacaSIPLiquidityMetrics:
    def test_constants_and_real_tape_liquidity_isolation(self) -> None:
        assert PriceSourceLiquidityMetrics is LiquidityMetrics
        assert PriceSourceLiquidityCheckResult is LiquidityCheckResult
        assert (MIN_EARNINGS_PRICE, MIN_EARNINGS_MEDIAN_20D_DOLLAR_VOL, MIN_EARNINGS_ACTIVE_BARS, LIQUIDITY_LOOKBACK_SESSIONS) == (
            Decimal("5.00"), Decimal("1000000"), 19, 20
        )

        sessions_20 = trailing_sessions(SESSION, 20)
        captured: list[str] = []
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            orig = replay._handle_alpaca_bars

            def augment(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "data.alpaca.markets" or req.url.path != "/v2/stocks/bars":
                    return None
                captured.append(req.url.params.get("symbols", ""))
                doc = json.loads(orig(req, req.url.params).content.decode("utf-8"))
                syms = set(req.url.params.get("symbols", "").split(","))
                synth = {
                    "PENNY": [alpaca_bar(d, close=3.25, volume=1_000_000) for d in sessions_20],
                    "THIN": [alpaca_bar(d, close=20.0, volume=10_000) for d in sessions_20],
                    "SPARSE": [alpaca_bar(d, close=50.0, volume=100_000) for d in sessions_20[:18]],
                    "EDGE19": [alpaca_bar(d, close=5.0, volume=200_000) for d in sessions_20[:19]]
                    + [alpaca_bar(sessions_20[19], close=5.0, volume=0, trades=0)],
                    "CORRUPT": [{**alpaca_bar(sessions_20[0], close=50.0, volume=100_000), "c": "NaN"}],
                    "DUPDAY": [alpaca_bar(sessions_20[-1], close=50.0, volume=100_000)] * 20,
                }
                for tk, rows in synth.items():
                    if tk in syms:
                        doc["bars"][tk] = rows
                return json_resp(req, doc)

            replay.http_override = augment
            res = AlpacaSIPPriceSource(now=lambda: NOW).fetch_liquidity_metrics(
                ["aapl", "MSFT", "PFX", "PENNY", "THIN", "SPARSE", "EDGE19", "CORRUPT", "DUPDAY", "7203.T", "BRK/B"],
                SESSION,
            )

        assert res.provider_outage is False and len(captured) == 1
        sent = set(captured[0].split(","))
        assert "7203.T" not in sent and "BRK/B" not in sent
        assert all(res.metrics[tk].passes_liquidity_gate() for tk in ("AAPL", "MSFT", "EDGE19"))
        assert all(not res.metrics[tk].passes_liquidity_gate() for tk in ("PFX", "PENNY", "THIN", "SPARSE", "CORRUPT", "DUPDAY", "7203.T", "BRK/B"))
        assert res.metrics["EDGE19"].active_bars == 19 and res.metrics["DUPDAY"].active_bars == 1

    def test_outage_preclose_missing_creds_legacy_stub_and_chunking(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            replay.http_override = lambda req: json_resp(req, {"message": "err"}, status=500) if req.url.host == "data.alpaca.markets" else None
            assert AlpacaSIPPriceSource(now=lambda: NOW).fetch_liquidity_metrics(["AAPL"], SESSION) == LiquidityCheckResult({}, True)

        early_now = datetime(2026, 12, 8, 21, 10, tzinfo=timezone.utc)  # 16:10 ET (<15m delay)
        with RealWireReplay(session_date=SESSION.isoformat(), now=early_now) as replay:
            assert AlpacaSIPPriceSource(now=lambda: early_now).fetch_liquidity_metrics(["AAPL"], SESSION) == LiquidityCheckResult({}, True)
            assert replay.requests == []

        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            monkeypatch.delenv("ALPACA_API_KEY", raising=False)
            assert AlpacaSIPPriceSource(now=lambda: NOW).fetch_liquidity_metrics(["AAPL"], SESSION) == LiquidityCheckResult({}, True)
            assert replay.requests == []

        stub = SimpleNamespace(fetch_daily_bar=lambda *a, **kw: None)
        assert AlpacaSIPPriceSource(sip_source=stub, now=lambda: NOW).fetch_liquidity_metrics(["AAPL"], SESSION) is None  # type: ignore[arg-type]

        sessions_20 = trailing_sessions(SESSION, 20)
        chunks: list[int] = []
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def serve_many(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "data.alpaca.markets":
                    return None
                syms = req.url.params.get("symbols", "").split(",")
                chunks.append(len(syms))
                return json_resp(req, {"bars": {s: [alpaca_bar(d, close=25.0, volume=100_000) for d in sessions_20] for s in syms}, "next_page_token": None})

            replay.http_override = serve_many
            res = AlpacaHistoricalSIPSource().fetch_liquidity_metrics([f"SYM{i:03d}" for i in range(125)], SESSION, now=NOW)
        assert res.provider_outage is False and chunks == [100, 25] and len(res.metrics) == 125


class TestUpstreamAdmissionAndFiveStrategies:
    def test_admit_candidates_precedence_and_budget_preservation(self) -> None:
        meta = {"year": 2026, "quarter": 4}
        cands = [
            Candidate("BAD", "2026-12-08", "long", float("nan"), metadata=meta),
            Candidate("BLK", "2026-12-08", "long", 0.99, metadata=meta),
            Candidate("PRI", "2026-12-08", "long", 0.95, metadata=meta),
            Candidate("PFX", "2026-12-08", "long", 0.90, metadata=meta),
            Candidate("AAPL", "2026-12-08", "long", 0.80, metadata=meta),
            Candidate("MSFT", "2026-12-08", "long", 0.70, metadata=meta),
        ]
        pop = admit_candidates(
            "earnings_call", cands, budget=1,
            prior_event_keys={canonical_event_key("earnings_call", t, meta, SESSION) for t in ("PRI", "BLK")},
            blocked_tickers={"blk"},
            excluded_tickers={"pfx": "illiquid_or_untradable", "blk": "illiquid_or_untradable", "pri": "illiquid_or_untradable"},
        )
        assert isinstance(pop, CandidatePopulation) and [c.ticker for c in pop] == ["AAPL"]
        assert {r["ticker"]: r["reason"] for r in pop.admission_manifest["discovered"]} == {
            "BAD": "invalid_score", "BLK": "blocked_ticker", "PRI": "prior_evaluated",
            "PFX": "illiquid_or_untradable", "AAPL": "admitted", "MSFT": "analysis_budget",
        }

    def test_earnings_news_skip_and_10c_floor_via_real_wire(self) -> None:
        cal = {"earningsCalendar": [
            {"symbol": s, "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": act, "epsEstimate": est, "revenueActual": 20e9}
            for s, act, est in (("PRIOR1", 2.0, 1.0), ("FRESH1", 1.6, 1.0), ("PRIOR2", 1.5, 1.0), ("FRESH2", 1.4, 1.0), ("TINY", 0.04, 0.01))
        ]}
        queried: list[str] = []
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def fh_wire(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "api.finnhub.io":
                    return None
                if req.url.path.endswith("/calendar/earnings"):
                    return json_resp(req, cal)
                if req.url.path.endswith("/company-news"):
                    sym = req.url.params.get("symbol", "")
                    if sym in {"PRIOR1", "FRESH1", "PRIOR2", "FRESH2", "TINY"}:
                        queried.append(sym)
                        return json_resp(req, [{"id": 1001, "headline": f"{sym} beats Q4", "summary": "Strong.", "source": "Reuters", "url": f"https://x.invalid/{sym}", "datetime": int(NOW.timestamp()) - 3600}])
                    return json_resp(req, [])
                return json_resp(req, []) if req.url.path.endswith("/stock/peers") else None

            replay.http_override = fh_wire
            prior_keys = {canonical_event_key("earnings_call", s, {"year": 2026, "quarter": 4}, SESSION) for s in ("PRIOR1", "PRIOR2")}
            svc = DataAcquisitionService({"autoresearch": {"finnhub_acquisition": {"earnings_news_budget": 2}, "supply_chain_universe": ["AAPL"]}})
            fh_payload = svc.fetch_finnhub_data(SESSION.isoformat(), prior_earnings_event_keys=prior_keys)

        assert queried == ["FRESH1", "FRESH2"]
        assert fh_payload["coverage"]["earnings_news_skipped_prior"] == 2
        assert _eps_surprise_magnitude({"eps_actual": 0.04, "eps_estimate": 0.01}) == pytest.approx(0.12)
        assert _eps_surprise_magnitude({"epsActual": 0.04, "epsEstimate": 0.01}) == pytest.approx(0.12)

        strat = EarningsCallStrategy()
        pop = strat.screen({"finnhub": fh_payload}, SESSION.isoformat(), {"analysis_budget": 2, "prior_event_keys": prior_keys, "excluded_tickers": {"TINY": "illiquid_or_untradable"}})
        assert [c.ticker for c in pop] == ["FRESH1", "FRESH2"]
        reasons = {r["ticker"]: r["reason"] for r in pop.admission_manifest["discovered"]}
        assert reasons == {
            "PRIOR1": "prior_evaluated",
            "FRESH1": "admitted",
            "PRIOR2": "prior_evaluated",
            "FRESH2": "admitted",
            "TINY": "illiquid_or_untradable",
        }
        tiny = strat.screen({"finnhub": {"transcripts": [
            {"symbol": "TINY", "year": 2026, "quarter": 4, "eps_actual": 0.04, "eps_estimate": 0.01, "date": "2026-12-07"},
            {"symbol": "ZEROEST", "year": 2026, "quarter": 4, "eps_actual": 0.05, "eps_estimate": 0.0, "date": "2026-12-07"},
        ]}}, SESSION.isoformat(), {"analysis_budget": 4})
        assert [c.ticker for c in tiny] == ["TINY"] and tiny[0].metadata["eps_surprise_pct"] == 12.0

    def test_supply_chain_govt_commodity_and_weather_upstream_dedup(self) -> None:
        # Supply chain breaks alphabetical lockup across sessions.
        universe = ["AAPL", "AMD", "AMZN", "AVGO", "BA", "CAT"]
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def news_wire(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "api.finnhub.io":
                    return None
                if req.url.path.endswith("/company-news"):
                    sym = req.url.params.get("symbol", "")
                    return json_resp(req, [{"id": f"a-{sym}", "headline": f"{sym} faces chip shortage and port congestion", "summary": "Disruption.", "source": "Reuters", "url": f"https://x.invalid/{sym}", "datetime": int(NOW.timestamp()) - 7200}])
                return json_resp(req, {"earningsCalendar": []}) if req.url.path.endswith("/calendar/earnings") else json_resp(req, [])

            replay.http_override = news_wire
            fh = DataAcquisitionService({"autoresearch": {"supply_chain_universe": universe}}).fetch_finnhub_data(SESSION.isoformat())
        sc = SupplyChainStrategy()
        d1 = sc.screen({"finnhub": fh}, SESSION.isoformat(), {"analysis_budget": 4, "supply_chain_universe": universe})
        assert [c.ticker for c in d1] == ["AAPL", "AMD", "AMZN", "AVGO"]
        d2 = sc.screen({"finnhub": fh}, "2026-12-09", {"analysis_budget": 4, "supply_chain_universe": universe, "prior_event_keys": {r["event_key"] for r in d1.admission_manifest["admitted"]}})
        assert [c.ticker for c in d2] == ["BA", "CAT"]

        # Govt contracts breaks top-3 lockup + apply_cap_normalization honors prior & blocked.
        uei_items = list(load_govt_contracts_crosswalk()["verified_uei_issuers"].items())[:4]
        awards = [
            {"award_id": f"AWD-{i}", "award_key": f"CONT_{i}", "amount": float(5e8 - i * 5e7),
             "recipient_uei": uei, "recipient_name": info.get("legal_name", info["ticker"]),
             "recipient_identity_status": "native_award_verified", "base_obligation_date": "2026-12-05",
             "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
             "observed_at": NOW.isoformat()}
            for i, (uei, info) in enumerate(uei_items)
        ]
        gc_strat = GovtContractsStrategy()
        g1 = gc_strat.screen({"usaspending": {"data": {"contracts": awards}}}, SESSION.isoformat(), {"analysis_budget": 3})
        g2 = gc_strat.screen({"usaspending": {"data": {"contracts": awards}}}, "2026-12-09", {"analysis_budget": 3, "prior_event_keys": {r["event_key"] for r in g1.admission_manifest["admitted"]}})
        assert [c.ticker for c in g2] == [uei_items[3][1]["ticker"]]
        unb = gc_strat.screen({"usaspending": {"data": {"contracts": awards}}}, SESSION.isoformat(), {"analysis_budget": None})
        capped = apply_cap_normalization(unb, {info["ticker"]: 5e9 for _, info in uei_items}, budget=2,
                                         prior_event_keys={g1.admission_manifest["admitted"][0]["event_key"]},
                                         blocked_tickers={g1.admission_manifest["admitted"][1]["ticker"]})
        assert len(capped) == 2

        # Commodity macro & weather_ag (nested drought + scalar backcompat) wire through admit_candidates with 0 yfinance calls.
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            svc = DataAcquisitionService({}, price_source=real_price_source(NOW))
            cftc = svc.fetch_cftc_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())
            fred = svc.fetch_fred_data("2025-01-01", SESSION.isoformat())
            yf_data = svc.fetch_yfinance_data("2026-09-01", SESSION.isoformat())
            drought = svc.fetch_drought_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())
            noaa = svc.fetch_noaa_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())
            assert replay.yfinance_calls == []

        cftc_ext = {**cftc, "gold": {**cftc["gold"], "percentile": 0.92, "direction_signal": "short"}}
        cm = CommodityMacroStrategy()
        cm1 = cm.screen({"cftc": cftc_ext, "fred": fred}, SESSION.isoformat(), cm.get_default_params("3m"))
        assert any(c.ticker == "GLD" for c in cm1)
        cm2 = cm.screen({"cftc": cftc_ext, "fred": fred}, "2026-12-09", {**cm.get_default_params("3m"), "prior_event_keys": {r["event_key"] for r in cm1.admission_manifest["admitted"]}})
        assert list(cm2) == []

        drought_trig = {**drought, "composite_score": 1.8}
        d1_px = {tk: df.loc[:"2026-12-07"] for tk, df in yf_data["prices"].items()}
        d2_px = {tk: df.loc[:"2026-12-08"] for tk, df in yf_data["prices"].items()}
        wa = WeatherAgStrategy()
        wp = wa.get_default_params("30d")
        w1 = wa.screen({"yfinance": {"prices": d1_px}, "drought_monitor": drought_trig, "noaa": noaa, "usda": {}}, "2026-12-07", wp)
        assert len(w1) == 3 and all(any(x.startswith("DROUGHT:") for x in c.metadata["source_observation_ids"]) and not any(x.startswith("YFINANCE:") for x in c.metadata["source_observation_ids"]) for c in w1)
        w2 = wa.screen({"yfinance": {"prices": d2_px}, "drought_monitor": drought_trig, "noaa": noaa, "usda": {}}, "2026-12-08", {**wp, "prior_event_keys": {r["event_key"] for r in w1.admission_manifest["admitted"]}})
        assert len(w2) > 0 and not ({c.ticker for c in w1} & {c.ticker for c in w2})
        scalar_pop = wa.screen({"yfinance": {"prices": d2_px}, "drought_monitor": {"composite_score": 1.8, "states": {"IA": 1.8}}, "noaa": {}, "usda": {}}, "2026-12-08", wp)
        assert len(scalar_pop) == 3


class TestAlpacaSIPCloseHistoryProbes:
    def test_day1_ipo_absent_and_sip_outage_abort(self) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            res = real_price_source(NOW).fetch_close_history(["DAY1IPO"], date(2026, 9, 1), SESSION, now=NOW)
            assert replay.yfinance_calls == []
        assert res.provider_outage is False and res.closes == {} and res.missing == ("DAY1IPO",)

        runner = object.__new__(DailyRunner)
        runner.config = SimpleNamespace(portfolio_policy=SimpleNamespace(volatility_lookback_sessions=60, annualized_volatility_floor=0.15))
        runner.data_acquisition = DataAcquisitionService({})
        runner._price_source = SimpleNamespace(fetch_close_history=lambda *_a, **_kw: CloseHistoryResult(closes={}, missing=("DAY1IPO",), provider_outage=True))
        with pytest.raises(_StagingOutageAbort, match="provider_error"):
            runner._run_phase3b_candidate_volatility(SESSION, NOW, {"yfinance": {"prices": {}}}, {"3m": ([{"ticker": "DAY1IPO"}], {}, ())}, lambda *_a: None, lambda *_a: None)
