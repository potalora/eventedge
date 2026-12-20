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

from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
import inspect
import logging
import math
import os
import time
from typing import Any

import pandas as pd

from tradingagents.strategies.config import ConfigValidationError, USASpendingConfig
from tradingagents.strategies.data_sources.fetch_errors import (
    SourceFetchError,
    source_fetch_error,
    source_number,
)
from tradingagents.strategies.data_sources.registry import (
    DataSourceRegistry,
    build_default_registry,
)
from tradingagents.strategies.data_sources.request_policy import provider_budget
from tradingagents.strategies.http_client import get_http_client, strip_url_query
from tradingagents.strategies.modules.earnings_call import (
    compute_eps_surprise_pct,
    earnings_priority_key,
)
from tradingagents.strategies.modules.supply_chain import get_supply_chain_universe
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL
from tradingagents.strategies.orchestration._io import SOURCE_TAXONOMY
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    latest_completed_session,
    previous_session,
    session_close,
)

logger = logging.getLogger(__name__)

# Market/regime proxies always required for _build_regime_model().
YAHOO_REGIME_CORE_TICKERS: tuple[str, ...] = ("SPY", "SHY", "TLT")

# Derived from market/regime proxies plus the full weather_ag ticker universe
# (19 live tickers; single source of truth via AG_TICKERS_FULL).
YAHOO_RESEARCH_CORE_TICKERS: tuple[str, ...] = (
    YAHOO_REGIME_CORE_TICKERS + tuple(AG_TICKERS_FULL.values())
)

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


def _accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _has_usable_close_history(frame: pd.DataFrame | None) -> bool:
    if not isinstance(frame, pd.DataFrame) or frame.empty or "Close" not in frame.columns:
        return False
    close = frame["Close"]
    if isinstance(close, pd.DataFrame):
        return False
    usable = close.map(lambda value: source_number(value, minimum=0) and value > 0)
    return bool(usable.any() and not (close.notna() & ~usable).any() and usable.iloc[-1])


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


def _extract_enabled_and_registry_cfg(config: Any) -> tuple[tuple[str, ...], Any]:
    from tradingagents.strategies.config import GenerationConfig

    if isinstance(config, GenerationConfig):
        return config.enabled_strategies, config
    if isinstance(config, Mapping):
        ar_cfg = dict(config.get("autoresearch", config))
        enabled = tuple(ar_cfg.get("enabled_strategies") or STRATEGY_REQUIRED_SOURCES.keys())
        return enabled, ar_cfg
    return tuple(STRATEGY_REQUIRED_SOURCES.keys()), {}


def _required_tier2_sources(enabled_strategies: Sequence[str]) -> tuple[str, ...]:
    required: set[str] = {"yfinance", "fred"}
    for strat in enabled_strategies:
        required.update(STRATEGY_REQUIRED_SOURCES.get(str(strat), ()))
    return tuple(sorted(required))


def _credential_status(config: Any, env: Mapping[str, str]) -> dict[str, bool]:
    from tradingagents.strategies.config import missing_gemini_credentials

    return {
        "gemini": not missing_gemini_credentials(config, environ=env),
        "alpaca": bool(str(env.get("ALPACA_API_KEY", "")).strip() and str(env.get("ALPACA_SECRET_KEY", "")).strip()),
        "finnhub": bool(str(env.get("FINNHUB_API_KEY", "")).strip()),
        "fred": bool(str(env.get("FRED_API_KEY", "")).strip()),
        "usda": bool(str(env.get("USDA_NASS_API_KEY", "")).strip()),
    }


def _sanitize_probe_error(text: Any) -> str:
    """Redact allowlisted secret values before stripping URL query strings and truncating."""
    from tradingagents.cli import SECRET_ENV_ALLOWLIST

    cleaned = str(text or "")
    for key in SECRET_ENV_ALLOWLIST:
        if key == "GEMINI_BASE_URL":
            continue
        secret = str(os.environ.get(key, "") or "").strip()
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return strip_url_query(cleaned)


def _probe_fail(
    reason_code: str,
    error_msg: Any,
    *,
    elapsed_s: float,
    http_status: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "ok": False,
        "status": "unavailable",
        "reason_code": reason_code,
        "error": _sanitize_probe_error(error_msg),
        "elapsed_s": elapsed_s,
    }
    if http_status is not None:
        entry["http_status"] = http_status
    if extra:
        entry.update(extra)
    return entry


