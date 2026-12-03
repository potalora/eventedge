"""Typed, fail-closed generation configuration contract for EventEdge."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from tradingagents.strategies.llm_utils import is_gemini_model
from tradingagents.strategies.orchestration._io import load_json_strict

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
RETIRED_CONFIG_KEYS: frozenset[str] = frozenset({"chatgpt_plan_auth_path", "llm_billing_mode"})
MAX_CONFIG_BYTES: int = 64 * 1024

CONFIG_FILE_ENV = "EVENTEDGE_GENERATION_CONFIG_FILE"
CONFIG_SHA_ENV = "EVENTEDGE_GENERATION_CONFIG_SHA256"
FROZEN_CONFIG_NAME = "generation-config.json"

_TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,15}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GEMINI_MODEL_RE = re.compile(r"^gemini-[A-Za-z0-9._-]+$")
_SECRET_KEY_RE = re.compile(
    r"api.?key|token|password|secret|credential|authorization|cookie|private.?key", re.IGNORECASE
)
_SECRET_VALUE_RE = re.compile(r"^(?:sk-|Bearer\s)|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE)


class ConfigValidationError(ValueError):
    """Raised when a GenerationConfig payload violates schema or domain rules."""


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


def _check_str(val: Any, name: str, *, allowed: frozenset[str] | None = None, gemini: bool = False) -> str:
    if type(val) is not str or not val.strip():
        raise ConfigValidationError(f"{name} must be a non-empty string")
    if _SECRET_VALUE_RE.search(val):
        raise ConfigValidationError(f"{name} must not contain secret material")
    if allowed is not None and val not in allowed:
        raise ConfigValidationError(f"{name} must be one of {sorted(allowed)}, got {val!r}")
    if gemini and (not is_gemini_model(val) or _GEMINI_MODEL_RE.fullmatch(val) is None):
        raise ConfigValidationError(f"{name} must be a valid Gemini model, got {val!r}")
    return val


def _check_num(val: Any, name: str, *, is_int: bool = False, lo: float | None = None, hi: float | None = None, strict_lo: bool = False) -> Any:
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


def _check_tuple(val: Any, name: str, *, allow_empty: bool = False, allowed: frozenset[str] | None = None, pattern: re.Pattern[str] | None = None) -> tuple[str, ...]:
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
            object.__setattr__(obj, name, _check_num(val, fq, lo=rule[1], hi=rule[2], strict_lo=strict))
        elif kind == "dec":
            _check_dec(val, fq, lo=Decimal(rule[1]))
        elif kind == "tuple":
            object.__setattr__(obj, name, _check_tuple(val, fq, allow_empty=rule[1], allowed=rule[2], pattern=rule[3]))
        elif kind == "sub":
            if not isinstance(val, rule[1]):
                raise ConfigValidationError(f"{fq} must be {rule[1].__name__}")


def _from_mapping(cls: type, data: Mapping[str, Any], section: str, *, sub_types: Mapping[str, type] = (), ignore_keys: frozenset[str] = frozenset()) -> Any:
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
        _validate_section(self, "paper_ledger", {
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
        })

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
    options_overlays_enabled: bool = False
    max_open_chase_pct: float = 0.05

    def __post_init__(self) -> None:
        _validate_section(self, "portfolio_policy", {
            "version": ("str", frozenset({"portfolio_policy_v2"})),
            "annualized_volatility_floor": ("float", 0.0, 2.0, True),
            "volatility_lookback_sessions": ("int", 5, 252),
            "options_overlays_enabled": ("bool",),
            "max_open_chase_pct": ("float", 0.0, 0.50, True),
        })

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PortfolioPolicyConfig:
        return _from_mapping(cls, data, "portfolio_policy")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class RiskDisciplineConfig:
    reentry_cooldown_days: int = 7
    regime_vix_stressed: float = 25.0
    short_conviction_threshold: float = 0.60

    def __post_init__(self) -> None:
        _validate_section(self, "risk_discipline", {
            "reentry_cooldown_days": ("int", 0, 90),
            "regime_vix_stressed": ("float", 5.0, 100.0),
            "short_conviction_threshold": ("float", 0.0, 1.0),
        })

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RiskDisciplineConfig:
        return _from_mapping(cls, data, "risk_discipline")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


def _default_borrow_tiers() -> Mapping[str, float]:
    return MappingProxyType({"5": 0.005, "15": 0.02, "30": 0.05})


@dataclass(frozen=True)
class ShortSellingConfig:
    borrow_cost_reject_above: float = 0.05
    borrow_cost_tiers: Mapping[str, float] = field(default_factory=_default_borrow_tiers)
    hard_to_borrow_si_pct: int = 30

    def __post_init__(self) -> None:
        _validate_section(self, "short_selling", {
            "borrow_cost_reject_above": ("float", 0.0, 1.0),
            "hard_to_borrow_si_pct": ("int", 1, 100),
        })
        if not isinstance(self.borrow_cost_tiers, Mapping) or not self.borrow_cost_tiers:
            raise ConfigValidationError("short_selling.borrow_cost_tiers must be a non-empty mapping")
        parsed: list[tuple[int, str, float]] = []
        for raw_k, raw_v in self.borrow_cost_tiers.items():
            if type(raw_k) is not str or not re.fullmatch(r"[1-9][0-9]{0,2}", raw_k):
                raise ConfigValidationError(f"short_selling.borrow_cost_tiers key invalid: {raw_k!r}")
            rate = _check_num(raw_v, f"short_selling.borrow_cost_tiers[{raw_k!r}]", lo=0.0, hi=1.0)
            parsed.append((int(raw_k), raw_k, rate))
        parsed.sort(key=lambda item: item[0])
        for prev, curr in zip(parsed, parsed[1:]):
            if curr[2] < prev[2]:
                raise ConfigValidationError("short_selling.borrow_cost_tiers rates must be non-decreasing")
        object.__setattr__(self, "borrow_cost_tiers", MappingProxyType({k: v for _, k, v in parsed}))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShortSellingConfig:
        return _from_mapping(cls, data, "short_selling")

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class RiskGateSettings:
    max_positions: int = 8
    max_position_pct: float = 0.15
    min_position_value: float = 100.0
    daily_loss_limit_pct: float = 0.03
    max_drawdown_pct: float = 0.15
    per_strategy_max: int = 3
    global_stop_loss_pct: float = 0.08
    long_only: bool = True

    def __post_init__(self) -> None:
        _validate_section(self, "risk_gate", {
            "max_positions": ("int", 1, 100),
            "max_position_pct": ("float", 0.0, 1.0, True),
            "min_position_value": ("float", 0.0, None, True),
            "daily_loss_limit_pct": ("float", 0.0, 1.0, True),
            "max_drawdown_pct": ("float", 0.0, 1.0, True),
            "per_strategy_max": ("int", 1, 50),
            "global_stop_loss_pct": ("float", 0.0, 1.0, True),
            "long_only": ("bool",),
        })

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
        _validate_section(self, "finnhub", {
            "connect_timeout_s": ("float", 0.1, 60.0),
            "read_timeout_s": ("float", 0.5, 120.0),
            "max_attempts": ("int", 1, 10),
            "base_backoff_s": ("float", 0.0, 30.0),
            "max_backoff_s": ("float", 0.0, 60.0),
            "jitter_s": ("float", 0.0, 10.0),
        })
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
    earnings_calendar: FinnhubEndpointConfig = field(default_factory=lambda: FinnhubEndpointConfig(read_timeout_s=30.0))
    company_peers: FinnhubEndpointConfig = field(default_factory=lambda: FinnhubEndpointConfig(max_attempts=2, max_backoff_s=4.0))
    company_news: FinnhubEndpointConfig = field(default_factory=FinnhubEndpointConfig)

    def __post_init__(self) -> None:
        _validate_section(self, "finnhub_reliability", {
            "rate_delay_s": ("float", 0.0, 10.0),
            "workflow_budget_s": ("float", 10.0, 270.0),
            "earnings_calendar": ("sub", FinnhubEndpointConfig),
            "company_peers": ("sub", FinnhubEndpointConfig),
            "company_news": ("sub", FinnhubEndpointConfig),
        })

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FinnhubReliabilityConfig:
        return _from_mapping(cls, data, "finnhub_reliability", sub_types={
            "earnings_calendar": FinnhubEndpointConfig,
            "company_peers": FinnhubEndpointConfig,
            "company_news": FinnhubEndpointConfig,
        })

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)


@dataclass(frozen=True)
class GenerationConfig:
    """Canonical Gemini-only generation configuration contract."""

    enabled_strategies: tuple[str, ...] = ACTIVE_STRATEGIES
    thesis_model: str = "gemini-4-neon"
    thesis_effort: str = "high"
    portfolio_committee_model: str = "gemini-4-neon"
    portfolio_committee_effort: str = "high"
    bounded_model: str = "gemini-4-hydrogen"
    bounded_effort: str = "high"
    blocked_tickers: tuple[str, ...] = ("GOOGL", "GOOG")
    candidate_analysis_workers: int = 32
    proposals_per_strategy: int = 3
    total_capital: float = 5000.0
    execution_mode: str = "paper"
    paper_ledger: PaperLedgerConfig = field(default_factory=PaperLedgerConfig)
    portfolio_policy: PortfolioPolicyConfig = field(default_factory=PortfolioPolicyConfig)
    risk_discipline: RiskDisciplineConfig = field(default_factory=RiskDisciplineConfig)
    short_selling: ShortSellingConfig = field(default_factory=ShortSellingConfig)
    risk_gate: RiskGateSettings = field(default_factory=RiskGateSettings)
    finnhub_reliability: FinnhubReliabilityConfig = field(default_factory=FinnhubReliabilityConfig)

    def __post_init__(self) -> None:
        _validate_section(self, "", {
            "enabled_strategies": ("tuple", False, VALID_STRATEGIES, None),
            "thesis_model": ("gemini",),
            "thesis_effort": ("str", VALID_EFFORT_LEVELS),
            "portfolio_committee_model": ("gemini",),
            "portfolio_committee_effort": ("str", VALID_EFFORT_LEVELS),
            "bounded_model": ("gemini",),
            "bounded_effort": ("str", VALID_EFFORT_LEVELS),
            "blocked_tickers": ("tuple", True, None, _TICKER_RE),
            "candidate_analysis_workers": ("int", 1, 64),
            "proposals_per_strategy": ("int", 1, 20),
            "total_capital": ("float", 100.0, 10_000_000.0),
            "execution_mode": ("str", VALID_EXECUTION_MODES),
            "paper_ledger": ("sub", PaperLedgerConfig),
            "portfolio_policy": ("sub", PortfolioPolicyConfig),
            "risk_discipline": ("sub", RiskDisciplineConfig),
            "short_selling": ("sub", ShortSellingConfig),
            "risk_gate": ("sub", RiskGateSettings),
            "finnhub_reliability": ("sub", FinnhubReliabilityConfig),
        })

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, allow_legacy_keys: bool = False) -> GenerationConfig:
        """Construct and strictly validate a GenerationConfig from a mapping."""
        ignore = RETIRED_CONFIG_KEYS if allow_legacy_keys else frozenset()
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
            },
            ignore_keys=ignore,
        )

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)

    def to_runtime_dict(self) -> dict[str, Any]:
        """Project GenerationConfig into runtime dict layout (preserving award attribution policy)."""
        data = self.to_dict()
        autoresearch = {
            **data,
            "state_dir": "data/state",
            "autoresearch_model": self.bounded_model,
            "llm_effort": self.bounded_effort,
            "llm_temperature": 0.0,
            **(
                {"award_attribution_policy": "verified_listed_targets_v1"}
                if "govt_contracts" in self.enabled_strategies
                else {}
            ),
            "paper_trade": {
                "portfolio_committee_enabled": True,
                "portfolio_committee_model": self.portfolio_committee_model,
                "portfolio_committee_effort": self.portfolio_committee_effort,
            },
        }
        return {
            "execution": {"mode": self.execution_mode, "execution_enabled": False},
            "autoresearch": autoresearch,
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)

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
            raise ConfigValidationError(f"config file sha256 mismatch: expected {expected_file_sha256}, got {file_sha}")
    try:
        parsed = load_json_strict(raw.decode("utf-8"), max_bytes=MAX_CONFIG_BYTES)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigValidationError(f"invalid config JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigValidationError("config root must be a JSON object")
    _validate_secret_free({k: v for k, v in parsed.items() if not (allow_legacy_keys and k in RETIRED_CONFIG_KEYS)})
    config = GenerationConfig.from_dict(parsed, allow_legacy_keys=allow_legacy_keys)
    if expected_sha256 is not None:
        if type(expected_sha256) is not str or not _SHA256_RE.fullmatch(expected_sha256):
            raise ConfigValidationError("expected_sha256 must be a 64-char lowercase hex digest")
        if config.sha256() != expected_sha256:
            raise ConfigValidationError(f"config canonical sha256 mismatch: expected {expected_sha256}, got {config.sha256()}")
    return raw, config, file_sha


def load_generation_config(
    path: str | Path,
    *,
    expected_sha256: str | None = None,
    expected_file_sha256: str | None = None,
    allow_legacy_keys: bool = False,
) -> GenerationConfig:
    """Load and validate a GenerationConfig JSON file."""
    _, config, _ = read_generation_config_bytes(
        path,
        expected_sha256=expected_sha256,
        expected_file_sha256=expected_file_sha256,
        allow_legacy_keys=allow_legacy_keys,
    )
    return config


def apply_generation_config(
    defaults: Mapping[str, Any],
    path: str | Path,
    expected_file_sha256: str | None = None,
    *,
    allow_legacy_keys: bool = False,
) -> dict[str, Any]:
    """Load a frozen GenerationConfig and bind its file SHA-256 into paper_ledger.policy_id."""
    _, typed, file_sha = read_generation_config_bytes(
        path, expected_file_sha256=expected_file_sha256, allow_legacy_keys=allow_legacy_keys
    )
    result = deepcopy(dict(defaults))
    runtime = typed.to_runtime_dict()
    if defaults.get("autoresearch", {}).get("state_dir"):
        runtime["autoresearch"]["state_dir"] = defaults["autoresearch"]["state_dir"]
    result["execution"] = runtime["execution"]
    result["autoresearch"] = {**result.get("autoresearch", {}), **runtime["autoresearch"]}
    result["_generation_config"] = typed
    ledger = result["autoresearch"].setdefault("paper_ledger", {})
    configured = ledger.get("policy_id")
    ledger["policy_id"] = ((configured + "-") if configured else "") + f"generation-config-{file_sha}"
    return result


def missing_gemini_credentials(
    config_payload: GenerationConfig | Mapping[str, Any] | None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when Gemini API credentials are missing from the environment."""
    if config_payload is None:
        return False
    env = os.environ if environ is None else environ
    has_key = bool(str(env.get("GEMINI_API_KEY", "") or "").strip() or str(env.get("GOOGLE_API_KEY", "") or "").strip())
    return not has_key


