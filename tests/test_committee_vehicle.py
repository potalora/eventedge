"""Tests for portfolio committee vehicle selection and short book limits."""
from __future__ import annotations

from datetime import date

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import PortfolioSizeProfile
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_portfolio_risk_context,
)


def _evaluate(signals, *, short_eligible: bool, max_short_exposure: float = 0.15):
    profile = PortfolioSizeProfile(
        name="test", total_capital=50_000, max_position_pct=0.10,
        min_position_value=2_500, max_positions=15,
        sector_concentration_cap=0.30, cash_reserve_pct=0.15,
        short_eligible=short_eligible,
        max_short_exposure_pct=max_short_exposure,
        max_correlated_shorts=2,
    )
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    horizon_recs = committee.synthesize_horizon("30d", signals)
    filtered = [r for r in horizon_recs if r.direction != "short" or profile.short_eligible]
    finalized = committee._finalize_recommendations(filtered, signals) if filtered else []
    policy_cfg = PortfolioPolicyConfig.from_size_profile(
        profile, DEFAULT_GENERATION_CONFIG.portfolio_policy
    )
    ctx = build_portfolio_risk_context(
        portfolio_value=50_000.0,
        cash=50_000.0,
        current_positions=[],
        pending_positions=[],
        annualized_volatility_evidence={s["ticker"]: 0.25 for s in signals},
        earnings_dates={},
        short_interest={},
        borrow_available={s["ticker"]: True for s in signals},
        margin_used=0.0,
        consumed_event_keys=[],
        config=policy_cfg,
    )
    recs, _decisions = PortfolioPolicy().evaluate(finalized, ctx)
    return recs


class TestCommitteeVehicleSelection:
    def test_short_signal_accepted_when_eligible(self):
        signals = [
            {"ticker": "AAPL", "direction": "short", "score": 0.8, "strategy": "litigation", "metadata": {}},
            {"ticker": "AAPL", "direction": "short", "score": 0.7, "strategy": "congressional_trades", "metadata": {}},
        ]
        recs = _evaluate(signals, short_eligible=True)
        assert len(recs) >= 1
        assert recs[0].direction == "short"

    def test_short_signal_dropped_when_ineligible(self):
        signals = [
            {"ticker": "AAPL", "direction": "short", "score": 0.8, "strategy": "litigation", "metadata": {}},
            {"ticker": "AAPL", "direction": "short", "score": 0.7, "strategy": "congressional_trades", "metadata": {}},
        ]
        recs = _evaluate(signals, short_eligible=False)
        short_recs = [r for r in recs if r.direction == "short"]
        assert len(short_recs) == 0

    def test_long_signals_unaffected_by_short_ineligibility(self):
        signals = [
            {"ticker": "MSFT", "direction": "long", "score": 0.8, "strategy": "earnings_call", "metadata": {}},
            {"ticker": "MSFT", "direction": "long", "score": 0.7, "strategy": "insider_activity", "metadata": {}},
        ]
        recs = _evaluate(signals, short_eligible=False)
        assert len(recs) >= 1
        assert recs[0].direction == "long"

    def test_short_exposure_capped(self):
        signals = []
        for i, strat_pair in enumerate([
            ("litigation", "congressional_trades"),
            ("regulatory_pipeline", "supply_chain"),
        ]):
            for strat in strat_pair:
                signals.append({
                    "ticker": f"T{i}", "direction": "short", "score": 0.9,
                    "strategy": strat, "metadata": {},
                })
        recs = _evaluate(signals, short_eligible=True, max_short_exposure=0.15)
        short_recs = [r for r in recs if r.direction == "short"]
        total_short_pct = sum(r.position_size_pct for r in short_recs)
        assert total_short_pct <= 0.15 + 0.001
