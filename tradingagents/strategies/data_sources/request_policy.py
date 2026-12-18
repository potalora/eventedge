"""One bounded acquisition budget for HTTP and SDK provider operations.

A deadline is absolute monotonic time. Pacing, Retry-After and transient retries
consume that deadline; no subsequent operation starts after it. SDKs without a
timeout parameter are cooperatively bounded, never forcibly interrupted.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import math
import random
import re
import threading
import time
from typing import Any, Callable, Mapping

from tradingagents.strategies._io import loads_json_strict, require_finite_float

from .fetch_errors import SourceFetchError, source_fetch_error

PROVIDER_LIMITS = {
    "alpaca": ((200, 60),),
    "noaa": ((5, 1), (10000, 86400)),
    "finnhub": ((60, 60),),
    # Official FRED API errors policy: 120 requests per minute.
    "fred": ((120, 60),),
    # SEC EDGAR fair-access policy caps automated clients at <=10 req/s.
    "sec_edgar": ((8, 1),),
    "usaspending": ((1, 0.5),),
    "yfinance": ((1, 1.0),),
    "enrichment": ((1, 0.5),),
    "cftc": ((2, 1.0),),
    "usda": ((2, 1.0),),
    "drought_monitor": ((2, 1.0),),
    "ibkr_borrow": ((2, 1.0),),
}
_RETRY_STATUS = {429, 500, 502, 503, 504}
_LOCK = threading.Lock()
_HISTORY: dict[tuple, deque] = {}
_CURRENT: ContextVar[object] = ContextVar("source_acquisition_budget", default=None)


@dataclass
class _Budget:
    provider: str
    deadline: float
    clock: Callable
    sleep: Callable
    random_fn: Callable
    max_attempts: int
    limits: tuple
    diagnostics: list
    base_backoff: float = 0.5
    max_backoff: float | None = None
    jitter: float = 0.25


@contextmanager
def provider_budget(provider, deadline, *, clock=None, sleep=None,
                    random_fn=None, max_attempts=3, limits=None, diagnostics=None,
                    base_backoff=0.5, max_backoff=None, jitter=0.25):
    """Scope provider operations to a deadline and yield safe diagnostics."""
    if not math.isfinite(deadline) or not 1 <= max_attempts <= 5:
        raise ValueError("invalid provider acquisition budget")
    parent = _CURRENT.get()
    if diagnostics is None and parent is not None and parent.provider == provider:
        # Narrowing an operation's budget must not hide its request outcomes.
        # Explicit sinks and unrelated provider scopes remain independent.
        diagnostics = parent.diagnostics
    budget = _Budget(provider, deadline, clock or time.monotonic, sleep or time.sleep,
                     random_fn or random.random, max_attempts,
                     tuple(PROVIDER_LIMITS.get(provider, ()) if limits is None else limits),
                     diagnostics if diagnostics is not None else [],
                     base_backoff=base_backoff, max_backoff=max_backoff, jitter=jitter)
    token = _CURRENT.set(budget)
    try:
        yield budget.diagnostics
    finally:
        _CURRENT.reset(token)


@contextmanager
def provider_subbudget(provider, *, maximum_seconds, absolute_deadline,
                       max_attempts=None, base_backoff=None, max_backoff=None, jitter=None):
    """Narrow a deadline/retry scope without consuming a physical request slot."""
    if (type(maximum_seconds) not in (int, float) or not math.isfinite(maximum_seconds)
            or maximum_seconds <= 0 or type(absolute_deadline) not in (int, float)
            or not math.isfinite(absolute_deadline)):
        raise ValueError("invalid provider subbudget")
    if max_attempts is not None and (type(max_attempts) is not int or not 1 <= max_attempts <= 5):
        raise ValueError("invalid provider subbudget attempts")
    parent = _CURRENT.get()
    if parent is not None and parent.provider == provider:
        deadline = min(parent.deadline, absolute_deadline, parent.clock() + maximum_seconds)
        options = dict(clock=parent.clock, sleep=parent.sleep, random_fn=parent.random_fn,
                       max_attempts=min(parent.max_attempts, max_attempts) if max_attempts is not None else parent.max_attempts,
                       limits=parent.limits,
                       diagnostics=parent.diagnostics,
                       base_backoff=parent.base_backoff if base_backoff is None else base_backoff,
                       max_backoff=parent.max_backoff if max_backoff is None else max_backoff,
                       jitter=parent.jitter if jitter is None else jitter)
    else:
        deadline = min(absolute_deadline, time.monotonic() + maximum_seconds)
        options = {} if max_attempts is None else {'max_attempts': max_attempts}
        if base_backoff is not None:
            options['base_backoff'] = base_backoff
        if max_backoff is not None:
            options['max_backoff'] = max_backoff
        if jitter is not None:
            options['jitter'] = jitter
    with provider_budget(provider, deadline, **options) as diagnostics:
        yield diagnostics


def current_provider_deadline(provider):
    """Return the active absolute deadline, for adapters with existing policies."""
    budget = _CURRENT.get()
    return budget.deadline if budget is not None and budget.provider == provider else None


def provider_clock_time(provider):
    """Read the matching acquisition clock without changing its absolute deadline."""
    budget = _CURRENT.get()
    return budget.clock() if budget is not None and budget.provider == provider else time.monotonic()


def provider_timeout(provider, maximum=15):
    """Clip an SDK's exposed inactivity timeout to its acquisition budget."""
    budget = _CURRENT.get()
    remaining = budget.deadline - budget.clock() if budget is not None and budget.provider == provider else maximum
    if remaining <= 0:
        raise SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")
    return min(maximum, remaining)


