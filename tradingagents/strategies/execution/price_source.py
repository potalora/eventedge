"""Fail-closed market-data adapters for execution, marking, and benchmarks."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
import inspect
import json
import logging
import os
import time
from types import MappingProxyType
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

import pandas as pd

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
    provider_request,
    provider_timeout,
    read_bounded_response,
)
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
    CloseHistoryResult,
    LiquidityCheckResult,
    LiquidityMetrics,
    _unique_json_fields,
)
from tradingagents.strategies.ids import stable_id
from tradingagents.strategies.execution.models import CorporateAction, MarketBar
from tradingagents.strategies.trading_calendar import (
    exchange_date,
    is_session,
    next_session,
    previous_session,
    session_close,
)

logger = logging.getLogger(__name__)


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

    readiness_delay: timedelta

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

    def fetch_close_history(
        self,
        tickers: Sequence[str],
        start: date,
        end: date,
        *,
        adjustment: str = "split",
        now: datetime | None = None,
    ) -> CloseHistoryResult: ...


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
    *,
    prior_sessions: Mapping[str, date] | None = None,
) -> dict[tuple[str, date], AdjustedClose]:
    """Bind observations acquired together in one adjustment vintage."""
    default_prior = previous_session(session)
    pairs: dict[tuple[str, date], AdjustedClose] = {}
    for symbol in symbols:
        prior = (
            prior_sessions.get(symbol, default_prior)
            if prior_sessions is not None
            else default_prior
        )
        if prior >= session:
            raise BarValidationError(f"invalid paired benchmark anchor {symbol}/{prior}/{session}")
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
    *,
    prior_sessions: Mapping[str, date] | None = None,
) -> None:
    default_prior = previous_session(session)
    for symbol in symbols:
        prior = (
            prior_sessions.get(symbol, default_prior)
            if prior_sessions is not None
            else default_prior
        )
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


def _positive_action_decimal(
    value: object, ticker: str, session: date, field: str
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise CorporateActionValidationError(f"invalid {ticker}/{session} {field}")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CorporateActionValidationError(
            f"invalid {ticker}/{session} {field}"
        ) from exc
    if not dec.is_finite() or dec <= 0:
        raise CorporateActionValidationError(f"invalid {ticker}/{session} {field}")
    return dec


def _parse_iso_date_strict(value: object, field: str) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise CorporateActionValidationError(f"invalid {field}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CorporateActionValidationError(f"invalid {field}") from exc


class AlpacaCorporateActionsSource:
    """Authenticated Alpaca corporate-actions v1 and SIP total-return benchmark source.

    Covers ``get_corporate_actions``, ``enrich_dividend_payment_terms``, and
    ``get_total_return_closes`` with zero ``yfinance`` dependency.
    """

    SOURCE = "alpaca-corporate-actions-v1"
    BENCHMARK_SOURCE = "alpaca-sip-1d-all"
    BASE_URL = "https://data.alpaca.markets/v1/corporate-actions"
    MAX_PAGES = 32
    MAX_BYTES = 8 * 1024 * 1024
    MAX_SYMBOLS = 100
    REQUEST_TIMEOUT = (5.0, 20.0)

    def __init__(
        self,
        now: Callable[[], datetime] | None = None,
        *,
        sip_source: AlpacaHistoricalSIPSource | None = None,
        get: Callable | None = None,
        payment_terms_fetcher: Callable[..., dict] | None = None,
    ) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._sip_source = sip_source or AlpacaHistoricalSIPSource(get=get)
        self._get = get
        self._payment_terms_fetcher = payment_terms_fetcher

    def _fetch_corporate_actions_pages(
        self,
        *,
        symbols: Sequence[str],
        types: str,
        start: date,
        end: date,
        operation: str,
        max_pages: int = MAX_PAGES,
        custom_getter: Callable[..., dict] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Paginate Alpaca /v1/corporate-actions fail-closed under provider_request."""
        key = os.environ.get("ALPACA_API_KEY", "").strip()
        secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
        if not key or not secret:
            raise CorporateActionValidationError(
                "missing Alpaca credentials for corporate actions"
            )
        headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        expected_keys = ("cash_dividends", "forward_splits", "reverse_splits")
        collected: dict[str, list[dict[str, Any]]] = {k: [] for k in expected_keys}
        ordered = list(dict.fromkeys(symbols))

        def _run_chunks() -> dict[str, list[dict[str, Any]]]:
            for offset in range(0, len(ordered), self.MAX_SYMBOLS):
                chunk = ordered[offset : offset + self.MAX_SYMBOLS]
                base_params: dict[str, Any] = {
                    "symbols": ",".join(chunk),
                    "types": types,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "limit": 1000,
                    "sort": "asc",
                }
                token: str | None = None
                seen_tokens: set[str] = set()
                total_bytes = 0
                for _ in range(max_pages):
                    req_params = {
                        **base_params,
                        **({"page_token": token} if token is not None else {}),
                    }
                    if custom_getter is not None:
                        try:
                            payload = custom_getter(
                                self.BASE_URL,
                                params=req_params,
                                headers=headers,
                                timeout=5.0,
                            )
                        except Exception as exc:
                            raise CorporateActionValidationError(
                                f"Alpaca corporate actions fetch failed: {exc}"
                            ) from exc
                    else:
                        response = None
                        body_chunks: list[bytes] = []

                        def _read_body(resp: object) -> None:
                            body_chunks[:] = [
                                read_bounded_response(
                                    resp,
                                    provider="alpaca",
                                    max_bytes=self.MAX_BYTES - total_bytes,
                                )
                            ]

                        try:
                            response = provider_request(
                                "alpaca",
                                "GET",
                                self.BASE_URL,
                                operation=operation,
                                transport=self._get,
                                response_validator=_read_body,
                                params=req_params,
                                headers=headers,
                                timeout=self.REQUEST_TIMEOUT,
                                allow_redirects=False,
                                stream=True,
                            )
                            provider_timeout("alpaca")
                            if response.status_code != 200:
                                raise CorporateActionValidationError(
                                    f"Alpaca corporate actions HTTP {response.status_code}"
                                )
                            content = (
                                body_chunks[0]
                                if body_chunks
                                else read_bounded_response(
                                    response,
                                    provider="alpaca",
                                    max_bytes=self.MAX_BYTES - total_bytes,
                                )
                            )
                            total_bytes += len(content)
                            provider_timeout("alpaca")
                            payload = json.loads(
                                content,
                                parse_float=Decimal,
                                object_pairs_hook=_unique_json_fields,
                            )
                        except CorporateActionValidationError:
                            raise
                        except (
                            SourceFetchError,
                            ValueError,
                            TypeError,
                            KeyError,
                            OSError,
                            TimeoutError,
                            ConnectionError,
                            OverflowError,
                            RecursionError,
                        ) as exc:
                            raise CorporateActionValidationError(
                                f"Alpaca corporate actions fetch failed: {exc}"
                            ) from exc
                        finally:
                            if response is not None:
                                try:
                                    response.close()
                                except Exception:
                                    pass
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("corporate_actions"), dict
                    ):
                        raise CorporateActionValidationError(
                            "malformed Alpaca corporate actions envelope"
                        )
                    corp = payload["corporate_actions"]
                    for plural in expected_keys:
                        page_rows = corp.get(plural)
                        if page_rows is None:
                            continue
                        if not isinstance(page_rows, list) or not all(
                            isinstance(r, dict) for r in page_rows
                        ):
                            raise CorporateActionValidationError(
                                f"malformed Alpaca corporate actions {plural}"
                            )
                        collected[plural].extend(page_rows)
                    next_token = payload.get("next_page_token")
                    if next_token is None or next_token == "":
                        break
                    if (
                        not isinstance(next_token, str)
                        or len(next_token) > 1024
                        or next_token in seen_tokens
                    ):
                        raise CorporateActionValidationError(
                            "invalid Alpaca corporate actions pagination token"
                        )
                    seen_tokens.add(next_token)
                    token = next_token
                else:
                    raise CorporateActionValidationError(
                        "Alpaca corporate actions pagination exhausted"
                    )
            return collected

        if current_provider_deadline("alpaca") is None:
            with provider_budget("alpaca", time.monotonic() + 120):
                return _run_chunks()
        return _run_chunks()

    @staticmethod
    def _has_unsupported_dividend_flags(row: Mapping[str, object]) -> bool:
        return bool(
            row.get("due_bill_redemption_date")
            or row.get("due_bill_on_date")
            or row.get("due_bill_off_date")
            or row.get("sub_type")
        )

    @staticmethod
    def _is_usd_currency(currency: object) -> bool:
        if currency in (None, ""):
            return True
        return isinstance(currency, str) and currency.strip().upper() == "USD"

    @staticmethod
    def _parse_action_ex_date(
        row: Mapping[str, object], session: date, field_label: str
    ) -> date | None:
        """Parse ``ex_date``; skip unrelated rows where ``ex_date is None`` and ``process_date != session``."""
        raw_ex = row.get("ex_date")
        if raw_ex is None or raw_ex == "":
            raw_proc = row.get("process_date")
            if raw_proc is None or (isinstance(raw_proc, str) and not raw_proc.strip()):
                raise CorporateActionValidationError(
                    f"invalid {field_label}: missing both ex_date and process_date"
                )
            proc_date = _parse_iso_date_strict(raw_proc, f"{field_label}.process_date")
            if proc_date == session:
                raise CorporateActionValidationError(
                    f"invalid {field_label}: missing on process_date"
                )
            return None
        return _parse_iso_date_strict(raw_ex, field_label)

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        """Return verified split and cash-dividend terms for exactly *session*."""
        _validate_range(tickers, session, session)
        requested = list(dict.fromkeys(str(t).strip().upper() for t in tickers))
        requested_set = set(requested)
        # Alpaca filters process_date (not ex_date); widen end by 366d so
        # dividends with ex_date == session and later payable/process dates resolve.
        buckets = self._fetch_corporate_actions_pages(
            symbols=requested,
            types="cash_dividend,forward_split,reverse_split",
            start=session - timedelta(days=7),
            end=session + timedelta(days=366),
            operation="corporate_actions",
        )
        observed = self._fetched_at()
        late_payment = _is_late_payment_observation(observed, session)
        actions: list[CorporateAction] = []

        # Aggregate same-(symbol, session) USD cash dividends (e.g. regular + special)
        # into one CorporateAction summing rate so dual dividends never collide in P0.
        div_groups: dict[str, list[tuple[Decimal, date | None, str | None, bool]]] = {}
        div_seen_ids: dict[str, set[str]] = {}
        for row in buckets["cash_dividends"]:
            raw_symbol = row.get("symbol")
            if not isinstance(raw_symbol, str) or not raw_symbol.strip():
                raise CorporateActionValidationError("missing symbol in cash_dividend")
            symbol = raw_symbol.strip().upper()
            ex_date = self._parse_action_ex_date(row, session, "cash_dividend.ex_date")
            if ex_date is None or ex_date != session:
                continue
            if symbol not in requested_set:
                raise CorporateActionValidationError(
                    f"unexpected cash_dividend symbol {symbol}/{session}"
                )
            if not self._is_usd_currency(row.get("currency")):
                raise CorporateActionValidationError(
                    f"non-USD cash dividend unsupported for {symbol}/{session}"
                )
            cash_per_share = _positive_action_decimal(
                row.get("rate"), symbol, session, "cash_dividend.rate"
            )
            raw_payable = row.get("payable_date")
            raw_id = row.get("id")
            parsed_payable: date | None = None
            if isinstance(raw_payable, str) and len(raw_payable) == 10:
                try:
                    cand = date.fromisoformat(raw_payable)
                except ValueError:
                    cand = None
                if cand is not None and cand >= session:
                    parsed_payable = cand
            clean_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
            if clean_id is not None:
                seen_ids = div_seen_ids.setdefault(symbol, set())
                if clean_id in seen_ids:
                    raise CorporateActionValidationError(
                        f"duplicate cash_dividend id {clean_id} for {symbol}/{session}"
                    )
                seen_ids.add(clean_id)
            unsupported = self._has_unsupported_dividend_flags(row)
            div_groups.setdefault(symbol, []).append(
                (cash_per_share, parsed_payable, clean_id, unsupported)
            )

        for symbol, group in div_groups.items():
            total_rate = sum((rate for rate, _, _, _ in group), Decimal("0"))
            payment_date: date | None = None
            payment_source: str | None = None
            payment_reference: str | None = None
            payment_observed_at: datetime | None = None
            if (
                not late_payment
                and all(
                    payable is not None and row_id is not None and not unsupported
                    for _, payable, row_id, unsupported in group
                )
            ):
                unique_payables = {payable for _, payable, _, _ in group if payable is not None}
                if unique_payables:
                    payment_date = max(unique_payables)
                    payment_source = self.SOURCE
                    ids = [str(row_id) for _, _, row_id, _ in group]
                    payment_reference = (
                        ids[0] if len(ids) == 1 else "+".join(sorted(ids))
                    )
                    payment_observed_at = observed
            actions.append(
                CorporateAction(
                    action_id=stable_id(
                        "corporate_action",
                        symbol,
                        session,
                        "cash_dividend",
                        total_rate,
                        self.SOURCE,
                    ),
                    ticker=symbol,
                    session=session,
                    action_type="cash_dividend",
                    ratio=None,
                    cash_per_share=total_rate,
                    source=self.SOURCE,
                    fetched_at=observed,
                    verified=True,
                    payment_date=payment_date,
                    payment_source=payment_source,
                    payment_reference=payment_reference,
                    payment_observed_at=payment_observed_at,
                )
            )

        for kind in ("forward_splits", "reverse_splits"):
            for row in buckets[kind]:
                raw_symbol = row.get("symbol")
                if not isinstance(raw_symbol, str) or not raw_symbol.strip():
                    raise CorporateActionValidationError(f"missing symbol in {kind}")
                symbol = raw_symbol.strip().upper()
                ex_date = self._parse_action_ex_date(row, session, f"{kind}.ex_date")
                if ex_date is None or ex_date != session:
                    continue
                if symbol not in requested_set:
                    raise CorporateActionValidationError(
                        f"unexpected {kind} symbol {symbol}/{session}"
                    )
                new_rate = _positive_action_decimal(
                    row.get("new_rate"), symbol, session, f"{kind}.new_rate"
                )
                old_rate = _positive_action_decimal(
                    row.get("old_rate"), symbol, session, f"{kind}.old_rate"
                )
                split_ratio = new_rate / old_rate
                if not split_ratio.is_finite() or split_ratio <= 0:
                    raise CorporateActionValidationError(
                        f"invalid {symbol}/{session} {kind} ratio"
                    )
                actions.append(
                    CorporateAction(
                        action_id=stable_id(
                            "corporate_action",
                            symbol,
                            session,
                            "split",
                            split_ratio,
                            self.SOURCE,
                        ),
                        ticker=symbol,
                        session=session,
                        action_type="split",
                        ratio=split_ratio,
                        cash_per_share=None,
                        source=self.SOURCE,
                        fetched_at=observed,
                        verified=True,
                    )
                )

        return actions

    def enrich_dividend_payment_terms(
        self,
        actions: list[CorporateAction] | tuple[CorporateAction, ...],
        *,
        session: date | None = None,
    ) -> list[CorporateAction]:
        """Enrich payable_date for prior unpaid dividend receivables via Alpaca v1.

        Routed through ``provider_request("alpaca", ...)`` with bounded retries;
        logs an explicit warning and returns un-enriched actions on exhaustion.
        """
        unknown = [
            a
            for a in actions
            if a.action_type == "cash_dividend" and a.payment_date is None
        ]
        key = os.environ.get("ALPACA_API_KEY", "").strip()
        secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
        if not unknown or not key or not secret:
            return list(actions)
        observed = self._fetched_at()
        if session is not None and _is_late_payment_observation(observed, session):
            return list(actions)
        try:
            buckets = self._fetch_corporate_actions_pages(
                symbols=sorted({a.ticker.strip().upper() for a in unknown}),
                types="cash_dividend",
                start=min(a.session for a in unknown) - timedelta(days=7),
                end=observed.date() + timedelta(days=366),
                operation="dividend_payment_terms",
                max_pages=self.MAX_PAGES,
                custom_getter=self._payment_terms_fetcher,
            )
        except CorporateActionValidationError as exc:
            logger.warning(
                "Alpaca dividend payment-terms enrichment failed for %s: %s",
                sorted({a.ticker for a in unknown}),
                exc,
            )
            return list(actions)
        rows = buckets["cash_dividends"]
        observed = self._fetched_at()
        if session is not None and _is_late_payment_observation(observed, session):
            return list(actions)
        grouped: dict[tuple[str, str], list[dict[str, object]]] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = str(r.get("symbol") or "").strip().upper()
            ex_s = str(r.get("ex_date") or "").strip()
            if sym and ex_s:
                grouped.setdefault((sym, ex_s), []).append(r)

        enriched: list[CorporateAction] = []
        for action in actions:
            candidates = grouped.get(
                (action.ticker.strip().upper(), action.session.isoformat()), []
            )
            if action not in unknown or not candidates:
                enriched.append(action)
                continue
            try:
                rates: list[Decimal] = []
                payables: set[date] = set()
                ids: list[str] = []
                for row in candidates:
                    raw_pay = row.get("payable_date")
                    if not isinstance(raw_pay, str) or len(raw_pay) != 10:
                        raise ValueError("missing payable_date")
                    payable = date.fromisoformat(raw_pay)
                    rate = Decimal(str(row["rate"]))
                    raw_id = row.get("id")
                    if (
                        payable < action.session
                        or not rate.is_finite()
                        or rate <= 0
                        or not self._is_usd_currency(row.get("currency"))
                        or not isinstance(raw_id, str)
                        or not raw_id.strip()
                        or self._has_unsupported_dividend_flags(row)
                    ):
                        raise ValueError("unsupported or mismatched payment terms")
                    rates.append(rate)
                    payables.add(payable)
                    ids.append(raw_id.strip())
                if sum(rates, Decimal("0")) != action.cash_per_share or not payables:
                    raise ValueError("aggregated rate or payable_date mismatch")
                payment_ref = ids[0] if len(ids) == 1 else "+".join(sorted(ids))
                enriched.append(
                    replace(
                        action,
                        payment_date=max(payables),
                        payment_source=self.SOURCE,
                        payment_reference=payment_ref,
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
        """Fetch same-vintage total-return closes via Alpaca SIP adjustment='all'."""
        _validate_range(symbols, start_session, end_session_inclusive)
        fetched_at = self._fetched_at()
        history = self._sip_source.fetch_close_history(
            symbols,
            start_session,
            end_session_inclusive,
            adjustment="all",
            now=fetched_at,
        )
        if history.provider_outage:
            raise BarValidationError("Alpaca SIP benchmark history unavailable")
        closes: dict[tuple[str, date], AdjustedClose] = {}
        for symbol in symbols:
            frame = history.closes.get(symbol)
            if not isinstance(frame, pd.DataFrame) or frame.empty or "Close" not in frame.columns:
                continue
            dec_map = frame.attrs.get("decimal_closes")
            bar_fetched_at = frame.attrs.get("fetched_at") or fetched_at
            for idx, raw_val in zip(frame.index, frame["Close"]):
                sess = pd.Timestamp(idx).date()
                if isinstance(dec_map, Mapping) and sess in dec_map:
                    close = dec_map[sess]
                else:
                    try:
                        close = Decimal(str(raw_val))
                    except (InvalidOperation, ValueError) as exc:
                        raise BarValidationError(
                            f"invalid {symbol}/{sess} close"
                        ) from exc
                if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
                    raise BarValidationError(f"invalid {symbol}/{sess} close")
                closes[(symbol, sess)] = AdjustedClose(
                    symbol, sess, close, self.BENCHMARK_SOURCE, bar_fetched_at
                )
        present = {sym for sym in symbols if (sym, end_session_inclusive) in closes}
        if not present:
            raise BarValidationError(
                f"missing benchmark closes for {end_session_inclusive}"
            )
        validate_adjusted_closes(closes, present, end_session_inclusive, self._fetched_at())
        return closes

    def _fetched_at(self) -> datetime:
        fetched_at = self._now()
        if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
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
    """Exact raw SIP execution prices, Alpaca corporate actions v1, and SIP history.

    Raw daily execution/marking bars remain strictly ``adjustment="raw"``.
    Corporate actions use authenticated Alpaca ``/v1/corporate-actions``,
    total-return benchmarks use Alpaca SIP ``adjustment="all"``, and Tier-2
    close history uses Alpaca SIP ``adjustment="split"`` (zero ``yfinance``).
    """

    pricing_version = SIP_PRICING_VERSION
    readiness_delay: timedelta = HISTORICAL_DELAY
    yahoo_dependencies: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        sip_source: AlpacaHistoricalSIPSource | None = None,
        actions_source: AlpacaCorporateActionsSource | PriceSource | None = None,
        research_source: AlpacaCorporateActionsSource | PriceSource | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._sip_source = sip_source or AlpacaHistoricalSIPSource()
        self._now = now or (lambda: datetime.now(timezone.utc))
        delegate = actions_source if actions_source is not None else research_source
        self._research_source = delegate or AlpacaCorporateActionsSource(
            now=self._now,
            sip_source=self._sip_source,
            get=getattr(self._sip_source, "_get", None),
        )

    @property
    def _actions_source(self) -> AlpacaCorporateActionsSource | PriceSource:
        return self._research_source

    @_actions_source.setter
    def _actions_source(self, value: AlpacaCorporateActionsSource | PriceSource) -> None:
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

    @_sip_acquisition
    def fetch_close_history(
        self,
        tickers: Sequence[str],
        start: date,
        end: date,
        *,
        adjustment: str = "split",
        now: datetime | None = None,
    ) -> CloseHistoryResult:
        fetch_fn = getattr(self._sip_source, "fetch_close_history", None)
        if not callable(fetch_fn):
            return CloseHistoryResult(
                closes={}, missing=tuple(tickers), provider_outage=True
            )
        acquired_at = now if now is not None else self._now()
        if acquired_at.tzinfo is None or acquired_at.utcoffset() is None:
            raise BarValidationError("now must return a timezone-aware datetime")
        try:
            result = fetch_fn(
                tickers, start, end, adjustment=adjustment, now=acquired_at
            )
            if not isinstance(result, CloseHistoryResult):
                return CloseHistoryResult(
                    closes={}, missing=tuple(tickers), provider_outage=True
                )
            return result
        except (TimeoutError, ConnectionError, SourceFetchError):
            return CloseHistoryResult(
                closes={}, missing=tuple(tickers), provider_outage=True
            )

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
        """Same-vintage total-return benchmark closes via Alpaca SIP adjustment='all'."""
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
