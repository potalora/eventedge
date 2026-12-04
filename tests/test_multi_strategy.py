"""Tests for the multi-strategy autoresearch system.

Covers: paper-trade strategies, state manager, data sources, engine.
"""

from __future__ import annotations

import tempfile
from unittest.mock import MagicMock

import pandas as pd
import pytest

# ---------------------------------------------------------------------------
# Strategy module tests
# ---------------------------------------------------------------------------


class TestStrategyModules:
    """Test that all paper-trade strategy modules conform to the StrategyModule protocol."""

    @pytest.fixture
    def strategies(self):
        from tradingagents.strategies.modules import get_paper_trade_strategies

        return get_paper_trade_strategies()

    def test_all_strategies_have_required_attributes(self, strategies):
        for s in strategies:
            assert hasattr(s, "name"), f"{s} missing name"
            assert hasattr(s, "track"), f"{s} missing track"
            assert hasattr(s, "data_sources"), f"{s} missing data_sources"
            assert s.track in ("backtest", "paper_trade"), f"{s.name} invalid track"
            assert isinstance(s.data_sources, list), f"{s.name} data_sources not list"

    def test_all_strategies_return_default_params(self, strategies):
        for s in strategies:
            defaults = s.get_default_params()
            assert isinstance(defaults, dict), f"{s.name} defaults not dict"

    def test_screen_returns_candidates(self, strategies):
        """Screen with empty data should return empty list, not crash."""
        for s in strategies:
            result = s.screen({}, "2025-01-15", s.get_default_params())
            assert isinstance(result, list), f"{s.name} screen didn't return list"

    def test_check_exit_returns_tuple(self, strategies):
        for s in strategies:
            should_exit, reason = s.check_exit(
                ticker="SPY",
                entry_price=100.0,
                current_price=95.0,
                holding_days=30,
                params=s.get_default_params(),
                data={},
            )
            assert isinstance(should_exit, bool), f"{s.name} check_exit[0] not bool"
            assert isinstance(reason, str), f"{s.name} check_exit[1] not str"

    def test_all_strategies_30_day_horizon(self, strategies):
        """All strategies should have hold_days/rebalance_days defaults in 20-30 range."""
        for strategy in strategies:
            params = strategy.get_default_params()
            hold_key = "hold_days" if "hold_days" in params else "rebalance_days"
            hold = params.get(hold_key, 30)
            assert 20 <= hold <= 30, (
                f"{strategy.name}: {hold_key}={hold} outside 20-30 day range"
            )


# ---------------------------------------------------------------------------
# GenerationDB regime snapshot tests
# ---------------------------------------------------------------------------


class TestGenerationDBRegime:
    @pytest.fixture
    def db(self, tmp_path):
        from tradingagents.strategies.state.generation_db import GenerationDB

        return GenerationDB.for_state_dir(tmp_path / "state")

    def test_regime_snapshots(self, db):
        assert db.load_latest_regime() is None
        db.save_regime_snapshot({"overall_regime": "normal"})
        assert db.load_latest_regime()["overall_regime"] == "normal"
        assert len(db.load_regime_history()) == 1


# ---------------------------------------------------------------------------
# Data source registry tests
# ---------------------------------------------------------------------------


class TestDataSourceRegistry:
    def test_build_default_registry(self):
        from tradingagents.strategies.data_sources.registry import (
            build_default_registry,
        )

        registry = build_default_registry()
        assert registry.get("yfinance") is not None
        assert "yfinance" in registry.available_sources()

    def test_registry_passes_finnhub_reliability_config(self):
        from tradingagents.strategies.data_sources.registry import (
            build_default_registry,
        )

        reliability = {
            "rate_delay_s": 0.25,
            "workflow_budget_s": 12.0,
        }
        registry = build_default_registry(
            {
                "finnhub_api_key": "not-real",
                "finnhub_reliability": reliability,
            }
        )

        source = registry.get("finnhub")
        assert source is not None
        assert source._workflow_budget_s == 12.0

    def test_register_and_get(self):
        from tradingagents.strategies.data_sources.registry import DataSourceRegistry

        registry = DataSourceRegistry()
        mock_source = MagicMock()
        mock_source.name = "test_source"
        mock_source.is_available.return_value = True

        registry.register(mock_source)
        assert registry.get("test_source") is mock_source
        assert "test_source" in registry.available_sources()

    def test_get_missing_returns_none(self):
        from tradingagents.strategies.data_sources.registry import DataSourceRegistry

        registry = DataSourceRegistry()
        assert registry.get("nonexistent") is None


# ---------------------------------------------------------------------------
# Multi-strategy engine tests
# ---------------------------------------------------------------------------


