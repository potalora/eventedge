"""Shared single-instance data acquisition service with Tier-1/Tier-2 fault isolation.

Instantiated ONCE per daily run and shared across horizons and cohorts.
Tier-1 accounting sources (Alpaca SIP bars, corporate actions/benchmarks) are
strictly fail-closed and never handled here. Tier-2 research sources and
optional enrichments are guarded by a per-strategy circuit breaker backed by
``_io.SOURCE_TAXONOMY``: a failure in any Tier-2 source marks *only* the
affected strategy/enrichment ``unavailable`` for the session and never aborts
sibling strategies or invalidates clean Tier-1 accounting.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
import re
import time
from typing import Any

import pandas as pd

from tradingagents.strategies.config import ConfigValidationError, USASpendingConfig
from tradingagents.strategies.data_sources.fetch_errors import (
    SourceFetchError,
    source_fetch_error,
)
from tradingagents.strategies.data_sources.registry import (
    DataSourceRegistry,
    build_default_registry,
)
from tradingagents.strategies.data_sources.request_policy import (
    provider_budget,
    read_bounded_response,
)
from tradingagents.strategies.http_client import (
    build_timeout,
    get_http_client,
    strip_url_query,
)
from tradingagents.strategies.modules.earnings_call import earnings_priority_key
from tradingagents.strategies.modules.supply_chain import get_supply_chain_universe
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL
from tradingagents.strategies.orchestration._io import SOURCE_TAXONOMY
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    latest_completed_session,
    session_close,
)

logger = logging.getLogger(__name__)

# Derived from market/regime proxies plus the full weather_ag ticker universe
# (19 live tickers; single source of truth via AG_TICKERS_FULL).
YAHOO_RESEARCH_CORE_TICKERS: tuple[str, ...] = (
    "SPY",
    "SHY",
    "TLT",
) + tuple(AG_TICKERS_FULL.values())

# Canonical mapping from runtime data-source keys to _io.SOURCE_TAXONOMY names.
_SOURCE_TAXONOMY_ALIASES: dict[str, str] = {
    "yfinance": "yfinance_research",
    "yahoo": "yfinance_research",
    "yahoo_research": "yfinance_research",
    "finnhub": "finnhub",
    "usaspending": "usaspending",
    "noaa": "noaa",
    "usda": "usda",
    "drought_monitor": "drought_monitor",
    "cftc": "cftc",
    "fred": "fred",
    "openbb": "yfinance_profile",
    "enrichment": "yfinance_profile",
    "yfinance_profile": "yfinance_profile",
    "finra_short_interest": "finra_short_interest",
    "ken_french": "ken_french",
    "alpaca_sip": "alpaca_sip",
    "yfinance_actions_benchmarks": "yfinance_actions_benchmarks",
}

# Active strategy -> required Tier-2 strategy sources.
STRATEGY_REQUIRED_SOURCES: dict[str, tuple[str, ...]] = {
    "earnings_call": ("finnhub",),
    "supply_chain": ("finnhub",),
    "govt_contracts": ("usaspending",),
    "weather_ag": ("noaa", "usda", "drought_monitor", "yfinance"),
    "commodity_macro": ("cftc", "fred"),
}


def canonical_taxonomy_source(name: str) -> str:
    """Map an internal source key to its canonical ``SOURCE_TAXONOMY`` identifier."""
    normalized = str(name).strip().lower()
    return _SOURCE_TAXONOMY_ALIASES.get(normalized, normalized)


def source_tier(name: str) -> str:
    """Return ``tier1_accounting``, ``tier2_strategy``, or ``tier2_optional_enrichment``."""
    canonical = canonical_taxonomy_source(name)
    return SOURCE_TAXONOMY.tier_for(canonical)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _has_valid_numeric_eps_surprise(record: Mapping[str, Any]) -> bool:
    actual = _finite_float(record.get("epsActual"))
    estimate = _finite_float(record.get("epsEstimate"))
    return actual is not None and estimate is not None


def _eps_surprise_magnitude(record: Mapping[str, Any]) -> float:
    actual = _finite_float(record.get("epsActual"))
    estimate = _finite_float(record.get("epsEstimate"))
    if actual is None or estimate is None:
        return -1.0
    diff = abs(actual - estimate)
    denom = max(abs(estimate), 0.10)
    return diff / denom


def _fetch_timeout_s() -> float:
    raw = os.environ.get("AUTORESEARCH_FETCH_TIMEOUT_S", "900")
    try:
        value = float(raw)
        return value if math.isfinite(value) and value >= 0 else 900.0
    except ValueError:
        return 900.0


def _gather_with_timeout(
    tasks: dict[str, tuple[Any, tuple[Any, ...]]],
    timeout_s: float,
    error_factory: Any = None,
) -> dict[str, Any]:
    if not tasks:
        return {}
    if error_factory is None:
        error_factory = lambda _name, exc: {"error": str(exc)}
    results: dict[str, Any] = {}
    executor = ThreadPoolExecutor(max_workers=min(len(tasks), 8))
    futures = {
        executor.submit(fn, *args): name for name, (fn, args) in tasks.items()
    }
    try:
        done, not_done = wait(futures.keys(), timeout=max(0.0, timeout_s))
        for fut in done:
            name = futures[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                results[name] = error_factory(name, exc)
        for fut in not_done:
            name = futures[fut]
            fut.cancel()
            results[name] = error_factory(
                name, TimeoutError(f"source {name} exceeded fetch timeout ({timeout_s:.1f}s)")
            )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return {name: results[name] for name in tasks}


def _resolve_supply_chain_universe(ar_config: Mapping[str, Any]) -> list[str]:
    return list(get_supply_chain_universe(dict(ar_config) if ar_config else None))


def _extract_prices_by_ticker(
    prices_df: pd.DataFrame, tickers: Sequence[str]
) -> dict[str, pd.DataFrame]:
    """Extract per-ticker OHLCV DataFrames from a single- or MultiIndex yfinance frame."""
    prices: dict[str, pd.DataFrame] = {}
    if prices_df.empty:
        return prices
    if isinstance(prices_df.columns, pd.MultiIndex):
        for ticker in tickers:
            try:
                ticker_df = prices_df.xs(ticker, level=1, axis=1)
                if not ticker_df.empty:
                    prices[ticker] = ticker_df
            except (KeyError, ValueError):
                pass
    elif len(tickers) == 1:
        prices[tickers[0]] = prices_df
    return prices


def is_source_available(payload: Any) -> bool:
    """Return True when a Tier-2 source payload succeeded without error."""
    if not isinstance(payload, Mapping):
        return False
    if payload.get("error"):
        return False
    cov = payload.get("_coverage")
    if isinstance(cov, Mapping) and cov.get("status") in {"failed", "unavailable"}:
        return False
    return True


def _tier2_failure_rank(reason_code: str, http_status: int | None) -> tuple[int, int]:
    """Explicit severity rank for Tier-2 failure aggregation.

    Higher rank wins:
    invalid_response > 4xx http_error > 5xx http_error > timeout > transport_error > provider_error.
    """
    if reason_code == "invalid_response":
        return (6, http_status or 0)
    if reason_code == "http_error":
        if http_status is not None and 400 <= http_status < 500:
            return (5, http_status)
        if http_status is not None and 500 <= http_status < 600:
            return (4, http_status)
        return (4, http_status or 0)
    if reason_code == "timeout":
        return (3, http_status or 0)
    if reason_code == "transport_error":
        return (2, http_status or 0)
    if reason_code == "provider_error":
        return (1, http_status or 0)
    return (0, http_status or 0)


def _tier2_error_coverage(
    err: SourceFetchError | None = None,
    *,
    status: str = "unavailable",
    reason_code: str | None = None,
    http_status: int | None = None,
    attempts: int | None = None,
) -> dict[str, Any]:
    """Build a uniform Tier-2 ``_coverage`` error block."""
    return {
        "status": status,
        "reason_code": (
            reason_code
            if reason_code is not None
            else (err.reason_code if err is not None else "provider_error")
        ),
        "http_status": (
            http_status
            if http_status is not None
            else (err.http_status if err is not None else None)
        ),
        "attempts": (
            attempts
            if attempts is not None
            else (err.attempts if err is not None else 0)
        ),
    }


def _tier2_aggregated_coverage(
    failure_details: Sequence[tuple[str, int | None, int]],
    *,
    has_partial: bool,
) -> dict[str, Any]:
    """Select the highest-severity Tier-2 failure into a uniform ``_coverage`` dict."""
    reason_code, http_status, _ = max(
        failure_details,
        key=lambda item: _tier2_failure_rank(item[0], item[1]),
        default=("provider_error", None, 0),
    )
    return _tier2_error_coverage(
        status="partial" if has_partial else "unavailable",
        reason_code=reason_code,
        http_status=http_status,
        attempts=max((item[2] for item in failure_details), default=0),
    )


def _tier2_error_payload(
    err: SourceFetchError,
    *,
    partial_data: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    has_partial: bool | None = None,
) -> dict[str, Any]:
    """Build a uniform Tier-2 error payload carrying ``error`` and ``_coverage``."""
    merged: dict[str, Any] = {}
    if extra:
        merged.update(extra)
    if err.partial_data:
        merged.update(err.partial_data)
    if partial_data:
        merged.update(partial_data)
    partial_flag = bool(err.partial_data or partial_data) if has_partial is None else has_partial
    merged["error"] = str(err)
    merged["_coverage"] = _tier2_error_coverage(
        err,
        status="partial" if partial_flag else "unavailable",
    )
    return merged


def evaluate_strategy_circuit_breaker(
    data: Mapping[str, Any],
    strategies: Sequence[Any],
) -> dict[str, dict[str, Any]]:
    """Classify per-strategy availability strictly under Tier-2 fault isolation.

    Returns ``{strategy_name: {"available": bool, "status": "available"|"unavailable",
    "failed_sources": [...], "optional_enrichment_failures": [...]}}``.
    Failures in optional enrichments NEVER mark any strategy unavailable, and a
    failure in one strategy's Tier-2 source NEVER affects sibling strategies.
    """
    enrichment_failures: list[str] = []
    for name in SOURCE_TAXONOMY.optional_enrichment:
        if name in data and not is_source_available(data[name]):
            enrichment_failures.append(name)

    decisions: dict[str, dict[str, Any]] = {}
    for strategy in strategies:
        name = getattr(strategy, "name", str(strategy))
        declared = tuple(getattr(strategy, "data_sources", ()) or STRATEGY_REQUIRED_SOURCES.get(name, ()))
        failed_sources: list[str] = []
        for raw_source in declared:
            canonical = canonical_taxonomy_source(raw_source)
            if canonical in SOURCE_TAXONOMY.optional_enrichment:
                continue
            if canonical in SOURCE_TAXONOMY.accounting_sources:
                # Tier-1 sources are fail-closed elsewhere; never silenced here.
                continue
            payload = data.get(raw_source)
            if payload is None and canonical != raw_source:
                payload = data.get(canonical)
            if payload is not None and not is_source_available(payload):
                failed_sources.append(raw_source)
        available = not failed_sources
        decisions[name] = {
            "available": available,
            "status": "available" if available else "unavailable",
            "failed_sources": sorted(failed_sources),
            "optional_enrichment_failures": sorted(enrichment_failures),
        }
    return decisions


CANONICAL_TIER2_PROBE_SOURCES: tuple[str, ...] = (
    "cftc",
    "drought_monitor",
    "finnhub",
    "fred",
    "noaa",
    "usaspending",
    "usda",
    "yfinance",
)

_PROBE_SECRET_ENV_KEYS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "FINNHUB_API_KEY",
    "FRED_API_KEY",
    "USDA_NASS_API_KEY",
)


def _credential_status(config: Any, env: Mapping[str, str]) -> dict[str, bool]:
    from tradingagents.strategies.config import missing_gemini_credentials

    return {
        "gemini": not missing_gemini_credentials(config, environ=env),
        "alpaca": bool(str(env.get("ALPACA_API_KEY", "")).strip() and str(env.get("ALPACA_SECRET_KEY", "")).strip()),
        "finnhub": bool(str(env.get("FINNHUB_API_KEY", "")).strip()),
        "fred": bool(str(env.get("FRED_API_KEY", "")).strip()),
        "usda": bool(str(env.get("USDA_NASS_API_KEY", "")).strip()),
    }


def _sanitize_probe_error(text: Any, environ: Mapping[str, str] | None = None) -> str:
    """Strip query strings and redact any allowlisted secret values from probe errors."""
    env = os.environ if environ is None else environ
    cleaned = str(text or "")
    for key in _PROBE_SECRET_ENV_KEYS:
        secret = str(env.get(key, "") or "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = strip_url_query(cleaned)
    for key in _PROBE_SECRET_ENV_KEYS:
        secret = str(env.get(key, "") or "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def check_sources(
    config: Any,
    session: date | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Lightweight credential and Tier-2 source availability check (no DB backup, no Alpaca double-fetch)."""
    from tradingagents.strategies.config import GenerationConfig

    env = os.environ if environ is None else environ
    session_str = (
        session.isoformat()
        if isinstance(session, date)
        else (str(session) if session is not None else exchange_date().isoformat())
    )
    if isinstance(config, GenerationConfig):
        enabled = config.enabled_strategies
        registry_cfg: Any = config
    elif isinstance(config, Mapping):
        ar_cfg = dict(config.get("autoresearch", config))
        enabled = tuple(ar_cfg.get("enabled_strategies") or STRATEGY_REQUIRED_SOURCES.keys())
        registry_cfg = ar_cfg
    else:
        enabled = tuple(STRATEGY_REQUIRED_SOURCES.keys())
        registry_cfg = {}

    required_tier2: set[str] = {"yfinance", "fred"}
    for strat in enabled:
        required_tier2.update(STRATEGY_REQUIRED_SOURCES.get(str(strat), ()))

    credentials = _credential_status(config, env)
    registry = build_default_registry(registry_cfg)
    sources: dict[str, dict[str, Any]] = {}
    missing_required: list[str] = []
    if not credentials["gemini"]:
        missing_required.append("gemini_credentials")
    if not credentials["alpaca"]:
        missing_required.append("alpaca_credentials")

    for name in sorted(required_tier2):
        src = registry.get(name)
        available = bool(src is not None and src.is_available())
        sources[name] = {
            "available": available,
            "tier": source_tier(name),
            "requires_api_key": bool(getattr(src, "requires_api_key", False)) if src is not None else False,
        }
        if not available:
            missing_required.append(f"source:{name}")

    return {
        "ok": not missing_required,
        "session": session_str,
        "credentials": credentials,
        "sources": sources,
        "missing": missing_required,
    }


