"""Risk gate: hard portfolio safety controls orthogonal to ``PortfolioPolicy``.

``PortfolioPolicy`` owns portfolio construction and exposure limits
(max_positions, max_position_pct, duplicate_ticker, cash_reserve, short
eligibility/exposure/margin-buffer, inverse-vol caps). ``RiskGate`` enforces
the orthogonal hard safety controls (per-strategy count, min position value,
daily loss limit, max drawdown, re-entry cooldown, and buying power).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping

from tradingagents.strategies.execution import AccountState
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioRiskContext,
)

if TYPE_CHECKING:
    from tradingagents.strategies.config import GenerationConfig
    from tradingagents.strategies.trading.portfolio_committee import (
        TradeRecommendation,
    )

logger = logging.getLogger(__name__)


@dataclass
class RiskGateConfig:
    """Orthogonal hard risk parameters."""

    total_capital: float = 5000.0
    max_positions: int = 8
    max_position_pct: float = 0.15
    min_position_value: float = 100.0
    daily_loss_limit_pct: float = 0.03
    max_drawdown_pct: float = 0.15
    per_strategy_max: int = 3
    global_stop_loss_pct: float = 0.08
    long_only: bool = True
    reentry_cooldown_days: int = 0
    short_squeeze_stop_pct: float = 0.15

    @classmethod
    def from_config(cls, config: GenerationConfig | Mapping[str, Any]) -> RiskGateConfig:
        """Build from typed ``GenerationConfig`` (or legacy nested mapping)."""
        if not isinstance(config, Mapping) and hasattr(config, "risk_gate"):
            rg = config.risk_gate
            rd = config.risk_discipline
            return cls(
                total_capital=float(config.total_capital),
                max_positions=int(rg.max_positions),
                max_position_pct=float(rg.max_position_pct),
                min_position_value=float(rg.min_position_value),
                daily_loss_limit_pct=float(rg.daily_loss_limit_pct),
                max_drawdown_pct=float(rg.max_drawdown_pct),
                per_strategy_max=int(rg.per_strategy_max),
                global_stop_loss_pct=float(rg.global_stop_loss_pct),
                long_only=bool(rg.long_only),
                reentry_cooldown_days=int(rd.reentry_cooldown_days),
                short_squeeze_stop_pct=0.15,
            )
        ar = config.get("autoresearch", config) if isinstance(config, Mapping) else {}
        rg_map = ar.get("risk_gate", {}) if isinstance(ar, Mapping) else {}
        rd_map = ar.get("risk_discipline", {}) if isinstance(ar, Mapping) else {}
        return cls(
            total_capital=float(ar.get("total_capital", 5000.0)),
            max_positions=int(rg_map.get("max_positions", 8)),
            max_position_pct=float(rg_map.get("max_position_pct", 0.15)),
            min_position_value=float(rg_map.get("min_position_value", 100.0)),
            daily_loss_limit_pct=float(rg_map.get("daily_loss_limit_pct", 0.03)),
            max_drawdown_pct=float(rg_map.get("max_drawdown_pct", 0.15)),
            per_strategy_max=int(rg_map.get("per_strategy_max", 3)),
            global_stop_loss_pct=float(rg_map.get("global_stop_loss_pct", 0.08)),
            long_only=bool(rg_map.get("long_only", True)),
            reentry_cooldown_days=int(rd_map.get("reentry_cooldown_days", 0)),
            short_squeeze_stop_pct=float(rg_map.get("short_squeeze_stop_pct", 0.15)),
        )

    @classmethod
    def from_dict(cls, config: GenerationConfig | Mapping[str, Any]) -> RiskGateConfig:
        return cls.from_config(config)


@dataclass(frozen=True)
class PendingRiskEntry:
    """Deterministic risk reservation for an earlier due entry intent."""

    ticker: str
    strategies: tuple[str, ...]
    position_value: float
    margin_required: float = 0.0


class RiskGate:
    """Enforces orthogonal hard safety controls alongside ``PortfolioPolicy``."""

    def __init__(
        self,
        config: RiskGateConfig,
        *,
        ledger: Any = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self._high_water_mark: float = config.total_capital
        self._daily_losses: float = 0.0
        self._cooling_tickers: set[str] = set()

    def _read_account_values(self) -> tuple[float, float]:
        if self.ledger is not None:
            state = self.ledger.account_state()
            return float(state.net_equity), float(state.buying_power)
        return float(self.config.total_capital), float(self.config.total_capital)

    def set_cooling_tickers(self, tickers: set[str]) -> None:
        """Set tickers in re-entry cooldown (stopped out within the cooldown window)."""
        self._cooling_tickers = set(tickers)

    @staticmethod
    def _open_trade_strategies(trade: dict) -> set[str]:
        """Read multi-contributor or scalar strategy provenance."""
        raw = trade.get("strategies")
        if isinstance(raw, str):
            strategies = {raw}
        elif isinstance(raw, (list, tuple, set)):
            strategies = {str(item) for item in raw if str(item)}
        else:
            strategies = set()
        legacy = trade.get("strategy")
        if isinstance(legacy, str) and legacy:
            strategies.add(legacy)
        return strategies

    def check(
        self,
        ticker: str,
        direction: str,
        position_value: float,
        strategy: str | tuple[str, ...],
        open_trades: list[dict] | None = None,
        *,
        authoritative_account: AccountState | None = None,
        pending_entries: tuple[PendingRiskEntry, ...] = (),
        proposed_margin: float = 0.0,
        daily_loss_equity: float | None = None,
        session_realized_net: float | None = None,
        recommendation: TradeRecommendation | None = None,
        portfolio_context: PortfolioRiskContext | None = None,
        overnight_gap_pct: float | None = None,
    ) -> tuple[bool, str]:
        """Run PortfolioPolicy + orthogonal hard safety gates. Returns (passed, reason)."""
        _ = direction
        open_trades = open_trades or []
        if recommendation is not None or portfolio_context is not None:
            if recommendation is None or portfolio_context is None:
                return False, "portfolio_policy:missing_context"
            passed, reason = PortfolioPolicy().validate(
                recommendation,
                portfolio_context,
                overnight_gap_pct=overnight_gap_pct,
            )
            if not passed:
                return False, f"portfolio_policy:{reason}"

        current_strategies = (strategy,) if isinstance(strategy, str) else strategy
        self._require_nonnegative_finite(position_value, "position_value")
        self._require_nonnegative_finite(proposed_margin, "proposed_margin")
        if any(
            not entry.ticker
            or not entry.strategies
            or not math.isfinite(entry.position_value)
            or entry.position_value < 0
            or not math.isfinite(entry.margin_required)
            or entry.margin_required < 0
            for entry in pending_entries
        ):
            raise ValueError("invalid pending risk entry")
        if authoritative_account is not None:
            for field_name in (
                "net_equity",
                "buying_power",
                "high_water_mark",
                "margin_used",
            ):
                self._require_nonnegative_finite(
                    getattr(authoritative_account, field_name),
                    f"authoritative {field_name}",
                )
        pending_buying_power = sum(
            entry.margin_required if entry.margin_required > 0 else entry.position_value
            for entry in pending_entries
        )

        # 1. Per-strategy limit
        for current_strategy in current_strategies:
            strategy_count = sum(
                1
                for trade in open_trades
                if current_strategy in self._open_trade_strategies(trade)
            ) + sum(
                1 for entry in pending_entries if current_strategy in entry.strategies
            )
            if strategy_count >= self.config.per_strategy_max:
                return False, (
                    f"per_strategy_max: {current_strategy} has "
                    f"{strategy_count}/{self.config.per_strategy_max}"
                )

        # 2. Position size floor
        if position_value < self.config.min_position_value:
            return (
                False,
                f"min_position_value: ${position_value:.0f} < ${self.config.min_position_value:.0f}",
            )

        if authoritative_account is None:
            portfolio_value, buying_power = self._read_account_values()
            high_water_mark = self._high_water_mark
        else:
            portfolio_value = float(authoritative_account.net_equity)
            buying_power = float(authoritative_account.buying_power)
            high_water_mark = float(authoritative_account.high_water_mark)
        available_buying_power = buying_power - pending_buying_power

        # 3. Daily loss limit
        loss_base = portfolio_value if daily_loss_equity is None else daily_loss_equity
        losses = (
            self._daily_losses
            if session_realized_net is None
            else max(-session_realized_net, 0.0)
        )
        if losses > 0 and losses >= loss_base * self.config.daily_loss_limit_pct:
            return False, f"daily_loss_limit: ${losses:.0f} losses today"

        # 4. Max drawdown
        if high_water_mark > 0:
            drawdown = (high_water_mark - portfolio_value) / high_water_mark
            if drawdown >= self.config.max_drawdown_pct:
                return (
                    False,
                    f"max_drawdown: {drawdown:.1%} >= {self.config.max_drawdown_pct:.0%}",
                )

        # 5. Re-entry cooldown
        if ticker in self._cooling_tickers:
            return False, f"cooldown: {ticker} stopped out recently"

        # 6. Buying power check
        required_buying_power = (
            proposed_margin if proposed_margin > 0 else position_value
        )
        if required_buying_power > available_buying_power:
            return False, (
                f"buying_power: need ${required_buying_power:.0f}, have "
                f"${available_buying_power:.0f} after pending entries"
            )

        return True, ""

    @staticmethod
    def _require_nonnegative_finite(value: object, label: str) -> None:
        try:
            valid = math.isfinite(value) and value >= 0
        except TypeError as error:
            raise ValueError(f"{label} must be finite and non-negative") from error
        if not valid:
            raise ValueError(f"{label} must be finite and non-negative")
