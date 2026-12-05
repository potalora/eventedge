"""Offline contract regressions, including observed 2026-09-22 SIP bars."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import Mock

import httpx
import pytest

from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaBarFailure,
    AlpacaDailyBarResult,
    AlpacaHistoricalSIPSource,
    REQUEST_TIMEOUT,
    SOURCE,
)

SESSION = date(2026, 9, 22)
NOW = datetime(2026, 9, 22, 22, tzinfo=timezone.utc)
# OHLC values observed during the Sep 22 investigation; activity metadata
# below is synthetic positive test evidence, not a recovered provider record.
PRICES = {
    "BRC": ("84.51", "84.51", "83.0675", "83.39"),
    "ICE": ("155.92", "155.92", "152.505", "152.93"),
}


def payload(ticker="BRC"):
    return {
        "bars": {ticker: [dict(t="2026-09-22T04:00:00Z", v=1, n=1, **dict(zip("ohlc", PRICES[ticker])))]},
        "next_page_token": None,
    }


def source_for(body=None, *, status=200, raw_bytes=None):
    content = raw_bytes if raw_bytes is not None else json.dumps(payload() if body is None else body).encode()
    response = Mock(status_code=status, headers={})
    response.iter_bytes.side_effect = lambda **_: iter([content])
    get = Mock(return_value=response)
    return AlpacaHistoricalSIPSource(get=get), get


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.time.sleep", lambda _: None)
    monkeypatch.setenv("ALPACA_API_KEY", "test-key-do-not-persist")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret-do-not-persist")


@pytest.mark.parametrize("ticker", ["BRC", "ICE"])
def test_sep22_observed_ohlc_with_synthetic_positive_activity(ticker):
    source, get = source_for(payload(ticker))
    result = source.fetch_daily_bar(ticker, SESSION, now=NOW)
    assert result.failure is None
    bar = result.bar
    assert (bar.open, bar.high, bar.low, bar.close) == tuple(map(Decimal, PRICES[ticker]))
    assert (bar.ticker, bar.session, bar.source, bar.adjusted, bar.fetched_at) == (
        ticker, SESSION, SOURCE, False, NOW
    )
    assert (result.response_symbol, result.row_count, result.pagination_complete) == (ticker, 1, True)
    assert (result.feed, result.adjustment, result.timeframe) == ("sip", "raw", "1Day")
    assert result.bar_timestamp == result.request_start
    assert result.request_end == NOW - timedelta(minutes=15)
    get.assert_called_once()
    args, kwargs = get.call_args
    assert args == ("https://data.alpaca.markets/v2/stocks/bars",)
    assert kwargs["params"] == {
        "symbols": ticker, "feed": "sip", "adjustment": "raw", "timeframe": "1Day", "limit": 201,
        "start": "2026-09-22T00:00:00-04:00", "end": "2026-09-22T21:45:00+00:00",
        "asof": "-", "currency": "USD", "sort": "asc",
    }
    assert kwargs["timeout"] == REQUEST_TIMEOUT
    assert kwargs["allow_redirects"] is False
    assert kwargs["stream"] is True
    get.return_value.close.assert_called_once()
    assert "test-key" not in repr(result) and "test-secret" not in repr(result)


@pytest.mark.parametrize("missing", ["ALPACA_API_KEY", "ALPACA_SECRET_KEY"])
def test_missing_credentials_fail_before_network(monkeypatch, missing):
    monkeypatch.setenv(missing, " ")
    source, get = source_for()
    assert source.fetch_daily_bar("BRC", SESSION, now=NOW).failure == AlpacaBarFailure.MISSING_CREDENTIALS
    get.assert_not_called()


@pytest.mark.parametrize("now", [NOW.replace(hour=19), NOW.replace(hour=20, minute=14, second=59)])
def test_require_session_close_plus_fifteen_minutes(now):
    source, get = source_for()
    assert source.fetch_daily_bar("BRC", SESSION, now=now).failure == AlpacaBarFailure.SESSION_NOT_READY
    get.assert_not_called()


def test_exact_delay_boundary_and_older_session_end():
    source, _ = source_for()
    at_boundary = source.fetch_daily_bar("BRC", SESSION, now=NOW.replace(hour=20, minute=15))
    assert at_boundary.failure is None
    assert at_boundary.request_end == NOW.replace(hour=20)
    older = source.fetch_daily_bar("BRC", SESSION, now=NOW + timedelta(days=1))
    assert older.failure is None
    assert older.request_end.isoformat() == "2026-09-22T23:59:59.999999-04:00"


@pytest.mark.parametrize("ticker,session,now", [
    ("brc", SESSION, NOW), (" BRC", SESSION, NOW), ("BRC/../ICE", SESSION, NOW),
    ("BRC", date(2026, 9, 20), NOW), ("BRC", SESSION, NOW.replace(tzinfo=None)),
    ("BRC", "2026-09-22", NOW), ("BRC", NOW, NOW),
])
def test_invalid_scope_never_requests(ticker, session, now):
    source, get = source_for()
    assert source.fetch_daily_bar(ticker, session, now=now).failure == AlpacaBarFailure.INVALID_REQUEST
    get.assert_not_called()


@pytest.mark.parametrize("mutation", [
    lambda p: p.update(bars={"ICE": p["bars"]["BRC"]}),
    lambda p: p.update(next_page_token="more"),
    lambda p: p.update(next_page_token=""),
    lambda p: p.pop("next_page_token"),
    lambda p: p.update(bars={}),
    lambda p: p["bars"]["BRC"].append(deepcopy(p["bars"]["BRC"][0])),
    lambda p: p.update(bars=p["bars"]["BRC"]),
    lambda p: p["bars"]["BRC"][0].update(t="2026-09-21T04:00:00Z"),
    lambda p: p["bars"]["BRC"][0].update(t="2026-09-22T13:30:00Z"),
    lambda p: p["bars"]["BRC"][0].update(t="2026-09-22T00:00:00"),
    lambda p: p["bars"]["BRC"][0].pop("t"),
    lambda p: p["bars"]["BRC"][0].pop("o"),
    lambda p: p["bars"]["BRC"][0].update(h="84.30500030517578"),  # original Yahoo BRC defect
    lambda p: p["bars"]["BRC"][0].update(l="84"),
])
def test_malformed_ambiguous_incoherent_evidence_is_rejected(mutation):
    body = payload()
    mutation(body)
    source, get = source_for(body)
    result = source.fetch_daily_bar("BRC", SESSION, now=NOW)
    assert result.bar is None and result.failure == AlpacaBarFailure.INVALID_RESPONSE
    if body.get("bars") == {}:
        assert result.reason_code == "missing_data"
    else:
        assert not result.pagination_complete
    if body.get("next_page_token") == "more":
        assert get.call_count == 2  # duplicate page_token stops pagination
    else:
        get.assert_called_once()  # no retry / alternative feed


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "0", "-1", None, True, [], {}])
@pytest.mark.parametrize("field", "ohlc")
def test_every_price_is_finite_positive_decimal(field, value):
    body = payload()
    body["bars"]["BRC"][0][field] = value
    source, _ = source_for(body)
    assert source.fetch_daily_bar("BRC", SESSION, now=NOW).failure == AlpacaBarFailure.INVALID_RESPONSE


@pytest.mark.parametrize("status", [301, 401, 403, 422, 429, 500])
def test_http_failures_do_not_fallback_or_parse_provider_body(status):
    source, get = source_for(status=status)
    result = source.fetch_daily_bar("BRC", SESSION, now=NOW)
    assert result.failure == AlpacaBarFailure.HTTP_ERROR
    assert get.call_count == (3 if status in {429, 500} else 1)
    get.return_value.iter_bytes.assert_not_called()


def test_transport_error_is_sanitized_and_has_no_fallback(caplog):
    get = Mock(side_effect=httpx.ReadTimeout("test-secret-do-not-persist"))
    result = AlpacaHistoricalSIPSource(get=get).fetch_daily_bar("BRC", SESSION, now=NOW)
    assert result.failure == AlpacaBarFailure.TRANSPORT_ERROR
    assert "test-secret" not in repr(result) + caplog.text
    assert get.call_count == 3


def test_invalid_json_is_sanitized_and_closed():
    source, get = source_for(raw_bytes=b"test-secret-do-not-persist")
    result = source.fetch_daily_bar("BRC", SESSION, now=NOW)
    assert result.failure == AlpacaBarFailure.INVALID_RESPONSE
    assert "test-secret" not in repr(result)
    get.return_value.close.assert_called_once()


def test_result_requires_exactly_one_bar_or_failure():
    with pytest.raises(ValueError):
        AlpacaDailyBarResult(None, None)


def test_transient_primary_sip_transport_recovers_with_one_shared_budget():
    from tradingagents.strategies.data_sources.request_policy import provider_budget
    from test_request_policy import Clock
    clock = Clock()
    source, get = source_for()
    good = get.return_value
    busy = Mock(status_code=503, headers={})
    get.side_effect = [busy, good]
    diagnostics = []
    with provider_budget('alpaca', 10, clock=clock, sleep=clock.sleep,
                         random_fn=lambda: 0, limits=(), diagnostics=diagnostics):
        result = source.fetch_daily_bar('BRC', SESSION, now=NOW)
    assert result.failure is None
    assert get.call_count == 2
    assert diagnostics[-1]['recovered'] is True
    assert diagnostics[-1]['attempts'] == 2
    assert sum(clock.waits) == 0.5
