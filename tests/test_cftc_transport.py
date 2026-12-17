"""CFTC Open Data API status/retry/deadline acceptance with only the HTTP boundary replaced."""
import json
import socket
import sys
from types import SimpleNamespace

import httpx
import pytest

from tradingagents.strategies.data_sources import http_client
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


def socrata_payload(rows=None) -> bytes:
    if rows is None:
        rows = [
            {
                'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.',
                'report_date_as_yyyy_mm_dd': '2026-10-06T00:00:00.000',
                'm_money_positions_long_all': '100',
                'm_money_positions_short_all': '40',
            }
        ]
    return json.dumps(rows).encode('utf-8')


def response(status=200, body=None, retry_after=''):
    return (
        status,
        {'Retry-After': retry_after} if retry_after else {},
        b'' if status >= 400 else (socrata_payload() if body is None else body),
    )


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

    def send(method, url, *, timeout=30.0, **kwargs):
        calls.append((url, timeout, kwargs.get('params'), 'cftc'))
        item = next(replies)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item()
        status, headers, body = item
        return httpx.Response(status, headers=headers, content=body)

    monkeypatch.setattr(http_client, 'httpx_request', send)
    return calls


def fetch(source=None, *, lookback_weeks=4, as_of='2026-10-12'):
    return (source or cftc_source.CFTCSource())._fetch_raw_report(
        lookback_weeks=lookback_weeks, as_of=as_of)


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
    assert frame.iloc[0]['Report_Date_as_YYYY-MM-DD'] == '2026-10-06'
    assert len(calls) == 2 and all(0 < timeout <= 10 for _, timeout, _, _ in calls)
    assert all(url == 'https://publicreporting.cftc.gov/resource/72hh-3qpy.json' for url, _, _, _ in calls)
    params = calls[0][2]
    assert '$select' in params and '$where' in params and '$order' in params and '$limit' in params
    for code in cftc_source.COMMODITY_CODES.values():
        assert code in params['$where']
    assert clock.waits == ([2] if isinstance(failure, tuple) and failure[0] == 429 else [.5])
    assert diagnostics[-1]['attempts'] == 2 and diagnostics[-1]['recovered']
    assert not list(tmp_path.iterdir())


