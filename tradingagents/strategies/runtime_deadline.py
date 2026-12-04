"""Absolute model budgets and sanitized Gemini transport error diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import math
import time
from typing import Any

_CURRENT_MODEL_DEADLINE: ContextVar[float | None] = ContextVar("model_deadline", default=None)
DEFAULT_MODEL_BUDGET_S = 2400.0
MODEL_CALL_CAP_S = 120.0

_GEMINI_ERROR_CODES = frozenset({
    "rate_limit_exceeded",
    "auth_denied",
    "model_unavailable",
    "provider_error",
    "stream_interrupted",
    "stream_incomplete",
    "stream_invalid",
    "response_refused",
    "response_empty",
    "response_too_large",
    "invalid_request",
})
_SECONDS_BOUND = 7 * 24 * 60 * 60


def validate_error_metadata(value: Any) -> dict[str, Any]:
    """Validate normalized Gemini error metadata at exception boundaries."""
    if type(value) is not dict:
        return {}
    result: dict[str, Any] = {}
    code = value.get("error_code")
    if type(code) is str and code in _GEMINI_ERROR_CODES:
        result["error_code"] = code
    retry_after = value.get("retry_after_seconds")
    if (
        type(retry_after) in (int, float)
        and 0 <= retry_after <= _SECONDS_BOUND
        and math.isfinite(retry_after)
    ):
        result["retry_after_seconds"] = float(retry_after)
    return result


def extract_error_metadata(exc: BaseException) -> dict[str, Any]:
    """Extract fixed Gemini enum error codes and optional numeric Retry-After."""
    values: dict[str, Any] = {"error_code": getattr(exc, "code", None)}
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is not None:
        try:
            raw_retry = headers.get("retry-after") or headers.get("Retry-After")
            if isinstance(raw_retry, str) and raw_retry.strip():
                values["retry_after_seconds"] = float(raw_retry.strip())
        except (AttributeError, TypeError, ValueError):
            pass
    return validate_error_metadata(values)


def model_phase_budget_seconds(config: Any = None) -> float:
    _ = config
    return DEFAULT_MODEL_BUDGET_S


class ModelDeadlineExceeded(TimeoutError):
    """The shared model phase or individual transport exhausted its allowance."""


class ModelTransportError(RuntimeError):
    def __init__(
        self,
        reason: str,
        status_code: int | None = None,
        *,
        error_metadata: Any = None,
    ) -> None:
        self.error_metadata = validate_error_metadata(error_metadata)
        self.status_code = status_code
        super().__init__(f"Model transport failed ({reason}, status={status_code})")


@contextmanager
def model_budget(deadline: float):
    if not math.isfinite(deadline):
        raise ValueError("invalid model deadline")
    outer = _CURRENT_MODEL_DEADLINE.get()
    token = _CURRENT_MODEL_DEADLINE.set(
        min(outer, deadline) if outer is not None else deadline
    )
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
