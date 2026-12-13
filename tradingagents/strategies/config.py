"""Typed, fail-closed generation configuration, size profiles, and horizon contracts."""
from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping, Sequence

from tradingagents.strategies.llm_utils import is_gemini_model
from tradingagents.strategies.orchestration._io import (
    COHORT_HORIZONS,
    COHORT_SIZES,
    load_json_strict,
)

ACTIVE_STRATEGIES: tuple[str, ...] = (
    "earnings_call",
    "supply_chain",
    "govt_contracts",
    "weather_ag",
    "commodity_macro",
)
VALID_STRATEGIES: frozenset[str] = frozenset(ACTIVE_STRATEGIES)
VALID_EFFORT_LEVELS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh", "max"})
VALID_EXECUTION_MODES: frozenset[str] = frozenset({"paper"})
VALID_COHORT_HORIZONS: frozenset[str] = frozenset(COHORT_HORIZONS)
VALID_COHORT_LAYOUTS: frozenset[str] = frozenset({"matrix", "isolated"})
VALID_COMMITTEE_MODES: frozenset[str] = frozenset({"committee", "formula"})
VALID_SEARCH_MODES: frozenset[str] = frozenset({"push", "pull"})
VALID_USASPENDING_SCORING_MODES: frozenset[str] = frozenset(
    {"absolute_legacy", "cap_normalized"}
)
LEGACY_READONLY_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "chatgpt_plan_auth_path",
        "llm_billing_mode",
        "proposals_per_strategy",
        "disabled_strategies",
    }
)
RETIRED_CONFIG_KEYS: frozenset[str] = LEGACY_READONLY_CONFIG_KEYS
_LEGACY_PORTFOLIO_POLICY_KEYS: frozenset[str] = frozenset({"options_overlays_enabled"})
_LEGACY_SHORT_SELLING_KEYS: frozenset[str] = frozenset(
    {"borrow_cost_tiers", "hard_to_borrow_si_pct"}
)
MAX_CONFIG_BYTES: int = 64 * 1024
FROZEN_CONFIG_NAME = "generation-config.json"

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,15}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GEMINI_MODEL_RE = re.compile(r"^gemini-[A-Za-z0-9._-]+$")
_SECRET_KEY_RE = re.compile(
    r"api.?key|token|password|secret|credential|authorization|cookie|private.?key",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"^(?:sk-|Bearer\s)|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE
)


class ConfigValidationError(ValueError):
    """Raised when a GenerationConfig payload violates schema or domain rules."""


@dataclass(frozen=True)
class PortfolioSizeProfile:
    """Position-sizing and concentration parameters for a portfolio tier."""

    name: str  # "5k", "10k", "50k", "100k"
    total_capital: float
    max_position_pct: float
    min_position_value: float
    max_positions: int
    sector_concentration_cap: float
    cash_reserve_pct: float

    # Short selling eligibility
    short_eligible: bool = False
    max_short_exposure_pct: float = 0.0
    max_single_short_pct: float = 0.05
    margin_cash_buffer_pct: float = 0.0
    max_correlated_shorts: int = 0

    # Commodity eligibility
    commodity_eligible: bool = False
    max_commodity_allocation_pct: float = 0.0
    commodity_instruments: tuple[str, ...] = ()

    # Portfolio-policy limits
    max_strategy_exposure_pct: float = 1.0
    max_event_cluster_exposure_pct: float = 1.0
    max_position_risk_contribution_pct: float = 1.0


