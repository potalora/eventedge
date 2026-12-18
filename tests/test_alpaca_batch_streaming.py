"""Bound actual response-body consumption and publication by the parent budget."""
import gzip
import http.client
import io
import json

import httpx
import pytest
import requests
from urllib3.response import HTTPResponse

from test_alpaca_batch_daily_bars import NOW, SESSION, resolve, row
from test_request_policy import Clock
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import provider_budget, read_bounded_response
from tradingagents.strategies.execution import alpaca_daily_bar as adapter
from tradingagents.strategies.execution.price_source import AlpacaSIPPriceSource


class Body(io.BytesIO):
    def __init__(self, data=b"", *, infinite=False, advance=None):
        super().__init__(data)
        self.infinite, self.advance, self.acquired, self.read_sizes = infinite, advance, 0, []
    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.advance: self.advance()
        if self.infinite and self.acquired >= adapter.MAX_BATCH_BYTES + 65536:
            raise AssertionError("probe reader exceeded byte bound")
        data = b" " * size if self.infinite else super().read(size)
        self.acquired += len(data)
        return data


def response(body, *, headers=None, status=200):
    res = requests.Response()
    res.status_code = status
    res.headers.update(headers or {})
    enc = (headers or {}).get("Content-Encoding")
    res.raw = HTTPResponse(body=body, preload_content=False, headers={"Content-Encoding": enc} if enc else None)
    return res


def good_body():
    return json.dumps({"bars": {"BRC": [row()], "ICE": [row()]}, "next_page_token": None}).encode()


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "offline")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "offline")


@pytest.mark.parametrize("header", [None, "1", str(adapter.MAX_BATCH_BYTES + 1)])
def test_infinite_body_stops_at_byte_cap_and_closes(header):
    body, opts = Body(infinite=True), []
    rec = response(body, headers={} if header is None else {"Content-Length": header})
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        res = adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: (opts.append(kw), rec)[1]).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert opts[0]["stream"] is True and all(i.bar is None and i.reason_code == "invalid_response" for i in res.values())
    assert body.acquired <= adapter.MAX_BATCH_BYTES + 65536 and all(0 < s <= 65536 for s in body.read_sizes) and body.closed
    if header == str(adapter.MAX_BATCH_BYTES + 1):
        assert body.acquired == 0


@pytest.mark.parametrize("stage", ["headers", "chunk", "parse", "normalize"])
def test_shared_deadline_checked_at_every_stage(stage, monkeypatch):
    clock = Clock()
    expire = lambda: setattr(clock, "now", 300)
    body = Body(good_body(), advance=expire if stage == "chunk" else None)
    rec = response(body)
    def get(*a, **kw):
        if stage == "headers": expire()
        return rec
    if stage == "parse":
        orig = json.loads
        monkeypatch.setattr(adapter.json, "loads", lambda *a, **kw: (r := orig(*a, **kw), expire())[0])
    elif stage == "normalize":
        orig_p = adapter._price
        monkeypatch.setattr(adapter, "_price", lambda v: (expire(), orig_p(v))[1])
    src = AlpacaSIPPriceSource(sip_source=adapter.AlpacaHistoricalSIPSource(get=get), now=lambda: NOW)
    with provider_budget("alpaca", 300, clock=clock, sleep=clock.sleep, limits=()):
        res = resolve(src, ["BRC", "ICE"])
    assert res.bars == {} and all("reason=timeout" in a.validation_error for a in res.attempts) and body.closed
    if stage == "headers":
        assert body.acquired == 0


