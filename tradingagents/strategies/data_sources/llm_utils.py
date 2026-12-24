"""Shared Gemini 4 REST transport, response memoization, and request receipts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import threading
import time
from typing import Any

import httpx

from .fetch_errors import SourceFetchError
from .http_client import build_timeout, get_http_client
from .request_policy import read_bounded_response
from ..runtime_deadline import (
    ModelDeadlineExceeded,
    ModelTransportError,
    extract_error_metadata,
    model_backoff,
    model_timeout,
)

GEMINI_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DEFAULT_MAX_OUTPUT_TOKENS = 65535
GEMINI_THESIS_MODEL = "gemini-4-neon"
GEMINI_BOUNDED_MODEL = "gemini-4-hydrogen"
GEMINI4_XHIGH_MODELS = frozenset({"gemini-4-neon", "gemini-4-hydrogen"})
MAX_GEMINI_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_RECEIPT_VERSION = "research-model-request-v1"

_GEMINI_MODEL_RE = re.compile(r"^gemini-[A-Za-z0-9._-]+$")
_GEMINI_BASE_THINKING_LEVELS = frozenset({"low", "medium", "high"})
_GEMINI_XHIGH_THINKING_LEVELS = frozenset({"low", "medium", "high", "xhigh"})
_GEMINI_REFUSED_FINISH_REASONS = frozenset({
    "SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII",
})
_GEMINI_INCOMPLETE_FINISH_REASONS = frozenset({"MAX_TOKENS", "CONTINUATION"})


def is_gemini_model(model: str) -> bool:
    return isinstance(model, str) and model.startswith("gemini-")


def model_provider(model: str) -> str:
    """Fail-closed provider mapping: only Gemini models are supported."""
    if is_gemini_model(model) and _GEMINI_MODEL_RE.fullmatch(model) is not None:
        return "gemini"
    raise ValueError(f"Unsupported model provider for {model!r}")


def _supports_gemini_xhigh(model: str) -> bool:
    return model in GEMINI4_XHIGH_MODELS or model.startswith(("gemini-4-neon-", "gemini-4-hydrogen-"))


def _gemini_thinking_level(model: str, effort: Any) -> str:
    """Validate and normalize Gemini 4 thinkingConfig.thinkingLevel fail-closed."""
    if not isinstance(effort, str):
        raise ValueError(f"Invalid Gemini reasoning effort {effort!r}")
    level = effort.strip().lower()
    if not level or level in {"none", "minimal"}:
        raise ValueError(
            f"Unsupported Gemini thinkingLevel {effort!r}; thinking cannot be disabled on Gemini 4"
        )
    xhigh_supported = _supports_gemini_xhigh(model)
    if level == "max":
        if xhigh_supported:
            return "xhigh"
        raise ValueError(f"Unsupported Gemini thinkingLevel {effort!r} for model {model!r}")
    allowed = _GEMINI_XHIGH_THINKING_LEVELS if xhigh_supported else _GEMINI_BASE_THINKING_LEVELS
    if level not in allowed:
        raise ValueError(f"Unsupported Gemini thinkingLevel {effort!r} for model {model!r}")
    return level


def _gemini_http_error_code(status_code: int) -> str:
    if status_code == 400:
        return "invalid_request"
    if status_code in (401, 403):
        return "auth_denied"
    if status_code == 404:
        return "model_unavailable"
    if status_code == 429:
        return "rate_limit_exceeded"
    return "provider_error"


class GeminiTransportError(RuntimeError):
    """Sanitized Gemini transport/response failure carrying only fixed enum codes."""

    def __init__(self, code: str, *, status_code: int | None = None, response: Any = None) -> None:
        self.code = code
        self.status_code = status_code
        self.response = response
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class GeminiClient:
    """Leak-safe descriptor for Google AI Studio Gemini REST transport."""

    api_key: str
    base_url: str = GEMINI_DEFAULT_BASE_URL

    def __post_init__(self) -> None:
        if type(self.api_key) is not str or not self.api_key.strip():
            raise ValueError("Missing GEMINI_API_KEY or GOOGLE_API_KEY")
        if type(self.base_url) is not str or not self.base_url.strip():
            raise ValueError("Invalid GEMINI_BASE_URL")
        object.__setattr__(self, "api_key", self.api_key.strip())
        object.__setattr__(self, "base_url", self.base_url.strip().rstrip("/"))

    @classmethod
    def from_env(cls) -> GeminiClient:
        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )
        if not api_key:
            raise ValueError("Missing GEMINI_API_KEY or GOOGLE_API_KEY")
        base_url = os.environ.get("GEMINI_BASE_URL", "").strip() or GEMINI_DEFAULT_BASE_URL
        return cls(api_key=api_key, base_url=base_url)

    def __repr__(self) -> str:
        return "GeminiClient(<redacted>)"

    def close(self) -> None:
        """Shared transport pool is owned by http_client."""


class ResponseMemo:
    """Thread-safe per-invocation memo keyed by (model, effort, system, prompt)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str, str], tuple[str, dict[str, Any]]] = {}

    def get(self, key: tuple[str, str, str, str]) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            hit = self._entries.get(key)
            return (hit[0], dict(hit[1])) if hit is not None else None

    def put(self, key: tuple[str, str, str, str], text: str, provenance: dict[str, Any]) -> None:
        with self._lock:
            self._entries[key] = (text, dict(provenance))


