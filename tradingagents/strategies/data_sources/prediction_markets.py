"""Public prediction-market REST client and Tier-2 optional enrichment builder.

Fetches read-only public market data from Kalshi and Polymarket (Gamma + CLOB)
via ``_common.fetch_strict_json``: zero API keys, <= 4 MiB response cap inside
an active provider budget, query-stripped errors, bounded pagination, binary
book validation, canonical UTC timestamps, and explicit exact/prefix mapping.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import math
import re
from typing import Any, Iterable, Mapping, Sequence

import httpx

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.experiments._common import (
    fetch_strict_json,
    format_utc_iso,
    loads_json_strict,
    parse_epoch_ms_utc,
    parse_utc_timestamp,
    require_finite_float,
)
from tradingagents.strategies.http_client import strip_url_query

PROVIDER_NAME: str = "prediction_markets"
VALID_VENUES: frozenset[str] = frozenset({"kalshi", "polymarket"})
MAX_RESPONSE_BYTES: int = 4 * 1024 * 1024
DEFAULT_MAX_PAGES: int = 5
MAX_PAGES_LIMIT: int = 20

KALSHI_MARKETS_URL: str = "https://api.elections.kalshi.com/trade-api/v2/markets"
POLYMARKET_GAMMA_MARKETS_URL: str = "https://gamma-api.polymarket.com/markets"
POLYMARKET_CLOB_BOOK_URL: str = "https://clob.polymarket.com/book"
POLYMARKET_CLOB_MIDPOINT_URL: str = "https://clob.polymarket.com/midpoint"

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMERIC_TS_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_ERROR_SUFFIX_RE = re.compile(r"(?<=\s)(\[[a-z_]+(?:;\s*[^\[\]?;\s][^\[\]?;]*)*\])$")
_ERROR_MAX_LEN: int = 200
_PRICE_DIGITS: int = 10


def _format_error_text(value: Any, *, max_len: int = _ERROR_MAX_LEN) -> str:
    """Strip URL queries and cap length while preserving trailing ``[reason_code; ...]``."""
    raw = str(value).strip()
    if not raw.endswith("]"):
        return strip_url_query(raw)[:max_len]
    idx = raw.rfind("[")
    if idx <= 0 or not raw[idx - 1].isspace():
        return strip_url_query(raw)[:max_len]
    match = _ERROR_SUFFIX_RE.match(raw, idx)
    if match is None:
        return strip_url_query(raw)[:max_len]
    suffix = strip_url_query(match.group(1))
    if len(suffix) > max_len or not suffix.endswith("]"):
        body = suffix[: max_len - 1].rstrip("; ")
        return f"{body}]" if body.startswith("[") else suffix[:max_len]
    prefix = strip_url_query(raw[:idx].rstrip())
    if not prefix:
        return suffix
    if len(prefix) + 1 + len(suffix) <= max_len:
        return f"{prefix} {suffix}"
    budget = max_len - len(suffix) - 1
    if budget <= 0:
        return suffix
    head = f"{prefix[: budget - 3].rstrip()}..." if budget >= 4 else prefix[:budget].rstrip()
    return f"{head} {suffix}" if head else suffix


@dataclass(frozen=True)
class TopicMapping:
    """Explicit static mapping from a market, series, or prefix key to topic/tickers."""

    topic: str
    tickers: tuple[str, ...] = ()
    is_macro: bool = False


STATIC_TOPIC_TICKERS: dict[str, tuple[str, ...]] = {
    "fed_rates": ("TLT", "SHY", "SPY"), "us_cpi": ("TLT", "GLD", "SPY"),
    "us_recession": ("SPY", "TLT", "SHY"), "us_gdp": ("SPY",),
    "us_shutdown": ("LMT", "RTX", "NOC", "GD"), "defense_budget": ("LMT", "RTX", "NOC", "GD"),
    "crude_oil": ("XLE", "PDBC"), "gold_price": ("GLD",),
    "corn_crop": ("ADM", "BG", "DE"), "tariff_policy": ("SPY", "CAT", "DE"),
}
STATIC_MACRO_TOPICS: frozenset[str] = frozenset(
    {"fed_rates", "us_cpi", "us_recession", "us_gdp", "us_shutdown", "tariff_policy"}
)
_STATIC_KEY_TOPICS: tuple[tuple[str, str, str], ...] = (
    ("kalshi", "KXFED", "fed_rates"),
    ("kalshi", "KXCPI", "us_cpi"),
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

STATIC_MARKET_TOPIC_MAP: dict[tuple[str, str], TopicMapping] = {}
for _v, _k, _t in _STATIC_KEY_TOPICS:
    _tm = TopicMapping(_t, STATIC_TOPIC_TICKERS[_t], _t in STATIC_MACRO_TOPICS)
    STATIC_MARKET_TOPIC_MAP[(_v, _k)] = _tm
    STATIC_MARKET_TOPIC_MAP[(_v, f"{_k}-")] = _tm


def _sorted_prefixes(table: Mapping[tuple[str, str], TopicMapping], venue: str) -> tuple[tuple[str, TopicMapping], ...]:
    pairs = [
        (k.lower(), tm)
        for (v, k), tm in table.items()
        if v == venue and k.endswith("-") and any(ch.isalnum() for ch in k)
    ]
    return tuple(sorted(pairs, key=lambda item: (-len(item[0]), item[0])))


_STATIC_PREFIXES: dict[str, tuple[tuple[str, TopicMapping], ...]] = {
    v: _sorted_prefixes(STATIC_MARKET_TOPIC_MAP, v) for v in VALID_VENUES
}


@dataclass(frozen=True)
class PredictionMarketQuote:
    """Validated normalized quote for a single binary YES/NO contract."""

    venue: str; market_id: str; title: str; topic: str | None
    yes_bid: float | None; yes_ask: float | None; yes_mid: float; spread: float | None
    observed_at: str; close_time: str | None = None; last_price: float | None = None
    volume: float | None = None; open_interest: float | None = None
    status: str = "open"; tickers: tuple[str, ...] = (); is_macro: bool = False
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


def normalize_utc_timestamp(value: str | datetime, *, field_name: str = "timestamp") -> str:
    """Return fixed-width canonical UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    return format_utc_iso(parse_utc_timestamp(value, field_name=field_name))