def test_streaming_bounds_compression_chunked_timeouts_and_zero_byte_reader():
    # Global decompressed bound across pages.
    pad = " " * (adapter.MAX_BATCH_BYTES // 2)
    b1, b2 = Body(json.dumps({"bars": {"BRC": [row()]}, "padding": pad, "next_page_token": "second"}).encode()), Body(json.dumps({"bars": {"ICE": [row()]}, "padding": pad, "next_page_token": None}).encode())
    pages = [response(b1), response(b2)]
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        res = adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: pages.pop(0)).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert all(i.bar is None for i in res.values()) and b1.acquired + b2.acquired <= adapter.MAX_BATCH_BYTES + 65536 and b1.closed and b2.closed

    # Mid-body read timeout retries cleanly inside provider_request (bounded attempts, closes every body, hides secrets).
    calls, to_bodies = [], []
    def _mid_body_timeout(*a, **kw):
        calls.append(kw)
        b = Body(good_body(), advance=lambda: (_ for _ in ()).throw(httpx.ReadTimeout("PRIVATE_SECRET")))
        to_bodies.append(b)
        return response(b)
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        r_to = adapter.AlpacaHistoricalSIPSource(get=_mid_body_timeout).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert len(calls) == 3 and all(i.bar is None and i.reason_code == "timeout" for i in r_to.values())
    assert "PRIVATE_SECRET" not in repr(r_to) and all(b.closed for b in to_bodies)

    # Mid-body read timeout on attempt 1 recovers cleanly on retry attempt 2.
    rec_bodies = [
        Body(good_body(), advance=lambda: (_ for _ in ()).throw(httpx.ReadTimeout("mid-body reset"))),
        Body(good_body()),
    ]
    rec_calls = []
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        r_rec = adapter.AlpacaHistoricalSIPSource(
            get=lambda *a, **kw: (rec_calls.append(kw), response(rec_bodies[len(rec_calls) - 1]))[1]
        ).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert len(rec_calls) == 2 and all(i.bar is not None for i in r_rec.values()) and all(b.closed for b in rec_bodies)

    b_403 = Body(infinite=True)
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        r_403 = adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: response(b_403, status=403)).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert all(i.http_status == 403 for i in r_403.values()) and b_403.acquired == 0 and b_403.closed

    # Valid body, exact byte limit, gzip bomb, chunked transfer, zero-byte reader, empty-chunk deadline.
    b_ok = Body(good_body())
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        r_ok = adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: response(b_ok)).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert set(r_ok) == {"BRC", "ICE"} and all(i.bar and str(i.bar.close) == "2" for i in r_ok.values()) and b_ok.acquired == len(good_body()) and b_ok.closed

    wire = gzip.compress(b" " * (adapter.MAX_BATCH_BYTES + 1))
    b_gz = Body(wire)
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        r_gz = adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: response(b_gz, headers={"Content-Encoding": "gzip", "Content-Length": str(len(wire))})).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW)
    assert all(i.bar is None and i.reason_code == "invalid_response" for i in r_gz.values()) and b_gz.acquired == len(wire) and b_gz.closed

    exact_payload = json.loads(good_body()); exact_payload["padding"] = ""
    exact_payload["padding"] = " " * (adapter.MAX_BATCH_BYTES - len(json.dumps(exact_payload).encode()))
    exact_data = json.dumps(exact_payload).encode()
    assert len(exact_data) == adapter.MAX_BATCH_BYTES
    b_ex = Body(exact_data)
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        assert all(i.bar is not None for i in adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: response(b_ex)).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW).values())
    assert b_ex.acquired == adapter.MAX_BATCH_BYTES and b_ex.closed

    raw = good_body()
    chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + b"".join(f"{len(c):x}\r\n".encode() + c + b"\r\n" for c in (raw[:9], raw[9:47], raw[47:])) + b"0\r\n\r\n"
    stream = io.BytesIO(chunked)
    parsed = http.client.HTTPResponse(type("S", (), {"makefile": lambda self, *a, **kw: stream})(), method="GET")
    parsed.begin()
    r_ch = requests.Response(); r_ch.status_code = 200; r_ch.headers.update(dict(parsed.getheaders()))
    r_ch.raw = HTTPResponse(body=parsed, original_response=parsed, headers=dict(parsed.getheaders()), preload_content=False, request_method="GET")
    with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
        assert all(i.bar is not None for i in adapter.AlpacaHistoricalSIPSource(get=lambda *a, **kw: r_ch).fetch_daily_bars(["BRC", "ICE"], SESSION, now=NOW).values())
    assert stream.closed

    for data in (b"", b"x"):
        b_z = Body(data); rec_z = response(b_z)
        try:
            with provider_budget("alpaca", 300, clock=Clock(), sleep=lambda _: None, limits=()):
                if data:
                    with pytest.raises(SourceFetchError) as ez:
                        read_bounded_response(rec_z, provider="alpaca", max_bytes=0)
                    assert ez.value.reason_code == "invalid_response"
                else:
                    assert read_bounded_response(rec_z, provider="alpaca", max_bytes=0) == b""
        finally:
            rec_z.close()
        assert b_z.closed

    clk_e = Clock()
    class _Empty:
        headers = {}
        def iter_content(self, **kw):
            while clk_e.now < 300:
                clk_e.now += 100; yield b""
    with provider_budget("alpaca", 300, clock=clk_e, sleep=clk_e.sleep, limits=()), pytest.raises(SourceFetchError) as ee:
        read_bounded_response(_Empty(), provider="alpaca", max_bytes=1)
    assert ee.value.reason_code == "timeout" and clk_e.now == 300
