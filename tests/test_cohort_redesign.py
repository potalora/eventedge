"""Tests for the 16-cohort horizon x size matrix, policy bounds, and horizon-aware strategies."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from unittest.mock import MagicMock

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, HORIZON_PARAMS, SIZE_PROFILES, build_default_cohorts
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicy, PortfolioPolicyConfig, PortfolioRiskContext


def test_size_profiles_and_horizon_params_matrix() -> None:
    assert set(SIZE_PROFILES) == {"5k", "10k", "50k", "100k"}
    for name, p in SIZE_PROFILES.items():
        assert p.name == name and p.total_capital > 0 and 0 < p.max_position_pct <= 1.0
        assert p.min_position_value > 0 and p.max_positions > 0
        assert 0 < p.sector_concentration_cap <= 1.0 and 0 < p.cash_reserve_pct <= 1.0
    assert SIZE_PROFILES["5k"].max_position_pct > SIZE_PROFILES["100k"].max_position_pct
    assert SIZE_PROFILES["5k"].sector_concentration_cap > SIZE_PROFILES["100k"].sector_concentration_cap
    assert SIZE_PROFILES["5k"].max_positions < SIZE_PROFILES["100k"].max_positions

    assert set(HORIZON_PARAMS) == {"30d", "3m", "6m", "1y"}
    for h, params in HORIZON_PARAMS.items():
        assert {"hold_days_default", "hold_days_range", "signal_decay_window"} <= set(params)
        lo, hi = params["hold_days_range"]
        assert lo <= params["hold_days_default"] <= hi, h
    defaults = [HORIZON_PARAMS[h]["hold_days_default"] for h in ("30d", "3m", "6m", "1y")]
    assert defaults == sorted(defaults) and len(set(defaults)) == 4


def test_build_default_cohorts_16_matrix() -> None:
    single = CohortConfig(name="horizon_30d_size_5k", state_dir="data/state/horizon_30d_size_5k", horizon="30d", size_profile="5k")
    assert (single.horizon, single.size_profile, single.use_llm) == ("30d", "5k", True)

    cohorts = build_default_cohorts("data/state")
    assert len(cohorts) == 16 and len({c.name for c in cohorts}) == 16
    assert {c.name for c in cohorts} == {f"horizon_{h}_size_{s}" for h in HORIZON_PARAMS for s in SIZE_PROFILES}
    assert all(c.state_dir == f"data/state/{c.name}" for c in cohorts)
    assert all(sum(1 for c in cohorts if c.horizon == h) == 4 for h in HORIZON_PARAMS)
    assert all(c.state_dir.startswith("/tmp/test_state/") for c in build_default_cohorts("/tmp/test_state"))


def test_cash_reserve_and_size_profile_policy_bounds() -> None:
    def _validate(cash_reserve_pct: float, cash: float, pv: float, trade_val: float):
        cfg = replace(
            PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["5k"], DEFAULT_GENERATION_CONFIG.portfolio_policy),
            cash_reserve_pct=cash_reserve_pct, max_position_pct=1.0, max_sector_exposure_pct=1.0, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0,
        )
        ctx = PortfolioRiskContext(portfolio_value=pv, cash=cash, positions=(), pending_positions=(), sectors={"AAPL": "Technology"}, annualized_volatility={"AAPL": 0.15}, earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0, consumed_event_keys=frozenset(), config=cfg)
        return PortfolioPolicy().validate(TradeRecommendation("AAPL", "long", trade_val / pv, 0.8, "test", ["strat"]), ctx)

    ok_block, reason = _validate(0.15, 9000.0, 10000.0, 8000.0)
    assert not ok_block and "cash_reserve" in reason
    assert _validate(0.15, 9000.0, 10000.0, 5000.0)[0] is True
    assert _validate(0.0, 1000.0, 10000.0, 900.0)[0] is True

    cfg_5k = PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["5k"], DEFAULT_GENERATION_CONFIG.portfolio_policy)
    cfg_100k = PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["100k"], DEFAULT_GENERATION_CONFIG.portfolio_policy)
    assert cfg_5k.max_position_pct == SIZE_PROFILES["5k"].max_position_pct
    assert cfg_100k.max_sector_exposure_pct == SIZE_PROFILES["100k"].sector_concentration_cap

    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    assert committee._enabled is False
    recs = committee.synthesize_horizon(horizon="30d", signals=[{"ticker": "AAPL", "direction": "long", "score": 0.9, "strategy": "a"}, {"ticker": "AAPL", "direction": "long", "score": 0.8, "strategy": "b"}], regime={"overall_regime": "normal"})
    ctx = PortfolioRiskContext(portfolio_value=SIZE_PROFILES["5k"].total_capital, cash=SIZE_PROFILES["5k"].total_capital, positions=(), pending_positions=(), sectors={"AAPL": "Technology"}, annualized_volatility={"AAPL": 0.25}, earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0, consumed_event_keys=frozenset(), config=cfg_5k)
    assert all(r.position_size_pct <= SIZE_PROFILES["5k"].max_position_pct for r in PortfolioPolicy().apply(recs, ctx))


def test_horizon_aware_strategies_contract() -> None:
    for s in get_paper_trade_strategies():
        p30 = s.get_default_params(horizon="30d")
        assert s.get_default_params() == p30
        for h in ("30d", "3m", "6m", "1y"):
            ph = s.get_default_params(horizon=h)
            assert isinstance(ph, dict) and set(ph) == set(p30), f"{s.name}/{h}"
        hold_key = "hold_days" if "hold_days" in p30 else "rebalance_days"
        p1y = s.get_default_params(horizon="1y")
        if hold_key in p30 and hold_key in p1y:
            assert p1y[hold_key] > p30[hold_key], s.name


def test_screen_for_horizon_uses_horizon_params(tmp_path) -> None:
    mock_strategy = MagicMock()
    mock_strategy.name = "test_strat"
    mock_strategy.retirement_reason = None
    mock_strategy.get_default_params.return_value = {"hold_days": 90}
    mock_strategy.screen.return_value = []
    configs = [CohortConfig(name="horizon_3m_size_5k", state_dir=str(tmp_path / "horizon_3m_size_5k"), horizon="3m", size_profile="5k")]
    with DailyRunner(configs, DEFAULT_GENERATION_CONFIG, generation_id="gen_test", generation_commit="test-commit", state_dir=tmp_path, price_source=MagicMock(), strategies=[]) as orch:
        orch.strategies = [mock_strategy]
        orch._active_strategy_names = frozenset({"test_strat"})
        orch._epoch_id = orch.cohorts[0].executor.ensure_metric_epoch(orch._metric_epoch_context, date(2026, 1, 15)).epoch_id
        orch._screen_for_horizon({}, "2026-01-15", "3m")
        mock_strategy.get_default_params.assert_called_with(horizon="3m")
