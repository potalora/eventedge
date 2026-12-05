"""Finnhub data source for earnings calendar, company news, and supply-chain peers.

Free tier: 60 calls/min. Used by P1/P2 (earnings call analysis)
and P6 (supply chain disruption news).
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from tradingagents.strategies.http_client import httpx_request

from .fetch_errors import (
    SourceFetchError,
    source_date,
    source_fetch_error,
    source_number,
    source_text,
)
from .request_policy import (
    current_provider_deadline,
    provider_budget,
    provider_clock_time,
    provider_request,
    provider_subbudget,
    read_bounded_response,
)

logger = logging.getLogger(__name__)

_MIN_REQUEST_BUDGET_S = 0.05
_MAX_ATTEMPTS_CAP = 4
_MAX_REQUEST_TIMEOUT_S = 60.0
_MAX_BACKOFF_S = 30.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_FINNHUB_API_BASE_URL = "https://api.finnhub.io/api/v1"

_DEFAULT_WORKFLOW_BUDGET_S = 240.0
_MAX_WORKFLOW_BUDGET_S = 270.0

_DEFAULT_RELIABILITY: dict[str, Any] = {
    "workflow_budget_s": _DEFAULT_WORKFLOW_BUDGET_S,
    "earnings_calendar": {
        "connect_timeout_s": 5.0,
        "read_timeout_s": 30.0,
        "max_attempts": 3,
        "base_backoff_s": 2.0,
        "max_backoff_s": 6.0,
        "jitter_s": 0.5,
    },
    "company_peers": {
        "connect_timeout_s": 5.0,
        "read_timeout_s": 15.0,
        "max_attempts": 2,
        "base_backoff_s": 2.0,
        "max_backoff_s": 4.0,
        "jitter_s": 0.5,
    },
    "company_news": {
        "connect_timeout_s": 5.0,
        "read_timeout_s": 15.0,
        "max_attempts": 3,
        "base_backoff_s": 2.0,
        "max_backoff_s": 6.0,
        "jitter_s": 0.5,
    },
}


def _company_news_publication_time(value: object) -> str | None:
    """Normalize Finnhub's epoch publication value to one aware UTC timestamp."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str) and not value.isdigit():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    try:
        epoch_seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(epoch_seconds) or epoch_seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _bounded_float(
    value: Any,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float,
) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < minimum:
        return default
    return min(parsed, maximum)


def _endpoint_settings(config: Mapping[str, Any], endpoint: str) -> dict[str, Any]:
    defaults = _DEFAULT_RELIABILITY[endpoint]
    supplied = config.get(endpoint, {})
    if not isinstance(supplied, Mapping):
        supplied = {}
    try:
        max_attempts = int(supplied.get("max_attempts", defaults["max_attempts"]))
    except (OverflowError, TypeError, ValueError):
        max_attempts = defaults["max_attempts"]
    return {
        "connect_timeout_s": _bounded_float(
            supplied.get("connect_timeout_s"),
            defaults["connect_timeout_s"],
            minimum=_MIN_REQUEST_BUDGET_S,
            maximum=_MAX_REQUEST_TIMEOUT_S,
        ),
        "read_timeout_s": _bounded_float(
            supplied.get("read_timeout_s"),
            defaults["read_timeout_s"],
            minimum=_MIN_REQUEST_BUDGET_S,
            maximum=_MAX_REQUEST_TIMEOUT_S,
        ),
        "max_attempts": min(max(max_attempts, 1), _MAX_ATTEMPTS_CAP),
        "base_backoff_s": _bounded_float(
            supplied.get("base_backoff_s"),
            defaults["base_backoff_s"],
            maximum=_MAX_BACKOFF_S,
        ),
        "max_backoff_s": _bounded_float(
            supplied.get("max_backoff_s"),
            defaults["max_backoff_s"],
            maximum=_MAX_BACKOFF_S,
        ),
        "jitter_s": _bounded_float(
            supplied.get("jitter_s"),
            defaults["jitter_s"],
            maximum=_MAX_BACKOFF_S,
        ),
    }


