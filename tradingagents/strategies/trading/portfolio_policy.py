"""Pure, deterministic portfolio-policy risk context primitives.

This module deliberately has no ledger, API, or LLM dependencies.  Ledger
adapters provide authoritative ``marked_value`` inputs; cached prices are used
only to calculate historical volatility.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from math import floor, isfinite, sqrt
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterable, Mapping

import pandas as pd

if TYPE_CHECKING:
    from tradingagents.strategies.trading.portfolio_committee import (
        TradeRecommendation,
    )


def _immutable_mapping(values: Mapping[str, Any]) -> Mapping[str, Any]:
    """Copy scalar mapping data into an immutable mapping with normal get access."""
    return MappingProxyType(dict(values))


def _canonical_ticker(value: object) -> str:
    ticker = str(value).strip().upper()
    if not ticker:
        raise ValueError("volatility evidence ticker must be non-empty")
    return ticker


def _validated_volatility_evidence(
    evidence: Mapping[str, float],
) -> dict[str, float]:
    """Normalize a governed volatility map and reject unusable scalars."""
    normalized: dict[str, float] = {}
    for raw_ticker, raw_value in evidence.items():
        ticker = _canonical_ticker(raw_ticker)
        if isinstance(raw_value, bool):
            raise ValueError(
                f"annualized volatility evidence for {ticker} must be finite and positive"
            )
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"annualized volatility evidence for {ticker} must be finite and positive"
            ) from exc
        if not isfinite(value) or value <= 0:
            raise ValueError(
                f"annualized volatility evidence for {ticker} must be finite and positive"
            )
        previous = normalized.get(ticker)
        if previous is not None and previous != value:
            raise ValueError(f"conflicting annualized volatility evidence for {ticker}")
        normalized[ticker] = value
    return normalized


@dataclass(frozen=True)
class PolicyPosition:
    ticker: str
    direction: str
    weight: float
    sector: str
    strategy_tags: tuple[str, ...]
    risk_tags: tuple[str, ...]

    def __post_init__(self) -> None:
        """Prevent mutable tag collections from entering a frozen position."""
        object.__setattr__(self, "strategy_tags", tuple(self.strategy_tags))
        object.__setattr__(self, "risk_tags", tuple(self.risk_tags))


@dataclass(frozen=True)
class PortfolioPolicyConfig:
    """Versioned policy settings for one explicitly selected cohort profile."""

    profile_name: str
    version: str
    max_positions: int
    max_position_pct: float
    max_sector_exposure_pct: float
    max_strategy_exposure_pct: float
    max_event_cluster_exposure_pct: float
    short_eligible: bool
    max_short_exposure_pct: float
    max_single_short_pct: float
    max_correlated_shorts: int
    cash_reserve_pct: float
    margin_cash_buffer_pct: float
    volatility_lookback_sessions: int
    annualized_volatility_floor: float
    max_open_chase_pct: float
    margin_requirement: float = 1.5
    max_commodity_allocation_pct: float | None = None

    @classmethod
    def from_size_profile(
        cls,
        profile: Any,
        policy_settings: Any,
        *,
        margin_requirement: float | None = None,
        force_long_only: bool = False,
    ) -> "PortfolioPolicyConfig":
        """Build a config from a cohort profile without cross-size fallbacks."""
        settings = (
            policy_settings.to_dict()
            if hasattr(policy_settings, "to_dict")
            else policy_settings
        )
        try:
            max_open_chase_pct = float(settings.get("max_open_chase_pct", 0.05))
            if not isfinite(max_open_chase_pct) or not (0.0 < max_open_chase_pct <= 0.50):
                raise ValueError("max_open_chase_pct must be in (0, 0.50]")
            raw_margin_req = (
                margin_requirement
                if margin_requirement is not None
                else settings.get("margin_requirement", 1.5)
            )
            margin_req = float(raw_margin_req)
            if not isfinite(margin_req) or margin_req < 1.0:
                raise ValueError("margin_requirement must be finite and >= 1.0")
            short_eligible = (
                False
                if force_long_only
                else bool(
                    getattr(
                        profile,
                        "short_eligible",
                        float(profile.max_short_exposure_pct) > 0.0,
                    )
                )
            )
            raw_commodity_eligible = getattr(profile, "commodity_eligible", None)
            raw_max_commodity = getattr(profile, "max_commodity_allocation_pct", None)
            if raw_commodity_eligible is False:
                max_commodity_allocation_pct: float | None = 0.0
            elif raw_max_commodity is not None:
                commodity_cap = float(raw_max_commodity)
                if not isfinite(commodity_cap) or not (0.0 <= commodity_cap <= 1.0):
                    raise ValueError("max_commodity_allocation_pct must be in [0, 1]")
                max_commodity_allocation_pct = commodity_cap
            else:
                max_commodity_allocation_pct = None
            return cls(
                profile_name=str(profile.name),
                version=str(settings["version"]),
                max_positions=int(profile.max_positions),
                max_position_pct=float(profile.max_position_pct),
                max_sector_exposure_pct=float(profile.sector_concentration_cap),
                max_strategy_exposure_pct=float(profile.max_strategy_exposure_pct),
                max_event_cluster_exposure_pct=float(
                    profile.max_event_cluster_exposure_pct
                ),
                short_eligible=short_eligible,
                max_short_exposure_pct=float(profile.max_short_exposure_pct),
                max_single_short_pct=float(profile.max_single_short_pct),
                max_correlated_shorts=int(profile.max_correlated_shorts),
                cash_reserve_pct=float(profile.cash_reserve_pct),
                margin_cash_buffer_pct=float(profile.margin_cash_buffer_pct),
                volatility_lookback_sessions=int(
                    settings["volatility_lookback_sessions"]
                ),
                annualized_volatility_floor=float(
                    settings["annualized_volatility_floor"]
                ),
                max_open_chase_pct=max_open_chase_pct,
                margin_requirement=margin_req,
                max_commodity_allocation_pct=max_commodity_allocation_pct,
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError(
                "portfolio policy settings must explicitly configure the "
                "selected size profile"
            ) from exc


@dataclass(frozen=True)
class PortfolioRiskContext:
    portfolio_value: float
    cash: float
    positions: tuple[PolicyPosition, ...]
    pending_positions: tuple[PolicyPosition, ...]
    sectors: Mapping[str, str]
    annualized_volatility: Mapping[str, float]
    earnings_dates: Mapping[str, int]
    short_interest: Mapping[str, float]
    borrow_available: Mapping[str, bool]
    margin_used: float
    consumed_event_keys: frozenset[str]
    config: PortfolioPolicyConfig
    require_borrow: bool = True
    policy_enabled: bool = True
    net_equity: Decimal | None = None
    buying_power: Decimal | None = None
    cash_decimal: Decimal | None = None
    margin_used_decimal: Decimal | None = None
    per_strategy_max: int | None = None
    min_position_value: Decimal = Decimal("0")
    daily_loss_limit_pct: float | None = None
    daily_loss_equity: Decimal | None = None
    session_realized_net: Decimal | None = None
    max_drawdown_pct: float | None = None
    high_water_mark: Decimal | None = None
    cooling_tickers: frozenset[str] = frozenset()
    pending_bp_used: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        """Normalize direct construction to the same deep immutability contract."""
        object.__setattr__(self, "positions", tuple(self.positions))
        object.__setattr__(self, "pending_positions", tuple(self.pending_positions))
        object.__setattr__(self, "sectors", _immutable_mapping(self.sectors))
        volatility_evidence = _validated_volatility_evidence(self.annualized_volatility)
        object.__setattr__(
            self,
            "annualized_volatility",
            _immutable_mapping(volatility_evidence),
        )
        object.__setattr__(
            self,
            "earnings_dates",
            _immutable_mapping(self.earnings_dates),
        )
        object.__setattr__(
            self,
            "short_interest",
            _immutable_mapping(self.short_interest),
        )
        object.__setattr__(
            self,
            "borrow_available",
            _immutable_mapping(self.borrow_available),
        )
        object.__setattr__(
            self,
            "consumed_event_keys",
            frozenset(self.consumed_event_keys),
        )
        object.__setattr__(
            self,
            "cooling_tickers",
            frozenset(str(t) for t in self.cooling_tickers),
        )


@dataclass(frozen=True)
class PortfolioPolicyDecision:
    ticker: str
    direction: str
    event_key: str
    decision: str
    reason: str
    requested_weight: float
    approved_weight: float


@dataclass(frozen=True)
class SizingDecision:
    """Authoritative whole-share sizing and hard-gate outcome."""

    approved_qty: int
    max_allowed_notional: Decimal
    hard_rejected: bool
    reason: str
    trimmed_at_open: bool = False


def annualized_volatility(
    prices: pd.DataFrame,
    *,
    lookback_sessions: int,
    floor: float,
) -> float:
    """Calculate bounded historical volatility, respecting the policy floor."""
    if lookback_sessions <= 0:
        raise ValueError("lookback_sessions must be positive")
    closes = prices["Close"].astype(float).dropna().tail(lookback_sessions + 1)
    returns = closes.pct_change().dropna()
    value = float(returns.std(ddof=1) * sqrt(252)) if len(returns) > 1 else 0.0
    return max(float(floor), value)


def build_annualized_volatility_evidence(
    price_cache: Mapping[str, pd.DataFrame],
    required_tickers: Iterable[str],
    *,
    lookback_sessions: int,
    floor: float,
    expected_sessions: Iterable[date | datetime | pd.Timestamp],
) -> dict[str, float]:
    """Build exact measured volatility evidence for every governed ticker.

    A 60-session policy requires 61 consecutive usable closes. Missing, partial,
    non-finite, or non-positive price history is a hard error; the volatility
    floor applies only after a valid return series has been measured.
    """
    if lookback_sessions <= 0:
        raise ValueError("lookback_sessions must be positive")
    if not isfinite(float(floor)) or float(floor) <= 0:
        raise ValueError("annualized volatility floor must be finite and positive")

    def normalized_session(value: object) -> date:
        if isinstance(value, pd.Timestamp):
            if pd.isna(value):
                raise ValueError("volatility session index contains an invalid date")
            return value.date()
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        raise ValueError("volatility session index must contain dates or datetimes")

    expected = tuple(normalized_session(value) for value in expected_sessions)
    if len(expected) != lookback_sessions + 1:
        raise ValueError(
            "expected volatility sessions must contain exactly "
            f"{lookback_sessions + 1} sessions"
        )
    if len(set(expected)) != len(expected) or any(
        later <= earlier for earlier, later in zip(expected, expected[1:])
    ):
        raise ValueError(
            "expected volatility sessions must be strictly increasing and unique"
        )

    normalized_cache: dict[str, pd.DataFrame] = {}
    for raw_ticker, prices in price_cache.items():
        ticker = _canonical_ticker(raw_ticker)
        if ticker in normalized_cache and normalized_cache[ticker] is not prices:
            raise ValueError(f"conflicting price history for {ticker}")
        normalized_cache[ticker] = prices

    evidence: dict[str, float] = {}
    for ticker in sorted({_canonical_ticker(value) for value in required_tickers}):
        prices = normalized_cache.get(ticker)
        if not isinstance(prices, pd.DataFrame) or "Close" not in prices.columns:
            raise ValueError(
                f"missing valid {lookback_sessions}-session volatility evidence "
                f"for {ticker}"
            )
        closes = prices["Close"]
        if not isinstance(closes, pd.Series):
            raise ValueError(
                f"missing valid {lookback_sessions}-session volatility evidence "
                f"for {ticker}"
            )
        raw_sessions = tuple(normalized_session(value) for value in prices.index)
        if len(set(raw_sessions)) != len(raw_sessions) or any(
            later <= earlier
            for earlier, later in zip(raw_sessions, raw_sessions[1:])
        ):
            raise ValueError(
                f"invalid volatility session sequence for {ticker}: "
                "sessions must be strictly increasing and unique"
            )
        cutoff_session = expected[-1]
        eligible_positions = [
            idx for idx, sess in enumerate(raw_sessions) if sess <= cutoff_session
        ]
        actual_sessions = tuple(raw_sessions[idx] for idx in eligible_positions)
        if actual_sessions[-len(expected) :] != expected:
            raise ValueError(
                f"invalid volatility session sequence for {ticker}: "
                "sessions do not match the expected XNYS window"
            )
        selected_positions = eligible_positions[-len(expected) :]
        window = pd.to_numeric(closes.iloc[selected_positions], errors="coerce")
        values = tuple(float(value) for value in window)
        if len(values) != lookback_sessions + 1 or any(
            not isfinite(value) or value <= 0 for value in values
        ):
            raise ValueError(
                f"missing valid {lookback_sessions}-session volatility evidence "
                f"for {ticker}"
            )
        measured = annualized_volatility(
            pd.DataFrame({"Close": values}),
            lookback_sessions=lookback_sessions,
            floor=floor,
        )
        if not isfinite(measured) or measured <= 0:  # pragma: no cover - invariant
            raise ValueError(
                f"invalid measured annualized volatility evidence for {ticker}"
            )
        evidence[ticker] = measured
    return evidence


def _position(
    row: Mapping[str, Any],
    portfolio_value: float,
) -> PolicyPosition:
    ticker = str(row["ticker"])
    marked_value = float(row["marked_value"])
    return PolicyPosition(
        ticker=ticker,
        direction=str(row.get("direction", "long")),
        weight=abs(marked_value) / portfolio_value,
        sector=str(row.get("sector", "Unknown")),
        strategy_tags=tuple(str(tag) for tag in row.get("strategy_tags", ())),
        risk_tags=tuple(str(tag) for tag in row.get("risk_tags", ())),
    )


def build_portfolio_risk_context(
    *,
    portfolio_value: float,
    cash: float,
    current_positions: Iterable[Mapping[str, Any]],
    pending_positions: Iterable[Mapping[str, Any]],
    price_cache: Mapping[str, pd.DataFrame] | None = None,
    annualized_volatility_evidence: Mapping[str, float] | None = None,
    earnings_dates: Mapping[str, int],
    short_interest: Mapping[str, float],
    borrow_available: Mapping[str, bool],
    margin_used: float,
    consumed_event_keys: Iterable[str],
    config: PortfolioPolicyConfig,
    sectors: Mapping[str, str] | None = None,
    require_borrow: bool = True,
    policy_enabled: bool = True,
    net_equity: Decimal | None = None,
    buying_power: Decimal | None = None,
    cash_decimal: Decimal | None = None,
    margin_used_decimal: Decimal | None = None,
    per_strategy_max: int | None = None,
    min_position_value: Decimal = Decimal("0"),
    daily_loss_limit_pct: float | None = None,
    daily_loss_equity: Decimal | None = None,
    session_realized_net: Decimal | None = None,
    max_drawdown_pct: float | None = None,
    high_water_mark: Decimal | None = None,
    cooling_tickers: Iterable[str] = (),
    pending_bp_used: Decimal = Decimal("0"),
) -> PortfolioRiskContext:
    """Build an immutable prospective-book context from authoritative marks."""
    if portfolio_value <= 0:
        raise ValueError("portfolio_value must be positive")

    current_rows = tuple(current_positions)
    pending_rows = tuple(pending_positions)
    cache = price_cache or {}
    explicit_evidence = (
        _validated_volatility_evidence(annualized_volatility_evidence)
        if annualized_volatility_evidence is not None
        else None
    )

    current = tuple(_position(row, portfolio_value) for row in current_rows)
    pending = tuple(_position(row, portfolio_value) for row in pending_rows)
    all_positions = current + pending
    sector_map = {p.ticker: p.sector for p in all_positions}
    sector_map.update(
        {str(ticker): str(sector) for ticker, sector in (sectors or {}).items()}
    )
    if explicit_evidence is not None:
        volatility_map = explicit_evidence
    else:
        volatility_map = {
            _canonical_ticker(ticker): annualized_volatility(
                prices,
                lookback_sessions=config.volatility_lookback_sessions,
                floor=config.annualized_volatility_floor,
            )
            for ticker, prices in cache.items()
        }
    return PortfolioRiskContext(
        portfolio_value=float(portfolio_value),
        cash=float(cash),
        positions=current,
        pending_positions=pending,
        sectors=_immutable_mapping(sector_map),
        annualized_volatility=_immutable_mapping(volatility_map),
        earnings_dates=_immutable_mapping(
            {str(ticker): int(days) for ticker, days in earnings_dates.items()}
        ),
        short_interest=_immutable_mapping(
            {str(ticker): float(value) for ticker, value in short_interest.items()}
        ),
        borrow_available=_immutable_mapping(
            {str(ticker): bool(value) for ticker, value in borrow_available.items()}
        ),
        margin_used=float(margin_used),
        consumed_event_keys=frozenset(str(key) for key in consumed_event_keys),
        config=config,
        require_borrow=bool(require_borrow),
        policy_enabled=bool(policy_enabled),
        net_equity=net_equity,
        buying_power=buying_power,
        cash_decimal=cash_decimal,
        margin_used_decimal=margin_used_decimal,
        per_strategy_max=per_strategy_max,
        min_position_value=min_position_value,
        daily_loss_limit_pct=daily_loss_limit_pct,
        daily_loss_equity=daily_loss_equity,
        session_realized_net=session_realized_net,
        max_drawdown_pct=max_drawdown_pct,
        high_water_mark=high_water_mark,
        cooling_tickers=frozenset(str(t) for t in cooling_tickers),
        pending_bp_used=pending_bp_used,
    )


class PortfolioPolicy:
    """Apply deterministic portfolio constraints to a prospective book."""

    _EPSILON = 1e-9
    _HARD_REJECTION_REASONS = frozenset(
        {
            "journal_only",
            "duplicate_ticker",
            "consumed_event",
            "max_positions",
            "short_ineligible",
            "borrow_unavailable",
            "max_correlated_shorts",
            "max_open_chase_pct",
        }
    )

    @classmethod
    def is_hard_rejection(cls, reason: str) -> bool:
        """Return True when a policy rejection cannot be cured by size trimming."""
        return reason in cls._HARD_REJECTION_REASONS

    def _inverse_volatility_cap(
        self,
        ticker: str,
        context: PortfolioRiskContext,
    ) -> float:
        """Continuous inverse-volatility weight cap from position #1."""
        cfg = context.config
        candidate_volatility = max(
            context.annualized_volatility.get(
                ticker,
                cfg.annualized_volatility_floor,
            ),
            cfg.annualized_volatility_floor,
        )
        return cfg.max_position_pct * (
            cfg.annualized_volatility_floor / candidate_volatility
        )

    def target_weight(
        self,
        recommendation: "TradeRecommendation",
        context: PortfolioRiskContext,
    ) -> float:
        """Compute deterministic inverse-vol target weight for horizon recs (size 0)."""
        explicit = float(recommendation.position_size_pct)
        if explicit > 0.0:
            return explicit
        if explicit < 0.0:
            return explicit
        confidence = float(recommendation.confidence)
        if not isfinite(confidence) or confidence <= 0.0:
            return 0.0
        confidence = min(1.0, confidence)
        inv_vol = self._inverse_volatility_cap(recommendation.ticker, context)
        return round(min(context.config.max_position_pct, inv_vol) * confidence, 8)

    def apply(
        self,
        recommendations: list["TradeRecommendation"],
        context: PortfolioRiskContext,
    ) -> list["TradeRecommendation"]:
        """Scale or reject recommendations sequentially in their ranked order."""
        accepted, decisions = self.evaluate(recommendations, context)
        self.last_decisions = decisions
        return accepted

    def evaluate(
        self,
        recommendations: list["TradeRecommendation"],
        context: PortfolioRiskContext,
        *,
        reference_prices: Mapping[str, Decimal] | None = None,
        cost_fn: Callable[[int, Decimal, str], Decimal] | None = None,
    ) -> tuple[list["TradeRecommendation"], tuple[PortfolioPolicyDecision, ...]]:
        """Return constrained recommendations plus deterministic audit decisions.

        When ``reference_prices`` is supplied (live staging), delegates whole-share
        sizing to ``size_order`` so zero-share / sub-floor skips never consume a
        ``max_positions`` slot and records them in ``self.last_sizing_skips``.
        """
        accepted: list["TradeRecommendation"] = []
        decisions: list[PortfolioPolicyDecision] = []
        self.last_sizing_skips: list[dict[str, Any]] = []
        self.last_sizing_decisions: dict[str, SizingDecision] = {}
        working = context
        for recommendation in recommendations:
            requested = self.target_weight(recommendation, working)
            allowed, reason = self._max_allowed_weight(recommendation, working)
            if requested <= self._EPSILON:
                reject_reason = (
                    reason
                    if allowed <= self._EPSILON and reason in self._HARD_REJECTION_REASONS
                    else "nonpositive_weight"
                )
                decisions.append(
                    PortfolioPolicyDecision(
                        recommendation.ticker, recommendation.direction, recommendation.event_key,
                        "rejected", reject_reason, requested, 0.0,
                    )
                )
                continue
            weight = min(requested, allowed)
            trimmed = weight + self._EPSILON < requested
            approved_weight = round(weight, 8) if trimmed else requested
            if trimmed and approved_weight >= requested:
                approved_weight = floor(weight * 1e8) / 1e8
            if weight <= self._EPSILON or approved_weight <= self._EPSILON:
                decisions.append(
                    PortfolioPolicyDecision(
                        recommendation.ticker, recommendation.direction, recommendation.event_key,
                        "rejected", reason, requested, 0.0,
                    )
                )
                continue
            constrained = replace(recommendation, position_size_pct=approved_weight)
            bp_delta = Decimal("0")
            if reference_prices is not None and recommendation.ticker in reference_prices:
                ref_px = reference_prices[recommendation.ticker]
                sd = self.size_order(constrained, working, ref_px, cost_fn=cost_fn)
                if sd.approved_qty <= 0:
                    decisions.append(
                        PortfolioPolicyDecision(
                            recommendation.ticker, recommendation.direction, recommendation.event_key,
                            "rejected", sd.reason, requested, 0.0,
                        )
                    )
                    if sd.reason.startswith(("zero_share_truncation", "sub_floor_notional", "min_position_value")):
                        self.last_sizing_skips.append(
                            {
                                "ticker": recommendation.ticker,
                                "direction": recommendation.direction,
                                "reason": sd.reason,
                                "reference_close": float(ref_px),
                                "min_position_value": float(working.min_position_value),
                            }
                        )
                    continue
                self.last_sizing_decisions[recommendation.ticker] = sd
                net_eq = working.net_equity if working.net_equity is not None else Decimal(str(working.portfolio_value))
                raw_qty = int((net_eq * Decimal(str(approved_weight))) // ref_px)
                if sd.approved_qty < raw_qty and net_eq > 0:
                    adj_w = min(
                        approved_weight,
                        float((Decimal(sd.approved_qty) * ref_px) / net_eq),
                    )
                    constrained = replace(constrained, position_size_pct=adj_w)
                    if not trimmed:
                        trimmed = True
                        reason = sd.reason or "costed_notional_cap"
                side = "short" if constrained.direction == "short" else "buy"
                short_dep = max(Decimal(str(working.config.margin_requirement)) - Decimal("1"), Decimal("0"))
                pos_val = Decimal(sd.approved_qty) * ref_px
                e_cost = cost_fn(sd.approved_qty, ref_px, side) if cost_fn is not None else Decimal("0")
                bp_delta = (pos_val * short_dep if side == "short" else pos_val) + e_cost
            accepted.append(constrained)
            decisions.append(
                PortfolioPolicyDecision(
                    recommendation.ticker, recommendation.direction, recommendation.event_key,
                    "trimmed" if trimmed else "accepted", reason if trimmed else "accepted",
                    requested, float(constrained.position_size_pct),
                )
            )
            working = self._with_pending(working, constrained)
            if bp_delta > 0:
                working = replace(working, pending_bp_used=working.pending_bp_used + bp_delta)
        return accepted, tuple(decisions)

    @staticmethod
    def _require_finite_decimal(value: Decimal, label: str) -> None:
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError(f"{label} must be a finite Decimal")

    @staticmethod
    def _require_nonneg_decimal(value: Decimal, label: str) -> None:
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
            raise ValueError(f"{label} must be finite and non-negative")

    def size_order(
        self,
        recommendation: "TradeRecommendation",
        context: PortfolioRiskContext,
        reference_price: Decimal,
        *,
        cost_fn: Callable[[int, Decimal, str], Decimal] | None = None,
        max_qty: int | None = None,
        staged_notional: Decimal | None = None,
        adverse_gap_pct: float | None = None,
        abs_gap_pct: float | None = None,
        staged_cap_notional: Decimal | None = None,
        prior_strategy_counts: Mapping[str, int] | None = None,
    ) -> SizingDecision:
        """Pure, ledger-free hard-gate enforcement, costed whole-share sizing & T+1 open trim."""
        if not isinstance(reference_price, Decimal) or not reference_price.is_finite() or reference_price <= 0:
            raise ValueError("reference_price must be a positive finite Decimal")
        net_equity = context.net_equity if context.net_equity is not None else Decimal(str(context.portfolio_value))
        cash_dec = context.cash_decimal if context.cash_decimal is not None else Decimal(str(context.cash))
        margin_dec = context.margin_used_decimal if context.margin_used_decimal is not None else Decimal(str(context.margin_used))
        buying_power = context.buying_power
        self._require_finite_decimal(net_equity, "authoritative net_equity")
        self._require_finite_decimal(cash_dec, "authoritative cash")
        self._require_nonneg_decimal(margin_dec, "authoritative margin_used")
        self._require_nonneg_decimal(context.pending_bp_used, "pending_bp_used")
        if buying_power is not None:
            self._require_finite_decimal(buying_power, "authoritative buying_power")
        if context.high_water_mark is not None:
            self._require_nonneg_decimal(context.high_water_mark, "authoritative high_water_mark")

        side = "short" if recommendation.direction == "short" else "buy"
        short_deposit = max(Decimal(str(context.config.margin_requirement)) - Decimal("1"), Decimal("0"))
        book = context.positions + context.pending_positions
        rec_strats = recommendation.strategy_tags or tuple(recommendation.contributing_strategies)

        # 1. Hard gates first (never trimmable).
        if adverse_gap_pct is not None and float(adverse_gap_pct) > context.config.max_open_chase_pct + self._EPSILON:
            return SizingDecision(
                0, Decimal("0"), True,
                f"max_open_chase_pct: overnight gap {adverse_gap_pct:.2%} > {context.config.max_open_chase_pct:.2%}",
            )
        if net_equity <= 0 or (buying_power is not None and buying_power < 0):
            return SizingDecision(
                0, Decimal("0"), True, "collateral_deficiency: insufficient costed buying power"
            )
        if not context.policy_enabled and recommendation.direction == "short" and not context.config.short_eligible:
            return SizingDecision(0, Decimal("0"), True, "portfolio_policy:short_ineligible")
        if context.per_strategy_max is not None:
            for strat in rec_strats:
                cnt = (
                    int(prior_strategy_counts.get(strat, 0))
                    if prior_strategy_counts is not None
                    else sum(1 for p in book if strat in p.strategy_tags)
                )
                if cnt >= context.per_strategy_max:
                    return SizingDecision(0, Decimal("0"), True, f"per_strategy_max: {strat} has {cnt}/{context.per_strategy_max}")
        if recommendation.ticker in context.cooling_tickers:
            return SizingDecision(0, Decimal("0"), True, f"cooldown: {recommendation.ticker} stopped out recently")

        def _check_equity_hard_gates(eff_eq: Decimal) -> str | None:
            if context.daily_loss_limit_pct is not None and context.session_realized_net is not None:
                losses = max(-context.session_realized_net, Decimal("0"))
                loss_base = context.daily_loss_equity if context.daily_loss_equity is not None else eff_eq
                if losses > 0 and losses >= loss_base * Decimal(str(context.daily_loss_limit_pct)):
                    return f"daily_loss_limit: ${float(losses):.0f} losses today"
            if context.max_drawdown_pct is not None and context.high_water_mark is not None and context.high_water_mark > 0:
                dd = (context.high_water_mark - eff_eq) / context.high_water_mark
                if dd >= Decimal(str(context.max_drawdown_pct)):
                    return f"max_drawdown: {float(dd):.1%} >= {context.max_drawdown_pct:.0%}"
            return None

        if (eq_err := _check_equity_hard_gates(net_equity)) is not None:
            return SizingDecision(0, Decimal("0"), True, eq_err)

        def _cap_at(
            eff_eq: Decimal, eff_cash: Decimal, eff_bp: Decimal | None,
        ) -> tuple[Decimal, Decimal | None, bool, str]:
            """Return ``(eff_cap, exposure_cap, hard_rejected, exposure_reason)``."""
            bounds: list[Decimal] = []
            exp_cap: Decimal | None = None
            exp_reason = ""
            if eff_bp is not None:
                avail_bp = eff_bp - context.pending_bp_used
                if side == "short":
                    if short_deposit > 0:
                        bounds.append(avail_bp / short_deposit)
                    elif avail_bp < 0:
                        bounds.append(Decimal("0"))
                else:
                    bounds.append(avail_bp)
            if context.policy_enabled:
                if eff_eq <= 0:
                    return Decimal("0"), Decimal("0"), True, "collateral_deficiency: insufficient costed buying power"
                scale = context.portfolio_value / float(eff_eq)
                s_ctx = replace(
                    context,
                    cash=float(eff_cash),
                    portfolio_value=float(eff_eq),
                    margin_used=float(margin_dec),
                    positions=tuple(replace(p, weight=p.weight * scale) for p in context.positions),
                    pending_positions=tuple(replace(p, weight=p.weight * scale) for p in context.pending_positions),
                )
                allowed_w, pol_reason = self._max_allowed_weight(recommendation, s_ctx)
                if allowed_w <= self._EPSILON and self.is_hard_rejection(pol_reason):
                    return Decimal("0"), Decimal("0"), True, f"portfolio_policy:{pol_reason}"
                exp_cap = Decimal(str(allowed_w)) * eff_eq
                exp_reason = f"portfolio_policy:{pol_reason}"
                bounds.append(exp_cap)
            if not bounds:
                return eff_eq, exp_cap, False, exp_reason
            return max(Decimal("0"), min(bounds)), exp_cap, False, exp_reason

        max_at_marked, exp_at_marked, marked_hard, marked_reason = _cap_at(net_equity, cash_dec, buying_power)
        if marked_hard:
            return SizingDecision(0, Decimal("0"), True, marked_reason)

        def _eval_qty(qty: int) -> tuple[bool, bool, str, Decimal]:
            """Return ``(ok, hard_rejected, reason, eff_max_notional)``."""
            pos_val = reference_price * qty
            entry_cost = cost_fn(qty, reference_price, side) if cost_fn is not None else Decimal("0")
            eff_eq = net_equity - entry_cost
            eff_cash = cash_dec - entry_cost
            eff_bp = (buying_power - entry_cost) if buying_power is not None else None
            if eff_eq <= 0 or (eff_bp is not None and eff_bp < 0):
                return False, True, "collateral_deficiency: insufficient costed buying power", Decimal("0")
            if (err := _check_equity_hard_gates(eff_eq)) is not None:
                return False, True, err, Decimal("0")
            # For buys, tested_exposure already includes entry_cost (pos_val + entry_cost), so pass
            # pre-cost cash_dec to avoid double-counting entry_cost in cash_reserve; shorts compare
            # 1.0x pos_val against margin_cash_buffer so they keep post-cost eff_cash.
            cap_cash = cash_dec if side == "buy" else eff_cash
            eff_cap, exp_cap, is_hard, exp_reason = _cap_at(eff_eq, cap_cash, eff_bp)
            if is_hard:
                return False, True, exp_reason, Decimal("0")
            if exp_cap is not None:
                # Exposure cap: buy enforces costed notional, short enforces 1.0x notional.
                tested_exposure = pos_val + entry_cost if side == "buy" else pos_val
                if tested_exposure > exp_cap + Decimal("1e-9") * eff_eq:
                    return False, False, exp_reason, eff_cap
            if eff_bp is not None:
                avail_bp = eff_bp - context.pending_bp_used
                req_bp = pos_val * short_deposit if side == "short" else pos_val
                if req_bp > avail_bp:
                    return (
                        False, False,
                        f"buying_power: need ${float(req_bp):.0f}, have ${float(avail_bp):.0f} after pending entries",
                        eff_cap,
                    )
            if context.min_position_value > 0 and pos_val < context.min_position_value:
                msg = (
                    f"min_position_value: ${float(pos_val):.0f} < ${float(context.min_position_value):.0f}"
                    if max_qty is not None
                    else f"sub_floor_notional: min_position_value: staged notional ${pos_val:.2f} < floor ${context.min_position_value:.2f}"
                )
                return False, True, msg, eff_cap
            return True, False, "", eff_cap

        # 2. Fresh staging mode (max_qty is None): whole-share floor bounded by target_weight & caps.
        if max_qty is None:
            req_w = self.target_weight(recommendation, context)
            if req_w <= self._EPSILON:
                return SizingDecision(0, max_at_marked, True, "portfolio_policy:nonpositive_weight")
            raw_target_notional = net_equity * Decimal(str(req_w))
            target_notional = min(raw_target_notional, max_at_marked)
            trim_reason = ""
            if max_at_marked + Decimal("1e-9") < raw_target_notional:
                if exp_at_marked is None or max_at_marked + Decimal("1e-9") < exp_at_marked:
                    trim_reason = "buying_power"
                else:
                    trim_reason = marked_reason or "costed_notional_cap"
            qty = int(target_notional // reference_price)
            if qty <= 0:
                return SizingDecision(0, max_at_marked, False, "zero_share_truncation: approved recommendation sizes to zero shares")
            while qty > 0:
                ok, is_hard, fail_r, _ = _eval_qty(qty)
                if ok:
                    return SizingDecision(qty, max_at_marked, False, trim_reason)
                if is_hard:
                    return SizingDecision(0, max_at_marked, True, fail_r)
                trim_reason = fail_r
                qty -= 1
            return SizingDecision(0, max_at_marked, False, "zero_share_truncation: approved recommendation sizes to zero shares")

        # 3. T+1 open execution mode (max_qty provided): validate or guard-trimmed open execution.
        if max_qty <= 0:
            return SizingDecision(0, max_at_marked, True, "zero_share_truncation: requested quantity <= 0")
        ok, is_hard, fail_r, _ = _eval_qty(max_qty)
        if ok:
            return SizingDecision(max_qty, max_at_marked, False, "", trimmed_at_open=False)
        if is_hard:
            return SizingDecision(0, max_at_marked, True, fail_r, trimmed_at_open=False)

        effective_stage_cap = (
            max(staged_cap_notional, max_at_marked)
            if staged_cap_notional is not None
            else max_at_marked
        )
        if staged_notional is None or staged_notional > effective_stage_cap + Decimal("1e-6"):
            return SizingDecision(0, max_at_marked, False, fail_r, trimmed_at_open=False)
        if adverse_gap_pct is not None and float(adverse_gap_pct) > context.config.max_open_chase_pct + self._EPSILON:
            return SizingDecision(
                0, max_at_marked, True,
                f"max_open_chase_pct: overnight gap {adverse_gap_pct:.2%} > {context.config.max_open_chase_pct:.2%}",
                trimmed_at_open=False,
            )

        fill_qty = min(max_qty - 1, int(max_at_marked // reference_price))
        while fill_qty >= 1:
            t_ok, t_hard, t_reason, _ = _eval_qty(fill_qty)
            if t_ok:
                return SizingDecision(fill_qty, max_at_marked, False, fail_r or "costed_notional_cap", trimmed_at_open=True)
            if t_hard:
                return SizingDecision(0, max_at_marked, True, t_reason, trimmed_at_open=False)
            fill_qty -= 1
        return SizingDecision(0, max_at_marked, False, fail_r or "max_position_pct: trimmed below 1 share", trimmed_at_open=False)

    def validate(
        self,
        recommendation: "TradeRecommendation",
        context: PortfolioRiskContext,
        *,
        overnight_gap_pct: float | None = None,
    ) -> tuple[bool, str]:
        """Return whether a recommendation fits without policy scaling."""
        if (
            overnight_gap_pct is not None
            and abs(float(overnight_gap_pct))
            > context.config.max_open_chase_pct + self._EPSILON
        ):
            return False, "max_open_chase_pct"
        allowed, reason = self._max_allowed_weight(recommendation, context)
        if recommendation.position_size_pct <= 0.0:
            if (
                allowed <= self._EPSILON
                and reason in self._HARD_REJECTION_REASONS
            ):
                return False, reason
            return False, "nonpositive_weight"
        if recommendation.position_size_pct <= allowed + self._EPSILON:
            return True, ""
        return False, reason

    def max_allowed_weight(
        self,
        recommendation: "TradeRecommendation",
        context: PortfolioRiskContext,
    ) -> tuple[Decimal, bool]:
        """Return ``(max_allowed_weight, is_hard_rejection)`` for a recommendation."""
        allowed, reason = self._max_allowed_weight(recommendation, context)
        return Decimal(str(allowed)), self.is_hard_rejection(reason)

    def _max_allowed_weight(
        self,
        recommendation: "TradeRecommendation",
        context: PortfolioRiskContext,
    ) -> tuple[float, str]:
        cfg = context.config
        book = context.positions + context.pending_positions

        if recommendation.journal_only:
            return 0.0, "journal_only"
        if any(position.ticker == recommendation.ticker for position in book):
            return 0.0, "duplicate_ticker"
        if recommendation.event_key in context.consumed_event_keys:
            return 0.0, "consumed_event"
        if len(book) >= cfg.max_positions:
            return 0.0, "max_positions"

        sector = self._sector(context.sectors.get(recommendation.ticker))
        strategy_tags = recommendation.strategy_tags or tuple(
            recommendation.contributing_strategies
        )
        risk_tags = recommendation.risk_tags

        strategy_exposure: defaultdict[str, float] = defaultdict(float)
        risk_exposure: defaultdict[str, float] = defaultdict(float)
        sector_exposure: defaultdict[str, float] = defaultdict(float)
        short_exposure = 0.0
        for position in book:
            weight = abs(position.weight)
            sector_exposure[self._sector(position.sector)] += weight
            if position.direction == "short":
                short_exposure += weight
            for tag in position.strategy_tags:
                strategy_exposure[tag] += weight
            for tag in position.risk_tags:
                risk_exposure[tag] += weight

        caps: list[tuple[float, str]] = [
            (cfg.max_position_pct, "max_position"),
            (
                cfg.max_sector_exposure_pct - sector_exposure[sector],
                "max_sector_exposure",
            ),
        ]
        for tag in strategy_tags:
            strategy_cap = cfg.max_strategy_exposure_pct
            if (
                tag == "commodity_macro"
                and cfg.max_commodity_allocation_pct is not None
            ):
                strategy_cap = min(strategy_cap, cfg.max_commodity_allocation_pct)
            caps.append(
                (
                    strategy_cap - strategy_exposure[tag],
                    f"strategy:{tag}",
                )
            )
        for tag in risk_tags:
            caps.append(
                (
                    cfg.max_event_cluster_exposure_pct - risk_exposure[tag],
                    f"risk_tag:{tag}",
                )
            )

        margin_deposit_rate = max(cfg.margin_requirement - 1.0, 0.0)
        pending_long_notional = sum(
            abs(position.weight) * context.portfolio_value
            for position in context.pending_positions
            if position.direction == "long"
        )
        pending_short_margin = sum(
            abs(position.weight) * context.portfolio_value * margin_deposit_rate
            for position in context.pending_positions
            if position.direction == "short"
        )
        available_free_cash = (
            context.cash
            - context.margin_used
            - pending_long_notional
            - pending_short_margin
        )

        if recommendation.direction == "long":
            reserved_cash = cfg.cash_reserve_pct * context.portfolio_value
            caps.append(
                (
                    (available_free_cash - reserved_cash) / context.portfolio_value,
                    "cash_reserve",
                )
            )

        if recommendation.direction == "short":
            if not cfg.short_eligible:
                return 0.0, "short_ineligible"
            if (
                context.require_borrow
                and context.borrow_available.get(recommendation.ticker) is not True
            ):
                return 0.0, "borrow_unavailable"

            correlated_shorts = sum(
                1
                for position in book
                if position.direction == "short"
                and self._sector(position.sector) == sector
            )
            if correlated_shorts >= cfg.max_correlated_shorts:
                return 0.0, "max_correlated_shorts"

            margin_buffer = (
                cfg.margin_cash_buffer_pct * context.portfolio_value
            )
            if margin_deposit_rate > 0:
                margin_cap_weight = (available_free_cash - margin_buffer) / (
                    margin_deposit_rate * context.portfolio_value
                )
            else:
                margin_cap_weight = (
                    cfg.max_single_short_pct
                    if available_free_cash >= margin_buffer
                    else 0.0
                )
            caps.extend(
                [
                    (cfg.max_single_short_pct, "max_single_short"),
                    (
                        cfg.max_short_exposure_pct - short_exposure,
                        "max_short_exposure",
                    ),
                    (
                        margin_cap_weight,
                        "margin_cash_buffer",
                    ),
                ]
            )

        # Continuous inverse-volatility sizing cap applied smoothly from position #1
        # (no cliff at 4 positions), respecting max_position_pct and annualized_volatility_floor.
        inv_vol_cap = self._inverse_volatility_cap(recommendation.ticker, context)
        caps.append((inv_vol_cap, "max_risk_contribution"))

        allowed = min(cap for cap, _ in caps)
        reason = next(
            reason
            for cap, reason in caps
            if cap <= allowed + self._EPSILON
        )
        return max(0.0, allowed), reason

    def _with_pending(
        self,
        context: PortfolioRiskContext,
        recommendation: "TradeRecommendation",
    ) -> PortfolioRiskContext:
        position = PolicyPosition(
            ticker=recommendation.ticker,
            direction=recommendation.direction,
            weight=abs(recommendation.position_size_pct),
            sector=self._sector(context.sectors.get(recommendation.ticker)),
            strategy_tags=recommendation.strategy_tags
            or tuple(recommendation.contributing_strategies),
            risk_tags=recommendation.risk_tags,
        )
        return replace(
            context,
            pending_positions=context.pending_positions + (position,),
        )

    @staticmethod
    def _sector(value: object) -> str:
        """Normalize all missing/unknown sector values into one group."""
        sector = str(value).strip() if value is not None else ""
        if not sector or sector.casefold() == "unknown":
            return "Unknown"
        return sector.casefold()