def _opt_utc(value: str | datetime | None, field_name: str) -> str | None:
    return None if value is None else normalize_utc_timestamp(value, field_name=field_name)


def _normalize_close_time(value: Any, *, field_name: str = "close_time") -> str:
    """Normalize an aware ISO-8601 close timestamp or date-only ``YYYY-MM-DD`` (23:59:59Z)."""
    if isinstance(value, str) and _DATE_ONLY_RE.fullmatch(value.strip()):
        try:
            d = date.fromisoformat(value.strip())
            return format_utc_iso(datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc))
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} is not a valid calendar date: {value!r}") from exc
    return normalize_utc_timestamp(value, field_name=field_name)


def _parse_book_timestamp(value: Any, *, field_name: str = "timestamp") -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, (int, float)):  # bool rejected by parse_epoch_ms_utc
        return format_utc_iso(parse_epoch_ms_utc(value, field_name=field_name))
    if isinstance(value, str) and _NUMERIC_TS_RE.fullmatch(value.strip()):
        return format_utc_iso(parse_epoch_ms_utc(value.strip(), field_name=field_name))
    return normalize_utc_timestamp(value, field_name=field_name)


def _req_int(value: Any, name: str, *, lo: int = 1, hi: int | None = None) -> int:
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        bound = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ValueError(f"{name} must be an int in {bound}, got {value!r}")
    return value


