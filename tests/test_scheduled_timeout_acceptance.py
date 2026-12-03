"""Real CLI lock contention, abrupt termination, and timeout cleanup acceptance."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import time

import pytest

from scheduled_acceptance.harness import create_harness

pytestmark = pytest.mark.scheduled_acceptance
NOW = '2026-10-14T15:45:00+00:00'


@contextmanager
def _hold_repo_lock(repo: Path):
    lock_path = repo / 'data' / 'eventedge.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield lock_path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def protected(harness):
    paths = [harness.repo / 'data/generations/manifest.json', *harness.state.rglob('*')]
    return {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in paths
        if path.is_file()
    }


def traced_pids(harness):
    return {
        row[key]
        for row in harness.trace()
        for key in ('pid', 'ppid')
        if row.get(key) and row.get(key) != os.getpid()
    }


def owned_alive(harness):
    """Inspect only PIDs retained by this disposable invocation."""
    alive = {}
    for pid in traced_pids(harness):
        result = subprocess.run(['ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True)
        if result.returncode == 0 and str(harness.repo.parent) in result.stdout:
            alive[pid] = result.stdout.strip()
    return alive


def cleanup_owned(harness):
    for pid in owned_alive(harness):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def assert_quiescent(harness, before, *, allow_empty_unified_db=False):
    assert not owned_alive(harness), owned_alive(harness)
    with _hold_repo_lock(harness.repo):
        current = protected(harness)
        if allow_empty_unified_db:
            assert set(current) - set(before) <= {
                str(p) for p in harness.state.rglob('generation.sqlite3*')
            }
            for key, digest in before.items():
                assert current.get(key) == digest
        else:
            assert current == before
    assert not [row for row in harness.trace() if row['kind'] in {'model', 'forbidden_network', 'unexpected_httpx'}]
    assert not list(harness.state.rglob('*.db'))
    if allow_empty_unified_db:
        for table in ('fills', 'order_intents', 'staging_runs', 'committee_decisions'):
            assert not any(rows for rows in harness.book_rows(table).values()), table
    else:
        assert not list(harness.state.rglob('*.sqlite3'))


def assert_subsequent_check_sources(harness, before, *, allow_empty_unified_db=False):
    result = harness.run(NOW, entrypoint='check-sources')
    assert result.returncode == 0, result.stdout + result.stderr
    assert_quiescent(harness, before, allow_empty_unified_db=allow_empty_unified_db)


def test_actual_daily_lock_busy_refuses_before_external_io(tmp_path):
    harness = create_harness(tmp_path)
    before = protected(harness)
    try:
        with _hold_repo_lock(harness.repo):
            result = harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14')
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stdout == ''
        assert 'lock contended' in result.stderr
        assert harness.run_history() == []
        assert not [row for row in harness.trace() if row['kind'] in {'http', 'sdk', 'model', 'forbidden_network'}]
        assert_quiescent(harness, before)
        assert_subsequent_check_sources(harness, before)
    finally:
        cleanup_owned(harness)


def test_abrupt_cli_worker_death_releases_lock_and_leaves_db_quiescent(tmp_path):
    harness = create_harness(tmp_path)
    before = protected(harness)
    harness.scenario_path.write_text(
        '{"now": "2026-10-14T22:00:00+00:00", "session": "2026-10-14", "fault": "stall_transport"}'
    )
    process = subprocess.Popen(
        [str(harness.python), '-m', 'tradingagents.cli', 'run', '--repo-root', str(harness.repo), '--date', '2026-10-14'],
        cwd=harness.repo,
        env=harness.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        stalled = []
        while time.monotonic() < deadline:
            stalled = [row for row in harness.trace() if row['kind'] == 'stalled_transport']
            if stalled or process.poll() is not None:
                break
            time.sleep(0.05)
        assert stalled, harness.trace()
        worker = stalled[-1]['pid']
        assert any('cli.py' in arg for arg in stalled[-1]['argv'])
        os.kill(worker, signal.SIGKILL)
        stdout, stderr = process.communicate(timeout=15)
        assert process.returncode == -signal.SIGKILL, stdout + stderr
        assert_quiescent(harness, before, allow_empty_unified_db=True)
        assert_subsequent_check_sources(harness, before, allow_empty_unified_db=True)
    finally:
        cleanup_owned(harness)
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def test_outer_timeout_reaps_cli_process_and_releases_lock(tmp_path):
    harness = create_harness(tmp_path)
    before = protected(harness)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            harness.run('2026-10-14T22:00:00+00:00', entrypoint='run', date='2026-10-14', fault='stall_transport', timeout=3)
        assert time.monotonic() - started < 15
        stalled = [row for row in harness.trace() if row['kind'] == 'stalled_transport']
        assert stalled, harness.trace()
        assert all(any('cli.py' in arg for arg in row['argv']) for row in stalled)
        assert_quiescent(harness, before, allow_empty_unified_db=True)
        assert_subsequent_check_sources(harness, before, allow_empty_unified_db=True)
    finally:
        cleanup_owned(harness)
