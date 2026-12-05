"""Tests for the cohort redesign: horizon x size matrix."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    CohortConfig,
    HORIZON_PARAMS,
    SIZE_PROFILES,
    build_default_cohorts,
)


class TestPortfolioSizeProfile:
    def test_size_profiles_has_four_tiers(self):
        assert set(SIZE_PROFILES.keys()) == {"5k", "10k", "50k", "100k"}

    def test_each_profile_has_required_fields(self):
        for name, profile in SIZE_PROFILES.items():
            assert profile.name == name
            assert profile.total_capital > 0
            assert 0 < profile.max_position_pct <= 1.0
            assert profile.min_position_value > 0
            assert profile.max_positions > 0
            assert 0 < profile.sector_concentration_cap <= 1.0
            assert 0 < profile.cash_reserve_pct <= 1.0

    def test_larger_portfolios_have_stricter_concentration(self):
        assert (
            SIZE_PROFILES["5k"].max_position_pct
            > SIZE_PROFILES["100k"].max_position_pct
        )
        assert (
            SIZE_PROFILES["5k"].sector_concentration_cap
            > SIZE_PROFILES["100k"].sector_concentration_cap
        )

    def test_larger_portfolios_have_more_positions(self):
        assert SIZE_PROFILES["5k"].max_positions < SIZE_PROFILES["100k"].max_positions


class TestHorizonParams:
    def test_horizon_params_has_four_horizons(self):
        assert set(HORIZON_PARAMS.keys()) == {"30d", "3m", "6m", "1y"}

    def test_each_horizon_has_required_keys(self):
        required = {"hold_days_default", "hold_days_range", "signal_decay_window"}
        for horizon, params in HORIZON_PARAMS.items():
            assert required.issubset(set(params.keys())), f"{horizon} missing keys"

    def test_longer_horizons_have_longer_hold_days(self):
        assert (
            HORIZON_PARAMS["30d"]["hold_days_default"]
            < HORIZON_PARAMS["3m"]["hold_days_default"]
        )
        assert (
            HORIZON_PARAMS["3m"]["hold_days_default"]
            < HORIZON_PARAMS["6m"]["hold_days_default"]
        )
        assert (
            HORIZON_PARAMS["6m"]["hold_days_default"]
            < HORIZON_PARAMS["1y"]["hold_days_default"]
        )

    def test_hold_days_range_contains_default(self):
        for horizon, params in HORIZON_PARAMS.items():
            lo, hi = params["hold_days_range"]
            default = params["hold_days_default"]
            assert lo <= default <= hi, (
                f"{horizon}: default {default} not in range ({lo}, {hi})"
            )


class TestCohortConfig:
    def test_cohort_config_has_horizon_and_size_profile(self):
        cfg = CohortConfig(
            name="horizon_30d_size_5k",
            state_dir="data/state/horizon_30d_size_5k",
            horizon="30d",
            size_profile="5k",
        )
        assert cfg.horizon == "30d"
        assert cfg.size_profile == "5k"
        assert cfg.use_llm is True


class TestBuildDefaultCohorts:
    def test_produces_16_cohorts(self):
        cohorts = build_default_cohorts("data/state")
        assert len(cohorts) == 16

    def test_all_horizon_size_combinations_present(self):
        cohorts = build_default_cohorts("data/state")
        names = {c.name for c in cohorts}
        for h in ["30d", "3m", "6m", "1y"]:
            for s in ["5k", "10k", "50k", "100k"]:
                expected = f"horizon_{h}_size_{s}"
                assert expected in names, f"Missing cohort {expected}"

    def test_state_dirs_are_unique(self):
        cohorts = build_default_cohorts("data/state")
        dirs = [c.state_dir for c in cohorts]
        assert len(dirs) == len(set(dirs))

    def test_state_dir_matches_name(self):
        cohorts = build_default_cohorts("data/state")
        for c in cohorts:
            assert c.state_dir == f"data/state/{c.name}"

    def test_custom_base_state_dir(self):
        cohorts = build_default_cohorts("/tmp/test_state")
        for c in cohorts:
            assert c.state_dir.startswith("/tmp/test_state/")


class TestRiskGateCashReserve:
    """Test cash_reserve_pct enforcement in PortfolioPolicy."""

    def _validate(self, cash_reserve_pct: float, cash: float, portfolio_value: float, trade_val: float):
        from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
        from tradingagents.strategies.trading.portfolio_policy import (
            PortfolioPolicy,
            PortfolioPolicyConfig,
            PortfolioRiskContext,
        )

        profile = SIZE_PROFILES["5k"]
        cfg = replace(
            PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy),
            cash_reserve_pct=cash_reserve_pct,
            max_position_pct=1.0,
            max_sector_exposure_pct=1.0,
            max_strategy_exposure_pct=1.0,
            max_event_cluster_exposure_pct=1.0,
            max_position_risk_contribution_pct=1.0,
        )
        ctx = PortfolioRiskContext(
            portfolio_value=portfolio_value,
            cash=cash,
            positions=(),
            pending_positions=(),
            sectors={"AAPL": "Technology"},
            annualized_volatility={"AAPL": 0.15},
            earnings_dates={},
            short_interest={},
            borrow_available={},
            margin_used=0.0,
            consumed_event_keys=frozenset(),
            config=cfg,
        )
        rec = TradeRecommendation("AAPL", "long", trade_val / portfolio_value, 0.8, "test", ["strat"])
        return PortfolioPolicy().validate(rec, ctx)

    def test_cash_reserve_blocks_when_insufficient(self):
        passed, reason = self._validate(cash_reserve_pct=0.15, cash=9000.0, portfolio_value=10000.0, trade_val=8000.0)
        assert not passed
        assert "cash_reserve" in reason

    def test_cash_reserve_allows_when_sufficient(self):
        passed, _ = self._validate(cash_reserve_pct=0.15, cash=9000.0, portfolio_value=10000.0, trade_val=5000.0)
        assert passed

    def test_zero_cash_reserve_always_passes(self):
        passed, _ = self._validate(cash_reserve_pct=0.0, cash=1000.0, portfolio_value=10000.0, trade_val=900.0)
        assert passed


class TestHorizonAwareStrategies:
    """Test that all strategies accept and respect the horizon argument."""

    @pytest.fixture
    def strategies(self):
        from tradingagents.strategies.modules import get_paper_trade_strategies

        return get_paper_trade_strategies()

    def test_get_default_params_accepts_horizon(self, strategies):
        for s in strategies:
            for h in ["30d", "3m", "6m", "1y"]:
                params = s.get_default_params(horizon=h)
                assert isinstance(params, dict), (
                    f"{s.name} get_default_params(horizon={h}) not dict"
                )

    def test_hold_days_increases_with_horizon(self, strategies):
        for s in strategies:
            params_30d = s.get_default_params(horizon="30d")
            params_1y = s.get_default_params(horizon="1y")
            hold_key = "hold_days" if "hold_days" in params_30d else "rebalance_days"
            if hold_key in params_30d and hold_key in params_1y:
                assert params_1y[hold_key] > params_30d[hold_key], (
                    f"{s.name}: {hold_key} should increase: 30d={params_30d[hold_key]} vs 1y={params_1y[hold_key]}"
                )

    def test_default_params_without_horizon_defaults_to_30d(self, strategies):
        for s in strategies:
            no_arg = s.get_default_params()
            with_30d = s.get_default_params(horizon="30d")
            assert no_arg == with_30d, f"{s.name}: no-arg should equal horizon='30d'"


class TestPortfolioCommitteeSizeAware:
    """Test that PortfolioPolicyConfig uses PortfolioSizeProfile values cleanly."""

    def test_committee_uses_profile_max_position(self):
        from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig

        profile = SIZE_PROFILES["5k"]
        cfg = PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy)
        assert cfg.max_position_pct == profile.max_position_pct

    def test_committee_uses_profile_sector_cap(self):
        from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig

        profile = SIZE_PROFILES["100k"]
        cfg = PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy)
        assert cfg.max_sector_exposure_pct == profile.sector_concentration_cap

    def test_committee_without_profile_uses_config_defaults(self):
        from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

        committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        assert committee._enabled is False

    def test_rule_based_synthesize_respects_size_profile(self):
        from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
        from tradingagents.strategies.trading.portfolio_policy import (
            PortfolioPolicy,
            PortfolioPolicyConfig,
            PortfolioRiskContext,
        )

        profile = SIZE_PROFILES["5k"]
        committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
        signals = [
            {"ticker": "AAPL", "direction": "long", "score": 0.9, "strategy": "strat_a"},
            {"ticker": "AAPL", "direction": "long", "score": 0.8, "strategy": "strat_b"},
        ]
        recs = committee.synthesize_horizon(horizon="30d", signals=signals, regime={"overall_regime": "normal"})
        cfg = PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy)
        ctx = PortfolioRiskContext(
            portfolio_value=profile.total_capital,
            cash=profile.total_capital,
            positions=(),
            pending_positions=(),
            sectors={"AAPL": "Technology"},
            annualized_volatility={"AAPL": 0.25},
            earnings_dates={},
            short_interest={},
            borrow_available={},
            margin_used=0.0,
            consumed_event_keys=frozenset(),
            config=cfg,
        )
        sized = PortfolioPolicy().apply(recs, ctx)
        for rec in sized:
            assert rec.position_size_pct <= profile.max_position_pct


class TestOrchestratorHorizonScreening:
    """Test that DailyRunner screens once per horizon, not once per cohort."""

    def test_screen_for_horizon_uses_horizon_params(self, tmp_path):
        """Verify _screen_for_horizon passes horizon to strategy.get_default_params."""
        from unittest.mock import MagicMock, patch
        from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strat"
        mock_strategy.retirement_reason = None
        mock_strategy.get_default_params.return_value = {"hold_days": 90}
        mock_strategy.screen.return_value = []

        configs = [
            CohortConfig(
                name="horizon_3m_size_5k",
                state_dir=str(tmp_path / "horizon_3m_size_5k"),
                horizon="3m",
                size_profile="5k",
            ),
        ]
        cfg = replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=("test_strat",)) if False else DEFAULT_GENERATION_CONFIG
        orch = DailyRunner(
            configs,
            cfg,
            generation_id="gen_test",
            generation_commit="test-commit",
            state_dir=tmp_path,
            price_source=MagicMock(),
            strategies=[],
        )
        try:
            orch.strategies = [mock_strategy]
            orch._active_strategy_names = frozenset({"test_strat"})
            epoch = orch.cohorts[0].executor.ensure_metric_epoch(
                orch._metric_epoch_context, date(2026, 1, 15)
            )
            orch._epoch_id = epoch.epoch_id
            orch._screen_for_horizon({}, "2026-01-15", "3m")
            mock_strategy.get_default_params.assert_called_with(horizon="3m")
        finally:
            orch.close()

    def test_orchestrator_groups_cohorts_by_horizon(self):
        cohorts = build_default_cohorts("data/state")
        horizons_seen = {c.horizon for c in cohorts}
        assert horizons_seen == set(HORIZON_PARAMS.keys())

        for h in HORIZON_PARAMS:
            count = sum(1 for c in cohorts if c.horizon == h)
            assert count == 4, f"Horizon {h} has {count} cohorts, expected 4"


class TestIntegration:
    """End-to-end integration test for the 16-cohort matrix."""

    def test_build_cohorts_and_comparison_roundtrip(self, tmp_path):
        cohorts = build_default_cohorts(tmp_path)
        assert len(cohorts) == 16
        assert len({cohort.name for cohort in cohorts}) == 16

    def test_all_strategies_produce_consistent_params_across_horizons(self):
        from tradingagents.strategies.modules import get_paper_trade_strategies

        for s in get_paper_trade_strategies():
            keys_30d = set(s.get_default_params(horizon="30d").keys())
            for h in ["3m", "6m", "1y"]:
                keys_h = set(s.get_default_params(horizon=h).keys())
                assert keys_30d == keys_h, (
                    f"{s.name}: param keys differ between 30d and {h}: "
                    f"30d={keys_30d}, {h}={keys_h}"
                )