_DEFAULT_READ_TIMEOUT = 15.0


def read_bounded_response(response, *, provider: str | None = None, max_bytes: int,
                          chunk_size: int = 65536, deadline: float | None = None) -> bytes:
    """Read streamed, decompressed bytes within the caller's active budget.

    Uses ``httpx.Response.iter_bytes`` (with an ``iter_content`` duck-type
    fallback for test fakes). The caller owns ``response.close`` in a finally
    block. Monotonic deadline checks surround every chunk so slow trickle
    streams never bypass wall-clock bounds.
    """
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("invalid response byte limit")
    if type(chunk_size) is not int or not 1 <= chunk_size <= 65536:
        raise ValueError("invalid response chunk size")
    if deadline is not None and (
        isinstance(deadline, bool)
        or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline)
    ):
        raise ValueError("invalid response deadline")

    budget = _CURRENT.get()
    has_matching_budget = (
        provider is not None and budget is not None and budget.provider == provider
    )
    effective_deadline = (
        deadline
        if deadline is not None
        else (None if has_matching_budget else time.monotonic() + _DEFAULT_READ_TIMEOUT)
    )

    def _check_deadline() -> None:
        if provider is not None:
            provider_timeout(provider)
        if effective_deadline is not None and time.monotonic() >= effective_deadline:
            raise SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")

    _check_deadline()
    length = response.headers.get("Content-Length")
    if isinstance(length, str) and length.isascii() and length.isdigit():
        # A declared over-limit wire body can be rejected before acquisition.
        # Never trust a smaller declaration: the decompressed count is final.
        if len(length) > 20 or int(length) > max_bytes:
            raise SourceFetchError("Provider response exceeds byte limit", reason_code="invalid_response")
    content = bytearray()
    try:
        if hasattr(response, "iter_bytes") and callable(response.iter_bytes):
            # Pass chunk_size=None so httpx yields decoded wire chunks immediately
            # instead of buffering up to chunk_size (64 KiB) in ByteChunker, allowing
            # _check_deadline() to abort slow trickle bodies on every chunk.
            chunks = iter(response.iter_bytes(chunk_size=None))
        else:
            chunks = iter(response.iter_content(chunk_size=chunk_size))
        while True:
            _check_deadline()
            try:
                chunk = next(chunks)
            except StopIteration:
                _check_deadline()
                break
            _check_deadline()
            if not isinstance(chunk, bytes):
                raise SourceFetchError("Provider response chunk invalid", reason_code="invalid_response")
            if len(content) + len(chunk) > max_bytes:
                raise SourceFetchError("Provider response exceeds byte limit", reason_code="invalid_response")
            content.extend(chunk)
        _check_deadline()
        result = bytes(content)
        _check_deadline()
        return result
    except Exception as error:
        # Preserve a typed timeout anywhere in the bounded exception chain
        # without inspecting messages, URLs or provider bodies.
        failure = source_fetch_error("Provider response acquisition failed", error)
        current, seen = error, set()
        for _ in range(8):
            if current is None or id(current) in seen:
                break
            seen.add(id(current))
            classified = source_fetch_error("Provider response acquisition failed", current)
            if classified.reason_code == "timeout":
                failure = classified
                break
            current = current.__cause__ or current.__context__
        raise failure from None


def _safe_identity(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) else "unknown"


def _wait(budget, delay):
    remaining = budget.deadline - budget.clock()
    if remaining <= 0 or delay >= remaining:
        raise SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")
    if delay > 0:
        budget.sleep(delay)
    if budget.clock() >= budget.deadline:
        raise SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")


