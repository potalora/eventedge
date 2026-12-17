"""Real-wire tests for SIP liquidity pre-filter, upstream dedup, and Yahoo IPO canary probe.

Uses ``RealWireReplay`` against genuine captured fixtures and market tape with
ZERO direct mocks of ``DataAcquisitionService`` or ``DailyRunner._screen_for_horizon``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaHistoricalSIPSource,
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
from tradingagents.strategies.modules.earnings_call import (
    EarningsCallStrategy,
    _eps_surprise_magnitude,
)
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    apply_cap_normalization,
)
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.modules.weather_ag import WeatherAgStrategy
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.event_identity import canonical_event_key
from tradingagents.strategies.orchestration.trading_calendar import previous_session

_ET = ZoneInfo("America/New_York")
SESSION = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc)  # 17:00 ET


def _trailing_sessions(end_session: date, count: int) -> list[date]:
    days = [end_session]
    cur = end_session
    for _ in range(count - 1):
        cur = previous_session(cur)
        days.append(cur)
    return sorted(days)


def _alpaca_bar(session: date, *, close: str, volume: int, trades: int = 250) -> dict[str, Any]:
    stamp = datetime.combine(session, time.min, _ET).astimezone(timezone.utc)
    return {
        "t": stamp.isoformat().replace("+00:00", "Z"),
        "o": close,
        "h": close,
        "l": close,
        "c": close,
        "v": volume,
        "n": trades,
    }


def _json_response(req: httpx.Request, payload: Any, *, status: int = 200) -> httpx.Response:
    body = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        content=body,
        request=req,
    )


# ---------------------------------------------------------------------------
# 1. Batched 20-Session Alpaca SIP Liquidity Pre-Filter (RealWireReplay)
# ---------------------------------------------------------------------------


class TestAlpacaSIPLiquidityMetrics:
    def test_price_source_reexports_liquidity_types(self) -> None:
        assert PriceSourceLiquidityMetrics is LiquidityMetrics
        assert PriceSourceLiquidityCheckResult is LiquidityCheckResult
        assert MIN_EARNINGS_PRICE == Decimal("5.00")
        assert MIN_EARNINGS_MEDIAN_20D_DOLLAR_VOL == Decimal("1000000")
        assert MIN_EARNINGS_ACTIVE_BARS == 19
        assert LIQUIDITY_LOOKBACK_SESSIONS == 20

    def test_real_tape_liquid_absent_penny_thin_and_malformed_symbol_isolation(self) -> None:
        sessions_20 = _trailing_sessions(SESSION, 20)
        captured_symbol_params: list[str] = []

        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            orig_handler = replay._handle_alpaca_bars

            def augment_bars(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "data.alpaca.markets" or req.url.path != "/v2/stocks/bars":
                    return None
                captured_symbol_params.append(req.url.params.get("symbols", ""))
                base_resp = orig_handler(req, req.url.params)
                doc = json.loads(base_resp.content.decode("utf-8"))
                req_syms = set(req.url.params.get("symbols", "").split(","))
                if "PENNY" in req_syms:
                    doc["bars"]["PENNY"] = [
                        _alpaca_bar(d, close="3.25", volume=1_000_000) for d in sessions_20
                    ]
                if "THIN" in req_syms:
                    doc["bars"]["THIN"] = [
                        _alpaca_bar(d, close="20.00", volume=10_000) for d in sessions_20
                    ]
                if "SPARSE" in req_syms:
                    # Only 18 active bars -> below 19/20 threshold
                    doc["bars"]["SPARSE"] = [
                        _alpaca_bar(d, close="50.00", volume=100_000) for d in sessions_20[:18]
                    ]
                if "EDGE19" in req_syms:
                    # 19 active bars + 1 zero-volume inactive row -> passes 19/20 gate
                    doc["bars"]["EDGE19"] = [
                        _alpaca_bar(d, close="5.00", volume=200_000) for d in sessions_20[:19]
                    ] + [_alpaca_bar(sessions_20[19], close="5.00", volume=0, trades=0)]
                if "CORRUPT" in req_syms:
                    # Malformed price on one bar -> isolates only CORRUPT without failing batch
                    doc["bars"]["CORRUPT"] = [
                        _alpaca_bar(sessions_20[0], close="NaN", volume=100_000)
                    ]
                if "DUPDAY" in req_syms:
                    # 20 duplicate rows of the same session -> deduplicated to active_bars=1
                    doc["bars"]["DUPDAY"] = [
                        _alpaca_bar(sessions_20[-1], close="50.00", volume=100_000)
                    ] * 20
                return _json_response(req, doc)

            replay.http_override = augment_bars
            source = AlpacaSIPPriceSource(now=lambda: NOW)
            result = source.fetch_liquidity_metrics(
                [
                    "aapl",
                    "MSFT",
                    "PFX",
                    "PENNY",
                    "THIN",
                    "SPARSE",
                    "EDGE19",
                    "CORRUPT",
                    "DUPDAY",
                    "7203.T",
                    "BRK/B",
                ],
                SESSION,
            )

        assert isinstance(result, LiquidityCheckResult)
        assert result.provider_outage is False
        assert len(captured_symbol_params) == 1
        sent_symbols = set(captured_symbol_params[0].split(","))
        # Malformed / foreign symbols must NEVER be sent to Alpaca
        assert "7203.T" not in sent_symbols
        assert "BRK/B" not in sent_symbols
        assert {"AAPL", "MSFT", "PFX", "PENNY", "THIN", "SPARSE", "EDGE19", "CORRUPT", "DUPDAY"} == sent_symbols

        # Real tape blue chips pass with Decimal precision
        for blue_chip in ("AAPL", "MSFT"):
            m = result.metrics[blue_chip]
            assert m.active_bars == 20
            assert m.window_sessions == 20
            assert isinstance(m.latest_close, Decimal) and m.latest_close >= Decimal("5.00")
            assert isinstance(m.median_dollar_volume, Decimal) and m.median_dollar_volume >= Decimal("1000000")
            assert m.passes_liquidity_gate() is True

        # Absent microcap PFX fails cleanly
        pfx = result.metrics["PFX"]
        assert pfx == LiquidityMetrics("PFX", 0, 20, None, None)
        assert pfx.passes_liquidity_gate() is False

        # < $5 penny stock fails
        penny = result.metrics["PENNY"]
        assert penny.active_bars == 20
        assert penny.latest_close == Decimal("3.25")
        assert penny.median_dollar_volume == Decimal("3250000.00")
        assert penny.passes_liquidity_gate() is False

        # < $1M median 20D dollar volume fails
        thin = result.metrics["THIN"]
        assert thin.active_bars == 20
        assert thin.latest_close == Decimal("20.00")
        assert thin.median_dollar_volume == Decimal("200000.00")
        assert thin.passes_liquidity_gate() is False

        # 18/20 active bars fails; 19/20 exact threshold passes
        assert result.metrics["SPARSE"].active_bars == 18
        assert result.metrics["SPARSE"].passes_liquidity_gate() is False
        edge19 = result.metrics["EDGE19"]
        assert edge19.active_bars == 19
        assert edge19.latest_close == Decimal("5.00")
        assert edge19.median_dollar_volume == Decimal("1000000.00")
        assert edge19.passes_liquidity_gate() is True

        # Malformed symbol row & foreign tickers isolated to active_bars=0 without poisoning batch
        assert result.metrics["CORRUPT"] == LiquidityMetrics("CORRUPT", 0, 20, None, None)
        assert result.metrics["7203.T"] == LiquidityMetrics("7203.T", 0, 20, None, None)
        assert result.metrics["BRK/B"] == LiquidityMetrics("BRK/B", 0, 20, None, None)
        assert result.metrics["DUPDAY"].active_bars == 1
        assert result.metrics["DUPDAY"].passes_liquidity_gate() is False

    def test_http_500_missing_creds_and_preclose_return_provider_outage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            replay.http_override = lambda req: (
                _json_response(req, {"message": "internal error"}, status=500)
                if req.url.host == "data.alpaca.markets"
                else None
            )
            source = AlpacaSIPPriceSource(now=lambda: NOW)
            outage = source.fetch_liquidity_metrics(["AAPL", "MSFT"], SESSION)
        assert outage == LiquidityCheckResult(metrics={}, provider_outage=True)

        # Pre-close (+15m delay not met) -> provider_outage=True without HTTP call
        early_now = datetime(2026, 12, 8, 21, 10, tzinfo=timezone.utc)  # 16:10 ET
        with RealWireReplay(session_date=SESSION.isoformat(), now=early_now) as replay:
            source = AlpacaSIPPriceSource(now=lambda: early_now)
            early = source.fetch_liquidity_metrics(["AAPL"], SESSION)
            assert replay.requests == []
        assert early == LiquidityCheckResult(metrics={}, provider_outage=True)

        # Missing credentials -> provider_outage=True without HTTP call
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            monkeypatch.delenv("ALPACA_API_KEY", raising=False)
            source = AlpacaSIPPriceSource(now=lambda: NOW)
            no_creds = source.fetch_liquidity_metrics(["AAPL"], SESSION)
            assert replay.requests == []
        assert no_creds == LiquidityCheckResult(metrics={}, provider_outage=True)

    def test_legacy_sip_stub_without_liquidity_method_returns_none(self) -> None:
        stub = SimpleNamespace(fetch_daily_bar=lambda *a, **kw: None)
        source = AlpacaSIPPriceSource(sip_source=stub, now=lambda: NOW)  # type: ignore[arg-type]
        assert source.fetch_liquidity_metrics(["AAPL"], SESSION) is None

    def test_chunks_over_100_symbols_cleanly(self) -> None:
        sessions_20 = _trailing_sessions(SESSION, 20)
        chunk_sizes: list[int] = []
        symbols = [f"SYM{i:03d}" for i in range(125)]

        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def serve_many(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "data.alpaca.markets":
                    return None
                req_syms = req.url.params.get("symbols", "").split(",")
                chunk_sizes.append(len(req_syms))
                bars = {
                    s: [_alpaca_bar(d, close="25.00", volume=100_000) for d in sessions_20]
                    for s in req_syms
                }
                return _json_response(req, {"bars": bars, "next_page_token": None})

            replay.http_override = serve_many
            res = AlpacaHistoricalSIPSource().fetch_liquidity_metrics(symbols, SESSION, now=NOW)

        assert res.provider_outage is False
        assert chunk_sizes == [100, 25]
        assert len(res.metrics) == 125
        assert all(m.passes_liquidity_gate() for m in res.metrics.values())


# ---------------------------------------------------------------------------
# 2. Canonical Admission Precedence & All 5 Strategies Upstream Dedup
# ---------------------------------------------------------------------------


class TestUpstreamAdmissionAndFiveStrategies:
    def test_admit_candidates_precedence_and_budget_preservation(self) -> None:
        c_nan = Candidate("BAD", "2026-12-08", "long", float("nan"), metadata={"year": 2026, "quarter": 4})
        c_blk = Candidate("BLK", "2026-12-08", "long", 0.99, metadata={"year": 2026, "quarter": 4})
        c_pri = Candidate("PRI", "2026-12-08", "long", 0.95, metadata={"year": 2026, "quarter": 4})
        c_ill = Candidate("PFX", "2026-12-08", "long", 0.90, metadata={"year": 2026, "quarter": 4})
        c_ok1 = Candidate("AAPL", "2026-12-08", "long", 0.80, metadata={"year": 2026, "quarter": 4})
        c_ok2 = Candidate("MSFT", "2026-12-08", "long", 0.70, metadata={"year": 2026, "quarter": 4})

        pri_key = canonical_event_key("earnings_call", "PRI", {"year": 2026, "quarter": 4}, SESSION)
        blk_key = canonical_event_key("earnings_call", "BLK", {"year": 2026, "quarter": 4}, SESSION)

        pop = admit_candidates(
            "earnings_call",
            [c_nan, c_blk, c_pri, c_ill, c_ok1, c_ok2],
            budget=1,
            # Put BLK in all three exclusion inputs to verify strict precedence
            prior_event_keys={pri_key, blk_key},
            blocked_tickers={"blk"},
            excluded_tickers={"pfx": "illiquid_or_untradable", "blk": "illiquid_or_untradable", "pri": "illiquid_or_untradable"},
        )
        assert isinstance(pop, CandidatePopulation)
        assert [c.ticker for c in pop] == ["AAPL"]
        reasons = {row["ticker"]: row["reason"] for row in pop.admission_manifest["discovered"]}
        assert reasons == {
            "BAD": "invalid_score",
            "BLK": "blocked_ticker",
            "PRI": "prior_evaluated",
            "PFX": "illiquid_or_untradable",
            "AAPL": "admitted",
            "MSFT": "analysis_budget",
        }
        assert len(pop.admission_manifest["discovered"]) == 6
        assert len(pop.admission_manifest["admitted"]) == 1
        assert len(pop.admission_manifest["excluded"]) == 5

    def test_earnings_call_finnhub_news_skip_and_10c_floor_via_real_wire(self) -> None:
        # 5 earnings events: #1 & #3 are prior-evaluated; budget=2 must fetch news ONLY for #2 and #4!
        calendar = {
            "earningsCalendar": [
                {"symbol": "PRIOR1", "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": 2.00, "epsEstimate": 1.00, "revenueActual": 50e9},
                {"symbol": "FRESH1", "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": 1.60, "epsEstimate": 1.00, "revenueActual": 40e9},
                {"symbol": "PRIOR2", "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": 1.50, "epsEstimate": 1.00, "revenueActual": 30e9},
                {"symbol": "FRESH2", "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": 1.40, "epsEstimate": 1.00, "revenueActual": 20e9},
                # Microcap 1-cent estimate beat by 3 cents -> $0.10 floor caps surprise at 30% (NOT 300%!)
                {"symbol": "TINY", "date": "2026-12-07", "year": 2026, "quarter": 4, "epsActual": 0.04, "epsEstimate": 0.01, "revenueActual": 1e7},
            ]
        }
        queried_earnings_news: list[str] = []

        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def finnhub_wire(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "api.finnhub.io":
                    return None
                if req.url.path.endswith("/calendar/earnings"):
                    return _json_response(req, calendar)
                if req.url.path.endswith("/company-news"):
                    sym = req.url.params.get("symbol", "")
                    if sym in {"PRIOR1", "FRESH1", "PRIOR2", "FRESH2", "TINY"}:
                        queried_earnings_news.append(sym)
                        return _json_response(
                            req,
                            [
                                {
                                    "id": 1001,
                                    "headline": f"{sym} beats Q4 guidance",
                                    "summary": "Strong revenue growth.",
                                    "source": "Reuters",
                                    "url": f"https://example.invalid/{sym}",
                                    "datetime": int(NOW.timestamp()) - 3600,
                                }
                            ],
                        )
                    return _json_response(req, [])
                if req.url.path.endswith("/stock/peers"):
                    return _json_response(req, [])
                return None

            replay.http_override = finnhub_wire

            prior_keys = {
                canonical_event_key("earnings_call", "PRIOR1", {"year": 2026, "quarter": 4}, SESSION),
                canonical_event_key("earnings_call", "PRIOR2", {"year": 2026, "quarter": 4}, SESSION),
            }
            svc = DataAcquisitionService(
                {
                    "autoresearch": {
                        "finnhub_acquisition": {"earnings_news_budget": 2},
                        "supply_chain_universe": ["AAPL"],
                    }
                }
            )
            finnhub_payload = svc.fetch_finnhub_data(
                SESSION.isoformat(), prior_earnings_event_keys=prior_keys
            )

            # Verify 1-arg fetcher_overrides in fetch_all_data never raises TypeError!
            override_calls: list[str] = []
            all_override = svc.fetch_all_data(
                "2026-11-01",
                SESSION.isoformat(),
                needed_sources={"finnhub"},
                fetcher_overrides={"finnhub": lambda d: (override_calls.append(d), {"transcripts": []})[1]},
                prior_earnings_event_keys=prior_keys,
            )
            assert override_calls == [SESSION.isoformat()]
            assert "error" not in all_override["finnhub"]

        # News calls MUST go ONLY to FRESH1 and FRESH2 — ZERO calls for PRIOR1, PRIOR2, or TINY!
        assert queried_earnings_news == ["FRESH1", "FRESH2"]
        assert finnhub_payload["coverage"]["earnings_discovered"] == 5
        assert finnhub_payload["coverage"]["earnings_news_queried"] == 2
        assert finnhub_payload["coverage"]["earnings_news_skipped_prior"] == 2
        assert finnhub_payload["coverage"]["earnings_emitted"] == 5

        # Unconditional $0.10 denominator floor in BOTH snake_case and camelCase
        assert _eps_surprise_magnitude({"eps_actual": 0.04, "eps_estimate": 0.01}) == pytest.approx(0.30)
        assert _eps_surprise_magnitude({"epsActual": 0.04, "epsEstimate": 0.01}) == pytest.approx(0.30)

        # Strategy screen preserves prior_evaluated in discovered, excludes illiquid TINY, admits FRESH1+FRESH2
        strat = EarningsCallStrategy()
        pop = strat.screen(
            {"finnhub": finnhub_payload},
            SESSION.isoformat(),
            {
                "analysis_budget": 2,
                "prior_event_keys": prior_keys,
                "excluded_tickers": {"TINY": "illiquid_or_untradable"},
            },
        )
        assert [c.ticker for c in pop] == ["FRESH1", "FRESH2"]
        reasons = {r["ticker"]: r["reason"] for r in pop.admission_manifest["discovered"]}
        assert reasons == {
            "PRIOR1": "prior_evaluated",
            "FRESH1": "admitted",
            "PRIOR2": "prior_evaluated",
            "FRESH2": "admitted",
            "TINY": "illiquid_or_untradable",
        }
        # Verify screen() also applied $0.10 floor (30.0%, NOT 300.0%) and preserved eps_estimate != 0.0 guard
        tiny_only = strat.screen(
            {
                "finnhub": {
                    "transcripts": [
                        {"symbol": "TINY", "year": 2026, "quarter": 4, "eps_actual": 0.04, "eps_estimate": 0.01, "date": "2026-12-07"},
                        {"symbol": "ZEROEST", "year": 2026, "quarter": 4, "eps_actual": 0.05, "eps_estimate": 0.0, "date": "2026-12-07"},
                    ]
                }
            },
            SESSION.isoformat(),
            {"analysis_budget": 4},
        )
        assert [c.ticker for c in tiny_only] == ["TINY"]
        assert tiny_only[0].metadata["eps_surprise_pct"] == 30.0

    def test_supply_chain_breaks_alphabetical_lockup_across_sessions(self) -> None:
        universe = ["AAPL", "AMD", "AMZN", "AVGO", "BA", "CAT"]
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            def news_wire(req: httpx.Request) -> httpx.Response | None:
                if req.url.host != "api.finnhub.io":
                    return None
                if req.url.path.endswith("/calendar/earnings"):
                    return _json_response(req, {"earningsCalendar": []})
                if req.url.path.endswith("/company-news"):
                    sym = req.url.params.get("symbol", "")
                    return _json_response(
                        req,
                        [
                            {
                                "id": f"art-{sym}-1",
                                "headline": f"{sym} faces chip shortage and port congestion",
                                "summary": "Major supply chain disruption reported.",
                                "source": "Reuters",
                                "url": f"https://example.invalid/{sym}",
                                "datetime": int(NOW.timestamp()) - 7200,
                            }
                        ],
                    )
                if req.url.path.endswith("/stock/peers"):
                    return _json_response(req, [])
                return None

            replay.http_override = news_wire
            svc = DataAcquisitionService({"autoresearch": {"supply_chain_universe": universe}})
            finnhub_data = svc.fetch_finnhub_data(SESSION.isoformat())

        strat = SupplyChainStrategy()
        day1 = strat.screen(
            {"finnhub": finnhub_data},
            SESSION.isoformat(),
            {"analysis_budget": 4, "supply_chain_universe": universe},
        )
        assert [c.ticker for c in day1] == ["AAPL", "AMD", "AMZN", "AVGO"]
        day1_keys = {row["event_key"] for row in day1.admission_manifest["admitted"]}

        day2 = strat.screen(
            {"finnhub": finnhub_data},
            "2026-12-09",
            {
                "analysis_budget": 4,
                "supply_chain_universe": universe,
                "prior_event_keys": day1_keys,
            },
        )
        assert [c.ticker for c in day2] == ["BA", "CAT"]
        assert len(day2.admission_manifest["discovered"]) == 6
        day2_reasons = {r["ticker"]: r["reason"] for r in day2.admission_manifest["discovered"]}
        for tk in ("AAPL", "AMD", "AMZN", "AVGO"):
            assert day2_reasons[tk] == "prior_evaluated"

    def test_govt_contracts_breaks_top3_lockup_in_screen_and_apply_cap_norm(self) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW):
            svc = DataAcquisitionService({})
            usa = svc.fetch_usaspending_data(SESSION.isoformat())

        contracts = usa["data"]["contracts"]
        assert len(contracts) >= 1
        # Build 4 verified awards by cloning the real captured verified LMT/GD/NOC/RTX awards
        verified_base = [c for c in contracts if c.get("recipient_uei")][:1]
        assert verified_base
        template = verified_base[0]
        # Load 4 distinct verified UEIs from the real crosswalk so issuer attribution is 100% real
        from tradingagents.strategies.modules.govt_contracts import load_govt_contracts_crosswalk

        cw = load_govt_contracts_crosswalk()
        uei_items = list(cw["verified_uei_issuers"].items())[:4]
        awards = []
        market_caps: dict[str, float] = {}
        for idx, (uei, info) in enumerate(uei_items):
            awards.append(
                {
                    **template,
                    "award_id": f"AWD-2026-{idx}",
                    "award_key": f"CONT_AWD_KEY_{idx}",
                    "amount": float(500_000_000 - idx * 50_000_000),
                    "recipient_uei": uei,
                    "recipient_name": info.get("legal_name", info["ticker"]),
                    "parent_recipient_uei": "",
                    "parent_recipient_name": "",
                    "recipient_identity_status": "native_award_verified",
                    "base_obligation_date": "2026-12-05",
                    "observed_at": NOW.isoformat(),
                }
            )
            market_caps[info["ticker"]] = 5_000_000_000.0

        strat = GovtContractsStrategy()
        day1 = strat.screen(
            {"usaspending": {"data": {"contracts": awards}}},
            SESSION.isoformat(),
            {"analysis_budget": 3},
        )
        assert len(day1) == 3
        day1_keys = {row["event_key"] for row in day1.admission_manifest["admitted"]}
        expected_fourth = uei_items[3][1]["ticker"]

        day2 = strat.screen(
            {"usaspending": {"data": {"contracts": awards}}},
            "2026-12-09",
            {"analysis_budget": 3, "prior_event_keys": day1_keys},
        )
        assert [c.ticker for c in day2] == [expected_fourth]
        assert len(day2.admission_manifest["discovered"]) == 4

        # Also verify apply_cap_normalization honors prior_event_keys & blocked_tickers
        unbounded = strat.screen(
            {"usaspending": {"data": {"contracts": awards}}},
            SESSION.isoformat(),
            {"analysis_budget": None},
        )
        capped = apply_cap_normalization(
            unbounded,
            market_caps,
            budget=2,
            prior_event_keys={day1.admission_manifest["admitted"][0]["event_key"]},
            blocked_tickers={day1.admission_manifest["admitted"][1]["ticker"]},
        )
        assert len(capped) == 2
        cap_reasons = {r["ticker"]: r["reason"] for r in capped.admission_manifest["discovered"]}
        assert cap_reasons[day1.admission_manifest["admitted"][0]["ticker"]] == "prior_evaluated"
        assert cap_reasons[day1.admission_manifest["admitted"][1]["ticker"]] == "blocked_ticker"

    def test_commodity_macro_wires_through_admit_candidates_with_real_wire(self) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW):
            svc = DataAcquisitionService({})
            cftc = svc.fetch_cftc_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())
            fred = svc.fetch_fred_data("2025-01-01", SESSION.isoformat())

        # Guarantee at least one extreme commodity using real report_id/window_end from captured CFTC
        assert "gold" in cftc
        cftc_extreme = dict(cftc)
        cftc_extreme["gold"] = {
            **cftc["gold"],
            "percentile": 0.92,
            "direction_signal": "short",
        }
        strat = CommodityMacroStrategy()
        params = strat.get_default_params("3m")
        day1 = strat.screen({"cftc": cftc_extreme, "fred": fred}, SESSION.isoformat(), params)
        assert isinstance(day1, CandidatePopulation)
        assert any(c.ticker == "GLD" for c in day1)
        day1_keys = {row["event_key"] for row in day1.admission_manifest["admitted"]}

        day2 = strat.screen(
            {"cftc": cftc_extreme, "fred": fred},
            "2026-12-09",
            {**params, "prior_event_keys": day1_keys},
        )
        assert isinstance(day2, CandidatePopulation)
        assert list(day2) == []
        assert len(day2.admission_manifest["discovered"]) == len(day1)
        assert all(
            row["reason"] == "prior_evaluated"
            for row in day2.admission_manifest["excluded"]
        )

    def test_weather_ag_stable_event_key_with_nested_drought_and_scalar_backcompat(self) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW):
            svc = DataAcquisitionService({})
            yf_data = svc.fetch_yfinance_data("2026-09-01", SESSION.isoformat())
            drought = svc.fetch_drought_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())
            noaa = svc.fetch_noaa_data(SESSION.isoformat(), vintage_as_of=SESSION.isoformat())

        # Ensure drought composite triggers gate cleanly while keeping genuine nested state observation_date
        drought_trigger = {**drought, "composite_score": 1.8}
        assert isinstance(drought_trigger["states"], dict)
        assert any(
            isinstance(v, dict) and v.get("observation_date")
            for v in drought_trigger["states"].values()
        )

        # Slice Day 1 prices through 2026-12-07 and Day 2 prices through 2026-12-08 (different YFINANCE window_end!)
        day1_prices = {tk: df.loc[:"2026-12-07"] for tk, df in yf_data["prices"].items()}
        day2_prices = {tk: df.loc[:"2026-12-08"] for tk, df in yf_data["prices"].items()}

        strat = WeatherAgStrategy()
        params = strat.get_default_params("30d")
        day1 = strat.screen(
            {"yfinance": {"prices": day1_prices}, "drought_monitor": drought_trigger, "noaa": noaa, "usda": {}},
            "2026-12-07",
            params,
        )
        assert len(day1) == 3
        # No YFINANCE date contamination in source_observation_ids!
        for cand in day1:
            obs_ids = cand.metadata["source_observation_ids"]
            assert any(item.startswith("DROUGHT:") for item in obs_ids)
            assert not any(item.startswith("YFINANCE:") for item in obs_ids)

        day1_keys = {row["event_key"] for row in day1.admission_manifest["admitted"]}
        day1_tickers = {c.ticker for c in day1}

        # On Day 2 with advanced YFINANCE date but SAME weekly drought map, Day 1's top 3 dedup cleanly!
        day2 = strat.screen(
            {"yfinance": {"prices": day2_prices}, "drought_monitor": drought_trigger, "noaa": noaa, "usda": {}},
            "2026-12-08",
            {**params, "prior_event_keys": day1_keys},
        )
        assert len(day2) > 0
        assert not (day1_tickers & {c.ticker for c in day2})
        day2_reasons = {r["ticker"]: r["reason"] for r in day2.admission_manifest["discovered"]}
        for tk in day1_tickers:
            assert day2_reasons[tk] == "prior_evaluated"

        # Scalar-float states backcompat (SyntheticMarket shape) must NEVER raise TypeError
        scalar_pop = strat.screen(
            {
                "yfinance": {"prices": day2_prices},
                "drought_monitor": {"composite_score": 1.8, "states": {"IA": 1.8, "IL": 1.4}},
                "noaa": {},
                "usda": {},
            },
            "2026-12-08",
            params,
        )
        assert len(scalar_pop) == 3
        assert all(
            any(item.startswith("YFINANCE:") for item in c.metadata["source_observation_ids"])
            for c in scalar_pop
        )


# ---------------------------------------------------------------------------
# 3. DataAcquisitionService.fetch_missing_prices Day-1 IPO Canary Probe
# ---------------------------------------------------------------------------


class TestYahooDay1IPOCanaryProbe:
    def test_day1_ipo_absent_symbol_isolated_when_canary_is_live(self) -> None:
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            svc = DataAcquisitionService({})
            with pytest.raises(SourceFetchError) as exc_info:
                svc.fetch_missing_prices(
                    ["DAY1IPO"],
                    "2026-09-01",
                    "2026-12-09",
                    strict=True,
                    canary_ticker="SPY",
                )
        assert exc_info.value.reason_code == "invalid_response"
        assert exc_info.value.failed_operations == {"DAY1IPO": "invalid_response"}
        assert len(replay.yfinance_calls) == 2
        assert replay.yfinance_calls[0]["tickers"] == ["DAY1IPO"]
        assert replay.yfinance_calls[1]["tickers"] == ["DAY1IPO", "SPY"]

    def test_true_yahoo_outage_fails_closed_when_canary_also_empty(self) -> None:
        # Date window outside captured tape -> BOTH initial call and canary probe return empty!
        with RealWireReplay(session_date=SESSION.isoformat(), now=NOW) as replay:
            svc = DataAcquisitionService({})
            with pytest.raises(SourceFetchError) as exc_info:
                svc.fetch_missing_prices(
                    ["DAY1IPO"],
                    "2020-01-01",
                    "2020-02-01",
                    strict=True,
                    canary_ticker="SPY",
                )
        assert exc_info.value.reason_code == "invalid_response"
        assert exc_info.value.failed_operations == {}
        assert len(replay.yfinance_calls) == 2
        assert replay.yfinance_calls[0]["tickers"] == ["DAY1IPO"]
        assert replay.yfinance_calls[1]["tickers"] == ["DAY1IPO", "SPY"]

    def test_virtual_source_nonraising_partial_df_and_transient_recovery(self) -> None:
        dates = pd.bdate_range("2026-10-01", periods=30)
        spy_cols = {
            ("Open", "SPY"): [500.0] * 30,
            ("High", "SPY"): [505.0] * 30,
            ("Low", "SPY"): [495.0] * 30,
            ("Close", "SPY"): [502.0] * 30,
            ("Volume", "SPY"): [1_000_000.0] * 30,
        }
        good_target_cols = {
            ("Open", "RECOVER"): [25.0] * 30,
            ("High", "RECOVER"): [26.0] * 30,
            ("Low", "RECOVER"): [24.0] * 30,
            ("Close", "RECOVER"): [25.5] * 30,
            ("Volume", "RECOVER"): [500_000.0] * 30,
        }

        class _PartialOnlyYFinance(YFinanceSource):
            def __init__(self, mode: str) -> None:
                super().__init__()
                self.mode = mode
                self.calls: list[list[str]] = []

            def fetch_prices(self, tickers: list[str], start: str, end: str) -> pd.DataFrame:
                self.calls.append(list(tickers))
                if len(self.calls) == 1:
                    return pd.DataFrame()
                if self.mode == "canary_only":
                    df = pd.DataFrame(spy_cols, index=dates)
                    df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
                    return df
                df = pd.DataFrame({**spy_cols, **good_target_cols}, index=dates)
                df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
                return df

        # Case A: non-raising partial DF with usable canary & missing target -> isolated failed_operations
        src_partial = _PartialOnlyYFinance("canary_only")
        svc_partial = DataAcquisitionService(
            {}, registry=SimpleNamespace(get=lambda name: src_partial if name == "yfinance" else None)
        )
        with pytest.raises(SourceFetchError) as exc_info:
            svc_partial.fetch_missing_prices(
                ["DAY1IPO"], "2026-10-01", "2026-12-08", strict=True, canary_ticker="SPY"
            )
        assert exc_info.value.failed_operations == {"DAY1IPO": "invalid_response"}
        assert src_partial.calls == [["DAY1IPO"], ["DAY1IPO", "SPY"]]

        # Case B: transient blip recovers on probe -> populates price_cache & succeeds
        src_recover = _PartialOnlyYFinance("both_valid")
        svc_recover = DataAcquisitionService(
            {}, registry=SimpleNamespace(get=lambda name: src_recover if name == "yfinance" else None)
        )
        recovered = svc_recover.fetch_missing_prices(
            ["RECOVER"], "2026-10-01", "2026-12-08", strict=True, canary_ticker="SPY"
        )
        assert "RECOVER" in recovered and "RECOVER" in svc_recover.price_cache
        assert len(recovered["RECOVER"]) == 30
        assert src_recover.calls == [["RECOVER"], ["RECOVER", "SPY"]]
