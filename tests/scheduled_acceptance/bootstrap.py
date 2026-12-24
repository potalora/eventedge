"""Installed only in each acceptance venv, including all actual child processes.

The substitutions are external HTTP/SDK responses and one wall-clock source.
The real model budget, transport subprocess, plan authentication/stream parser,
source acquisition, calendar guards, orchestration and financial books remain.
"""
from __future__ import annotations

import datetime as clock_module
import ftplib
import importlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import time
from types import ModuleType

REAL_DATETIME = clock_module.datetime
SYMBOLS = ['SPY', 'IWM', 'BIL', 'SHY', 'TLT', 'VTI', 'VT', 'DBA', 'AAPL', 'MSFT', 'GOOGL', 'AMZN', 'META', 'NVDA', 'TSLA', 'JPM', 'GIS', 'KO', 'MDLZ', 'MOO', 'PEP']


def scenario():
    return json.loads(Path(os.environ['EVENTEDGE_ACCEPTANCE_SCENARIO']).read_text())


def trace(kind, **details):
    row = {'kind': kind, 'pid': os.getpid(), 'ppid': os.getppid(), 'argv': sys.argv, **details}
    # One O_APPEND write, so records from independent real workers cannot mix.
    descriptor = os.open(os.environ['EVENTEDGE_ACCEPTANCE_TRACE'], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, (json.dumps(row, sort_keys=True) + '\n').encode())
    finally:
        os.close(descriptor)


def _forbidden(*args, **kwargs):
    trace('forbidden_network')
    raise AssertionError('scheduled acceptance forbids all network sockets')


def _forbidden_native(*args, **kwargs):
    trace('forbidden_network', boundary='native_curl')
    raise AssertionError('scheduled acceptance forbids native curl network transport')


def _model_text(*, model, system, prompt, effort):
    if 'portfolio manager' in system:
        section = prompt.split('Signals (all ', 1)[1].split('Current positions', 1)[0]
        admitted = [json.loads(line[line.index('{'):]) for line in section.splitlines() if line.startswith('  ') and '{' in line]
        chosen = next(
            (row for row in admitted if row.get('ticker') == 'NVDA' and row.get('strategy') == 'earnings_call' and row.get('direction') == 'long'),
            None,
        )
        value = (
            []
            if chosen is None
            else [
                {
                    'ticker': 'NVDA',
                    'direction': 'long',
                    'position_size_pct': 0.05,
                    'confidence': 0.9,
                    'rationale': 'Constructed quarterly earnings and outlook surprise',
                    'contributing_strategies': ['earnings_call'],
                    'regime_alignment': 'aligned',
                }
            ]
        )
        role = 'committee'
    else:
        value = {
            'direction': 'long',
            'conviction': 0.9,
            'rationale': 'Quarterly earnings exceed forecast with raised guidance',
            'evidence_claim': 'Quarterly earnings exceed forecast with raised guidance',
        }
        role = 'analysis'
    trace('model', role=role, model=model, effort=effort, session=scenario()['session'])
    return json.dumps(value)


def install():
    if 'EVENTEDGE_ACCEPTANCE_SCENARIO' not in os.environ:
        return
    # Install denial before importing anything capable of provider discovery.
    socket.socket.connect = _forbidden
    socket.socket.connect_ex = _forbidden
    socket.create_connection = _forbidden
    socket.getaddrinfo = _forbidden
    try:
        # curl_cffi calls libcurl directly and bypasses Python socket hooks.
        # Deny both native entrypoints before importing Yahoo or other SDKs.
        import curl_cffi

        curl_cffi.Curl.perform = _forbidden_native
        curl_cffi.AsyncCurl.add_handle = _forbidden_native
        _install()
    except BaseException:
        import traceback

        traceback.print_exc()
        # sitecustomize normally swallows errors; acceptance must fail closed.
        os._exit(86)


