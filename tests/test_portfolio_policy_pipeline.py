"""Portfolio-policy integration at the committee and policy evaluation boundary."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicy, PortfolioPolicyConfig, PortfolioRiskContext


def _empty_context() -> PortfolioRiskContext:
    return PortfolioRiskContext(
        portfolio_value=100_000.0, cash=100_000.0, positions=(), pending_positions=(),
        sectors={"MSFT": "Technology"}, annualized_volatility={"MSFT": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES["100k"], DEFAULT_GENERATION_CONFIG.portfolio_policy),
    )


def _signal(**overrides: object) -> dict:
    return {
        "ticker": "MSFT", "direction": "long", "score": 1.0, "strategy": "earnings_call",
        "event_key": "event-msft-q2", "source_event_keys": ("native-disclosure-1",),
        "strategy_tags": ("earnings_call", "material-event"), "risk_tags": ("event:msft-q2",),
        **overrides,
    }


def _oversized(**changes: object) -> TradeRecommendation:
    return TradeRecommendation(**{
        "ticker": "MSFT", "direction": "long", "position_size_pct": 0.50, "confidence": 0.9,
        "rationale": "test", "contributing_strategies": ["earnings_call"], "event_key": "untrusted-event",
        "source_event_keys": ("untrusted-source",), "strategy_tags": ("untrusted-tag",),
        "risk_tags": ("untrusted-risk",), "journal_only": False, **changes,
    })


@pytest.mark.parametrize(("enabled", "method"), [(True, "_llm_synthesize"), (False, "_rule_based_synthesize")])
def test_horizon_result_passes_through_finalize_and_portfolio_policy(enabled: bool, method: str) -> None:
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=enabled)
    with patch.object(committee, method, return_value=[_oversized()]):
        horizon_recs = committee.synthesize_horizon("30d", [_signal()])
    result, decisions = PortfolioPolicy().evaluate(committee._finalize_recommendations(horizon_recs, [_signal()]), _empty_context())
    assert len(decisions) == 1 and result[0].position_size_pct == 0.072


def test_duplicate_recommendation_choice_is_permutation_invariant() -> None:
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    neutral = _oversized(position_size_pct=0.05, regime_alignment="neutral")
    aligned = _oversized(position_size_pct=0.05, regime_alignment="aligned")
    assert committee._finalize_recommendations([neutral, aligned], [_signal()]) == committee._finalize_recommendations([aligned, neutral], [_signal()])


@pytest.mark.parametrize("reverse", [False, True])
def test_policy_candidate_identity_is_unique_per_ticker_direction_across_events(reverse: bool) -> None:
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    signals = [_signal(), _signal(strategy="filing_analysis", event_key="event-msft-filing", source_event_keys=("native-filing-2",))]
    recs = [_oversized(position_size_pct=0.05, event_key="event-msft-q2"), _oversized(position_size_pct=0.04, event_key="event-msft-filing")]
    if reverse:
        signals.reverse()
        recs.reverse()
    result, decisions = PortfolioPolicy().evaluate(committee._finalize_recommendations(recs, signals), _empty_context())
    assert len(result) == len(decisions) == 1
    rec, dec = result[0], decisions[0]
    assert (dec.ticker, dec.direction, dec.event_key, rec.event_key) == ("MSFT", "long", "event-msft-filing", "event-msft-filing")
    assert (dec.requested_weight, dec.approved_weight) == (0.072, 0.072)
    assert rec.contributing_strategies == ["earnings_call", "filing_analysis"] and rec.source_event_keys == ("native-disclosure-1", "native-filing-2")


def test_post_pass_derives_attribution_from_matching_input_signals() -> None:
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    second = _signal(strategy="filing_analysis", event_key="event-msft-filing", source_event_keys=("native-filing-2",), strategy_tags=("filing_analysis",), risk_tags=("event:msft-filing",))
    unrelated = _signal(ticker="AAPL", event_key="event-aapl")
    result, _ = PortfolioPolicy().evaluate(committee._finalize_recommendations([_oversized()], [_signal(), second, unrelated]), _empty_context())
    assert len(result) == 1
    rec = result[0]
    assert rec.event_key == "event-msft-filing" and rec.source_event_keys == ("native-disclosure-1", "native-filing-2")
    assert rec.strategy_tags == ("earnings_call", "filing_analysis", "material-event")
    assert rec.risk_tags == ("event:msft-filing", "event:msft-q2")
    assert rec.contributing_strategies == ["earnings_call", "filing_analysis"] and rec.journal_only is False