SIZE_PROFILES: dict[str, PortfolioSizeProfile] = {
    "5k": PortfolioSizeProfile(
        name="5k",
        total_capital=5_000.0,
        max_position_pct=0.25,
        min_position_value=50.0,
        max_positions=5,
        sector_concentration_cap=0.50,
        cash_reserve_pct=0.10,
        max_strategy_exposure_pct=0.50,
        max_event_cluster_exposure_pct=0.25,
        max_position_risk_contribution_pct=0.40,
        commodity_eligible=True,
        max_commodity_allocation_pct=0.15,
        commodity_instruments=("GLD", "SLV", "PDBC", "COPX", "XLE"),
    ),
    "10k": PortfolioSizeProfile(
        name="10k",
        total_capital=10_000.0,
        max_position_pct=0.20,
        min_position_value=100.0,
        max_positions=8,
        sector_concentration_cap=0.40,
        cash_reserve_pct=0.10,
        max_strategy_exposure_pct=0.40,
        max_event_cluster_exposure_pct=0.20,
        max_position_risk_contribution_pct=0.35,
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=("GLD", "SLV", "PDBC", "COPX", "XLE"),
    ),
    "50k": PortfolioSizeProfile(
        name="50k",
        total_capital=50_000.0,
        max_position_pct=0.10,
        min_position_value=250.0,
        max_positions=15,
        sector_concentration_cap=0.30,
        cash_reserve_pct=0.15,
        max_strategy_exposure_pct=0.25,
        max_event_cluster_exposure_pct=0.15,
        max_position_risk_contribution_pct=0.30,
        short_eligible=True,
        max_short_exposure_pct=0.15,
        max_single_short_pct=0.05,
        margin_cash_buffer_pct=0.20,
        max_correlated_shorts=2,
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=("GLD", "SLV", "PDBC", "COPX", "XLE", "USO", "UNG"),
    ),
    "100k": PortfolioSizeProfile(
        name="100k",
        total_capital=100_000.0,
        max_position_pct=0.08,
        min_position_value=500.0,
        max_positions=20,
        sector_concentration_cap=0.25,
        cash_reserve_pct=0.15,
        max_strategy_exposure_pct=0.20,
        max_event_cluster_exposure_pct=0.10,
        max_position_risk_contribution_pct=0.25,
        short_eligible=True,
        max_short_exposure_pct=0.20,
        max_single_short_pct=0.05,
        margin_cash_buffer_pct=0.15,
        max_correlated_shorts=4,
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=("GLD", "SLV", "PDBC", "COPX", "XLE", "USO", "UNG"),
    ),
}

HORIZON_PARAMS: dict[str, dict[str, Any]] = {
    "30d": {
        "hold_days_default": 25,
        "hold_days_range": (20, 45),
        "signal_decay_window": (5, 10),
        "commodity_eligible": False,
    },
    "3m": {
        "hold_days_default": 90,
        "hold_days_range": (60, 120),
        "signal_decay_window": (15, 30),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (7, 21),
    },
    "6m": {
        "hold_days_default": 180,
        "hold_days_range": (120, 210),
        "signal_decay_window": (30, 60),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (14, 45),
    },
    "1y": {
        "hold_days_default": 300,
        "hold_days_range": (250, 365),
        "signal_decay_window": (60, 120),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (30, 90),
        "commodity_instruments_override": ["GLD", "SLV"],
    },
}


@dataclass
class CohortConfig:
    """Configuration for a single cohort."""

    name: str  # "horizon_30d_size_5k"
    state_dir: str
    horizon: str  # "30d", "3m", "6m", "1y"
    size_profile: str  # "5k", "10k", "50k", "100k"
    use_llm: bool = True
    allowed_strategies: tuple[str, ...] | None = None
    committee_mode: str = "committee"  # "committee" | "formula"
    search_mode: str = "push"  # "push" | "pull"

    def __post_init__(self) -> None:
        if self.allowed_strategies is not None:
            self.allowed_strategies = _check_tuple(
                self.allowed_strategies,
                "cohort.allowed_strategies",
                allow_empty=False,
                allowed=VALID_STRATEGIES,
            )
        _check_str(self.committee_mode, "cohort.committee_mode", allowed=VALID_COMMITTEE_MODES)
        _check_str(self.search_mode, "cohort.search_mode", allowed=VALID_SEARCH_MODES)


def build_default_cohorts(
    state_dir: str | Path = "data/state",
    *,
    use_llm: bool = True,
) -> list[CohortConfig]:
    """Build the 16-cohort horizon x size matrix."""
    base = str(state_dir)
    return [
        CohortConfig(
            name=f"horizon_{h}_size_{s}",
            state_dir=f"{base}/horizon_{h}_size_{s}",
            horizon=h,
            size_profile=s,
            use_llm=use_llm,
        )
        for h in COHORT_HORIZONS
        for s in COHORT_SIZES
    ]


