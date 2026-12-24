"""Release gate: single portable CLI, frozen gemini4-clean profile, and 16 books."""
import json
from pathlib import Path
import subprocess

import pytest

from scheduled_acceptance.harness import ORIGINAL_SHA, create_harness

pytestmark = pytest.mark.scheduled_acceptance

_ACTIVE_STRATEGIES = [
    'earnings_call',
    'supply_chain',
    'govt_contracts',
    'weather_ag',
    'commodity_macro',
]


def assert_complete(harness, session):
    report = harness.report(session)
    assert report['accounting_valid'] and report['staging_complete'], report
    assert report['staging_valid'] is True, report
    assert report['outcome'] == 'clean', report
    assert report['input_coverage_valid'] is True
    assert report['source_health_failures'] == []
    assert report['invariant_violations'] == [], report
    assert report['diagnostics'] == [], report
    assert report['candidate_input_issues'] == [], report

    history = [entry for entry in harness.run_history() if entry.get('date') == session]
    assert history and history[-1]['outcome'] == 'clean', history
    assert history[-1]['input_coverage_valid'] is True
    assert history[-1].get('source_health_failures', []) == []

    snapshots = harness.book_rows('account_snapshots')
    staging = harness.book_rows('staging_runs')
    assert len(snapshots) == len(staging) == 16
    assert all(any(row['session'] == session for row in rows) for rows in snapshots.values())
    assert all(any(row['session'] == session for row in rows) for rows in staging.values())
    assert sum(len(rows) for rows in harness.book_rows('order_intents').values()) > 0
    trace = harness.trace()
    assert not any(row['kind'] in {'forbidden_network', 'unexpected_httpx'} for row in trace)
    assert not any(row['kind'] == 'sdk' and str(row.get('endpoint', '')).startswith('yfinance.') for row in trace)
    expected = {'analysis': 'gemini-4-neon', 'committee': 'gemini-4-neon'}
    for role, model in expected.items():
        matching = [row for row in trace if row['kind'] == 'model' and row['role'] == role]
        assert matching, role
        assert all(row['model'] == model and row['effort'] == 'high' for row in matching)
    effective = harness.effective_config_proof()
    assert effective['blocked_tickers'] == ['GOOGL', 'GOOG']
    assert effective['enabled_strategies'] == _ACTIVE_STRATEGIES
    assert effective['thesis_model'] == 'gemini-4-neon'
    assert effective['portfolio_committee_model'] == 'gemini-4-neon'
    cli_runs = [row for row in trace if row['kind'] == 'bootstrap' and ('run' in row['argv'] or any('cli.py' in arg for arg in row['argv']))]
    assert len({row['pid'] for row in cli_runs}) >= 1
    assert not any(row['kind'] == 'bootstrap' and any('transport_worker.py' in arg for arg in row['argv']) for row in trace)
    assert harness.audit['original_sha256'] == ORIGINAL_SHA
    assert harness.audit['fixture_sha256'] == ORIGINAL_SHA
    assert harness.audit['policy_overrides'] == []
    assert harness.audit['candidate_profile_sha256'] == ORIGINAL_SHA
    return report