def _probe_gemini_models(
    config: Any,
    timeout_val: float,
    env: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Run tiny 1-word read-only generateContent checks for frozen profile Gemini models."""
    from tradingagents.strategies.config import GenerationConfig
    from tradingagents.strategies.llm_utils import (
        GEMINI_DEFAULT_BASE_URL,
        GeminiClient,
        GeminiTransportError,
        _GEMINI_MODEL_RE,
        _gemini_http_error_code,
        _gemini_thinking_level,
        is_gemini_model,
    )

    if isinstance(config, GenerationConfig):
        raw_models = (
            config.thesis_model,
            config.portfolio_committee_model,
            config.bounded_model,
        )
    elif isinstance(config, Mapping):
        ar = config.get("autoresearch", config)
        raw_models = (
            ar.get("thesis_model", "gemini-4-neon"),
            ar.get("portfolio_committee_model", "gemini-4-neon"),
            ar.get("bounded_model", "gemini-4-hydrogen"),
        )
    else:
        raw_models = ("gemini-4-neon", "gemini-4-hydrogen")
    models = list(dict.fromkeys(str(m).strip() for m in raw_models if m))

    api_key = (
        str(env.get("GEMINI_API_KEY", "") or "").strip()
        or str(env.get("GOOGLE_API_KEY", "") or "").strip()
    )
    base_url = (
        str(env.get("GEMINI_BASE_URL", "") or "").strip() or GEMINI_DEFAULT_BASE_URL
    ).rstrip("/")
    if not api_key:
        return {
            model: {
                "ok": False,
                "status": "unavailable",
                "reason_code": "missing_credentials",
                "error": "Missing GEMINI_API_KEY or GOOGLE_API_KEY",
                "elapsed_s": 0.0,
            }
            for model in models
        }

    client = GeminiClient(api_key=api_key, base_url=base_url)

    def _probe_one(model: str) -> dict[str, Any]:
        t0 = time.monotonic()
        resp = None
        try:
            if not is_gemini_model(model) or _GEMINI_MODEL_RE.fullmatch(model) is None:
                raise ValueError(f"Invalid Gemini model {model!r}")
            thinking_level = _gemini_thinking_level(model, "low")
            url = f"{client.base_url}/models/{model}:generateContent"
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": client.api_key,
            }
            body = {
                "contents": [{"role": "user", "parts": [{"text": "Reply with one word: OK"}]}],
                "generationConfig": {
                    "maxOutputTokens": 256,
                    "thinkingConfig": {"thinkingLevel": thinking_level},
                },
            }
            deadline = time.monotonic() + timeout_val
            session = get_http_client()
            request = session.build_request(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=build_timeout(timeout_val),
            )
            resp = session.send(request, stream=True)
            if resp.status_code != 200:
                code = _gemini_http_error_code(resp.status_code)
                return {
                    "ok": False,
                    "status": "unavailable",
                    "reason_code": code,
                    "http_status": resp.status_code,
                    "error": _sanitize_probe_error(f"Gemini HTTP {resp.status_code} ({code})", env),
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            raw = read_bounded_response(resp, max_bytes=1024 * 1024, deadline=deadline)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise GeminiTransportError("stream_invalid", status_code=200)
            prompt_feedback = data.get("promptFeedback")
            if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason"):
                return {
                    "ok": False,
                    "status": "unavailable",
                    "reason_code": "response_refused",
                    "error": "Gemini prompt blocked",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
                return {
                    "ok": False,
                    "status": "unavailable",
                    "reason_code": "response_empty",
                    "error": "Gemini returned no candidates",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            candidate = candidates[0]
            finish_reason = candidate.get("finishReason")
            if finish_reason != "STOP":
                return {
                    "ok": False,
                    "status": "unavailable",
                    "reason_code": "non_stop_finish_reason",
                    "finish_reason": str(finish_reason) if finish_reason is not None else None,
                    "error": f"Gemini finishReason={finish_reason!r} != 'STOP'",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            content = candidate.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            visible_parts = [
                part["text"]
                for part in (parts if isinstance(parts, list) else [])
                if isinstance(part, dict)
                and part.get("thought") is not True
                and isinstance(part.get("text"), str)
            ]
            if not "".join(visible_parts).strip():
                return {
                    "ok": False,
                    "status": "unavailable",
                    "reason_code": "response_empty",
                    "finish_reason": "STOP",
                    "error": "Gemini returned empty text",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            return {
                "ok": True,
                "status": "ok",
                "finish_reason": "STOP",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
        except GeminiTransportError as exc:
            out: dict[str, Any] = {
                "ok": False,
                "status": "unavailable",
                "reason_code": exc.code,
                "error": _sanitize_probe_error(exc, env),
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
            if exc.status_code is not None:
                out["http_status"] = exc.status_code
            return out
        except Exception as exc:
            safe = source_fetch_error("Gemini probe failed", exc)
            out = {
                "ok": False,
                "status": "unavailable",
                "reason_code": safe.reason_code,
                "error": _sanitize_probe_error(safe, env),
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
            if safe.http_status is not None:
                out["http_status"] = safe.http_status
            return out
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    return {model: _probe_one(model) for model in models}


def probe_live_sources(
    config: Any,
    session: date | str | None = None,
    *,
    include_gemini: bool = False,
    timeout_s: float = 20.0,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Execute read-only, bounded-timeout live source-drift probes (zero DB writes, zero secret leaks)."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0.0
    ):
        raise ValueError("timeout_s must be a finite number > 0")
    timeout_val = float(timeout_s)
    started = time.monotonic()
    env = os.environ if environ is None else environ

    now_utc = datetime.now(timezone.utc)
    today_et = exchange_date(now_utc)
    if session is None:
        tier2_end = today_et
        alpaca_session = latest_completed_session(now_utc - timedelta(minutes=15))
    else:
        parsed_session = (
            session
            if isinstance(session, date) and not isinstance(session, datetime)
            else date.fromisoformat(str(session).strip())
        )
        tier2_end = parsed_session
        if (
            is_session(parsed_session)
            and session_close(parsed_session) + timedelta(minutes=15) <= now_utc
        ):
            alpaca_session = parsed_session
        else:
            alpaca_session = latest_completed_session(now_utc - timedelta(minutes=15))

    session_str = tier2_end.isoformat()
    vintage_str = today_et.isoformat()
    credentials = _credential_status(config, env)

    def _probe_alpaca_sip() -> dict[str, Any]:
        t0 = time.monotonic()
        if not credentials["alpaca"]:
            return {
                "ok": False,
                "status": "unavailable",
                "symbol": "SPY",
                "session": alpaca_session.isoformat(),
                "reason_code": "missing_credentials",
                "error": "Missing ALPACA_API_KEY or ALPACA_SECRET_KEY",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
        try:
            from tradingagents.strategies.execution.alpaca_daily_bar import (
                AlpacaHistoricalSIPSource,
            )

            source = AlpacaHistoricalSIPSource()
            with provider_budget("alpaca", time.monotonic() + timeout_val, max_attempts=2):
                res = source.fetch_daily_bar("SPY", alpaca_session)
            elapsed = round(time.monotonic() - t0, 3)
            if res.failure is None and res.bar is not None:
                return {
                    "ok": True,
                    "status": "ok",
                    "symbol": "SPY",
                    "session": alpaca_session.isoformat(),
                    "close": str(res.bar.close),
                    "elapsed_s": elapsed,
                }
            reason = res.reason_code or (
                res.failure.value if res.failure is not None else "provider_error"
            )
            out: dict[str, Any] = {
                "ok": False,
                "status": "unavailable",
                "symbol": "SPY",
                "session": alpaca_session.isoformat(),
                "reason_code": reason,
                "error": _sanitize_probe_error(f"Alpaca SIP SPY bar probe failed ({reason})", env),
                "elapsed_s": elapsed,
            }
            if res.http_status is not None:
                out["http_status"] = res.http_status
            return out
        except Exception as exc:
            safe = source_fetch_error("Alpaca SIP probe failed", exc)
            out = {
                "ok": False,
                "status": "unavailable",
                "symbol": "SPY",
                "session": alpaca_session.isoformat(),
                "reason_code": safe.reason_code,
                "error": _sanitize_probe_error(safe, env),
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
            if safe.http_status is not None:
                out["http_status"] = safe.http_status
            return out

    svc = DataAcquisitionService(config)

    def _tier2_fail(
        reason_code: str,
        error_msg: Any,
        *,
        http_status: int | None = None,
        elapsed_s: float,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ok": False,
            "status": "unavailable",
            "reason_code": reason_code,
            "error": _sanitize_probe_error(error_msg, env),
            "elapsed_s": elapsed_s,
        }
        if http_status is not None:
            entry["http_status"] = http_status
        return entry

    def _classify_tier2_dict(payload: Any, elapsed_s: float) -> dict[str, Any]:
        if not isinstance(payload, Mapping) or not payload:
            return _tier2_fail(
                "invalid_response",
                "empty or invalid source payload",
                elapsed_s=elapsed_s,
            )
        if payload.get("off_season_skipped") is True and not payload.get("error"):
            cov = payload.get("_coverage") if isinstance(payload.get("_coverage"), Mapping) else {}
            out: dict[str, Any] = {
                "ok": True,
                "status": "off_season_skipped",
                "elapsed_s": elapsed_s,
            }
            if cov.get("reason"):
                out["reason"] = str(cov["reason"])
            return out
        if not is_source_available(payload):
            cov = payload.get("_coverage") if isinstance(payload.get("_coverage"), Mapping) else {}
            reason = str(cov.get("reason_code") or "provider_error")
            http_status = cov.get("http_status") if isinstance(cov.get("http_status"), int) else None
            err_msg = payload.get("error") or f"source unavailable ({reason})"
            if isinstance(err_msg, str):
                if http_status is None:
                    m_status = re.search(r"http_status=(\d{3})", err_msg)
                    if m_status is not None:
                        code_num = int(m_status.group(1))
                        if 100 <= code_num <= 599:
                            http_status = code_num
                if reason == "provider_error":
                    m_reason = re.search(
                        r"\[(timeout|transport_error|http_error|invalid_response|provider_maintenance|batch_failure)(?:;|\])",
                        err_msg,
                    )
                    if m_reason is not None:
                        reason = m_reason.group(1)
            return _tier2_fail(reason, err_msg, http_status=http_status, elapsed_s=elapsed_s)
        return {"ok": True, "status": "ok", "elapsed_s": elapsed_s}

    def _probe_tier2_source(name: str) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            src = svc.registry.get(name)
            if src is None:
                return _tier2_fail(
                    "unavailable",
                    f"{name} source not registered",
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            if name in ("finnhub", "fred", "usda") and not credentials[name]:
                return _tier2_fail(
                    "missing_credentials",
                    f"Missing credentials for {name}",
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            if not src.is_available():
                reason = "missing_credentials" if getattr(src, "requires_api_key", False) else "unavailable"
                return _tier2_fail(
                    reason,
                    f"{name} source unavailable",
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
            deadline = time.monotonic() + timeout_val
            with provider_budget(name, deadline, max_attempts=2):
                if name == "cftc":
                    payload = svc.fetch_cftc_data(session_str, vintage_as_of=vintage_str)
                    return _classify_tier2_dict(payload, round(time.monotonic() - t0, 3))
                if name == "fred":
                    fred_start = (tier2_end - timedelta(days=30)).isoformat()
                    payload = svc.fetch_fred_data(fred_start, session_str)
                    return _classify_tier2_dict(payload, round(time.monotonic() - t0, 3))
                if name == "drought_monitor":
                    payload = svc.fetch_drought_data(session_str, vintage_as_of=vintage_str)
                    return _classify_tier2_dict(payload, round(time.monotonic() - t0, 3))
                if name == "noaa":
                    payload = svc.fetch_noaa_data(session_str, vintage_as_of=vintage_str)
                    return _classify_tier2_dict(payload, round(time.monotonic() - t0, 3))
                if name == "usda":
                    payload = svc.fetch_usda_data(session_str, vintage_as_of=vintage_str)
                    return _classify_tier2_dict(payload, round(time.monotonic() - t0, 3))
                if name == "usaspending":
                    raw_usa = getattr(config, "usaspending", None)
                    min_amt = float(getattr(raw_usa, "min_fetch_amount", None) or 50_000_000.0)
                    contracts = src.get_recent_large_contracts(
                        min_amount=min_amt,
                        days_back=7,
                        as_of=session_str,
                        max_pages=1,
                        max_detail_lookups=0,
                        budget_seconds=timeout_val,
                    )
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(contracts, list):
                        return _tier2_fail(
                            "invalid_response",
                            "invalid USASpending contracts response",
                            elapsed_s=elapsed,
                        )
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                if name == "finnhub":
                    date_from = (tier2_end - timedelta(days=7)).isoformat()
                    earnings = src.fetch_recent_earnings(
                        date_from, session_str, deadline=deadline
                    )
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(earnings, list):
                        return _tier2_fail(
                            "invalid_response",
                            "invalid Finnhub earnings response",
                            elapsed_s=elapsed,
                        )
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                if name == "yfinance":
                    yf_start = (tier2_end - timedelta(days=14)).isoformat()
                    df = src.fetch_prices(["SPY"], yf_start, session_str)
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(df, pd.DataFrame) or df.empty:
                        return _tier2_fail(
                            "invalid_response",
                            "empty yfinance price frame",
                            elapsed_s=elapsed,
                        )
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                return _tier2_fail(
                    "provider_error",
                    f"unsupported Tier-2 probe source {name}",
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
        except Exception as exc:
            safe = source_fetch_error(f"{name} probe failed", exc)
            return _tier2_fail(
                safe.reason_code,
                safe,
                http_status=safe.http_status,
                elapsed_s=round(time.monotonic() - t0, 3),
            )

    def _tier2_gather_error(name: str, exc: Exception) -> dict[str, Any]:
        safe = source_fetch_error(f"{name} probe failed", exc)
        return _tier2_fail(
            safe.reason_code,
            safe,
            http_status=safe.http_status,
            elapsed_s=round(timeout_val, 3),
        )

    tier1: dict[str, dict[str, Any]] = {"alpaca_sip": _probe_alpaca_sip()}
    tier2_tasks = {
        name: (_probe_tier2_source, (name,))
        for name in CANONICAL_TIER2_PROBE_SOURCES
    }
    tier2 = _gather_with_timeout(tier2_tasks, timeout_val, _tier2_gather_error)
    gemini_results = (
        _probe_gemini_models(config, timeout_val, env) if include_gemini else None
    )

    failed: list[str] = []
    for name, entry in sorted(tier1.items()):
        if not entry.get("ok"):
            failed.append(f"tier1:{name}")
    for name, entry in sorted(tier2.items()):
        if not entry.get("ok"):
            failed.append(f"tier2:{name}")
    if gemini_results is not None:
        for model, entry in sorted(gemini_results.items()):
            if not entry.get("ok"):
                failed.append(f"gemini:{model}")

    result: dict[str, Any] = {
        "ok": not failed,
        "session": session_str,
        "probe_live": True,
        "credentials": credentials,
        "tier1": tier1,
        "tier2": {name: tier2[name] for name in sorted(tier2)},
        "failed": failed,
        "elapsed_s": round(time.monotonic() - started, 3),
    }
    if gemini_results is not None:
        result["gemini"] = gemini_results
    return result


class DataAcquisitionService:
    """Single-instance Tier-2 research data acquisition service."""

    def __init__(
        self,
        config: Any = None,
        *,
        registry: DataSourceRegistry | None = None,
    ) -> None:
        self.config = config
        if isinstance(config, Mapping):
            self.ar_config: dict[str, Any] = dict(config.get("autoresearch", config))
            registry_cfg: Any = self.ar_config
        elif config is not None and hasattr(config, "to_dict"):
            self.ar_config = config.to_dict()
            registry_cfg = config
        else:
            self.ar_config = {}
            registry_cfg = {}
        self.registry: DataSourceRegistry = registry or build_default_registry(registry_cfg)
        self.price_cache: dict[str, pd.DataFrame] = {}
        self.last_source_status: dict[str, dict[str, Any]] = {}

    def fetch_all_data(
        self,
        start_date: str,
        end_date: str,
        *,
        needed_sources: set[str] | None = None,
        acquisition_deadline: float | None = None,
        acquisition_purpose: str = "decision",
        fetcher_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch all Tier-2 research data once per session with circuit-breaker isolation."""
        acquisition_start = time.monotonic()
        acquisition_cutoff = datetime.now(timezone.utc)
        if acquisition_purpose not in {"decision", "screen_diagnostic"}:
            raise ValueError("invalid source acquisition purpose")
        vintage = exchange_date(acquisition_cutoff).isoformat() if acquisition_purpose == "screen_diagnostic" else end_date

        fetch_timeout_s = max(0.0, _fetch_timeout_s())
        if acquisition_deadline is not None:
            if (
                isinstance(acquisition_deadline, bool)
                or not isinstance(acquisition_deadline, (int, float))
                or not math.isfinite(acquisition_deadline)
            ):
                raise ValueError("invalid source acquisition deadline")
        effective_deadline = min(
            acquisition_start + fetch_timeout_s,
            acquisition_deadline if acquisition_deadline is not None else float("inf"),
        )

        overrides = dict(fetcher_overrides or {})
        available = set(self.registry.available_sources())
        requested = set(needed_sources or {"yfinance", "fred", "finnhub", "usaspending", "noaa", "usda", "drought_monitor", "cftc"})
        for req_name in requested:
            if canonical_taxonomy_source(req_name) in SOURCE_TAXONOMY.accounting_sources:
                raise ValueError(
                    f"Tier-1 accounting source {req_name!r} cannot be acquired via Tier-2 service"
                )
        requested.update({"yfinance", "fred"})

        def _fn(name: str, default_fn: Any) -> Any:
            return overrides.get(name, default_fn)

        def _acquire(name: str, fetcher: Any, args: tuple[Any, ...]) -> dict[str, Any]:
            canonical = canonical_taxonomy_source(name)
            if canonical in SOURCE_TAXONOMY.accounting_sources:
                raise ValueError(f"Tier-1 accounting source {name!r} cannot be acquired via Tier-2 service")
            if time.monotonic() >= effective_deadline:
                return {
                    "error": "source acquisition deadline exhausted",
                    "_coverage": {"status": "failed", "reason_code": "deadline_exhausted"},
                }
            diagnostics: list[dict[str, Any]] = []
            try:
                with provider_budget(name, deadline=effective_deadline, diagnostics=diagnostics):
                    payload = fetcher(*args)
                    if not isinstance(payload, dict):
                        payload = {"data": payload}
                    if diagnostics:
                        payload["_request_diagnostics"] = list(diagnostics)
                    return payload
            except Exception as exc:
                safe = source_fetch_error(f"{name} acquisition failed", exc)
                logger.warning("Tier-2 source %s unavailable: %s", name, safe)
                return _tier2_error_payload(
                    safe,
                    extra={"_request_diagnostics": list(diagnostics)} if diagnostics else None,
                    has_partial=False,
                )

        data: dict[str, Any] = {}
        # Sequential yfinance batch first (shared regime + weather_ag core prices)
        if "yfinance" in requested and ("yfinance" in available or "yfinance" in overrides):
            data["yfinance"] = _acquire(
                "yfinance", _fn("yfinance", self.fetch_yfinance_data), (start_date, end_date)
            )
            if isinstance(data["yfinance"], dict):
                self.price_cache.update(data["yfinance"].get("prices", {}))

        # Parallel Tier-2 strategy API sources
        api_tasks: dict[str, tuple[Any, tuple[Any, ...]]] = {}
        if "finnhub" in requested and ("finnhub" in available or "finnhub" in overrides):
            api_tasks["finnhub"] = (
                _acquire,
                ("finnhub", _fn("finnhub", self.fetch_finnhub_data), (end_date,)),
            )
        if "fred" in requested and ("fred" in available or "fred" in overrides):
            api_tasks["fred"] = (
                _acquire,
                ("fred", _fn("fred", self.fetch_fred_data), (start_date, end_date)),
            )
        if "usaspending" in requested and ("usaspending" in available or "usaspending" in overrides):
            api_tasks["usaspending"] = (
                _acquire,
                ("usaspending", _fn("usaspending", self.fetch_usaspending_data), (end_date,)),
            )
        if "noaa" in requested and ("noaa" in available or "noaa" in overrides):
            noaa_args = (end_date, vintage) if vintage is not None else (end_date,)
            api_tasks["noaa"] = (
                _acquire,
                ("noaa", _fn("noaa", self.fetch_noaa_data), noaa_args),
            )
        if "usda" in requested and ("usda" in available or "usda" in overrides):
            usda_args = (end_date, vintage) if vintage is not None else (end_date,)
            api_tasks["usda"] = (
                _acquire,
                ("usda", _fn("usda", self.fetch_usda_data), usda_args),
            )
        if "drought_monitor" in requested and ("drought_monitor" in available or "drought_monitor" in overrides):
            drought_args = (end_date, vintage) if vintage is not None else (end_date,)
            api_tasks["drought_monitor"] = (
                _acquire,
                ("drought_monitor", _fn("drought_monitor", self.fetch_drought_data), drought_args),
            )
        if "cftc" in requested and ("cftc" in available or "cftc" in overrides):
            cftc_args = (end_date, vintage) if vintage is not None else (end_date,)
            api_tasks["cftc"] = (
                _acquire,
                ("cftc", _fn("cftc", self.fetch_cftc_data), cftc_args),
            )

        remaining = max(0.0, effective_deadline - time.monotonic())
        if api_tasks:
            def _err(name: str, exc: Exception) -> dict[str, Any]:
                safe = source_fetch_error(f"{name} acquisition failed", exc)
                return _tier2_error_payload(safe, has_partial=False)

            fetched = _gather_with_timeout(api_tasks, remaining, _err)
            data.update(fetched)

        # Record Tier-2 circuit-breaker source health snapshot
        self.last_source_status = {}
        for src_name, payload in data.items():
            if src_name.startswith("_"):
                continue
            canonical = canonical_taxonomy_source(src_name)
            tier = (
                SOURCE_TAXONOMY.tier_for(canonical)
                if canonical in SOURCE_TAXONOMY.all_sources
                else "tier2_strategy"
            )
            ok = is_source_available(payload)
            self.last_source_status[src_name] = {
                "canonical_source": canonical,
                "tier": tier,
                "status": "available" if ok else "unavailable",
                "error": payload.get("error") if isinstance(payload, Mapping) else None,
            }
        data["_source_taxonomy_status"] = dict(self.last_source_status)
        return data

    def fetch_missing_prices(
        self, tickers: list[str], start_date: str, end_date: str, *, strict: bool = False
    ) -> dict[str, pd.DataFrame]:
        """Fetch missing research prices; candidate validation opts into explicit failures.

        Legacy research acquisition remains best-effort. Strict callers must classify
        source failures themselves rather than interpreting an empty cache as absence.
        """
        from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource

        missing = [t for t in tickers if t and t not in self.price_cache]
        if not missing:
            return {t: self.price_cache[t] for t in tickers if t in self.price_cache}
        source = self.registry.get("yfinance")
        if not isinstance(source, YFinanceSource):
            if strict:
                raise SourceFetchError("Yahoo research source unavailable")
            return {t: self.price_cache[t] for t in tickers if t in self.price_cache}
        try:
            prices_df = source.fetch_prices(missing, start_date, end_date)
            if strict and (not isinstance(prices_df, pd.DataFrame) or prices_df.empty):
                # An empty download can be a swallowed HTTP/provider failure;
                # do not manufacture per-symbol evidence from request cardinality.
                raise SourceFetchError("Yahoo research history unavailable", reason_code="invalid_response")
        except Exception as exc:
            if strict:
                raise
            logger.warning("Tier-2 missing-price fetch failed for %s: %s", missing, exc)
            return {t: self.price_cache[t] for t in tickers if t in self.price_cache}
        self.price_cache.update(_extract_prices_by_ticker(prices_df, missing))
        return {t: self.price_cache[t] for t in tickers if t in self.price_cache}

    def fetch_yfinance_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        """Fetch Yahoo research prices for the 19 live core tickers + VIX."""
        from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource

        source = self.registry.get("yfinance")
        if not isinstance(source, YFinanceSource):
            logger.warning("yfinance research source not available")
            return {}

        core_tickers = list(YAHOO_RESEARCH_CORE_TICKERS)
        core_ticker_set = set(core_tickers)
        result: dict[str, Any] = {}
        failures: list[str] = []
        failure_details: list[tuple[str, int | None, int]] = []

        prices_outage = False
        prices_failed_tickers: list[str] = []
        logger.info("Fetching Yahoo research prices for %d live core tickers", len(core_tickers))
        try:
            prices_df = source.fetch_prices(core_tickers, start_date, end_date)
        except Exception as exc:
            error = source_fetch_error("Yahoo research history failed", exc)
            failures.append(str(error))
            failure_details.append((error.reason_code, error.http_status, error.attempts))
            prices_df = error.partial_data.get("prices", pd.DataFrame())
            failed_ops = getattr(error, "failed_operations", None) or {}
            # SourceFetchError truncates failed_operations at 16 entries (islice(..., 16)).
            # With 19 core tickers, hitting the 16-entry cap means additional tickers may
            # also have failed, so fail closed as a full prices_outage.
            if (
                error.reason_code == "invalid_response"
                and isinstance(failed_ops, Mapping)
                and 0 < len(failed_ops) < 16
                and set(failed_ops) < core_ticker_set
                and all(reason == "invalid_response" for reason in failed_ops.values())
            ):
                prices_failed_tickers = sorted(str(tk) for tk in failed_ops)
            else:
                prices_outage = True

        prices = _extract_prices_by_ticker(prices_df, core_tickers)
        if not (set(prices) - set(prices_failed_tickers)):
            prices_outage = True

        result["prices"] = prices
        result["prices_outage"] = prices_outage
        if prices_failed_tickers:
            result["prices_failed_tickers"] = prices_failed_tickers
        self.price_cache.update(prices)

        try:
            vix_df = source.fetch_vix(start_date, end_date)
        except Exception as exc:
            error = source_fetch_error("Yahoo VIX history failed", exc)
            failures.append(str(error))
            failure_details.append((error.reason_code, error.http_status, error.attempts))
            vix_df = pd.DataFrame()
        if not vix_df.empty:
            result["vix"] = vix_df

        if failures:
            result["error"] = "; ".join(failures)
            result["_coverage"] = _tier2_aggregated_coverage(
                failure_details,
                has_partial=bool(prices or "vix" in result),
            )
        return result

    def fetch_finnhub_data(
        self,
        trading_date: str,
        max_workflow_budget_s: float | None = None,
    ) -> dict[str, Any]:
        """Fetch Finnhub earnings + supply-chain news/peers.

        Prioritizes earnings by EPS surprise magnitude and liquidity (never
        alphabetically) and retains valid numeric EPS surprises even when
        Finnhub returns 0 news articles.
        """
        source = self.registry.get("finnhub")
        if source is None:
            return {}

        settings = self.ar_config.get("finnhub_acquisition", {})
        if not isinstance(settings, Mapping):
            raise ValueError("finnhub_acquisition must be a mapping")
        earnings_news_budget = settings.get("earnings_news_budget", 10)
        earnings_article_budget = settings.get("earnings_article_budget", 5)
        if (
            type(earnings_news_budget) is not int
            or type(earnings_article_budget) is not int
            or earnings_news_budget < 0
            or earnings_article_budget < 0
        ):
            raise ValueError("Finnhub acquisition budgets must be nonnegative integers")

        result: dict[str, Any] = {}
        failures: list[str] = []
        failure_details: list[tuple[str, int | None, int]] = []

        def _acquire(operation: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                err = source_fetch_error("Finnhub acquisition incomplete", exc)
                failures.append(f"{operation}: {err}")
                failure_details.append((err.reason_code, err.http_status, err.attempts))
                if operation == "peers":
                    return err.partial_data
                return err.partial_data.get("earnings" if operation == "earnings" else "news", [])

        deadline = source.new_workflow_deadline(max_budget_s=max_workflow_budget_s)
        date_to = trading_date
        date_from = (
            datetime.strptime(trading_date, "%Y-%m-%d") - timedelta(days=7)
        ).strftime("%Y-%m-%d")

        # 1. Earnings calendar — rank by EPS surprise magnitude & liquidity (NOT alphabetical!)
        raw_earnings = _acquire(
            "earnings", source.fetch_recent_earnings, date_from, date_to, deadline=deadline
        )
        valid_earnings: list[dict[str, Any]] = []
        seen_keys: set[tuple[Any, ...]] = set()
        for rec in raw_earnings or []:
            if not isinstance(rec, Mapping):
                continue
            sym = str(rec.get("symbol", "")).strip().upper()
            edate = str(rec.get("date", "")).strip()
            if not sym or not edate:
                continue
            try:
                date.fromisoformat(edate)
            except ValueError:
                continue
            dedup_key = (sym, edate, rec.get("year"), rec.get("quarter"))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            valid_earnings.append(dict(rec, symbol=sym, date=edate))

        ranked_earnings = sorted(valid_earnings, key=earnings_priority_key)
        news_candidates = ranked_earnings[:earnings_news_budget]

        from tradingagents.strategies.orchestration.event_identity import (
            earnings_calendar_observed_at,
        )

        transcripts: list[dict[str, Any]] = []
        for idx, rec in enumerate(ranked_earnings):
            symbol = rec["symbol"]
            edate = rec["date"]
            hour = str(rec.get("hour") or "").strip().lower()
            cal_observed = earnings_calendar_observed_at(edate, hour).isoformat()
            selected_articles: list[dict[str, Any]] = []
            if idx < len(news_candidates):
                news = _acquire(
                    "earnings_news",
                    source.fetch_earnings_news,
                    symbol,
                    edate,
                    deadline=deadline,
                )
                valid_articles = [a for a in (news or []) if isinstance(a, Mapping)]
                valid_articles.sort(
                    key=lambda a: str(a.get("published_at") or a.get("datetime") or ""),
                    reverse=True,
                )
                selected_articles = valid_articles[:earnings_article_budget]

            if selected_articles:
                news_text = "\n".join(
                    f"[{a.get('source') or 'Unknown'}]: "
                    f"{a.get('headline') if isinstance(a.get('headline'), str) else ''} — "
                    f"{a.get('summary') if isinstance(a.get('summary'), str) else ''}"
                    for a in selected_articles
                )
                pub_times = [
                    str(a["published_at"]) for a in selected_articles if a.get("published_at")
                ]
                transcripts.append(
                    {
                        "symbol": symbol,
                        "date": edate,
                        "report_date": edate,
                        **({"hour": hour} if hour else {}),
                        "year": rec.get("year"),
                        "quarter": rec.get("quarter"),
                        "transcript_text": news_text,
                        "text_source": "earnings_news",
                        "eps_actual": rec.get("epsActual"),
                        "eps_estimate": rec.get("epsEstimate"),
                        "revenue_actual": rec.get("revenueActual"),
                        "revenue_estimate": rec.get("revenueEstimate"),
                        "eps_surprise_pct": round(_eps_surprise_magnitude(rec), 6)
                        if _has_valid_numeric_eps_surprise(rec)
                        else None,
                        **({"published_at": max(pub_times)} if pub_times else {"observed_at": cal_observed}),
                    }
                )
            elif _has_valid_numeric_eps_surprise(rec):
                # Never drop valid numeric EPS surprises when Finnhub news count is 0!
                transcripts.append(
                    {
                        "symbol": symbol,
                        "date": edate,
                        "report_date": edate,
                        **({"hour": hour} if hour else {}),
                        "year": rec.get("year"),
                        "quarter": rec.get("quarter"),
                        "transcript_text": "",
                        "text_source": "numeric_eps_surprise",
                        "eps_actual": rec.get("epsActual"),
                        "eps_estimate": rec.get("epsEstimate"),
                        "revenue_actual": rec.get("revenueActual"),
                        "revenue_estimate": rec.get("revenueEstimate"),
                        "eps_surprise_pct": round(_eps_surprise_magnitude(rec), 6),
                        "observed_at": cal_observed,
                    }
                )

        if transcripts:
            result["transcripts"] = transcripts

        # 2. Supply chain disruption news & peer relationships
        sc_symbols = _resolve_supply_chain_universe(self.ar_config)
        all_news: list[dict[str, Any]] = []
        for symbol in sc_symbols:
            news = _acquire(
                "company_news",
                source.fetch_company_news,
                symbol,
                date_from,
                date_to,
                deadline=deadline,
            )
            for article in news or []:
                if isinstance(article, Mapping):
                    all_news.append(dict(article, symbol=symbol))
        if all_news:
            result["disruption_news"] = all_news

        chains: dict[str, list[str]] = {}
        peer_batches = _acquire(
            "peers", source.fetch_supply_chains, sc_symbols, deadline=deadline
        )
        if isinstance(peer_batches, Mapping):
            for symbol, peers in peer_batches.items():
                chains[symbol] = [
                    p["ticker"] for p in (peers or []) if isinstance(p, Mapping) and p.get("ticker")
                ]
        if chains:
            result["supply_chains"] = chains

        if failures:
            result["error"] = "; ".join(failures)
            result["_coverage"] = _tier2_aggregated_coverage(
                failure_details,
                has_partial=any(
                    key in result for key in ("transcripts", "disruption_news", "supply_chains")
                ),
            )
        result["coverage"] = {
            "contract": "finnhub-acquisition-v2",
            "status": "partial" if failures else "complete",
            "request_window": {"from": date_from, "to": date_to},
            "supply_chain_query_universe": sc_symbols,
            "earnings_discovered": len(valid_earnings),
            "earnings_news_queried": len(news_candidates),
            "earnings_emitted": len(transcripts),
        }
        return result

    def fetch_fred_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        """Fetch FRED credit spreads and economic indicators."""
        from tradingagents.strategies.data_sources.fred_source import SERIES_MAP

        source = self.registry.get("fred")
        if source is None:
            return {}
        start_date = min(
            start_date, (pd.Timestamp(end_date) - pd.DateOffset(months=18)).date().isoformat()
        )
        result: dict[str, Any] = {}
        failures: list[str] = []
        failure_details: list[tuple[str, int | None, int]] = []

        for label, method_name in (
            ("credit spreads", "fetch_credit_spreads"),
            ("economic indicators", "fetch_economic_indicators"),
        ):
            try:
                series_map = getattr(source, method_name)(start_date, end_date)
                if isinstance(series_map, Mapping):
                    result.update(series_map)
            except SourceFetchError as exc:
                result.update(exc.partial_data)
                failures.append(str(exc))
                failure_details.append((exc.reason_code, exc.http_status, exc.attempts))
            except Exception as exc:
                logger.warning("FRED %s fetch failed: %s", label, exc)
                failures.append(f"FRED {label} [provider_error]")
                failure_details.append(("provider_error", None, 0))

        if failures:
            result["error"] = "; ".join(failures)
            result["_coverage"] = _tier2_aggregated_coverage(
                failure_details,
                has_partial=any(
                    key not in {"error", "vintage", "_coverage"}
                    for key in result
                ),
            )
        result["vintage"] = {
            "as_of": end_date,
            "realtime_start": end_date,
            "realtime_end": end_date,
        }
        for friendly_name, series_id in SERIES_MAP.items():
            if series_id in result:
                result[friendly_name] = result[series_id]
        return result

    def fetch_usaspending_data(self, trading_date: str) -> dict[str, Any]:
        """Fetch recent large federal contract awards."""
        source = self.registry.get("usaspending")
        if source is None:
            return {}
        payload: dict[str, Any] = {}
        try:
            raw_usa = getattr(self.config, "usaspending", None)
            if raw_usa is None and "usaspending" in self.ar_config:
                raw_usa = self.ar_config["usaspending"]
                if raw_usa is None:
                    raise ConfigValidationError("usaspending must be a mapping")
            if raw_usa is None:
                usa_cfg = USASpendingConfig()
            elif isinstance(raw_usa, USASpendingConfig):
                usa_cfg = raw_usa
            elif isinstance(raw_usa, Mapping):
                usa_cfg = USASpendingConfig.from_dict(raw_usa)
            else:
                raise ConfigValidationError("usaspending must be a mapping or USASpendingConfig")
            assert usa_cfg.min_fetch_amount is not None
            contracts = source.get_recent_large_contracts(
                min_amount=float(usa_cfg.min_fetch_amount),
                days_back=30,
                as_of=trading_date,
                max_pages=usa_cfg.max_pages,
            )
            result = {"contracts": list(contracts)}
            if hasattr(contracts, "coverage"):
                result["coverage"] = contracts.coverage
            payload = {
                "data": result,
                **({"coverage": contracts.coverage} if hasattr(contracts, "coverage") else {}),
            }
            if (
                hasattr(contracts, "coverage")
                and contracts.coverage.get("issuer_attribution", {}).get("lookup_failures", 0) > 0
            ):
                payload["error"] = "USASpending recipient identity lookup failed"
                payload["_coverage"] = _tier2_error_coverage(
                    status="partial" if result["contracts"] else "unavailable",
                    reason_code="provider_error",
                    http_status=None,
                    attempts=1,
                )
            return payload
        except Exception as exc:
            safe_error = source_fetch_error("USASpending contract fetch failed", exc)
            logger.warning("Tier-2 USASpending unavailable: %s", safe_error)
            return _tier2_error_payload(
                safe_error,
                extra=payload,
                has_partial=bool(payload or safe_error.partial_data),
            )

    def fetch_noaa_data(
        self, trading_date: str, vintage_as_of: str | None = None
    ) -> dict[str, Any]:
        """Fetch NOAA weather anomaly summary for Corn Belt ag regions."""
        source = self.registry.get("noaa")
        if source is None:
            return {}
        try:
            options = {"vintage_as_of": vintage_as_of} if vintage_as_of is not None else {}
            return source.fetch_ag_weather_summary(trading_date, lookback_days=30, **options)
        except Exception as exc:
            err = source_fetch_error("NOAA acquisition failed", exc)
            return _tier2_error_payload(err)

    def fetch_usda_data(
        self, trading_date: str, vintage_as_of: str | None = None
    ) -> dict[str, Any]:
        """Fetch USDA crop progress observations."""
        from tradingagents.strategies.data_sources import usda_source as usda_module

        source = self.registry.get("usda")
        if source is None:
            return {}
        scopes = {
            commodity: usda_module.condition_scope(commodity, trading_date)
            for commodity in ("CORN", "SOYBEANS", "WHEAT")
        }
        active_commodities = [
            commodity for commodity, scope in scopes.items() if scope["active_classes"]
        ]
        crop_progress: dict[str, Any] = {}
        failures: list[str] = []
        failure_details: list[tuple[str, int | None, int]] = []
        crop_coverage: dict[str, Any] = {}

        if not active_commodities:
            try:
                usda_module.require_current_vintage(
                    trading_date,
                    vintage_as_of,
                    today=usda_module.current_session_date(),
                )
                if callable(getattr(source, "is_available", None)) and not source.is_available():
                    raise SourceFetchError("USDA access missing", reason_code="provider_error")
            except Exception as exc:
                err = source_fetch_error("USDA crop acquisition incomplete", exc)
                return _tier2_error_payload(
                    err,
                    extra={
                        "crop_progress": {},
                        "coverage": {
                            "complete": False,
                            "crops": {
                                commodity: {**scope, "complete": False}
                                for commodity, scope in scopes.items()
                            },
                        },
                    },
                    has_partial=False,
                )

        for commodity, scope in scopes.items():
            year = scope["reporting_year"]
            if not scope["active_classes"]:
                crop_progress[commodity] = []
                crop_coverage[commodity] = {
                    **scope,
                    "complete": True,
                    "off_season_skipped": True,
                    "requested_reporting_year": year,
                }
                continue
            try:
                options = {"vintage_as_of": vintage_as_of} if vintage_as_of is not None else {}
                observations = source.fetch_crop_progress(
                    commodity, year, as_of=trading_date, **options
                )
                crop_progress[commodity] = list(observations)
                crop_coverage[commodity] = getattr(
                    observations,
                    "coverage",
                    {**scope, "complete": False, "reason": "missing_survey_coverage"},
                )
                if crop_coverage[commodity].get("complete") is not True:
                    failures.append(f"{commodity}: incomplete declared survey coverage")
                    failure_details.append(("invalid_response", None, 0))
            except Exception as exc:
                err = source_fetch_error("USDA crop acquisition incomplete", exc)
                crop_progress.update(err.partial_data.get("crop_progress", {}))
                crop_coverage[commodity] = err.partial_data.get(
                    "coverage", {**scope, "complete": False}
                )
                failures.append(f"{commodity}: {err}")
                failure_details.append((err.reason_code, err.http_status, err.attempts))
        acq_times = [
            str(row["available_at"])
            for weeks in crop_progress.values()
            for row in weeks
            if isinstance(row, Mapping) and row.get("available_at")
        ]
        result: dict[str, Any] = {
            "crop_progress": crop_progress,
            "coverage": {
                "complete": not failures
                and all(row.get("complete") is True for row in crop_coverage.values()),
                "crops": crop_coverage,
            },
        }
        if acq_times:
            acquired = max(acq_times)
            result.update(available_at=acquired, acquired_at=acquired)
        if not active_commodities and not failures:
            result["off_season_skipped"] = True
            result["_coverage"] = {
                "status": "ok",
                "reason": "outside_declared_comparison_season",
            }
        if failures:
            result["error"] = "; ".join(failures)
            result["_coverage"] = _tier2_aggregated_coverage(
                failure_details,
                has_partial=any(crop_progress.values()),
            )
        return result

    def fetch_drought_data(
        self, trading_date: str, vintage_as_of: str | None = None
    ) -> dict[str, Any]:
        """Fetch Drought Monitor severity and composite score."""
        source = self.registry.get("drought_monitor")
        if source is None:
            return {}
        try:
            options = {"vintage_as_of": vintage_as_of} if vintage_as_of is not None else {}
            severity = source.fetch_drought_severity(end=trading_date, **options)
            composite = source.fetch_composite_score(date=trading_date, **options)
            result: dict[str, Any] = {"composite_score": composite, "states": severity}
            acq_times = [
                str(row["available_at"])
                for row in severity.values()
                if isinstance(row, Mapping) and row.get("available_at")
            ]
            if acq_times:
                acquired = max(acq_times)
                result.update(available_at=acquired, acquired_at=acquired)
            return result
        except Exception as exc:
            err = source_fetch_error("Drought Monitor acquisition failed", exc)
            return _tier2_error_payload(err)

    def fetch_cftc_data(
        self, trading_date: str | None = None, vintage_as_of: str | None = None
    ) -> dict[str, Any]:
        """Fetch CFTC COT positioning data for commodity macro strategy."""
        source = self.registry.get("cftc")
        if source is None:
            return {}
        try:
            payload = source.fetch(
                {
                    "method": "cot_positioning",
                    "commodities": ["gold", "silver", "crude_oil", "nat_gas", "copper"],
                    "lookback_weeks": 52,
                    "as_of": trading_date,
                    **({"vintage_as_of": vintage_as_of} if vintage_as_of is not None else {}),
                }
            )
        except Exception as exc:
            err = source_fetch_error("CFTC COT acquisition failed", exc)
            return _tier2_error_payload(err)
        if isinstance(payload, dict) and payload.get("error") and "_coverage" not in payload:
            err_text = str(payload["error"])
            reason = (
                err_text
                if err_text in {"invalid_response", "http_error", "timeout", "transport_error", "provider_error"}
                else "provider_error"
            )
            payload = {
                **payload,
                "_coverage": _tier2_error_coverage(
                    status="partial"
                    if any(key not in {"error", "_coverage"} for key in payload)
                    else "unavailable",
                    reason_code=reason,
                    http_status=None,
                    attempts=1,
                ),
            }
        return payload
