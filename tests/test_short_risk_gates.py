"""Tests for short-specific risk gates and authoritative scalar validation in PortfolioPolicy.size_order."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)


def _base_context() -> PortfolioRiskContext:
    cfg = PortfolioPolicyConfig.from_size_profile(
        SIZE_PROFILES["50k"], DEFAULT_GENERATION_CONFIG.portfolio_policy
    )
    return PortfolioRiskContext(
        portfolio_value=50_000.0,
        cash=50_000.0,
        positions=(),
        pending_positions=(),
        sectors={"AAPL": "Technology"},
        annualized_volatility={"AAPL": 0.25},
        earnings_dates={},
        short_interest={},
        borrow_available={"AAPL": True},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        net_equity=Decimal("50000"),
        buying_power=Decimal("50000"),
        cash_decimal=Decimal("50000"),
        margin_used_decimal=Decimal("0"),
        high_water_mark=Decimal("50000"),
    )


def _short_rec() -> TradeRecommendation:
    return TradeRecommendation("AAPL", "short", 0.10, 0.8, "catalyst", ["filing_analysis"])


NON_FINITE_OR_NEGATIVE_DECIMALS = [
    Decimal("NaN"),
    Decimal("Infinity"),
    Decimal("-Infinity"),
    Decimal("-1"),
]


@pytest.mark.parametrize("value", NON_FINITE_OR_NEGATIVE_DECIMALS)
def test_size_order_rejects_nonfinite_or_negative_reference_price(value: Decimal) -> None:
    ctx = _base_context()
    with pytest.raises(ValueError, match="reference_price"):
        PortfolioPolicy().size_order(_short_rec(), ctx, value)


@pytest.mark.parametrize("value", NON_FINITE_OR_NEGATIVE_DECIMALS)
def test_size_order_rejects_nonfinite_or_negative_pending_bp_used(value: Decimal) -> None:
    ctx = replace(_base_context(), pending_bp_used=value)
    with pytest.raises(ValueError, match="pending_bp_used"):
        PortfolioPolicy().size_order(_short_rec(), ctx, Decimal("100"))


@pytest.mark.parametrize(
    "field",
    ["net_equity", "buying_power", "high_water_mark", "margin_used_decimal"],
)
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_authoritative_account_rejects_nonfinite_fields(
    field: str, value: str
) -> None:
    ctx = replace(_base_context(), **{field: Decimal(value)})
    match_name = "margin_used" if field == "margin_used_decimal" else field
    with pytest.raises(ValueError, match=f"authoritative {match_name}"):
        PortfolioPolicy().size_order(_short_rec(), ctx, Decimal("100"))


@pytest.mark.parametrize("field", ["high_water_mark", "margin_used_decimal"])
def test_authoritative_account_rejects_negative_non_deficit_fields(field: str) -> None:
    ctx = replace(_base_context(), **{field: Decimal("-1")})
    match_name = "margin_used" if field == "margin_used_decimal" else field
    with pytest.raises(ValueError, match=f"authoritative {match_name}"):
        PortfolioPolicy().size_order(_short_rec(), ctx, Decimal("100"))


@pytest.mark.parametrize("field", ["net_equity", "buying_power"])
def test_authoritative_account_negative_deficit_returns_collateral_deficiency(field: str) -> None:
    ctx = replace(_base_context(), **{field: Decimal("-1")})
    decision = PortfolioPolicy().size_order(_short_rec(), ctx, Decimal("100"))
    assert decision.approved_qty == 0 and decision.hard_rejected is True
    assert "collateral_deficiency" in decision.reason