def test_retained_compliance_environment_reaches_real_frozen_worker_config(tmp_path):
    harness = create_harness(tmp_path)
    assert (harness.repo / '.env').read_text() == '# Offline acceptance: no ambient dotenv configuration.\n'
    effective = harness.effective_config_proof()
    assert effective['blocked_tickers'] == ['GOOGL', 'GOOG']
    assert effective['enabled_strategies'] == _ACTIVE_STRATEGIES
    assert not [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model', 'forbidden_network', 'unexpected_httpx'}]


def test_cli_dotenv_stops_at_disposable_repository_boundary_and_blocks_non_secret_env(tmp_path):
    harness = create_harness(tmp_path)
    # An ancestor .env must never be discovered, and non-secret keys in repo .env must never leak.
    (harness.repo.parent / '.env').write_text('EVENTEDGE_ACCEPTANCE_ANCESTOR_CANARY=harmless-test-sentinel\n')
    (harness.repo / '.env').write_text('BLOCKED_TICKERS=NVDA\nFMP_API_KEY=dead-fmp-key\n')
    result = harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14')
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ''
    workers = [
        row
        for row in harness.trace()
        if row['kind'] == 'bootstrap' and ('run' in row['argv'] or any('cli.py' in arg for arg in row['argv']))
    ]
    assert workers
    assert all(row['ancestor_dotenv_present'] is False for row in workers)
    assert not [row for row in harness.trace() if row['kind'] in {'forbidden_network', 'unexpected_httpx'}]
    # NVDA must still have been staged despite BLOCKED_TICKERS=NVDA in .env.
    signals = harness.book_rows('signals')
    assert len(signals) == 16 and all(any(row['ticker'] == 'NVDA' for row in rows) for rows in signals.values())


def test_real_cli_multi_session_one_two_three_and_all_sixteen_books(tmp_path):
    harness = create_harness(tmp_path)

    # Session 1 (2026-10-14): stage T+1 entry intents across all 16 books, zero fills yet.
    s1 = harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14')
    assert s1.returncode == 0, s1.stdout + s1.stderr
    assert s1.stdout == ''
    assert_complete(harness, '2026-10-14')
    staged = harness.book_rows('order_intents')
    assert len(staged) == 16 and all(
        any(row['side'] == 'buy' and row['requested_qty'] > 0 and row['eligible_session'] == '2026-10-15' for row in rows)
        for rows in staged.values()
    )
    signals = harness.book_rows('signals')
    links = harness.book_rows('intent_signals')
    for name, rows in staged.items():
        buys = [row for row in rows if row['side'] == 'buy']
        buy_ids = {row['intent_id'] for row in buys}
        signal_ids = {row['signal_id'] for row in links[name] if row['intent_id'] in buy_ids}
        assert signal_ids and all(row['ticker'] == 'NVDA' for row in signals[name] if row['signal_id'] in signal_ids)
        assert buys and all(
            json.loads(row['meta_json']).get('sector')
            and 'candidate_annualized_volatility' in json.loads(row['meta_json'])
            for row in buys
        )
    staging = harness.book_rows('staging_runs')
    assert all(
        any(row['session'] == '2026-10-14' and row['completed_at'] for row in rows)
        for rows in staging.values()
    )
    assert all(not rows for rows in harness.book_rows('fills').values())

    # Session 2 (2026-10-15): fill Session 1's NVDA entry intents at T+1 open across all 16 books.
    s2 = harness.run('2026-10-15T22:00:00+00:00', entrypoint='run', date='2026-10-15')
    assert s2.returncode == 0, s2.stdout + s2.stderr
    assert s2.stdout == ''
    assert_complete(harness, '2026-10-15')
    fills = harness.book_rows('fills')
    assert len(fills) == 16 and all(
        any(row['side'] == 'buy' and row['session'] == '2026-10-15' and row['quantity'] > 0 for row in rows)
        for rows in fills.values()
    )
    for name, rows in fills.items():
        assert {row['intent_id'] for row in rows if row['session'] == '2026-10-15'} == {
            row['intent_id'] for row in staged[name] if row['side'] == 'buy'
        }

    # Session 3 (2026-10-16): carry open positions across a third session with clean accounting & staging.
    s3 = harness.run('2026-10-16T22:00:00+00:00', entrypoint='run', date='2026-10-16')
    assert s3.returncode == 0, s3.stdout + s3.stderr
    assert s3.stdout == ''
    assert_complete(harness, '2026-10-16')
    assert len(harness.run_history()) == 3

    status = harness.run('2026-10-16T22:05:00+00:00', entrypoint='status')
    assert status.returncode == 0, status.stderr
    status_payload = json.loads(status.stdout)['generations'][0]
    assert status_payload['total_sessions'] == 3
    assert status_payload['consecutive_valid_sessions'] == 3
    assert status_payload['latest_session'] == '2026-10-16'

    # Idempotent replay of an already-complete session emits ZERO stdout, ZERO extra history, ZERO IO.
    before_books = {
        table: harness.book_rows(table)
        for table in ('fills', 'cash_events', 'account_snapshots', 'staging_runs', 'order_intents', 'committee_decisions')
    }
    before_io = [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model'}]
    repeat = harness.run('2026-10-16T22:05:00+00:00', entrypoint='run', date='2026-10-16')
    assert repeat.returncode == 0, repeat.stdout + repeat.stderr
    assert repeat.stdout == ''
    assert len(harness.run_history()) == 3
    assert {table: harness.book_rows(table) for table in before_books} == before_books
    assert [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model'}] == before_io


def test_same_day_check_sources_then_complete_evening_run(tmp_path):
    harness = create_harness(tmp_path)
    screen = harness.run('2026-10-14T15:45:00+00:00', entrypoint='check-sources', date='2026-10-14')
    assert screen.returncode == 0, screen.stdout + screen.stderr
    assert json.loads(screen.stdout)['ok'] is True
    assert not (harness.state / 'generation.sqlite3').exists()
    assert not any(row['kind'] == 'model' for row in harness.trace())
    evening = harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14')
    assert evening.returncode == 0, evening.stdout + evening.stderr
    assert evening.stdout == ''
    assert_complete(harness, '2026-10-14')


def test_every_child_denies_python_and_native_curl_network_boundaries(tmp_path):
    harness = create_harness(tmp_path)
    harness.scenario_path.write_text(json.dumps({'now': '2026-10-14T22:00:00+00:00', 'session': '2026-10-14', 'fault': None}))
    code = '''import asyncio,os,socket,tempfile
from pathlib import Path
assert Path(tempfile.gettempdir()) == Path(os.environ['EVENTEDGE_ACCEPTANCE_BASE'])/'tmp'
from curl_cffi import Curl,AsyncCurl,CurlOpt
def denied(call):
    try:
        call()
    except AssertionError as error:
        assert 'scheduled acceptance forbids' in str(error)
    else:
        raise AssertionError('network boundary was not blocked')
denied(lambda:socket.create_connection(('127.0.0.1',9)))
curl=Curl()
curl.setopt(CurlOpt.URL,b'http://127.0.0.1:9')
denied(curl.perform)
async def check_async():
    transport=AsyncCurl()
    try:
        denied(lambda:transport.add_handle(curl))
    finally:
        await transport.close()
asyncio.run(check_async())
curl.close()
print('all outbound boundaries denied before network IO')
'''
    result = subprocess.run([str(harness.python), '-c', code], env=harness.env, cwd=harness.repo, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    denied = [row for row in harness.trace() if row['kind'] == 'forbidden_network']
    assert len(denied) == 3 and sum(row.get('boundary') == 'native_curl' for row in denied) == 2
    assert not [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model'}]


def test_gemini4_clean_profile_audit_and_effective_config_roundtrip(tmp_path):
    harness = create_harness(tmp_path)
    original = json.loads((Path(__file__).parents[1] / 'config/profiles/gemini4-clean.json').read_text())
    frozen = json.loads(harness.profile.read_text())
    assert frozen['enabled_strategies'] == _ACTIVE_STRATEGIES
    assert original['thesis_model'] == frozen['thesis_model'] == 'gemini-4-neon'
    assert original['bounded_model'] == frozen['bounded_model'] == 'gemini-4-hydrogen'
    assert 'llm_billing_mode' not in frozen and 'chatgpt_plan_auth_path' not in frozen
    assert harness.audit['original_sha256'] == ORIGINAL_SHA
    assert harness.audit['fixture_sha256'] == ORIGINAL_SHA
    assert harness.audit['profile_variant'] == 'gemini4_clean'
    assert harness.audit['policy_overrides'] == []
    assert harness.audit['substitutions'] == []
    effective = harness.effective_config_proof()
    assert effective['blocked_tickers'] == ['GOOGL', 'GOOG']
    assert effective['enabled_strategies'] == _ACTIVE_STRATEGIES
    assert not [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model', 'forbidden_network', 'unexpected_httpx'}]


def test_cli_run_fails_closed_without_gemini_credentials(tmp_path):
    harness = create_harness(tmp_path)
    harness.env.pop('GEMINI_API_KEY', None)
    harness.env.pop('GOOGLE_API_KEY', None)
    result = harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14')
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == ''
    assert 'GEMINI_API_KEY' in result.stderr
    assert not (harness.state / 'generation.sqlite3').exists()
    assert not [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model'}]
