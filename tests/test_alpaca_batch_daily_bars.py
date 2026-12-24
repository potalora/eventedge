"""Offline full-population SIP acquisition and completeness regressions."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import httpx
import pytest

from test_request_policy import Clock
from tradingagents.strategies.data_sources.request_policy import provider_budget
from tradingagents.strategies.execution.alpaca_daily_bar import (
    MAX_BATCH_BYTES,
    AlpacaBarFailure,
    AlpacaDailyBarResult,
    AlpacaHistoricalSIPSource,
)
from tradingagents.strategies.execution.price_source import AlpacaSIPPriceSource

SESSION = date(2026, 10, 9)
NOW = datetime(2026, 10, 10, 1, tzinfo=timezone.utc)


def row(**changes):
    return {"t": "2026-10-09T04:00:00Z", "o": "1", "h": "3", "l": "1", "c": "2", "v": 1, "n": 1, **changes}


class Response:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.headers = body, status, {}
        self.content, self.closed = json.dumps(body).encode(), 0
    def json(self, **kwargs):
        return deepcopy(self.body)
    def iter_content(self, chunk_size=65536):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]
    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")


def resolve(source, tickers):
    return source.resolve_candidate_daily_bars(tickers, SESSION, NOW, timedelta(hours=24))


def test_batch_1466_symbols_pagination_and_short_pages():
    clock, calls, responses, diags = Clock(), [], [], []
    symbols = [f"S{i:04}" for i in range(1466)]
    def get(url, **kw):
        calls.append((url, kw))
        req = kw["params"].get("symbols", "").split(",")
        r = Response({"bars": {s: [row()] for s in reversed(req)}, "next_page_token": None})
        responses.append(r); clock.now += 0.06; return r
    source = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=get), now=lambda: NOW)
    with provider_budget("alpaca", 300, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, diagnostics=diags):
        res = resolve(source, symbols + [symbols[0]])
    assert len(res.bars) == 1466 and res.quarantined_tickers == frozenset() and [a.ticker for a in res.attempts] == symbols
    assert len(calls) == 15 and all(u == "https://data.alpaca.markets/v2/stocks/bars" for u, _ in calls)
    assert [len(o["params"]["symbols"].split(",")) for _, o in calls] == [100] * 14 + [66]
    assert all(r.closed == 1 for r in responses) and all(d["attempts"] == 1 for d in diags) and clock.now < 1 and clock.waits == []
    assert res.bars[symbols[-1], SESSION].close == Decimal("2")
    with provider_budget("alpaca", 300, clock=clock, sleep=clock.sleep, random_fn=lambda: 0):
        assert resolve(source, symbols).bars == res.bars and len(calls) == 30

    # Pagination preserves exact params & closes all pages; 100 short pages cover 100 symbols.
    p_resps = [Response({"bars": {"ICE": [row(c="3")]}, "next_page_token": "second"}), Response({"bars": {"BRC": [row()]}, "next_page_token": None})]
    p_calls = []
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, random_fn=lambda: 0):
        paged = AlpacaHistoricalSIPSource(get=lambda u, **kw: (p_calls.append((u, deepcopy(kw))), p_resps[len(p_calls) - 1])[1]).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert paged["BRC"].bar.close == Decimal("2") and paged["ICE"].bar.close == Decimal("3") and all(i.pagination_complete for i in paged.values())
    expected = {"symbols": "BRC,ICE", "feed": "sip", "adjustment": "raw", "timeframe": "1Day", "start": "2026-10-09T00:00:00-04:00", "end": "2026-10-10T00:45:00+00:00", "asof": "-", "currency": "USD", "sort": "asc", "limit": 201}
    assert p_calls[0][1]["params"] == expected and p_calls[1][1]["params"] == {**expected, "page_token": "second"}
    assert all(c[1]["allow_redirects"] is False for c in p_calls) and all(r.closed == 1 for r in p_resps)

    syms100, rs100 = [f"S{i:04}" for i in range(100)], []
    def _short(*a, **kw):
        idx = len(rs100)
        r = Response({"bars": {syms100[idx]: [row()]}, "next_page_token": str(idx + 1) if idx < 99 else None})
        rs100.append(r); return r
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, random_fn=lambda: 0):
        r100 = AlpacaHistoricalSIPSource(get=_short).fetch_daily_bars(syms100, SESSION, now=NOW)
    assert len(r100) == 100 and all(i.bar is not None for i in r100.values()) and len(rs100) == 100 and all(r.closed == 1 for r in rs100)


@pytest.mark.parametrize("bad", [
    {"bars": {"OTHER": [row()]}, "next_page_token": None},
    {"bars": {"ICE": [row()]}},
    {"bars": {"ICE": [row()]}, "next_page_token": "second"},
    {"bars": {"ICE": [row()]}, "next_page_token": ""},
    {"bars": [], "next_page_token": None},
])
def test_incomplete_or_ambiguous_batch_does_not_publish_good_prefix(bad):
    pages, calls = [Response({"bars": {"BRC": [row()]}, "next_page_token": "second"}), Response(bad)], []
    res = AlpacaHistoricalSIPSource(get=lambda *a, **kw: (calls.append(kw), pages[min(len(calls) - 1, 1)])[1]).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert set(res) == {"BRC", "ICE"} and all(i.bar is None for i in res.values()) and len(calls) == 2 and all(r.closed == 1 for r in pages)


@pytest.mark.parametrize("bad_rows", [
    [row(), row()], [row(t="2026-10-08T04:00:00Z")], [row(t="2026-10-09T13:30:00Z")],
    [row(t="2026-10-09T00:00:00")], [row(h="1")], [row(l="3")], [row(c="NaN")], [row(o=0)], [row(c=True)], [None], "not-a-list",
])
def test_bad_known_symbol_quarantined_without_discarding_valid_sibling(bad_rows):
    resp = Response({"bars": {"ICE": bad_rows, "BRC": [row()]}, "next_page_token": None})
    res = resolve(AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, **kw: resp), now=lambda: NOW), ["BRC", "ICE"])
    assert set(res.bars) == {("BRC", SESSION)} and res.quarantined_tickers == frozenset({"ICE"})
    assert res.attempts[1].validation_error.startswith("invalid_response ICE/2026-10-09") and resp.closed == 1


def test_missing_deadline_errors_limits_duplicates_and_revalidation(monkeypatch):
    # Complete batch missing symbol is explicit missing and refreshed on next call.
    for bars in ({"BRC": [row()]}, {"BRC": [row()], "ICE": []}):
        calls = []
        src = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, _b=bars, _c=calls, **kw: (_c.append(kw), Response({"bars": _b if len(_c) == 1 else {"BRC": [row()], "ICE": [row()]}, "next_page_token": None}))[1]), now=lambda: NOW)
        first = resolve(src, ["BRC", "ICE"])
        assert set(first.bars) == {("BRC", SESSION)} and first.attempts[1].validation_error.startswith("missing ICE/2026-10-09")
        second = resolve(src, ["BRC", "ICE"])
        assert set(second.bars) == {("BRC", SESSION), ("ICE", SESSION)} and len(calls) == 2

    # Deadline exhaustion during streaming body read records attempt and hides secrets.
    c1, calls1 = Clock(), []
    src_to = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, **kw: (calls1.append(kw), setattr(c1, "now", 300), Response({"bars": {"BRC": [row()]}, "next_page_token": "second"}))[2]), now=lambda: NOW)
    with provider_budget("alpaca", 300, clock=c1, sleep=c1.sleep, random_fn=lambda: 0):
        r_to = resolve(src_to, ["BRC", "ICE"])
    assert r_to.bars == {} and len(calls1) == 1 and all("reason=timeout" in a.validation_error and "attempts=1" in a.validation_error for a in r_to.attempts)

    src_err = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, **kw: (_ for _ in ()).throw(httpx.ReadTimeout("PRIVATE_SECRET"))), now=lambda: NOW)
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, random_fn=lambda: 0):
        r_err = resolve(src_err, ["BRC", "ICE"])
    assert r_err.bars == {} and "PRIVATE_SECRET" not in repr(r_err) and all("reason=timeout" in a.validation_error and "attempts=3" in a.validation_error for a in r_err.attempts)

    # Legacy scalar failure string preserved.
    class LegacySource:
        def fetch_daily_bar(self, *a, **kw): return AlpacaDailyBarResult(None, AlpacaBarFailure.TRANSPORT_ERROR)
    assert resolve(AlpacaSIPPriceSource(sip_source=LegacySource(), now=lambda: NOW), ["BRC"]).attempts[0].validation_error == "transport_error BRC/2026-10-09"

    # Batch limits (pages/rows/bytes) fail closed and close every page.
    for limit in ("pages", "rows", "bytes"):
        rs = []
        def _lim(*a, _l=limit, _rs=rs, **kw):
            r = Response({"bars": {}, "next_page_token": f"p-{len(_rs)+1}"}) if _l == "pages" else Response({"bars": {"BRC": [row()] * (10001 if _l == "rows" else 1)}, "next_page_token": None})
            if _l == "bytes": r.content = b" " * (MAX_BATCH_BYTES + 1)
            _rs.append(r); return r
        with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, random_fn=lambda: 0):
            res = AlpacaHistoricalSIPSource(get=_lim).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
        assert all(i.bar is None and i.reason_code == "invalid_response" for i in res.values())
        assert len(rs) == (128 if limit == "pages" else 1) and all(r.closed == 1 for r in rs)

    # Repeated symbol across pages, HTTP 4xx, invalid scope, cache expiry, duplicate JSON keys, broken close.
    rep_pages = [Response({"bars": {"BRC": [row()]}, "next_page_token": "next"}), Response({"bars": {"BRC": [row()], "ICE": [row()]}, "next_page_token": None})]
    rep_res = AlpacaHistoricalSIPSource(get=lambda *a, **kw: rep_pages.pop(0)).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert rep_res["BRC"].bar is None and rep_res["ICE"].bar.close == Decimal("2")

    for status in (401, 403, 422):
        r4 = Response({"private": "PRIVATE_SECRET"}, status)
        res4 = resolve(AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, _r=r4, **kw: _r), now=lambda: NOW), ["BRC", "ICE"])
        assert res4.bars == {} and r4.closed == 1 and "PRIVATE_SECRET" not in repr(res4) and all(f"http_status={status}" in a.validation_error and "attempts=1" in a.validation_error for a in res4.attempts)

    for scope, syms, ts in (("invalid_symbol", ["BRC", "../ICE"], NOW), ("early", ["BRC", "ICE"], datetime(2026, 10, 9, 20, 14, tzinfo=timezone.utc)), ("credentials", ["BRC", "ICE"], NOW)):
        with monkeypatch.context() as mp:
            if scope == "credentials": mp.delenv("ALPACA_API_KEY")
            out = AlpacaHistoricalSIPSource(get=lambda *a, **kw: pytest.fail("forbidden")).fetch_daily_bars(syms, SESSION, now=ts)
            assert set(out) == set(syms) and all(i.bar is None for i in out.values())

    clk, c_calls = [NOW], []
    src_ref = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=lambda *a, **kw: (c_calls.append(kw), Response({"bars": {"BRC": [row()], "ICE": [row()]}, "next_page_token": None}))[1]), now=lambda: clk[0])
    f1 = resolve(src_ref, ["BRC", "ICE"])
    clk[0] += timedelta(hours=25)
    f2 = src_ref.resolve_candidate_daily_bars(["BRC", "ICE"], SESSION, clk[0], timedelta(hours=24))
    assert len(c_calls) == 2 and f2.bars["BRC", SESSION].fetched_at == clk[0] != f1.bars["BRC", SESSION].fetched_at

    obs = AlpacaHistoricalSIPSource(get=lambda *a, **kw: Response({"bars": {"BRC": [row()], "ICE": [row()]}, "next_page_token": None})).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    for mut in ("symbol", "stale", "future", "feed"):
        bad = obs["ICE"]
        bad = replace(bad, bar=replace(bad.bar, ticker="BRC")) if mut == "symbol" else replace(bad, bar=replace(bad.bar, fetched_at=NOW - timedelta(days=2))) if mut == "stale" else replace(bad, bar=replace(bad.bar, fetched_at=NOW + timedelta(days=2))) if mut == "future" else replace(bad, feed="iex")
        class _Prov:
            def fetch_daily_bars(self, *a, _b=bad, **kw): return {**obs, "ICE": _b}
            def fetch_daily_bar(self, *a, **kw): pytest.fail("no scalar fallback")
        rv = resolve(AlpacaSIPPriceSource(sip_source=_Prov(), now=lambda: NOW), ["BRC", "ICE"])
        assert set(rv.bars) == {("BRC", SESSION)} and rv.quarantined_tickers == frozenset({"ICE"})

    dup = Response({}); dup.content = b'{"bars":{"BRC":[],"BRC":[]},"next_page_token":null}'
    assert all(i.bar is None for i in AlpacaHistoricalSIPSource(get=lambda *a, **kw: dup).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW).values()) and dup.closed == 1

    class BrokenClose(Response):
        def close(self): super().close(); raise RuntimeError("PRIVATE_SECRET")
    bc = BrokenClose({"bars": {"BRC": [row()], "ICE": [row()]}, "next_page_token": None})
    bc_res = AlpacaHistoricalSIPSource(get=lambda *a, **kw: bc).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert all(i.bar is not None for i in bc_res.values()) and bc.closed == 1 and "PRIVATE_SECRET" not in repr(bc_res)
