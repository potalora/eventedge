"""Behavioral tests for public prediction-market REST client and Tier-2 wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
import time
from typing import Any

import httpx
import pytest

import tradingagents
from tradingagents.strategies.config import GenerationConfig
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.prediction_markets import (
    KALSHI_MARKETS_URL,
    MAX_RESPONSE_BYTES,
    POLYMARKET_CLOB_BOOK_URL,
    POLYMARKET_CLOB_MIDPOINT_URL,
    POLYMARKET_GAMMA_MARKETS_URL,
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
    provider_budget,
)
from tradingagents.strategies.orchestration._io import SOURCE_TAXONOMY

REPO_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_ITEM_KEYS = frozenset(
    {
        "venue",
        "market_id",
        "title",
        "topic",
        "yes_mid",
        "yes_bid",
        "yes_ask",
        "spread",
        "observed_at",
    }
)


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Live network socket call attempted during unit test")

    monkeypatch.setattr(socket, "create_connection", _fail)
    monkeypatch.setattr(socket.socket, "connect", _fail)


def _mock_client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_worktree_import_and_taxonomy_rate_limits() -> None:
    assert REPO_ROOT in Path(tradingagents.__file__).resolve().parents

    assert "prediction_markets" in SOURCE_TAXONOMY.optional_enrichment
    assert SOURCE_TAXONOMY.tier_for("prediction_markets") == "tier2_optional_enrichment"
    assert SOURCE_TAXONOMY.is_tier2("prediction_markets") is True
    assert SOURCE_TAXONOMY.is_tier1("prediction_markets") is False

    # Adjustment #4: register sec_edgar rate limit WITHOUT adding "edgar" to SOURCE_TAXONOMY.
    assert PROVIDER_LIMITS["prediction_markets"] == ((10, 1),)
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    assert "edgar" not in SOURCE_TAXONOMY.all_sources
    with pytest.raises(KeyError):
        SOURCE_TAXONOMY.tier_for("edgar")


def test_default_off_registry_and_zero_network_calls() -> None:
    default_cfg = GenerationConfig()
    assert default_cfg.prediction_market_enrichment is False

    reg_default = build_default_registry()
    src = reg_default.get("prediction_markets")
    assert isinstance(src, PredictionMarketsSource)
    assert src.requires_api_key is False
    assert src.is_available() is False
    assert "prediction_markets" not in reg_default.available_sources()

    called = 0

    def _never_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={})

    disabled = PredictionMarketsSource(enabled=False, client=_mock_client(_never_called))
    result = disabled.fetch({"method": "enrichment", "tickers": ["TLT"]})
    assert called == 0
    assert result == {"by_ticker": {}, "macro": [], "meta": {"rejected_count": 0, "venues": []}}

    reg_from_cfg = build_default_registry(GenerationConfig(prediction_market_enrichment=True))
    assert reg_from_cfg.get("prediction_markets").is_available() is True
    assert "prediction_markets" in reg_from_cfg.available_sources()

    reg_from_map = build_default_registry({"prediction_market_enrichment": True})
    assert reg_from_map.get("prediction_markets").is_available() is True

    with pytest.raises(ValueError, match="bool"):
        build_default_registry({"prediction_market_enrichment": "true"})


def test_utc_timestamp_normalization_and_naive_rejection() -> None:
    t_plus2 = normalize_utc_timestamp("2026-05-01T14:00:00+02:00")
    t_minus5 = normalize_utc_timestamp("2026-05-01T07:00:00-05:00")
    t_z = normalize_utc_timestamp("2026-05-01T12:00:00Z")
    t_lower_z = normalize_utc_timestamp("2026-05-01T12:00:00z")
    t_dt = normalize_utc_timestamp(datetime(2026, 5, 1, 9, 0, tzinfo=timezone(timedelta(hours=-3))))
    assert t_plus2 == t_minus5 == t_z == t_lower_z == t_dt == "2026-05-01T12:00:00.000000Z"

    # Fixed-width fractional formatting keeps ASCII order identical to UTC time order.
    t_half = normalize_utc_timestamp("2026-05-01T12:00:00.5Z")
    t_nano = normalize_utc_timestamp("2026-05-01T12:00:00.123456789Z")
    assert t_z < t_nano < t_half
    assert t_nano == "2026-05-01T12:00:00.123456Z"
    assert t_half == "2026-05-01T12:00:00.500000Z"

    for bad in (
        "2026-05-01T12:00:00",
        "2026-05-01",
        datetime(2026, 5, 1, 12, 0, 0),
        "",
        "   ",
        "not-a-timestamp",
        "2026-02-30T12:00:00Z",
    ):
        with pytest.raises(ValueError):
            normalize_utc_timestamp(bad)  # type: ignore[arg-type]


def test_kalshi_integer_cents_and_dollar_strings_and_isolation() -> None:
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
                "yes_bid": 99,  # ignored because dollar-string takes precedence
                "yes_ask": 99,
                "updated_time": "2026-05-01T07:00:00-05:00",
                "close_time": "2026-06-12T12:30:00Z",
            },
            {
                "ticker": "KXZERO-EDGE",
                "title": "Zero cent valid boundary",
                "yes_bid": 0,
                "yes_ask": 100,
                "updated_time": "2026-05-01T12:00:00Z",
            },
            # Corrupt / invalid markets isolated into rejections:
            {
                "ticker": "BAD-CROSSED",
                "yes_bid": 62,
                "yes_ask": 58,
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {
                "ticker": "BAD-RANGE",
                "yes_bid_dollars": "1.05",
                "yes_ask_dollars": "1.10",
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {
                "ticker": "BAD-NAN",
                "yes_bid_dollars": "NaN",
                "yes_ask_dollars": "0.50",
                "updated_time": "2026-05-01T12:00:00Z",
            },
            {
                "ticker": "BAD-MISSING-TS",
                "yes_bid": 40,
                "yes_ask": 42,
            },
            {
                "ticker": "BAD-NAIVE-TS",
                "yes_bid": 40,
                "yes_ask": 42,
                "updated_time": "2026-05-01T12:00:00",
            },
        ]
    }

    with _mock_client(lambda req: httpx.Response(200, json=payload)) as client:
        batch = fetch_kalshi_markets(client=client)

    assert batch.venues == ("kalshi",)
    assert len(batch.quotes) == 3
    assert batch.rejected_count == 5
    rejected_ids = {r["market_id"] for r in batch.rejections}
    assert rejected_ids == {
        "BAD-CROSSED",
        "BAD-RANGE",
        "BAD-NAN",
        "BAD-MISSING-TS",
        "BAD-NAIVE-TS",
    }

    by_id = {q.market_id: q for q in batch.quotes}
    fed = by_id["KXFED-26JUN-H25"]
    assert (fed.yes_bid, fed.yes_ask, fed.yes_mid, fed.spread) == (0.56, 0.58, 0.57, 0.02)
    assert fed.observed_at == "2026-05-01T12:00:00.000000Z"
    assert fed.topic == "fed_rates"
    assert fed.is_macro is True
    assert set(fed.tickers) == {"TLT", "SHY", "SPY"}

    cpi = by_id["KXCPI-26MAY-T30"]
    assert (cpi.yes_bid, cpi.yes_ask, cpi.yes_mid, cpi.spread) == (0.31, 0.35, 0.33, 0.04)
    assert cpi.observed_at == "2026-05-01T12:00:00.000000Z"
    assert cpi.topic == "us_cpi"

    zero = by_id["KXZERO-EDGE"]
    assert (zero.yes_bid, zero.yes_ask, zero.yes_mid, zero.spread) == (0.0, 1.0, 0.5, 1.0)
    assert zero.topic is None and zero.tickers == ()

    # Direct normalization rejects float NaN/Inf and corrupt dollar-strings without fallback.
    with pytest.raises(ValueError, match="finite"):
        normalize_kalshi_market(
            {"ticker": "X", "yes_bid": float("nan"), "yes_ask": 50, "updated_time": "2026-05-01T12:00:00Z"}
        )
    with pytest.raises(ValueError, match="out of"):
        normalize_kalshi_market(
            {
                "ticker": "X",
                "yes_bid_dollars": "1.50",
                "yes_bid": 40,
                "yes_ask": 50,
                "updated_time": "2026-05-01T12:00:00Z",
            }
        )


def test_polymarket_gamma_clob_book_midpoint_and_isolation() -> None:
    gamma_rows = [
        {
            "conditionId": "pm-fed-1",
            "eventSlug": "fed-decision",
            "question": "Will Fed cut in July?",
            "outcomes": '["No", "Yes"]',
            "clobTokenIds": '["tok-no-1", "tok-yes-1"]',
            "updatedAt": "2026-05-01T12:00:00Z",
            "endDate": "2026-07-30T18:00:00Z",
            "volumeNum": 50000,
        },
        {
            "conditionId": "pm-one-sided",
            "eventSlug": "gold-price",
            "question": "Gold above $3500?",
            "clobTokenIds": ["tok-yes-2", "tok-no-2"],
            "updatedAt": "2026-05-01T12:05:00Z",
            "endDate": "2026-12-31T23:59:00Z",
        },
        {
            "conditionId": "pm-crossed",
            "eventSlug": "us-cpi",
            "question": "Crossed CLOB book",
            "clobTokenIds": '["tok-yes-crossed"]',
            "updatedAt": "2026-05-01T12:00:00Z",
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(POLYMARKET_GAMMA_MARKETS_URL):
            return httpx.Response(200, json=gamma_rows)
        if url.startswith(POLYMARKET_CLOB_BOOK_URL):
            tok = request.url.params["token_id"]
            if tok == "tok-yes-1":
                # Deliberately unsorted levels to confirm max(bids) / min(asks).
                return httpx.Response(
                    200,
                    json={
                        "bids": [{"price": "0.38", "size": "10"}, {"price": "0.42", "size": "5"}],
                        "asks": [{"price": "0.49", "size": "8"}, {"price": "0.46", "size": "4"}],
                        "timestamp": "2026-05-01T12:01:00Z",
                    },
                )
            if tok == "tok-yes-2":
                return httpx.Response(
                    200,
                    json={"bids": [{"price": "0.60", "size": "10"}], "asks": [], "timestamp": "2026-05-01T12:06:00Z"},
                )
            if tok == "tok-yes-crossed":
                return httpx.Response(
                    200,
                    json={
                        "bids": [{"price": "0.70", "size": "1"}],
                        "asks": [{"price": "0.65", "size": "1"}],
                        "timestamp": "2026-05-01T12:00:00Z",
                    },
                )
        if url.startswith(POLYMARKET_CLOB_MIDPOINT_URL):
            return httpx.Response(200, json={"mid": "0.625"})
        return httpx.Response(404, json={"error": "not found"})

    with _mock_client(_handler) as client:
        batch = fetch_polymarket_markets(client=client)
        direct_mid = fetch_polymarket_midpoint("tok-yes-2", client=client)

    assert direct_mid == 0.625
    assert len(batch.quotes) == 2
    assert batch.rejected_count == 1
    assert batch.rejections[0]["market_id"] == "pm-crossed"
    assert "crossed" in batch.rejections[0]["reason"]

    by_id = {q.market_id: q for q in batch.quotes}
    fed = by_id["pm-fed-1"]
    assert fed.token_id == "tok-yes-1"  # respected outcomes=['No','Yes'] index
    assert (fed.yes_bid, fed.yes_ask, fed.yes_mid, fed.spread) == (0.42, 0.46, 0.44, 0.04)
    assert fed.observed_at == "2026-05-01T12:01:00.000000Z"

    gold = by_id["pm-one-sided"]
    assert (gold.yes_bid, gold.yes_ask, gold.yes_mid, gold.spread) == (0.6, None, 0.625, None)
    assert gold.topic == "gold_price" and gold.tickers == ("GLD",) and gold.is_macro is False

    # Reversed outcomes=['No','Yes'] also picks the YES index for outcomePrices fallback.
    with _mock_client(
        lambda req: httpx.Response(
            200,
            json={
                "data": [
                    {
                        "conditionId": "pm-rev-op",
                        "outcomes": '["No", "Yes"]',
                        "outcomePrices": '["0.38", "0.62"]',
                        "updatedAt": "2026-05-01T12:00:00Z",
                    }
                ]
            },
        )
    ) as client:
        rev_batch = fetch_polymarket_markets(enrich_clob=False, client=client)
    assert len(rev_batch.quotes) == 1
    assert rev_batch.quotes[0].yes_mid == 0.62

    # Regression (#34 #1): explicit midpoint outside two-sided [yes_bid, yes_ask] is rejected.
    with pytest.raises(ValueError, match="midpoint"):
        normalize_polymarket_market(
            {"conditionId": "pm-bad-mid", "updatedAt": "2026-05-01T12:00:00Z"},
            book={"yes_bid": 0.40, "yes_ask": 0.50},
            midpoint=0.90,
        )
    valid_mid_q = normalize_polymarket_market(
        {"conditionId": "pm-ok-mid", "updatedAt": "2026-05-01T12:00:00Z"},
        book={"yes_bid": 0.40, "yes_ask": 0.50},
        midpoint=0.47,
    )
    assert valid_mid_q.yes_mid == 0.47


def test_response_size_cap_4mib_and_query_stripped_errors() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        fetch_kalshi_markets(max_bytes=MAX_RESPONSE_BYTES + 1)

    # Declared Content-Length > 4 MiB rejected before reading full body.
    def _big_header(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)},
            content=b"{}",
        )

    with _mock_client(_big_header) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            fetch_kalshi_markets(client=client)
        assert exc_info.value.reason_code == "invalid_response"

    # Undeclared streamed body > 4 MiB rejected by read_bounded_response.
    class _OverLimitStream(httpx.SyncByteStream):
        def __iter__(self):
            chunk = b"a" * 65536
            for _ in range((MAX_RESPONSE_BYTES // len(chunk)) + 2):
                yield chunk

    def _big_stream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_OverLimitStream())

    with _mock_client(_big_stream) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            fetch_kalshi_markets(client=client)
        assert exc_info.value.reason_code == "invalid_response"

    # Query strings containing secrets must never leak in error strings.
    secret = "SUPER_SECRET_TOKEN_98765"

    def _transport_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"failed to reach {KALSHI_MARKETS_URL}?api_key={secret}&cursor=1"
        )

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_transport_fail) as client:
            with pytest.raises(SourceFetchError) as err:
                fetch_kalshi_markets(
                    url=f"{KALSHI_MARKETS_URL}?api_key={secret}",
                    params={"token": secret},
                    client=client,
                )
    assert secret not in str(err.value)
    assert "?..." in str(err.value)


def test_venue_fail_isolation_static_mapping_and_enrichment_schema() -> None:
    # Zero fuzzy matching: title mentioning Fed and AAPL without exact static key stays unmapped.
    topic, tickers, is_macro = resolve_static_mapping(
        "kalshi",
        "UNMAPPED-AAPL-FED-TITLE",
        keys=("RANDOM_SERIES",),
    )
    assert (topic, tickers, is_macro) == (None, (), False)

    custom_map = {
        ("polymarket", "pm-aapl-q3"): TopicMapping("earnings", ("AAPL",), is_macro=False),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(KALSHI_MARKETS_URL):
            return httpx.Response(500, text="upstream outage ?secret=LEAKME")
        if url.startswith(POLYMARKET_GAMMA_MARKETS_URL):
            return httpx.Response(
                200,
                json=[
                    {
                        "conditionId": "pm-fed-older",
                        "eventSlug": "fed-decision",
                        "question": "Fed holds rates",
                        "bestBid": "0.50",
                        "bestAsk": "0.54",
                        "updatedAt": "2026-05-01T10:00:00Z",
                    },
                    {
                        "conditionId": "pm-fed-older",
                        "eventSlug": "fed-decision",
                        "question": "Fed holds rates",
                        "bestBid": "0.60",
                        "bestAsk": "0.64",
                        "updatedAt": "2026-05-01T12:00:00Z",
                    },
                    {
                        "conditionId": "pm-aapl-q3",
                        "question": "AAPL beats Q3 EPS?",
                        "bestBid": "0.68",
                        "bestAsk": "0.72",
                        "updatedAt": "2026-05-01T12:00:00Z",
                    },
                    {
                        "conditionId": "pm-unmapped",
                        "question": "Will the Fed cut rates for AAPL and SPY?",
                        "bestBid": "0.40",
                        "bestAsk": "0.45",
                        "updatedAt": "2026-05-01T12:00:00Z",
                    },
                    {
                        "conditionId": "pm-bad",
                        "bestBid": "0.90",
                        "bestAsk": "0.10",
                        "updatedAt": "2026-05-01T12:00:00Z",
                    },
                ],
            )
        return httpx.Response(404)

    with provider_budget("prediction_markets", time.monotonic() + 5.0, max_attempts=1, sleep=lambda _: None):
        with _mock_client(_handler) as client:
            batch = fetch_all_prediction_markets(
                enrich_clob=False, client=client, custom_map=custom_map
            )

    # Kalshi outage did not crash Polymarket; secrets stripped.
    assert len(batch.errors) == 1
    assert batch.errors[0]["venue"] == "kalshi"
    assert "LEAKME" not in batch.errors[0]["error"]
    assert batch.rejected_count == 1

    enrichment = build_prediction_market_enrichment(batch, tickers=["AAPL", "TLT"])
    assert set(enrichment.keys()) == {"by_ticker", "macro", "meta"}
    assert enrichment["meta"] == {"rejected_count": 1, "venues": ["kalshi", "polymarket"]}
    assert set(enrichment["by_ticker"].keys()) == {"AAPL", "TLT"}
    assert len(enrichment["by_ticker"]["AAPL"]) == 1
    assert enrichment["by_ticker"]["AAPL"][0]["market_id"] == "pm-aapl-q3"
    # Deduplicated to the newest observed_at snapshot (mid 0.62, not 0.52).
    tlt_item = enrichment["by_ticker"]["TLT"][0]
    assert set(tlt_item.keys()) == EXPECTED_ITEM_KEYS
    assert tlt_item["yes_mid"] == 0.62
    assert tlt_item["observed_at"] == "2026-05-01T12:00:00.000000Z"
    assert len(enrichment["macro"]) == 1
    assert enrichment["macro"][0]["market_id"] == "pm-fed-older"
    assert set(enrichment["macro"][0].keys()) == EXPECTED_ITEM_KEYS
    # Strict JSON serializability (no NaN/Inf).
    json.dumps(enrichment, allow_nan=False)
