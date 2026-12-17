"""Fail-closed market-data adapters for execution, marking, and benchmarks."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
import inspect
import json
import os
import time
from types import MappingProxyType
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.yfinance_source import normalize_tickers
from tradingagents.strategies.execution.alpaca_daily_bar import (
    ADJUSTMENT as SIP_ADJUSTMENT,
    FEED as SIP_FEED,
    HISTORICAL_DELAY,
    LIQUIDITY_LOOKBACK_SESSIONS,
    MAX_BATCH_SYMBOLS,
    SOURCE as SIP_SOURCE,
    TIMEFRAME as SIP_TIMEFRAME,
    AlpacaBarFailure,
    AlpacaDailyBarResult,
    AlpacaHistoricalSIPSource,
    LiquidityCheckResult,
    LiquidityMetrics,
)
from tradingagents.strategies.execution.ids import stable_id
from tradingagents.strategies.execution.models import CorporateAction, MarketBar
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    next_session,
    previous_session,
    session_close,
)


BOUNDED_TIMEOUT_SECONDS = 30
SIP_PRICING_VERSION = "raw-alpaca-sip-v1"
_ET = ZoneInfo("America/New_York")


class BarValidationError(ValueError):
    """Raised when data cannot safely be used for execution or valuation."""


class CorporateActionValidationError(ValueError):
    """Raised when a nonzero corporate action cannot be verified."""


@dataclass(frozen=True)
class AdjustedClose:
    """One provenance-bearing total-return-adjusted benchmark close."""

    symbol: str
    session: date
    close: Decimal
    source: str
    fetched_at: datetime
    previous_session: date | None = None
    previous_close: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.close, Decimal):
            raise TypeError("close must be Decimal")


@dataclass(frozen=True)
class CandidateBarAttempt:
    """One candidate-bar retrieval, including any validation failure."""

    ticker: str
    session: date
    attempt: int
    source: str
    fetched_at: datetime
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    validation_error: str | None


@dataclass(frozen=True)
class CandidateBarResolution:
    """Validated candidate bars plus the evidence for one recovery retry."""

    bars: dict[tuple[str, date], MarketBar]
    attempts: tuple[CandidateBarAttempt, ...]
    recovered_tickers: frozenset[str]
    quarantined_tickers: frozenset[str]
    # Positive provider-bound classification; diagnostic strings are not proof.
    local_failures: Mapping[str, str] | None = None


class GovernedMarketDataError(RuntimeError):
    """Fail-closed governed market-data resolution error without raw provider details."""

    def __init__(self, failure_map: Mapping[str, str]) -> None:
        bounded = {
            str(ticker)[:256]: str(reason)[:512]
            for ticker, reason in sorted(failure_map.items())[:2048]
        }
        self.failure_map: Mapping[str, str] = MappingProxyType(bounded)
        super().__init__("governed market data resolution failed")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_late_payment_observation(observed: datetime | None, session: date) -> bool:
    return (
        observed is not None
        and observed.tzinfo is not None
        and observed.utcoffset() is not None
        and exchange_date(observed) > session
    )


def _accepts_session_kwarg(fn: Callable[..., object]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "session" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def resolve_governed_bars(
    price_source: PriceSource,
    tickers: Collection[str],
    session: date,
    now: datetime | None = None,
    *,
    max_age: timedelta = timedelta(hours=24),
) -> dict[str, MarketBar]:
    """Resolve and validate raw daily bars for governed execution/marking fail-closed."""
    requested = sorted({str(t).strip().upper() for t in tickers if str(t).strip()})
    if not requested:
        return {}
    before_fetch = _utc_now()
    as_of = now if now is not None else before_fetch
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise GovernedMarketDataError({t: f"invalid_clock {t}/{session}" for t in requested})
    try:
        raw_map = price_source.get_daily_bars(requested, session, session, adjusted=False)
        after_fetch = _utc_now()
        if now is None:
            validation_at = max(as_of, after_fetch)
        elif (
            as_of <= after_fetch
            and after_fetch - as_of <= max_age
            and raw_map
            and all(
                bar.fetched_at.tzinfo is not None
                and bar.fetched_at.utcoffset() is not None
                and before_fetch <= bar.fetched_at <= after_fetch
                for bar in raw_map.values()
            )
        ):
            validation_at = max(as_of, after_fetch)
        else:
            validation_at = as_of
        validate_required_bars(raw_map, set(requested), session, validation_at, max_age)
        return {ticker: raw_map[(ticker, session)] for ticker in requested}
    except GovernedMarketDataError:
        raise
    except SIPPriceError as exc:
        raise GovernedMarketDataError(
            {ticker: f"{reason.value} {ticker}/{session}" for ticker, reason in exc.failure_map.items()}
        ) from None
    except BarValidationError as exc:
        raise GovernedMarketDataError({t: str(exc) for t in requested}) from None
    except Exception:
        raise GovernedMarketDataError({t: f"provider_error {t}/{session}" for t in requested}) from None


class PriceSource(Protocol):
    """Inclusive daily market-data boundary for the authoritative ledger."""

    def get_daily_bars(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        adjusted: bool = False,
    ) -> dict[tuple[str, date], MarketBar]: ...

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]: ...

    def get_total_return_closes(
        self,
        symbols: list[str],
        start_session: date,
        end_session_inclusive: date,
    ) -> dict[tuple[str, date], AdjustedClose]: ...

    def resolve_candidate_daily_bars(
        self,
        tickers: list[str],
        session: date,
        processed_at: datetime,
        max_age: timedelta,
    ) -> CandidateBarResolution: ...


def validate_required_bars(
    bars: dict[tuple[str, date], MarketBar],
    tickers: set[str],
    session: date,
    as_of: datetime,
    max_fetch_age: timedelta = timedelta(hours=24),
) -> None:
    """Reject missing, unsafe, or non-raw bars before any ledger mutation."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise BarValidationError("as_of must be timezone-aware")
    errors: list[str] = []
    for ticker in sorted(tickers):
        bar = bars.get((ticker, session))
        if bar is None:
            errors.append(f"missing {ticker}/{session}")
            continue
        if bar.ticker != ticker or bar.session != session:
            errors.append(f"mismatched {ticker}/{session}")
        values = (bar.open, bar.high, bar.low, bar.close)
        if bar.adjusted:
            errors.append(f"adjusted {ticker}/{session}")
        if not bar.source:
            errors.append(f"missing source {ticker}/{session}")
        if any(not value.is_finite() or value <= 0 for value in values):
            errors.append(f"invalid {ticker}/{session}")
        if bar.fetched_at.tzinfo is None or bar.fetched_at.utcoffset() is None:
            errors.append(f"naive {ticker}/{session}")
        elif bar.fetched_at > as_of:
            errors.append(f"future {ticker}/{session}")
        elif as_of - bar.fetched_at > max_fetch_age:
            errors.append(f"stale {ticker}/{session}")
        if all(value.is_finite() for value in values) and not (
            bar.low <= bar.open <= bar.high and bar.low <= bar.close <= bar.high
        ):
            errors.append(f"incoherent {ticker}/{session}")
    if errors:
        raise BarValidationError("; ".join(errors))


