"""Tests for paper-trade strategy protocols, registry, committee aggregation, and DailyRunner wiring."""
from __future__ import annotations

import inspect
from unittest.mock import MagicMock

import pandas as pd

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, build_default_cohorts
from tradingagents.strategies.data_sources.registry import DataSourceRegistry, build_default_registry
from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.supply_chain import get_supply_chain_universe
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, _build_regime_model
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee


def test_paper_trade_strategy_protocol_and_defaults() -> None:
    strategies = get_paper_trade_strategies()
    assert len(strategies) == 5
    for s in strategies:
        assert s.track in ("backtest", "paper_trade") and isinstance(s.data_sources, list)
        defaults = s.get_default_params()
        assert isinstance(defaults, dict)
        hold = defaults.get("hold_days" if "hold_days" in defaults else "rebalance_days", 30)
        assert 20 <= hold <= 30
        assert isinstance(s.screen({}, "2025-01-15", defaults), list)
        ex, rsn = s.check_exit(ticker="SPY", entry_price=100.0, current_price=95.0, holding_days=30, params=defaults, data={})
        assert isinstance(ex, bool) and isinstance(rsn, str)


def test_generation_db_regime_and_registry_defaults(tmp_path) -> None:
    db = GenerationDB.for_state_dir(tmp_path / "state")
    assert db.load_latest_regime() is None
    db.save_regime_snapshot({"overall_regime": "normal"})
    assert db.load_latest_regime()["overall_regime"] == "normal" and len(db.load_regime_history()) == 1

    reg = build_default_registry()
    assert reg.get("yfinance") is None and "yfinance" not in reg.available_sources()
    reg_fh = build_default_registry({"finnhub_api_key": "not-real", "finnhub_reliability": {"workflow_budget_s": 12.0}})
    assert reg_fh.get("finnhub")._workflow_budget_s == 12.0

    custom = DataSourceRegistry()
    ms = MagicMock(name="test_source")
    ms.name = "test_source"
    ms.is_available.return_value = True
    custom.register(ms)
    assert custom.get("test_source") is ms and custom.get("missing") is None


def test_daily_runner_regime_finnhub_peer_batch_and_deleted_learning_methods(tmp_path) -> None:
    assert not hasattr(daily_pipeline, "MultiStrategyEngine")
    for dead in ("run_learning_loop", "_compute_strategy_confidence", "_read_strategy_outcomes", "_should_trigger_learning_loop", "set_cycle_tracker"):
        assert not hasattr(DailyRunner, dead)

    with DailyRunner([], DEFAULT_GENERATION_CONFIG, generation_id="g", generation_commit="c", state_dir=tmp_path / "s", strategies=get_paper_trade_strategies()) as engine:
        assert {s.name for s in engine.strategies} >= {"earnings_call", "govt_contracts"}
        regime = _build_regime_model({"yfinance": {"vix": pd.DataFrame({"Close": [20.0]}, index=pd.to_datetime(["2024-06-01"]))}, "fred": {}}, engine.config)
        assert regime["vix_level"] == 20.0 and "overall_regime" in regime

        source = MagicMock()
        source.new_workflow_deadline.return_value = 42.0
        source.fetch_recent_earnings.return_value = []
        source.fetch_company_news.side_effect = lambda sym, _f, _t, deadline: [{"headline": f"{sym} supplier disruption", "summary": "Delay", "source": "wire"}]
        source.fetch_supply_chains.return_value = {}
        engine.data_acquisition.registry = MagicMock()
        engine.data_acquisition.registry.get.return_value = source
        univ = list(get_supply_chain_universe(engine.data_acquisition.ar_config))
        res = engine.data_acquisition.fetch_finnhub_data("2026-07-30")
        source.fetch_supply_chains.assert_called_once_with(univ, deadline=42.0)
        assert len(res["disruption_news"]) == len(univ)


def test_portfolio_committee_rule_aggregation_analyzer_prompts_bridge_and_cohorts(tmp_path) -> None:
    pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    assert pc.synthesize_horizon("30d", [], {}) == []
    assert pc.synthesize_horizon("30d", [{"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "e"}], {}) == []
    assert len(pc.synthesize_horizon("30d", [{"ticker": "AAPL", "direction": "long", "score": 2.0, "strategy": "e"}], {})) == 1
    agreed = pc.synthesize_horizon("30d", [
        {"ticker": "AAPL", "direction": "long", "score": 0.8, "strategy": "a"},
        {"ticker": "AAPL", "direction": "long", "score": 0.6, "strategy": "b"},
    ], {})
    assert agreed[0].ticker == "AAPL" and agreed[0].position_size_pct == 0.0 and len(agreed[0].contributing_strategies) == 2

    s_norm = pc.synthesize_horizon("30d", [{"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "a"}, {"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "b"}], {"overall_regime": "normal"})
    s_cris = pc.synthesize_horizon("30d", [{"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "a"}, {"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "b"}], {"overall_regime": "crisis"})
    if s_norm and s_cris:
        assert s_cris[0].confidence < s_norm[0].confidence
    vote = pc.synthesize_horizon("30d", [
        {"ticker": "AAPL", "direction": "long", "score": 0.9, "strategy": "a"},
        {"ticker": "AAPL", "direction": "short", "score": 0.3, "strategy": "b"},
        {"ticker": "AAPL", "direction": "long", "score": 0.7, "strategy": "c"},
    ], {})
    assert vote and vote[0].direction == "long"

    sfx = LLMAnalyzer._regime_suffix({"overall_regime": "stressed", "vix_level": 28.5, "vix_regime": "elevated", "credit_spread_bps": 450, "credit_regime": "widening"})
    assert "stressed" in sfx and "28.5" in sfx and "450" in sfx and LLMAnalyzer._regime_suffix(None) == ""
    az = LLMAnalyzer()
    assert "earnings" in az.get_prompt("earnings_call").lower() and az.get_prompt("nonexistent") == ""

    stage = list(inspect.signature(ExecutionBridge.stage_intent).parameters)
    execute = list(inspect.signature(ExecutionBridge.execute_due_intent).parameters)
    assert stage == ["self", "recommendation", "signal_records", "marked_account", "decision_at", "eligible_session", "meta", "approved_qty"]
    assert execute == ["self", "intent", "opening_bar", "marked_account", "risk_context", "cost_model"]

    cohorts = build_default_cohorts("data/state")
    assert len(cohorts) == 16 and cohorts[0].name == "horizon_30d_size_5k" and len({c.state_dir for c in cohorts}) == 16
    with DailyRunner(
        [CohortConfig("a", str(tmp_path / "a"), "30d", "5k", use_llm=False), CohortConfig("b", str(tmp_path / "b"), "3m", "10k", use_llm=False)],
        DEFAULT_GENERATION_CONFIG, generation_id="g", generation_commit="c", state_dir=tmp_path,
    ) as orch:
        assert [b.config.name for b in orch.cohorts] == ["a", "b"]
