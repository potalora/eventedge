"""Tests for the shared in-process httpx.Client transport."""
from __future__ import annotations

import logging
import math
import threading
import time

import httpx
import pytest

from tradingagents.strategies.data_sources import http_client
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


def test_singleton_client_pooling_and_close_lifecycle():
    http_client.close_http_client()
    try:
        c1 = http_client.get_http_client()
        c2 = http_client.get_http_client()
        assert c1 is c2
        assert not c1.is_closed
        assert c1.follow_redirects is False
        assert c1._trust_env is False

        seen: list[httpx.Client] = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait(5)
            seen.append(http_client.get_http_client())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert all(client is c1 for client in seen)

        http_client.close_http_client()
        assert c1.is_closed
        c3 = http_client.get_http_client()
        assert c3 is not c1
        assert not c3.is_closed
    finally:
        http_client.close_http_client()


def test_build_timeout_supports_scalars_and_connect_read_tuples():
    scalar = http_client.build_timeout(25.0)
    assert scalar.connect == 10.0
    assert scalar.read == 25.0
    assert scalar.write == 10.0
    assert scalar.pool == 10.0

    small = http_client.build_timeout(3)
    assert small.connect == 3.0
    assert small.read == 3.0

    pair = http_client.build_timeout((2.5, 15.0))
    assert pair.connect == 2.5
    assert pair.read == 15.0
    assert pair.write == 15.0
    assert pair.pool == 2.5

    for bad in (0, -1, True, False, math.nan, math.inf, (1.0,), (1.0, 2.0, 3.0), (0.0, 1.0), (1.0, -1.0), "5"):
        with pytest.raises(ValueError):
            http_client.build_timeout(bad)  # type: ignore[arg-type]


def test_trickle_stream_rejected_by_monotonic_deadline(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(http_client.time, "monotonic", lambda: clock[0])
    import tradingagents.strategies.data_sources.request_policy as rp

    monkeypatch.setattr(rp.time, "monotonic", lambda: clock[0])

    class TrickleStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.chunks_yielded = 0

        def __iter__(self):
            self.chunks_yielded += 1
            yield b"a" * 65536
            clock[0] = 106.0  # advances past 5s wall-clock deadline while read timeout is 30s
            self.chunks_yielded += 1
            yield b"b" * 65536
            self.chunks_yielded += 1
            yield b"c" * 65536

    stream = TrickleStream()
    transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=stream, request=req))
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            http_client.stream_bounded_bytes(
                "https://example.test/trickle",
                timeout=30.0,
                deadline=105.0,
                client=client,
            )
    assert exc_info.value.reason_code == "timeout"
    assert stream.chunks_yielded == 2


def test_max_bytes_rejects_declared_content_length_without_reading_body():
    read_attempted = False

    class NeverReadStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal read_attempted
            read_attempted = True
            yield b"x" * 100

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"Content-Length": "1024"},
            stream=NeverReadStream(),
            request=req,
        )
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            http_client.stream_bounded_bytes(
                "https://example.test/large",
                max_bytes=512,
                client=client,
            )
    assert exc_info.value.reason_code == "invalid_response"
    assert read_attempted is False


def test_max_bytes_enforces_streaming_cap_on_chunked_response():
    class ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"a" * 60
            yield b"b" * 60

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, stream=ChunkedStream(), request=req)
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            http_client.stream_bounded_bytes(
                "https://example.test/chunked",
                max_bytes=100,
                client=client,
            )
    assert exc_info.value.reason_code == "invalid_response"


def test_follow_redirects_disabled_on_shared_and_stream_get():
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://redirect.invalid/secret"}, request=request)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        status, headers, body = http_client.stream_bounded_bytes(
            "https://example.test/start",
            client=client,
        )
        assert status == 302
        assert headers["location"] == "https://redirect.invalid/secret"
        assert body == b""
        assert seen_urls == ["https://example.test/start"]

        with pytest.raises(ValueError, match="redirects are disabled"):
            http_client.httpx_request(
                "GET",
                "https://example.test/start",
                allow_redirects=True,
                client=client,
            )


def test_strip_url_query_and_error_redaction():
    raw = "ConnectError for https://api.stlouisfed.org/fred/series?series_id=VIXCLS&api_key=SECRET_KEY_123"
    cleaned = http_client.strip_url_query(raw)
    assert "SECRET_KEY_123" not in cleaned
    assert "api_key" not in cleaned
    assert "?..." in cleaned
    assert len(http_client.strip_url_query("x" * 500)) == 200

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"failed connecting to {request.url}",
            request=request,
        )

    transport = httpx.MockTransport(failing_handler)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SourceFetchError) as exc_info:
            http_client.stream_bounded_bytes(
                "https://api.stlouisfed.org/fred/series",
                params={"series_id": "VIXCLS", "api_key": "SUPER_SECRET_TOKEN"},
                client=client,
            )
    assert exc_info.value.reason_code == "transport_error"
    assert "SUPER_SECRET_TOKEN" not in str(exc_info.value)


def test_httpx_and_httpcore_loggers_set_to_warning():
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