def build_isolated_cohorts(
    state_dir: str | Path = "data/state",
    *,
    horizon: str = "3m",
    use_llm: bool = True,
) -> list[CohortConfig]:
    """Build the 8-book $100k one-change-at-a-time isolated experiment layout."""
    _check_str(horizon, "isolated_horizon", allowed=VALID_COHORT_HORIZONS)
    base = str(state_dir)
    cohorts: list[CohortConfig] = []
    for strategy in ACTIVE_STRATEGIES:
        name = f"iso_src_{strategy}"
        cohorts.append(
            CohortConfig(
                name=name,
                state_dir=f"{base}/{name}",
                horizon=horizon,
                size_profile="100k",
                use_llm=False if strategy == "govt_contracts" else use_llm,
                allowed_strategies=(strategy,),
                committee_mode="formula",
                search_mode="push",
            )
        )
    ladder = (
        ("iso_rule_baseline", False, "formula", "push"),
        ("iso_push_formula", use_llm, "formula", "push"),
        ("iso_full_ai_pm", use_llm, "committee", "push"),
    )
    for name, book_use_llm, committee_mode, search_mode in ladder:
        cohorts.append(
            CohortConfig(
                name=name,
                state_dir=f"{base}/{name}",
                horizon=horizon,
                size_profile="100k",
                use_llm=book_use_llm,
                allowed_strategies=None,
                committee_mode=committee_mode,
                search_mode=search_mode,
            )
        )
    return cohorts


def build_cohorts_for_config(
    config: GenerationConfig,
    state_dir: str | Path = "data/state",
    *,
    use_llm: bool = True,
) -> list[CohortConfig]:
    """Build cohort configs matching ``config.cohort_layout`` (matrix or isolated)."""
    if config.cohort_layout == "isolated":
        cohorts = build_isolated_cohorts(
            state_dir,
            horizon=config.isolated_horizon,
            use_llm=use_llm,
        )
    elif config.cohort_layout == "matrix":
        cohorts = build_default_cohorts(state_dir, use_llm=use_llm)
    else:
        raise ConfigValidationError(f"unsupported cohort_layout: {config.cohort_layout!r}")
    if config.search_mode != "push":
        for cohort in cohorts:
            cohort.search_mode = config.search_mode
    return cohorts