class TestMultiStrategyEngine:
    @pytest.fixture
    def engine(self, tmp_path):
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.modules import get_paper_trade_strategies
        from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner

        return DailyRunner(
            [],
            DEFAULT_GENERATION_CONFIG,
            generation_id="gen_test",
            generation_commit="test-commit",
            state_dir=tmp_path / "state",
            strategies=get_paper_trade_strategies(),
        )

    def test_engine_has_paper_trade_strategies(self, engine):
        try:
            assert len(engine.strategies) == 5
            names = {s.name for s in engine.strategies}
            assert "earnings_call" in names
            assert "govt_contracts" in names
        finally:
            engine.close()

    def test_engine_build_regime_model(self, engine):
        from tradingagents.strategies.orchestration.daily_pipeline import (
            _build_regime_model,
        )

        try:
            data = {
                "yfinance": {
                    "vix": pd.DataFrame(
                        {"Close": [20.0]}, index=pd.to_datetime(["2024-06-01"])
                    )
                },
                "fred": {},
            }
            regime = _build_regime_model(data, engine.config)
            assert "overall_regime" in regime
            assert "vix_level" in regime
            assert regime["vix_level"] == 20.0
        finally:
            engine.close()

    def test_finnhub_peer_batch_runs_once_and_sibling_news_survives(self, engine):
        try:
            source = MagicMock()
            source.new_workflow_deadline.return_value = 42.0
            source.fetch_recent_earnings.return_value = []
            source.fetch_company_news.side_effect = lambda symbol, _from, to, deadline: [
                {
                    "headline": f"{symbol} supplier disruption",
                    "summary": "Factory delay",
                    "source": "wire",
                }
            ]
            source.fetch_supply_chains.return_value = {}
            engine.data_acquisition.registry = MagicMock()
            engine.data_acquisition.registry.get.return_value = source

            from tradingagents.strategies.modules.supply_chain import (
                get_supply_chain_universe,
            )

            expected_universe = list(get_supply_chain_universe(engine.data_acquisition.ar_config))
            result = engine.data_acquisition.fetch_finnhub_data("2026-07-30")

            source.fetch_supply_chains.assert_called_once_with(
                expected_universe,
                deadline=42.0,
            )
            assert all(
                call.kwargs["deadline"] == 42.0
                for call in source.fetch_company_news.call_args_list
            )
            assert len(result["disruption_news"]) == len(expected_universe)
            assert "transcripts" not in result
            assert "supply_chains" not in result
        finally:
            engine.close()


