"""Shared in-process httpx.Client transport with bounded streaming & secret hygiene."""
from __future__ import annotations

import atexit
import logging
import math
import re
import threading
import time
from typing import Any

import httpx

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError, source_fetch_error
from tradingagents.strategies.data_sources.request_policy import read_bounded_response

# Prevent httpx/httpcore INFO logs from emitting query-string credentials (e.g. FRED ?api_key=...).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_QUERY_RE = re.compile(r"\?[^\s'\"<>]*")
_CLIENT_LOCK = threading.Lock()
_CLIENT: httpx.Client | None = None


def strip_url_query(text: str) -> str:
    """Remove query strings from any error text so URL-embedded keys cannot leak."""
    return " ".join(_QUERY_RE.sub("?...", str(text)).split())[:200]


def build_timeout(timeout: float | int | tuple[float, float]) -> httpx.Timeout:
    """Build an httpx.Timeout from either total seconds or a (connect, read) tuple."""
    if isinstance(timeout, tuple):
        if len(timeout) != 2:
            raise ValueError("timeout tuple must have length 2")
        connect_s, read_s = float(timeout[0]), float(timeout[1])
        if not (math.isfinite(connect_s) and math.isfinite(read_s) and connect_s > 0 and read_s > 0):
            raise ValueError("timeout values must be positive finite numbers")
        return httpx.Timeout(timeout=connect_s + read_s, connect=connect_s, read=read_s, write=read_s, pool=connect_s)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive finite number or (connect, read) tuple")
    total_s = float(timeout)
    if not math.isfinite(total_s) or total_s <= 0:
        raise ValueError("timeout must be a positive finite number")
    short = min(10.0, total_s)
    return httpx.Timeout(timeout=total_s, connect=short, read=total_s, write=short, pool=short)


def _timeout_seconds(timeout: float | int | tuple[float, float]) -> float:
    return float(timeout[0]) + float(timeout[1]) if isinstance(timeout, tuple) else float(timeout)


def get_http_client() -> httpx.Client:
    """Return the process-wide pooled httpx.Client (no redirects, no proxy env)."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None or _CLIENT.is_closed:
            _CLIENT = httpx.Client(
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                follow_redirects=False,
                trust_env=False,
            )
        return _CLIENT


def close_http_client() -> None:
    """Close and reset the shared httpx.Client singleton."""
    global _CLIENT
    with _CLIENT_LOCK:
        client = _CLIENT
        _CLIENT = None
    if client is not None and not client.is_closed:
        try:
            client.close()
        except Exception:
            pass


atexit.register(close_http_client)


def stream_bounded_bytes(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | int | tuple[float, float] = 30.0,
    max_bytes: int = 16 * 1024 * 1024,
    deadline: float | None = None,
    provider: str | None = None,
    client: httpx.Client | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Stream a GET response with wall-clock deadline and decompressed byte cap."""
    httpx_timeout = build_timeout(timeout)
    effective_deadline = deadline if deadline is not None else time.monotonic() + _timeout_seconds(timeout)
    if time.monotonic() >= effective_deadline:
        raise SourceFetchError("HTTP acquisition deadline exhausted", reason_code="timeout")
    session = client or get_http_client()
    response: httpx.Response | None = None
    try:
        request = session.build_request("GET", url, params=params, headers=headers, timeout=httpx_timeout)
        response = session.send(request, stream=True)
        resp_headers = dict(response.headers)
        if not 200 <= response.status_code < 300:
            return response.status_code, resp_headers, b""
        body = read_bounded_response(response, provider=provider, max_bytes=max_bytes, deadline=effective_deadline)
        return response.status_code, resp_headers, body
    except SourceFetchError:
        raise
    except Exception as exc:
        raise source_fetch_error("HTTP request failed", exc) from None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


def http_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | int | tuple[float, float] = 30.0,
    max_bytes: int = 16 * 1024 * 1024,
    deadline: float | None = None,
    provider: str | None = None,
    client: httpx.Client | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a bounded GET returning (status_code, headers, body)."""
    return stream_bounded_bytes(
        url,
        params=params,
        headers=headers,
        timeout=timeout,
        max_bytes=max_bytes,
        deadline=deadline,
        provider=provider,
        client=client,
    )


def httpx_stream_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | int | tuple[float, float] = 30.0,
    stream: bool = False,
    allow_redirects: bool = False,
    client: httpx.Client | None = None,
) -> httpx.Response:
    """Thin transport adapter for provider_request() callers migrating from requests.get."""
    if allow_redirects:
        raise ValueError("redirects are disabled on shared httpx transport")
    session = client or get_http_client()
    request = session.build_request("GET", url, params=params, headers=headers, timeout=build_timeout(timeout))
    return session.send(request, stream=stream)
