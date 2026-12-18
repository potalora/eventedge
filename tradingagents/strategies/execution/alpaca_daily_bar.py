"""Read-only, fail-closed historical SIP evidence for an exact US equity session.

Only this adapter's explicit SIP/raw request is trusted. Transient transport
failures use the common bounded request policy; malformed prices are terminal.
The adapter has no alternative-feed, trading or persistence path.

Provider contract:
https://docs.alpaca.markets/us/reference/stockbarsingle-1
https://docs.alpaca.markets/us/docs/market-data-faq
"""

from __future__ import annotations

import os
import re
import json
import statistics
import time as clock_time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from functools import partial
from typing import Callable
from zoneinfo import ZoneInfo

import pandas as pd

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline, provider_budget, provider_request,
    provider_timeout, read_bounded_response,
)
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.trading_calendar import (
    is_session,
    previous_session,
    session_close,
)

SOURCE = "alpaca-sip-1d-raw"
FEED = "sip"
ADJUSTMENT = "raw"
TIMEFRAME = "1Day"
HISTORICAL_DELAY = timedelta(minutes=15)
REQUEST_TIMEOUT = (5.0, 20.0)  # connect/read, clipped to remaining budget
_ET = ZoneInfo("America/New_York")
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,15}\Z")
MAX_BATCH_SYMBOLS = 100
MAX_HISTORY_BATCH_SYMBOLS = 50
MAX_BATCH_PAGES = 128
MAX_BATCH_ROWS = 10000
MAX_BATCH_BYTES = 8 * 1024 * 1024
_VALID_ADJUSTMENTS = frozenset({"raw", "split", "dividend", "all"})
MIN_EARNINGS_PRICE = Decimal("5.00")
MIN_EARNINGS_MEDIAN_20D_DOLLAR_VOL = Decimal("1000000")
MIN_EARNINGS_ACTIVE_BARS = 19
LIQUIDITY_LOOKBACK_SESSIONS = 20
_DIAGNOSTIC_REASONS = frozenset({
    "timeout", "transport_error", "http_error", "provider_error", "invalid_response",
    "missing_data", "invalid_request", "missing_credentials", "session_not_ready",
})


class AlpacaBarFailure(str, Enum):
    INVALID_REQUEST = "invalid_request"
    MISSING_CREDENTIALS = "missing_credentials"
    SESSION_NOT_READY = "session_not_ready"
    TRANSPORT_ERROR = "transport_error"
    HTTP_ERROR = "http_error"
    INVALID_RESPONSE = "invalid_response"


@dataclass(frozen=True)
class AlpacaDailyBarResult:
    """Credential-free normalized evidence, with exactly one bar or failure."""

    bar: MarketBar | None
    failure: AlpacaBarFailure | None
    request_start: datetime | None = None
    request_end: datetime | None = None
    bar_timestamp: datetime | None = None
    feed: str = FEED
    adjustment: str = ADJUSTMENT
    timeframe: str = TIMEFRAME
    response_symbol: str | None = None
    row_count: int | None = None
    pagination_complete: bool = False
    # Optional new-acquisition diagnostics. Historical recovery records keep
    # their existing ten fields and validation_error strings unchanged.
    reason_code: str | None = None
    http_status: int | None = None
    attempts: int = 0

    def __post_init__(self) -> None:
        if (self.bar is None) == (self.failure is None):
            raise ValueError("exactly one bar or failure is required")
        if self.reason_code is not None and self.reason_code not in _DIAGNOSTIC_REASONS:
            raise ValueError("invalid safe SIP diagnostic")
        if self.http_status is not None and (
            type(self.http_status) is not int or not 100 <= self.http_status <= 599
        ):
            raise ValueError("invalid safe SIP HTTP status")
        if type(self.attempts) is not int or not 0 <= self.attempts <= 5:
            raise ValueError("invalid safe SIP attempt count")


