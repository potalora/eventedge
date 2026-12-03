"""Tests for short-specific risk gates."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from tradingagents.strategies.execution import AccountState
from tradingagents.strategies.trading.risk_gate import (
    PendingRiskEntry,
    RiskGate,
    RiskGateConfig,
    _estimate_borrow_cost,
)


def _make_ledger(cash=50_000, portfolio_value=50_000, positions=None):
    ledger = MagicMock()
    ledger.account_state.return_value = AccountState(
        "cohort",
        Decimal(str(cash)),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal(str(cash)),
        Decimal(str(portfolio_value)),
        Decimal(str(portfolio_value)),
    )
    ledger.open_positions.return_value = positions or []
    return ledger


class TestBorrowCostEstimation:
    def test_low_si(self):
        assert _estimate_borrow_cost(3.0) == 0.005

    def test_medium_si(self):
        assert _estimate_borrow_cost(10.0) == 0.02

    def test_high_si(self):
        assert _estimate_borrow_cost(25.0) == 0.05

    def test_hard_to_borrow(self):
        assert _estimate_borrow_cost(35.0) == 0.10


class TestShortRiskGates:
    def test_long_only_blocks_shorts(self):
        ledger = _make_ledger()
        gate = RiskGate(RiskGateConfig(long_only=True, total_capital=50_000), ledger=ledger)
        passed, reason = gate.check("AAPL", "short", 5000, "litigation")
        assert not passed
        assert "long_only" in reason

    def test_short_allowed_when_not_long_only(self):
        ledger = _make_ledger()
        gate = RiskGate(RiskGateConfig(long_only=False, total_capital=50_000), ledger=ledger)
        passed, _ = gate.check("AAPL", "short", 5000, "litigation")
        assert passed

    def test_earnings_blackout_blocks_short(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, earnings_blackout_days=5)
        gate = RiskGate(config, ledger=ledger)
        passed, reason = gate.check("AAPL", "short", 5000, "litigation", earnings_dates={"AAPL": 3})
        assert not passed
        assert "earnings_blackout" in reason

    def test_earnings_blackout_allows_long(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, earnings_blackout_days=5)
        gate = RiskGate(config, ledger=ledger)
        passed, _ = gate.check("AAPL", "long", 5000, "earnings_call", earnings_dates={"AAPL": 3})
        assert passed

    def test_earnings_blackout_allows_distant_earnings(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, earnings_blackout_days=5)
        gate = RiskGate(config, ledger=ledger)
        passed, _ = gate.check("AAPL", "short", 5000, "litigation", earnings_dates={"AAPL": 15})
        assert passed

    def test_borrow_cost_blocks_expensive_short(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, max_borrow_cost_pct=0.05)
        gate = RiskGate(config, ledger=ledger)
        passed, reason = gate.check("GME", "short", 5000, "litigation", short_interest={"GME": 35.0})
        assert not passed
        assert "borrow_cost" in reason

    def test_borrow_cost_allows_cheap_short(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, max_borrow_cost_pct=0.05)
        gate = RiskGate(config, ledger=ledger)
        passed, _ = gate.check("AAPL", "short", 5000, "litigation", short_interest={"AAPL": 3.0})
        assert passed

    def test_margin_utilization_blocks_when_high(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, max_margin_utilization_pct=0.70)
        gate = RiskGate(config, ledger=ledger)
        gate._margin_used = 37_500  # 75% of 50k
        passed, reason = gate.check("TSLA", "short", 5000, "litigation")
        assert not passed
        assert "margin_utilization" in reason

    def test_margin_utilization_allows_when_low(self):
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000, max_margin_utilization_pct=0.70)
        gate = RiskGate(config, ledger=ledger)
        gate._margin_used = 10_000  # 20%
        passed, _ = gate.check("TSLA", "short", 5000, "litigation")
        assert passed

    def test_disabled_gates_dont_block(self):
        """When gate values are 0 (disabled), shorts pass through."""
        ledger = _make_ledger()
        config = RiskGateConfig(long_only=False, total_capital=50_000)
        # All short gates default to 0 = disabled
        gate = RiskGate(config, ledger=ledger)
        passed, _ = gate.check("AAPL", "short", 5000, "litigation",
                               earnings_dates={"AAPL": 2}, short_interest={"AAPL": 40.0})
        assert passed


NON_FINITE_OR_NEGATIVE = [float("nan"), float("inf"), float("-inf"), -1.0]


@pytest.mark.parametrize("field", ["position_value", "margin_required"])
@pytest.mark.parametrize("value", NON_FINITE_OR_NEGATIVE)
def test_pending_risk_entry_rejects_nonfinite_or_negative_values(field, value):
    ledger = _make_ledger()
    gate = RiskGate(RiskGateConfig(long_only=False, total_capital=50_000), ledger=ledger)
    entry = replace(
        PendingRiskEntry("MSFT", ("litigation",), 1000.0, 500.0),
        **{field: value},
    )

    with pytest.raises(ValueError, match="invalid pending risk entry"):
        gate.check(
            "AAPL",
            "short",
            5000.0,
            "litigation",
            pending_entries=(entry,),
        )

    ledger.open_positions.assert_not_called()
    ledger.account_state.assert_not_called()


@pytest.mark.parametrize("field", ["position_value", "proposed_margin"])
@pytest.mark.parametrize("value", NON_FINITE_OR_NEGATIVE)
def test_proposed_risk_values_reject_nonfinite_or_negative(field, value):
    ledger = _make_ledger()
    gate = RiskGate(RiskGateConfig(long_only=False, total_capital=50_000), ledger=ledger)
    kwargs = {"position_value": 5000.0, "proposed_margin": 1000.0}
    kwargs[field] = value

    with pytest.raises(ValueError, match=field):
        gate.check(
            "AAPL",
            "short",
            kwargs["position_value"],
            "litigation",
            proposed_margin=kwargs["proposed_margin"],
        )

    ledger.open_positions.assert_not_called()
    ledger.account_state.assert_not_called()


@pytest.mark.parametrize(
    "field",
    ["net_equity", "buying_power", "high_water_mark", "margin_used"],
)
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "-1"])
def test_authoritative_account_rejects_nonfinite_or_negative_fields(field, value):
    ledger = _make_ledger()
    gate = RiskGate(RiskGateConfig(long_only=False, total_capital=50_000), ledger=ledger)
    account = replace(
        AccountState(
            "cohort",
            Decimal("50000"),
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
            Decimal("50000"),
            Decimal("50000"),
            Decimal("50000"),
        ),
        **{field: Decimal(value)},
    )

    with pytest.raises(ValueError, match=f"authoritative {field}"):
        gate.check(
            "AAPL",
            "short",
            5000.0,
            "litigation",
            authoritative_account=account,
        )

    ledger.open_positions.assert_not_called()
    ledger.account_state.assert_not_called()