def _slot(budget):
    while True:
        _wait(budget, 0)
        with _LOCK:
            now = budget.clock()
            histories = []
            delay = 0.0
            for count, window in budget.limits:
                if count < 1 or window <= 0:
                    raise ValueError("invalid provider rolling limit")
                history = _HISTORY.setdefault((budget.provider, budget.clock, count, window), deque())
                while history and history[0] <= now - window:
                    history.popleft()
                if len(history) >= count:
                    delay = max(delay, history[0] + window - now)
                histories.append(history)
            if delay <= 0:
                for history in histories:
                    history.append(now)
                return
        _wait(budget, delay)


def _retry_after(response):
    value = getattr(response, "headers", {}).get("Retry-After")
    if not isinstance(value, str):
        return 0.0
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


def _run(provider, operation, attempt, *, before_attempt=None, return_statuses=(),
         response_validator=None):
    if response_validator is not None and not callable(response_validator):
        raise ValueError("invalid response validator")
    budget = _CURRENT.get()
    if budget is None or budget.provider != provider:
        with provider_budget(provider, time.monotonic() + 60):
            return _run(provider, operation, attempt, before_attempt=before_attempt,
                        return_statuses=return_statuses, response_validator=response_validator)
    error = None
    attempts = 0
    response = None
    for index in range(budget.max_attempts):
        try:
            if before_attempt is not None:
                before_attempt()
            _slot(budget)
            remaining = budget.deadline - budget.clock()
            if remaining <= 0:
                raise SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")
            attempts += 1
            response = None
            response = attempt(remaining)
            status = getattr(response, "status_code", None)
            if isinstance(status, int) and not 200 <= status < 300:
                if status in return_statuses:
                    # Explicitly transfer this non-retryable HTTP status to a
                    # bounded body owner. Only 304 Not Modified is non-error;
                    # 4xx/5xx statuses remain errors in diagnostics.
                    provider_timeout(provider)
                    budget.diagnostics.append({"provider": _safe_identity(provider),
                        "operation": _safe_identity(operation),
                        "reason_code": None if status == 304 else "http_error",
                        "http_status": status, "attempts": attempts, "recovered": False})
                    return response
                raise SourceFetchError("Provider HTTP request failed", reason_code="http_error", http_status=status)
            if response_validator is not None:
                response_validator(response)
                # Validation consumes the same acquisition deadline. A late
                # result cannot become a successful request diagnostic.
                provider_timeout(provider)
            budget.diagnostics.append({"provider": _safe_identity(provider), "operation": _safe_identity(operation),
                                       "reason_code": None, "http_status": status if isinstance(status, int) else None,
                                       "attempts": attempts, "recovered": attempts > 1})
            return response
        except Exception as exc:
            error = source_fetch_error("Provider acquisition failed", exc)
            response = getattr(exc, "response", response)
            retry_after = _retry_after(response)
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass  # Cleanup must not replace the provider failure.
            retryable = error.reason_code in {"timeout", "transport_error", "provider_maintenance"} or (
                error.reason_code == "http_error" and error.http_status in _RETRY_STATUS)
            if not retryable or index + 1 >= budget.max_attempts:
                break
            raw_delay = budget.base_backoff * (2 ** index) + budget.jitter * budget.random_fn()
            if budget.max_backoff is not None:
                raw_delay = min(budget.max_backoff, raw_delay)
            delay = max(raw_delay, retry_after)
            try:
                _wait(budget, delay)
            except SourceFetchError:
                break
    error = error or SourceFetchError("Provider acquisition deadline exhausted", reason_code="timeout")
    error.attempts = attempts
    budget.diagnostics.append({"provider": _safe_identity(provider), "operation": _safe_identity(operation),
                               "reason_code": error.reason_code, "http_status": error.http_status,
                               "attempts": attempts, "recovered": False})
    raise error from None


def provider_request(provider, method, url, *, operation=None, transport=None,
                     before_attempt=None, return_statuses=(), response_validator=None, **kwargs):
    """Request via shared httpx.Client with bounded retries and rate limits.

    transport optionally supplies a custom (url, **kwargs) callable for tests
    or provider-specific wrappers.
    before_attempt can reject a capped acquisition before any rate slot is
    reserved. It runs for every retry and must not acquire or count requests.
    return_statuses explicitly transfers selected non-retryable HTTP errors to
    the caller, which must bound the body read and close the response. It cannot
    disable transient retries or create a fresh deadline.
    response_validator can reject an accepted response before success is
    recorded. It returns None or raises a fixed SourceFetchError; a typed
    provider_maintenance response uses bounded retries without changing its
    actual HTTP status. Validation consumes the original acquisition deadline.
    """
    if (type(return_statuses) is not tuple or len(return_statuses) > 16
            or any(type(status) is not int or not 300 <= status <= 599
                   or status in _RETRY_STATUS for status in return_statuses)
            or len(set(return_statuses)) != len(return_statuses)):
        raise ValueError("invalid returned HTTP status policy")
    method_lower = method.lower()
    method_upper = method.upper()
    if transport is not None:
        request = transport
    else:
        from . import http_client

        def request(target_url, **opts):
            return http_client.httpx_request(method_upper, target_url, **opts)
    def attempt(remaining):
        options = dict(kwargs)
        timeout = options.get("timeout", 15)
        if isinstance(timeout, tuple):
            # Both connect and read allocations together fit remaining budget.
            total = sum(timeout)
            options["timeout"] = tuple(max(0.001, min(value, remaining * value / total)) for value in timeout)
        else:
            options["timeout"] = max(0.001, min(timeout or 15, remaining))
        return request(url, **options)
    options = {'return_statuses': return_statuses} if return_statuses else {}
    if before_attempt is not None:
        options['before_attempt'] = before_attempt
    if response_validator is not None:
        options['response_validator'] = response_validator
    return _run(provider, operation or method_lower, attempt, **options)


