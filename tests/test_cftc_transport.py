"""CFTC status/retry/deadline acceptance with only the HTTP boundary replaced."""
import io
import socket
import sys
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from tradingagents.strategies import http_client
from tradingagents.strategies.data_sources import cftc_source, request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


class Clock:
    def __init__(self):
        self.now, self.waits = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay


def archive(member='f_year.txt', content=None):
    if content is None:
        content = ('Market_and_Exchange_Names,Report_Date_as_YYYY-MM-DD,'
                   'M_Money_Positions_Long_All,M_Money_Positions_Short_All\n'
                   'GOLD - COMMODITY EXCHANGE INC.,2026-10-06,100,40\n')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr(member, content)
    return output.getvalue()


def response(status=200, body=None, retry_after=''):
    return (
        status,
        {'Retry-After': retry_after} if retry_after else {},
        b'' if status >= 400 else (archive() if body is None else body),
    )


def corrupt_archive():
    body = bytearray(archive())
    # ZIP local header is 30 bytes, followed by the ten-byte member name.
    # BFINAL=1/BTYPE=3 is an invalid deflate block, with an intact ZIP directory.
    body[40] = 7
    return bytes(body)


@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('CFTC transport regression attempted live network')

    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setitem(sys.modules, 'cot_reports', SimpleNamespace(cot_year=forbidden))
    monkeypatch.setattr(cftc_source, 'current_session_date', lambda: '2026-10-12')
    monkeypatch.setattr(cftc_source, 'acquisition_time', lambda: '2026-10-12T22:00:00+00:00')


def install_transport(monkeypatch, replies):
    replies, calls = iter(replies), []

    def send(url, *, timeout=30.0, max_bytes=16 * 1024 * 1024, provider=None, **_kwargs):
        calls.append((url, timeout, max_bytes, provider))
        item = next(replies)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    monkeypatch.setattr(http_client, 'stream_bounded_bytes', send)
    return calls


def fetch(source=None):
    return (source or cftc_source.CFTCSource())._fetch_raw_report(
        lookback_weeks=4, as_of='2026-10-12')


@pytest.mark.parametrize(
    'failure',
    [
        response(429, retry_after='2'),
        response(503),
        SourceFetchError('read timeout', reason_code='timeout'),
        SourceFetchError('disconnect', reason_code='transport_error'),
        TimeoutError('transport_deadline_exhausted'),
    ],
    ids=['429', '503', 'read_timeout', 'disconnect', 'hard_deadline'],
)
def test_transient_cftc_recovers_within_original_budget(monkeypatch, tmp_path, failure):
    monkeypatch.chdir(tmp_path)
    clock, diagnostics = Clock(), []
    calls = install_transport(monkeypatch, [failure, response()])
    with request_policy.provider_budget(
        'cftc', 10, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=(), diagnostics=diagnostics
    ):
        frame = fetch()
    assert frame.iloc[0]['M_Money_Positions_Long_All'] == 100
    assert len(calls) == 2 and all(0 < timeout <= 10 for _, timeout, _, _ in calls)
    assert all(url == 'https://cftc.gov/files/dea/history/fut_disagg_txt_2026.zip' for url, _, _, _ in calls)
    assert clock.waits == ([2] if isinstance(failure, tuple) and failure[0] == 429 else [.5])
    assert diagnostics[-1]['attempts'] == 2 and diagnostics[-1]['recovered']
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    'error,reason',
    [
        (SourceFetchError('timeout', reason_code='timeout'), 'timeout'),
        (SourceFetchError('transport', reason_code='transport_error'), 'transport_error'),
        (response(503), 'http_error'),
    ],
)
def test_transient_cftc_exhausts_three_attempts_without_sticky_failure(monkeypatch, error, reason):
    clock, source = Clock(), cftc_source.CFTCSource()
    calls = install_transport(monkeypatch, [error, error, error, response()])
    with request_policy.provider_budget('cftc', 10, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            fetch(source)
    assert exc.value.reason_code == reason and exc.value.attempts == 3
    assert len(calls) == 3 and clock.waits == [.5, 1.0]
    assert fetch(source).iloc[0]['M_Money_Positions_Short_All'] == 40
    assert len(calls) == 4


def test_permanent_403_is_once_and_later_normal_attempt_can_recover(monkeypatch):
    calls = install_transport(monkeypatch, [response(403, b'forbidden'), response()])
    source = cftc_source.CFTCSource()
    with pytest.raises(SourceFetchError) as exc:
        fetch(source)
    assert exc.value.reason_code == 'http_error' and exc.value.http_status == 403
    assert exc.value.attempts == 1 and len(calls) == 1
    assert len(fetch(source)) == 1 and len(calls) == 2


@pytest.mark.parametrize(
    'body',
    [
        b'not a zip',
        archive('../f_year.txt'),
        archive(content='wrong,schema\n1,2\n'),
        corrupt_archive(),
    ],
    ids=['not_zip', 'wrong_member', 'wrong_schema', 'corrupt_deflate'],
)
def test_malformed_archive_is_nonretryable_and_never_cached(monkeypatch, body):
    source = cftc_source.CFTCSource()
    calls = install_transport(monkeypatch, [response(body=body), response()])
    with pytest.raises(SourceFetchError) as exc:
        fetch(source)
    assert exc.value.reason_code == 'invalid_response' and len(calls) == 1
    assert len(fetch(source)) == 1 and len(calls) == 2


def test_cftc_deadline_prevents_follow_on_retry(monkeypatch):
    clock = Clock()

    def late_timeout():
        clock.now = 2
        raise SourceFetchError('timeout', reason_code='timeout')

    calls = install_transport(monkeypatch, [late_timeout])
    with request_policy.provider_budget('cftc', 2, clock=clock, sleep=clock.sleep, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            fetch()
    assert exc.value.reason_code == 'timeout' and len(calls) == 1
    assert calls[0][1] <= 2


def test_archive_get_preserves_bytes_and_ignores_error_bodies(monkeypatch):
    class RawStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes, fail_on_read: bool = False) -> None:
            self.payload = payload
            self.fail_on_read = fail_on_read

        def __iter__(self):
            if self.fail_on_read:
                pytest.fail('HTTP error body should not be read')
            yield self.payload

    mode = {'status': 200, 'headers': {}, 'fail': False, 'payload': b'\x00\xffPK\x03\x04'}
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            mode['status'],
            headers=mode['headers'],
            stream=RawStream(mode['payload'], mode['fail']),
            request=req,
        )
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        monkeypatch.setattr(http_client, 'get_http_client', lambda: client)
        ok = cftc_source._archive_get('https://cftc.gov/fixture', timeout=1)
        assert ok.status_code == 200 and ok.content == b'\x00\xffPK\x03\x04'

        mode.update(status=403, headers={'Retry-After': '2'}, fail=True)
        err = cftc_source._archive_get('https://cftc.gov/fixture', timeout=1)
        assert err.status_code == 403 and err.headers['Retry-After'] == '2' and err.content == b''


def test_archive_get_rejects_oversized_body(monkeypatch):
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=b'x' * (cftc_source.MAX_ARCHIVE_BYTES + 1), request=req)
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        monkeypatch.setattr(http_client, 'get_http_client', lambda: client)
        with pytest.raises(SourceFetchError) as exc:
            cftc_source._archive_get('https://cftc.gov/fixture', timeout=1)
    assert exc.value.reason_code == 'invalid_response'
