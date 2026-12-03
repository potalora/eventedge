"""Absolute model budgets and sanitized model-transport error diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import math
import re
import time

_CURRENT_MODEL_DEADLINE: ContextVar[float | None] = ContextVar("model_deadline", default=None)
DEFAULT_MODEL_BUDGET_S = 2400.0
MODEL_CALL_CAP_S = 120.0

_ERROR_CODES = frozenset({
    "rate_limit_exceeded", "slow_down", "insufficient_quota",
    "credit_balance_exhausted", "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded", "organization_usage_limit_exceeded",
    "subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable",
    "auth_denied", "profile_changed", "model_unavailable", "provider_error",
    "stream_interrupted", "stream_incomplete", "stream_invalid", "response_refused",
    "response_empty", "response_too_large", "invalid_request",
})
_ERROR_TYPES = frozenset({"rate_limit_error", "insufficient_quota", "requests", "tokens"})
_COUNTER_BOUND = 10**12
_SECONDS_BOUND = 7 * 24 * 60 * 60
_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]{1,6})?")
_DURATION = re.compile(
    r"(?:(\d+(?:\.\d{1,6})?)d)?(?:(\d+(?:\.\d{1,6})?)h)?"
    r"(?:(\d+(?:\.\d{1,6})?)m)?(?:(\d+(?:\.\d{1,6})?)s)?(?:(\d+(?:\.\d{1,6})?)ms)?"
)
_HEADER_RULES = {
    **{f"x-ratelimit-{kind}-{unit}": (f"rate_limit_{kind}_{unit.replace('-', '_')}", "counter")
       for kind in ("limit", "remaining") for unit in ("requests", "tokens", "project-tokens")},
    **{f"x-ratelimit-reset-{unit}": (f"rate_limit_reset_{unit.replace('-', '_')}_seconds", "duration")
       for unit in ("requests", "tokens", "project-tokens")},
    "retry-after": ("retry_after_seconds", "seconds"),
    "retry-after-ms": ("retry_after_ms_seconds", "milliseconds"),
}


def validate_error_metadata(value) -> dict:
    """Validate normalized error metadata at exception boundaries (no raw text/URLs)."""
    if type(value) is not dict:
        return {}
    result = {}
    for key, allowed in (("error_code", _ERROR_CODES), ("error_type", _ERROR_TYPES)):
        item = value.get(key)
        if type(item) is str and item in allowed:
            result[key] = item
    for key, kind in _HEADER_RULES.values():
        item = value.get(key)
        if kind == "counter":
            if type(item) is int and 0 <= item <= _COUNTER_BOUND:
                result[key] = item
        elif type(item) in (int, float) and 0 <= item <= _SECONDS_BOUND and math.isfinite(item):
            result[key] = item
    return result


def extract_error_metadata(exc: BaseException) -> dict:
    """Extract only fixed enum codes and finite, bounded numeric rate-limit headers."""
    try:
        values = {"error_code": getattr(exc, "code", None), "error_type": getattr(exc, "type", None)}
        headers = getattr(getattr(exc, "response", None), "headers", None)
        normalized: dict[str, str] = {}
        duplicates: set[str] = set()
        if headers is not None:
            for name, value in headers.items():
                if type(name) is not str:
                    continue
                lower = name.lower()
                if lower in normalized:
                    duplicates.add(lower)
                normalized[lower] = value
        for name, (key, kind) in _HEADER_RULES.items():
            value = normalized.get(name)
            if name in duplicates or type(value) is not str or not 0 < len(value) <= 80:
                continue
            if kind == "counter" and re.fullmatch(r"[0-9]+", value):
                values[key] = int(value)
            elif kind == "duration":
                match = _DURATION.fullmatch(value)
                if match and any(part is not None for part in match.groups()):
                    values[key] = round(
                        sum(float(p) * s for p, s in zip(match.groups(), (86400, 3600, 60, 1, 0.001)) if p is not None),
                        6,
                    )
            elif _NUMBER.fullmatch(value):
                values[key] = float(value) / (1000 if kind == "milliseconds" else 1)
        return validate_error_metadata(values)
    except Exception:
        return {}


def model_phase_budget_seconds(config: dict) -> float:
    return DEFAULT_MODEL_BUDGET_S


class ModelDeadlineExceeded(TimeoutError):
    """The shared model phase or individual transport exhausted its allowance."""


class ModelTransportError(RuntimeError):
    def __init__(self, reason: str, status_code: int | None = None, *, error_metadata=None):
        self.error_metadata = validate_error_metadata(error_metadata)
        self.status_code = status_code
        super().__init__(f"Model transport failed ({reason}, status={status_code})")


@contextmanager
def model_budget(deadline: float):
    if not math.isfinite(deadline):
        raise ValueError("invalid model deadline")
    outer = _CURRENT_MODEL_DEADLINE.get()
    token = _CURRENT_MODEL_DEADLINE.set(min(outer, deadline) if outer is not None else deadline)
    try:
        yield
    finally:
        _CURRENT_MODEL_DEADLINE.reset(token)


def current_model_deadline() -> float | None:
    return _CURRENT_MODEL_DEADLINE.get()


def model_timeout(maximum: float = MODEL_CALL_CAP_S) -> float:
    deadline = current_model_deadline()
    remaining = maximum if deadline is None else min(maximum, deadline - time.monotonic())
    if remaining <= 0:
        raise ModelDeadlineExceeded("model_deadline_exhausted")
    return remaining


def model_backoff(delay: float) -> None:
    if delay >= model_timeout(float("inf")):
        raise ModelDeadlineExceeded("model_deadline_exhausted")
    time.sleep(delay)
    model_timeout()


def bounded_model_phase(function):
    """Give standalone callers the same aggregate ceiling as the daily pipeline."""
    @wraps(function)
    def bounded(*args, **kwargs):
        allowance = model_phase_budget_seconds(getattr(args[0], "config", {}) if args else {})
        deadline = current_model_deadline()
        with model_budget(deadline if deadline is not None else time.monotonic() + allowance):
            return function(*args, **kwargs)
    return bounded
