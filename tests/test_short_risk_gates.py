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


NON_FINITE_OR_NEGATIVE = [float("nan"), float("inf"), float("-inf"), -1.0]


@pytest.mark.parametrize("field", ["position_value", "margin_required"])
@pytest.mark.parametrize("value", NON_FINITE_OR_NEGATIVE)
def test_pending_risk_entry_rejects_nonfinite_or_negative_values(field, value):
    ledger = _make_ledger()
    gate = RiskGate(RiskGateConfig(total_capital=50_000), ledger=ledger)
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
    gate = RiskGate(RiskGateConfig(total_capital=50_000), ledger=ledger)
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
    gate = RiskGate(RiskGateConfig(total_capital=50_000), ledger=ledger)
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