class TestPortfolioCommittee:
    def test_empty_signals_returns_empty(self):
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        result = pc.synthesize_horizon(horizon="30d", signals=[], regime={})
        assert result == []

    def test_rule_based_aggregation(self):
        """Two strategies agreeing on same ticker should produce a recommendation."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        signals = [
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 0.8,
                "strategy": "earnings",
            },
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 0.6,
                "strategy": "insider",
            },
        ]
        result = pc.synthesize_horizon(horizon="30d", signals=signals, regime={})
        assert len(result) >= 1
        assert result[0].ticker == "AAPL"
        assert result[0].direction == "long"
        assert len(result[0].contributing_strategies) == 2

    def test_single_strategy_needs_material_event(self):
        """Single strategy signal filtered unless score >= 0.6."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)

        signals = [
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 0.4,
                "strategy": "earnings",
            },
        ]
        result = pc.synthesize_horizon(horizon="30d", signals=signals, regime={})
        assert len(result) == 0

        signals = [
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 2.0,
                "strategy": "earnings",
            },
        ]
        result = pc.synthesize_horizon(horizon="30d", signals=signals, regime={})
        assert len(result) >= 1

    def test_max_position_enforced(self):
        """Rule-based committee returns zero_size (PortfolioPolicy owns sizing)."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        signals = [
            {"ticker": "AAPL", "direction": "long", "score": 5.0, "strategy": "a"},
            {"ticker": "AAPL", "direction": "long", "score": 5.0, "strategy": "b"},
        ]
        result = pc.synthesize_horizon(horizon="30d", signals=signals, regime={})
        if result:
            assert result[0].position_size_pct == 0.0

    def test_regime_misalignment_reduces_confidence(self):
        """Crisis regime + long should get lower confidence than normal."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        signals = [
            {"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "a"},
            {"ticker": "AAPL", "direction": "long", "score": 0.4, "strategy": "b"},
        ]

        normal = pc.synthesize_horizon(
            horizon="30d",
            signals=signals,
            regime={"overall_regime": "normal"},
        )
        crisis = pc.synthesize_horizon(
            horizon="30d",
            signals=signals,
            regime={"overall_regime": "crisis"},
        )

        if normal and crisis:
            assert crisis[0].confidence < normal[0].confidence

    def test_conflicting_directions_resolved(self):
        """When strategies disagree, majority weighted vote wins."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import (
            PortfolioCommittee,
        )

        pc = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        signals = [
            {"ticker": "AAPL", "direction": "long", "score": 0.9, "strategy": "a"},
            {"ticker": "AAPL", "direction": "short", "score": 0.3, "strategy": "b"},
            {"ticker": "AAPL", "direction": "long", "score": 0.7, "strategy": "c"},
        ]
        result = pc.synthesize_horizon(horizon="30d", signals=signals, regime={})
        if result:
            assert result[0].direction == "long"  # 2 longs vs 1 short


# ---------------------------------------------------------------------------
# Two-phase engine integration tests (Layer 4+5)
# ---------------------------------------------------------------------------


class TestTwoPhaseEngine:
    """Integration tests for the two-phase architecture."""

    def test_dead_learning_methods_removed(self):
        """Dead learning loop & adaptive confidence methods are deleted."""
        from tradingagents.strategies.orchestration import daily_pipeline

        assert not hasattr(daily_pipeline, "MultiStrategyEngine")
        for method_name in (
            "run_learning_loop",
            "_compute_strategy_confidence",
            "_read_strategy_outcomes",
            "_should_trigger_learning_loop",
            "set_cycle_tracker",
        ):
            assert not hasattr(daily_pipeline.DailyRunner, method_name)


# ---------------------------------------------------------------------------
# Signal Journal tests
# ---------------------------------------------------------------------------


class TestLLMAnalyzerRegime:
    """Test regime context integration in LLM analyzer."""

    def test_regime_suffix_with_context(self):
        from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer

        suffix = LLMAnalyzer._regime_suffix(
            {
                "overall_regime": "stressed",
                "vix_level": 28.5,
                "vix_regime": "elevated",
                "credit_spread_bps": 450,
                "credit_regime": "widening",
            }
        )
        assert "stressed" in suffix
        assert "28.5" in suffix
        assert "450" in suffix

    def test_regime_suffix_without_context(self):
        from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer

        assert LLMAnalyzer._regime_suffix(None) == ""
        assert LLMAnalyzer._regime_suffix({}) == ""


# ---------------------------------------------------------------------------
# LLM Analyzer prompt override tests
# ---------------------------------------------------------------------------


class TestLLMAnalyzerPrompts:
    def test_get_default_prompt(self):
        from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer

        analyzer = LLMAnalyzer()
        prompt = analyzer.get_prompt("earnings_call")
        assert "earnings" in prompt.lower()
        assert len(prompt) > 50

    def test_get_prompt_unknown_strategy(self):
        from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer

        analyzer = LLMAnalyzer()
        assert analyzer.get_prompt("nonexistent") == ""


class TestExecutionBridgeNoWeights:
    """Test execution bridge without weight parameter."""

    def test_staged_execution_interfaces_have_no_weight_or_direct_price(self):
        import inspect

        from tradingagents.strategies.trading.execution_bridge import ExecutionBridge

        stage = list(inspect.signature(ExecutionBridge.stage_intent).parameters)
        execute = list(inspect.signature(ExecutionBridge.execute_due_intent).parameters)
        assert stage == [
            "self",
            "recommendation",
            "signal_records",
            "marked_account",
            "decision_at",
            "eligible_session",
            "meta",
        ]
        assert execute == [
            "self",
            "intent",
            "opening_bar",
            "marked_account",
            "risk_context",
            "cost_model",
        ]
        assert "current_price" not in stage + execute
        assert "strategy_weight" not in stage + execute


# ---------------------------------------------------------------------------
# Cohort orchestrator tests
# ---------------------------------------------------------------------------


class TestCohortOrchestrator:
    """Test DailyRunner initialization and cohort config."""

    def test_build_default_cohorts(self):
        """build_default_cohorts returns 16 cohorts (4 horizons x 4 sizes)."""
        from tradingagents.strategies.config import build_default_cohorts

        cohorts = build_default_cohorts("data/state")
        assert len(cohorts) == 16
        assert cohorts[0].name == "horizon_30d_size_5k"

    def test_separate_state_dirs(self):
        """Each cohort gets its own state directory."""
        from tradingagents.strategies.config import build_default_cohorts

        cohorts = build_default_cohorts("data/state")
        dirs = [c.state_dir for c in cohorts]
        assert len(dirs) == len(set(dirs))

    def test_orchestrator_creates_engines(self, tmp_path):
        """DailyRunner creates one CohortBook per cohort."""
        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.config import CohortConfig
        from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner

        configs = [
            CohortConfig(
                name="a",
                state_dir=str(tmp_path / "a"),
                horizon="30d",
                size_profile="5k",
                use_llm=False,
            ),
            CohortConfig(
                name="b",
                state_dir=str(tmp_path / "b"),
                horizon="3m",
                size_profile="10k",
                use_llm=False,
            ),
        ]
        orch = DailyRunner(
            configs,
            DEFAULT_GENERATION_CONFIG,
            generation_id="gen_test",
            generation_commit="test-commit",
            state_dir=tmp_path,
        )
        try:
            assert len(orch.cohorts) == 2
            assert orch.cohorts[0].config.name == "a"
            assert orch.cohorts[1].config.name == "b"
        finally:
            orch.close()



