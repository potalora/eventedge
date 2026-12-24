"""Re-entry cooldown: block names stopped out within the cooldown window."""
from decimal import Decimal

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import GenerationConfig, SIZE_PROFILES
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)


class TestCooldownConfigWiring:
    def test_default_cooldown_is_seven(self):
        assert DEFAULT_GENERATION_CONFIG.risk_discipline.reentry_cooldown_days == 7

    def test_from_dict_reads_risk_discipline(self, tmp_path):
        cfg = GenerationConfig.from_dict(
            {"risk_discipline": {"reentry_cooldown_days": 7}}
        )
        assert cfg.risk_discipline.reentry_cooldown_days == 7
        ledger = PortfolioLedger(tmp_path / "l.db", "cohort", Decimal("50000"))
        try:
            bridge = ExecutionBridge(cfg, ledger=ledger)
            assert bridge._reentry_cooldown_days == 7
        finally:
            ledger.close()

    def test_from_dict_defaults_to_seven(self):
        assert GenerationConfig.from_dict({}).risk_discipline.reentry_cooldown_days == 7


def _ctx(cooling_tickers: set[str] | frozenset[str] = frozenset()) -> PortfolioRiskContext:
    cfg = PortfolioPolicyConfig.from_size_profile(
        SIZE_PROFILES["50k"], DEFAULT_GENERATION_CONFIG.portfolio_policy
    )
    return PortfolioRiskContext(
        portfolio_value=50_000.0,
        cash=50_000.0,
        positions=(),
        pending_positions=(),
        sectors={"CRWD": "Technology", "MSFT": "Technology"},
        annualized_volatility={"CRWD": 0.25, "MSFT": 0.20},
        earnings_dates={},
        short_interest={},
        borrow_available={},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        net_equity=Decimal("50000"),
        buying_power=Decimal("50000"),
        cooling_tickers=frozenset(cooling_tickers),
    )


class TestPortfolioPolicyCooldownGate:
    def test_cooling_ticker_rejected(self):
        rec = TradeRecommendation("CRWD", "long", 0.05, 0.8, "catalyst", ["earnings_call"])
        res = PortfolioPolicy().size_order(rec, _ctx({"CRWD"}), Decimal("100"))
        assert res.approved_qty == 0 and res.hard_rejected is True
        assert "cooldown" in res.reason

    def test_non_cooling_ticker_allowed(self):
        rec = TradeRecommendation("MSFT", "long", 0.05, 0.8, "catalyst", ["earnings_call"])
        res = PortfolioPolicy().size_order(rec, _ctx({"CRWD"}), Decimal("100"))
        assert res.approved_qty > 0 and res.hard_rejected is False

    def test_no_cooling_set_allows_all(self):
        rec = TradeRecommendation("CRWD", "long", 0.05, 0.8, "catalyst", ["earnings_call"])
        res = PortfolioPolicy().size_order(rec, _ctx(), Decimal("100"))
        assert res.approved_qty > 0 and res.hard_rejected is False