def check_sources(
    config: Any,
    session: date | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Lightweight credential and Tier-2 source availability check (no DB backup, no Alpaca double-fetch)."""
    env = os.environ if environ is None else environ
    session_str = (
        session.isoformat()
        if isinstance(session, date)
        else (str(session) if session is not None else exchange_date().isoformat())
    )
    enabled, registry_cfg = _extract_enabled_and_registry_cfg(config)
    required_tier2 = _required_tier2_sources(enabled)

    credentials = _credential_status(config, env)
    registry = build_default_registry(registry_cfg)
    sources: dict[str, dict[str, Any]] = {}
    missing_required: list[str] = []
    if not credentials["gemini"]:
        missing_required.append("gemini_credentials")
    if not credentials["alpaca"]:
        missing_required.append("alpaca_credentials")

    for name in required_tier2:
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
    overall_deadline: float,
) -> dict[str, dict[str, Any]]:
    """Run tiny 1-word read-only generateContent checks via ``_call_gemini_direct``."""
    from tradingagents.strategies.config import GenerationConfig
    from tradingagents.strategies.llm_utils import (
        GEMINI_DEFAULT_BASE_URL,
        GEMINI_DEFAULT_MAX_OUTPUT_TOKENS,
        GeminiClient,
        GeminiTransportError,
        _call_gemini_direct,
    )

    if isinstance(config, GenerationConfig):
        raw_models = (config.thesis_model, config.portfolio_committee_model, config.bounded_model)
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
        os.environ.get("GEMINI_API_KEY", "").strip()
        or os.environ.get("GOOGLE_API_KEY", "").strip()
    )
    if not api_key:
        return {
            model: _probe_fail(
                "missing_credentials",
                "Missing GEMINI_API_KEY or GOOGLE_API_KEY",
                elapsed_s=0.0,
            )
            for model in models
        }

    base_url = (
        os.environ.get("GEMINI_BASE_URL", "").strip() or GEMINI_DEFAULT_BASE_URL
    ).rstrip("/")
    client = GeminiClient(api_key=api_key, base_url=base_url)

    def _probe_one(model: str) -> dict[str, Any]:
        t0 = time.monotonic()
        remaining = overall_deadline - t0
        if remaining <= 0.0:
            return _probe_fail("timeout", "probe deadline exhausted", elapsed_s=0.0)
        try:
            _call_gemini_direct(
                client,
                model=model,
                system="",
                prompt="Reply with one word: OK",
                max_tokens=GEMINI_DEFAULT_MAX_OUTPUT_TOKENS,
                temperature=0.0,
                effort="low",
                timeout=remaining,
                http_client=get_http_client(),
            )
            return {
                "ok": True,
                "status": "ok",
                "finish_reason": "STOP",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
        except GeminiTransportError as exc:
            return _probe_fail(
                exc.code,
                exc,
                http_status=exc.status_code,
                elapsed_s=round(time.monotonic() - t0, 3),
            )
        except Exception as exc:
            safe = source_fetch_error("Gemini probe failed", exc)
            return _probe_fail(
                safe.reason_code,
                safe,
                http_status=safe.http_status,
                elapsed_s=round(time.monotonic() - t0, 3),
            )

    return {model: _probe_one(model) for model in models}


def probe_live_sources(
    config: Any,
    session: date | str | None = None,
    *,
    include_gemini: bool = False,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Execute read-only, bounded-timeout live source-drift probes (zero DB writes, zero secret leaks)."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0.0
    ):
        raise ValueError("--timeout / timeout_s must be a finite number > 0")
    timeout_val = float(timeout_s)
    started = time.monotonic()
    overall_deadline = started + timeout_val

    def _remaining() -> float:
        return max(0.0, overall_deadline - time.monotonic())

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
    credentials = _credential_status(config, os.environ)
    enabled_strategies, _ = _extract_enabled_and_registry_cfg(config)
    tier2_sources = _required_tier2_sources(enabled_strategies)

    def _probe_alpaca_sip() -> dict[str, Any]:
        t0 = time.monotonic()
        alpaca_extra = {"symbol": "SPY", "session": alpaca_session.isoformat()}
        if not credentials["alpaca"]:
            return _probe_fail(
                "missing_credentials",
                "Missing ALPACA_API_KEY or ALPACA_SECRET_KEY",
                elapsed_s=round(time.monotonic() - t0, 3),
                extra=alpaca_extra,
            )
        if _remaining() <= 0.0:
            return _probe_fail("timeout", "probe deadline exhausted", elapsed_s=0.0, extra=alpaca_extra)
        try:
            from tradingagents.strategies.execution.alpaca_daily_bar import (
                AlpacaHistoricalSIPSource,
            )

            source = AlpacaHistoricalSIPSource()
            with provider_budget("alpaca", overall_deadline, max_attempts=2):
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
            return _probe_fail(
                reason,
                f"Alpaca SIP SPY bar probe failed ({reason})",
                http_status=res.http_status,
                elapsed_s=elapsed,
                extra=alpaca_extra,
            )
        except Exception as exc:
            safe = source_fetch_error("Alpaca SIP probe failed", exc)
            return _probe_fail(
                safe.reason_code,
                safe,
                http_status=safe.http_status,
                elapsed_s=round(time.monotonic() - t0, 3),
                extra=alpaca_extra,
            )

    def _probe_yfinance_actions_benchmarks() -> dict[str, Any]:
        t0 = time.monotonic()
        extra = {"symbol": "SPY", "session": alpaca_session.isoformat()}
        if _remaining() <= 0.0:
            return _probe_fail("timeout", "probe deadline exhausted", elapsed_s=0.0, extra=extra)
        try:
            from tradingagents.strategies.execution.price_source import (
                YahooActionsBenchmarksSource,
            )

            source = YahooActionsBenchmarksSource()
            closes = source.get_total_return_closes(["SPY"], alpaca_session, alpaca_session)
            elapsed = round(time.monotonic() - t0, 3)
            obs = closes.get(("SPY", alpaca_session))
            if obs is None:
                return _probe_fail(
                    "invalid_response",
                    f"missing adjusted close SPY/{alpaca_session}",
                    elapsed_s=elapsed,
                    extra=extra,
                )
            return {
                "ok": True,
                "status": "ok",
                "symbol": "SPY",
                "session": alpaca_session.isoformat(),
                "close": str(obs.close),
                "elapsed_s": elapsed,
            }
        except Exception as exc:
            safe = source_fetch_error("Yahoo actions/benchmarks probe failed", exc)
            return _probe_fail(
                safe.reason_code,
                safe,
                http_status=safe.http_status,
                elapsed_s=round(time.monotonic() - t0, 3),
                extra=extra,
            )

    svc = DataAcquisitionService(config)

    def _classify_tier2_dict(payload: Any, elapsed_s: float) -> dict[str, Any]:
        if not isinstance(payload, Mapping) or not payload:
            return _probe_fail("invalid_response", "empty or invalid source payload", elapsed_s=elapsed_s)
        cov = payload.get("_coverage") if isinstance(payload.get("_coverage"), Mapping) else {}
        if payload.get("off_season_skipped") is True and not payload.get("error"):
            out: dict[str, Any] = {
                "ok": True,
                "status": "off_season_skipped",
                "elapsed_s": elapsed_s,
            }
            if cov.get("reason"):
                out["reason"] = str(cov["reason"])
            return out
        if not is_source_available(payload):
            reason = str(cov.get("reason_code") or "provider_error")
            http_status = cov.get("http_status") if isinstance(cov.get("http_status"), int) else None
            err_msg = payload.get("error") or f"source unavailable ({reason})"
            return _probe_fail(reason, err_msg, http_status=http_status, elapsed_s=elapsed_s)
        return {"ok": True, "status": "ok", "elapsed_s": elapsed_s}

    def _probe_tier2_source(name: str) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            src = svc.registry.get(name)
            if src is None:
                return _probe_fail("unavailable", f"{name} source not registered", elapsed_s=round(time.monotonic() - t0, 3))
            if name in ("finnhub", "fred", "usda") and not credentials[name]:
                return _probe_fail("missing_credentials", f"Missing credentials for {name}", elapsed_s=round(time.monotonic() - t0, 3))
            if not src.is_available():
                reason = "missing_credentials" if getattr(src, "requires_api_key", False) else "unavailable"
                return _probe_fail(reason, f"{name} source unavailable", elapsed_s=round(time.monotonic() - t0, 3))
            rem = _remaining()
            if rem <= 0.0:
                return _probe_fail("timeout", "probe deadline exhausted", elapsed_s=0.0)

            dict_fetchers = {
                "cftc": lambda: svc.fetch_cftc_data(session_str, vintage_as_of=vintage_str),
                "fred": lambda: svc.fetch_fred_data((tier2_end - timedelta(days=30)).isoformat(), session_str),
                "drought_monitor": lambda: svc.fetch_drought_data(session_str, vintage_as_of=vintage_str),
                "noaa": lambda: svc.fetch_noaa_data(session_str, vintage_as_of=vintage_str),
                "usda": lambda: svc.fetch_usda_data(session_str, vintage_as_of=vintage_str),
            }
            with provider_budget(name, overall_deadline, max_attempts=2):
                if name in dict_fetchers:
                    return _classify_tier2_dict(dict_fetchers[name](), round(time.monotonic() - t0, 3))
                if name == "usaspending":
                    raw_usa = (
                        config.usaspending
                        if hasattr(config, "usaspending")
                        else (svc.ar_config.get("usaspending") if isinstance(svc.ar_config, Mapping) else None)
                    )
                    if isinstance(raw_usa, USASpendingConfig):
                        min_amt = float(raw_usa.min_fetch_amount or 50_000_000.0)
                    elif isinstance(raw_usa, Mapping):
                        min_amt = float(USASpendingConfig.from_dict(raw_usa).min_fetch_amount or 50_000_000.0)
                    else:
                        min_amt = 50_000_000.0
                    contracts = src.get_recent_large_contracts(
                        min_amount=min_amt,
                        days_back=7,
                        as_of=session_str,
                        max_pages=1,
                        max_detail_lookups=0,
                        budget_seconds=max(0.05, _remaining()),
                    )
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(contracts, list):
                        return _probe_fail("invalid_response", "invalid USASpending contracts response", elapsed_s=elapsed)
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                if name == "finnhub":
                    date_from = (tier2_end - timedelta(days=7)).isoformat()
                    earnings = src.fetch_recent_earnings(date_from, session_str, deadline=overall_deadline)
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(earnings, list):
                        return _probe_fail("invalid_response", "invalid Finnhub earnings response", elapsed_s=elapsed)
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                if name == "yfinance":
                    yf_start = (tier2_end - timedelta(days=14)).isoformat()
                    yf_end = (tier2_end + timedelta(days=1)).isoformat()
                    df = src.fetch_prices(["SPY"], yf_start, yf_end)
                    elapsed = round(time.monotonic() - t0, 3)
                    if not isinstance(df, pd.DataFrame) or df.empty:
                        return _probe_fail("invalid_response", "empty yfinance price frame", elapsed_s=elapsed)
                    return {"ok": True, "status": "ok", "elapsed_s": elapsed}
                return _probe_fail("provider_error", f"unsupported Tier-2 probe source {name}", elapsed_s=round(time.monotonic() - t0, 3))
        except Exception as exc:
            safe = source_fetch_error(f"{name} probe failed", exc)
            return _probe_fail(safe.reason_code, safe, http_status=safe.http_status, elapsed_s=round(time.monotonic() - t0, 3))

    def _gather_error(name: str, exc: Exception) -> dict[str, Any]:
        safe = source_fetch_error(f"{name} probe failed", exc)
        return _probe_fail(safe.reason_code, safe, http_status=safe.http_status, elapsed_s=round(time.monotonic() - started, 3))

    tier1 = _gather_with_timeout(
        {
            "alpaca_sip": (_probe_alpaca_sip, ()),
            "yfinance_actions_benchmarks": (_probe_yfinance_actions_benchmarks, ()),
        },
        _remaining(),
        _gather_error,
    )
    tier2 = _gather_with_timeout(
        {name: (_probe_tier2_source, (name,)) for name in tier2_sources},
        _remaining(),
        _gather_error,
    )
    gemini_results = _probe_gemini_models(config, overall_deadline) if include_gemini else None

    failed: list[str] = []
    for prefix, bucket in (("tier1", tier1), ("tier2", tier2), ("gemini", gemini_results or {})):
        for name, entry in sorted(bucket.items()):
            if not entry.get("ok"):
                failed.append(f"{prefix}:{name}")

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

    def _enabled_strategies(self) -> tuple[str, ...]:
        enabled, _ = _extract_enabled_and_registry_cfg(self.config)
        return tuple(str(s) for s in enabled)

    def fetch_all_data(
        self,
        start_date: str,
        end_date: str,
        *,
        needed_sources: set[str] | None = None,
        acquisition_deadline: float | None = None,
        acquisition_purpose: str = "decision",
        fetcher_overrides: Mapping[str, Any] | None = None,
        prior_earnings_event_keys: Collection[str] | None = None,
        earnings_liquidity_prefilter: Callable[[Sequence[str]], Mapping[str, str] | None] | None = None,
        blocked_tickers: Collection[str] | None = None,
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
        if needed_sources is not None:
            requested = set(needed_sources)
        elif self.config is not None:
            requested = set(_required_tier2_sources(self._enabled_strategies()))
        else:
            requested = {"yfinance", "fred", "finnhub", "usaspending", "noaa", "usda", "drought_monitor", "cftc"}
        for req_name in requested:
            if canonical_taxonomy_source(req_name) in SOURCE_TAXONOMY.accounting_sources:
                raise ValueError(
                    f"Tier-1 accounting source {req_name!r} cannot be acquired via Tier-2 service"
                )
        requested.update({"yfinance", "fred"})

        def _fn(name: str, default_fn: Any) -> Any:
            return overrides.get(name, default_fn)

        def _acquire(
            name: str,
            fetcher: Any,
            args: tuple[Any, ...],
            kwargs: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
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
                    payload = fetcher(*args, **(kwargs or {}))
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
            finnhub_fetcher = _fn("finnhub", self.fetch_finnhub_data)
            finnhub_kwargs: dict[str, Any] = {}
            if prior_earnings_event_keys is not None and _accepts_kwarg(
                finnhub_fetcher, "prior_earnings_event_keys"
            ):
                finnhub_kwargs["prior_earnings_event_keys"] = prior_earnings_event_keys
            if earnings_liquidity_prefilter is not None and _accepts_kwarg(
                finnhub_fetcher, "liquidity_prefilter"
            ):
                finnhub_kwargs["liquidity_prefilter"] = earnings_liquidity_prefilter
            if blocked_tickers is not None and _accepts_kwarg(
                finnhub_fetcher, "blocked_tickers"
            ):
                finnhub_kwargs["blocked_tickers"] = blocked_tickers
            api_tasks["finnhub"] = (
                _acquire,
                ("finnhub", finnhub_fetcher, (end_date,), finnhub_kwargs),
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
        self,
        tickers: list[str],
        start_date: str,
        end_date: str,
        *,
        strict: bool = False,
        canary_ticker: str | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Fetch missing research prices; candidate validation opts into explicit failures.

        Legacy research acquisition remains best-effort. Strict callers must classify
        source failures themselves rather than interpreting an empty cache as absence.
        When ``strict=True``, a single missing symbol returns an empty/unclassified
        ``invalid_response``, and a distinct ``canary_ticker`` is supplied, perform
        one live ``[target, canary_ticker]`` probe to distinguish a Day-1 zero-row
        symbol from a mid-session Yahoo outage.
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

        empty_error: SourceFetchError | None = None
        prices_df: pd.DataFrame = pd.DataFrame()
        try:
            prices_df = source.fetch_prices(missing, start_date, end_date)
            if strict and (not isinstance(prices_df, pd.DataFrame) or prices_df.empty):
                # An empty download can be a swallowed HTTP/provider failure;
                # do not manufacture per-symbol evidence from request cardinality.
                empty_error = SourceFetchError(
                    "Yahoo research history unavailable", reason_code="invalid_response"
                )
        except SourceFetchError as exc:
            if not strict:
                logger.warning("Tier-2 missing-price fetch failed for %s: %s", missing, exc)
                return {t: self.price_cache[t] for t in tickers if t in self.price_cache}
            if exc.reason_code == "invalid_response" and not exc.failed_operations:
                empty_error = exc
            else:
                raise
        except Exception as exc:
            if strict:
                raise
            logger.warning("Tier-2 missing-price fetch failed for %s: %s", missing, exc)
            return {t: self.price_cache[t] for t in tickers if t in self.price_cache}

        if empty_error is not None:
            target = missing[0] if len(missing) == 1 else ""
            canary = (
                canary_ticker.strip()
                if isinstance(canary_ticker, str) and canary_ticker.strip()
                else ""
            )
            if target and canary and canary.upper() != target.upper():
                try:
                    probe_df = source.fetch_prices([target, canary], start_date, end_date)
                except SourceFetchError as probe_exc:
                    probe_failed = getattr(probe_exc, "failed_operations", None) or {}
                    if (
                        probe_exc.reason_code == "invalid_response"
                        and probe_failed.get(target) == "invalid_response"
                        and canary not in probe_failed
                    ):
                        raise SourceFetchError(
                            "Yahoo symbol history incomplete",
                            reason_code="invalid_response",
                            failed_operations={target: "invalid_response"},
                        ) from None
                    raise empty_error from None
                except Exception:
                    raise empty_error from None
                probe_prices = (
                    _extract_prices_by_ticker(probe_df, [target, canary])
                    if isinstance(probe_df, pd.DataFrame)
                    else {}
                )
                canary_ok = _has_usable_close_history(probe_prices.get(canary))
                target_ok = _has_usable_close_history(probe_prices.get(target))
                if canary_ok and target_ok:
                    self.price_cache[target] = probe_prices[target]
                    return {t: self.price_cache[t] for t in tickers if t in self.price_cache}
                if canary_ok and not target_ok:
                    raise SourceFetchError(
                        "Yahoo symbol history incomplete",
                        reason_code="invalid_response",
                        failed_operations={target: "invalid_response"},
                    ) from None
            raise empty_error

        self.price_cache.update(_extract_prices_by_ticker(prices_df, missing))
        return {t: self.price_cache[t] for t in tickers if t in self.price_cache}

    def fetch_yfinance_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        """Fetch Yahoo research prices for the 19 live core tickers + VIX."""
        from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource

        source = self.registry.get("yfinance")
        if not isinstance(source, YFinanceSource):
            logger.warning("yfinance research source not available")
            return {}

        core_tickers = (
            list(YAHOO_RESEARCH_CORE_TICKERS)
            if "weather_ag" in self._enabled_strategies()
            else list(YAHOO_REGIME_CORE_TICKERS)
        )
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
        *,
        prior_earnings_event_keys: Collection[str] | None = None,
        liquidity_prefilter: Callable[[Sequence[str]], Mapping[str, str] | None] | None = None,
        blocked_tickers: Collection[str] | None = None,
        lookback_days: int | None = None,
        include_supply_chain: bool | None = None,
    ) -> dict[str, Any]:
        """Fetch Finnhub earnings + optional supply-chain news/peers.

        Prioritizes earnings by EPS surprise magnitude and liquidity (never
        alphabetically), filters illiquid tickers upstream of the news budget
        when a liquidity_prefilter is supplied, and retains valid numeric EPS
        surprises even when Finnhub returns 0 news articles.
        """
        source = self.registry.get("finnhub")
        if source is None:
            return {}

        settings = self.ar_config.get("finnhub_acquisition", {})
        if not isinstance(settings, Mapping):
            raise ValueError("finnhub_acquisition must be a mapping")
        earnings_news_budget = settings.get("earnings_news_budget", 10)
        earnings_article_budget = settings.get("earnings_article_budget", 5)
        resolved_lookback = (
            lookback_days
            if lookback_days is not None
            else settings.get("earnings_lookback_days", 3)
        )
        if (
            type(earnings_news_budget) is not int
            or type(earnings_article_budget) is not int
            or type(resolved_lookback) is not int
            or earnings_news_budget < 0
            or earnings_article_budget < 0
            or resolved_lookback < 0
        ):
            raise ValueError("Finnhub acquisition budgets and lookback must be nonnegative integers")

        run_supply_chain = (
            bool(include_supply_chain)
            if include_supply_chain is not None
            else ("supply_chain" in self._enabled_strategies())
        )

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
        session_date = date.fromisoformat(trading_date)
        raw_from = session_date - timedelta(days=resolved_lookback)
        if resolved_lookback > 0:
            prev_sess = previous_session(session_date)
            if prev_sess < raw_from:
                raw_from = prev_sess
        date_from = raw_from.isoformat()
        sc_date_from = (session_date - timedelta(days=7)).isoformat()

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

        from tradingagents.strategies.orchestration.event_identity import (
            canonical_event_key,
            earnings_calendar_observed_at,
        )

        prior_set = (
            {str(k) for k in prior_earnings_event_keys if k}
            if prior_earnings_event_keys
            else frozenset()
        )
        fresh_ranked_earnings: list[dict[str, Any]] = []
        for rec in ranked_earnings:
            is_prior = False
            if prior_set:
                yr = rec.get("year")
                qtr = rec.get("quarter")
                if yr not in (None, "") and qtr not in (None, ""):
                    try:
                        event_key = canonical_event_key(
                            "earnings_call",
                            rec["symbol"],
                            {"year": yr, "quarter": qtr},
                            session_date,
                        )
                        is_prior = event_key in prior_set
                    except ValueError:
                        is_prior = False
            if not is_prior:
                fresh_ranked_earnings.append(rec)

        earnings_news_skipped_prior = len(ranked_earnings) - len(fresh_ranked_earnings)
        blocked_set = {
            str(tk).strip().upper()
            for tk in (blocked_tickers or ())
            if str(tk).strip()
        }
        liquidity_exclusions: dict[str, str] | None = None
        if liquidity_prefilter is not None:
            candidate_syms = sorted(
                {
                    rec["symbol"]
                    for rec in fresh_ranked_earnings
                    if rec["symbol"] and rec["symbol"] not in blocked_set
                }
            )
            if candidate_syms:
                try:
                    raw_exclusions = liquidity_prefilter(candidate_syms)
                except Exception as exc:
                    logger.warning(
                        "Upstream earnings liquidity prefilter failed (%s); deferring to Phase 3A",
                        type(exc).__name__,
                    )
                    raw_exclusions = {}
                if isinstance(raw_exclusions, Mapping):
                    liquidity_exclusions = {
                        str(tk).strip().upper(): str(reason).strip()
                        for tk, reason in raw_exclusions.items()
                        if str(tk).strip() and str(reason).strip()
                    }
                else:
                    liquidity_exclusions = {}
            else:
                liquidity_exclusions = {}
            result["earnings_liquidity_exclusions"] = dict(liquidity_exclusions)

        illiquid_set = set(liquidity_exclusions) if liquidity_exclusions is not None else set()
        non_blocked_fresh = [
            rec for rec in fresh_ranked_earnings if rec["symbol"] not in blocked_set
        ]
        earnings_news_skipped_blocked = len(fresh_ranked_earnings) - len(non_blocked_fresh)
        eligible_for_news = [
            rec for rec in non_blocked_fresh if rec["symbol"] not in illiquid_set
        ]
        earnings_news_skipped_illiquid = len(non_blocked_fresh) - len(eligible_for_news)
        news_candidates = eligible_for_news[:earnings_news_budget]
        news_candidate_keys = {
            (r["symbol"], r["date"], r.get("year"), r.get("quarter"))
            for r in news_candidates
        }

        transcripts: list[dict[str, Any]] = []
        for rec in ranked_earnings:
            symbol = rec["symbol"]
            edate = rec["date"]
            rec_key = (symbol, edate, rec.get("year"), rec.get("quarter"))
            hour = str(rec.get("hour") or "").strip().lower()
            cal_observed = earnings_calendar_observed_at(edate, hour).isoformat()
            selected_articles: list[dict[str, Any]] = []
            if rec_key in news_candidate_keys:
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
                        "eps_surprise_pct": compute_eps_surprise_pct(rec)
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
                        "eps_surprise_pct": compute_eps_surprise_pct(rec),
                        "observed_at": cal_observed,
                    }
                )

        if transcripts:
            result["transcripts"] = transcripts

        # 2. Supply chain disruption news & peer relationships (skipped when disabled)
        sc_symbols: list[str] = []
        if run_supply_chain:
            sc_symbols = _resolve_supply_chain_universe(self.ar_config)
            all_news: list[dict[str, Any]] = []
            for symbol in sc_symbols:
                news = _acquire(
                    "company_news",
                    source.fetch_company_news,
                    symbol,
                    sc_date_from,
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
            "earnings_news_skipped_prior": earnings_news_skipped_prior,
            "earnings_news_skipped_blocked": earnings_news_skipped_blocked,
            "earnings_news_skipped_illiquid": earnings_news_skipped_illiquid,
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