_CURRENT_RESPONSE_MEMO: ContextVar[ResponseMemo | None] = ContextVar("response_memo", default=None)


@contextmanager
def response_memo_scope(memo: ResponseMemo | None = None):
    token = _CURRENT_RESPONSE_MEMO.set(memo if memo is not None else ResponseMemo())
    try:
        yield _CURRENT_RESPONSE_MEMO.get()
    finally:
        _CURRENT_RESPONSE_MEMO.reset(token)


def current_response_memo() -> ResponseMemo | None:
    return _CURRENT_RESPONSE_MEMO.get()


def _canonical_receipt(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def request_receipt(
    *, model: str, role: str, effort: str, max_tokens: int,
    temperature: float, system: str, prompt: str,
) -> dict[str, Any]:
    """Hash exact UTF-8 payloads and logical request fields without retaining prompt text."""
    try:
        if (
            any(type(v) is not str or not v for v in (model, role, effort))
            or type(system) is not str or type(prompt) is not str
            or type(max_tokens) is not int or max_tokens <= 0
            or type(temperature) not in (int, float) or not math.isfinite(temperature)
        ):
            raise ValueError()
        system_bytes, prompt_bytes = system.encode("utf-8"), prompt.encode("utf-8")
        fields = dict(model=model, role=role, effort=effort, max_tokens=max_tokens, temperature=temperature)
        return {
            "version": REQUEST_RECEIPT_VERSION,
            **fields,
            "system_sha256": hashlib.sha256(system_bytes).hexdigest(),
            "system_bytes": len(system_bytes),
            "prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
            "prompt_bytes": len(prompt_bytes),
            "request_sha256": hashlib.sha256(_canonical_receipt({**fields, "system": system, "prompt": prompt})).hexdigest(),
        }
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("invalid_research_model_request") from error


def _call_gemini_direct(
    client: GeminiClient,
    *,
    model: str,
    system: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
    effort: str,
    provenance: dict | None = None,
    timeout: float = 120.0,
    http_client: Any = None,
) -> str:
    """Call Google AI Studio :generateContent in-process over shared httpx.Client.

    Enforces thinkingConfig.thinkingLevel, maxOutputTokens >= 65535, monotonic
    wall-clock streaming deadline, thought-part filtering, and fail-closed checks.
    """
    _ = temperature  # Retained in logical request signature/receipts; omitted on Gemini 4 wire.
    if not is_gemini_model(model) or _GEMINI_MODEL_RE.fullmatch(model) is None:
        raise ValueError(f"Invalid Gemini model {model!r}")
    thinking_level = _gemini_thinking_level(model, effort)
    if type(max_tokens) is not int or max_tokens <= 0:
        raise ValueError("Invalid max_tokens")
    effective_max_tokens = max(GEMINI_DEFAULT_MAX_OUTPUT_TOKENS, max_tokens)

    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": effective_max_tokens,
            "thinkingConfig": {"thinkingLevel": thinking_level},
        },
    }
    if system:
        body["systemInstruction"] = {"role": "system", "parts": [{"text": system}]}

    url = f"{client.base_url}/models/{model}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": client.api_key}
    deadline = time.monotonic() + timeout

    if http_client is not None and not isinstance(http_client, httpx.Client):
        resp = http_client.post(url, headers=headers, json=body)
        if resp.status_code != 200:
            raise GeminiTransportError(_gemini_http_error_code(resp.status_code), status_code=resp.status_code, response=resp)
        try:
            data = resp.json()
        except ValueError:
            raise GeminiTransportError("stream_invalid", status_code=200, response=resp) from None
    else:
        session = http_client or get_http_client()
        resp = None
        try:
            request = session.build_request("POST", url, headers=headers, json=body, timeout=build_timeout(timeout))
            resp = session.send(request, stream=True)
            if resp.status_code != 200:
                raise GeminiTransportError(_gemini_http_error_code(resp.status_code), status_code=resp.status_code, response=resp)
            raw = read_bounded_response(resp, max_bytes=MAX_GEMINI_RESPONSE_BYTES, deadline=deadline)
        except SourceFetchError as exc:
            if exc.reason_code == "timeout":
                raise TimeoutError("model_deadline_exhausted") from None
            if exc.reason_code == "transport_error":
                raise httpx.ReadError(str(exc)) from None
            if exc.reason_code == "invalid_response":
                raise GeminiTransportError("response_too_large", status_code=200, response=resp) from None
            raise GeminiTransportError("provider_error", status_code=None, response=resp) from None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
        try:
            data = json.loads(raw)
        except ValueError:
            raise GeminiTransportError("stream_invalid", status_code=200, response=resp) from None

    if not isinstance(data, dict):
        raise GeminiTransportError("stream_invalid", status_code=200, response=resp)

    raw_version = data.get("modelVersion")
    model_version = raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
    pinned = model_version is not None and model_version != model
    raw_response_id = data.get("responseId")
    response_id = raw_response_id.strip() if isinstance(raw_response_id, str) and raw_response_id.strip() else None
    if provenance is not None:
        provenance.update(
            configured_model=model,
            returned_model=model_version or model,
            returned_revision=model_version if pinned else None,
            identity_status="pinned" if pinned else "unpinned",
            response_id=response_id,
            reasoning_effort=effort,
            billing_mode="api",
            effective_output_limit=effective_max_tokens,
        )

    prompt_feedback = data.get("promptFeedback")
    if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
        raise GeminiTransportError("response_refused", status_code=200, response=resp)

    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise GeminiTransportError("response_empty", status_code=200, response=resp)

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if finish_reason != "STOP":
        if finish_reason in _GEMINI_REFUSED_FINISH_REASONS:
            raise GeminiTransportError("response_refused", status_code=200, response=resp)
        if finish_reason in _GEMINI_INCOMPLETE_FINISH_REASONS:
            raise GeminiTransportError("stream_incomplete", status_code=200, response=resp)
        raise GeminiTransportError("provider_error", status_code=200, response=resp)

    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise GeminiTransportError("response_empty", status_code=200, response=resp)

    visible_parts = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("thought") is not True
        and isinstance(part.get("text"), str)
    ]
    text = "".join(visible_parts).strip()
    if not text:
        raise GeminiTransportError("response_empty", status_code=200, response=resp)
    return text