def provider_call(provider, operation, callable, *, maximum_seconds=None):
    """Retry one SDK operation within its cap and any inherited deadline.

    SDK callbacks remain cooperative. The operation cap limits subsequent
    retries; it does not forcibly interrupt an already running SDK call.
    """
    if maximum_seconds is None:
        return _run(provider, operation, lambda remaining: callable())
    if (isinstance(maximum_seconds, bool) or not isinstance(maximum_seconds, (int, float))
            or not math.isfinite(maximum_seconds) or maximum_seconds <= 0):
        raise ValueError("invalid SDK operation budget")
    parent = _CURRENT.get()
    if parent is not None and parent.provider == provider:
        deadline = min(parent.deadline, parent.clock() + maximum_seconds)
        options = dict(clock=parent.clock, sleep=parent.sleep, random_fn=parent.random_fn,
                       max_attempts=parent.max_attempts, limits=parent.limits,
                       diagnostics=parent.diagnostics)
    else:
        deadline = time.monotonic() + min(60, maximum_seconds)
        options = {}
    with provider_budget(provider, deadline, **options):
        return _run(provider, operation, lambda remaining: callable())


def fetch_strict_json(
    provider: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    timeout: float | None = None,
    max_bytes: int = 4 * 1024 * 1024,
    transport: Any = None,
    operation: str = "get",
    client: Any = None,
) -> Any:
    """Fetch bounded strict JSON via ``provider_request`` inside an active provider budget."""
    from .http_client import httpx_request, strip_url_query

    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive int, got {max_bytes!r}")
    req_timeout = 15.0 if timeout is None else require_finite_float(timeout, "timeout")
    assert req_timeout is not None
    if req_timeout <= 0.0:
        raise ValueError(f"timeout must be positive, got {timeout!r}")
    parent_dl = current_provider_deadline(provider)
    if parent_dl is None:
        scope: Any = provider_subbudget(
            provider,
            maximum_seconds=req_timeout,
            absolute_deadline=provider_clock_time(provider) + req_timeout,
        )
    elif timeout is not None:
        scope = provider_subbudget(provider, maximum_seconds=req_timeout, absolute_deadline=parent_dl)
    else:
        scope = nullcontext()
    safe_url = strip_url_query(url)
    req_transport = transport or (lambda u, **opts: httpx_request("GET", u, stream=True, client=client, **opts))
    captured: list[Any] = []
    json_invalid = [False]

    def _read_bounded(response: Any) -> None:
        captured.clear()
        json_invalid[0] = False
        body = read_bounded_response(response, provider=provider, max_bytes=max_bytes)
        try:
            parsed = loads_json_strict(body, max_bytes=max_bytes)
        except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
            json_invalid[0] = True
            raise SourceFetchError(
                strip_url_query(f"{provider} JSON invalid ({safe_url})"),
                reason_code="invalid_response",
            ) from None
        captured.append(parsed)

    try:
        with scope:
            resp = provider_request(
                provider,
                "GET",
                url,
                operation=operation,
                transport=req_transport,
                headers=dict(headers) if headers else None,
                params=dict(params) if params else None,
                timeout=req_timeout,
                response_validator=_read_bounded,
            )
            close = getattr(resp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    except SourceFetchError as exc:
        msg = f"{provider} JSON invalid ({safe_url})" if json_invalid[0] else f"{provider} request failed ({safe_url})"
        raise SourceFetchError(
            strip_url_query(msg),
            reason_code=exc.reason_code,
            http_status=exc.http_status,
            attempts=exc.attempts,
        ) from None
    if not captured:
        raise SourceFetchError(strip_url_query(f"{provider} JSON invalid ({safe_url})"), reason_code="invalid_response")
    return captured[0]