def configure_strategies(
    strategies: Sequence[Any],
    config: Mapping[str, Any] | GenerationConfig,
    *,
    full_config: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Filter strategies to those enabled by GenerationConfig or runtime config."""
    _ = full_config
    if isinstance(config, GenerationConfig):
        allowed: set[str] | None = set(config.enabled_strategies)
    else:
        enabled = config.get("enabled_strategies")
        disabled = config.get("disabled_strategies") or {}
        if isinstance(enabled, (list, tuple, set, frozenset)) and enabled:
            allowed = {str(s) for s in enabled}
        elif isinstance(disabled, Mapping) and disabled:
            allowed = set(ACTIVE_STRATEGIES) - set(disabled.keys())
        else:
            allowed = None
    return [s for s in strategies if allowed is None or getattr(s, "name", None) in allowed or getattr(s, "name", None) is None]


__all__ = [
    "ACTIVE_STRATEGIES",
    "VALID_STRATEGIES",
    "VALID_EFFORT_LEVELS",
    "VALID_EXECUTION_MODES",
    "RETIRED_CONFIG_KEYS",
    "MAX_CONFIG_BYTES",
    "CONFIG_FILE_ENV",
    "CONFIG_SHA_ENV",
    "FROZEN_CONFIG_NAME",
    "ConfigValidationError",
    "PaperLedgerConfig",
    "PortfolioPolicyConfig",
    "RiskDisciplineConfig",
    "ShortSellingConfig",
    "RiskGateSettings",
    "FinnhubEndpointConfig",
    "FinnhubReliabilityConfig",
    "GenerationConfig",
    "read_generation_config_bytes",
    "load_generation_config",
    "apply_generation_config",
    "missing_gemini_credentials",
    "configure_strategies",
]
