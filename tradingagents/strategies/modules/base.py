from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Protocol, runtime_checkable


@dataclass
class OptionSpec:
    """Specification for an options-based trade vehicle."""

    strategy: str  # "covered_call", "protective_put", "put_spread", "call_spread", "leaps"
    expiry_target_days: int  # Target days to expiration
    strike_offset_pct: float  # Strike offset from current price as fraction (e.g. 0.05 = 5% OTM)
    max_premium_pct: float  # Max acceptable premium as fraction of underlying price


@dataclass
class Candidate:
    """A screened candidate for potential trade entry."""

    ticker: str
    date: str
    direction: str = "long"  # "long" or "short"
    score: float = 0.0  # Higher = stronger signal
    confidence: float = 0.0
    metadata: dict = field(default_factory=dict)  # Strategy-specific data
    vehicle: str = "equity"  # "equity" or "option"
    option_spec: OptionSpec | None = None  # Populated when vehicle == "option"
    event_key: str = ""
    source_event_keys: tuple[str, ...] = ()
    strategy_tags: tuple[str, ...] = ()
    risk_tags: tuple[str, ...] = ()
    journal_only: bool = False
    raw_signal_score: float | None = None  # Quantitative signal strength; never overwritten by LLM
    llm_conviction: float | None = None  # LLM conviction in [0.0, 1.0], None when unanalyzed

    def __post_init__(self) -> None:
        if self.raw_signal_score is None:
            if (
                not isinstance(self.score, bool)
                and isinstance(self.score, (int, float))
                and math.isfinite(self.score)
            ):
                self.raw_signal_score = float(self.score)
        elif (
            isinstance(self.raw_signal_score, bool)
            or not isinstance(self.raw_signal_score, (int, float))
            or not math.isfinite(self.raw_signal_score)
        ):
            raise ValueError("raw_signal_score must be a finite number or None")
        else:
            self.raw_signal_score = float(self.raw_signal_score)

        if self.llm_conviction is not None:
            self.set_llm_conviction(self.llm_conviction)

    def set_llm_conviction(self, conviction: float) -> None:
        """Record LLM conviction in [0.0, 1.0] without overwriting raw_signal_score."""
        if (
            isinstance(conviction, bool)
            or not isinstance(conviction, (int, float))
            or not math.isfinite(conviction)
            or not (0.0 <= float(conviction) <= 1.0)
        ):
            raise ValueError("llm_conviction must be a finite number in [0.0, 1.0]")
        self.llm_conviction = float(conviction)


@runtime_checkable
class StrategyModule(Protocol):
    name: str
    track: str  # "backtest" or "paper_trade"
    data_sources: list[str]

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        """Return sensible default parameters.

        Args:
            horizon: Investment horizon ("30d", "3m", "6m", "1y").
        """
        ...

    def screen(self, data: dict, date: str, params: dict) -> list[Candidate]:
        """Screen for entry candidates on a given date."""
        ...

    def check_exit(
        self,
        ticker: str,
        entry_price: float,
        current_price: float,
        holding_days: int,
        params: dict,
        data: dict,
        direction: str = "long",
    ) -> tuple[bool, str]:
        """Check if exit conditions are met. Returns (should_exit, reason)."""
        ...