_RETRYABLE_GEMINI_STATUSES = frozenset({429, 500, 502, 503, 504, 529})


def call_analysis_model(
    client: Any,
    *,
    model: str,
    system: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
    effort: str,
    provenance: dict | None = None,
    response_observer=None,
    max_call_seconds: float | None = None,
    http_client: Any = None,
    max_retries: int = 5,
) -> str:
    """Call Gemini 4 in-process via shared httpx.Client under the active model deadline.

    Centralizes exponential backoff retry for transient 429/503/529 responses.
    """
    if max_call_seconds is not None:
        if type(max_call_seconds) not in (int, float) or max_call_seconds != 120:
            raise ValueError("invalid_model_call_cap")
    if type(max_retries) is not int or max_retries < 1:
        raise ValueError("max_retries must be a positive int")
    model_provider(model)
    _gemini_thinking_level(model, effort)
    if not isinstance(client, GeminiClient):
        raise ValueError(f"Model {model!r} requires GeminiClient, got {type(client).__name__!r}")

    for attempt in range(max_retries):
        timeout = model_timeout() if max_call_seconds is None else model_timeout(max_call_seconds)
        if provenance is not None:
            provenance.clear()
            provenance.update(
                configured_model=model,
                returned_model=None,
                returned_revision=None,
                identity_status="unpinned",
                response_id=None,
                reasoning_effort=effort,
                billing_mode="api",
            )
        try:
            text = _call_gemini_direct(
                client,
                model=model,
                system=system,
                prompt=prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                effort=effort,
                provenance=provenance,
                timeout=timeout,
                http_client=http_client,
            )
            if response_observer is not None:
                response_observer(text)
            model_timeout()
            return text
        except ModelDeadlineExceeded:
            raise
        except (TimeoutError, httpx.TimeoutException):
            model_timeout()
            if attempt + 1 < max_retries:
                model_backoff(2.0 * (2 ** attempt))
                continue
            raise ModelDeadlineExceeded("model_deadline_exhausted") from None
        except GeminiTransportError as exc:
            status = exc.status_code if isinstance(exc.status_code, int) else None
            if status in _RETRYABLE_GEMINI_STATUSES and attempt + 1 < max_retries:
                model_backoff(2.0 * (2 ** attempt))
                continue
            raise ModelTransportError(
                "provider_error", status, error_metadata=extract_error_metadata(exc)
            ) from None
        except httpx.TransportError:
            if attempt + 1 < max_retries:
                model_backoff(2.0 * (2 ** attempt))
                continue
            raise ModelTransportError(
                "provider_error", None, error_metadata={"error_code": "provider_error"}
            ) from None
        except httpx.HTTPError:
            raise ModelTransportError(
                "provider_error", None, error_metadata={"error_code": "provider_error"}
            ) from None
    raise ModelTransportError("provider_error", None, error_metadata={"error_code": "provider_error"})
