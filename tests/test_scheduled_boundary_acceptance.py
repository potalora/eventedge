"""Scheduled boundary acceptance through real CLI entrypoints."""
import hashlib
import json
from pathlib import Path

import pytest

from scheduled_acceptance.harness import create_harness


pytestmark = pytest.mark.scheduled_acceptance


def retained_state(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in Path(root).rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("instant", [
    "2026-10-14T15:45:00+00:00",  # 11:45 EDT, regular session.
    "2026-11-02T16:45:00+00:00",  # 11:45 EST after the DST transition.
    "2026-11-27T17:59:59+00:00",  # One second before the 13:00 early close.
])
def test_check_sources_uses_real_profile_without_decision_or_state_authority(tmp_path, instant):
    harness = create_harness(tmp_path)
    before = retained_state(harness.state)
    result = harness.run(instant, entrypoint="check-sources")
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert retained_state(harness.state) == before
    assert not [row for row in harness.trace() if row["kind"] in {"model", "forbidden_network"}]


@pytest.mark.parametrize("instant", [
    "2026-10-30T19:59:59+00:00",  # 15:59:59 EDT (1s before 16:00 EDT close).
    "2026-11-02T20:59:59+00:00",  # 15:59:59 EST (1s before 16:00 EST close).
    "2026-11-27T17:59:59+00:00",  # 12:59:59 EST (1s before 13:00 EST early close).
    "2026-11-26T23:00:00+00:00",  # Thanksgiving: weekday but not an XNYS session.
])
def test_cli_run_does_not_launch_outside_session_close_or_on_holiday(tmp_path, instant):
    harness = create_harness(tmp_path)
    before = retained_state(harness.state)
    result = harness.run(instant, entrypoint="run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""
    assert harness.run_history() == []
    assert retained_state(harness.state) == before
    assert not [row for row in harness.trace() if row["kind"] in {"http", "sdk", "model", "forbidden_network"}]


@pytest.mark.parametrize("instant", [
    "2026-11-02T23:00:00+00:00",  # 18:00 EST after the DST transition.
    "2026-11-27T23:00:00+00:00",  # 18:00 EST after the 13:00 early close.
])
def test_cli_dispatches_at_eighteen_local_after_dst_and_early_close(tmp_path, instant):
    from test_scheduled_timeout_acceptance import protected, assert_quiescent, cleanup_owned

    harness = create_harness(tmp_path, created_at=instant[:10] + "T00:00:00+00:00")
    before = protected(harness)
    try:
        # Dispatch real CLI, then stall at external transport and interrupt cleanly.
        with pytest.raises(Exception):
            harness.run(instant, entrypoint="run", fault="stall_transport", timeout=3)
        stalled = [row for row in harness.trace() if row["kind"] == "stalled_transport"]
        assert stalled
        assert all(any("cli.py" in arg for arg in row["argv"]) for row in stalled)
        assert_quiescent(harness, before, allow_empty_unified_db=True)
    finally:
        cleanup_owned(harness)


def test_weekend_cli_run_skips_without_constructing_a_historical_sample(tmp_path):
    harness = create_harness(tmp_path)
    before = retained_state(harness.state)
    result = harness.run("2026-10-17T15:45:00+00:00", entrypoint="run")
    assert result.returncode == 0
    assert result.stdout == ""
    assert harness.run_history() == []
    assert retained_state(harness.state) == before
    assert not [row for row in harness.trace() if row["kind"] in {"http", "sdk", "model", "forbidden_network"}]


def test_midday_cli_run_skips_prior_day_without_explicit_date(tmp_path):
    harness = create_harness(tmp_path)
    before = retained_state(harness.state)
    result = harness.run("2026-10-15T14:00:00+00:00", entrypoint="run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""
    assert harness.run_history() == []
    assert retained_state(harness.state) == before
    assert not [row for row in harness.trace() if row["kind"] in {"http", "sdk", "model", "forbidden_network"}]
