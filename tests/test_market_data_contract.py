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
from tradingagents.strategies.trading_calendar import is_session, next_session, previous_session, session_close, session_open

_SESSION = date(2026, 7, 31)
_AS_OF = datetime(2026, 7, 31, 22, tzinfo=timezone.utc)


def _bar(**ov: object) -> MarketBar:
    base: dict[str, object] = dict(ticker="AAPL", session=_SESSION, open=Decimal("100"), high=Decimal("103"), low=Decimal("99"), close=Decimal("102"), source="alpaca-sip-v2", fetched_at=_AS_OF, adjusted=False)
    base.update(ov)
    return MarketBar(**base)  # type: ignore[arg-type]


def _json_http(payload: dict) -> httpx.Response:
    raw = json.dumps(payload).encode("utf-8")
    return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw)


def test_xnys_calendar_price_source_surface_and_bar_validation():
    assert next_session(date(2026, 7, 2)) == date(2026, 7, 6) and not is_session(date(2026, 7, 3))
    assert previous_session(date(2026, 7, 4)) == date(2026, 7, 2)
    assert session_open(date(2026, 11, 27)).utcoffset() == timedelta(0) and session_close(date(2026, 11, 27)).hour == 18

    src = AlpacaCorporateActionsSource(now=lambda: _AS_OF)
    assert all(not hasattr(src, m) for m in ("get_daily_bars", "refresh_daily_bars", "resolve_candidate_daily_bars", "resolve_governed_daily_bars"))
    assert all(callable(getattr(src, m)) for m in ("get_corporate_actions", "enrich_dividend_payment_terms", "get_total_return_closes"))
    assert isinstance(build_price_source(GenerationConfig()), AlpacaSIPPriceSource)
    assert isinstance(build_price_source({"autoresearch": {"paper_ledger": {"price_source": "alpaca_sip"}}}), AlpacaSIPPriceSource)

    with pytest.raises(BarValidationError, match="missing"):
        validate_required_bars({}, {"AAPL"}, _SESSION, _AS_OF)
    for bad, err in (
        (_bar(adjusted=True), "adjusted"), (_bar(fetched_at=datetime(2026, 7, 31, 22)), "naive"),
        (_bar(fetched_at=_AS_OF + timedelta(seconds=1)), "future"), (_bar(fetched_at=_AS_OF - timedelta(hours=24, seconds=1)), "stale"),
        (_bar(ticker="MSFT"), "mismatched"), (_bar(close=Decimal("0")), "invalid"),
        (_bar(close=Decimal("NaN")), "invalid"), (_bar(open=Decimal("104")), "incoherent"),
    ):
        with pytest.raises(BarValidationError, match=err):
            validate_required_bars({("AAPL", _SESSION): bad}, {"AAPL"}, _SESSION, _AS_OF)


def test_benchmarks_and_corporate_actions_contracts(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    seen: list[dict] = []
    bm_resp = _json_http({"bars": {"SPY": [{"t": "2026-07-31T04:00:00Z", "o": 550.0, "h": 551.0, "l": 549.0, "c": 550.0, "v": 1000, "n": 10}], "BIL": [{"t": "2026-07-31T04:00:00Z", "o": 91.5, "h": 91.6, "l": 91.4, "c": 91.5, "v": 1000, "n": 10}]}, "next_page_token": None})
    closes = AlpacaCorporateActionsSource(now=lambda: _AS_OF, sip_source=AlpacaHistoricalSIPSource(get=lambda _u, *, params=None, **_kw: (seen.append(dict(params or {})), bm_resp)[1])).get_total_return_closes(["SPY", "BIL"], _SESSION, _SESSION)
    assert seen[0]["adjustment"] == "all" and seen[0]["feed"] == "sip"
    assert closes[("SPY", _SESSION)].close == Decimal("550") and closes[("SPY", _SESSION)].source == "alpaca-sip-1d-all" and closes[("SPY", _SESSION)].fetched_at == _AS_OF

    with pytest.raises(BarValidationError, match="unavailable"):
        AlpacaCorporateActionsSource(now=lambda: _AS_OF, sip_source=AlpacaHistoricalSIPSource(get=lambda *_a, **_kw: httpx.Response(503, json={}))).get_total_return_closes(["SPY", "BIL"], _SESSION, _SESSION)
    for bad_c in (0, -1):
        with pytest.raises(BarValidationError, match="missing benchmark closes"):
            AlpacaCorporateActionsSource(now=lambda: _AS_OF, sip_source=AlpacaHistoricalSIPSource(get=lambda *_a, _c=bad_c, **_kw: _json_http({"bars": {"SPY": [{"t": "2026-07-31T04:00:00Z", "o": 10.0, "h": 11.0, "l": 9.0, "c": _c, "v": 1000, "n": 10}]}, "next_page_token": None}))).get_total_return_closes(["SPY"], _SESSION, _SESSION)

    ca_src = AlpacaCorporateActionsSource(now=lambda: _AS_OF, get=lambda *_a, **_kw: _json_http({"corporate_actions": {"cash_dividends": [{"symbol": "AAPL", "ex_date": "2026-07-31", "rate": 0.24}], "forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": 2, "old_rate": 1}], "reverse_splits": []}, "next_page_token": None}))
    a1, a2 = ca_src.get_corporate_actions(["AAPL"], _SESSION), ca_src.get_corporate_actions(["AAPL"], _SESSION)
    assert [(a.action_type, a.ratio, a.cash_per_share) for a in a1] == [("cash_dividend", None, Decimal("0.24")), ("split", Decimal("2"), None)]
    assert all(a.verified for a in a1) and [a.action_id for a in a1] == [a.action_id for a in a2]

    bad_ca = AlpacaCorporateActionsSource(now=lambda: _AS_OF, get=lambda *_a, **_kw: _json_http({"corporate_actions": {"cash_dividends": [], "forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": "not-a-ratio", "old_rate": 1}], "reverse_splits": []}, "next_page_token": None}))
    with pytest.raises(CorporateActionValidationError, match="AAPL/2026-07-31"):
        bad_ca.get_corporate_actions(["AAPL"], _SESSION)
