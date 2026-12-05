"""Behavioral and real-world API regression tests for prediction_markets."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tradingagents.strategies.config import GenerationConfig
from tradingagents.strategies.data_sources import prediction_markets as pm
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.prediction_markets import (
    KALSHI_MARKETS_URL,
    MAX_PAGES_LIMIT,
    MAX_RESPONSE_BYTES,
    POLYMARKET_CLOB_BOOK_URL,
    POLYMARKET_CLOB_MIDPOINT_URL,
    POLYMARKET_GAMMA_MARKETS_URL,
    STATIC_MARKET_TOPIC_MAP,
    MarketFetchBatch,
    PredictionMarketsSource,
    TopicMapping,
    build_prediction_market_enrichment,
    fetch_all_prediction_markets,
    fetch_kalshi_markets,
    fetch_polymarket_markets,
    fetch_polymarket_midpoint,
    normalize_kalshi_market,
    normalize_polymarket_market,
    normalize_utc_timestamp,
    resolve_static_mapping,
)
from tradingagents.strategies.data_sources.registry import build_default_registry
from tradingagents.strategies.data_sources.request_policy import (
    PROVIDER_LIMITS,
    current_provider_deadline,
    provider_budget,
)
from tradingagents.strategies.orchestration._io import SOURCE_TAXONOMY

EXPECTED_ITEM_KEYS = frozenset(
    {"venue", "market_id", "title", "topic", "yes_mid", "yes_bid", "yes_ask", "spread", "observed_at"}
)


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _mock_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_worktree_import_and_taxonomy_rate_limits() -> None:
    assert_worktree_import(pm)
    assert "prediction_markets" in SOURCE_TAXONOMY.optional_enrichment
    assert SOURCE_TAXONOMY.tier_for("prediction_markets") == "tier2_optional_enrichment"
    assert SOURCE_TAXONOMY.is_tier2("prediction_markets") is True
    assert SOURCE_TAXONOMY.is_tier1("prediction_markets") is False
    assert PROVIDER_LIMITS["prediction_markets"] == ((10, 1),)
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    assert "edgar" not in SOURCE_TAXONOMY.all_sources
    with pytest.raises(KeyError):
        SOURCE_TAXONOMY.tier_for("edgar")


def test_default_off_registry_and_zero_network_calls() -> None:
    assert GenerationConfig().prediction_market_enrichment is False
    reg_default = build_default_registry()
    src = reg_default.get("prediction_markets")
    assert isinstance(src, PredictionMarketsSource)
    assert src.requires_api_key is False and src.is_available() is False
    assert "prediction_markets" not in reg_default.available_sources()

    called = 0

    def _never_called(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={})

    disabled = PredictionMarketsSource(enabled=False, client=_mock_client(_never_called))
    result = disabled.fetch({"method": "enrichment", "tickers": ["TLT"]})
    assert called == 0
    assert result == {"by_ticker": {}, "macro": [], "meta": {"rejected_count": 0, "venues": [], "errors": {}}}

    assert build_default_registry(GenerationConfig(prediction_market_enrichment=True)).get("prediction_markets").is_available() is True
    assert build_default_registry({"prediction_market_enrichment": True}).get("prediction_markets").is_available() is True
    with pytest.raises(ValueError, match="bool"):
        build_default_registry({"prediction_market_enrichment": "true"})


def test_utc_timestamp_postgres_offset_overflow_and_naive_rejection() -> None:
    t_plus2 = normalize_utc_timestamp("2026-05-01T14:00:00+02:00")
    t_minus5 = normalize_utc_timestamp("2026-05-01T07:00:00-05:00")
    t_z = normalize_utc_timestamp("2026-05-01T12:00:00Z")
    t_lower_z = normalize_utc_timestamp("2026-05-01T12:00:00z")
    t_dt = normalize_utc_timestamp(datetime(2026, 5, 1, 9, 0, tzinfo=timezone(timedelta(hours=-3))))
    assert t_plus2 == t_minus5 == t_z == t_lower_z == t_dt == "2026-05-01T12:00:00.000000Z"

    # Postgres 2-digit +00 offset & space separator (#49).
    assert normalize_utc_timestamp("2026-05-01 12:00:00.123456+00") == "2026-05-01T12:00:00.123456Z"
    assert normalize_utc_timestamp("2026-05-01 14:00:00+02") == "2026-05-01T12:00:00.000000Z"

    t_half = normalize_utc_timestamp("2026-05-01T12:00:00.5Z")
    t_nano = normalize_utc_timestamp("2026-05-01T12:00:00.123456789Z")
    assert t_z < t_nano < t_half
    assert t_nano == "2026-05-01T12:00:00.123456Z"
    assert t_half == "2026-05-01T12:00:00.500000Z"

    for bad in (
        "2026-05-01T12:00:00",
        "2026-05-01",
        datetime(2026, 5, 1, 12, 0, 0),
        datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-2))),
        "9999-12-31T23:00:00-02:00",
        "0001-01-01T00:30:00+02:00",
        "",
        "   ",
        "not-a-timestamp",
        "2026-02-30T12:00:00Z",
    ):
        with pytest.raises(ValueError):
            normalize_utc_timestamp(bad)  # type: ignore[arg-type]


def test_kalshi_prices_empty_sentinel_fixed_point_and_isolation() -> None:
    payload = {
        "markets": [
            {
                "ticker": "KXFED-26JUN-H25",
                "series_ticker": "KXFED",
                "title": "Fed holds rates in June",
                "yes_bid": 56,
                "yes_ask": 58,
                "last_price": 57,
                "volume": 12000,
                "open_interest": 4500,
                "updated_time": "2026-05-01T14:00:00+02:00",
                "close_time": "2026-06-18T18:00:00Z",
            },
            {
                "ticker": "KXCPI-26MAY-T30",
                "series_ticker": "KXCPI",
                "title": "US CPI above 3.0%",
                "yes_bid_dollars": "0.31",
                "yes_ask_dollars": "0.35",
                "last_price_dollars": "0.33",
                "yes_bid": 99,
                "yes_ask": 99,
                "volume_fp": "12345.75",
                "open_interest_fp": "6789.25",
                "volume": 1,
                "open_interest": 2,
                "updated_time": "2026-05-01 07:00:00-05",
                "close_time": "2026-06-12T12:30:00Z",
            },
            {
                "ticker": "KXFED-EMPTY-WITH-LAST",
                "title": "Empty 0/100 book with valid last_price",
                "yes_bid": 0,
                "yes_ask": 100,
                "last_price": 62,
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {
                "ticker": "KXREAL-EDGE",
                "title": "Real 0/1 tight boundary",
                "yes_bid": 0,
                "yes_ask": 1,
                "updated_time": "2026-05-01T12:00:00Z",
            },
            # Rejected markets:
            {
                "ticker": "KXEMPTY-UNPRICED",
                "yes_bid": 0,
                "yes_ask": 100,
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {
                "ticker": "KXEMPTY-DOLLARS-UNPRICED",
                "yes_bid_dollars": "0.00",
                "yes_ask_dollars": "1.00",
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {"ticker": "BAD-CROSSED", "yes_bid": 62, "yes_ask": 58, "updated_time": "2026-05-01T12:00:00Z"},
            {"ticker": "BAD-RANGE", "yes_bid_dollars": "1.05", "yes_ask_dollars": "1.10", "updated_time": "2026-05-01T12:00:00Z"},
            {"ticker": "BAD-NAN", "yes_bid_dollars": "NaN", "yes_ask_dollars": "0.50", "updated_time": "2026-05-01T12:00:00Z"},
            {"ticker": "BAD-VOL-FP", "yes_bid": 40, "yes_ask": 42, "volume_fp": "-1.5", "volume": 10, "updated_time": "2026-05-01T12:00:00Z"},
            {"ticker": "BAD-MISSING-TS", "yes_bid": 40, "yes_ask": 42},
            {"ticker": "BAD-NAIVE-TS", "yes_bid": 40, "yes_ask": 42, "updated_time": "2026-05-01T12:00:00"},
        ]
    }

    with _mock_client(lambda _req: httpx.Response(200, json=payload)) as client:
        batch = fetch_kalshi_markets(client=client)

    assert batch.venues == ("kalshi",)
    assert len(batch.quotes) == 4
    assert {r["market_id"] for r in batch.rejections} == {
        "KXEMPTY-UNPRICED",
        "KXEMPTY-DOLLARS-UNPRICED",
        "BAD-CROSSED",
        "BAD-RANGE",
        "BAD-NAN",
        "BAD-VOL-FP",
        "BAD-MISSING-TS",
        "BAD-NAIVE-TS",
    }

    by_id = {q.market_id: q for q in batch.quotes}
    fed = by_id["KXFED-26JUN-H25"]
    assert (fed.yes_bid, fed.yes_ask, fed.yes_mid, fed.spread) == (0.56, 0.58, 0.57, 0.02)
    assert fed.topic == "fed_rates" and fed.is_macro is True and set(fed.tickers) == {"TLT", "SHY", "SPY"}

    cpi = by_id["KXCPI-26MAY-T30"]
    assert (cpi.yes_bid, cpi.yes_ask, cpi.yes_mid, cpi.spread) == (0.31, 0.35, 0.33, 0.04)
    assert cpi.volume == pytest.approx(12345.75)
    assert cpi.open_interest == pytest.approx(6789.25)
    assert cpi.observed_at == "2026-05-01T12:00:00.000000Z"

    # Empty 0/100 sentinel drops fake bid/ask/spread and falls back to last_price.
    empty_last = by_id["KXFED-EMPTY-WITH-LAST"]
    assert (empty_last.yes_bid, empty_last.yes_ask, empty_last.yes_mid, empty_last.spread) == (None, None, 0.62, None)
    assert empty_last.topic == "fed_rates"  # matched via KXFED- prefix

    real_edge = by_id["KXREAL-EDGE"]
    assert (real_edge.yes_bid, real_edge.yes_ask, real_edge.yes_mid, real_edge.spread) == (0.0, 0.01, 0.005, 0.01)
    assert real_edge.topic is None and real_edge.tickers == ()

    with pytest.raises(ValueError, match="finite"):
        normalize_kalshi_market({"ticker": "X", "yes_bid": float("nan"), "yes_ask": 50, "updated_time": "2026-05-01T12:00:00Z"})
    with pytest.raises(ValueError, match="finite"):
        normalize_kalshi_market({"ticker": "X", "yes_bid": 10**400, "yes_ask": 50, "updated_time": "2026-05-01T12:00:00Z"})
    with pytest.raises(ValueError, match="out of"):
        normalize_kalshi_market({"ticker": "X", "yes_bid_dollars": "1.50", "yes_bid": 40, "yes_ask": 50, "updated_time": "2026-05-01T12:00:00Z"})


def test_kalshi_cursor_pagination_series_ticker_and_loop_guard() -> None:
    seen_queries: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        seen_queries.append(q)
        cur = q.get("cursor")
        if cur is None:
            return httpx.Response(200, json={
                "markets": [{"ticker": "KXFED-P1", "yes_bid": 40, "yes_ask": 44, "updated_time": "2026-05-01T12:00:00Z"}],
                "cursor": "c2",
            })
        if cur == "c2":
            return httpx.Response(200, json={
                "markets": [{"ticker": "KXFED-P2", "yes_bid": 50, "yes_ask": 54, "updated_time": "2026-05-01T12:00:00Z"}],
                "cursor": "c2",  # repeated cursor must terminate loop
            })
        return httpx.Response(200, json={"markets": []})

    with _mock_client(_handler) as client:
        batch = fetch_all_prediction_markets(venues=("kalshi",), series_ticker="KXFED", limit=1, max_pages=5, client=client)

    assert [q.market_id for q in batch.quotes] == ["KXFED-P1", "KXFED-P2"]
    assert len(seen_queries) == 2
    assert seen_queries[0]["series_ticker"] == "KXFED" and "cursor" not in seen_queries[0]
    assert seen_queries[1]["cursor"] == "c2"

    # Page 2 HTTP error preserves page 1 data and propagates error in batch.errors.
    def _page2_fail(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("cursor") == "c2":
            return httpx.Response(503, text="down")
        return httpx.Response(200, json={
            "markets": [{"ticker": "KXFED-P1", "yes_bid": 40, "yes_ask": 44, "updated_time": "2026-05-01T12:00:00Z"}],
            "cursor": "c2",
        })

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_page2_fail) as client:
            partial = fetch_kalshi_markets(max_pages=3, client=client)
    assert [q.market_id for q in partial.quotes] == ["KXFED-P1"]
    assert len(partial.errors) == 1 and partial.errors[0]["market_id"] == "page_2"

    with pytest.raises(ValueError, match="max_pages"):
        fetch_kalshi_markets(max_pages=MAX_PAGES_LIMIT + 1)
    with pytest.raises(ValueError, match="max_pages"):
        fetch_kalshi_markets(max_pages=0)


def test_polymarket_pre_clob_filtering_orderbook_false_epoch_ms_and_non_binary() -> None:
    unmapped_rows = [
        {
            "conditionId": f"pm-unmapped-{i}",
            "slug": f"celebrity-gossip-market-{i}",
            "question": f"Unmapped market {i}",
            "outcomes": '["Yes", "No"]',
            "clobTokenIds": f'["tok-unmapped-y-{i}", "tok-unmapped-n-{i}"]',
            "updatedAt": "2026-05-01T12:00:00Z",
        }
        for i in range(25)
    ]
    gamma_rows = [
        *unmapped_rows,
        {
            "conditionId": "pm-fed-may",
            "slug": "fed-decision-in-may-2026",
            "question": "Will Fed cut in May 2026?",
            "outcomes": '["No", "Yes"]',
            "clobTokenIds": '["tok-no-1", "tok-yes-1"]',
            "updatedAt": "2026-05-01 12:00:00+00",
            "end_date_iso": "2026-06-30",
            "volumeNum": 50000,
        },
        {
            "conditionId": "pm-no-ob",
            "eventSlug": "us-cpi-may-2026",
            "question": "AMM-only CPI market (enableOrderBook=False)",
            "enableOrderBook": False,
            "outcomes": '["No", "Yes"]',
            "outcomePrices": '["0.38", "0.62"]',
            "clobTokenIds": '["tok-no-amm", "tok-yes-amm"]',
            "updatedAt": "2026-05-01T12:00:00Z",
            "end_date_iso": "2026-05-31",
        },
        {
            "conditionId": "pm-one-sided",
            "eventSlug": "gold-price",
            "question": "Gold above $3500?",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-yes-2", "tok-no-2"],
            "updatedAt": "2026-05-01T12:05:00Z",
            "endDate": "2026-12-31T23:59:00Z",
        },
        {
            "conditionId": "pm-sports-3way",
            "eventSlug": "us-gdp",  # mapped, still must reject before CLOB!
            "question": "Who wins?",
            "outcomes": '["Lakers", "Celtics", "Draw"]',
            "clobTokenIds": '["t1", "t2", "t3"]',
            "outcomePrices": '["0.42", "0.40", "0.18"]',
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        {
            "conditionId": "pm-crossed",
            "eventSlug": "us-cpi",
            "question": "Crossed CLOB book",
            "outcomes": '["Yes", "No"]',
            "clobTokenIds": '["tok-yes-crossed", "tok-no-crossed"]',
            "updatedAt": "2026-05-01T12:00:00Z",
        },
    ]

    clob_book_calls: list[str] = []
    epoch_ms_ts = int(datetime(2026, 5, 1, 12, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(POLYMARKET_GAMMA_MARKETS_URL):
            return httpx.Response(200, json=gamma_rows)
        if url.startswith(POLYMARKET_CLOB_BOOK_URL):
            tok = request.url.params["token_id"]
            clob_book_calls.append(tok)
            if tok == "tok-yes-1":
                return httpx.Response(200, json={
                    "bids": [{"price": "0.38", "size": "10"}, {"price": "0.42", "size": "5"}],
                    "asks": [{"price": "0.49", "size": "8"}, {"price": "0.46", "size": "4"}],
                    "timestamp": epoch_ms_ts,  # integer epoch-ms (#49)
                })
            if tok == "tok-yes-2":
                return httpx.Response(200, json={
                    "bids": [{"price": "0.60", "size": "10"}],
                    "asks": [],
                    "timestamp": str(epoch_ms_ts + 300_000),  # numeric str epoch-ms
                })
            if tok == "tok-yes-crossed":
                return httpx.Response(200, json={
                    "bids": [{"price": "0.70", "size": "1"}],
                    "asks": [{"price": "0.65", "size": "1"}],
                    "timestamp": "2026-05-01T12:00:00Z",
                })
            return httpx.Response(404, json={"error": "no order book"})
        if url.startswith(POLYMARKET_CLOB_MIDPOINT_URL):
            return httpx.Response(200, json={"mid": "0.625"})
        return httpx.Response(404)

    with _mock_client(_handler) as client:
        batch = fetch_polymarket_markets(client=client)
        direct_mid = fetch_polymarket_midpoint("tok-yes-2", client=client)

    assert direct_mid == 0.625
    # Only the 3 mapped binary order-book-enabled markets hit CLOB (0 unmapped, 0 enableOrderBook=False, 0 non-binary).
    assert clob_book_calls == ["tok-yes-1", "tok-yes-2", "tok-yes-crossed"]
    assert len(batch.quotes) == 3
    assert {r["market_id"] for r in batch.rejections} == {"pm-sports-3way", "pm-crossed"}

    by_id = {q.market_id: q for q in batch.quotes}
    fed = by_id["pm-fed-may"]
    assert fed.token_id == "tok-yes-1"
    assert fed.topic == "fed_rates" and fed.is_macro is True
    assert (fed.yes_bid, fed.yes_ask, fed.yes_mid, fed.spread) == (0.42, 0.46, 0.44, 0.04)
    assert fed.observed_at == "2026-05-01T12:01:00.000000Z"
    assert fed.close_time == "2026-06-30T23:59:59.000000Z"

    amm = by_id["pm-no-ob"]
    assert (amm.yes_bid, amm.yes_ask, amm.yes_mid, amm.spread) == (None, None, 0.62, None)
    assert amm.close_time == "2026-05-31T23:59:59.000000Z"
    assert amm.topic == "us_cpi"

    gold = by_id["pm-one-sided"]
    assert (gold.yes_bid, gold.yes_ask, gold.yes_mid, gold.spread) == (0.6, None, 0.625, None)
    assert gold.observed_at == "2026-05-01T12:06:00.000000Z"

    # Non-binary outcomes rejected even when bestBid/bestAsk are set; missing outcomes rejected for outcomePrices.
    for bad_raw in (
        {"conditionId": "b1", "outcomes": ["Lakers", "Celtics", "Draw"], "bestBid": "0.40", "bestAsk": "0.45", "updatedAt": "2026-05-01T12:00:00Z"},
        {"conditionId": "b2", "outcomes": ["Lakers", "Celtics"], "outcomePrices": ["0.55", "0.45"], "updatedAt": "2026-05-01T12:00:00Z"},
        {"conditionId": "b3", "outcomePrices": '["0.38", "0.62"]', "updatedAt": "2026-05-01T12:00:00Z"},
        {"conditionId": "b4", "bestBid": "0.40", "bestAsk": "0.45", "updatedAt": "2026-05-01"},  # date-only observed_at rejected
    ):
        with pytest.raises(ValueError):
            normalize_polymarket_market(bad_raw)

    # Explicit midpoint outside two-sided [yes_bid, yes_ask] rejected; inside accepted.
    with pytest.raises(ValueError, match="midpoint"):
        normalize_polymarket_market({"conditionId": "pm-bad-mid", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": 0.40, "yes_ask": 0.50}, midpoint=0.90)
    assert normalize_polymarket_market({"conditionId": "pm-ok-mid", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": 0.40, "yes_ask": 0.50}, midpoint=0.47).yes_mid == 0.47

    # CLOB timestamp rejects bool and out-of-range epoch-ms.
    for bad_ts in (True, 10**20):
        with pytest.raises(ValueError):
            normalize_polymarket_market({"conditionId": "pm-ts", "updatedAt": "2026-05-01T12:00:00Z"}, book={"bids": [{"price": "0.5"}], "asks": [], "timestamp": bad_ts})


def test_polymarket_offset_pagination_and_unfiltered_mode() -> None:
    offsets: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        off = request.url.params.get("offset")
        offsets.append(off)
        if off is None:
            return httpx.Response(200, json=[
                {"conditionId": "p1", "outcomes": ["Yes", "No"], "outcomePrices": ["0.40", "0.60"], "updatedAt": "2026-05-01T12:00:00Z"},
                {"conditionId": "p2", "outcomes": ["No", "Yes"], "outcomePrices": ["0.35", "0.65"], "updatedAt": "2026-05-01T12:00:00Z"},
            ])
        return httpx.Response(200, json=[
            {"conditionId": "p3", "outcomes": ["Yes", "No"], "outcomePrices": ["0.55", "0.45"], "updatedAt": "2026-05-01T12:00:00Z"},
        ])

    with _mock_client(_handler) as client:
        batch = fetch_polymarket_markets(limit=2, max_pages=5, enrich_clob=False, filter_mapped_only=False, client=client)
    assert offsets == [None, "2"]
    assert [(q.market_id, q.yes_mid) for q in batch.quotes] == [("p1", 0.4), ("p2", 0.65), ("p3", 0.55)]


def test_explicit_prefix_mapping_without_fuzzy_matches() -> None:
    assert ("polymarket", "fed-decision-") in STATIC_MARKET_TOPIC_MAP
    assert ("kalshi", "KXFED-") in STATIC_MARKET_TOPIC_MAP

    assert resolve_static_mapping("polymarket", "fed-decision-in-may-2026") == ("fed_rates", ("TLT", "SHY", "SPY"), True)
    assert resolve_static_mapping("kalshi", "KXFED-26MAY-T4.25") == ("fed_rates", ("TLT", "SHY", "SPY"), True)

    # Zero fuzzy / substring / non-delimited matching; bare trailing-hyphen key rejected.
    for venue, key in (
        ("kalshi", "UNMAPPED-AAPL-FED-TITLE"),
        ("kalshi", "FEDERAL-26MAY"),
        ("kalshi", "KXFED-"),
        ("polymarket", "will-fed-decision-cut"),
        ("polymarket", "fed-decisions-2026"),
        ("polymarket", "fed-decision-"),
    ):
        assert resolve_static_mapping(venue, key) == (None, (), False)

    custom = {
        ("polymarket", "fed-decision-special-"): TopicMapping("custom_fed", ("QQQ",), is_macro=False),
        ("polymarket", "fed-decision-in-may-2026"): TopicMapping("exact_override", ("IEF",), is_macro=False),
    }
    assert resolve_static_mapping("polymarket", "fed-decision-in-may-2026", custom_map=custom) == ("exact_override", ("IEF",), False)
    assert resolve_static_mapping("polymarket", "fed-decision-special-june", custom_map=custom) == ("custom_fed", ("QQQ",), False)


def test_budget_bound_reads_4mib_cap_and_query_stripped_errors() -> None:
    # Verify read_bounded_response executes INSIDE an active budget honoring timeout=1.5 (#49).
    seen_remaining: list[float] = []

    class _BudgetCheckingStream(httpx.SyncByteStream):
        def __iter__(self):
            dl = current_provider_deadline("prediction_markets")
            assert dl is not None, "response read ran outside active provider budget"
            seen_remaining.append(dl - time.monotonic())
            yield b'{"markets": []}'

    with _mock_client(lambda _req: httpx.Response(200, stream=_BudgetCheckingStream())) as client:
        fetch_kalshi_markets(timeout=1.5, client=client)
    assert len(seen_remaining) == 1 and 0.0 < seen_remaining[0] <= 1.6

    with pytest.raises(ValueError, match="max_bytes"):
        fetch_kalshi_markets(max_bytes=MAX_RESPONSE_BYTES + 1)

    with _mock_client(lambda _req: httpx.Response(200, headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)}, content=b"{}")) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            fetch_kalshi_markets(client=client)
        assert exc_info.value.reason_code == "invalid_response"

    class _OverLimitStream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = b"a" * 65536
            for _ in range((MAX_RESPONSE_BYTES // len(chunk)) + 2):
                yield chunk

    with _mock_client(lambda _req: httpx.Response(200, stream=_OverLimitStream())) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            fetch_kalshi_markets(client=client)
        assert exc_info.value.reason_code == "invalid_response"

    secret = "SUPER_SECRET_TOKEN_98765"

    def _transport_fail(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed to reach {KALSHI_MARKETS_URL}?api_key={secret}&cursor=1")

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_transport_fail) as client:
            with pytest.raises(SourceFetchError) as err:
                fetch_kalshi_markets(url=f"{KALSHI_MARKETS_URL}?api_key={secret}", params={"token": secret}, client=client)
    assert secret not in str(err.value) and "?..." in str(err.value)


def test_error_propagation_partial_and_total_503_outage_and_default_observed_at() -> None:
    custom_map = {("polymarket", "pm-aapl-q3"): TopicMapping("earnings", ("AAPL",), is_macro=False)}

    def _partial_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(KALSHI_MARKETS_URL):
            return httpx.Response(503, text="upstream outage ?secret=LEAKME")
        return httpx.Response(200, json=[
            {"conditionId": "pm-fed", "eventSlug": "fed-decision", "question": "Fed holds", "bestBid": "0.50", "bestAsk": "0.54", "updatedAt": "2026-05-01T10:00:00Z"},
            {"conditionId": "pm-fed", "eventSlug": "fed-decision", "question": "Fed holds", "bestBid": "0.60", "bestAsk": "0.64", "updatedAt": "2026-05-01T12:00:00Z"},
            {"conditionId": "pm-aapl-q3", "question": "AAPL beats?", "bestBid": "0.68", "bestAsk": "0.72", "updatedAt": "2026-05-01T12:00:00Z"},
            {"conditionId": "pm-unmapped", "question": "Fed & AAPL noise", "bestBid": "0.40", "bestAsk": "0.45", "updatedAt": "2026-05-01T12:00:00Z"},
            {"conditionId": "pm-bad", "eventSlug": "us-cpi", "bestBid": "0.90", "bestAsk": "0.10", "updatedAt": "2026-05-01T12:00:00Z"},
        ])

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_partial_handler) as client:
            batch = fetch_all_prediction_markets(enrich_clob=False, client=client, custom_map=custom_map)

    assert len(batch.errors) == 1 and batch.errors[0]["venue"] == "kalshi"
    assert "LEAKME" not in batch.errors[0]["error"]
    assert batch.rejected_count == 1

    # Partial outage propagates errors in meta["errors"] + top-level "errors", WITHOUT top-level "error".
    enrichment = build_prediction_market_enrichment(batch, tickers=["AAPL", "TLT"])
    assert set(enrichment.keys()) == {"by_ticker", "macro", "meta", "errors"}
    assert "kalshi" in enrichment["errors"] and enrichment["meta"]["errors"] == enrichment["errors"]
    assert enrichment["meta"]["rejected_count"] == 1
    assert enrichment["meta"]["venues"] == ["kalshi", "polymarket"]
    assert "error" not in enrichment
    assert set(enrichment["by_ticker"].keys()) == {"AAPL", "TLT"}
    tlt_item = enrichment["by_ticker"]["TLT"][0]
    assert set(tlt_item.keys()) == EXPECTED_ITEM_KEYS and tlt_item["yes_mid"] == 0.62
    assert len(enrichment["macro"]) == 1 and enrichment["macro"][0]["market_id"] == "pm-fed"
    json.dumps(enrichment, allow_nan=False)

    # All-venue 503 outage (#50 P1 #4): sets meta["errors"], top-level "errors", AND top-level "error".
    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(lambda _req: httpx.Response(503, text="unavailable")) as client:
            outage = PredictionMarketsSource(enabled=True, client=client).fetch({"method": "enrichment", "tickers": ["SPY"]})
    assert set(outage["errors"].keys()) == {"kalshi", "polymarket"}
    assert outage["meta"]["errors"] == outage["errors"]
    assert isinstance(outage.get("error"), str) and "kalshi" in outage["error"] and "polymarket" in outage["error"]

    # Clean empty batch has no top-level "errors" or "error" keys.
    clean = build_prediction_market_enrichment(MarketFetchBatch((), (), (), ("kalshi",)))
    assert set(clean.keys()) == {"by_ticker", "macro", "meta"}
    assert clean["meta"] == {"rejected_count": 0, "venues": ["kalshi"], "errors": {}}

    # PredictionMarketsSource.fetch() defaults omitted observed_at to current UTC time.
    no_ts_kalshi = {"markets": [{"ticker": "KXFED-26SEP", "title": "Fed cut", "yes_bid": 44, "yes_ask": 48}]}
    before = datetime.now(timezone.utc) - timedelta(seconds=2)
    with _mock_client(lambda _req: httpx.Response(200, json=no_ts_kalshi)) as client:
        res_default_obs = PredictionMarketsSource(enabled=True, client=client).fetch(
            {"method": "enrichment", "venues": "kalshi", "tickers": ["SPY"]}
        )
        res_explicit_obs = PredictionMarketsSource(enabled=True, client=client).fetch(
            {"method": "enrichment", "venues": "kalshi", "tickers": ["SPY"], "observed_at": "2026-08-12T15:30:00Z"}
        )
    after = datetime.now(timezone.utc) + timedelta(seconds=2)
    obs_iso = res_default_obs["by_ticker"]["SPY"][0]["observed_at"]
    assert before <= pm.parse_utc_timestamp(obs_iso) <= after
    assert res_explicit_obs["by_ticker"]["SPY"][0]["observed_at"] == "2026-08-12T15:30:00.000000Z"
    assert set(res_default_obs.keys()) == {"by_ticker", "macro", "meta"}
    assert res_default_obs["meta"] == {"rejected_count": 0, "venues": ["kalshi"], "errors": {}}


def test_kalshi_scalar_and_never_traded_sentinel_rejection() -> None:
    # Bug #4: reject non-binary market_type; allow binary / None / absent.
    for bad_type in ("scalar", "SCALAR", "categorical", 123, True):
        with pytest.raises(ValueError, match="market_type"):
            normalize_kalshi_market({
                "ticker": "KXGDP-SCALAR",
                "market_type": bad_type,
                "yes_bid": 44,
                "yes_ask": 46,
                "updated_time": "2026-05-01T12:00:00Z",
            })
    for ok_type in ("binary", "BINARY", None, ""):
        q = normalize_kalshi_market({
            "ticker": "KXGDP-BIN",
            "market_type": ok_type,
            "yes_bid": 44,
            "yes_ask": 46,
            "updated_time": "2026-05-01T12:00:00Z",
        })
        assert q.yes_mid == 0.45

    # Bug #4: never-traded Kalshi v2 0/100 sentinel with last_price=0 and no volume must reject (not yield 0.0).
    for unpriced in (
        {"ticker": "KXFED-NEVER", "yes_bid": 0, "yes_ask": 100, "last_price": 0, "volume": 0, "updated_time": "2026-05-01T12:00:00Z"},
        {"ticker": "KXFED-NEVER-NOVOL", "yes_bid": 0, "yes_ask": 100, "last_price": 0, "updated_time": "2026-05-01T12:00:00Z"},
        {
            "ticker": "KXFED-NEVER-FP",
            "yes_bid_dollars": "0.0000",
            "yes_ask_dollars": "1.0000",
            "last_price_dollars": "0.0000",
            "volume_fp": "0.00",
            "updated_time": "2026-05-01T12:00:00Z",
        },
    ):
        with pytest.raises(ValueError, match="never-traded"):
            normalize_kalshi_market(unpriced)

    # Traded 0/100 sentinel with volume > 0 or last_price in (0, 1) remains accepted.
    traded_zero = normalize_kalshi_market({
        "ticker": "KXFED-TRADED-0",
        "yes_bid": 0,
        "yes_ask": 100,
        "last_price": 0,
        "volume": 25,
        "updated_time": "2026-05-01T12:00:00Z",
    })
    assert (traded_zero.yes_bid, traded_zero.yes_ask, traded_zero.yes_mid, traded_zero.volume) == (None, None, 0.0, 25.0)
    traded_mid = normalize_kalshi_market({
        "ticker": "KXFED-TRADED-MID",
        "yes_bid": 0,
        "yes_ask": 100,
        "last_price": 55,
        "volume": 0,
        "updated_time": "2026-05-01T12:00:00Z",
    })
    assert traded_mid.yes_mid == 0.55


def test_polymarket_reversed_outcomes_gamma_inversion() -> None:
    # Bug #5: reversed ["No", "Yes"] inverts Gamma bestBid/bestAsk/lastTradePrice to YES basis.
    rev = normalize_polymarket_market({
        "conditionId": "pm-rev",
        "outcomes": '["No","Yes"]',
        "bestBid": "0.37",
        "bestAsk": "0.39",
        "lastTradePrice": "0.38",
        "outcomePrices": '["0.38","0.62"]',
        "updatedAt": "2026-05-01T12:00:00Z",
    })
    assert (rev.yes_bid, rev.yes_ask, rev.yes_mid, rev.spread, rev.last_price) == (0.61, 0.63, 0.62, 0.02, 0.62)

    # One-sided reversed Gamma swaps bid/ask properly.
    rev_bid_only = normalize_polymarket_market({
        "conditionId": "pm-rev-b",
        "outcomes": ["No", "Yes"],
        "bestBid": "0.37",
        "updatedAt": "2026-05-01T12:00:00Z",
    })
    assert (rev_bid_only.yes_bid, rev_bid_only.yes_ask, rev_bid_only.yes_mid) == (None, 0.63, 0.63)
    rev_ask_only = normalize_polymarket_market({
        "conditionId": "pm-rev-a",
        "outcomes": ["No", "Yes"],
        "bestAsk": "0.39",
        "updatedAt": "2026-05-01T12:00:00Z",
    })
    assert (rev_ask_only.yes_bid, rev_ask_only.yes_ask, rev_ask_only.yes_mid) == (0.61, None, 0.61)

    # With YES-token CLOB book provided, book stays un-inverted while Gamma lastTradePrice is inverted.
    rev_clob = normalize_polymarket_market(
        {
            "conditionId": "pm-rev-clob",
            "outcomes": '["No","Yes"]',
            "lastTradePrice": "0.38",
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        book={"bids": [{"price": "0.60"}], "asks": [{"price": "0.64"}], "timestamp": "2026-05-01T12:00:00Z"},
    )
    assert (rev_clob.yes_bid, rev_clob.yes_ask, rev_clob.yes_mid, rev_clob.last_price) == (0.60, 0.64, 0.62, 0.62)

    # Pre-normalized yes_bid/yes_ask/last_price and normal ["Yes", "No"] are not inverted.
    rev_explicit = normalize_polymarket_market({
        "conditionId": "pm-rev-exp",
        "outcomes": ["No", "Yes"],
        "yes_bid": 0.61,
        "yes_ask": 0.63,
        "last_price": 0.62,
        "updatedAt": "2026-05-01T12:00:00Z",
    })
    assert (rev_explicit.yes_bid, rev_explicit.yes_ask, rev_explicit.yes_mid, rev_explicit.last_price) == (0.61, 0.63, 0.62, 0.62)

    normal = normalize_polymarket_market({
        "conditionId": "pm-norm",
        "outcomes": ["Yes", "No"],
        "bestBid": "0.37",
        "bestAsk": "0.39",
        "lastTradePrice": "0.38",
        "updatedAt": "2026-05-01T12:00:00Z",
    })
    assert (normal.yes_bid, normal.yes_ask, normal.yes_mid, normal.last_price) == (0.37, 0.39, 0.38, 0.38)

    # Crossed NO book stays crossed after inversion.
    with pytest.raises(ValueError, match="crossed"):
        normalize_polymarket_market({
            "conditionId": "pm-rev-crossed",
            "outcomes": ["No", "Yes"],
            "bestBid": "0.45",
            "bestAsk": "0.40",
            "updatedAt": "2026-05-01T12:00:00Z",
        })


def test_polymarket_midpoint_404_fallback_and_one_sided_validation() -> None:
    # Bug #11a: one-sided & empty CLOB books gracefully fall back when /midpoint returns 404.
    gamma_rows = [
        {
            "conditionId": "pm-1side-bid",
            "eventSlug": "gold-price",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-bid", "tok-no-1"],
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        {
            "conditionId": "pm-1side-last",
            "eventSlug": "gold-price",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-last", "tok-no-2"],
            "lastTradePrice": "0.63",
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        {
            "conditionId": "pm-1side-stale-last",
            "eventSlug": "gold-price",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-stale", "tok-no-3"],
            "lastTradePrice": "0.50",
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        {
            "conditionId": "pm-empty-op",
            "eventSlug": "gold-price",
            "outcomes": ["No", "Yes"],
            "clobTokenIds": ["tok-no-4", "tok-empty"],
            "outcomePrices": ["0.38", "0.62"],
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        {
            "conditionId": "pm-mid-503",
            "eventSlug": "gold-price",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-503", "tok-no-5"],
            "updatedAt": "2026-05-01T12:00:00Z",
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(POLYMARKET_GAMMA_MARKETS_URL):
            return httpx.Response(200, json=gamma_rows)
        if url.startswith(POLYMARKET_CLOB_BOOK_URL):
            tok = request.url.params["token_id"]
            if tok == "tok-empty":
                return httpx.Response(200, json={"bids": [], "asks": [], "timestamp": "2026-05-01T12:00:00Z"})
            return httpx.Response(200, json={"bids": [{"price": "0.60"}], "asks": [], "timestamp": "2026-05-01T12:00:00Z"})
        if url.startswith(POLYMARKET_CLOB_MIDPOINT_URL):
            if request.url.params["token_id"] == "tok-503":
                return httpx.Response(503, text="unavailable")
            return httpx.Response(404, json={"error": "No midpoint"})
        return httpx.Response(404)

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_handler) as client:
            batch = fetch_polymarket_markets(client=client)

    by_id = {q.market_id: q for q in batch.quotes}
    assert set(by_id) == {"pm-1side-bid", "pm-1side-last", "pm-1side-stale-last", "pm-empty-op"}
    assert by_id["pm-1side-bid"].yes_mid == 0.60
    assert by_id["pm-1side-last"].yes_mid == 0.63
    assert by_id["pm-1side-stale-last"].yes_mid == 0.60  # stale 0.50 below live bid 0.60 skipped
    assert by_id["pm-empty-op"].yes_mid == 0.62
    assert len(batch.errors) == 1 and batch.errors[0]["market_id"] == "pm-mid-503"
    assert "[http_error; http_status=503]" in batch.errors[0]["error"]

    # One-sided explicit midpoint consistency in _build_validated_book.
    with pytest.raises(ValueError, match="below yes_bid"):
        normalize_polymarket_market({"conditionId": "x1", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": 0.70, "yes_ask": None}, midpoint=0.20)
    with pytest.raises(ValueError, match="above yes_ask"):
        normalize_polymarket_market({"conditionId": "x2", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": None, "yes_ask": 0.30}, midpoint=0.80)
    assert normalize_polymarket_market({"conditionId": "x3", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": 0.70, "yes_ask": None}, midpoint=0.70).yes_mid == 0.70
    assert normalize_polymarket_market({"conditionId": "x4", "updatedAt": "2026-05-01T12:00:00Z"}, book={"yes_bid": None, "yes_ask": 0.30}, midpoint=0.30).yes_mid == 0.30


def test_tightened_kalshi_prefixes_hyphen_suffixes_and_max_per_ticker_guard() -> None:
    # Material #3: legacy broad FED-/CPI- removed; hyphen-only suffixes rejected.
    for removed in (("kalshi", "FED"), ("kalshi", "FED-"), ("kalshi", "CPI"), ("kalshi", "CPI-")):
        assert removed not in STATIC_MARKET_TOPIC_MAP
    for venue, key in (
        ("kalshi", "FED-CHAIR-2026"),
        ("kalshi", "CPI-UK-26MAY"),
        ("kalshi", "FED-26SEP-CUT"),
        ("kalshi", "CPI-26MAY"),
        ("kalshi", "KXFED--"),
        ("kalshi", "KXFED----"),
        ("kalshi", "KXFED- -"),
        ("polymarket", "fed-decision--"),
    ):
        assert resolve_static_mapping(venue, key) == (None, (), False)
    assert resolve_static_mapping("kalshi", "KXCPI-26MAY-T30") == ("us_cpi", ("TLT", "GLD", "SPY"), True)

    # Custom hyphen-only prefix cannot match.
    bad_custom = {("kalshi", "---"): TopicMapping("fed_rates", ("SPY",), is_macro=True)}
    assert resolve_static_mapping("kalshi", "---abc", custom_map=bad_custom) == (None, (), False)

    # max_per_ticker <= 0 must NOT insert empty [] lists via setdefault.
    quote = normalize_kalshi_market({
        "ticker": "KXFED-26SEP",
        "yes_bid": 44,
        "yes_ask": 48,
        "updated_time": "2026-05-01T12:00:00Z",
    })
    for cap in (0, -1):
        enr = build_prediction_market_enrichment([quote], max_per_ticker=cap, max_macro=1)
        assert enr["by_ticker"] == {}
        assert len(enr["macro"]) == 1
    assert build_prediction_market_enrichment([quote], max_per_ticker=0, max_macro=0)["macro"] == []


def test_r3_kalshi_zero_last_price_with_zero_volume_across_all_books() -> None:
    ts = "2026-05-01T12:00:00Z"
    # One-sided ask with unexecuted last_price=0 & volume=0 falls back to ask (not fake yes_mid=0.0).
    ask_only = normalize_kalshi_market({"ticker": "KXFED-ASK", "yes_ask": 60, "last_price": 0, "volume": 0, "updated_time": ts})
    assert (ask_only.yes_bid, ask_only.yes_ask, ask_only.yes_mid, ask_only.last_price) == (None, 0.60, 0.60, None)
    ask_fp = normalize_kalshi_market({
        "ticker": "KXFED-ASK-FP", "yes_ask_dollars": "0.60", "last_price_dollars": "0.00", "volume_fp": "0.00", "updated_time": ts,
    })
    assert (ask_fp.yes_mid, ask_fp.last_price) == (0.60, None)

    # Two-sided books clear unexecuted last_price=0 when volume==0.0 without harming valid quotes.
    two_sided = normalize_kalshi_market({"ticker": "KXFED-2S", "yes_bid": 40, "yes_ask": 44, "last_price": 0, "volume": 0.0, "updated_time": ts})
    assert (two_sided.yes_mid, two_sided.last_price) == (0.42, None)
    zero_bid = normalize_kalshi_market({"ticker": "KXFED-0B", "yes_bid": 0, "yes_ask": 60, "last_price": 0, "volume": 0, "updated_time": ts})
    assert (zero_bid.yes_mid, zero_bid.last_price) == (0.30, None)

    # Unpriced last_price-only and unquoted 0/0 books with explicit zero volume must reject.
    for bad in (
        {"ticker": "KXFED-L0", "last_price": 0, "volume": 0, "updated_time": ts},
        {"ticker": "KXFED-L0-FP", "last_price_dollars": "0.00", "volume_fp": "0.0", "updated_time": ts},
        {"ticker": "KXFED-00", "yes_bid": 0, "yes_ask": 0, "last_price": 0, "volume": 0, "updated_time": ts},
        {"ticker": "KXFED-00-NOLAST", "yes_bid": 0, "yes_ask": 0, "volume": 0, "updated_time": ts},
        {
            "ticker": "KXFED-00-FP", "yes_bid_dollars": "0.00", "yes_ask_dollars": "0.00",
            "last_price_dollars": "0.00", "volume_fp": "0.00", "updated_time": ts,
        },
    ):
        with pytest.raises(ValueError, match="unpriced|never-traded"):
            normalize_kalshi_market(bad)

    # Traded markets (volume > 0) or 0/0 with nonzero last_price stay accepted.
    traded_ask = normalize_kalshi_market({"ticker": "KXFED-ASK-V", "yes_ask": 60, "last_price": 0, "volume": 10, "updated_time": ts})
    assert (traded_ask.yes_mid, traded_ask.last_price) == (0.0, 0.0)
    traded_00 = normalize_kalshi_market({"ticker": "KXFED-00-V", "yes_bid": 0, "yes_ask": 0, "last_price": 0, "volume": 5, "updated_time": ts})
    assert (traded_00.yes_bid, traded_00.yes_ask, traded_00.yes_mid, traded_00.spread, traded_00.last_price) == (0.0, 0.0, 0.0, 0.0, 0.0)
    traded_last = normalize_kalshi_market({"ticker": "KXFED-L0-V", "last_price": 0, "volume": 3, "updated_time": ts})
    assert (traded_last.yes_mid, traded_last.last_price) == (0.0, 0.0)
    nz_last_00 = normalize_kalshi_market({"ticker": "KXFED-00-NZ", "yes_bid": 0, "yes_ask": 0, "last_price": 55, "volume": 0, "updated_time": ts})
    assert (nz_last_00.yes_bid, nz_last_00.yes_ask, nz_last_00.yes_mid, nz_last_00.last_price) == (None, None, 0.55, 0.55)


def test_r3_clob_book_strict_types_and_interleaved_prefix_rejection() -> None:
    base = {"conditionId": "pm-type", "updatedAt": "2026-05-01T12:00:00Z"}
    for bad_side in ("", 0, False, {}, ()):
        with pytest.raises(ValueError, match="bids must be a list"):
            pm._parse_clob_book({"bids": bad_side, "asks": []})
        with pytest.raises(ValueError, match="asks must be a list"):
            pm._parse_clob_book({"bids": [], "asks": bad_side})
        with pytest.raises(ValueError, match="must be a list"):
            normalize_polymarket_market(base, book={"bids": bad_side, "asks": []})

    assert pm._parse_clob_book({"bids": None, "asks": None}) == {"yes_bid": None, "yes_ask": None, "observed_at": None}
    assert pm._parse_clob_book({}) == {"yes_bid": None, "yes_ask": None, "observed_at": None}

    for bad_book in ("not-a-dict", "bids", 123, [], True):
        with pytest.raises(ValueError, match="mapping"):
            normalize_polymarket_market(base, book=bad_book)  # type: ignore[arg-type]

    # Interleaved hyphens/whitespace and punctuation-only remainders/prefixes are rejected.
    for venue, key in (
        ("kalshi", "KXFED- - -"),
        ("kalshi", "KXFED- - - "),
        ("kalshi", "KXFED-\t-\t-"),
        ("kalshi", "KXFED- \u00a0 -"),
        ("kalshi", "KXFED-..."),
        ("polymarket", "fed-decision- - -"),
    ):
        assert resolve_static_mapping(venue, key) == (None, (), False)
    bad_custom = {
        ("kalshi", "- - -"): TopicMapping("fed_rates", ("SPY",), is_macro=True),
        ("kalshi", "-\t-"): TopicMapping("fed_rates", ("SPY",), is_macro=True),
    }
    assert resolve_static_mapping("kalshi", "- - -abc", custom_map=bad_custom) == (None, (), False)
    assert resolve_static_mapping("kalshi", "-\t-abc", custom_map=bad_custom) == (None, (), False)
    assert resolve_static_mapping("kalshi", "KXFED-1") == ("fed_rates", ("TLT", "SHY", "SPY"), True)


def test_r3_long_url_error_strings_preserve_reason_code_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "TOP_SECRET_KEY_42"
    long_kalshi = "https://custom.kalshi.example.test/" + ("segment/" * 22) + f"markets?api_key={secret}"
    assert len(long_kalshi) > 200

    def _kalshi_p2_fail(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("cursor") == "c2":
            return httpx.Response(503, text="down")
        return httpx.Response(200, json={
            "markets": [{"ticker": "KXFED-P1", "yes_bid": 40, "yes_ask": 44, "updated_time": "2026-05-01T12:00:00Z"}],
            "cursor": "c2",
        })

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_kalshi_p2_fail) as client:
            k_batch = fetch_kalshi_markets(url=long_kalshi, max_pages=2, client=client)
    k_err = k_batch.errors[0]["error"]
    assert len(k_err) <= 200 and k_err.endswith("[http_error; http_status=503]") and secret not in k_err

    long_gamma = "https://custom.poly.example.test/" + ("gamma/" * 30) + f"markets?token={secret}"
    long_book = "https://custom.poly.example.test/" + ("clob/" * 34) + f"book?token={secret}"

    def _poly_fail(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book" in url:
            return httpx.Response(503, text="clob down")
        if request.url.params.get("offset") == "1":
            return httpx.Response(503, text="gamma p2 down")
        return httpx.Response(200, json=[{
            "conditionId": "pm-long",
            "eventSlug": "fed-decision",
            "outcomes": ["Yes", "No"],
            "clobTokenIds": ["tok-y", "tok-n"],
            "updatedAt": "2026-05-01T12:00:00Z",
        }])

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_poly_fail) as client:
            p_batch = fetch_polymarket_markets(limit=1, max_pages=2, gamma_url=long_gamma, book_url=long_book, client=client)
    assert len(p_batch.errors) == 2
    for entry in p_batch.errors:
        assert len(entry["error"]) <= 200 and entry["error"].endswith("[http_error; http_status=503]") and secret not in entry["error"]
    assert p_batch.rejections[0]["reason"].endswith("[http_error; http_status=503]")

    # fetch_all_prediction_markets + build_prediction_market_enrichment preserve suffix too.
    def _boom(**_kwargs: Any) -> MarketFetchBatch:
        raise SourceFetchError("prediction_markets request failed (" + "x" * 220 + f"?key={secret})", reason_code="timeout")

    monkeypatch.setattr(pm, "fetch_kalshi_markets", _boom)
    all_batch = fetch_all_prediction_markets(venues=("kalshi",))
    all_err = all_batch.errors[0]["error"]
    assert len(all_err) <= 200 and all_err.endswith("[timeout]") and secret not in all_err

    raw_long = MarketFetchBatch(
        quotes=(),
        rejections=(),
        errors=({"venue": "kalshi", "market_id": "*", "error": "failed https://host/" + "a" * 220 + f"?secret={secret} [http_error; http_status=503]"},),
        venues=("kalshi",),
    )
    enr = build_prediction_market_enrichment(raw_long)
    assert len(enr["errors"]["kalshi"]) <= 200
    assert enr["errors"]["kalshi"].endswith("[http_error; http_status=503]")
    assert secret not in enr["errors"]["kalshi"]

    # Oversized bracket suffix (>200 chars alone) still caps cleanly at <=200 chars with closing ']'.
    huge_exc = SourceFetchError(
        "batch fail",
        reason_code="batch_failure",
        failed_operations={f"op_{i:02d}_" + ("z" * 45): "timeout" for i in range(8)},
    )
    huge_fmt = pm._format_error_text(huge_exc)
    assert len(huge_fmt) <= 200 and huge_fmt.startswith("[batch_failure;") and huge_fmt.endswith("]")


def test_r4_error_suffix_regex_no_redos() -> None:
    # Bug #6: unmatched bracket strings with repeated ';' or ';  ' must run in linear time (<1 ms typical).
    adversarial = (
        "err [a" + ";a" * 30 + "?",
        "err [a" + ";a" * 60 + "?",
        "err [a" + ";  " * 30 + "?",
        "err [a" + "; a " * 30 + "?",
    )
    for sample in adversarial:
        t0 = time.perf_counter()
        assert pm._ERROR_SUFFIX_RE.search(sample) is None
        formatted = pm._format_error_text(sample)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.05, f"unexpected backtracking delay ({elapsed:.4f}s) on {sample[:32]!r}"
        assert len(formatted) <= 200 and "?..." in formatted

    # Valid suffixes still match and survive prefix truncation; blank trailing clause is ignored.
    assert pm._ERROR_SUFFIX_RE.search("err [timeout]") is not None
    assert pm._ERROR_SUFFIX_RE.search("err [http_error; http_status=503]") is not None
    assert pm._ERROR_SUFFIX_RE.search("err [batch_failure; op_0:timeout:http_status=504; op_1:http_error]") is not None
    assert pm._ERROR_SUFFIX_RE.search("err [a;   ]") is None
    long_msg = "failed https://host/" + ("p" * 240) + "?secret=HIDE [http_error; http_status=503]"
    out = pm._format_error_text(long_msg)
    assert len(out) <= 200 and out.endswith("[http_error; http_status=503]") and "HIDE" not in out


def test_r4_custom_map_prefix_precedes_static_exact_series_ticker() -> None:
    # Bug #8: custom_map (exact -> prefix) must beat STATIC_MARKET_TOPIC_MAP exact series_ticker/eventSlug.
    custom = {("kalshi", "KXFED-26DEC-"): TopicMapping("custom_dec", ("SHY",), is_macro=False)}
    assert resolve_static_mapping(
        "kalshi", "KXFED-26DEC-H25", keys=("KXFED",), custom_map=custom
    ) == ("custom_dec", ("SHY",), False)

    dec_quote = normalize_kalshi_market(
        {
            "ticker": "KXFED-26DEC-H25",
            "series_ticker": "KXFED",
            "yes_bid": 44,
            "yes_ask": 46,
            "updated_time": "2026-05-01T12:00:00Z",
        },
        custom_map=custom,
    )
    assert (dec_quote.topic, dec_quote.tickers, dec_quote.is_macro) == ("custom_dec", ("SHY",), False)

    # Non-matching sub-series still falls back to built-in STATIC_MARKET_TOPIC_MAP exact series_ticker.
    jun_quote = normalize_kalshi_market(
        {
            "ticker": "KXFED-26JUN-H25",
            "series_ticker": "KXFED",
            "yes_bid": 44,
            "yes_ask": 46,
            "updated_time": "2026-05-01T12:00:00Z",
        },
        custom_map=custom,
    )
    assert (jun_quote.topic, jun_quote.tickers, jun_quote.is_macro) == ("fed_rates", ("TLT", "SHY", "SPY"), True)

    # Within custom_map, exact beats prefix and longer prefix beats shorter prefix.
    layered = {
        ("kalshi", "KXFED-"): TopicMapping("custom_all_fed", ("TLT",), is_macro=True),
        ("kalshi", "KXFED-26DEC-"): TopicMapping("custom_dec", ("SHY",), is_macro=False),
        ("kalshi", "KXFED-26DEC-H25"): TopicMapping("custom_exact", ("BIL",), is_macro=False),
    }
    assert resolve_static_mapping("kalshi", "KXFED-26DEC-H25", keys=("KXFED",), custom_map=layered) == ("custom_exact", ("BIL",), False)
    assert resolve_static_mapping("kalshi", "KXFED-26DEC-C25", keys=("KXFED",), custom_map=layered) == ("custom_dec", ("SHY",), False)
    assert resolve_static_mapping("kalshi", "KXFED-26NOV-H25", keys=("KXFED",), custom_map=layered) == ("custom_all_fed", ("TLT",), True)

    # Polymarket parity: custom slug prefix beats built-in exact eventSlug ("fed-decision").
    pm_custom = {("polymarket", "fed-decision-special-"): TopicMapping("custom_pm", ("IEF",), is_macro=False)}
    pm_quote = normalize_polymarket_market(
        {
            "conditionId": "pm-dec-special",
            "eventSlug": "fed-decision",
            "slug": "fed-decision-special-june",
            "bestBid": "0.40",
            "bestAsk": "0.44",
            "updatedAt": "2026-05-01T12:00:00Z",
        },
        custom_map=pm_custom,
    )
    assert (pm_quote.topic, pm_quote.tickers, pm_quote.is_macro) == ("custom_pm", ("IEF",), False)


def test_r5_error_suffix_linear_whitespace_and_kalshi_none_cursor() -> None:
    """R5 P2 #3 & #5: O(N) _format_error_text on 50k whitespace runs; params={'cursor': None} omits cursor."""
    assert_worktree_import(pm)
    ws_cases = (
        ("x" + " " * 50_000 + "[abc?q=1]", False),
        ("err [a;" + " " * 50_000 + "x]!", False),
        ("err" + " " * 50_000 + "[timeout]", True),
    )
    for sample, should_match in ws_cases:
        t0 = time.perf_counter()
        formatted = pm._format_error_text(sample)
        m = pm._ERROR_SUFFIX_RE.search(sample)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.05, f"unexpected quadratic delay ({elapsed:.4f}s)"
        assert (m is not None) is should_match
        if should_match:
            assert formatted == "err [timeout]"
        else:
            assert len(formatted) <= 200 and "q=1" not in formatted

    assert pm._format_error_text("err   \t  [http_error; http_status=503]") == "err [http_error; http_status=503]"
    assert pm._format_error_text("[timeout]") == "[timeout]"
    assert pm._ERROR_SUFFIX_RE.search("[timeout]") is None
    assert pm._ERROR_SUFFIX_RE.search("err[timeout]") is None
    multi = "failed [first] " + ("z" * 220) + " [timeout]"
    multi_fmt = pm._format_error_text(multi)
    assert len(multi_fmt) <= 200 and multi_fmt.endswith("[timeout]")

    # P2 #5: params={"cursor": None} / "" / "   " must omit ?cursor= completely.
    seen_urls: list[str] = []

    def _kalshi_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        cur = request.url.params.get("cursor")
        if cur == "c1":
            return httpx.Response(200, json={"markets": [], "cursor": "c2"})
        return httpx.Response(200, json={"markets": [], "cursor": ""})

    with _mock_client(_kalshi_handler) as client:
        for blank in (None, "", "   "):
            seen_urls.clear()
            fetch_kalshi_markets(params={"cursor": blank}, client=client)
            assert len(seen_urls) == 1
            assert "cursor" not in seen_urls[0], f"leaked cursor param for {blank!r}: {seen_urls[0]}"
        seen_urls.clear()
        fetch_kalshi_markets(params={"cursor": "c1"}, max_pages=3, client=client)
        assert len(seen_urls) == 2
        assert "cursor=c1" in seen_urls[0] and "cursor=c2" in seen_urls[1]