class FinnhubSource:
    """Data source backed by the Finnhub REST API via shared httpx transport."""

    name: str = "finnhub"
    requires_api_key: bool = True

    def __init__(
        self,
        api_key: str | None = None,
        reliability_config: Mapping[str, Any] | None = None,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        jitter_fn: Callable[[float], float] | None = None,
        http_client: httpx.Client | None = None,
        http_base_url: str = _FINNHUB_API_BASE_URL,
    ) -> None:
        self._api_key = api_key or os.environ.get("FINNHUB_API_KEY", "")
        self._cache: dict[str, Any] = {}
        reliability = (
            reliability_config if isinstance(reliability_config, Mapping) else {}
        )
        self._settings = {
            endpoint: _endpoint_settings(reliability, endpoint)
            for endpoint in ("earnings_calendar", "company_peers", "company_news")
        }
        self._workflow_budget_s = _bounded_float(
            reliability.get("workflow_budget_s"),
            _DEFAULT_RELIABILITY["workflow_budget_s"],
            minimum=_MIN_REQUEST_BUDGET_S,
            maximum=_MAX_WORKFLOW_BUDGET_S,
        )
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self._jitter_fn = jitter_fn
        self._http_client = http_client
        self._base_url = http_base_url.rstrip("/")

    def _sleep(self, delay: float) -> None:
        if delay > 0:
            (self._sleep_fn or time.sleep)(delay)

    def _monotonic(self) -> float:
        return (self._monotonic_fn or time.monotonic)()

    def _clock_now(self) -> float:
        if current_provider_deadline("finnhub") is not None:
            return provider_clock_time("finnhub")
        return self._monotonic()

    def new_workflow_deadline(self, max_budget_s: float | None = None) -> float:
        """Return the cooperative scheduling deadline for a Finnhub fetch."""
        budget_s = self._workflow_budget_s
        if max_budget_s is not None:
            budget_s = min(
                budget_s,
                _bounded_float(max_budget_s, 0.0, maximum=_MAX_WORKFLOW_BUDGET_S),
            )
        return self._clock_now() + budget_s

    def _resolve_deadline(self, deadline: float | None) -> float:
        own = deadline if deadline is not None else self.new_workflow_deadline()
        shared = current_provider_deadline("finnhub")
        return min(own, shared) if shared is not None else own

    def _has_budget(self, deadline: float) -> bool:
        return deadline - self._clock_now() > _MIN_REQUEST_BUDGET_S

    def _safe_error_message(self, exc: BaseException) -> str:
        """Return a bounded exception message with API credentials redacted."""
        return str(source_fetch_error("Finnhub acquisition failed", exc))

    def _request_json(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        endpoint: str,
        strategy: str,
        symbol: str = "",
        deadline: float | None = None,
        max_bytes: int = _MAX_RESPONSE_BYTES,
    ) -> Any:
        workflow_deadline = self._resolve_deadline(deadline)
        remaining = workflow_deadline - self._clock_now()
        if remaining <= _MIN_REQUEST_BUDGET_S:
            logger.warning(
                "Finnhub request skipped strategy=%s endpoint=%s symbol=%s "
                "reason=workflow_deadline",
                strategy,
                endpoint,
                symbol or "-",
            )
            raise SourceFetchError("Finnhub acquisition deadline exhausted", reason_code="timeout")

        cfg = self._settings[endpoint]
        query = dict(params or {})
        query["token"] = self._api_key
        url = f"{self._base_url}/{path.lstrip('/')}"
        transport = (
            (lambda target_url, **opts: httpx_request("GET", target_url, client=self._http_client, **opts))
            if self._http_client is not None
            else None
        )

        def _do_request() -> Any:
            response = provider_request(
                "finnhub",
                "GET",
                url,
                operation=endpoint,
                transport=transport,
                params=query,
                timeout=(cfg["connect_timeout_s"], cfg["read_timeout_s"]),
                stream=True,
                allow_redirects=False,
            )
            try:
                raw = read_bounded_response(response, provider="finnhub", max_bytes=max_bytes)
            finally:
                response.close()
            try:
                return json.loads(raw)
            except ValueError:
                raise SourceFetchError("Finnhub response invalid", reason_code="invalid_response") from None

        if current_provider_deadline("finnhub") is not None:
            with provider_subbudget(
                "finnhub",
                maximum_seconds=max(_MIN_REQUEST_BUDGET_S, remaining),
                absolute_deadline=workflow_deadline,
                max_attempts=cfg["max_attempts"],
                base_backoff=cfg["base_backoff_s"],
                max_backoff=cfg["max_backoff_s"],
                jitter=cfg["jitter_s"],
            ):
                return _do_request()

        random_fn = (
            (lambda: min(max(self._jitter_fn(1.0), 0.0), 1.0))
            if self._jitter_fn is not None
            else None
        )
        with provider_budget(
            "finnhub",
            workflow_deadline,
            clock=self._monotonic,
            sleep=self._sleep,
            random_fn=random_fn,
            max_attempts=cfg["max_attempts"],
            base_backoff=cfg["base_backoff_s"],
            max_backoff=cfg["max_backoff_s"],
            jitter=cfg["jitter_s"],
        ):
            return _do_request()

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params.get("method", "earnings_transcripts")
        dispatch = {
            "earnings_transcripts": self._dispatch_transcripts,
            "company_news": self._dispatch_news,
            "supply_chain": self._dispatch_supply_chain,
        }
        handler = dispatch.get(method)
        if handler is None:
            return {"error": f"Unknown method '{method}'"}
        try:
            return handler(params)
        except SourceFetchError as exc:
            return {**exc.partial_data, "error": str(exc)}
        except Exception:
            logger.error("FinnhubSource.fetch(%s) failed", method)
            return {"error": f"{method} fetch failed"}

    def is_available(self) -> bool:
        return bool(self._api_key)

    def fetch_recent_earnings(
        self,
        date_from: str,
        date_to: str,
        *,
        deadline: float | None = None,
    ) -> list[dict]:
        """Fetch earnings calendar — which companies just reported."""
        cache_key = f"earnings_cal|{date_from}|{date_to}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        try:
            result = self._request_json(
                "/calendar/earnings",
                params={
                    "from": date_from,
                    "to": date_to,
                    "symbol": "",
                    "international": "false",
                },
                endpoint="earnings_calendar",
                strategy="earnings_call",
                deadline=deadline,
            )
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("earningsCalendar"), list)
                or not all(isinstance(item, dict) for item in result["earningsCalendar"])
            ):
                raise SourceFetchError("Finnhub earnings response invalid", reason_code="invalid_response")
            events = result["earningsCalendar"]
            valid_events, invalid = [], False
            for event in events:
                if (
                    not source_text(event.get("symbol"))
                    or not source_date(event.get("date"))
                    or "epsActual" not in event
                    or (event["epsActual"] is not None and not source_number(event["epsActual"]))
                    or (event.get("epsEstimate") is not None and not source_number(event["epsEstimate"]))
                ):
                    invalid = True
                else:
                    valid_events.append(event)
            reported = [event for event in valid_events if event["epsActual"] is not None]
            if invalid:
                raise SourceFetchError(
                    "Finnhub earnings records invalid",
                    reason_code="invalid_response",
                    partial_data={"earnings": reported},
                )
            self._cache[cache_key] = reported
            logger.info(
                "Finnhub fetch complete strategy=earnings_call endpoint=earnings_calendar "
                "candidate_count=%d qualifying_count=%d",
                len(events),
                len(reported),
            )
            return reported
        except Exception as exc:  # noqa: BLE001 - graceful source degradation boundary
            logger.error(
                "Finnhub fetch degraded strategy=earnings_call endpoint=earnings_calendar "
                "candidate_count=0 qualifying_count=0 error_type=%s error_message=%s",
                type(exc).__name__,
                self._safe_error_message(exc),
            )
            raise source_fetch_error("Finnhub fetch failed", exc) from None

    def fetch_earnings_news(
        self,
        symbol: str,
        earnings_date: str,
        *,
        deadline: float | None = None,
    ) -> list[dict]:
        """Fetch news around an earnings date as a proxy for transcript analysis."""
        try:
            dt = date.fromisoformat(earnings_date)
        except ValueError as exc:
            logger.error(
                "Finnhub fetch degraded strategy=earnings_call endpoint=company_news "
                "symbol=%s error_type=%s error_message=%s",
                symbol,
                type(exc).__name__,
                self._safe_error_message(exc),
            )
            raise source_fetch_error("Finnhub fetch failed", exc) from None
        date_from = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
        date_to = (dt + timedelta(days=2)).strftime("%Y-%m-%d")
        return self.fetch_company_news(symbol, date_from, date_to, deadline=deadline)

    def fetch_company_news(
        self,
        symbol: str,
        date_from: str,
        date_to: str,
        *,
        deadline: float | None = None,
    ) -> list[dict]:
        """Fetch company news articles."""
        cache_key = f"news|{symbol}|{date_from}|{date_to}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        try:
            news = self._request_json(
                "/company-news",
                params={"symbol": symbol, "from": date_from, "to": date_to},
                endpoint="company_news",
                strategy="company_news",
                symbol=symbol,
                deadline=deadline,
            )
            if not isinstance(news, list) or not all(isinstance(item, dict) for item in news):
                raise SourceFetchError("Finnhub news response invalid", reason_code="invalid_response")
            observed_at = datetime.now(timezone.utc).isoformat()
            result = []
            invalid = False
            for n in news or []:
                published_at = _company_news_publication_time(n.get("datetime"))
                if not source_text(n.get("headline")) or published_at is None:
                    invalid = True
                    continue
                result.append(
                    {
                        "headline": n["headline"] if isinstance(n.get("headline"), str) else "",
                        "summary": n["summary"] if isinstance(n.get("summary"), str) else "",
                        "source": n["source"] if isinstance(n.get("source"), str) else "",
                        "datetime": n.get("datetime", 0),
                        "url": n["url"] if isinstance(n.get("url"), str) else "",
                        "category": n["category"] if isinstance(n.get("category"), str) else "",
                        "observed_at": observed_at,
                        "published_at": published_at,
                    }
                )
            if invalid:
                raise SourceFetchError(
                    "Finnhub news records invalid",
                    reason_code="invalid_response",
                    partial_data={"news": result},
                )
            self._cache[cache_key] = result
            return result
        except Exception as exc:  # noqa: BLE001 - graceful source degradation boundary
            logger.error(
                "Finnhub fetch degraded strategy=company_news endpoint=company_news "
                "symbol=%s error_type=%s error_message=%s",
                symbol,
                type(exc).__name__,
                self._safe_error_message(exc),
            )
            raise source_fetch_error("Finnhub fetch failed", exc) from None

    def fetch_supply_chain(
        self,
        symbol: str,
        *,
        deadline: float | None = None,
    ) -> list[dict]:
        """Fetch supply chain relationships (peers/suppliers/customers)."""
        cache_key = f"supply|{symbol}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        try:
            peers = self._request_json(
                "/stock/peers",
                params={"symbol": symbol},
                endpoint="company_peers",
                strategy="supply_chain",
                symbol=symbol,
                deadline=deadline,
            )
            if not isinstance(peers, list) or not all(source_text(item) for item in peers):
                raise SourceFetchError("Finnhub peers response invalid", reason_code="invalid_response")
            result = [{"ticker": p, "relationship": "peer"} for p in (peers or [])]
            self._cache[cache_key] = result
            logger.info(
                "Finnhub fetch complete strategy=supply_chain endpoint=company_peers "
                "symbol=%s candidate_count=%d qualifying_count=%d",
                symbol,
                len(peers or []),
                len(result),
            )
            return result
        except Exception as exc:  # noqa: BLE001 - graceful source degradation boundary
            logger.error(
                "Finnhub fetch degraded strategy=supply_chain endpoint=company_peers "
                "symbol=%s candidate_count=0 qualifying_count=0 "
                "error_type=%s error_message=%s",
                symbol,
                type(exc).__name__,
                self._safe_error_message(exc),
            )
            raise source_fetch_error("Finnhub fetch failed", exc) from None

    def fetch_supply_chains(
        self,
        symbols: list[str],
        *,
        deadline: float | None = None,
    ) -> dict[str, list[dict]]:
        """Fetch a deduplicated peer batch serially under one shared deadline."""
        unique_symbols = list(dict.fromkeys(symbol for symbol in symbols if symbol))
        started = self._clock_now()
        workflow_deadline = self._resolve_deadline(deadline)
        chains: dict[str, list[dict]] = {}
        attempted = 0

        failures, statuses = {}, {}
        for symbol in unique_symbols:
            if not self._has_budget(workflow_deadline):
                failures[symbol] = "timeout"
                continue
            attempted += 1
            try:
                peers = self.fetch_supply_chain(symbol, deadline=workflow_deadline)
                chains[symbol] = peers
            except SourceFetchError as exc:
                failures[symbol] = exc.reason_code
                if exc.http_status is not None:
                    statuses[symbol] = exc.http_status

        deadline_exhausted = attempted < len(unique_symbols) or not self._has_budget(
            workflow_deadline
        )
        logger.info(
            "Finnhub batch complete strategy=supply_chain endpoint=company_peers "
            "concurrency=1 candidate_count=%d attempted_count=%d qualifying_count=%d "
            "deadline_exhausted=%s elapsed_s=%.3f",
            len(unique_symbols),
            attempted,
            len(chains),
            str(deadline_exhausted).lower(),
            self._clock_now() - started,
        )
        if failures:
            raise SourceFetchError(
                "Finnhub peer coverage incomplete",
                reason_code="batch_failure",
                failed_operations=failures,
                failed_http_statuses=statuses,
                partial_data=chains,
            )
        return chains

    def clear_cache(self) -> None:
        self._cache.clear()

    def _dispatch_transcripts(self, params: dict[str, Any]) -> dict[str, Any]:
        date_from = params.get("date_from", "")
        date_to = params.get("date_to", "")
        return {"data": self.fetch_recent_earnings(date_from, date_to)}

    def _dispatch_news(self, params: dict[str, Any]) -> dict[str, Any]:
        symbol = params.get("symbol", "")
        date_from = params.get("date_from", "")
        date_to = params.get("date_to", "")
        return {"data": self.fetch_company_news(symbol, date_from, date_to)}

    def _dispatch_supply_chain(self, params: dict[str, Any]) -> dict[str, Any]:
        symbol = params.get("symbol", "")
        return {"data": self.fetch_supply_chain(symbol)}