def _install():
    sys.path.insert(0, os.environ['EVENTEDGE_ACCEPTANCE_WORKTREE'])
    from test_source_reliability_pipeline import TransportFixture
    import pandas as pd
    import httpx
    import yfinance

    # The adapter retains its optional SDK availability probe; acquisition is
    # nevertheless the real raw annual-archive HTTP/parser path below.
    sys.modules['cot_reports'] = ModuleType('cot_reports')
    fixture = TransportFixture()
    current = scenario()
    fixture.session = clock_module.date.fromisoformat(current['session'])
    fixture.now = REAL_DATETIME.fromisoformat(current['now'])

    class DatetimeMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, REAL_DATETIME)

    class FixedDatetime(REAL_DATETIME, metaclass=DatetimeMeta):
        @classmethod
        def now(cls, tz=None):
            instant = REAL_DATETIME.fromisoformat(scenario()['now'])
            return cls.fromtimestamp(instant.timestamp(), tz) if tz else cls.fromtimestamp(instant.timestamp())

        @classmethod
        def utcnow(cls):
            return cls.now(clock_module.timezone.utc).replace(tzinfo=None)

    # All later imports, including __main__ controller/worker imports, see the
    # same wall clock. Calendar functions and guards themselves stay real.
    clock_module.datetime = FixedDatetime
    for module in list(sys.modules.values()):
        if module is not None and getattr(module, '__name__', '').startswith('tradingagents'):
            if getattr(module, 'datetime', None) is REAL_DATETIME:
                module.datetime = FixedDatetime

    def request(session, method, url, **kwargs):
        current = scenario()
        fault = current.get('fault')
        params = kwargs.get('params') or {}
        safe_params = {key: value for key, value in params.items() if key not in {'api_key', 'token', 'key'}}
        trace('http', method=method, url=url, params=safe_params)
        if fault == 'stall_transport':
            trace('stalled_transport', url=url)
            time.sleep(120)
        if fault == 'midday_universe_503' and url.endswith('/v2/assets'):
            return fixture.response({}, 503, headers={'Retry-After': '0'})
        if fault == 'midday_usaspending_503' and 'api.usaspending.gov' in url:
            return fixture.response({}, 503, headers={'Retry-After': '0'})
        if url.endswith('/v2/assets'):
            return fixture.response(
                [{'class': 'us_equity', 'symbol': symbol, 'exchange': 'NASDAQ', 'status': 'active', 'tradable': True} for symbol in SYMBOLS]
            )
        if 'api.stlouisfed.org' in url:
            failed_series = {'fred_optional_payems_503': 'PAYEMS', 'fred_required_hy_503': 'BAMLH0A0HYM2'}.get(fault)
            if params['series_id'] == failed_series:
                return fixture.response({}, 503, headers={'Retry-After': '0'})
            series = fixture.fred(
                params['series_id'],
                observation_start=params['observation_start'],
                observation_end=params['observation_end'],
            )
            observations = [
                {'date': str(day.date()), 'value': str(value), 'realtime_start': '1900-01-01', 'realtime_end': '9999-12-31'}
                for day, value in series.items()
            ]
            return fixture.response(
                {'observations': observations, 'count': len(observations), 'offset': int(params.get('offset', 0)), 'limit': 100000}
            )
        if 'finnhub.io' in url and url.endswith('/calendar/earnings'):
            return fixture.response(
                {
                    'earningsCalendar': [
                        {
                            'symbol': 'NVDA',
                            'date': str(fixture.session),
                            'year': 2026,
                            'quarter': 3,
                            'epsActual': 1.25,
                            'epsEstimate': 1.05,
                            'revenueActual': 46_000_000_000,
                            'revenueEstimate': 44_000_000_000,
                        }
                    ]
                }
            )
        if 'finnhub.io' in url and url.endswith('/company-news'):
            if params.get('symbol') != 'NVDA':
                return fixture.response([])
            return fixture.response(
                [
                    {
                        'id': int(fixture.session.strftime('%Y%m%d')),
                        'headline': 'NVIDIA quarterly results exceed outlook',
                        'summary': 'Revenue and earnings exceeded guidance; management raised its forecast.',
                        'source': 'Reuters',
                        'datetime': int(REAL_DATETIME.combine(fixture.session, clock_module.time(17), clock_module.timezone.utc).timestamp()),
                        'url': 'https://example.test/nvda-results-' + str(fixture.session),
                        'category': 'company',
                    }
                ]
            )
        if 'finnhub.io' in url and url.endswith('/stock/peers'):
            return fixture.response([])
        if 'finnhub.io' in url and url.endswith('/stock/profile2'):
            from tradingagents.strategies.data_sources.enrichment_source import KNOWN_ETF_SYMBOLS

            sym = str(params.get('symbol') or '').strip().upper()
            if not sym or sym in KNOWN_ETF_SYMBOLS:
                return fixture.response({})
            return fixture.response({
                'ticker': sym,
                'name': f'{sym} Corporation',
                'finnhubIndustry': 'Semiconductors' if sym == 'NVDA' else 'Technology',
                'marketCapitalization': 1_000_000.0,
            })
        if 'data.alpaca.markets' in url and '/v1/corporate-actions' in url:
            return fixture.response({
                'corporate_actions': {
                    'cash_dividends': [],
                    'forward_splits': [],
                    'reverse_splits': [],
                },
                'next_page_token': None,
            })
        result = fixture.http(method, url, **kwargs)
        if 'quickstats.nass.usda.gov' in url and params.get('commodity_desc') == 'WHEAT' and int(params['year']) > fixture.session.year:
            # NASS fall winter wheat is labeled with the next harvest year.
            # Spring classes have no such current observations in that year.
            body = result.json()
            body['data'] = [row for row in body['data'] if row['class_desc'] == 'WINTER']
            result = fixture.response(body)
        if 'data.alpaca.markets' in url and '/bars' in url:
            from zoneinfo import ZoneInfo

            et = ZoneInfo('America/New_York')
            body = result.json()
            adj = str(params.get('adjustment') or 'raw').lower()
            groups = body['bars'].values() if isinstance(body['bars'], dict) else [body['bars']]
            for rows in groups:
                for row in rows:
                    row_day = clock_module.date.fromisoformat(str(row['t'])[:10])
                    row['t'] = (
                        REAL_DATETIME.combine(row_day, clock_module.time.min, et)
                        .astimezone(clock_module.timezone.utc)
                        .isoformat()
                        .replace('+00:00', 'Z')
                    )
                    if adj in ('split', 'dividend', 'all'):
                        for fld in ('o', 'h', 'l', 'c'):
                            if fld in row:
                                row[fld] = float(row[fld])
            result = fixture.response(body)
        result.url = url
        return result

    def yahoo(*args, **kwargs):
        url = 'https://query1.finance.yahoo.com/v8/finance/chart'
        trace('sdk', endpoint='yfinance.download', tickers=args[0] if args else kwargs.get('tickers'))
        if scenario().get('fault') == 'stall_transport':
            trace('stalled_transport', url=url)
            time.sleep(120)
        return fixture.yahoo(*args, **kwargs)

    yfinance.download = yahoo

    def earnings_dates(ticker, **kwargs):
        trace('sdk', endpoint='yfinance.Ticker.get_earnings_dates', ticker=ticker.ticker)
        day = REAL_DATETIME.fromisoformat(scenario()['now']) + clock_module.timedelta(days=30)
        return pd.DataFrame({'EPS Estimate': [1.0], 'Reported EPS': [None], 'Surprise(%)': [None]}, index=pd.DatetimeIndex([day]))

    def get_info(ticker, **kwargs):
        trace('sdk', endpoint='yfinance.Ticker.get_info', ticker=ticker.ticker)
        return {
            'symbol': ticker.ticker,
            'sector': 'Technology',
            'industry': 'Semiconductors',
            'marketCap': 1_000_000_000_000,
            'shortName': f'{ticker.ticker} Corporation',
            'longBusinessSummary': 'Constructed external SDK profile',
        }

    yfinance.Ticker.get_earnings_dates = earnings_dates
    yfinance.Ticker.get_info = get_info
    yfinance.Ticker.info = property(get_info)

    def model_response(http_module, request):
        path = request.url.path
        if (
            request.url.host != 'generativelanguage.googleapis.com'
            or not path.startswith('/v1beta/models/')
            or not path.endswith(':generateContent')
        ):
            trace('unexpected_httpx', url=str(request.url))
            raise AssertionError('unconfigured HTTPX endpoint')
        api_key = request.headers.get('x-goog-api-key', '')
        assert isinstance(api_key, str) and api_key.strip(), 'missing x-goog-api-key header'
        assert 'key' not in request.url.params, 'API key must never appear in query string'
        model = path[len('/v1beta/models/'):-len(':generateContent')]
        value = json.loads(request.content)
        gen_cfg = value.get('generationConfig')
        assert isinstance(gen_cfg, dict), 'missing generationConfig'
        assert not ({'temperature', 'topP', 'topK'} & set(gen_cfg)), (
            f'deprecated Gemini 4 sampling params sent: {sorted(gen_cfg)}'
        )
        max_output_tokens = gen_cfg.get('maxOutputTokens')
        assert type(max_output_tokens) is int and max_output_tokens >= 65535, (
            f'maxOutputTokens must be >= 65535, got {max_output_tokens!r}'
        )
        thinking_cfg = gen_cfg.get('thinkingConfig')
        assert isinstance(thinking_cfg, dict), 'missing thinkingConfig'
        assert 'thinkingBudget' not in thinking_cfg, 'deprecated thinkingBudget sent to Gemini 4'
        effort = thinking_cfg.get('thinkingLevel')
        assert effort in {'low', 'medium', 'high', 'xhigh'}, f'invalid thinkingLevel: {effort!r}'
        system_parts = (value.get('systemInstruction') or {}).get('parts') or []
        system = ''.join(part.get('text', '') for part in system_parts if isinstance(part, dict))
        prompt_parts = value['contents'][0]['parts']
        prompt = ''.join(part.get('text', '') for part in prompt_parts if isinstance(part, dict))
        text = _model_text(model=model, system=system, prompt=prompt, effort=effort)
        response = {
            'responseId': 'resp_acceptance',
            'modelVersion': model,
            'candidates': [
                {
                    'finishReason': 'STOP',
                    'content': {
                        'role': 'model',
                        'parts': [
                            {'thought': True, 'text': 'internal acceptance thought'},
                            {'text': text},
                        ],
                    },
                }
            ],
        }
        return http_module.Response(
            200,
            headers={'content-type': 'application/json'},
            content=json.dumps(response).encode(),
            request=request,
        )

    def handle_httpx(transport, req):
        if req.url.host == 'generativelanguage.googleapis.com':
            return model_response(httpx, req)
        raw_url = str(req.url)
        base_url = raw_url.split('?', 1)[0]
        params = {
            k: (vs if len(vs) > 1 else vs[0])
            for k in req.url.params
            if (vs := req.url.params.get_list(k))
        }
        kwargs = {'params': params, 'headers': dict(req.headers), 'stream': True, 'allow_redirects': False}
        if req.content:
            try:
                kwargs['json'] = json.loads(req.content.decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError):
                kwargs['data'] = req.content
        res = request(None, req.method, base_url, **kwargs)
        return httpx.Response(res.status_code, headers=dict(res.headers), content=res.content, request=req)

    httpx.HTTPTransport.handle_request = handle_httpx

    # Offline IBKR short-stock borrow FTP boundary (zero live sockets).
    sample_path = Path(__file__).resolve().parents[1] / 'fixtures/real_payloads/ibkr_shortstock_usa_sample.txt'
    sample_lines = sample_path.read_text(encoding='utf-8').splitlines()

    class _AcceptanceIBKRFTP:
        def __init__(self, *_a, **_kw):
            self._host = ''

        def connect(self, host='', port=21, timeout=None):
            del port, timeout
            assert host == 'ftp2.interactivebrokers.com', f'unexpected FTP host: {host!r}'
            self._host = host
            return '220 offline acceptance IBKR FTP'

        def login(self, user='', passwd=''):
            del passwd
            assert user == 'shortstock', f'unexpected FTP user: {user!r}'
            return '230 logged in'

        def set_pasv(self, val):
            assert val is True

        def retrbinary(self, cmd, callback, blocksize=8192):
            from zoneinfo import ZoneInfo

            assert cmd == 'RETR usa.txt', f'unexpected FTP command: {cmd!r}'
            trace('ftp', host=self._host, command=cmd)
            et_now = REAL_DATETIME.fromisoformat(scenario()['now']).astimezone(ZoneInfo('America/New_York'))
            lines = list(sample_lines)
            if lines and lines[0].startswith('#BOF|'):
                lines[0] = f'#BOF|{et_now:%Y.%m.%d}|{et_now:%H:%M:%S}'
            data = ('\n'.join(lines) + '\n').encode('utf-8')
            for offset in range(0, len(data), max(1, blocksize)):
                callback(data[offset : offset + blocksize])
            return '226 Transfer complete'

        def quit(self):
            return '221 Goodbye'

        def close(self):
            return None

    ftplib.FTP = _AcceptanceIBKRFTP

    trace(
        'bootstrap',
        network_denied=True,
        now=current['now'],
        ancestor_dotenv_present='EVENTEDGE_ACCEPTANCE_ANCESTOR_CANARY' in os.environ,
    )