def test_cross_year_window_uses_single_open_data_request(monkeypatch):
    monkeypatch.setattr(cftc_source, 'current_session_date', lambda: '2026-01-05')
    monkeypatch.setattr(cftc_source, 'acquisition_time', lambda: '2026-01-05T22:00:00+00:00')
    payload = socrata_payload([
        {
            'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.',
            'report_date_as_yyyy_mm_dd': '2025-12-30T00:00:00.000',
            'm_money_positions_long_all': '120',
            'm_money_positions_short_all': '45',
        }
    ])
    calls = install_transport(monkeypatch, [response(body=payload)])
    frame = fetch(lookback_weeks=52, as_of='2026-01-05')
    assert len(calls) == 1
    assert '2024-12-23' in calls[0][2]['$where'] and '2026-01-05' in calls[0][2]['$where']
    assert frame.iloc[0]['Report_Date_as_YYYY-MM-DD'] == '2025-12-30'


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
        b'not json',
        b'{}',
        b'[]',
        b'["not-an-object"]',
        socrata_payload([{'wrong': 'schema'}]),
        b'[{"market_and_exchange_names":"GOLD - COMMODITY EXCHANGE INC.","report_date_as_yyyy_mm_dd":"2026-10-06","m_money_positions_long_all":NaN,"m_money_positions_short_all":0}]',
        socrata_payload([{'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': True, 'm_money_positions_short_all': '10'}]),
        socrata_payload([{'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06T12:34:56.000', 'm_money_positions_long_all': '10', 'm_money_positions_short_all': '5'}]),
        socrata_payload([{'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-02-30', 'm_money_positions_long_all': '10', 'm_money_positions_short_all': '5'}]),
        socrata_payload([{'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '-1', 'm_money_positions_short_all': '5'}]),
        socrata_payload([
            {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '100', 'm_money_positions_short_all': '40'},
            {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '101', 'm_money_positions_short_all': '40'},
        ]),
    ],
    ids=[
        'not_json', 'not_list', 'empty_list', 'not_object', 'wrong_schema',
        'nan_constant', 'bool_position', 'nonzero_time', 'invalid_calendar_date',
        'negative_position', 'conflicting_duplicate',
    ],
)
def test_malformed_payload_is_nonretryable_and_never_cached(monkeypatch, body):
    source = cftc_source.CFTCSource()
    calls = install_transport(monkeypatch, [response(body=body), response()])
    with pytest.raises(SourceFetchError) as exc:
        fetch(source)
    assert exc.value.reason_code == 'invalid_response' and len(calls) == 1
    assert len(fetch(source)) == 1 and len(calls) == 2


def test_truncated_response_at_row_limit_fails_closed(monkeypatch):
    monkeypatch.setattr(cftc_source, 'MAX_ROWS', 2)
    rows = [
        {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-09-29', 'm_money_positions_long_all': '90', 'm_money_positions_short_all': '30'},
        {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '100', 'm_money_positions_short_all': '40'},
    ]
    install_transport(monkeypatch, [response(body=socrata_payload(rows))])
    with pytest.raises(SourceFetchError) as exc:
        fetch()
    assert exc.value.reason_code == 'invalid_response'


def test_exact_duplicate_rows_with_numeric_string_equivalence_deduplicate(monkeypatch):
    rows = [
        {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06T00:00:00.000', 'm_money_positions_long_all': '100', 'm_money_positions_short_all': '40'},
        {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': 100, 'm_money_positions_short_all': 40.0},
    ]
    install_transport(monkeypatch, [response(body=socrata_payload(rows))])
    frame = fetch()
    assert len(frame) == 1
    assert frame.iloc[0]['M_Money_Positions_Long_All'] == 100


def test_mixed_valid_and_invalid_rows_preserve_valid_partial_report(monkeypatch):
    rows = [
        {'market_and_exchange_names': 'GOLD - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '100', 'm_money_positions_short_all': '40'},
        {'market_and_exchange_names': 'SILVER - COMMODITY EXCHANGE INC.', 'report_date_as_yyyy_mm_dd': '2026-10-06', 'm_money_positions_long_all': '-5', 'm_money_positions_short_all': '10'},
    ]
    install_transport(monkeypatch, [response(body=socrata_payload(rows))])
    with pytest.raises(SourceFetchError) as exc:
        fetch()
    assert exc.value.reason_code == 'invalid_response'
    partial = exc.value.partial_data['raw_report']
    assert len(partial) == 1 and partial.iloc[0]['Market_and_Exchange_Names'] == 'GOLD - COMMODITY EXCHANGE INC.'


def test_unsupported_report_type_raises_value_error():
    with pytest.raises(ValueError, match='Unknown report type'):
        cftc_source.CFTCSource()._fetch_raw_report('legacy_futures', lookback_weeks=4, as_of='2026-10-12')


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


def test_cftc_stream_preserves_bytes_and_ignores_error_bodies(monkeypatch):
    class RawStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes, fail_on_read: bool = False) -> None:
            self.payload = payload
            self.fail_on_read = fail_on_read

        def __iter__(self):
            if self.fail_on_read:
                pytest.fail('HTTP error body should not be read')
            yield self.payload

    mode = {'status': 200, 'headers': {}, 'fail': False, 'payload': socrata_payload()}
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
        frame = fetch()
        assert frame.iloc[0]['M_Money_Positions_Long_All'] == 100

        mode.update(status=403, headers={'Retry-After': '2'}, fail=True)
        with pytest.raises(SourceFetchError) as exc:
            fetch()
        assert exc.value.reason_code == 'http_error' and exc.value.http_status == 403


def test_cftc_stream_rejects_oversized_body(monkeypatch):
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=b'x' * (cftc_source.MAX_RESPONSE_BYTES + 1), request=req)
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        monkeypatch.setattr(http_client, 'get_http_client', lambda: client)
        with pytest.raises(SourceFetchError) as exc:
            fetch()
    assert exc.value.reason_code == 'invalid_response'
