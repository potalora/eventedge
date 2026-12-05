"""Public prediction-market REST client and Tier-2 optional enrichment builder.

Fetches read-only public market data from Kalshi and Polymarket (Gamma + CLOB)
over the shared ``httpx`` transport: zero API keys, zero Node.js sidecars,
<= 4 MiB response cap, query-stripped errors, per-market book validation,
canonical fixed-width UTC ISO-8601 timestamps, and explicit static mapping.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import math
import re
from typing import Any, Iterable, Mapping, Sequence

import httpx

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    provider_request,
    read_bounded_response,
)
from tradingagents.strategies.http_client import httpx_request, strip_url_query

PROVIDER_NAME: str = "prediction_markets"
VALID_VENUES: frozenset[str] = frozenset({"kalshi", "polymarket"})
MAX_RESPONSE_BYTES: int = 4 * 1024 * 1024

KALSHI_MARKETS_URL: str = "https://api.elections.kalshi.com/trade-api/v2/markets"
POLYMARKET_GAMMA_MARKETS_URL: str = "https://gamma-api.polymarket.com/markets"
POLYMARKET_CLOB_BOOK_URL: str = "https://clob.polymarket.com/book"
POLYMARKET_CLOB_MIDPOINT_URL: str = "https://clob.polymarket.com/midpoint"

_ISO_FRAC_RE = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?(?P<tz>[Zz]|[+-]\d{2}:?\d{2})?$"
)
_EPOCH_MS_RE = re.compile(r"^\d{13}$")
_PRICE_DIGITS: int = 10


@dataclass(frozen=True)
class TopicMapping:
    """Explicit static mapping from a market or series key to topic and tickers."""

    topic: str
    tickers: tuple[str, ...] = ()
    is_macro: bool = False


STATIC_TOPIC_TICKERS: dict[str, tuple[str, ...]] = {
    "fed_rates": ("TLT", "SHY", "SPY"),
    "us_cpi": ("TLT", "GLD", "SPY"),
    "us_recession": ("SPY", "TLT", "SHY"),
    "us_gdp": ("SPY",),
    "us_shutdown": ("LMT", "RTX", "NOC", "GD"),
    "defense_budget": ("LMT", "RTX", "NOC", "GD"),
    "crude_oil": ("XLE", "PDBC"),
    "gold_price": ("GLD",),
    "corn_crop": ("ADM", "BG", "DE"),
    "tariff_policy": ("SPY", "CAT", "DE"),
}

STATIC_MACRO_TOPICS: frozenset[str] = frozenset(
    {"fed_rates", "us_cpi", "us_recession", "us_gdp", "us_shutdown", "tariff_policy"}
)

_STATIC_KEY_TOPICS: tuple[tuple[str, str, str], ...] = (
    ("kalshi", "KXFED", "fed_rates"), ("kalshi", "FED", "fed_rates"),
    ("kalshi", "KXCPI", "us_cpi"), ("kalshi", "CPI", "us_cpi"),
    ("kalshi", "KXGDP", "us_gdp"), ("kalshi", "KXRECSSN", "us_recession"),
    ("kalshi", "KXSHUTDOWN", "us_shutdown"), ("kalshi", "KXDEFENSE", "defense_budget"),
    ("kalshi", "KXWTI", "crude_oil"), ("kalshi", "KXGOLD", "gold_price"),
    ("kalshi", "KXCORN", "corn_crop"), ("kalshi", "KXTARIFF", "tariff_policy"),
    ("polymarket", "fed-decision", "fed_rates"), ("polymarket", "us-cpi", "us_cpi"),
    ("polymarket", "us-gdp", "us_gdp"), ("polymarket", "us-recession", "us_recession"),
    ("polymarket", "us-government-shutdown", "us_shutdown"),
    ("polymarket", "us-defense-budget", "defense_budget"),
    ("polymarket", "crude-oil", "crude_oil"), ("polymarket", "gold-price", "gold_price"),
    ("polymarket", "us-corn-crop", "corn_crop"), ("polymarket", "us-tariffs", "tariff_policy"),
)

STATIC_MARKET_TOPIC_MAP: dict[tuple[str, str], TopicMapping] = {
    (venue, key): TopicMapping(topic, STATIC_TOPIC_TICKERS[topic], topic in STATIC_MACRO_TOPICS)
    for venue, key, topic in _STATIC_KEY_TOPICS
}


@dataclass(frozen=True)
class PredictionMarketQuote:
    """Validated normalized quote for a single binary YES/NO contract."""

    venue: str
    market_id: str
    title: str
    topic: str | None
    yes_bid: float | None
    yes_ask: float | None
    yes_mid: float
    spread: float | None
    observed_at: str
    close_time: str | None = None
    last_price: float | None = None
    volume: float | None = None
    open_interest: float | None = None
    status: str = "open"
    tickers: tuple[str, ...] = ()
    is_macro: bool = False
    token_id: str | None = None


@dataclass(frozen=True)
class MarketFetchBatch:
    """Fail-isolated result across one or more venues and markets."""

    quotes: tuple[PredictionMarketQuote, ...]
    rejections: tuple[dict[str, str], ...]
    errors: tuple[dict[str, str], ...]
    venues: tuple[str, ...]

    @property
    def rejected_count(self) -> int:
        return len(self.rejections)


def parse_utc_timestamp(value: str | datetime, *, field_name: str = "timestamp") -> datetime:
    """Parse a timezone-aware ISO-8601 string or datetime into UTC (rejects naive)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty timezone-aware ISO-8601 timestamp")
    text = value.strip()
    match = _ISO_FRAC_RE.match(text)
    if match is None:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {text!r}")
    tz_part = match.group("tz")
    if not tz_part:
        raise ValueError(f"{field_name} must be timezone-aware (missing UTC/offset): {text!r}")
    tz_norm = "+00:00" if tz_part in ("Z", "z") else (
        f"{tz_part[:3]}:{tz_part[3:]}" if ":" not in tz_part else tz_part
    )
    frac = match.group("frac")
    frac_norm = f".{frac[:6].ljust(6, '0')}" if frac else ""
    try:
        parsed = datetime.fromisoformat(f"{match.group('head').replace(' ', 'T')}{frac_norm}{tz_norm}")
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid calendar timestamp: {text!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware: {text!r}")
    return parsed.astimezone(timezone.utc)


def normalize_utc_timestamp(value: str | datetime, *, field_name: str = "timestamp") -> str:
    """Return fixed-width canonical UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    dt = parse_utc_timestamp(value, field_name=field_name)
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}.{dt.microsecond:06d}Z"
    )


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token!r}")


def _validate_max_bytes(max_bytes: int) -> int:
    if type(max_bytes) is not int or not (1 <= max_bytes <= MAX_RESPONSE_BYTES):
        raise ValueError(f"max_bytes must be an int in [1, {MAX_RESPONSE_BYTES}], got {max_bytes!r}")
    return max_bytes


def _parse_finite_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be numeric, not bool")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            num = float(stripped)
        except ValueError as exc:
            raise ValueError(f"{field_name} is not numeric") from exc
    elif isinstance(value, (int, float)):
        num = float(value)
    else:
        raise ValueError(f"{field_name} must be numeric")
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be finite")
    return num


def _parse_prob(value: Any, *, field_name: str, scale: float = 1.0) -> float | None:
    num = _parse_finite_float(value, field_name)
    if num is None:
        return None
    prob = num / scale
    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
        raise ValueError(f"{field_name} out of [0, 1] range")
    return round(prob, _PRICE_DIGITS)


def _parse_nonneg_float(value: Any, *, field_name: str) -> float | None:
    num = _parse_finite_float(value, field_name)
    if num is not None and num < 0.0:
        raise ValueError(f"{field_name} must be >= 0")
    return num


def _clean_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_present(raw: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        val = raw.get(key)
        if val is not None and not (isinstance(val, str) and not val.strip()):
            return val
    return None


def _parse_json_list_field(value: Any, field_name: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped, parse_constant=_reject_json_constant)
        except ValueError as exc:
            raise ValueError(f"{field_name} contains invalid JSON list") from exc
        if isinstance(parsed, list):
            return parsed
        raise ValueError(f"{field_name} must decode to a list")
    raise ValueError(f"{field_name} must be a list or JSON-encoded list")


def _build_validated_book(
    yes_bid: float | None, yes_ask: float | None, *,
    midpoint: float | None = None, last_price: float | None = None,
) -> tuple[float | None, float | None, float, float | None]:
    if yes_bid is not None and yes_ask is not None:
        if yes_bid > yes_ask:
            raise ValueError("crossed book: yes_bid > yes_ask")
        if midpoint is not None and not (yes_bid <= midpoint <= yes_ask):
            raise ValueError(f"midpoint ({midpoint}) outside [yes_bid={yes_bid}, yes_ask={yes_ask}]")
        mid = round((yes_bid + yes_ask) / 2.0, _PRICE_DIGITS) if midpoint is None else midpoint
        return yes_bid, yes_ask, mid, round(yes_ask - yes_bid, _PRICE_DIGITS)
    for fallback in (midpoint, last_price, yes_bid, yes_ask):
        if fallback is not None:
            return yes_bid, yes_ask, fallback, None
    raise ValueError("missing book prices and midpoint")


def resolve_static_mapping(
    venue: str, market_id: str, *, keys: Iterable[str | None] = (),
    topic: str | None = None, custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> tuple[str | None, tuple[str, ...], bool]:
    """Resolve exact static topic/ticker mapping (zero fuzzy or substring matching)."""
    v_norm = venue.strip().lower()
    tables = (custom_map, STATIC_MARKET_TOPIC_MAP) if custom_map else (STATIC_MARKET_TOPIC_MAP,)
    for raw_key in (market_id, *(k for k in keys if k)):
        clean = raw_key.strip()
        if not clean:
            continue
        for table in tables:
            for variant in (clean, clean.upper(), clean.lower()):
                mapped = table.get((v_norm, variant))
                if mapped is not None:
                    return mapped.topic, tuple(t.strip().upper() for t in mapped.tickers if t.strip()), bool(mapped.is_macro)
    if topic and topic.strip():
        tk = topic.strip().lower()
        if tk in STATIC_TOPIC_TICKERS or tk in STATIC_MACRO_TOPICS:
            return tk, STATIC_TOPIC_TICKERS.get(tk, ()), tk in STATIC_MACRO_TOPICS
    return None, (), False


def _kalshi_price(raw: Mapping[str, Any], cents_key: str, dollars_key: str) -> float | None:
    dval = raw.get(dollars_key)
    if dval is not None and not (isinstance(dval, str) and not dval.strip()):
        return _parse_prob(dval, field_name=dollars_key, scale=1.0)
    return _parse_prob(raw.get(cents_key), field_name=cents_key, scale=100.0)


def _extract_observed_at(raw: Mapping[str, Any], keys: Sequence[str], default_obs: str | None) -> str:
    ts_val = _first_present(raw, keys)
    if ts_val is not None:
        return normalize_utc_timestamp(ts_val, field_name="observed_at")
    if default_obs is not None:
        return default_obs
    raise ValueError("missing observed_at timestamp")


def _yes_outcome_index(raw: Mapping[str, Any], length: int) -> int:
    outcomes = _parse_json_list_field(raw.get("outcomes"), "outcomes")
    if len(outcomes) == length:
        for idx, outcome in enumerate(outcomes):
            if isinstance(outcome, str) and outcome.strip().lower() == "yes":
                return idx
    return 0


def _extract_polymarket_yes_token(raw: Mapping[str, Any]) -> str | None:
    token_ids = _parse_json_list_field(raw.get("clobTokenIds"), "clobTokenIds")
    if not token_ids:
        return _clean_text(raw.get("yes_token_id"))
    tok = token_ids[_yes_outcome_index(raw, len(token_ids))]
    return _clean_text(str(tok)) if isinstance(tok, (str, int)) and not isinstance(tok, bool) else None


def _parse_book_side(levels: Any, side_name: str) -> list[float]:
    if not isinstance(levels, list):
        raise ValueError(f"CLOB book {side_name} must be a list")
    prices: list[float] = []
    for idx, level in enumerate(levels):
        if not isinstance(level, Mapping):
            raise ValueError(f"CLOB {side_name}[{idx}] must be a mapping")
        price = _parse_prob(level.get("price"), field_name=f"{side_name}[{idx}].price")
        if price is None:
            raise ValueError(f"CLOB {side_name}[{idx}] missing price")
        prices.append(price)
    return prices


def _parse_clob_book(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("CLOB book payload must be a mapping")
    bid_prices = _parse_book_side(payload.get("bids") or [], "bids")
    ask_prices = _parse_book_side(payload.get("asks") or [], "asks")
    yes_bid = max(bid_prices) if bid_prices else None
    yes_ask = min(ask_prices) if ask_prices else None
    if yes_bid is not None and yes_ask is not None and yes_bid > yes_ask:
        raise ValueError("crossed book: yes_bid > yes_ask")
    obs_at: str | None = None
    raw_ts = payload.get("timestamp")
    if raw_ts is not None and not (isinstance(raw_ts, str) and not raw_ts.strip()):
        if isinstance(raw_ts, str) and _EPOCH_MS_RE.match(raw_ts.strip()):
            obs_at = normalize_utc_timestamp(
                datetime.fromtimestamp(int(raw_ts.strip()) / 1000.0, tz=timezone.utc), field_name="timestamp"
            )
        else:
            obs_at = normalize_utc_timestamp(raw_ts, field_name="timestamp")
    return {"yes_bid": yes_bid, "yes_ask": yes_ask, "observed_at": obs_at}


def normalize_kalshi_market(
    raw: Mapping[str, Any], *, default_observed_at: str | datetime | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> PredictionMarketQuote:
    """Normalize and strictly validate a Kalshi v2 market payload."""
    if not isinstance(raw, Mapping):
        raise ValueError("Kalshi market must be a mapping")
    default_obs = normalize_utc_timestamp(default_observed_at, field_name="default_observed_at") if default_observed_at is not None else None
    market_id = _clean_text(raw.get("ticker")) or _clean_text(raw.get("market_id"))
    if not market_id:
        raise ValueError("missing Kalshi market ticker")
    last_price = _kalshi_price(raw, "last_price", "last_price_dollars")
    bid, ask, mid, spread = _build_validated_book(
        _kalshi_price(raw, "yes_bid", "yes_bid_dollars"),
        _kalshi_price(raw, "yes_ask", "yes_ask_dollars"),
        last_price=last_price,
    )
    observed_at = _extract_observed_at(raw, ("observed_at", "updated_time", "updated_at", "timestamp"), default_obs)
    raw_close = _first_present(raw, ("close_time", "expiration_time"))
    close_time = normalize_utc_timestamp(raw_close, field_name="close_time") if raw_close is not None else None
    topic, tickers, is_macro = resolve_static_mapping(
        "kalshi", market_id,
        keys=(_clean_text(raw.get("series_ticker")), _clean_text(raw.get("event_ticker"))),
        topic=_clean_text(raw.get("topic")), custom_map=custom_map,
    )
    return PredictionMarketQuote(
        venue="kalshi", market_id=market_id,
        title=_clean_text(raw.get("title")) or _clean_text(raw.get("subtitle")) or market_id,
        topic=topic, yes_bid=bid, yes_ask=ask, yes_mid=mid, spread=spread,
        observed_at=observed_at, close_time=close_time, last_price=last_price,
        volume=_parse_nonneg_float(raw.get("volume"), field_name="volume"),
        open_interest=_parse_nonneg_float(raw.get("open_interest"), field_name="open_interest"),
        status=(_clean_text(raw.get("status")) or "open").lower(),
        tickers=tickers, is_macro=is_macro,
    )


def normalize_polymarket_market(
    raw: Mapping[str, Any], *, book: Mapping[str, Any] | None = None,
    midpoint: float | None = None, default_observed_at: str | datetime | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> PredictionMarketQuote:
    """Normalize and strictly validate a Polymarket Gamma market + optional CLOB book/mid."""
    if not isinstance(raw, Mapping):
        raise ValueError("Polymarket market must be a mapping")
    default_obs = normalize_utc_timestamp(default_observed_at, field_name="default_observed_at") if default_observed_at is not None else None
    market_id = _clean_text(_first_present(raw, ("conditionId", "id", "market_id", "slug")))
    if not market_id:
        raise ValueError("missing Polymarket market identifier")
    if book is not None and ("bids" in book or "asks" in book):
        pb = _parse_clob_book(book)
        yes_bid, yes_ask, book_obs = pb["yes_bid"], pb["yes_ask"], pb["observed_at"]
    elif book is not None:
        yes_bid = _parse_prob(book.get("yes_bid"), field_name="book.yes_bid")
        yes_ask = _parse_prob(book.get("yes_ask"), field_name="book.yes_ask")
        rb = book.get("observed_at")
        book_obs = normalize_utc_timestamp(rb, field_name="book.observed_at") if rb is not None else None
    else:
        yes_bid = _parse_prob(_first_present(raw, ("yes_bid", "bestBid")), field_name="bestBid")
        yes_ask = _parse_prob(_first_present(raw, ("yes_ask", "bestAsk")), field_name="bestAsk")
        book_obs = None
    mid_val = _parse_prob(midpoint, field_name="midpoint") if midpoint is not None else None
    last_price = _parse_prob(_first_present(raw, ("last_price", "lastTradePrice")), field_name="lastTradePrice")
    if mid_val is None and yes_bid is None and yes_ask is None and last_price is None:
        op = _parse_json_list_field(raw.get("outcomePrices"), "outcomePrices")
        if op:
            yes_idx = _yes_outcome_index(raw, len(op))
            mid_val = _parse_prob(op[yes_idx], field_name=f"outcomePrices[{yes_idx}]")
    bid, ask, mid, spread = _build_validated_book(yes_bid, yes_ask, midpoint=mid_val, last_price=last_price)
    observed_at = book_obs or _extract_observed_at(raw, ("observed_at", "updatedAt", "updated_at", "timestamp"), default_obs)
    raw_close = _first_present(raw, ("close_time", "endDate", "end_date_iso"))
    close_time = normalize_utc_timestamp(raw_close, field_name="close_time") if raw_close is not None else None
    status = "closed" if raw.get("closed") is True else (
        "inactive" if raw.get("active") is False else (_clean_text(raw.get("status")) or "open").lower()
    )
    events = raw.get("events")
    event_keys = [
        _clean_text(raw.get("eventSlug")), _clean_text(raw.get("event_slug")), _clean_text(raw.get("slug")),
        *(_clean_text(ev.get("slug")) for ev in (events if isinstance(events, list) else ()) if isinstance(ev, Mapping)),
    ]
    topic, tickers, is_macro = resolve_static_mapping(
        "polymarket", market_id, keys=event_keys, topic=_clean_text(raw.get("topic")), custom_map=custom_map,
    )
    return PredictionMarketQuote(
        venue="polymarket", market_id=market_id,
        title=_clean_text(raw.get("question")) or _clean_text(raw.get("title")) or market_id,
        topic=topic, yes_bid=bid, yes_ask=ask, yes_mid=mid, spread=spread,
        observed_at=observed_at, close_time=close_time, last_price=last_price,
        volume=_parse_nonneg_float(_first_present(raw, ("volumeNum", "volume")), field_name="volume"),
        open_interest=_parse_nonneg_float(_first_present(raw, ("openInterest", "liquidityNum", "liquidity")), field_name="open_interest"),
        status=status, tickers=tickers, is_macro=is_macro, token_id=_extract_polymarket_yes_token(raw),
    )


def _fetch_json(
    url: str, *, operation: str, params: Mapping[str, Any] | None = None,
    timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
) -> Any:
    bounded = _validate_max_bytes(max_bytes)
    safe_url = strip_url_query(url)
    response = None
    try:
        response = provider_request(
            PROVIDER_NAME, "GET", url, operation=operation,
            transport=lambda target_url, **opts: httpx_request("GET", target_url, stream=True, client=client, **opts),
            params=dict(params) if params else None, headers={"Accept": "application/json"}, timeout=timeout,
        )
        body = read_bounded_response(response, provider=PROVIDER_NAME, max_bytes=bounded)
    except SourceFetchError as exc:
        raise SourceFetchError(
            strip_url_query(f"Prediction market request failed ({safe_url})"),
            reason_code=exc.reason_code, http_status=exc.http_status, attempts=exc.attempts,
        ) from None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        raise SourceFetchError(
            strip_url_query(f"Prediction market JSON invalid ({safe_url})"), reason_code="invalid_response"
        ) from None


def fetch_kalshi_markets(
    *, params: Mapping[str, Any] | None = None, series_ticker: str | None = None,
    status: str | None = "open", limit: int = 100, observed_at: str | datetime | None = None,
    timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None, url: str = KALSHI_MARKETS_URL,
) -> MarketFetchBatch:
    """Fetch and validate public Kalshi markets with per-market fault isolation."""
    default_obs = normalize_utc_timestamp(observed_at, field_name="observed_at") if observed_at is not None else None
    query: dict[str, Any] = {"limit": limit, **({"status": status} if status else {}), **({"series_ticker": series_ticker} if series_ticker else {}), **(params or {})}
    payload = _fetch_json(url, operation="kalshi_markets", params=query, timeout=timeout, max_bytes=max_bytes, client=client)
    if not isinstance(payload, Mapping) or not isinstance(payload.get("markets"), list):
        raise SourceFetchError("Kalshi markets response invalid", reason_code="invalid_response")
    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    for idx, item in enumerate(payload["markets"]):
        mid = str(item.get("ticker") or f"index_{idx}") if isinstance(item, Mapping) else f"index_{idx}"
        try:
            quotes.append(normalize_kalshi_market(item, default_observed_at=default_obs, custom_map=custom_map))
        except ValueError as exc:
            rejections.append({"venue": "kalshi", "market_id": mid, "reason": strip_url_query(str(exc))})
    return MarketFetchBatch(tuple(quotes), tuple(rejections), (), ("kalshi",))


def fetch_polymarket_book(
    token_id: str, *, timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES,
    client: httpx.Client | None = None, url: str = POLYMARKET_CLOB_BOOK_URL,
) -> dict[str, Any]:
    """Fetch and validate a single Polymarket CLOB order book."""
    token = _clean_text(token_id)
    if not token:
        raise ValueError("token_id must be a non-empty string")
    return _parse_clob_book(
        _fetch_json(url, operation="polymarket_book", params={"token_id": token}, timeout=timeout, max_bytes=max_bytes, client=client)
    )


def fetch_polymarket_midpoint(
    token_id: str, *, timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES,
    client: httpx.Client | None = None, url: str = POLYMARKET_CLOB_MIDPOINT_URL,
) -> float:
    """Fetch and validate a single Polymarket CLOB midpoint price in [0, 1]."""
    token = _clean_text(token_id)
    if not token:
        raise ValueError("token_id must be a non-empty string")
    payload = _fetch_json(url, operation="polymarket_midpoint", params={"token_id": token}, timeout=timeout, max_bytes=max_bytes, client=client)
    if not isinstance(payload, Mapping):
        raise ValueError("Polymarket midpoint payload must be a mapping")
    mid = _parse_prob(payload.get("mid"), field_name="mid")
    if mid is None:
        raise ValueError("Polymarket midpoint missing 'mid'")
    return mid


def fetch_polymarket_markets(
    *, params: Mapping[str, Any] | None = None, active: bool = True, closed: bool = False,
    limit: int = 100, enrich_clob: bool = True, observed_at: str | datetime | None = None,
    timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
    gamma_url: str = POLYMARKET_GAMMA_MARKETS_URL, book_url: str = POLYMARKET_CLOB_BOOK_URL,
    midpoint_url: str = POLYMARKET_CLOB_MIDPOINT_URL,
) -> MarketFetchBatch:
    """Fetch and validate public Polymarket Gamma markets + optional CLOB books/midpoints."""
    default_obs = normalize_utc_timestamp(observed_at, field_name="observed_at") if observed_at is not None else None
    query: dict[str, Any] = {"active": str(active).lower(), "closed": str(closed).lower(), "limit": limit, **(params or {})}
    payload = _fetch_json(gamma_url, operation="polymarket_gamma", params=query, timeout=timeout, max_bytes=max_bytes, client=client)
    rows = payload if isinstance(payload, list) else (
        (payload.get("markets") if payload.get("markets") is not None else payload.get("data"))
        if isinstance(payload, Mapping) else None
    )
    if not isinstance(rows, list):
        raise SourceFetchError("Polymarket Gamma response invalid", reason_code="invalid_response")

    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for idx, item in enumerate(rows):
        mid_label = str(_first_present(item, ("conditionId", "id", "slug")) or f"index_{idx}") if isinstance(item, Mapping) else f"index_{idx}"
        try:
            if not isinstance(item, Mapping):
                raise ValueError("Polymarket market must be a mapping")
            token_id = _extract_polymarket_yes_token(item) if enrich_clob else None
            book = fetch_polymarket_book(token_id, timeout=timeout, max_bytes=max_bytes, client=client, url=book_url) if token_id else None
            midpoint = (
                fetch_polymarket_midpoint(token_id, timeout=timeout, max_bytes=max_bytes, client=client, url=midpoint_url)
                if token_id and book is not None and (book["yes_bid"] is None or book["yes_ask"] is None) else None
            )
            quotes.append(normalize_polymarket_market(item, book=book, midpoint=midpoint, default_observed_at=default_obs, custom_map=custom_map))
        except ValueError as exc:
            rejections.append({"venue": "polymarket", "market_id": mid_label, "reason": strip_url_query(str(exc))})
        except SourceFetchError as exc:
            msg = strip_url_query(str(exc))
            errors.append({"venue": "polymarket", "market_id": mid_label, "error": msg})
            rejections.append({"venue": "polymarket", "market_id": mid_label, "reason": msg})
    return MarketFetchBatch(tuple(quotes), tuple(rejections), tuple(errors), ("polymarket",))


def fetch_all_prediction_markets(
    *, venues: Sequence[str] = ("kalshi", "polymarket"), enrich_clob: bool = True,
    observed_at: str | datetime | None = None, limit: int = 100, timeout: float = 15.0,
    max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> MarketFetchBatch:
    """Fetch selected venues with fail-isolation so one failing venue preserves siblings."""
    norm_venues: list[str] = []
    for raw_v in venues:
        v = str(raw_v).strip().lower()
        if v not in VALID_VENUES:
            raise ValueError(f"unsupported prediction-market venue: {raw_v!r}")
        if v not in norm_venues:
            norm_venues.append(v)
    default_obs = normalize_utc_timestamp(observed_at, field_name="observed_at") if observed_at is not None else None
    _validate_max_bytes(max_bytes)

    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    common = dict(limit=limit, observed_at=default_obs, timeout=timeout, max_bytes=max_bytes, client=client, custom_map=custom_map)
    for venue in norm_venues:
        try:
            batch = fetch_kalshi_markets(**common) if venue == "kalshi" else fetch_polymarket_markets(enrich_clob=enrich_clob, **common)
        except SourceFetchError as exc:
            errors.append({"venue": venue, "market_id": "*", "error": strip_url_query(str(exc))})
            continue
        quotes.extend(batch.quotes)
        rejections.extend(batch.rejections)
        errors.extend(batch.errors)
    return MarketFetchBatch(tuple(quotes), tuple(rejections), tuple(errors), tuple(sorted(norm_venues)))


def quote_to_enrichment_item(quote: PredictionMarketQuote) -> dict[str, Any]:
    """Project a validated quote into the shared S4/S5 prompt enrichment schema."""
    return {
        "venue": quote.venue, "market_id": quote.market_id, "title": quote.title,
        "topic": quote.topic, "yes_mid": quote.yes_mid, "yes_bid": quote.yes_bid,
        "yes_ask": quote.yes_ask, "spread": quote.spread, "observed_at": quote.observed_at,
    }


def build_prediction_market_enrichment(
    source: MarketFetchBatch | Sequence[PredictionMarketQuote],
    *, tickers: Iterable[str] | None = None, max_per_ticker: int = 5, max_macro: int = 10,
) -> dict[str, Any]:
    """Build ``enrichment['prediction_markets']`` matching ``portfolio_committee.py``."""
    quotes = source.quotes if isinstance(source, MarketFetchBatch) else tuple(source)
    rejected_count = source.rejected_count if isinstance(source, MarketFetchBatch) else 0
    venues = sorted((set(source.venues) if isinstance(source, MarketFetchBatch) else set()) | {q.venue for q in quotes})
    allowed = {t.strip().upper() for t in tickers if isinstance(t, str) and t.strip()} if tickers is not None else None

    latest: dict[tuple[str, str], PredictionMarketQuote] = {}
    for q in quotes:
        key = (q.venue, q.market_id)
        if key not in latest or q.observed_at > latest[key].observed_at:
            latest[key] = q

    by_ticker: dict[str, list[dict[str, Any]]] = {}
    macro: list[dict[str, Any]] = []
    for q in sorted(latest.values(), key=lambda x: (x.venue, x.market_id)):
        item = quote_to_enrichment_item(q)
        for sym in dict.fromkeys(t.strip().upper() for t in q.tickers if t.strip()):
            if allowed is None or sym in allowed:
                bucket = by_ticker.setdefault(sym, [])
                if len(bucket) < max_per_ticker:
                    bucket.append(item)
        if q.is_macro and len(macro) < max_macro:
            macro.append(item)
    return {
        "by_ticker": {k: by_ticker[k] for k in sorted(by_ticker)},
        "macro": macro,
        "meta": {"rejected_count": rejected_count, "venues": venues},
    }


class PredictionMarketsSource:
    """Tier-2 optional enrichment source (default OFF; 0 live calls unless enabled)."""

    name: str = PROVIDER_NAME
    requires_api_key: bool = False

    def __init__(
        self, *, enabled: bool = False, client: httpx.Client | None = None,
        custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
    ) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool")
        self._enabled = enabled
        self._client = client
        self._custom_map = custom_map

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_available(self) -> bool:
        return self._enabled

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Dispatch opt-in public market queries; returns empty payload when disabled."""
        if not self._enabled:
            return {"by_ticker": {}, "macro": [], "meta": {"rejected_count": 0, "venues": []}}
        method = str(params.get("method") or "enrichment").strip().lower()
        if method not in ("enrichment", "snapshot", "markets"):
            return {"error": f"Unknown method '{method}'", "reason_code": "invalid_response"}
        vp = params.get("venues", ("kalshi", "polymarket"))
        venues: Sequence[str] = (("kalshi", "polymarket") if vp.lower() == "all" else (vp,)) if isinstance(vp, str) else tuple(vp)
        limit = params.get("limit", 100)
        if type(limit) is not int or limit < 1:
            raise ValueError(f"limit must be a positive int, got {limit!r}")
        batch = fetch_all_prediction_markets(
            venues=venues, enrich_clob=bool(params.get("enrich_clob", True)),
            observed_at=params.get("observed_at"), limit=limit,
            timeout=params.get("timeout", 15.0), max_bytes=params.get("max_bytes", MAX_RESPONSE_BYTES),
            client=self._client, custom_map=self._custom_map,
        )
        if method == "enrichment":
            return build_prediction_market_enrichment(batch, tickers=params.get("tickers"))
        return {
            "quotes": [asdict(q) for q in batch.quotes],
            "rejections": list(batch.rejections),
            "errors": list(batch.errors),
            "meta": {"rejected_count": batch.rejected_count, "venues": list(batch.venues)},
        }


__all__ = [
    "KALSHI_MARKETS_URL", "MAX_RESPONSE_BYTES", "POLYMARKET_CLOB_BOOK_URL",
    "POLYMARKET_CLOB_MIDPOINT_URL", "POLYMARKET_GAMMA_MARKETS_URL", "PROVIDER_NAME",
    "STATIC_MACRO_TOPICS", "STATIC_MARKET_TOPIC_MAP", "STATIC_TOPIC_TICKERS", "VALID_VENUES",
    "MarketFetchBatch", "PredictionMarketQuote", "PredictionMarketsSource", "TopicMapping",
    "build_prediction_market_enrichment", "fetch_all_prediction_markets", "fetch_kalshi_markets",
    "fetch_polymarket_book", "fetch_polymarket_markets", "fetch_polymarket_midpoint",
    "normalize_kalshi_market", "normalize_utc_timestamp", "normalize_polymarket_market",
    "parse_utc_timestamp", "quote_to_enrichment_item", "resolve_static_mapping",
]