def _parse_num(value: Any, field_name: str, *, nonneg: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = float(text)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{field_name} must be a finite numeric string") from exc
    try:
        num = require_finite_float(value, field_name)
    except OverflowError as exc:
        raise ValueError(f"{field_name} must be a finite real number") from exc
    if nonneg and num is not None and num < 0.0:
        raise ValueError(f"{field_name} must be >= 0")
    return num


def _parse_prob(value: Any, *, field_name: str, scale: float = 1.0) -> float | None:
    num = _parse_num(value, field_name)
    if num is None:
        return None
    prob = num / scale
    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
        raise ValueError(f"{field_name} out of [0, 1] range")
    return round(prob, _PRICE_DIGITS)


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
        text = value.strip()
        if not text:
            return []
        try:
            parsed = loads_json_strict(text)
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
    if midpoint is not None:
        if yes_bid is not None and midpoint < yes_bid:
            raise ValueError(f"midpoint ({midpoint}) below yes_bid ({yes_bid})")
        if yes_ask is not None and midpoint > yes_ask:
            raise ValueError(f"midpoint ({midpoint}) above yes_ask ({yes_ask})")
        return yes_bid, yes_ask, midpoint, None
    consistent_last = (
        last_price
        if (
            last_price is not None
            and (yes_bid is None or last_price >= yes_bid)
            and (yes_ask is None or last_price <= yes_ask)
        )
        else None
    )
    for fallback in (consistent_last, yes_bid, yes_ask):
        if fallback is not None:
            return yes_bid, yes_ask, fallback, None
    raise ValueError("missing book prices and midpoint")


def _format_topic_mapping(mapped: TopicMapping) -> tuple[str, tuple[str, ...], bool]:
    return mapped.topic, tuple(t.strip().upper() for t in mapped.tickers if t.strip()), bool(mapped.is_macro)


def resolve_static_mapping(
    venue: str, market_id: str, *, keys: Iterable[str | None] = (),
    topic: str | None = None, custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> tuple[str | None, tuple[str, ...], bool]:
    """Resolve explicit exact or trailing-``-`` prefix static topic mapping (zero fuzzy match)."""
    v_norm = venue.strip().lower()
    candidates = [k.strip() for k in (market_id, *keys) if isinstance(k, str) and k.strip()]
    layers: tuple[tuple[Mapping[tuple[str, str], TopicMapping], tuple[tuple[str, TopicMapping], ...] | None], ...] = (
        ((custom_map, None), (STATIC_MARKET_TOPIC_MAP, _STATIC_PREFIXES.get(v_norm, ())))
        if custom_map
        else ((STATIC_MARKET_TOPIC_MAP, _STATIC_PREFIXES.get(v_norm, ())),)
    )
    for table, precomputed_prefixes in layers:
        for clean in candidates:
            if clean.endswith("-"):
                continue
            for variant in (clean, clean.upper(), clean.lower()):
                if (mapped := table.get((v_norm, variant))) is not None:
                    return _format_topic_mapping(mapped)
        prefixes = _sorted_prefixes(table, v_norm) if precomputed_prefixes is None else precomputed_prefixes
        for clean in candidates:
            low = clean.lower()
            for prefix, mapped in prefixes:
                if low.startswith(prefix) and any(ch.isalnum() for ch in low[len(prefix):]):
                    return _format_topic_mapping(mapped)
    if topic and (tk := topic.strip().lower()) and (tk in STATIC_TOPIC_TICKERS or tk in STATIC_MACRO_TOPICS):
        return tk, STATIC_TOPIC_TICKERS.get(tk, ()), tk in STATIC_MACRO_TOPICS
    return None, (), False


def _kalshi_price(raw: Mapping[str, Any], cents_key: str, dollars_key: str) -> float | None:
    dval = raw.get(dollars_key)
    if dval is not None and not (isinstance(dval, str) and not dval.strip()):
        return _parse_prob(dval, field_name=dollars_key, scale=1.0)
    return _parse_prob(raw.get(cents_key), field_name=cents_key, scale=100.0)


def _extract_observed_at(raw: Mapping[str, Any], keys: Sequence[str], default_obs: str | None) -> str:
    if (ts_val := _first_present(raw, keys)) is not None:
        return normalize_utc_timestamp(ts_val, field_name="observed_at")
    if default_obs is not None:
        return default_obs
    raise ValueError("missing observed_at timestamp")


def _yes_outcome_index(raw: Mapping[str, Any], length: int | None = None) -> int:
    """Return index of ``'yes'`` in an explicit binary ``{'yes', 'no'}`` outcomes pair."""
    outcomes = _parse_json_list_field(raw.get("outcomes"), "outcomes")
    if len(outcomes) != 2 or not all(isinstance(o, str) and o.strip() for o in outcomes):
        raise ValueError("outcomes must be an explicit binary Yes/No pair")
    norm = [o.strip().lower() for o in outcomes]
    if set(norm) != {"yes", "no"}:
        raise ValueError(f"non-binary outcomes rejected (expected Yes/No): {outcomes!r}")
    if length is not None and length != 2:
        raise ValueError(f"expected 2 binary outcome entries, got {length}")
    return norm.index("yes")


def _check_optional_outcomes(raw: Mapping[str, Any]) -> int | None:
    val = raw.get("outcomes")
    if val is not None and not (isinstance(val, str) and not val.strip()):
        return _yes_outcome_index(raw)
    return None


def _extract_polymarket_yes_token(raw: Mapping[str, Any]) -> str | None:
    token_ids = _parse_json_list_field(raw.get("clobTokenIds"), "clobTokenIds")
    if not token_ids:
        return _clean_text(raw.get("yes_token_id"))
    tok = token_ids[_yes_outcome_index(raw, len(token_ids))]
    return _clean_text(str(tok)) if isinstance(tok, (str, int)) and not isinstance(tok, bool) else None


def _polymarket_mapping(raw: Mapping[str, Any], market_id: str, custom_map: Mapping[tuple[str, str], TopicMapping] | None) -> tuple[str | None, tuple[str, ...], bool]:
    events = raw.get("events")
    keys = (
        _clean_text(raw.get("eventSlug")), _clean_text(raw.get("event_slug")), _clean_text(raw.get("slug")),
        *(_clean_text(ev.get("slug")) for ev in (events if isinstance(events, list) else ()) if isinstance(ev, Mapping)),
    )
    return resolve_static_mapping("polymarket", market_id, keys=keys, topic=_clean_text(raw.get("topic")), custom_map=custom_map)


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
    raw_bids = payload.get("bids")
    raw_asks = payload.get("asks")
    bids = _parse_book_side([] if raw_bids is None else raw_bids, "bids")
    asks = _parse_book_side([] if raw_asks is None else raw_asks, "asks")
    yes_bid, yes_ask = (max(bids) if bids else None), (min(asks) if asks else None)
    if yes_bid is not None and yes_ask is not None and yes_bid > yes_ask:
        raise ValueError("crossed book: yes_bid > yes_ask")
    return {"yes_bid": yes_bid, "yes_ask": yes_ask, "observed_at": _parse_book_timestamp(payload.get("timestamp"))}


def normalize_kalshi_market(
    raw: Mapping[str, Any], *, default_observed_at: str | datetime | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> PredictionMarketQuote:
    """Normalize and strictly validate a Kalshi v2 market payload."""
    if not isinstance(raw, Mapping):
        raise ValueError("Kalshi market must be a mapping")
    default_obs = _opt_utc(default_observed_at, "default_observed_at")
    market_id = _clean_text(raw.get("ticker")) or _clean_text(raw.get("market_id"))
    if not market_id:
        raise ValueError("missing Kalshi market ticker")
    raw_mtype = raw.get("market_type")
    if raw_mtype is not None:
        if not isinstance(raw_mtype, str):
            raise ValueError(f"non-binary Kalshi market_type rejected: {raw_mtype!r}")
        mtype = raw_mtype.strip().lower()
        if mtype and mtype != "binary":
            raise ValueError(f"non-binary Kalshi market_type rejected (expected 'binary'): {raw_mtype!r}")
    volume = _parse_num(_first_present(raw, ("volume_fp", "volume")), "volume", nonneg=True)
    open_interest = _parse_num(_first_present(raw, ("open_interest_fp", "open_interest")), "open_interest", nonneg=True)
    raw_bid, raw_ask = _kalshi_price(raw, "yes_bid", "yes_bid_dollars"), _kalshi_price(raw, "yes_ask", "yes_ask_dollars")
    raw_last = _kalshi_price(raw, "last_price", "last_price_dollars")
    zero_volume = volume == 0.0
    last_price = None if (raw_last == 0.0 and zero_volume) else raw_last
    if raw_bid == 0.0 and raw_ask == 1.0:  # Kalshi empty/unquoted 0/100 book sentinel
        raw_bid, raw_ask = None, None
        if raw_last == 0.0 and not (volume is not None and volume > 0.0):
            raise ValueError("unpriced never-traded Kalshi sentinel book (0/100 with zero last_price and no volume)")
    elif raw_bid == 0.0 and raw_ask == 0.0 and zero_volume:  # Kalshi unquoted 0/0 book sentinel
        raw_bid, raw_ask = None, None
        if last_price is None:
            raise ValueError("unpriced never-traded Kalshi sentinel book (0/0 with zero volume)")
    elif raw_bid is None and raw_ask is None and raw_last == 0.0 and zero_volume:
        raise ValueError("unpriced never-traded Kalshi market (zero last_price with zero volume)")
    bid, ask, mid, spread = _build_validated_book(raw_bid, raw_ask, last_price=last_price)
    observed_at = _extract_observed_at(raw, ("observed_at", "updated_time", "updated_at", "timestamp"), default_obs)
    raw_close = _first_present(raw, ("close_time", "expiration_time"))
    topic, tickers, is_macro = resolve_static_mapping(
        "kalshi", market_id, keys=(_clean_text(raw.get("series_ticker")), _clean_text(raw.get("event_ticker"))),
        topic=_clean_text(raw.get("topic")), custom_map=custom_map,
    )
    return PredictionMarketQuote(
        venue="kalshi", market_id=market_id, title=_clean_text(raw.get("title")) or _clean_text(raw.get("subtitle")) or market_id,
        topic=topic, yes_bid=bid, yes_ask=ask, yes_mid=mid, spread=spread, observed_at=observed_at,
        close_time=_normalize_close_time(raw_close) if raw_close is not None else None, last_price=last_price,
        volume=volume,
        open_interest=open_interest,
        status=(_clean_text(raw.get("status")) or "open").lower(), tickers=tickers, is_macro=is_macro,
    )


def normalize_polymarket_market(
    raw: Mapping[str, Any], *, book: Mapping[str, Any] | None = None,
    midpoint: float | None = None, default_observed_at: str | datetime | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> PredictionMarketQuote:
    """Normalize and strictly validate a Polymarket Gamma market + optional CLOB book/mid."""
    if not isinstance(raw, Mapping):
        raise ValueError("Polymarket market must be a mapping")
    default_obs = _opt_utc(default_observed_at, "default_observed_at")
    market_id = _clean_text(_first_present(raw, ("conditionId", "id", "market_id", "slug")))
    if not market_id:
        raise ValueError("missing Polymarket market identifier")
    opt_yes_idx = _check_optional_outcomes(raw)
    invert_gamma = opt_yes_idx == 1
    if book is not None:
        if not isinstance(book, Mapping):
            raise ValueError("CLOB book must be a mapping")
        if "bids" in book or "asks" in book:
            pb = _parse_clob_book(book)
            yes_bid, yes_ask, book_obs = pb["yes_bid"], pb["yes_ask"], pb["observed_at"]
        else:
            yes_bid = _parse_prob(book.get("yes_bid"), field_name="book.yes_bid")
            yes_ask = _parse_prob(book.get("yes_ask"), field_name="book.yes_ask")
            book_obs = _parse_book_timestamp(book.get("observed_at"), field_name="book.observed_at")
    else:
        raw_yes_bid = _parse_prob(raw.get("yes_bid"), field_name="yes_bid")
        raw_yes_ask = _parse_prob(raw.get("yes_ask"), field_name="yes_ask")
        if invert_gamma:
            if raw_yes_bid is None:
                raw_best_ask = _parse_prob(raw.get("bestAsk"), field_name="bestAsk")
                yes_bid = None if raw_best_ask is None else round(1.0 - raw_best_ask, _PRICE_DIGITS)
            else:
                yes_bid = raw_yes_bid
            if raw_yes_ask is None:
                raw_best_bid = _parse_prob(raw.get("bestBid"), field_name="bestBid")
                yes_ask = None if raw_best_bid is None else round(1.0 - raw_best_bid, _PRICE_DIGITS)
            else:
                yes_ask = raw_yes_ask
        else:
            yes_bid = raw_yes_bid if raw_yes_bid is not None else _parse_prob(raw.get("bestBid"), field_name="bestBid")
            yes_ask = raw_yes_ask if raw_yes_ask is not None else _parse_prob(raw.get("bestAsk"), field_name="bestAsk")
        book_obs = None
    mid_val = _parse_prob(midpoint, field_name="midpoint") if midpoint is not None else None
    raw_yes_last = _parse_prob(raw.get("last_price"), field_name="last_price")
    if raw_yes_last is not None:
        last_price = raw_yes_last
    else:
        raw_gamma_last = _parse_prob(raw.get("lastTradePrice"), field_name="lastTradePrice")
        last_price = (
            None
            if raw_gamma_last is None
            else (round(1.0 - raw_gamma_last, _PRICE_DIGITS) if invert_gamma else raw_gamma_last)
        )
    if mid_val is None and yes_bid is None and yes_ask is None and last_price is None:
        op = _parse_json_list_field(raw.get("outcomePrices"), "outcomePrices")
        if op:
            yes_idx = _yes_outcome_index(raw, len(op))
            mid_val = _parse_prob(op[yes_idx], field_name=f"outcomePrices[{yes_idx}]")
    bid, ask, mid, spread = _build_validated_book(yes_bid, yes_ask, midpoint=mid_val, last_price=last_price)
    observed_at = book_obs or _extract_observed_at(raw, ("observed_at", "updatedAt", "updated_at", "timestamp"), default_obs)
    raw_close = _first_present(raw, ("close_time", "endDate", "end_date_iso", "endDateIso"))
    status = "closed" if raw.get("closed") is True else ("inactive" if raw.get("active") is False else (_clean_text(raw.get("status")) or "open").lower())
    topic, tickers, is_macro = _polymarket_mapping(raw, market_id, custom_map)
    return PredictionMarketQuote(
        venue="polymarket", market_id=market_id, title=_clean_text(raw.get("question")) or _clean_text(raw.get("title")) or market_id,
        topic=topic, yes_bid=bid, yes_ask=ask, yes_mid=mid, spread=spread, observed_at=observed_at,
        close_time=_normalize_close_time(raw_close) if raw_close is not None else None, last_price=last_price,
        volume=_parse_num(_first_present(raw, ("volumeNum", "volume")), "volume", nonneg=True),
        open_interest=_parse_num(_first_present(raw, ("openInterest", "liquidityNum", "liquidity")), "open_interest", nonneg=True),
        status=status, tickers=tickers, is_macro=is_macro, token_id=_extract_polymarket_yes_token(raw),
    )


def _get_json(url: str, *, operation: str, params: Mapping[str, Any] | None, timeout: float, max_bytes: int, client: httpx.Client | None) -> Any:
    bounded = _req_int(max_bytes, "max_bytes", hi=MAX_RESPONSE_BYTES)
    return fetch_strict_json(PROVIDER_NAME, url, headers={"Accept": "application/json"}, params=params, timeout=timeout, max_bytes=bounded, operation=operation, client=client)


def fetch_kalshi_markets(
    *, params: Mapping[str, Any] | None = None, series_ticker: str | None = None,
    status: str | None = "open", limit: int = 100, max_pages: int = DEFAULT_MAX_PAGES,
    observed_at: str | datetime | None = None, timeout: float = 15.0,
    max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None, url: str = KALSHI_MARKETS_URL,
) -> MarketFetchBatch:
    """Fetch and validate public Kalshi markets with bounded cursor pagination."""
    default_obs = _opt_utc(observed_at, "observed_at")
    pages = _req_int(max_pages, "max_pages", hi=MAX_PAGES_LIMIT)
    base_query: dict[str, Any] = {
        "limit": _req_int(limit, "limit"), **({"status": status} if status else {}),
        **({"series_ticker": series_ticker} if series_ticker else {}), **(params or {}),
    }
    _req_int(base_query["limit"], "limit")
    raw_cursor = base_query.pop("cursor", None)
    cursor = _clean_text(str(raw_cursor)) if raw_cursor is not None else None
    seen: set[str] = {cursor} if cursor else set()
    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for page in range(pages):
        try:
            payload = _get_json(url, operation="kalshi_markets", params={**base_query, **({"cursor": cursor} if cursor else {})}, timeout=timeout, max_bytes=max_bytes, client=client)
            if not isinstance(payload, Mapping) or not isinstance(payload.get("markets"), list):
                raise SourceFetchError("Kalshi markets response invalid", reason_code="invalid_response")
        except SourceFetchError as exc:
            if page == 0:
                raise
            errors.append({"venue": "kalshi", "market_id": f"page_{page + 1}", "error": _format_error_text(exc)})
            break
        for idx, item in enumerate(payload["markets"]):
            mid = str(item.get("ticker") or f"index_{idx}") if isinstance(item, Mapping) else f"index_{idx}"
            try:
                quotes.append(normalize_kalshi_market(item, default_observed_at=default_obs, custom_map=custom_map))
            except ValueError as exc:
                rejections.append({"venue": "kalshi", "market_id": mid, "reason": strip_url_query(str(exc))})
        next_cursor = _clean_text(payload.get("cursor"))
        if not next_cursor or next_cursor in seen:
            break
        seen.add(next_cursor)
        cursor = next_cursor
    return MarketFetchBatch(tuple(quotes), tuple(rejections), tuple(errors), ("kalshi",))


def fetch_polymarket_book(
    token_id: str, *, timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES,
    client: httpx.Client | None = None, url: str = POLYMARKET_CLOB_BOOK_URL,
) -> dict[str, Any]:
    """Fetch and validate a single Polymarket CLOB order book."""
    if not (token := _clean_text(token_id)):
        raise ValueError("token_id must be a non-empty string")
    return _parse_clob_book(_get_json(url, operation="polymarket_book", params={"token_id": token}, timeout=timeout, max_bytes=max_bytes, client=client))


def fetch_polymarket_midpoint(
    token_id: str, *, timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES,
    client: httpx.Client | None = None, url: str = POLYMARKET_CLOB_MIDPOINT_URL,
) -> float:
    """Fetch and validate a single Polymarket CLOB midpoint price in [0, 1]."""
    if not (token := _clean_text(token_id)):
        raise ValueError("token_id must be a non-empty string")
    payload = _get_json(url, operation="polymarket_midpoint", params={"token_id": token}, timeout=timeout, max_bytes=max_bytes, client=client)
    if not isinstance(payload, Mapping):
        raise ValueError("Polymarket midpoint payload must be a mapping")
    if (mid := _parse_prob(payload.get("mid"), field_name="mid")) is None:
        raise ValueError("Polymarket midpoint missing 'mid'")
    return mid


def fetch_polymarket_markets(
    *, params: Mapping[str, Any] | None = None, active: bool = True, closed: bool = False,
    limit: int = 100, max_pages: int = DEFAULT_MAX_PAGES, enrich_clob: bool = True,
    filter_mapped_only: bool = True, observed_at: str | datetime | None = None,
    timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
    gamma_url: str = POLYMARKET_GAMMA_MARKETS_URL, book_url: str = POLYMARKET_CLOB_BOOK_URL,
    midpoint_url: str = POLYMARKET_CLOB_MIDPOINT_URL,
) -> MarketFetchBatch:
    """Fetch public Polymarket Gamma markets with offset pagination and pre-CLOB filtering."""
    default_obs = _opt_utc(observed_at, "observed_at")
    pages = _req_int(max_pages, "max_pages", hi=MAX_PAGES_LIMIT)
    base_query: dict[str, Any] = {"active": str(active).lower(), "closed": str(closed).lower(), "limit": _req_int(limit, "limit"), **(params or {})}
    page_limit = _req_int(base_query["limit"], "limit")
    explicit_off = "offset" in (params or {})
    offset = _req_int(base_query.pop("offset", 0), "offset", lo=0)
    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for page in range(pages):
        try:
            payload = _get_json(gamma_url, operation="polymarket_gamma", params={**base_query, **({"offset": offset} if offset > 0 or explicit_off else {})}, timeout=timeout, max_bytes=max_bytes, client=client)
            rows = payload if isinstance(payload, list) else ((payload.get("markets") if payload.get("markets") is not None else payload.get("data")) if isinstance(payload, Mapping) else None)
            if not isinstance(rows, list):
                raise SourceFetchError("Polymarket Gamma response invalid", reason_code="invalid_response")
        except SourceFetchError as exc:
            if page == 0:
                raise
            errors.append({"venue": "polymarket", "market_id": f"page_{page + 1}", "error": _format_error_text(exc)})
            break
        for idx, item in enumerate(rows):
            mid_label = str(_first_present(item, ("conditionId", "id", "slug")) or f"index_{idx}") if isinstance(item, Mapping) else f"index_{idx}"
            try:
                if not isinstance(item, Mapping):
                    raise ValueError("Polymarket market must be a mapping")
                if filter_mapped_only:
                    cand_id = _clean_text(_first_present(item, ("conditionId", "id", "market_id", "slug"))) or ""
                    if _polymarket_mapping(item, cand_id, custom_map) == (None, (), False):
                        continue
                _check_optional_outcomes(item)
                ob_on = item.get("enableOrderBook") is not False and item.get("enable_order_book") is not False
                tok = _extract_polymarket_yes_token(item) if (enrich_clob and ob_on) else None
                book = fetch_polymarket_book(tok, timeout=timeout, max_bytes=max_bytes, client=client, url=book_url) if tok else None
                mid: float | None = None
                if tok and book is not None and (book["yes_bid"] is None or book["yes_ask"] is None):
                    try:
                        mid = fetch_polymarket_midpoint(tok, timeout=timeout, max_bytes=max_bytes, client=client, url=midpoint_url)
                    except SourceFetchError as exc:
                        if exc.reason_code == "http_error" and exc.http_status == 404:
                            mid = None
                        else:
                            raise
                quotes.append(normalize_polymarket_market(item, book=book, midpoint=mid, default_observed_at=default_obs, custom_map=custom_map))
            except ValueError as exc:
                rejections.append({"venue": "polymarket", "market_id": mid_label, "reason": strip_url_query(str(exc))})
            except SourceFetchError as exc:
                msg = _format_error_text(exc)
                errors.append({"venue": "polymarket", "market_id": mid_label, "error": msg})
                rejections.append({"venue": "polymarket", "market_id": mid_label, "reason": msg})
        if len(rows) < page_limit:
            break
        offset += len(rows)
    return MarketFetchBatch(tuple(quotes), tuple(rejections), tuple(errors), ("polymarket",))


def fetch_all_prediction_markets(
    *, venues: Sequence[str] = ("kalshi", "polymarket"), enrich_clob: bool = True,
    filter_mapped_only: bool = True, series_ticker: str | None = None,
    observed_at: str | datetime | None = None, limit: int = 100, max_pages: int = DEFAULT_MAX_PAGES,
    timeout: float = 15.0, max_bytes: int = MAX_RESPONSE_BYTES, client: httpx.Client | None = None,
    custom_map: Mapping[tuple[str, str], TopicMapping] | None = None,
) -> MarketFetchBatch:
    """Fetch selected venues with fail-isolation so one failing venue preserves siblings."""
    norm_venues: list[str] = []
    for raw_v in venues:
        if (v := str(raw_v).strip().lower()) not in VALID_VENUES:
            raise ValueError(f"unsupported prediction-market venue: {raw_v!r}")
        if v not in norm_venues:
            norm_venues.append(v)
    common: dict[str, Any] = dict(
        limit=_req_int(limit, "limit"), max_pages=_req_int(max_pages, "max_pages", hi=MAX_PAGES_LIMIT),
        observed_at=_opt_utc(observed_at, "observed_at"), timeout=timeout,
        max_bytes=_req_int(max_bytes, "max_bytes", hi=MAX_RESPONSE_BYTES), client=client, custom_map=custom_map,
    )
    quotes: list[PredictionMarketQuote] = []
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    for venue in norm_venues:
        try:
            batch = fetch_kalshi_markets(series_ticker=series_ticker, **common) if venue == "kalshi" else fetch_polymarket_markets(enrich_clob=enrich_clob, filter_mapped_only=filter_mapped_only, **common)
        except SourceFetchError as exc:
            errors.append({"venue": venue, "market_id": "*", "error": _format_error_text(exc)})
            continue
        quotes.extend(batch.quotes)
        rejections.extend(batch.rejections)
        errors.extend(batch.errors)
    return MarketFetchBatch(tuple(quotes), tuple(rejections), tuple(errors), tuple(sorted(norm_venues)))


def quote_to_enrichment_item(quote: PredictionMarketQuote) -> dict[str, Any]:
    """Project a validated quote into the shared S4/S5 prompt enrichment schema."""
    return {
        "venue": quote.venue, "market_id": quote.market_id, "title": quote.title, "topic": quote.topic,
        "yes_mid": quote.yes_mid, "yes_bid": quote.yes_bid, "yes_ask": quote.yes_ask,
        "spread": quote.spread, "observed_at": quote.observed_at,
    }


def _collect_error_map(raw_errors: Sequence[Mapping[str, str]]) -> tuple[dict[str, str], set[str]]:
    errors_map: dict[str, str] = {}
    error_venues: set[str] = set()
    for entry in raw_errors:
        venue = str(entry.get("venue") or "unknown").strip().lower()
        mid = str(entry.get("market_id") or "*").strip()
        msg = _format_error_text(entry.get("error") or "provider error")
        key = venue if mid == "*" else f"{venue}:{mid}"
        error_venues.add(venue)
        prev = errors_map.get(key)
        errors_map[key] = msg if prev is None else (prev if msg in prev else f"{prev}; {msg}")
    return {k: errors_map[k] for k in sorted(errors_map)}, error_venues


def build_prediction_market_enrichment(
    source: MarketFetchBatch | Sequence[PredictionMarketQuote],
    *, tickers: Iterable[str] | None = None, max_per_ticker: int = 5, max_macro: int = 10,
) -> dict[str, Any]:
    """Build ``enrichment['prediction_markets']`` propagating partial and total venue errors."""
    is_batch = isinstance(source, MarketFetchBatch)
    quotes = source.quotes if is_batch else tuple(source)
    venues = sorted((set(source.venues) if is_batch else set()) | {q.venue for q in quotes})
    errors_map, error_venues = _collect_error_map(source.errors) if is_batch else ({}, set())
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
        if max_per_ticker > 0:
            for sym in dict.fromkeys(t.strip().upper() for t in q.tickers if t.strip()):
                if allowed is not None and sym not in allowed:
                    continue
                bucket = by_ticker.get(sym)
                if bucket is None:
                    by_ticker[sym] = [item]
                elif len(bucket) < max_per_ticker:
                    bucket.append(item)
        if q.is_macro and len(macro) < max_macro:
            macro.append(item)
    payload: dict[str, Any] = {
        "by_ticker": {k: by_ticker[k] for k in sorted(by_ticker)},
        "macro": macro,
        "meta": {"rejected_count": source.rejected_count if is_batch else 0, "venues": venues, "errors": dict(errors_map)},
    }
    if errors_map:
        payload["errors"] = dict(errors_map)
        if venues and not quotes and error_venues >= set(venues):
            payload["error"] = "; ".join(f"{k}: {v}" for k, v in errors_map.items())
    return payload


class PredictionMarketsSource:
    """Tier-2 optional enrichment source (default OFF; 0 live calls unless enabled)."""

    name: str = PROVIDER_NAME
    requires_api_key: bool = False

    def __init__(self, *, enabled: bool = False, client: httpx.Client | None = None, custom_map: Mapping[tuple[str, str], TopicMapping] | None = None) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool")
        self._enabled, self._client, self._custom_map = enabled, client, custom_map

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_available(self) -> bool:
        return self._enabled

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Dispatch opt-in public market queries; returns empty payload when disabled."""
        if not self._enabled:
            return {"by_ticker": {}, "macro": [], "meta": {"rejected_count": 0, "venues": [], "errors": {}}}
        method = str(params.get("method") or "enrichment").strip().lower()
        if method not in ("enrichment", "snapshot", "markets"):
            return {"error": f"Unknown method '{method}'", "reason_code": "invalid_response"}
        vp = params.get("venues", ("kalshi", "polymarket"))
        venues: Sequence[str] = (("kalshi", "polymarket") if vp.lower() == "all" else (vp,)) if isinstance(vp, str) else tuple(vp)
        raw_obs = params.get("observed_at")
        batch = fetch_all_prediction_markets(
            venues=venues, enrich_clob=bool(params.get("enrich_clob", True)),
            filter_mapped_only=bool(params.get("filter_mapped_only", True)),
            series_ticker=params.get("series_ticker"),
            observed_at=datetime.now(timezone.utc) if raw_obs is None else raw_obs,
            limit=_req_int(params.get("limit", 100), "limit"),
            max_pages=_req_int(params.get("max_pages", DEFAULT_MAX_PAGES), "max_pages", hi=MAX_PAGES_LIMIT),
            timeout=params.get("timeout", 15.0), max_bytes=params.get("max_bytes", MAX_RESPONSE_BYTES),
            client=self._client, custom_map=self._custom_map,
        )
        if method == "enrichment":
            return build_prediction_market_enrichment(batch, tickers=params.get("tickers"))
        errors_map, _ = _collect_error_map(batch.errors)
        return {
            "quotes": [asdict(q) for q in batch.quotes], "rejections": list(batch.rejections),
            "errors": list(batch.errors),
            "meta": {"rejected_count": batch.rejected_count, "venues": list(batch.venues), "errors": errors_map},
        }


__all__ = [
    "DEFAULT_MAX_PAGES", "KALSHI_MARKETS_URL", "MAX_PAGES_LIMIT", "MAX_RESPONSE_BYTES",
    "POLYMARKET_CLOB_BOOK_URL", "POLYMARKET_CLOB_MIDPOINT_URL", "POLYMARKET_GAMMA_MARKETS_URL",
    "PROVIDER_NAME", "STATIC_MACRO_TOPICS", "STATIC_MARKET_TOPIC_MAP", "STATIC_TOPIC_TICKERS",
    "VALID_VENUES", "MarketFetchBatch", "PredictionMarketQuote", "PredictionMarketsSource",
    "TopicMapping", "build_prediction_market_enrichment", "fetch_all_prediction_markets",
    "fetch_kalshi_markets", "fetch_polymarket_book", "fetch_polymarket_markets",
    "fetch_polymarket_midpoint", "normalize_kalshi_market", "normalize_polymarket_market",
    "normalize_utc_timestamp", "parse_utc_timestamp", "quote_to_enrichment_item",
    "resolve_static_mapping",
]
