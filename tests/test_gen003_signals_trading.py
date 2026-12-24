"""Consolidated regression tests for signals, strategy modules, PortfolioCommittee, PortfolioPolicy, and ExecutionBridge."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from tests.helpers.pipeline_harness import make_market_bar
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.data_sources import award_identity
from tradingagents.strategies.execution import Fill, OrderIntent, SignalRecord
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import (
    EarningsCallStrategy, _liquidity_metric, earnings_priority_key, prioritize_earnings_candidates,
)
from tradingagents.strategies.modules.govt_contracts import (
    CROSSWALK_SHA256, DEFAULT_CROSSWALK_PATH, load_govt_contracts_crosswalk, resolve_govt_contract_issuer,
)
from tradingagents.strategies.modules.supply_chain import (
    DEFAULT_SUPPLY_CHAIN_UNIVERSE, SupplyChainStrategy, get_supply_chain_universe,
)
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, WeatherAgStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PolicyPosition, PortfolioPolicy, PortfolioPolicyConfig, PortfolioRiskContext, build_portfolio_risk_context,
)
from tradingagents.strategies.trading_calendar import session_open

UTC = timezone.utc
FRIDAY, MONDAY = date(2026, 7, 31), date(2026, 8, 3)


class _TrimAwareLedger(PortfolioLedger):
    """Test subclass mirroring trimmed-entry _validate_fill contract (imported by test_pr3_*)."""

    def _validate_fill(self, intent: OrderIntent, fill: Fill) -> None:
        if intent.price_rule == "next_session_open" and intent.side in {"buy", "short"} and 0 < fill.quantity < intent.requested_qty:
            super()._validate_fill(replace(intent, requested_qty=fill.quantity), fill)
            return
        super()._validate_fill(intent, fill)


def _risk_ctx(size: str = "50k", *, portfolio_value: float | None = None, cash: float | None = None, pending_positions: tuple[PolicyPosition, ...] = (), sectors: dict[str, str] | None = None, vol: dict[str, float] | None = None, borrow_available: dict[str, bool] | None = None, margin_used: float = 0.0, cfg: PortfolioPolicyConfig | None = None, **kwargs) -> PortfolioRiskContext:
    profile = SIZE_PROFILES[size]
    pol_cfg = cfg or PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy)
    pv = profile.total_capital if portfolio_value is None else portfolio_value
    return PortfolioRiskContext(
        pv, pv if cash is None else cash, (), pending_positions,
        sectors if sectors is not None else {"MSFT": "Technology"},
        vol if vol is not None else {"MSFT": 0.15},
        {}, {}, borrow_available or {}, margin_used, frozenset(), pol_cfg, **kwargs,
    )


def test_active_strategies_have_no_openbb_or_retired_sources() -> None:
    strategies = get_paper_trade_strategies()
    assert len(strategies) == 5
    for strat in strategies:
        assert not ({"openbb", "regulations", "commodity_futures_curves"} & set(strat.data_sources))
        assert not hasattr(strat, "get_universe")


def test_earnings_call_prioritization_camelcase_revenue_ties_meets_and_exit_guards() -> None:
    events = [
        {"symbol": "AAAA", "year": 2026, "quarter": 3, "eps_actual": 1.05, "eps_estimate": 1.00, "market_cap": 1e9, "transcript_text": "Modest beat", "news_count": 3},
        {"symbol": "ZBRA", "year": 2026, "quarter": 3, "eps_actual": 2.90, "eps_estimate": 2.00, "market_cap": 20e9, "transcript_text": "", "news_count": 0},
        {"symbol": "MSFT", "year": 2026, "quarter": 3, "eps_actual": 3.45, "eps_estimate": 3.00, "market_cap": 3e12, "transcript_text": "", "news_count": 0},
        {"symbol": "AAPL", "year": 2026, "quarter": 3, "eps_actual": 1.15, "eps_estimate": 1.00, "market_cap": 2e12, "transcript_text": "", "news_count": 0},
    ]
    assert [e["symbol"] for e in prioritize_earnings_candidates(events)] == ["ZBRA", "MSFT", "AAPL", "AAAA"]
    assert [e["symbol"] for e in prioritize_earnings_candidates(reversed(events))] == ["ZBRA", "MSFT", "AAPL", "AAAA"]

    strat = EarningsCallStrategy()
    admitted = strat.screen({"finnhub": {"transcripts": events}}, "2026-10-15", {"analysis_budget": 2})
    assert [c.ticker for c in admitted] == ["ZBRA", "MSFT"]
    assert admitted[0].metadata["evidence_mode"] == "numeric_surprise_only" and admitted[0].metadata["needs_llm_analysis"] is False
    assert admitted[0].metadata["news_count"] == 0 and admitted[0].metadata["has_news_text"] is False and admitted[0].raw_signal_score == admitted[0].score > 0.9

    # CamelCase fallback, consistent scale, revenue tiebreak, metadata preservation
    trans = {"symbol": "TRANS", "year": 2026, "quarter": 3, "eps_actual": 1.40, "eps_estimate": 1.00, "eps_surprise_pct": 0.40, "transcript_text": ""}
    fallb = {"symbol": "FALLB", "year": 2026, "quarter": 3, "epsActual": 1.20, "epsEstimate": 1.00}
    assert [r["symbol"] for r in prioritize_earnings_candidates([trans, fallb])] == ["TRANS", "FALLB"]
    mixed = strat.screen({"finnhub": {"transcripts": [trans], "earnings_calendar": [fallb]}}, "2026-10-15", {"analysis_budget": 4})
    assert [c.ticker for c in mixed] == ["TRANS", "FALLB"] and (mixed[1].metadata["eps_actual"], mixed[1].metadata["eps_estimate"], mixed[1].metadata["eps_surprise_pct"]) == (1.20, 1.00, 20.0)

    assert _liquidity_metric({"revenue_estimate": 5_000_000.0}) == 5_000_000.0
    low_rev = {"symbol": "AAAA", "date": "2026-10-15", "year": 2026, "quarter": 3, "epsActual": 1.20, "epsEstimate": 1.00, "revenue_estimate": 100e6, "avgVolume": 200e3}
    high_rev = {"symbol": "ZZZZ", "date": "2026-10-15", "year": 2026, "quarter": 3, "epsActual": 1.20, "epsEstimate": 1.00, "revenueActual": 5e9, "marketCap": 250e9}
    tied = strat.screen({"finnhub": {"earnings_calendar": [low_rev, high_rev]}}, "2026-10-15", {"analysis_budget": 2})
    assert [c.ticker for c in tied] == ["ZZZZ", "AAAA"] and tied[0].metadata["revenueActual"] == 5e9 and tied[0].metadata["marketCap"] == 250e9
    assert tied[1].metadata["revenue_estimate"] == 100e6 and tied[1].metadata["avgVolume"] == 200e3

    # Exact inline EPS meets: skipped without news (never evicts news_only); preserved with news after nonzero surprises
    meet0 = {"symbol": "MEET", "date": "2026-10-15", "year": 2026, "quarter": 3, "eps_actual": 1.0, "eps_estimate": 1.0, "transcript_text": "", "news_count": 0}
    cal0 = {"symbol": "CALM", "date": "2026-10-15", "year": 2026, "quarter": 3, "epsActual": 2.5, "epsEstimate": 2.5}
    news_only = {"symbol": "NEWS", "date": "2026-10-15", "year": 2026, "quarter": 3, "transcript_text": "Raised guidance.", "news_count": 2}
    assert strat.screen({"finnhub": {"transcripts": [meet0], "earnings_calendar": [cal0]}}, "2026-10-15", {"analysis_budget": 4}) == []
    under = strat.screen({"finnhub": {"transcripts": [meet0, news_only], "earnings_calendar": [cal0]}}, "2026-10-15", {"analysis_budget": 1})
    assert [c.ticker for c in under] == ["NEWS"] and under[0].metadata["evidence_mode"] == "news_only" and under[0].metadata["needs_llm_analysis"] is True

    meet_n = {"symbol": "MEETN", "date": "2026-10-15", "year": 2026, "quarter": 3, "eps_actual": 1.0, "eps_estimate": 1.0, "market_cap": 900e9, "transcript_text": "Restructuring.", "news_count": 1}
    beat = {"symbol": "BEAT", "date": "2026-10-15", "year": 2026, "quarter": 3, "eps_actual": 1.05, "eps_estimate": 1.0, "market_cap": 1e9, "transcript_text": "", "news_count": 0}
    assert earnings_priority_key(beat)[0] == 0 and earnings_priority_key(meet_n)[0] == 1 and earnings_priority_key(beat) < earnings_priority_key(meet_n)
    ad2 = strat.screen({"finnhub": {"transcripts": [meet_n, beat]}}, "2026-10-15", {"analysis_budget": 2})
    assert [c.ticker for c in ad2] == ["BEAT", "MEETN"] and (ad2[1].direction, ad2[1].score, ad2[1].metadata["signal_tier"], ad2[1].metadata["eps_surprise_pct"]) == ("long", 0.5, "paper_only", 0.0)

    # Non-positive entry_price guard
    assert strat.check_exit("AAPL", 0.0, 100.0, 5, {}, {}) == (False, "") and strat.check_exit("AAPL", -10.0, 100.0, 5, {}, {}) == (False, "")
    assert strat.check_exit("AAPL", 0.0, 100.0, 20, {}, {}) == (True, "hold_period") and strat.check_exit("AAPL", 100.0, 94.0, 5, {}, {}, direction="long") == (False, "") and strat.check_exit("AAPL", 100.0, 87.0, 5, {}, {}, direction="long") == (True, "stop_loss")


def test_supply_chain_govt_weather_and_commodity_strategy_contracts(tmp_path: Path) -> None:
    # Supply chain exits, universe, None fields
    sc = SupplyChainStrategy()
    p = sc.get_default_params("30d")
    assert sc.check_exit("AAPL", 100.0, 91.0, 5, p, {}, direction="long") == (True, "stop_loss")
    assert sc.check_exit("AAPL", 100.0, 109.0, 5, p, {}, direction="long") == (True, "take_profit")
    assert sc.check_exit("AAPL", 100.0, 109.0, 5, p, {}, direction="short") == (True, "stop_loss")
    assert sc.check_exit("AAPL", 100.0, 91.0, 5, p, {}, direction="short") == (True, "take_profit")
    assert sc.check_exit("AAPL", 100.0, 95.0, 5, p, {}, direction="long") == (False, "")
    assert len(DEFAULT_SUPPLY_CHAIN_UNIVERSE) >= 20 and {"AAPL", "TSLA", "NVDA", "AMZN", "BA", "CAT", "DE"} <= set(DEFAULT_SUPPLY_CHAIN_UNIVERSE)
    assert "GOOGL" not in DEFAULT_SUPPLY_CHAIN_UNIVERSE and "GOOG" not in DEFAULT_SUPPLY_CHAIN_UNIVERSE
    assert p["supply_chain_universe"] == list(DEFAULT_SUPPLY_CHAIN_UNIVERSE) and get_supply_chain_universe({"supply_chain_universe": ["hon", "GE", "HON"]}) == ["HON", "GE"]
    cands = sc.screen({"finnhub": {"disruption_news": [{"symbol": None, "headline": "Port strike", "summary": None, "url": "https://example.com/0"}, {"symbol": "AAPL", "headline": "Semiconductor shortage slows assembly", "summary": None, "source": None, "url": "https://example.com/1", "published_at": "2026-10-09T12:00:00+00:00"}], "supply_chains": {}}}, "2026-10-09", {"analysis_budget": 4})
    assert [c.ticker for c in cands] == ["AAPL"] and cands[0].metadata["summary"] == "" and cands[0].metadata["source"] == ""

    # Commodity macro: None news fields + ignores retired regulations, uses Finnhub catalyst
    assert CommodityMacroStrategy._scan_catalysts("gold", {"finnhub": {"news": None, "disruption_news": None}}) is False
    assert CommodityMacroStrategy._scan_catalysts("gold", {"finnhub": {"news": None, "disruption_news": [{"headline": None}, {"headline": "Gold hits record high"}]}}) is True
    cm = CommodityMacroStrategy()
    cot = {"gold": {"net_position": 100_000, "percentile": 0.92, "direction_signal": "short", "report_id": "CFTC:gold:2026-03-27", "window_end": "2026-03-27"}}
    fred = {"VIXCLS": {pd.Timestamp("2026-03-27"): 22.0}}
    w_reg = cm.screen({"cftc": cot, "fred": fred, "regulations": {"results": [{"title": "gold rule"}]}, "finnhub": {}}, "2026-04-01", cm.get_default_params("3m"))
    w_fh = cm.screen({"cftc": cot, "fred": fred, "finnhub": {"news": [{"headline": "Major gold supply squeeze reported"}]}}, "2026-04-01", cm.get_default_params("3m"))
    assert w_reg[0].metadata["catalyst_found"] is False and w_fh[0].metadata["catalyst_found"] is True and w_fh[0].score > w_reg[0].score

    # Govt contracts hash-pinned crosswalk & exact legal names
    assert award_identity.CROSSWALK_SHA256 == CROSSWALK_SHA256
    cw = load_govt_contracts_crosswalk()
    assert cw["_crosswalk_sha256"] == CROSSWALK_SHA256 and len(cw["verified_uei_issuers"]) == 16 and len(cw["verified_uei_no_listed_target"]) >= 19
    tampered = tmp_path / "tampered.json"
    doc = json.loads(DEFAULT_CROSSWALK_PATH.read_text(encoding="utf-8"))
    doc["verified_legal_name_issuers"]["FAKE CORP"] = {"ticker": "FAKE", "cik": "0000000001", "issuer_name": "FAKE CORP", "reviewed_on": "2026-11-21", "provenance": []}
    tampered.write_text(json.dumps(doc), encoding="utf-8")
    for loader in (award_identity.load_verified_crosswalk, load_govt_contracts_crosswalk):
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            loader(tampered)
    for legal_name, tk in [("RTX CORPORATION", "RTX"), ("NORTHROP GRUMMAN SYSTEMS CORPORATION", "NOC"), ("L3HARRIS TECHNOLOGIES, INC.", "LHX"), ("HUNTINGTON INGALLS INDUSTRIES, INC.", "HII"), ("SCIENCE APPLICATIONS INTERNATIONAL CORPORATION", "SAIC"), ("CACI, INC. - FEDERAL", "CACI"), ("BOOZ ALLEN HAMILTON INC.", "BAH"), ("KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", "KTOS"), ("PALANTIR USG, INC.", "PLTR"), ("MICROSOFT CORPORATION", "MSFT"), ("AMAZON WEB SERVICES, INC.", "AMZN")]:
        res = resolve_govt_contract_issuer({"recipient_uei": "ABC123DEF456", "recipient_name": legal_name, "recipient_identity_status": "search_recipient"})
        assert res["verified"] is True and res["ticker"] == tk and res["match_method"] == "verified_legal_name_exact"
    for bad in ({"recipient_uei": "ABC123DEF456", "recipient_name": "RAYTHEON SUBCONTRACTOR SERVICES LLC", "recipient_identity_status": "search_recipient"}, {"recipient_uei": "", "recipient_name": "MICROSOFT CORPORATION", "recipient_identity_status": "missing_native_recipient"}, {"recipient_uei": "ABC123DEF456", "recipient_name": "PALANTIR TECHNOLOGIES INC.", "recipient_identity_status": "lookup_failed"}):
        res = resolve_govt_contract_issuer(bad)
        assert res["verified"] is False and res["status"] == "unresolved"

    # Weather-ag off-season handling (winter actionable vs summer journal_only) & interior NaN/zero Close guard
    wa = WeatherAgStrategy()
    drought = {"composite_score": 1.6, "states": {"IA": {"D2": 25}}}
    noaa_off = {"off_season_skipped": True, "_coverage": {"status": "ok", "reason": "outside_growing_season"}}
    def _ag_px(start: str):
        idx = pd.bdate_range(start, periods=45)
        return {t: pd.DataFrame({"Close": [100 + i * 0.5 for i in range(45)]}, index=idx) for t in AG_TICKERS_FULL.values()}
    w_cands = wa.screen({"yfinance": {"prices": _ag_px("2025-10-01")}, "noaa": noaa_off, "drought_monitor": drought, "usda": {"crop_progress": {"WINTER_WHEAT": [{"week_ending": "2025-11-02", "state": "KS", "good_pct": 50, "excellent_pct": 10}, {"week_ending": "2025-11-09", "state": "KS", "good_pct": 44, "excellent_pct": 10}]}}}, "2025-11-15", wa.get_default_params("30d"))
    assert w_cands and all(not c.journal_only and c.metadata["noaa_off_season_skipped"] for c in w_cands)
    s_cands = wa.screen({"yfinance": {"prices": _ag_px("2025-05-01")}, "noaa": noaa_off, "drought_monitor": drought, "usda": {"crop_progress": {"CORN": [{"week_ending": "2025-06-08", "state": "IA", "good_pct": 55, "excellent_pct": 15}, {"week_ending": "2025-06-15", "state": "IA", "good_pct": 50, "excellent_pct": 12}]}}}, "2025-06-20", wa.get_default_params("30d"))
    assert s_cands and all(c.journal_only for c in s_cands)

    d30 = pd.bdate_range("2025-04-01", periods=30)
    c_nan, c_zero, c_ok = [100.0 + i for i in range(30)], [100.0 + i for i in range(30)], [100.0 + i * 0.5 for i in range(30)]
    c_nan[-21], c_zero[-21] = float("nan"), 0.0
    fin = wa.screen({"yfinance": {"prices": {"DBA": pd.DataFrame({"Close": c_nan}, index=d30), "WEAT": pd.DataFrame({"Close": c_zero}, index=d30), "CORN": pd.DataFrame({"Close": c_ok}, index=d30)}}, "drought_monitor": {"composite_score": 2.0, "states": {"IA": {"D2": 30}}}}, d30[-1].date().isoformat(), wa.get_default_params())
    assert [c.ticker for c in fin] == ["CORN"] and math.isfinite(fin[0].metadata["trailing_return"])


def test_candidate_conviction_and_committee_synthesis_guards() -> None:
    cand = Candidate("NVDA", "2026-10-15", score=0.92)
    assert cand.raw_signal_score == pytest.approx(0.92) and cand.llm_conviction is None
    cand.set_llm_conviction(0.78)
    assert cand.llm_conviction == pytest.approx(0.78) and cand.raw_signal_score == pytest.approx(0.92)
    with pytest.raises(ValueError):
        cand.set_llm_conviction(1.5)

    runner = object.__new__(DailyRunner)
    analyzer = SimpleNamespace(
        analyze_commodity_macro=lambda *a, **k: {"direction": "short", "score": 0.78, "rationale": "Crowded"},
        analyze_earnings_call=lambda *a, **k: {"direction": "long", "conviction": 0.84, "rationale": "Beat"},
    )
    cm = Candidate("USO", "2026-07-31", "short", 0.45, metadata={"analysis_type": "commodity_macro", "deterministic_evidence_complete": True, "commodity": "WTI", "cot_percentile": 92.0, "eia_signal": "bearish", "price_trend": "down"})
    assert runner._analyze_candidate(cm, "commodity_macro", None, analyzer) == ""
    assert (cm.llm_conviction, cm.raw_signal_score, cm.score, cm.metadata["analysis_status"]) == (pytest.approx(0.78), pytest.approx(0.45), pytest.approx(0.78), "validated")
    ec = Candidate("AAPL", "2026-07-31", "long", 0.55, metadata={"analysis_type": "earnings_call", "analysis_text": "Beat"})
    assert runner._analyze_candidate(ec, "earnings_call", None, analyzer) == "" and (ec.llm_conviction, ec.raw_signal_score) == (pytest.approx(0.84), pytest.approx(0.55))

    score_sig = {"ticker": "USO", "direction": "short", "score": 0.72, "raw_signal_score": 0.45, "llm_conviction": None, "strategy": "commodity_macro", "metadata": {"llm_analysis": {"direction": "short", "score": 0.72, "rationale": "Crowded"}}}
    assert PortfolioCommittee._signal_conviction(score_sig) == pytest.approx(0.72) and PortfolioCommittee._short_passes_gate([score_sig])
    assert PortfolioCommittee._clean_signal_for_prompt(score_sig)["llm_conviction"] == pytest.approx(0.72)
    rb = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    assert any(r.ticker == "USO" and r.direction == "short" for r in rb.synthesize_horizon("30d", [score_sig], strategy_confidence={"commodity_macro": 1.0}))

    both = {"ticker": "USO", "direction": "short", "strategy": "commodity_macro", "metadata": {"llm_analysis": {"conviction": 0.35, "score": 0.90}}}
    assert PortfolioCommittee._signal_conviction(both) == pytest.approx(0.35) and not PortfolioCommittee._short_passes_gate([both])
    bad_conv = {"ticker": "USO", "direction": "short", "strategy": "commodity_macro", "metadata": {"llm_analysis": {"conviction": True, "score": 0.90}}}
    assert PortfolioCommittee._signal_conviction(bad_conv) == 0.0 and PortfolioCommittee._clean_signal_for_prompt(bad_conv)["llm_conviction"] is None
    for bad in (True, False, float("nan"), float("inf"), "not-a-number"):
        s = {"ticker": "USO", "direction": "short", "strategy": "commodity_macro", "metadata": {"llm_analysis": {"score": bad}}}
        assert PortfolioCommittee._signal_conviction(s) == 0.0 and PortfolioCommittee._clean_signal_for_prompt(s)["llm_conviction"] is None
    raw_only = {"ticker": "USO", "direction": "short", "score": 0.95, "strategy": "commodity_macro", "metadata": {}}
    assert PortfolioCommittee._signal_conviction(raw_only) == 0.0 and not PortfolioCommittee._short_passes_gate([raw_only])
    assert PortfolioCommittee._extract_llm_conviction({"metadata": "not-a-dict"}) is None and PortfolioCommittee._extract_llm_conviction({"metadata": [1, 2, 3]}) is None

    # Prompt hygiene, non-string regime_alignment rejection, rule-based 0.70 pass, 4-tier deterministic sizing
    committee = PortfolioCommittee({"autoresearch": {"paper_trade": {"portfolio_committee_enabled": True}}})
    assert not hasattr(committee, "generate_covered_call_overlays") and not hasattr(committee, "_llm_covered_call_overlay")
    noisy = {"ticker": "MSFT", "direction": "long", "score": 0.85, "raw_signal_score": 0.85, "llm_conviction": 0.76, "long_count": 2, "short_count": 1, "strategy": "earnings_call", "event_key": "event_key_secret_internal", "metadata": {"eps_surprise_pct": 14.2, "thesis": "Strong cloud beat", "research_admission": {"huge": "blob"}, "model_provenance": {"response_id": "r1"}, "equity_universe": {"assets_sha256": "dead"}, "discovery_id": "d1", "analysis_admitted": True}}
    captured: dict[str, str] = {}
    def _cap(*, system, prompt, max_tokens=1024):
        captured["system"], captured["prompt"] = system, prompt
        return json.dumps([{"ticker": "MSFT", "direction": "long", "confidence": 0.78, "rationale": "Beat", "contributing_strategies": ["earnings_call"], "regime_alignment": "aligned"}])
    with patch.object(committee, "_get_client", return_value=object()), patch.object(committee, "_call_llm", side_effect=_cap) as mc:
        recs = committee.synthesize_horizon("30d", [noisy], regime={"overall_regime": "benign", "vix_level": 14.5}, enrichment={"annualized_volatility": {"MSFT": 0.24}})
    assert mc.call_count == 1 and "2.0" not in captured["system"] and "0.65" in captured["system"] and "position_size_pct" not in captured["system"]
    assert all(k in captured["prompt"] for k in ("raw_signal_score", "llm_conviction", "bull_signal_count", "bear_signal_count", "Strong cloud beat", "realized_volatility", "30d"))
    assert all(k not in captured["prompt"] for k in ("research_admission", "model_provenance", "equity_universe", "discovery_id", "event_key_secret_internal"))
    assert len(recs) == 1 and recs[0].ticker == "MSFT" and recs[0].position_size_pct == 0.0

    for bad_align in (None, 123, ["aligned"], {"label": "aligned"}):
        assert rb._parse_llm_response(json.dumps([{"ticker": "AAPL", "direction": "long", "confidence": 0.8, "rationale": "Beat", "contributing_strategies": ["earnings_call"], "regime_alignment": bad_align}])) is None
    assert rb._parse_llm_response(json.dumps([{"ticker": "AAPL", "direction": "long", "confidence": 0.8, "rationale": "Beat", "contributing_strategies": ["earnings_call"]}]))[0].regime_alignment == "neutral"

    rb_recs = rb.synthesize_horizon("30d", [{"ticker": "MSFT", "direction": "long", "score": 0.70, "raw_signal_score": 0.70, "llm_conviction": 0.70, "strategy": "earnings_call", "metadata": {}}, {"ticker": "WEAK", "direction": "long", "score": 0.50, "raw_signal_score": 0.50, "llm_conviction": 0.50, "strategy": "earnings_call", "metadata": {}}])
    assert [r.ticker for r in rb_recs] == ["MSFT"] and rb_recs[0].position_size_pct == 0.0

    both_payload = json.dumps([{"ticker": "MSFT", "direction": "long", "confidence": 0.80, "rationale": "Beat", "contributing_strategies": ["earnings_call"], "regime_alignment": "aligned"}, {"ticker": "BA", "direction": "short", "confidence": 0.75, "rationale": "Disruption", "contributing_strategies": ["supply_chain"], "regime_alignment": "neutral"}])
    with patch.object(committee, "_get_client", return_value=object()), patch.object(committee, "_call_llm", return_value=both_payload) as mc2:
        h_recs = committee.synthesize_horizon("30d", [{"ticker": "MSFT", "direction": "long", "score": 0.85, "raw_signal_score": 0.85, "llm_conviction": 0.80, "strategy": "earnings_call", "event_key": "ev-msft", "metadata": {}}, {"ticker": "BA", "direction": "short", "score": 0.70, "raw_signal_score": 0.70, "llm_conviction": 0.75, "strategy": "supply_chain", "event_key": "ev-ba", "metadata": {}}])
    assert mc2.call_count == 1
    policy = PortfolioPolicy()
    tiers = {sz: policy.apply(h_recs, _risk_ctx(sz, sectors={"MSFT": "Technology", "BA": "Industrials"}, vol={"MSFT": 0.25, "BA": 0.30}, borrow_available={"BA": True})) for sz in ("5k", "10k", "50k", "100k")}
    assert [r.ticker for r in tiers["5k"]] == ["MSFT"] and [r.ticker for r in tiers["10k"]] == ["MSFT"]
    assert [r.ticker for r in tiers["50k"]] == ["MSFT", "BA"] and [r.ticker for r in tiers["100k"]] == ["MSFT", "BA"] and tiers["100k"][0].position_size_pct == pytest.approx(0.0384)

    # Neutral-only, all-shorts-blocked, mixed neutral+long, and neutral model_deadline_exhausted
    neutral = {"ticker": "AAPL", "strategy": "earnings_call", "direction": "neutral", "score": 0.2, "llm_conviction": 0.2, "metadata": {"llm_analysis": {"conviction": 0.2, "thesis": "Neutral noise"}}}
    for en in (True, False):
        c = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=en)
        with patch.object(c, "_get_client", return_value=object()), patch.object(c, "_call_llm") as m:
            assert c.synthesize_horizon("30d", [neutral], regime={"overall_regime": "normal"}) == [] and m.call_count == 0
        assert (c.last_decision_status["status"], c.last_decision_status["degraded"], c.last_decision_status["input_count"], c.last_decision_status["eligible_count"]) == ("no_candidates", False, 1, 0)

    c_blk = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    with patch.object(c_blk, "_get_client", return_value=object()), patch.object(c_blk, "_call_llm") as m:
        assert c_blk.synthesize_horizon("30d", [{"ticker": "LCID", "direction": "short", "score": 0.45, "strategy": "supply_chain", "metadata": {"llm_analysis": {"conviction": 0.45}}}]) == []
        m.assert_not_called()
    assert c_blk.last_decision_status["status"] == "abstained" and c_blk.last_decision_status["degraded"] is False

    prompts: list[str] = []
    c_mix = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    with patch.object(c_mix, "_get_client", return_value=object()), patch.object(c_mix, "_call_llm", side_effect=lambda *, system, prompt, max_tokens=1024: (prompts.append(prompt) or json.dumps([{"ticker": "MSFT", "direction": "long", "confidence": 0.85, "rationale": "Beat", "contributing_strategies": ["earnings_call"], "regime_alignment": "aligned"}]))):
        recs_m = c_mix.synthesize_horizon("30d", [neutral, {"ticker": "MSFT", "strategy": "earnings_call", "direction": "long", "score": 0.85, "llm_conviction": 0.85, "event_key": "ev-m", "metadata": {"llm_analysis": {"conviction": 0.85, "thesis": "Cloud beat"}}}], regime={"overall_regime": "benign"})
    assert len(prompts) == 1 and "AAPL" not in prompts[0] and "Neutral noise" not in prompts[0] and "MSFT" in prompts[0] and [r.ticker for r in recs_m] == ["MSFT"]
    assert (c_mix.last_decision_status["status"], c_mix.last_decision_status["input_count"], c_mix.last_decision_status["eligible_count"]) == ("selected", 2, 1)

    c_dl = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    assert c_dl.synthesize_horizon("30d", [{"ticker": "AAPL", "strategy": "earnings_call", "direction": "neutral", "metadata": {"analysis_failure_reason": "model_deadline_exhausted"}}], regime={"overall_regime": "normal"}) == []
    assert (c_dl.last_decision_status["status"], c_dl.last_decision_status["degraded"], c_dl.last_decision_status["reason"]) == ("failed", True, "model_deadline_exhausted")


def test_policy_margin_reserve_gap_and_execution_bridge_open_trim(tmp_path: Path) -> None:
    policy = PortfolioPolicy()
    cfg_100k = PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["100k"], DEFAULT_GENERATION_CONFIG.portfolio_policy)
    ctx_long = build_portfolio_risk_context(
        portfolio_value=100_000.0, cash=100_000.0, current_positions=[], pending_positions=[], price_cache=None,
        annualized_volatility_evidence={"AAPL": 0.20}, earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=82_000.0, consumed_event_keys=frozenset(), config=cfg_100k, sectors={"AAPL": "Technology"},
    )
    rec_a = TradeRecommendation("AAPL", "long", 0.05, 0.85, "long", ["earnings_call"])
    assert policy.validate(rec_a, ctx_long) == (False, "cash_reserve") and policy.apply([rec_a], ctx_long)[0].position_size_pct == pytest.approx(0.03)

    cfg_regt = PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["100k"], DEFAULT_GENERATION_CONFIG.portfolio_policy, margin_requirement=1.5)
    ctx_short = _risk_ctx("100k", portfolio_value=100_000.0, cash=30_000.0, pending_positions=(PolicyPosition("NVDA", "long", 0.13, "Technology", ("earnings_call",), ()),), sectors={"NVDA": "Technology", "XOM": "Energy"}, vol={"NVDA": 0.25, "XOM": 0.20}, borrow_available={"XOM": True}, cfg=cfg_regt)
    rec_x = TradeRecommendation("XOM", "short", 0.05, 0.85, "short", ["commodity_macro"])
    assert policy.validate(rec_x, ctx_short) == (False, "margin_cash_buffer") and policy.apply([rec_x], ctx_short)[0].position_size_pct == pytest.approx(0.04)

    ctx_50k = _risk_ctx("50k", net_equity=Decimal("50000"), buying_power=Decimal("50000"), min_position_value=Decimal("100"))
    rec_m = TradeRecommendation("MSFT", "long", 0.08, 0.8, "beat", ["earnings_call"])
    assert policy.validate(rec_m, ctx_50k, overnight_gap_pct=0.04) == (True, "") and policy.validate(rec_m, ctx_50k, overnight_gap_pct=0.06) == (False, "max_open_chase_pct")
    assert policy.size_order(rec_m, ctx_50k, Decimal("100")).approved_qty > 0
    res_cd = policy.size_order(rec_m, replace(ctx_50k, cooling_tickers=frozenset({"MSFT"})), Decimal("100"))
    assert res_cd.approved_qty == 0 and res_cd.hard_rejected is True and "cooldown" in res_cd.reason

    # ExecutionBridge: retired broker/risk_gate attrs, sub-1-share trim reject, and overnight holding dip trim 10->9
    config = replace(DEFAULT_GENERATION_CONFIG, total_capital=5000.0, risk_gate=replace(DEFAULT_GENERATION_CONFIG.risk_gate, long_only=False, min_position_value=100.0, max_position_pct=0.20), portfolio_policy=replace(DEFAULT_GENERATION_CONFIG.portfolio_policy, annualized_volatility_floor=0.15, volatility_lookback_sessions=60, max_open_chase_pct=0.05), short_selling=replace(DEFAULT_GENERATION_CONFIG.short_selling, borrow_cost_reject_above=0.05))
    pol_cfg = PortfolioPolicyConfig.from_size_profile(replace(SIZE_PROFILES["5k"], max_position_pct=0.20), config.portfolio_policy)
    fri_ts, mon_ts = datetime(2026, 7, 31, 22, tzinfo=UTC), datetime(2026, 8, 3, 22, tzinfo=UTC)

    l1 = _TrimAwareLedger(tmp_path / "one.db", "cohort", Decimal("5000"))
    try:
        b1 = ExecutionBridge(config, ledger=l1)
        assert not hasattr(b1, "broker") and not hasattr(b1, "risk_gate")
        s1 = SignalRecord("sig-one", "ep", "pol", "ev-one", "earnings_call", "BKNG", "long", datetime(2026, 7, 31, 19, tzinfo=UTC), datetime(2026, 7, 31, 19, 30, tzinfo=UTC), FRIDAY, Decimal("990"), datetime(2026, 7, 31, 20, tzinfo=UTC), "h-one")
        l1.record_signal(s1)
        r1 = TradeRecommendation("BKNG", "long", 0.20, 0.85, "beat", ["earnings_call"])
        i1 = b1.stage_intent(r1, (s1,), l1.account_state(), s1.decision_at, MONDAY)
        assert i1.requested_qty == 1
        assert b1.execute_due_intent(i1, make_market_bar("BKNG", MONDAY, Decimal("1015"), open_price=Decimal("1010"), fetched_at=mon_ts), l1.account_state(), {"processing_at": mon_ts, "opening_prices": {"BKNG": Decimal("1010")}, "portfolio_context": _risk_ctx("5k", portfolio_value=5000.0, cash=5000.0, sectors={"BKNG": "Consumer Cyclical"}, vol={"BKNG": 0.15}, cfg=pol_cfg), "recommendation": r1}, PaperCostModel()).status == "rejected"
    finally:
        l1.close()

    l2 = PortfolioLedger(tmp_path / "dip.db", "cohort", Decimal("5000"))
    try:
        b2 = ExecutionBridge(config, ledger=l2)
        sa = SignalRecord("sig-aapl", "ep", "pol", "ev-aapl", "earnings_call", "AAPL", "long", datetime(2026, 7, 30, 19, tzinfo=UTC), datetime(2026, 7, 30, 19, 30, tzinfo=UTC), date(2026, 7, 30), Decimal("100"), datetime(2026, 7, 30, 20, tzinfo=UTC), "h-a")
        l2.record_signal(sa)
        ia = OrderIntent("int-aapl", ("sig-aapl",), "cohort", "buy", 10, sa.decision_at, FRIDAY, "next_session_open", "pending", None, None)
        l2.stage_intent(ia)
        l2.apply_fill(ia, Fill("fill-aapl", "int-aapl", "buy", FRIDAY, session_open(FRIDAY), fri_ts, Decimal("100"), Decimal("100"), 10, Decimal("0"), Decimal("0"), Decimal("0")))
        l2.record_marks(FRIDAY, {"AAPL": make_market_bar("AAPL", FRIDAY, Decimal("100"), fetched_at=fri_ts)}, fri_ts, persist_all=True)
        assert l2.snapshot_account(FRIDAY, "ep", fri_ts).net_equity == Decimal("5000")

        sm = SignalRecord("sig-msft", "ep", "pol", "ev-msft", "supply_chain", "MSFT", "long", datetime(2026, 7, 31, 19, tzinfo=UTC), datetime(2026, 7, 31, 19, 30, tzinfo=UTC), FRIDAY, Decimal("100"), datetime(2026, 7, 31, 20, tzinfo=UTC), "h-m")
        l2.record_signal(sm)
        im = b2.stage_intent(TradeRecommendation("MSFT", "long", 0.20, 0.85, "sc", ["supply_chain"]), (sm,), l2.account_state(), sm.decision_at, MONDAY, meta={"staged_cap_notional": "1000"})
        opening = {"AAPL": Decimal("99"), "MSFT": Decimal("100")}
        l2._active_p0_session = MONDAY
        try:
            marked = l2.account_state(opening, max_mark_session=MONDAY, include_max_mark_session=False)
            assert marked.net_equity == Decimal("4990")
            ctx2 = build_portfolio_risk_context(
                portfolio_value=float(marked.net_equity), cash=float(marked.cash),
                current_positions=[{"ticker": "AAPL", "direction": "long", "marked_value": 990.0, "sector": "Consumer"}],
                pending_positions=[], price_cache=None, annualized_volatility_evidence={"AAPL": 0.15, "MSFT": 0.15},
                earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0,
                consumed_event_keys=frozenset(), config=pol_cfg, sectors={"AAPL": "Consumer", "MSFT": "Technology"},
            )
            res2 = b2.execute_due_intent(im, make_market_bar("MSFT", MONDAY, Decimal("100"), fetched_at=mon_ts), marked, {"processing_at": mon_ts, "opening_prices": opening, "portfolio_context": ctx2, "recommendation": TradeRecommendation("MSFT", "long", float(Decimal("1000") / marked.net_equity), 0.85, "sc", ["supply_chain"])}, PaperCostModel())
        finally:
            l2._active_p0_session = None
        assert res2.status == "filled" and res2.trimmed_at_open is True and res2.fill.quantity == 9
    finally:
        l2.close()
