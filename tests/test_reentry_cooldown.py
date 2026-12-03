"""Re-entry cooldown: block names stopped out within the cooldown window."""
from decimal import Decimal
from unittest.mock import MagicMock

from tradingagents.strategies.execution import AccountState
from tradingagents.strategies.trading.risk_gate import (
    RiskGate,
    RiskGateConfig,
)


class TestRiskGateConfigCooldown:
    def test_default_cooldown_is_zero(self):
        assert RiskGateConfig().reentry_cooldown_days == 0

    def test_from_dict_reads_risk_discipline(self):
        cfg = RiskGateConfig.from_dict(
            {"autoresearch": {"risk_discipline": {"reentry_cooldown_days": 7}}}
        )
        assert cfg.reentry_cooldown_days == 7

    def test_from_dict_defaults_to_zero(self):
        assert RiskGateConfig.from_dict({"autoresearch": {}}).reentry_cooldown_days == 0


def _gate(cooldown_days=7):
    ledger = MagicMock()
    ledger.account_state.return_value = AccountState(
        "cohort",
        Decimal("50000"),
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
        Decimal("50000"),
        Decimal("50000"),
        Decimal("50000"),
    )
    ledger.open_positions.return_value = []
    cfg = RiskGateConfig(total_capital=50_000, reentry_cooldown_days=cooldown_days)
    return RiskGate(cfg, ledger=ledger)


class TestRiskGateCooldownGate:
    def test_cooling_ticker_rejected(self):
        gate = _gate()
        gate.set_cooling_tickers({"CRWD"})
        passed, reason = gate.check("CRWD", "long", 1000.0, "quantum_readiness")
        assert passed is False
        assert "cooldown" in reason

    def test_non_cooling_ticker_allowed(self):
        gate = _gate()
        gate.set_cooling_tickers({"CRWD"})
        passed, _ = gate.check("MSFT", "long", 1000.0, "congressional_trades")
        assert passed is True

    def test_no_cooling_set_allows_all(self):
        gate = _gate()
        passed, _ = gate.check("CRWD", "long", 1000.0, "quantum_readiness")
        assert passed is True