@dataclass(frozen=True)
class LiquidityMetrics:
    """Trailing-window SIP liquidity summary for one normalized symbol."""

    ticker: str
    active_bars: int
    window_sessions: int
    latest_close: Decimal | None
    median_dollar_volume: Decimal | None

    def passes_liquidity_gate(
        self,
        *,
        min_price: Decimal = MIN_EARNINGS_PRICE,
        min_median_dollar_volume: Decimal = MIN_EARNINGS_MEDIAN_20D_DOLLAR_VOL,
        min_active_bars: int = MIN_EARNINGS_ACTIVE_BARS,
    ) -> bool:
        return (
            self.active_bars >= min_active_bars
            and self.latest_close is not None
            and self.latest_close.is_finite()
            and self.latest_close >= min_price
            and self.median_dollar_volume is not None
            and self.median_dollar_volume.is_finite()
            and self.median_dollar_volume >= min_median_dollar_volume
        )


@dataclass(frozen=True)
class LiquidityCheckResult:
    """Batched SIP liquidity pre-filter output with explicit outage state."""

    metrics: Mapping[str, LiquidityMetrics]
    provider_outage: bool = False


@dataclass(frozen=True)
class CloseHistoryResult:
    """Batched SIP close-history output separating outages from missing symbols."""

    closes: dict[str, pd.DataFrame]
    missing: tuple[str, ...]
    provider_outage: bool = False