def _validate_secret_free(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ConfigValidationError("config nesting depth exceeded")
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and _SECRET_KEY_RE.search(k) and v not in (None, ""):
                raise ConfigValidationError(f"config must not contain secret key: {k!r}")
            _validate_secret_free(v, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_secret_free(item, depth + 1)
    elif isinstance(value, str) and _SECRET_VALUE_RE.search(value):
        raise ConfigValidationError("config must not contain secret material")


def _check_str(
    val: Any,
    name: str,
    *,
    allowed: frozenset[str] | None = None,
    gemini: bool = False,
) -> str:
    if type(val) is not str or not val.strip():
        raise ConfigValidationError(f"{name} must be a non-empty string")
    if _SECRET_VALUE_RE.search(val):
        raise ConfigValidationError(f"{name} must not contain secret material")
    if allowed is not None and val not in allowed:
        raise ConfigValidationError(f"{name} must be one of {sorted(allowed)}, got {val!r}")
    if gemini and (not is_gemini_model(val) or _GEMINI_MODEL_RE.fullmatch(val) is None):
        raise ConfigValidationError(f"{name} must be a valid Gemini model, got {val!r}")
    return val


def _check_num(
    val: Any,
    name: str,
    *,
    is_int: bool = False,
    lo: float | None = None,
    hi: float | None = None,
    strict_lo: bool = False,
) -> Any:
    if is_int:
        if type(val) is not int:
            raise ConfigValidationError(f"{name} must be int, got {type(val).__name__}")
        num: int | float = val
    else:
        if type(val) not in (int, float) or not math.isfinite(float(val)):
            raise ConfigValidationError(f"{name} must be a finite number")
        num = float(val)
    if lo is not None and (num <= lo if strict_lo else num < lo):
        raise ConfigValidationError(f"{name} out of lower bound: {num}")
    if hi is not None and num > hi:
        raise ConfigValidationError(f"{name} out of upper bound: {num}")
    return num


def _check_dec(val: Any, name: str, *, lo: Decimal = Decimal("0")) -> str:
    text = _check_str(val, name)
    if text != text.strip():
        raise ConfigValidationError(f"{name} must not have surrounding whitespace")
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise ConfigValidationError(f"{name} must be a valid decimal string: {text!r}") from exc
    if not dec.is_finite() or dec < lo:
        raise ConfigValidationError(f"{name} must be a finite decimal >= {lo}, got {text!r}")
    return text


def _check_tuple(
    val: Any,
    name: str,
    *,
    allow_empty: bool = False,
    allowed: frozenset[str] | None = None,
    pattern: re.Pattern[str] | None = None,
) -> tuple[str, ...]:
    if not isinstance(val, (list, tuple)):
        raise ConfigValidationError(f"{name} must be a list of strings")
    items, seen = [], set()
    for idx, raw in enumerate(val):
        item = _check_str(raw, f"{name}[{idx}]", allowed=allowed)
        if pattern is not None and pattern.fullmatch(item) is None:
            raise ConfigValidationError(f"{name}[{idx}] invalid format: {item!r}")
        if item in seen:
            raise ConfigValidationError(f"{name} contains duplicate entry: {item!r}")
        seen.add(item)
        items.append(item)
    if not allow_empty and not items:
        raise ConfigValidationError(f"{name} must not be empty")
    return tuple(items)


def _validate_section(obj: Any, section: str, rules: Mapping[str, tuple]) -> None:
    """Generic dataclass field validator enforcing types, bounds, decimals, and enums."""
    for name, rule in rules.items():
        val = getattr(obj, name)
        kind = rule[0]
        fq = f"{section}.{name}" if section else name
        if kind == "str":
            _check_str(val, fq, allowed=rule[1] if len(rule) > 1 else None)
        elif kind == "opt_str":
            if val is not None:
                _check_str(val, fq)
        elif kind == "gemini":
            _check_str(val, fq, gemini=True)
        elif kind == "bool":
            if type(val) is not bool:
                raise ConfigValidationError(f"{fq} must be bool, got {type(val).__name__}")
        elif kind == "int":
            _check_num(val, fq, is_int=True, lo=rule[1], hi=rule[2])
        elif kind == "float":
            strict = rule[3] if len(rule) > 3 else False
            object.__setattr__(
                obj, name, _check_num(val, fq, lo=rule[1], hi=rule[2], strict_lo=strict)
            )
        elif kind == "dec":
            _check_dec(val, fq, lo=Decimal(rule[1]))
        elif kind == "tuple":
            object.__setattr__(
                obj,
                name,
                _check_tuple(val, fq, allow_empty=rule[1], allowed=rule[2], pattern=rule[3]),
            )
        elif kind == "sub":
            if not isinstance(val, rule[1]):
                raise ConfigValidationError(f"{fq} must be {rule[1].__name__}")


def _from_mapping(
    cls: type,
    data: Mapping[str, Any],
    section: str,
    *,
    sub_types: Mapping[str, type] = (),
    ignore_keys: frozenset[str] = frozenset(),
    allow_legacy_keys: bool = False,
) -> Any:
    if not isinstance(data, Mapping):
        raise ConfigValidationError(f"{section} must be a mapping")
    allowed = frozenset(f.name for f in fields(cls))
    unknown = sorted(set(data.keys()) - allowed - ignore_keys)
    if unknown:
        raise ConfigValidationError(f"unknown key(s) in {section}: {', '.join(unknown)}")
    kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in allowed}
    for key, sub_cls in dict(sub_types).items():
        if key in kwargs and not isinstance(kwargs[key], sub_cls):
            if not isinstance(kwargs[key], Mapping):
                raise ConfigValidationError(f"{key} must be a mapping")
            if allow_legacy_keys and key in {"portfolio_policy", "short_selling"}:
                kwargs[key] = sub_cls.from_dict(
                    kwargs[key], allow_legacy_keys=allow_legacy_keys
                )
            else:
                kwargs[key] = sub_cls.from_dict(kwargs[key])
    return cls(**kwargs)


def _to_plain(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(obj):
        val = getattr(obj, f.name)
        if hasattr(val, "to_dict"):
            out[f.name] = val.to_dict()
        elif isinstance(val, tuple):
            out[f.name] = list(val)
        elif isinstance(val, Mapping):
            out[f.name] = dict(val)
        else:
            out[f.name] = val
    return out


@dataclass(frozen=True)
class PaperLedgerConfig:
    calendar: str = "XNYS"
    pricing_version: str = "raw-alpaca-sip-v1"
    cost_model_version: str = "equity-10bps-act365-v2"
    execution_clock_version: str = "causal-xnys-open-stops-v2"
    benchmark_symbols: tuple[str, ...] = ("SPY", "BIL", "VTI", "VT")
    slippage_bps: str = "10"
    commission_per_fill: str = "0"
    other_fee_per_fill: str = "0"
    margin_requirement: str = "1.50"
    existing_short_missing_borrow_rate: str = "0.30"
    idle_cash_yield_rate: str = "0"
    margin_financing_rate: str = "0"
    bar_max_age_hours: int = 24
    policy_id: str | None = None

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "paper_ledger",
            {
                "calendar": ("str", frozenset({"XNYS"})),
                "pricing_version": ("str",),
                "cost_model_version": ("str",),
                "execution_clock_version": ("str",),
                "benchmark_symbols": ("tuple", False, None, _TICKER_RE),
                "slippage_bps": ("dec", "0"),
                "commission_per_fill": ("dec", "0"),
                "other_fee_per_fill": ("dec", "0"),
                "margin_requirement": ("dec", "1"),
                "existing_short_missing_borrow_rate": ("dec", "0"),
                "idle_cash_yield_rate": ("dec", "0"),
                "margin_financing_rate": ("dec", "0"),
                "bar_max_age_hours": ("int", 1, 168),
                "policy_id": ("opt_str",),
            },
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PaperLedgerConfig:
        return _from_mapping(cls, data, "paper_ledger")

    def to_dict(self) -> dict[str, Any]:
        payload = _to_plain(self)
        if payload.get("policy_id") is None:
            payload.pop("policy_id", None)
        return payload


@dataclass(frozen=True)
class PortfolioPolicyConfig:
    version: str = "portfolio_policy_v2"
    annualized_volatility_floor: float = 0.15
    volatility_lookback_sessions: int = 60
    max_open_chase_pct: float = 0.05

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "portfolio_policy",
            {
                "version": ("str", frozenset({"portfolio_policy_v2"})),
                "annualized_volatility_floor": ("float", 0.0, 2.0, True),
                "volatility_lookback_sessions": ("int", 5, 252),
                "max_open_chase_pct": ("float", 0.0, 0.50, True),
            },
        )

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, allow_legacy_keys: bool = False
    ) -> PortfolioPolicyConfig:
        ignore = _LEGACY_PORTFOLIO_POLICY_KEYS if allow_legacy_keys else frozenset()
        return _from_mapping(cls, data, "portfolio_policy", ignore_keys=ignore)

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class RiskDisciplineConfig:
    reentry_cooldown_days: int = 7
    regime_vix_stressed: float = 25.0
    short_conviction_threshold: float = 0.60

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "risk_discipline",
            {
                "reentry_cooldown_days": ("int", 0, 90),
                "regime_vix_stressed": ("float", 5.0, 100.0),
                "short_conviction_threshold": ("float", 0.0, 1.0),
            },
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RiskDisciplineConfig:
        return _from_mapping(cls, data, "risk_discipline")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class ShortSellingConfig:
    borrow_cost_reject_above: float = 0.05

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "short_selling",
            {
                "borrow_cost_reject_above": ("float", 0.0, 1.0),
            },
        )

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, allow_legacy_keys: bool = False
    ) -> ShortSellingConfig:
        ignore = _LEGACY_SHORT_SELLING_KEYS if allow_legacy_keys else frozenset()
        return _from_mapping(cls, data, "short_selling", ignore_keys=ignore)

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class RiskGateSettings:
    max_positions: int = 8
    max_position_pct: float = 0.15
    min_position_value: float = 50.0
    daily_loss_limit_pct: float = 0.03
    max_drawdown_pct: float = 0.15
    per_strategy_max: int = 3
    global_stop_loss_pct: float = 0.08
    long_only: bool = True

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "risk_gate",
            {
                "max_positions": ("int", 1, 100),
                "max_position_pct": ("float", 0.0, 1.0, True),
                "min_position_value": ("float", 0.0, None, True),
                "daily_loss_limit_pct": ("float", 0.0, 1.0, True),
                "max_drawdown_pct": ("float", 0.0, 1.0, True),
                "per_strategy_max": ("int", 1, 50),
                "global_stop_loss_pct": ("float", 0.0, 1.0, True),
                "long_only": ("bool",),
            },
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RiskGateSettings:
        return _from_mapping(cls, data, "risk_gate")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class FinnhubEndpointConfig:
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 15.0
    max_attempts: int = 3
    base_backoff_s: float = 2.0
    max_backoff_s: float = 6.0
    jitter_s: float = 0.5

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "finnhub",
            {
                "connect_timeout_s": ("float", 0.1, 60.0),
                "read_timeout_s": ("float", 0.5, 120.0),
                "max_attempts": ("int", 1, 10),
                "base_backoff_s": ("float", 0.0, 30.0),
                "max_backoff_s": ("float", 0.0, 60.0),
                "jitter_s": ("float", 0.0, 10.0),
            },
        )
        if self.max_backoff_s < self.base_backoff_s:
            raise ConfigValidationError("finnhub.max_backoff_s must be >= base_backoff_s")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FinnhubEndpointConfig:
        return _from_mapping(cls, data, "finnhub_endpoint")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class FinnhubReliabilityConfig:
    rate_delay_s: float = 1.1
    workflow_budget_s: float = 240.0
    earnings_calendar: FinnhubEndpointConfig = field(
        default_factory=lambda: FinnhubEndpointConfig(read_timeout_s=30.0)
    )
    company_peers: FinnhubEndpointConfig = field(
        default_factory=lambda: FinnhubEndpointConfig(max_attempts=2, max_backoff_s=4.0)
    )
    company_news: FinnhubEndpointConfig = field(default_factory=FinnhubEndpointConfig)

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "finnhub_reliability",
            {
                "rate_delay_s": ("float", 0.0, 10.0),
                "workflow_budget_s": ("float", 10.0, 270.0),
                "earnings_calendar": ("sub", FinnhubEndpointConfig),
                "company_peers": ("sub", FinnhubEndpointConfig),
                "company_news": ("sub", FinnhubEndpointConfig),
            },
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FinnhubReliabilityConfig:
        return _from_mapping(
            cls,
            data,
            "finnhub_reliability",
            sub_types={
                "earnings_calendar": FinnhubEndpointConfig,
                "company_peers": FinnhubEndpointConfig,
                "company_news": FinnhubEndpointConfig,
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class USASpendingConfig:
    min_fetch_amount: float | None = None
    max_pages: int = 200
    scoring_mode: str = "absolute_legacy"
    min_award_amount: float | None = None
    min_award_to_mcap: float = 0.005
    full_score_ratio: float = 0.05
    crosswalk_path: str | None = None
    crosswalk_sha256: str | None = None

    def __post_init__(self) -> None:
        _check_str(
            self.scoring_mode,
            "usaspending.scoring_mode",
            allowed=VALID_USASPENDING_SCORING_MODES,
        )
        is_cap_norm = self.scoring_mode == "cap_normalized"
        if self.min_fetch_amount is None:
            object.__setattr__(
                self,
                "min_fetch_amount",
                1_000_000.0 if is_cap_norm else 50_000_000.0,
            )
        if self.min_award_amount is None:
            object.__setattr__(
                self,
                "min_award_amount",
                1_000_000.0 if is_cap_norm else 10_000_000.0,
            )
        _validate_section(
            self,
            "usaspending",
            {
                "min_fetch_amount": ("float", 0.0, None),
                "max_pages": ("int", 1, 1000),
                "scoring_mode": ("str", VALID_USASPENDING_SCORING_MODES),
                "min_award_amount": ("float", 0.0, None),
                "min_award_to_mcap": ("float", 0.0, 1.0),
                "full_score_ratio": ("float", 0.0, 10.0, True),
                "crosswalk_path": ("opt_str",),
                "crosswalk_sha256": ("opt_str",),
            },
        )
        if self.full_score_ratio < self.min_award_to_mcap:
            raise ConfigValidationError(
                "usaspending.full_score_ratio must be >= min_award_to_mcap"
            )
        if (self.crosswalk_path is None) != (self.crosswalk_sha256 is None):
            raise ConfigValidationError(
                "usaspending.crosswalk_path and crosswalk_sha256 must be set together"
            )
        if self.crosswalk_sha256 is not None and not _SHA256_RE.fullmatch(
            self.crosswalk_sha256
        ):
            raise ConfigValidationError(
                "usaspending.crosswalk_sha256 must be a 64-char lowercase hex digest"
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> USASpendingConfig:
        if isinstance(data, Mapping):
            for key in ("min_fetch_amount", "min_award_amount"):
                if key in data and data[key] is None:
                    raise ConfigValidationError(f"usaspending.{key} must be a finite number")
        return _from_mapping(cls, data, "usaspending")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class GenerationConfig:
    """Canonical typed Gemini-only generation configuration contract."""

    enabled_strategies: tuple[str, ...] = ACTIVE_STRATEGIES
    thesis_model: str = "gemini-4-neon"
    thesis_effort: str = "high"
    portfolio_committee_model: str = "gemini-4-neon"
    portfolio_committee_effort: str = "high"
    bounded_model: str = "gemini-4-hydrogen"
    bounded_effort: str = "high"
    blocked_tickers: tuple[str, ...] = ("GOOGL", "GOOG")
    candidate_analysis_workers: int = 32
    total_capital: float = 5000.0
    execution_mode: str = "paper"
    cohort_layout: str = "matrix"
    isolated_horizon: str = "3m"
    search_mode: str = "push"
    pull_max_calls: int = 6
    prediction_market_enrichment: bool = False
    paper_ledger: PaperLedgerConfig = field(default_factory=PaperLedgerConfig)
    portfolio_policy: PortfolioPolicyConfig = field(default_factory=PortfolioPolicyConfig)
    risk_discipline: RiskDisciplineConfig = field(default_factory=RiskDisciplineConfig)
    short_selling: ShortSellingConfig = field(default_factory=ShortSellingConfig)
    risk_gate: RiskGateSettings = field(default_factory=RiskGateSettings)
    finnhub_reliability: FinnhubReliabilityConfig = field(
        default_factory=FinnhubReliabilityConfig
    )
    usaspending: USASpendingConfig = field(default_factory=USASpendingConfig)

    def __post_init__(self) -> None:
        _validate_section(
            self,
            "",
            {
                "enabled_strategies": ("tuple", False, VALID_STRATEGIES, None),
                "thesis_model": ("gemini",),
                "thesis_effort": ("str", VALID_EFFORT_LEVELS),
                "portfolio_committee_model": ("gemini",),
                "portfolio_committee_effort": ("str", VALID_EFFORT_LEVELS),
                "bounded_model": ("gemini",),
                "bounded_effort": ("str", VALID_EFFORT_LEVELS),
                "blocked_tickers": ("tuple", True, None, _TICKER_RE),
                "candidate_analysis_workers": ("int", 1, 64),
                "total_capital": ("float", 100.0, 10_000_000.0),
                "execution_mode": ("str", VALID_EXECUTION_MODES),
                "cohort_layout": ("str", VALID_COHORT_LAYOUTS),
                "isolated_horizon": ("str", VALID_COHORT_HORIZONS),
                "search_mode": ("str", VALID_SEARCH_MODES),
                "pull_max_calls": ("int", 3, 6),
                "prediction_market_enrichment": ("bool",),
                "paper_ledger": ("sub", PaperLedgerConfig),
                "portfolio_policy": ("sub", PortfolioPolicyConfig),
                "risk_discipline": ("sub", RiskDisciplineConfig),
                "short_selling": ("sub", ShortSellingConfig),
                "risk_gate": ("sub", RiskGateSettings),
                "finnhub_reliability": ("sub", FinnhubReliabilityConfig),
                "usaspending": ("sub", USASpendingConfig),
            },
        )

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, allow_legacy_keys: bool = False
    ) -> GenerationConfig:
        """Construct and strictly validate a GenerationConfig from a mapping.

        ``allow_legacy_keys=True`` is reserved for read-only historical inspection
        of ``gen_001..gen_007`` frozen configs carrying retired fields.
        """
        ignore = LEGACY_READONLY_CONFIG_KEYS if allow_legacy_keys else frozenset()
        return _from_mapping(
            cls,
            data,
            "GenerationConfig",
            sub_types={
                "paper_ledger": PaperLedgerConfig,
                "portfolio_policy": PortfolioPolicyConfig,
                "risk_discipline": RiskDisciplineConfig,
                "short_selling": ShortSellingConfig,
                "risk_gate": RiskGateSettings,
                "finnhub_reliability": FinnhubReliabilityConfig,
                "usaspending": USASpendingConfig,
            },
            ignore_keys=ignore,
            allow_legacy_keys=allow_legacy_keys,
        )

    def with_policy_id(self, policy_id: str) -> GenerationConfig:
        return replace(
            self,
            paper_ledger=replace(self.paper_ledger, policy_id=policy_id),
        )

    def bind_config_file_sha(self, file_sha256: str) -> GenerationConfig:
        """Bind a frozen config file's SHA-256 into ``paper_ledger.policy_id``."""
        configured = self.paper_ledger.policy_id
        bound = ((configured + "-") if configured else "") + f"generation-config-{file_sha256}"
        return self.with_policy_id(bound)

    def for_size_profile(self, profile: PortfolioSizeProfile) -> GenerationConfig:
        """Return a typed config specialized to one cohort's size profile."""
        return replace(
            self,
            total_capital=profile.total_capital,
            risk_gate=replace(
                self.risk_gate,
                max_positions=profile.max_positions,
                max_position_pct=profile.max_position_pct,
                min_position_value=profile.min_position_value,
                long_only=self.risk_gate.long_only or (not profile.short_eligible),
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)

    def canonical_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def __deepcopy__(self, memo: dict[int, Any]) -> GenerationConfig:
        return self


def read_generation_config_bytes(
    path: str | Path,
    *,
    expected_sha256: str | None = None,
    expected_file_sha256: str | None = None,
    allow_legacy_keys: bool = False,
) -> tuple[bytes, GenerationConfig, str]:
    """Read and validate a regular config file, returning (raw_bytes, config, file_sha256)."""
    target = Path(path)
    if target.is_symlink():
        raise ConfigValidationError(f"symlinks are not permitted in config path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as exc:
        raise ConfigValidationError(f"unable to open config file {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_CONFIG_BYTES:
            raise ConfigValidationError(f"config file invalid or out of bounds: {path}")
        raw = handle.read(MAX_CONFIG_BYTES + 1)
    if not 0 < len(raw) <= MAX_CONFIG_BYTES:
        raise ConfigValidationError(f"config file size out of bounds: {len(raw)}")
    file_sha = hashlib.sha256(raw).hexdigest()
    if expected_file_sha256 is not None:
        if type(expected_file_sha256) is not str or not _SHA256_RE.fullmatch(expected_file_sha256):
            raise ConfigValidationError("expected_file_sha256 must be a 64-char lowercase hex digest")
        if file_sha != expected_file_sha256:
            raise ConfigValidationError(
                f"config file sha256 mismatch: expected {expected_file_sha256}, got {file_sha}"
            )
    try:
        parsed = load_json_strict(raw.decode("utf-8"), max_bytes=MAX_CONFIG_BYTES)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigValidationError(f"invalid config JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigValidationError("config root must be a JSON object")
    _validate_secret_free(
        {k: v for k, v in parsed.items() if not (allow_legacy_keys and k in LEGACY_READONLY_CONFIG_KEYS)}
    )
    config = GenerationConfig.from_dict(parsed, allow_legacy_keys=allow_legacy_keys)
    if expected_sha256 is not None:
        if type(expected_sha256) is not str or not _SHA256_RE.fullmatch(expected_sha256):
            raise ConfigValidationError("expected_sha256 must be a 64-char lowercase hex digest")
        if config.sha256() != expected_sha256:
            raise ConfigValidationError(
                f"config canonical sha256 mismatch: expected {expected_sha256}, got {config.sha256()}"
            )
    return raw, config, file_sha


def missing_gemini_credentials(
    config_payload: GenerationConfig | Mapping[str, Any] | None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Gemini API credentials are missing from the environment."""
    if config_payload is None:
        return False
    env = os.environ if environ is None else environ
    has_key = bool(
        str(env.get("GEMINI_API_KEY", "") or "").strip()
        or str(env.get("GOOGLE_API_KEY", "") or "").strip()
    )
    return not has_key


def configure_strategies(
    strategies: Sequence[Any],
    config: GenerationConfig | Mapping[str, Any],
) -> list[Any]:
    """Filter strategies to those enabled by ``GenerationConfig``."""
    if isinstance(config, GenerationConfig):
        allowed: set[str] | None = set(config.enabled_strategies)
    else:
        enabled = config.get("enabled_strategies")
        allowed = (
            {str(s) for s in enabled}
            if isinstance(enabled, (list, tuple, set, frozenset)) and enabled
            else None
        )
    return [
        s
        for s in strategies
        if allowed is None
        or getattr(s, "name", None) in allowed
        or getattr(s, "name", None) is None
    ]


__all__ = [
    "ACTIVE_STRATEGIES",
    "VALID_STRATEGIES",
    "VALID_EFFORT_LEVELS",
    "VALID_EXECUTION_MODES",
    "VALID_COHORT_HORIZONS",
    "VALID_COHORT_LAYOUTS",
    "VALID_COMMITTEE_MODES",
    "VALID_SEARCH_MODES",
    "VALID_USASPENDING_SCORING_MODES",
    "LEGACY_READONLY_CONFIG_KEYS",
    "RETIRED_CONFIG_KEYS",
    "MAX_CONFIG_BYTES",
    "FROZEN_CONFIG_NAME",
    "ConfigValidationError",
    "PortfolioSizeProfile",
    "SIZE_PROFILES",
    "HORIZON_PARAMS",
    "CohortConfig",
    "build_default_cohorts",
    "build_isolated_cohorts",
    "build_cohorts_for_config",
    "PaperLedgerConfig",
    "PortfolioPolicyConfig",
    "RiskDisciplineConfig",
    "ShortSellingConfig",
    "RiskGateSettings",
    "FinnhubEndpointConfig",
    "FinnhubReliabilityConfig",
    "USASpendingConfig",
    "GenerationConfig",
    "read_generation_config_bytes",
    "missing_gemini_credentials",
    "configure_strategies",
]
