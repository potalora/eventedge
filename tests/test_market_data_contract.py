"""Contract tests for authoritative XNYS market-data boundaries."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import httpx
import pytest

from tradingagents.strategies.config import GenerationConfig
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import (
    AlpacaCorporateActionsSource,
    AlpacaSIPPriceSource,
    BarValidationError,
    CorporateActionValidationError,
    build_price_source,
    validate_required_bars,
)
from tradingagents.strategies.trading_calendar import (
    is_session,
    next_session,
    previous_session,
    session_close,
    session_open,
)


_SESSION = date(2026, 7, 31)
_AS_OF = datetime(2026, 7, 31, 22, tzinfo=timezone.utc)


def _bar(**overrides: object) -> MarketBar:
    values: dict[str, object] = {
        "ticker": "AAPL",
        "session": _SESSION,
        "open": Decimal("100"),
        "high": Decimal("103"),
        "low": Decimal("99"),
        "close": Decimal("102"),
        "source": "alpaca-sip-v2",
        "fetched_at": _AS_OF,
        "adjusted": False,
    }
    values.update(overrides)
    return MarketBar(**values)  # type: ignore[arg-type]


def test_xnys_weekend_holiday_and_early_close():
    assert next_session(date(2026, 7, 2)) == date(2026, 7, 6)
    assert not is_session(date(2026, 7, 3))
    assert previous_session(date(2026, 7, 4)) == date(2026, 7, 2)
    assert session_open(date(2026, 11, 27)).utcoffset() == timedelta(0)
    assert session_close(date(2026, 11, 27)).hour == 18


def test_alpaca_corporate_actions_source_has_no_daily_or_intraday_bar_methods():
    source = AlpacaCorporateActionsSource(now=lambda: _AS_OF)
    for removed in (
        "get_daily_bars",
        "refresh_daily_bars",
        "resolve_candidate_daily_bars",
        "resolve_governed_daily_bars",
    ):
        assert not hasattr(source, removed)
    for retained in (
        "get_corporate_actions",
        "enrich_dividend_payment_terms",
        "get_total_return_closes",
    ):
        assert callable(getattr(source, retained))


def test_build_price_source_accepts_generation_config_and_mapping():
    cfg = GenerationConfig()
    assert isinstance(build_price_source(cfg), AlpacaSIPPriceSource)
    assert isinstance(
        build_price_source({"autoresearch": {"paper_ledger": {"price_source": "alpaca_sip"}}}),
        AlpacaSIPPriceSource,
    )


def test_benchmark_closes_are_total_return_adjusted(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    seen: list[dict[str, object]] = []
    payload = {
        "bars": {
            "SPY": [{"t": "2026-07-31T04:00:00Z", "o": 550.0, "h": 551.0, "l": 549.0, "c": 550.0, "v": 1000, "n": 10}],
            "BIL": [{"t": "2026-07-31T04:00:00Z", "o": 91.5, "h": 91.6, "l": 91.4, "c": 91.5, "v": 1000, "n": 10}],
        },
        "next_page_token": None,
    }
    raw = json.dumps(payload).encode("utf-8")

    def fake_get(_url, *, params=None, **_kwargs):
        seen.append(dict(params or {}))
        return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw)

    source = AlpacaCorporateActionsSource(now=lambda: _AS_OF, sip_source=AlpacaHistoricalSIPSource(get=fake_get))
    closes = source.get_total_return_closes(["SPY", "BIL"], _SESSION, _SESSION)

    assert seen[0]["adjustment"] == "all"
    assert seen[0]["feed"] == "sip"
    observation = closes[("SPY", _SESSION)]
    assert observation.close == Decimal("550")
    assert observation.source == "alpaca-sip-1d-all"
    assert observation.fetched_at == _AS_OF


def test_sip_benchmark_outage_fails_closed(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    source = AlpacaCorporateActionsSource(
        now=lambda: _AS_OF,
        sip_source=AlpacaHistoricalSIPSource(get=lambda *_a, **_kw: httpx.Response(503, json={})),
    )
    with pytest.raises(BarValidationError, match="unavailable"):
        source.get_total_return_closes(["SPY", "BIL"], _SESSION, _SESSION)


@pytest.mark.parametrize("close", [0, -1])
def test_nonpositive_adjusted_benchmark_close_fails_closed(monkeypatch, close):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    raw = json.dumps({
        "bars": {"SPY": [{"t": "2026-07-31T04:00:00Z", "o": 10.0, "h": 11.0, "l": 9.0, "c": close, "v": 1000, "n": 10}]},
        "next_page_token": None,
    }).encode("utf-8")
    source = AlpacaCorporateActionsSource(
        now=lambda: _AS_OF,
        sip_source=AlpacaHistoricalSIPSource(
            get=lambda *_a, **_kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw)
        ),
    )
    with pytest.raises(BarValidationError, match="missing benchmark closes"):
        source.get_total_return_closes(["SPY"], _SESSION, _SESSION)


@pytest.mark.parametrize(
    ("bar", "error"),
    [
        (_bar(adjusted=True), "adjusted"),
        (_bar(fetched_at=datetime(2026, 7, 31, 22)), "naive"),
        (_bar(fetched_at=_AS_OF + timedelta(seconds=1)), "future"),
        (_bar(fetched_at=_AS_OF - timedelta(hours=24, seconds=1)), "stale"),
        (_bar(ticker="MSFT"), "mismatched"),
        (_bar(close=Decimal("0")), "invalid"),
        (_bar(close=Decimal("NaN")), "invalid"),
        (_bar(open=Decimal("104")), "incoherent"),
    ],
)
def test_invalid_required_bars_fail_closed(bar: MarketBar, error: str):
    with pytest.raises(BarValidationError, match=error):
        validate_required_bars({("AAPL", _SESSION): bar}, {"AAPL"}, _SESSION, _AS_OF)


def test_missing_required_bar_fails_closed():
    with pytest.raises(BarValidationError, match="missing"):
        validate_required_bars({}, {"AAPL"}, _SESSION, _AS_OF)


def test_corporate_actions_are_verified_and_stably_identified(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    raw = json.dumps({
        "corporate_actions": {
            "cash_dividends": [{"symbol": "AAPL", "ex_date": "2026-07-31", "rate": 0.24}],
            "forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": 2, "old_rate": 1}],
            "reverse_splits": [],
        },
        "next_page_token": None,
    }).encode("utf-8")
    source = AlpacaCorporateActionsSource(
        now=lambda: _AS_OF,
        get=lambda *_a, **_kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw),
    )

    first = source.get_corporate_actions(["AAPL"], _SESSION)
    second = source.get_corporate_actions(["AAPL"], _SESSION)

    assert [
        (action.action_type, action.ratio, action.cash_per_share) for action in first
    ] == [
        ("cash_dividend", None, Decimal("0.24")),
        ("split", Decimal("2"), None),
    ]
    assert all(action.verified for action in first)
    assert [action.action_id for action in first] == [
        action.action_id for action in second
    ]


def test_unparseable_nonzero_corporate_action_fails_closed(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    raw = json.dumps({
        "corporate_actions": {
            "cash_dividends": [],
            "forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": "not-a-ratio", "old_rate": 1}],
            "reverse_splits": [],
        },
        "next_page_token": None,
    }).encode("utf-8")
    source = AlpacaCorporateActionsSource(
        now=lambda: _AS_OF,
        get=lambda *_a, **_kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw),
    )

    with pytest.raises(CorporateActionValidationError, match="AAPL/2026-07-31"):
        source.get_corporate_actions(["AAPL"], _SESSION)