def validate_adjusted_closes(
    closes: dict[tuple[str, date], AdjustedClose],
    symbols: set[str],
    session: date,
    as_of: datetime,
    max_fetch_age: timedelta = timedelta(hours=24),
) -> None:
    """Reject missing or time-unsafe adjusted benchmark observations."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise BarValidationError("as_of must be timezone-aware")
    errors: list[str] = []
    for symbol in sorted(symbols):
        observation = closes.get((symbol, session))
        if observation is None:
            errors.append(f"missing {symbol}/{session}")
            continue
        if observation.symbol != symbol or observation.session != session:
            errors.append(f"mismatched {symbol}/{session}")
        if not observation.close.is_finite() or observation.close <= 0:
            errors.append(f"invalid {symbol}/{session}")
        if not observation.source:
            errors.append(f"missing source {symbol}/{session}")
        if (
            observation.fetched_at.tzinfo is None
            or observation.fetched_at.utcoffset() is None
        ):
            errors.append(f"naive {symbol}/{session}")
        elif observation.fetched_at > as_of:
            errors.append(f"future {symbol}/{session}")
        elif as_of - observation.fetched_at > max_fetch_age:
            errors.append(f"stale {symbol}/{session}")
    if errors:
        raise BarValidationError("; ".join(errors))


def paired_adjusted_closes(
    closes: dict[tuple[str, date], AdjustedClose],
    symbols: tuple[str, ...],
    session: date,
) -> dict[tuple[str, date], AdjustedClose]:
    """Bind adjacent observations acquired together in one adjustment vintage."""
    prior = previous_session(session)
    pairs: dict[tuple[str, date], AdjustedClose] = {}
    for symbol in symbols:
        current = closes.get((symbol, session))
        previous = closes.get((symbol, prior))
        if current is None or previous is None:
            raise BarValidationError(
                f"missing paired benchmark {symbol}/{prior}/{session}"
            )
        if (
            current.symbol != symbol
            or current.session != session
            or previous.symbol != symbol
            or previous.session != prior
        ):
            raise BarValidationError(f"mismatched paired benchmark {symbol}/{session}")
        if (
            current.source != previous.source
            or current.fetched_at != previous.fetched_at
        ):
            raise BarValidationError(f"mixed-vintage benchmark {symbol}/{session}")
        if not previous.close.is_finite() or previous.close <= 0:
            raise BarValidationError(f"invalid paired benchmark {symbol}/{prior}")
        pairs[(symbol, session)] = replace(
            current, previous_session=prior, previous_close=previous.close
        )
    return pairs


def validate_benchmark_pairs(
    closes: dict[tuple[str, date], AdjustedClose],
    symbols: set[str],
    session: date,
) -> None:
    prior = previous_session(session)
    for symbol in symbols:
        current = closes[(symbol, session)]
        if (
            current.previous_session != prior
            or not isinstance(current.previous_close, Decimal)
            or not current.previous_close.is_finite()
            or current.previous_close <= 0
        ):
            raise BarValidationError(
                f"missing_or_invalid_same_vintage_benchmark_pair {symbol}/{session}"
            )


def _validate_range(
    tickers: list[str], start_session: date, end_session_inclusive: date
) -> None:
    if not tickers:
        raise ValueError("tickers must not be empty")
    if end_session_inclusive < start_session:
        raise ValueError("end_session_inclusive precedes start_session")


class YahooActionsBenchmarksSource:
    """Lean Yahoo Finance adapter for corporate actions and total-return benchmarks.

    Covers ONLY ``get_corporate_actions``, ``enrich_dividend_payment_terms``,
    and ``get_total_return_closes``. Raw daily execution bars are exclusively
    served by ``AlpacaSIPPriceSource``.
    """

    _RAW_CACHE_LIMIT = 8

    def __init__(
        self,
        now: Callable[[], datetime] | None = None,
        *,
        payment_terms_fetcher: Callable[..., dict] | None = None,
    ) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._payment_terms_fetcher = payment_terms_fetcher
        self._raw_cache: OrderedDict[
            tuple[tuple[str, ...], date, date, bool], tuple[pd.DataFrame, datetime]
        ] = OrderedDict()

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        """Return verified split and cash-dividend terms for exactly *session*."""
        _validate_range(tickers, session, session)
        frame, fetched_at = self._raw_frame(tickers, session, session, adjusted=False)
        actions: list[CorporateAction] = []
        normalized = normalize_tickers(tickers)
        row_pos = _session_row_position(frame, session)
        _require_flat_frame_provenance(frame, normalized)
        for original, yf_ticker in zip(tickers, normalized):
            for field, action_type, target in (
                ("Stock Splits", "split", "ratio"),
                ("Dividends", "cash_dividend", "cash_per_share"),
            ):
                value = _frame_value_at(
                    frame, field, yf_ticker, original, row_pos, session
                )
                action_value = _optional_action_decimal(value, original, session, field)
                if action_value is None:
                    continue
                if action_value <= 0:
                    raise CorporateActionValidationError(
                        f"invalid {original}/{session} {field}"
                    )
                ratio = action_value if target == "ratio" else None
                cash_per_share = action_value if target == "cash_per_share" else None
                actions.append(
                    CorporateAction(
                        action_id=stable_id(
                            "corporate_action",
                            original,
                            session,
                            action_type,
                            action_value,
                            "yfinance",
                        ),
                        ticker=original,
                        session=session,
                        action_type=action_type,
                        ratio=ratio,
                        cash_per_share=cash_per_share,
                        source="yfinance",
                        fetched_at=fetched_at,
                        verified=True,
                    )
                )
        return self.enrich_dividend_payment_terms(actions, session=session)

    @staticmethod
    def _payment_terms_get(url: str, **options) -> dict:
        from tradingagents.strategies.http_client import stream_bounded_bytes

        try:
            status_code, _, body = stream_bounded_bytes(
                url,
                params=options.get("params"),
                headers=options.get("headers"),
                timeout=options["timeout"],
                max_bytes=4 * 1024 * 1024,
            )
        except Exception:
            return {}
        if status_code != 200 or not body:
            return {}
        return json.loads(body)

    def enrich_dividend_payment_terms(
        self,
        actions: list[CorporateAction] | tuple[CorporateAction, ...],
        *,
        session: date | None = None,
    ) -> list[CorporateAction]:
        """Enrich the payable date of an exact, unambiguous existing dividend.

        Alpaca filters process_date, not ex_date. Include upcoming processing
        dates, then join on ex_date and amount; actual observation time is kept.
        The existing action owns the economic amount; this source only adds a
        date. Missing optional currency is not asserted to be USD. An explicit
        foreign denomination, ambiguity, or unsupported terms remains unknown.
        """
        unknown = [
            a
            for a in actions
            if a.action_type == "cash_dividend" and a.payment_date is None
        ]
        key = os.environ.get("ALPACA_API_KEY", "")
        secret = os.environ.get("ALPACA_SECRET_KEY", "")
        if not unknown or not key or not secret:
            return list(actions)
        observed = self._now()
        if session is not None and _is_late_payment_observation(observed, session):
            return list(actions)
        params: dict[str, object] = {
            "symbols": ",".join(sorted({a.ticker for a in unknown})),
            "types": "cash_dividend",
            "start": (min(a.session for a in unknown) - timedelta(days=366)).isoformat(),
            "end": (observed.date() + timedelta(days=366)).isoformat(),
            "limit": 1000,
            "sort": "asc",
        }
        getter = self._payment_terms_fetcher or self._payment_terms_get
        rows: list[object] = []
        deadline = time.monotonic() + 15.0
        try:
            # No retry; incomplete pagination never authorizes cash.
            for _ in range(3):
                payload = getter(
                    "https://data.alpaca.markets/v1/corporate-actions",
                    params=dict(params),
                    headers={
                        "APCA-API-KEY-ID": key,
                        "APCA-API-SECRET-KEY": secret,
                    },
                    timeout=max(0.05, min(5.0, deadline - time.monotonic())),
                )
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("corporate_actions"), dict
                ):
                    return list(actions)
                page = payload["corporate_actions"].get("cash_dividends", [])
                if not isinstance(page, list):
                    return list(actions)
                rows.extend(page)
                token = payload.get("next_page_token")
                if not token:
                    break
                params["page_token"] = token
            else:
                return list(actions)
        except (TimeoutError, OSError, RuntimeError, ValueError, KeyError, TypeError):
            return list(actions)
        observed = self._now()
        if session is not None and _is_late_payment_observation(observed, session):
            return list(actions)
        enriched: list[CorporateAction] = []
        for action in actions:
            candidates = [
                r
                for r in rows
                if isinstance(r, dict)
                and r.get("symbol") == action.ticker
                and r.get("ex_date") == action.session.isoformat()
            ]
            if action not in unknown or len(candidates) != 1:
                enriched.append(action)
                continue
            row = candidates[0]
            try:
                payable = date.fromisoformat(row["payable_date"])
                if (
                    payable < action.session
                    or Decimal(str(row["rate"])) != action.cash_per_share
                    or row.get("currency") not in (None, "", "USD")
                    or not row.get("id")
                    or row.get("due_bill_on_date")
                    or row.get("due_bill_off_date")
                    or row.get("sub_type")
                ):
                    raise ValueError("unsupported or mismatched payment terms")
                enriched.append(
                    replace(
                        action,
                        payment_date=payable,
                        payment_source="alpaca-corporate-actions-v1",
                        payment_reference=str(row["id"]),
                        payment_observed_at=observed,
                    )
                )
            except (ValueError, KeyError, TypeError, InvalidOperation):
                enriched.append(action)
        return enriched

    def get_total_return_closes(
        self,
        symbols: list[str],
        start_session: date,
        end_session_inclusive: date,
    ) -> dict[tuple[str, date], AdjustedClose]:
        """Fetch adjusted close-only data reserved for benchmark observations."""
        _validate_range(symbols, start_session, end_session_inclusive)
        frame = yf.download(
            normalize_tickers(symbols),
            start=start_session.isoformat(),
            end=(end_session_inclusive + timedelta(days=1)).isoformat(),
            auto_adjust=True,
            actions=False,
            progress=False,
            timeout=BOUNDED_TIMEOUT_SECONDS,
        )
        fetched_at = self._fetched_at()
        closes: dict[tuple[str, date], AdjustedClose] = {}
        normalized = normalize_tickers(symbols)
        _require_flat_frame_provenance(frame, normalized)
        for original, yf_ticker in zip(symbols, normalized):
            for timestamp in frame.index:
                session = _session_date(timestamp)
                close = _decimal_positive_price(
                    _frame_value(frame, "Close", yf_ticker, original, timestamp),
                    original,
                    session,
                    "close",
                )
                closes[(original, session)] = AdjustedClose(
                    original, session, close, "yfinance-adjusted", fetched_at
                )
        validate_adjusted_closes(
            closes, set(symbols), end_session_inclusive, self._fetched_at()
        )
        return closes

    def _raw_frame(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        *,
        adjusted: bool,
    ) -> tuple[pd.DataFrame, datetime]:
        key = (tuple(tickers), start_session, end_session_inclusive, adjusted)
        cached = self._raw_cache.get(key)
        if cached is not None:
            self._raw_cache.move_to_end(key)
            return cached
        frame = yf.download(
            normalize_tickers(tickers),
            start=start_session.isoformat(),
            end=(end_session_inclusive + timedelta(days=1)).isoformat(),
            auto_adjust=adjusted,
            actions=True,
            progress=False,
            timeout=BOUNDED_TIMEOUT_SECONDS,
        )
        cached = (frame, self._fetched_at())
        self._raw_cache[key] = cached
        if len(self._raw_cache) > self._RAW_CACHE_LIMIT:
            self._raw_cache.popitem(last=False)
        return cached

    def _fetched_at(self) -> datetime:
        fetched_at = self._now()
        if fetched_at.tzinfo is None:
            raise ValueError("now must return a timezone-aware datetime")
        return fetched_at.astimezone(timezone.utc)


class SIPPriceError(BarValidationError):
    """Typed, credential-free primary price failure with no alternative source."""

    def __init__(self, failures: Mapping[str, AlpacaBarFailure], session: date):
        self.failure_map = MappingProxyType(dict(failures))
        super().__init__(
            "; ".join(
                f"{failure.value} {ticker}/{session}"
                for ticker, failure in sorted(failures.items())
            )
        )


def _sip_acquisition(method):
    """Share one five-minute deadline across a requested batch of symbols."""

    @wraps(method)
    def acquire(*args, **kwargs):
        from tradingagents.strategies.data_sources.request_policy import (
            current_provider_deadline,
            provider_budget,
        )

        if current_provider_deadline("alpaca") is not None:
            return method(*args, **kwargs)
        with provider_budget("alpaca", time.monotonic() + 300):
            return method(*args, **kwargs)

    return acquire


class AlpacaSIPPriceSource:
    """Exact raw SIP execution prices, with separately declared Yahoo inputs.

    Yahoo supplies corporate actions and the established total-return-adjusted
    benchmark series via ``YahooActionsBenchmarksSource``. Raw SIP closes are
    never mislabeled as total returns. Research history/volatility/VIX remain
    separate pipeline dependencies. Successful exact-session bars are reused
    within this bounded source object; generation/session persistence remains
    the executor's immutable input bundle.
    """

    pricing_version = SIP_PRICING_VERSION
    yahoo_dependencies = ("corporate_actions", "total_return_adjusted_benchmarks")

    def __init__(
        self,
        *,
        sip_source: AlpacaHistoricalSIPSource | None = None,
        actions_source: YahooActionsBenchmarksSource | PriceSource | None = None,
        research_source: YahooActionsBenchmarksSource | PriceSource | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._sip_source = sip_source or AlpacaHistoricalSIPSource()
        self._now = now or (lambda: datetime.now(timezone.utc))
        delegate = actions_source if actions_source is not None else research_source
        self._research_source = delegate or YahooActionsBenchmarksSource(now=self._now)

    @property
    def _actions_source(self) -> YahooActionsBenchmarksSource | PriceSource:
        return self._research_source

    @_actions_source.setter
    def _actions_source(self, value: YahooActionsBenchmarksSource | PriceSource) -> None:
        self._research_source = value

    def _fetch(
        self,
        ticker: str,
        session: date,
        processed_at: datetime,
        max_age: timedelta,
        *,
        supplied_result: AlpacaDailyBarResult | None = None,
        acquired_at: datetime | None = None,
    ) -> tuple[MarketBar | None, AlpacaBarFailure | None, datetime]:
        fetched_at = acquired_at if acquired_at is not None else self._now()
        if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
            raise BarValidationError("now must return a timezone-aware datetime")
        if processed_at.tzinfo is None or processed_at.utcoffset() is None:
            raise BarValidationError("processed_at must be timezone-aware")
        key = (ticker, session)
        if supplied_result is not None:
            result = supplied_result
        else:
            try:
                result = self._sip_source.fetch_daily_bar(
                    ticker, session, now=fetched_at
                )
            except (TimeoutError, ConnectionError):
                return None, AlpacaBarFailure.TRANSPORT_ERROR, fetched_at
        if not isinstance(result, AlpacaDailyBarResult):
            return None, AlpacaBarFailure.INVALID_RESPONSE, fetched_at
        if result.failure is not None:
            reason = (
                result.failure
                if isinstance(result.failure, AlpacaBarFailure)
                else AlpacaBarFailure.INVALID_RESPONSE
            )
            return None, reason, fetched_at
        bar = result.bar
        try:
            assert bar is not None
            start = datetime.combine(session, datetime.min.time(), _ET)
            if (
                result.feed != SIP_FEED
                or result.adjustment != SIP_ADJUSTMENT
                or result.timeframe != SIP_TIMEFRAME
                or result.response_symbol != ticker
                or result.row_count != 1
                or result.pagination_complete is not True
                or result.request_start != start
                or result.bar_timestamp != start
                or result.request_end is None
                or result.request_end < start
                or result.request_end >= start + timedelta(days=1)
                or result.request_end > bar.fetched_at - HISTORICAL_DELAY
                or bar.source != SIP_SOURCE
                or bar.fetched_at < session_close(session) + HISTORICAL_DELAY
            ):
                raise BarValidationError("invalid SIP provenance")
            validate_required_bars(
                {key: bar}, {ticker}, session, max(processed_at, fetched_at), max_age
            )
        except (
            AssertionError,
            BarValidationError,
            TypeError,
            ValueError,
            AttributeError,
        ):
            return None, AlpacaBarFailure.INVALID_RESPONSE, fetched_at
        return bar, None, bar.fetched_at

    def _fetch_sip_batch(
        self,
        chunk: list[str],
        session: date,
        batch_fetch: Callable,
    ) -> tuple[dict[str, AlpacaDailyBarResult], datetime]:
        acquired_at = self._now()
        if acquired_at.tzinfo is None or acquired_at.utcoffset() is None:
            raise BarValidationError("now must return a timezone-aware datetime")
        try:
            batch_results = batch_fetch(chunk, session, now=acquired_at)
        except (TimeoutError, ConnectionError):
            batch_results = {
                ticker: AlpacaDailyBarResult(
                    None,
                    AlpacaBarFailure.TRANSPORT_ERROR,
                    reason_code="transport_error",
                )
                for ticker in chunk
            }
        if not isinstance(batch_results, dict) or set(batch_results) != set(chunk):
            batch_results = {
                ticker: AlpacaDailyBarResult(
                    None,
                    AlpacaBarFailure.INVALID_RESPONSE,
                    reason_code="invalid_response",
                )
                for ticker in chunk
            }
        return batch_results, acquired_at

    @_sip_acquisition
    def get_daily_bars(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        adjusted: bool = False,
    ) -> dict[tuple[str, date], MarketBar]:
        _validate_range(tickers, start_session, end_session_inclusive)
        if adjusted:
            raise BarValidationError("primary SIP policy permits raw daily bars only")
        if not is_session(start_session) or not is_session(end_session_inclusive):
            raise BarValidationError("daily range endpoints must be XNYS sessions")
        bars: dict[tuple[str, date], MarketBar] = {}
        symbols = list(dict.fromkeys(tickers))
        batch_fetch = getattr(self._sip_source, "fetch_daily_bars", None)
        use_batch = len(symbols) > 1 and callable(batch_fetch)
        session = start_session
        while session <= end_session_inclusive:
            failures: dict[str, AlpacaBarFailure] = {}
            for offset in range(0, len(symbols), MAX_BATCH_SYMBOLS):
                chunk = symbols[offset : offset + MAX_BATCH_SYMBOLS]
                batch_results = None
                acquired_at = None
                if use_batch:
                    assert callable(batch_fetch)
                    batch_results, acquired_at = self._fetch_sip_batch(
                        chunk, session, batch_fetch
                    )
                for ticker in chunk:
                    supplied = batch_results.get(ticker) if batch_results is not None else None
                    fetch_at = acquired_at if acquired_at is not None else self._now()
                    bar, failure, _ = self._fetch(
                        ticker,
                        session,
                        fetch_at,
                        timedelta(hours=24),
                        supplied_result=supplied,
                        acquired_at=fetch_at,
                    )
                    if failure is not None:
                        failures[ticker] = failure
                    else:
                        assert bar is not None
                        bars[(ticker, session)] = bar
            if failures:
                raise SIPPriceError(failures, session)
            if session == end_session_inclusive:
                break
            session = next_session(session)
        return bars

    @_sip_acquisition
    def resolve_candidate_daily_bars(
        self,
        tickers: list[str],
        session: date,
        processed_at: datetime,
        max_age: timedelta,
    ) -> CandidateBarResolution:
        bars: dict[tuple[str, date], MarketBar] = {}
        attempts: list[CandidateBarAttempt] = []
        failures: set[str] = set()
        local_failures: dict[str, str] = {}
        symbols = list(dict.fromkeys(tickers))
        batch_fetch = getattr(self._sip_source, "fetch_daily_bars", None)
        use_batch = len(symbols) > 1 and callable(batch_fetch)
        for offset in range(0, len(symbols), MAX_BATCH_SYMBOLS):
            chunk = symbols[offset : offset + MAX_BATCH_SYMBOLS]
            batch_results = None
            acquired_at = None
            if use_batch:
                assert callable(batch_fetch)
                batch_results, acquired_at = self._fetch_sip_batch(
                    chunk, session, batch_fetch
                )
            for ticker in chunk:
                fetch_at = acquired_at
                result = batch_results.get(ticker) if batch_results is not None else None
                if result is None and not use_batch:
                    fetch_at = self._now()
                    if fetch_at.tzinfo is None or fetch_at.utcoffset() is None:
                        raise BarValidationError("now must return a timezone-aware datetime")
                    try:
                        result = self._sip_source.fetch_daily_bar(
                            ticker, session, now=fetch_at
                        )
                    except (TimeoutError, ConnectionError):
                        result = AlpacaDailyBarResult(
                            None,
                            AlpacaBarFailure.TRANSPORT_ERROR,
                            reason_code="transport_error",
                        )
                if (
                    batch_results is not None
                    and ticker in batch_results
                    and not isinstance(result, AlpacaDailyBarResult)
                ):
                    result = AlpacaDailyBarResult(
                        None, AlpacaBarFailure.INVALID_RESPONSE, reason_code="invalid_response"
                    )
                bar, failure, fetched_at = self._fetch(
                    ticker,
                    session,
                    processed_at,
                    max_age,
                    supplied_result=result,
                    acquired_at=fetch_at,
                )
                error = f"{failure.value} {ticker}/{session}" if failure else None
                if failure and result is not None and result.reason_code is not None:
                    prefix = failure.value
                    if result.reason_code == "missing_data":
                        prefix = "missing"
                    elif failure in {
                        AlpacaBarFailure.TRANSPORT_ERROR,
                        AlpacaBarFailure.HTTP_ERROR,
                        AlpacaBarFailure.MISSING_CREDENTIALS,
                    }:
                        prefix = "provider_error"
                    elif failure == AlpacaBarFailure.SESSION_NOT_READY:
                        prefix = "pre-close"
                    details = f"failure={failure.value};reason={result.reason_code};attempts={result.attempts}"
                    if result.http_status is not None:
                        details += f";http_status={result.http_status}"
                    error = f"{prefix} {ticker}/{session} [{details}]"
                attempts.append(
                    CandidateBarAttempt(
                        ticker,
                        session,
                        1,
                        SIP_SOURCE,
                        fetched_at,
                        bar.open if bar else None,
                        bar.high if bar else None,
                        bar.low if bar else None,
                        bar.close if bar else None,
                        error,
                    )
                )
                if bar is not None:
                    bars[(ticker, session)] = bar
                else:
                    failures.add(ticker)
                    if (
                        isinstance(result, AlpacaDailyBarResult)
                        and result.failure == AlpacaBarFailure.INVALID_RESPONSE
                        and result.reason_code == "missing_data"
                        and result.response_symbol == ticker
                        and result.row_count == 0
                        and result.pagination_complete is True
                        and result.request_start == datetime.combine(session, datetime.min.time(), _ET)
                    ):
                        local_failures[ticker] = "missing_data"
        return CandidateBarResolution(
            bars,
            tuple(attempts),
            frozenset(),
            frozenset(failures),
            local_failures,
        )

    @_sip_acquisition
    def fetch_liquidity_metrics(
        self,
        tickers: list[str],
        end_session: date,
        *,
        lookback_sessions: int = LIQUIDITY_LOOKBACK_SESSIONS,
        now: datetime | None = None,
    ) -> LiquidityCheckResult | None:
        fetch_fn = getattr(self._sip_source, "fetch_liquidity_metrics", None)
        if not callable(fetch_fn):
            return None
        acquired_at = now if now is not None else self._now()
        if acquired_at.tzinfo is None or acquired_at.utcoffset() is None:
            raise BarValidationError("now must return a timezone-aware datetime")
        try:
            result = fetch_fn(
                tickers,
                end_session,
                lookback_sessions=lookback_sessions,
                now=acquired_at,
            )
            if not isinstance(result, LiquidityCheckResult):
                return LiquidityCheckResult(metrics={}, provider_outage=True)
            return result
        except (TimeoutError, ConnectionError, SourceFetchError):
            return LiquidityCheckResult(metrics={}, provider_outage=True)

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        return self._actions_source.get_corporate_actions(tickers, session)

    def enrich_dividend_payment_terms(
        self,
        actions: list[CorporateAction] | tuple[CorporateAction, ...],
        *,
        session: date | None = None,
    ) -> list[CorporateAction]:
        enrich = getattr(self._actions_source, "enrich_dividend_payment_terms", None)
        if not enrich:
            return list(actions)
        if session is not None and _accepts_session_kwarg(enrich):
            return enrich(actions, session=session)
        return enrich(actions)

    def get_total_return_closes(
        self,
        symbols: list[str],
        start_session: date,
        end_session_inclusive: date,
    ) -> dict[tuple[str, date], AdjustedClose]:
        """Declared Yahoo adjusted series; raw SIP close is not a total return."""
        return self._actions_source.get_total_return_closes(
            symbols, start_session, end_session_inclusive
        )


def build_price_source(config: Mapping[str, object] | object) -> PriceSource:
    """Build the current raw SIP policy; alternate raw providers fail visibly."""
    if hasattr(config, "paper_ledger") and not isinstance(config, Mapping):
        version = getattr(config.paper_ledger, "pricing_version", SIP_PRICING_VERSION)
    elif isinstance(config, Mapping):
        ar = config.get("autoresearch", {})
        ar_map = ar if isinstance(ar, Mapping) else {}
        pl = ar_map.get("paper_ledger", {})
        pl_map = pl if isinstance(pl, Mapping) else {}
        version = pl_map.get("pricing_version", SIP_PRICING_VERSION)
    else:
        raise TypeError("config must be a mapping or GenerationConfig")
    if version == SIP_PRICING_VERSION:
        return AlpacaSIPPriceSource()
    raise ValueError("unsupported pricing_version")


def _session_date(value: object) -> date:
    return pd.Timestamp(value).date()


def _session_row_position(frame: pd.DataFrame, session: date) -> int:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise CorporateActionValidationError(f"missing action evidence for {session}")
    matches: list[int] = []
    for pos, ts in enumerate(frame.index):
        if pd.isna(ts):
            raise CorporateActionValidationError(f"invalid action index for {session}")
        try:
            row_date = _session_date(ts)
        except (TypeError, ValueError) as exc:
            raise CorporateActionValidationError(
                f"invalid action index for {session}"
            ) from exc
        if row_date == session:
            matches.append(pos)
    if not matches:
        raise CorporateActionValidationError(f"missing action evidence for {session}")
    if len(matches) > 1:
        raise CorporateActionValidationError(
            f"ambiguous duplicate action rows for {session}"
        )
    return matches[0]


def _frame_value_at(
    frame: pd.DataFrame,
    field: str,
    yf_ticker: str,
    original_ticker: str,
    row_pos: int,
    session: date,
) -> object:
    if isinstance(frame.columns, pd.MultiIndex):
        for ticker in (yf_ticker, original_ticker):
            key = (field, ticker)
            col_positions = [
                pos for pos, col_key in enumerate(frame.columns) if col_key == key
            ]
            if len(col_positions) > 1:
                raise CorporateActionValidationError(
                    f"ambiguous duplicate action column {original_ticker}/{session} {field}"
                )
            if col_positions:
                return frame.iloc[row_pos, col_positions[0]]
        return None
    col_positions = [
        pos for pos, col_key in enumerate(frame.columns) if col_key == field
    ]
    if len(col_positions) > 1:
        raise CorporateActionValidationError(
            f"ambiguous duplicate action column {original_ticker}/{session} {field}"
        )
    if col_positions:
        return frame.iloc[row_pos, col_positions[0]]
    return None


def _frame_value(
    frame: pd.DataFrame,
    field: str,
    yf_ticker: str,
    original_ticker: str,
    index: object,
) -> object:
    if index not in frame.index:
        return None
    if isinstance(frame.columns, pd.MultiIndex):
        for ticker in (yf_ticker, original_ticker):
            key = (field, ticker)
            if key in frame.columns:
                return frame.loc[index, key]
        return None
    if field in frame.columns:
        return frame.loc[index, field]
    return None


def _require_flat_frame_provenance(
    frame: pd.DataFrame, normalized_tickers: list[str]
) -> None:
    if (
        not isinstance(frame.columns, pd.MultiIndex)
        and len(set(normalized_tickers)) != 1
    ):
        raise BarValidationError(
            "ambiguous flat columns for multiple requested tickers"
        )


def _decimal_bar_value(
    value: object, ticker: str, session: date, field: str
) -> Decimal:
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BarValidationError(f"invalid {ticker}/{session} {field}") from exc
    if not decimal_value.is_finite():
        raise BarValidationError(f"invalid {ticker}/{session} {field}")
    return decimal_value


def _decimal_positive_price(
    value: object, ticker: str, session: date, field: str
) -> Decimal:
    decimal_value = _decimal_bar_value(value, ticker, session, field)
    if decimal_value <= 0:
        raise BarValidationError(f"invalid {ticker}/{session} {field}")
    return decimal_value


def _optional_action_decimal(
    value: object, ticker: str, session: date, field: str
) -> Decimal | None:
    if value is None or pd.isna(value):
        raise CorporateActionValidationError(
            f"missing action evidence {ticker}/{session} {field}"
        )
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CorporateActionValidationError(
            f"invalid {ticker}/{session} {field}"
        ) from exc
    if not decimal_value.is_finite() or decimal_value == 0:
        if decimal_value == 0:
            return None
        raise CorporateActionValidationError(f"invalid {ticker}/{session} {field}")
    return decimal_value