def _price(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("invalid price")
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("invalid price")
    return result


def _validate_activity(row: dict) -> None:
    """Require actual stock-bar activity, without a minimum liquidity rule.

    Alpaca's stock aggregation contract increments volume and trade count
    together and emits bars only with nonzero OHLC and volume. A flat price
    may be valid; zero-activity provider rows cannot establish this session's
    traded execution/mark price. No VWAP or arbitrary size threshold is used.
    https://docs.alpaca.markets/us/docs/market-data-faq#how-are-bars-aggregated
    """
    _price(row["v"])
    if type(row["n"]) is not int or row["n"] <= 0:
        raise ValueError("invalid stock bar activity")


from tradingagents.strategies.data_sources.http_client import httpx_request


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for field, value in pairs:
        if field in result:
            raise ValueError("duplicate response field")
        result[field] = value
    return result


class AlpacaHistoricalSIPSource:
    """Validated historical observations; credentials come from env."""

    def __init__(self, *, get: Callable | None = None) -> None:
        self._get = get or partial(httpx_request, "GET")

    def fetch_daily_bars(
        self, tickers: list[str], session: date, *, now: datetime | None = None,
    ) -> dict[str, AlpacaDailyBarResult]:
        """Collect an exact-symbol SIP batch before publishing any observations.

        The documented multi-stock endpoint can omit symbols with no data.
        Pagination must complete globally; malformed known-symbol rows fail
        only that symbol. Unknown identities and incomplete pagination invalidate
        the whole batch. Every page consumes the same acquisition deadline.
        https://docs.alpaca.markets/us/reference/stockbars
        """
        if current_provider_deadline("alpaca") is None:
            with provider_budget("alpaca", clock_time.monotonic() + 300):
                return self.fetch_daily_bars(tickers, session, now=now)
        symbols = list(dict.fromkeys(tickers))
        fetched_at = now if now is not None else datetime.now(timezone.utc)
        start = end = None

        def fail_all(reason, reason_code, *, http_status=None, attempts=0):
            return {symbol: AlpacaDailyBarResult(
                None, reason, start, end, reason_code=reason_code,
                http_status=http_status, attempts=attempts,
            ) for symbol in symbols}

        try:
            if (
                not symbols or len(symbols) > MAX_BATCH_SYMBOLS
                or any(not isinstance(symbol, str) or _SYMBOL.fullmatch(symbol) is None for symbol in symbols)
                or type(session) is not date
                or not isinstance(fetched_at, datetime) or fetched_at.tzinfo is None
                or fetched_at.utcoffset() is None
            ):
                raise ValueError("invalid request")
            close_at = session_close(session)
            start = datetime.combine(session, time.min, _ET)
            next_midnight = datetime.combine(session + timedelta(days=1), time.min, _ET)
            end = min(fetched_at - HISTORICAL_DELAY, next_midnight - timedelta(microseconds=1))
        except (ValueError, TypeError, OverflowError):
            return fail_all(AlpacaBarFailure.INVALID_REQUEST, "invalid_request")
        if fetched_at < close_at + HISTORICAL_DELAY:
            return fail_all(AlpacaBarFailure.SESSION_NOT_READY, "session_not_ready")
        key = os.environ.get("ALPACA_API_KEY", "").strip()
        secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
        if not key or not secret:
            return fail_all(AlpacaBarFailure.MISSING_CREDENTIALS, "missing_credentials")

        params = {
            "symbols": ",".join(symbols), "feed": FEED, "adjustment": ADJUSTMENT,
            "timeframe": TIMEFRAME, "start": start.isoformat(), "end": end.isoformat(),
            "asof": "-", "currency": "USD", "sort": "asc", "limit": 201,
        }
        rows = {symbol: [] for symbol in symbols}
        invalid_symbols = set()
        seen_tokens = set()
        token = None
        total_bytes = total_rows = 0

        for _ in range(MAX_BATCH_PAGES):
            response = None
            try:
                response = provider_request(
                    "alpaca", "GET", "https://data.alpaca.markets/v2/stocks/bars",
                    operation="raw_daily_bars", transport=self._get,
                    params={**params, **({"page_token": token} if token is not None else {})},
                    headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
                    timeout=REQUEST_TIMEOUT, allow_redirects=False, stream=True,
                )
                provider_timeout("alpaca")
                if response.status_code != 200:
                    return fail_all(
                        AlpacaBarFailure.HTTP_ERROR,
                        "http_error",
                        http_status=response.status_code,
                        attempts=1,
                    )
                content = read_bounded_response(
                    response, provider="alpaca", max_bytes=MAX_BATCH_BYTES - total_bytes,
                )
                total_bytes += len(content)
                provider_timeout("alpaca")
                payload = json.loads(content, parse_float=Decimal, object_pairs_hook=_unique_json_fields)
                provider_timeout("alpaca")
                if (
                    not isinstance(payload, dict) or not isinstance(payload.get("bars"), dict)
                    or "next_page_token" not in payload
                    or any(symbol not in rows for symbol in payload["bars"])
                ):
                    raise ValueError("invalid batch envelope")
                next_token = payload["next_page_token"]
                if next_token is not None and (
                    not isinstance(next_token, str) or not next_token or len(next_token) > 1024
                    or next_token in seen_tokens
                ):
                    raise ValueError("invalid pagination")
                for symbol, page_rows in payload["bars"].items():
                    if not isinstance(page_rows, list):
                        invalid_symbols.add(symbol)
                        continue
                    total_rows += len(page_rows)
                    if total_rows > MAX_BATCH_ROWS:
                        raise ValueError("batch row limit")
                    # More than one row is already a per-symbol failure. Keep
                    # only enough rows to prove that fact, not full vendor data.
                    rows[symbol].extend(page_rows[:max(0, 2 - len(rows[symbol]))])
                if next_token is None:
                    break
                seen_tokens.add(next_token)
                token = next_token
            except SourceFetchError as error:
                if error.reason_code == "invalid_response":
                    return fail_all(AlpacaBarFailure.INVALID_RESPONSE, "invalid_response")
                return fail_all(
                    AlpacaBarFailure.HTTP_ERROR if error.http_status is not None else AlpacaBarFailure.TRANSPORT_ERROR,
                    error.reason_code, http_status=error.http_status, attempts=error.attempts,
                )
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
                return fail_all(AlpacaBarFailure.INVALID_RESPONSE, "invalid_response")
            except Exception:
                return fail_all(AlpacaBarFailure.TRANSPORT_ERROR, "transport_error")
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass  # Cleanup cannot replace validated data or leak provider text.
        else:
            return fail_all(AlpacaBarFailure.INVALID_RESPONSE, "invalid_response")

        try:
            provider_timeout("alpaca")
        except SourceFetchError:
            return fail_all(AlpacaBarFailure.TRANSPORT_ERROR, "timeout")
        results = {}
        for symbol in symbols:
            symbol_rows = rows[symbol]
            if symbol not in invalid_symbols and not symbol_rows:
                results[symbol] = AlpacaDailyBarResult(
                    None, AlpacaBarFailure.INVALID_RESPONSE, start, end,
                    response_symbol=symbol, row_count=0, pagination_complete=True, reason_code="missing_data",
                )
                continue
            try:
                if symbol in invalid_symbols or len(symbol_rows) != 1:
                    raise ValueError("invalid symbol rows")
                row = symbol_rows[0]
                if not isinstance(row, dict) or not isinstance(row.get("t"), str):
                    raise ValueError("invalid row")
                stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                if stamp.tzinfo is None or stamp.utcoffset() is None or stamp != start:
                    raise ValueError("invalid timestamp")
                _validate_activity(row)
                op, high, low, close = (_price(row[field]) for field in ("o", "h", "l", "c"))
                if high < max(op, close) or low > min(op, close) or high < low:
                    raise ValueError("incoherent prices")
                results[symbol] = AlpacaDailyBarResult(
                    MarketBar(symbol, session, op, high, low, close, SOURCE, fetched_at, False),
                    None, start, end, stamp, response_symbol=symbol, row_count=1, pagination_complete=True,
                )
            except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError):
                results[symbol] = AlpacaDailyBarResult(
                    None, AlpacaBarFailure.INVALID_RESPONSE, start, end, reason_code="invalid_response",
                )
        try:
            provider_timeout("alpaca")
        except SourceFetchError:
            return fail_all(AlpacaBarFailure.TRANSPORT_ERROR, "timeout")
        return results

    def fetch_daily_bar(
        self, ticker: str, session: date, *, now: datetime | None = None
    ) -> AlpacaDailyBarResult:
        """Fetch one validated SIP daily bar by delegating to fetch_daily_bars."""
        if not isinstance(ticker, str):
            return AlpacaDailyBarResult(None, AlpacaBarFailure.INVALID_REQUEST, reason_code="invalid_request")
        return self.fetch_daily_bars([ticker], session, now=now)[ticker]

    def fetch_liquidity_metrics(
        self,
        tickers: list[str],
        end_session: date,
        *,
        lookback_sessions: int = LIQUIDITY_LOOKBACK_SESSIONS,
        now: datetime | None = None,
    ) -> LiquidityCheckResult:
        """Fetch trailing XNYS-session SIP bars to compute liquidity metrics.

        Malformed symbols are isolated immediately with zero active bars so
        they never poison valid symbols in the same batch. Per-symbol malformed
        or inactive rows isolate only that symbol when envelope and pagination
        are valid. Transport/HTTP/auth/envelope/pagination/readiness failures
        surface ``provider_outage=True``.
        """
        if current_provider_deadline("alpaca") is None:
            with provider_budget("alpaca", clock_time.monotonic() + 300):
                return self.fetch_liquidity_metrics(
                    tickers,
                    end_session,
                    lookback_sessions=lookback_sessions,
                    now=now,
                )

        fetched_at = now if now is not None else datetime.now(timezone.utc)
        try:
            if (
                type(lookback_sessions) is not int
                or lookback_sessions <= 0
                or type(end_session) is not date
                or not isinstance(fetched_at, datetime)
                or fetched_at.tzinfo is None
                or fetched_at.utcoffset() is None
            ):
                raise ValueError("invalid liquidity request")
            close_at = session_close(end_session)
            sessions_list = [end_session]
            cur = end_session
            for _ in range(lookback_sessions - 1):
                cur = previous_session(cur)
                sessions_list.append(cur)
            expected_sessions = frozenset(sessions_list)
            start_session = min(expected_sessions)
            start = datetime.combine(start_session, time.min, _ET)
            next_midnight = datetime.combine(end_session + timedelta(days=1), time.min, _ET)
            end = min(
                fetched_at - HISTORICAL_DELAY,
                next_midnight - timedelta(microseconds=1),
            ).astimezone(_ET)
        except (ValueError, TypeError, OverflowError):
            return LiquidityCheckResult(metrics={}, provider_outage=True)

        metrics: dict[str, LiquidityMetrics] = {}
        valid_symbols: list[str] = []
        seen_valid: set[str] = set()
        for raw in tickers:
            if raw is None:
                continue
            sym = str(raw).strip().upper()
            if not sym:
                continue
            if _SYMBOL.fullmatch(sym) is None:
                metrics[sym] = LiquidityMetrics(sym, 0, lookback_sessions, None, None)
                continue
            if sym not in seen_valid:
                seen_valid.add(sym)
                valid_symbols.append(sym)

        if not valid_symbols:
            return LiquidityCheckResult(metrics=metrics, provider_outage=False)

        if fetched_at < close_at + HISTORICAL_DELAY:
            return LiquidityCheckResult(metrics={}, provider_outage=True)
        key = os.environ.get("ALPACA_API_KEY", "").strip()
        secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
        if not key or not secret:
            return LiquidityCheckResult(metrics={}, provider_outage=True)

        for offset in range(0, len(valid_symbols), MAX_BATCH_SYMBOLS):
            chunk = valid_symbols[offset : offset + MAX_BATCH_SYMBOLS]
            params = {
                "symbols": ",".join(chunk),
                "feed": FEED,
                "adjustment": ADJUSTMENT,
                "timeframe": TIMEFRAME,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "asof": "-",
                "currency": "USD",
                "sort": "asc",
                "limit": MAX_BATCH_ROWS,
            }
            rows: dict[str, list[object]] = {symbol: [] for symbol in chunk}
            invalid_symbols: set[str] = set()
            seen_tokens: set[str] = set()
            token: str | None = None
            total_bytes = 0
            total_rows = 0
            row_limit = max(MAX_BATCH_ROWS, len(chunk) * lookback_sessions * 2)

            for _ in range(MAX_BATCH_PAGES):
                response = None
                try:
                    response = provider_request(
                        "alpaca",
                        "GET",
                        "https://data.alpaca.markets/v2/stocks/bars",
                        operation="liquidity_bars",
                        transport=self._get,
                        params={
                            **params,
                            **({"page_token": token} if token is not None else {}),
                        },
                        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
                        timeout=REQUEST_TIMEOUT,
                        allow_redirects=False,
                        stream=True,
                    )
                    provider_timeout("alpaca")
                    if response.status_code != 200:
                        return LiquidityCheckResult(metrics={}, provider_outage=True)
                    content = read_bounded_response(
                        response,
                        provider="alpaca",
                        max_bytes=MAX_BATCH_BYTES - total_bytes,
                    )
                    total_bytes += len(content)
                    provider_timeout("alpaca")
                    payload = json.loads(
                        content, parse_float=Decimal, object_pairs_hook=_unique_json_fields
                    )
                    provider_timeout("alpaca")
                    if (
                        not isinstance(payload, dict)
                        or not isinstance(payload.get("bars"), dict)
                        or "next_page_token" not in payload
                        or any(symbol not in rows for symbol in payload["bars"])
                    ):
                        raise ValueError("invalid batch envelope")
                    next_token = payload["next_page_token"]
                    if next_token is not None and (
                        not isinstance(next_token, str)
                        or not next_token
                        or len(next_token) > 1024
                        or next_token in seen_tokens
                    ):
                        raise ValueError("invalid pagination")
                    for symbol, page_rows in payload["bars"].items():
                        if not isinstance(page_rows, list):
                            invalid_symbols.add(symbol)
                            continue
                        total_rows += len(page_rows)
                        if total_rows > row_limit:
                            raise ValueError("batch row limit")
                        rows[symbol].extend(page_rows)
                    if next_token is None:
                        break
                    seen_tokens.add(next_token)
                    token = next_token
                except Exception:
                    return LiquidityCheckResult(metrics={}, provider_outage=True)
                finally:
                    if response is not None:
                        try:
                            response.close()
                        except Exception:
                            pass
            else:
                return LiquidityCheckResult(metrics={}, provider_outage=True)

            try:
                provider_timeout("alpaca")
            except SourceFetchError:
                return LiquidityCheckResult(metrics={}, provider_outage=True)

            for symbol in chunk:
                if symbol in invalid_symbols or not rows[symbol]:
                    metrics[symbol] = LiquidityMetrics(
                        symbol, 0, lookback_sessions, None, None
                    )
                    continue
                per_session: dict[date, tuple[Decimal, Decimal]] = {}
                symbol_corrupt = False
                for row in rows[symbol]:
                    try:
                        if not isinstance(row, dict) or not isinstance(row.get("t"), str):
                            raise ValueError("invalid row")
                        stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                        if stamp.tzinfo is None or stamp.utcoffset() is None:
                            raise ValueError("naive timestamp")
                        local_stamp = stamp.astimezone(_ET)
                        bar_session = local_stamp.date()
                        if local_stamp != datetime.combine(bar_session, time.min, _ET):
                            raise ValueError("invalid bar timestamp")
                        if bar_session not in expected_sessions:
                            continue
                        if bar_session in per_session:
                            continue
                        raw_v = row.get("v")
                        raw_n = row.get("n")
                        if (
                            (not isinstance(raw_v, bool) and raw_v == 0)
                            or (not isinstance(raw_n, bool) and raw_n == 0)
                        ):
                            continue
                        _validate_activity(row)
                        close = _price(row["c"])
                        vol = _price(row["v"])
                        dollar_vol = close * vol
                        if not dollar_vol.is_finite() or dollar_vol <= 0:
                            raise ValueError("invalid dollar volume")
                        per_session[bar_session] = (close, dollar_vol)
                    except (
                        ValueError,
                        TypeError,
                        KeyError,
                        InvalidOperation,
                        OverflowError,
                    ):
                        symbol_corrupt = True
                        break
                if symbol_corrupt or not per_session:
                    metrics[symbol] = LiquidityMetrics(
                        symbol, 0, lookback_sessions, None, None
                    )
                else:
                    latest_session = max(per_session)
                    latest_close = per_session[latest_session][0]
                    dollar_vols = [dv for _, dv in per_session.values()]
                    median_dv = statistics.median(dollar_vols)
                    if not isinstance(median_dv, Decimal):
                        median_dv = Decimal(str(median_dv))
                    metrics[symbol] = LiquidityMetrics(
                        ticker=symbol,
                        active_bars=len(per_session),
                        window_sessions=lookback_sessions,
                        latest_close=latest_close,
                        median_dollar_volume=median_dv,
                    )

        try:
            provider_timeout("alpaca")
        except SourceFetchError:
            return LiquidityCheckResult(metrics={}, provider_outage=True)
        return LiquidityCheckResult(metrics=metrics, provider_outage=False)

    def fetch_close_history(
        self,
        tickers: Sequence[str],
        start: date,
        end: date,
        *,
        adjustment: str = "split",
        now: datetime | None = None,
    ) -> CloseHistoryResult:
        """Fetch multi-session SIP close history in <=50-symbol paginated batches.

        Returns per-symbol DataFrames indexed by ascending session date with a
        finite positive ``Close`` float column (plus exact ``Decimal`` closes
        and ``fetched_at`` in ``df.attrs``). Transport, auth, readiness,
        envelope, or pagination errors surface ``provider_outage=True``;
        absent or corrupt individual symbols are isolated in ``missing``.
        """
        if current_provider_deadline("alpaca") is None:
            with provider_budget("alpaca", clock_time.monotonic() + 300):
                return self.fetch_close_history(
                    tickers, start, end, adjustment=adjustment, now=now
                )

        fetched_at = now if now is not None else datetime.now(timezone.utc)
        requested: list[str] = []
        valid_symbols: list[str] = []
        missing_symbols: list[str] = []
        seen: set[str] = set()
        for raw in tickers:
            if raw is None:
                continue
            sym = str(raw).strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            requested.append(sym)
            if _SYMBOL.fullmatch(sym) is None:
                missing_symbols.append(sym)
            else:
                valid_symbols.append(sym)

        try:
            if (
                adjustment not in _VALID_ADJUSTMENTS
                or type(start) is not date
                or type(end) is not date
                or start > end
                or not isinstance(fetched_at, datetime)
                or fetched_at.tzinfo is None
                or fetched_at.utcoffset() is None
            ):
                raise ValueError("invalid close history request")
            effective_end_session = end if is_session(end) else previous_session(end)
            close_at = session_close(effective_end_session)
            start_dt = datetime.combine(start, time.min, _ET)
            next_midnight = datetime.combine(end + timedelta(days=1), time.min, _ET)
            end_dt = min(
                fetched_at - HISTORICAL_DELAY,
                next_midnight - timedelta(microseconds=1),
            ).astimezone(_ET)
        except (ValueError, TypeError, OverflowError):
            return CloseHistoryResult(
                closes={}, missing=tuple(requested), provider_outage=True
            )

        if not valid_symbols:
            return CloseHistoryResult(
                closes={}, missing=tuple(missing_symbols), provider_outage=False
            )

        if fetched_at < close_at + HISTORICAL_DELAY:
            return CloseHistoryResult(
                closes={}, missing=tuple(requested), provider_outage=True
            )

        key = os.environ.get("ALPACA_API_KEY", "").strip()
        secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
        if not key or not secret:
            return CloseHistoryResult(
                closes={}, missing=tuple(requested), provider_outage=True
            )

        closes: dict[str, pd.DataFrame] = {}
        span_days = max(1, (end - start).days + 1)

        for offset in range(0, len(valid_symbols), MAX_HISTORY_BATCH_SYMBOLS):
            chunk = valid_symbols[offset : offset + MAX_HISTORY_BATCH_SYMBOLS]
            params = {
                "symbols": ",".join(chunk),
                "feed": FEED,
                "adjustment": adjustment,
                "timeframe": TIMEFRAME,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "asof": "-",
                "currency": "USD",
                "sort": "asc",
                "limit": MAX_BATCH_ROWS,
            }
            rows: dict[str, list[object]] = {symbol: [] for symbol in chunk}
            invalid_symbols: set[str] = set()
            seen_tokens: set[str] = set()
            token: str | None = None
            total_bytes = 0
            total_rows = 0
            row_limit = max(MAX_BATCH_ROWS, len(chunk) * span_days * 2)

            for _ in range(MAX_BATCH_PAGES):
                response = None
                try:
                    response = provider_request(
                        "alpaca",
                        "GET",
                        "https://data.alpaca.markets/v2/stocks/bars",
                        operation="close_history",
                        transport=self._get,
                        params={
                            **params,
                            **({"page_token": token} if token is not None else {}),
                        },
                        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
                        timeout=REQUEST_TIMEOUT,
                        allow_redirects=False,
                        stream=True,
                    )
                    provider_timeout("alpaca")
                    if response.status_code != 200:
                        return CloseHistoryResult(
                            closes={}, missing=tuple(requested), provider_outage=True
                        )
                    content = read_bounded_response(
                        response,
                        provider="alpaca",
                        max_bytes=MAX_BATCH_BYTES - total_bytes,
                    )
                    total_bytes += len(content)
                    provider_timeout("alpaca")
                    payload = json.loads(
                        content,
                        parse_float=Decimal,
                        object_pairs_hook=_unique_json_fields,
                    )
                    provider_timeout("alpaca")
                    if (
                        not isinstance(payload, dict)
                        or not isinstance(payload.get("bars"), dict)
                        or "next_page_token" not in payload
                        or any(symbol not in rows for symbol in payload["bars"])
                    ):
                        raise ValueError("invalid batch envelope")
                    next_token = payload["next_page_token"]
                    if next_token is not None and (
                        not isinstance(next_token, str)
                        or not next_token
                        or len(next_token) > 1024
                        or next_token in seen_tokens
                    ):
                        raise ValueError("invalid pagination")
                    for symbol, page_rows in payload["bars"].items():
                        if not isinstance(page_rows, list):
                            invalid_symbols.add(symbol)
                            continue
                        total_rows += len(page_rows)
                        if total_rows > row_limit:
                            raise ValueError("batch row limit")
                        rows[symbol].extend(page_rows)
                    if next_token is None:
                        break
                    seen_tokens.add(next_token)
                    token = next_token
                except Exception:
                    return CloseHistoryResult(
                        closes={}, missing=tuple(requested), provider_outage=True
                    )
                finally:
                    if response is not None:
                        try:
                            response.close()
                        except Exception:
                            pass
            else:
                return CloseHistoryResult(
                    closes={}, missing=tuple(requested), provider_outage=True
                )

            try:
                provider_timeout("alpaca")
            except SourceFetchError:
                return CloseHistoryResult(
                    closes={}, missing=tuple(requested), provider_outage=True
                )

            for symbol in chunk:
                if symbol in invalid_symbols or not rows[symbol]:
                    missing_symbols.append(symbol)
                    continue
                per_session: dict[date, Decimal] = {}
                symbol_corrupt = False
                for row in rows[symbol]:
                    try:
                        if not isinstance(row, dict) or not isinstance(row.get("t"), str):
                            raise ValueError("invalid row")
                        stamp = datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                        if stamp.tzinfo is None or stamp.utcoffset() is None:
                            raise ValueError("naive timestamp")
                        local_stamp = stamp.astimezone(_ET)
                        bar_session = local_stamp.date()
                        if local_stamp != datetime.combine(bar_session, time.min, _ET):
                            raise ValueError("invalid bar timestamp")
                        if not (start <= bar_session <= end):
                            continue
                        if bar_session in per_session:
                            continue
                        close = _price(row["c"])
                        per_session[bar_session] = close
                    except (
                        ValueError,
                        TypeError,
                        KeyError,
                        InvalidOperation,
                        OverflowError,
                    ):
                        symbol_corrupt = True
                        break
                if symbol_corrupt or not per_session:
                    missing_symbols.append(symbol)
                    continue
                sorted_dates = sorted(per_session)
                frame = pd.DataFrame(
                    {"Close": [float(per_session[d]) for d in sorted_dates]},
                    index=pd.DatetimeIndex(
                        [pd.Timestamp(d) for d in sorted_dates], name="Date"
                    ),
                )
                frame.attrs["decimal_closes"] = dict(per_session)
                frame.attrs["fetched_at"] = fetched_at
                closes[symbol] = frame

        try:
            provider_timeout("alpaca")
        except SourceFetchError:
            return CloseHistoryResult(
                closes={}, missing=tuple(requested), provider_outage=True
            )
        return CloseHistoryResult(
            closes=closes, missing=tuple(missing_symbols), provider_outage=False
        )
