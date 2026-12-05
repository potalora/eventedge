"""Tests for GenerationManager manifest lifecycle and circuit breaker."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess

import pytest

from tradingagents.strategies.orchestration._io import CANONICAL_COHORTS
from tradingagents.strategies.orchestration.generation_manager import (
    CircuitBreakerError,
    GenerationManager,
    GenerationManifestError,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB


def _seed_db_session(
    state_dir: str | Path,
    session: str,
    *,
    cohorts: tuple[str, ...] = CANONICAL_COHORTS,
    include_staging: bool = True,
    include_snapshots: bool = True,
    valid: int = 1,
    snapshot_valid: int = 1,
) -> None:
    db = GenerationDB(Path(state_dir) / GENERATION_DB_FILENAME)
    with db.connect() as conn:
        for cid in cohorts:
            conn.execute(
                """INSERT INTO session_runs
                   (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at)
                   VALUES (?, ?, ?, ?, '', ?, ?)""",
                (f"sr-{cid}-{session}", cid, session, valid, f"{session}T23:00:00+00:00", f"{session}T23:01:00+00:00"),
            )
            if include_staging:
                conn.execute(
                    """INSERT INTO staging_runs
                       (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest)
                       VALUES (?, ?, ?, 'ep1', 'pol1', ?, 'dig')""",
                    (f"st-{cid}-{session}", cid, session, f"{session}T23:01:00+00:00"),
                )
            if include_snapshots:
                conn.execute(
                    """INSERT INTO account_snapshots
                       (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash,
                        long_market_value, short_liability, gross_exposure, net_exposure,
                        margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                        slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost,
                        dividend_cash, net_equity, high_water_mark, valid, invalid_reason)
                       VALUES (?, ?, 'ep1', ?, ?, '5000', '0', '0', '0', '0',
                               '0', '5000', '0', '0', '5000',
                               '0', '0', '0', '0', '0',
                               '0', '5000', '5000', ?, '')""",
                    (f"sn-{cid}-{session}", cid, session, f"{session}T23:01:00+00:00", snapshot_valid),
                )
        conn.commit()


REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture
def git_repo(tmp_path):
    """Create a minimal git repo with one commit."""
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@test.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@test.com",
    }
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, env=env)
    (tmp_path / "hello.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    return tmp_path


@pytest.fixture
def manager(git_repo):
    """GenerationManager rooted in the temp git repo."""
    return GenerationManager(
        repo_root=str(git_repo),
        generations_dir="data/generations",
    )


def _head_sha(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _head_branch(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class TestGenerationStart:
    def test_start_initializes_state_sqlite_without_worktree(self, git_repo, manager):
        info = manager.start_generation("first gen", config_file=GEMINI4_PROFILE)

        assert Path(info.state_dir).is_dir()
        assert (Path(info.state_dir) / GENERATION_DB_FILENAME).is_file()
        assert info.config_file is not None and Path(info.config_file).is_file()
        assert info.config_sha256 is not None

        manifest_path = git_repo / "data" / "generations" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert len(manifest["generations"]) == 1
        assert manifest["generations"][0]["gen_id"] == "gen_001"
        assert manifest["generations"][0]["git_commit"] == _head_sha(git_repo)

    def test_start_increments_gen_id_and_captures_branch(self, git_repo, manager):
        g1 = manager.start_generation("first")
        g2 = manager.start_generation("second")

        assert g1.gen_id == "gen_001"
        assert g2.gen_id == "gen_002"
        assert g1.git_commit == _head_sha(git_repo)
        assert g1.git_branch == _head_branch(git_repo)

    def test_start_rejects_empty_description_preexisting_state_and_symlinks(self, git_repo, manager):
        with pytest.raises(GenerationManifestError, match="empty"):
            manager.start_generation("   ")

        preexisting = git_repo / "data" / "generations" / "gen_001"
        preexisting.mkdir(parents=True)
        (preexisting / "sentinel.txt").write_text("keep", encoding="utf-8")
        with pytest.raises(GenerationManifestError, match="already exists"):
            manager.start_generation("conflict")
        assert (preexisting / "sentinel.txt").read_text(encoding="utf-8") == "keep"
        assert manager.list_generations() == []

        import shutil

        target = git_repo / "foreign"
        target.mkdir()
        shutil.rmtree(preexisting)
        (git_repo / "data" / "generations" / "gen_001").symlink_to(target, target_is_directory=True)
        with pytest.raises(GenerationManifestError, match="already exists|symlink"):
            manager.start_generation("symlinked")

    def test_start_manifest_write_failure_preserves_prior_manifest(self, git_repo, manager, monkeypatch):
        manager.start_generation("first")
        before = manager.manifest_path.read_bytes()
        original_replace = os.replace

        def fail_manifest(src, dst, *args, **kwargs):
            if Path(dst).name == "manifest.json":
                raise OSError(errno.ENOSPC, "disk full")
            return original_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", fail_manifest)
        with pytest.raises(OSError, match="disk full"):
            manager.start_generation("second")
        assert manager.manifest_path.read_bytes() == before
        assert [g.gen_id for g in manager.list_generations()] == ["gen_001"]


class TestGenerationLifecycle:
    def test_retire_preserves_sqlite(self, git_repo, manager):
        info = manager.start_generation("to retire")
        db_path = Path(info.state_dir) / GENERATION_DB_FILENAME
        db_bytes = db_path.read_bytes()

        retired = manager.retire_generation(info.gen_id, reason="superseded")
        assert retired.status == "retired"
        assert retired.retired_reason == "superseded"
        assert db_path.read_bytes() == db_bytes


class TestCircuitBreakerAndHistory:
    def test_two_gen_single_session_circuit_breaker(self, manager):
        g1 = manager.start_generation("g1")
        g2 = manager.start_generation("g2")
        manager.record_run_history(g1.gen_id, {"date": "2026-10-14", "outcome": "clean", "success": True})
        manager.record_run_history(g2.gen_id, {"date": "2026-10-15", "outcome": "degraded", "success": False})

        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and reason is not None
        with pytest.raises(CircuitBreakerError, match="circuit breaker"):
            manager.start_generation("g3 blocked")

        g3 = manager.start_generation("g3 forced", force_circuit_breaker=True)
        assert g3.gen_id == "gen_003"

        manager.record_run_history(g3.gen_id, {"date": "2026-10-16", "outcome": "clean", "success": True})
        manager.record_run_history(g3.gen_id, {"date": "2026-10-19", "outcome": "clean", "success": True})
        assert manager.check_two_gen_circuit_breaker() == (False, None)
        g4 = manager.start_generation("g4")
        assert g4.gen_id == "gen_004"

    def test_record_run_history_is_bounded(self, manager):
        info = manager.start_generation("bounded")
        for idx in range(5):
            manager.record_run_history(info.gen_id, {"date": f"2026-10-{10 + idx:02d}", "outcome": "clean"}, max_entries=3)
        loaded = manager.get_generation(info.gen_id)
        assert loaded is not None
        assert [row["date"] for row in loaded.run_history] == ["2026-10-12", "2026-10-13", "2026-10-14"]

    def test_failed_run_history_overrides_legacy_valid_session_runs(self, manager):
        """Regression for gen_007: legacy session_runs.valid=1 rows with outcome='failed' must not bypass breaker."""
        g1 = manager.start_generation("g1", config_file=GEMINI4_PROFILE)
        g2 = manager.start_generation("g2", config_file=GEMINI4_PROFILE)
        _seed_db_session(g1.state_dir, "2026-11-27")
        manager.record_run_history(g1.gen_id, {"date": "2026-11-27", "outcome": "degraded", "success": False, "execution_valid": True})

        _seed_db_session(g2.state_dir, "2026-11-30")
        _seed_db_session(g2.state_dir, "2026-12-01")  # even if all 3 tables have rows
        manager.record_run_history(g2.gen_id, {"date": "2026-11-30", "outcome": "clean", "success": True, "execution_valid": True})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed", "success": False, "execution_valid": None})

        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and reason is not None
        assert "gen_001=1, gen_002=1" in reason

    def test_incomplete_db_session_without_history_is_not_counted(self, manager):
        """Crashed session with session_runs.valid=1 but missing staging_runs/account_snapshots does not count."""
        g1 = manager.start_generation("g1", config_file=GEMINI4_PROFILE)
        g2 = manager.start_generation("g2", config_file=GEMINI4_PROFILE)
        _seed_db_session(g1.state_dir, "2026-11-27")
        _seed_db_session(g2.state_dir, "2026-11-30")
        _seed_db_session(g2.state_dir, "2026-12-01", include_staging=False)
        _seed_db_session(g2.state_dir, "2026-12-02", include_snapshots=False)
        _seed_db_session(g2.state_dir, "2026-12-03", snapshot_valid=0)

        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and reason is not None
        assert "gen_001=1, gen_002=1" in reason

    def test_latest_run_history_entry_wins_for_same_session_date(self, manager):
        """A clean retry supersedes an earlier failure; a later failure supersedes an earlier clean entry."""
        g1 = manager.start_generation("g1", config_file=GEMINI4_PROFILE)
        g2 = manager.start_generation("g2", config_file=GEMINI4_PROFILE)
        _seed_db_session(g1.state_dir, "2026-11-27")
        _seed_db_session(g2.state_dir, "2026-11-30")
        _seed_db_session(g2.state_dir, "2026-12-01")
        manager.record_run_history(g2.gen_id, {"date": "2026-11-30", "outcome": "clean"})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed"})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "clean"})

        assert manager.check_two_gen_circuit_breaker() == (False, None)

        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed"})
        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and reason is not None
        assert "gen_002=1" in reason

    def test_complete_db_sessions_survive_truncated_run_history_and_isolated_layout(self, manager, tmp_path):
        """Complete SQLite sessions older than max_entries stay counted, honoring isolated 8-cohort configs."""
        from tradingagents.strategies.config import build_cohorts_for_config, read_generation_config_bytes

        iso_cfg = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
        iso_cfg["cohort_layout"] = "isolated"
        iso_path = tmp_path / "isolated.json"
        iso_path.write_text(json.dumps(iso_cfg), encoding="utf-8")
        _, loaded, _ = read_generation_config_bytes(iso_path)
        iso_cohorts = tuple(c.name for c in build_cohorts_for_config(loaded))
        assert len(iso_cohorts) == 8

        g1 = manager.start_generation("g1", config_file=iso_path)
        g2 = manager.start_generation("g2", config_file=iso_path)
        _seed_db_session(g1.state_dir, "2026-11-27", cohorts=iso_cohorts)
        _seed_db_session(g2.state_dir, "2026-11-30", cohorts=iso_cohorts)
        _seed_db_session(g2.state_dir, "2026-12-01", cohorts=iso_cohorts)
        manager.record_run_history(g2.gen_id, {"date": "2026-11-30", "outcome": "clean"}, max_entries=1)
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "clean"}, max_entries=1)

        assert manager.check_two_gen_circuit_breaker() == (False, None)


@pytest.mark.parametrize("damage", ["truncated", "missing_roster", "wrong_roster", "duplicate_id", "bad_status", "bad_history"])
def test_invalid_existing_manifest_is_preserved_and_rejected(manager, damage):
    manager.start_generation("existing")
    manifest = json.loads(manager.manifest_path.read_text(encoding="utf-8"))
    if damage == "truncated":
        raw = b'{"generations": ['
    else:
        if damage == "missing_roster":
            manifest = {}
        elif damage == "wrong_roster":
            manifest["generations"] = {}
        elif damage == "duplicate_id":
            manifest["generations"] *= 2
        elif damage == "bad_status":
            manifest["generations"][0]["status"] = "typo"
        else:
            manifest["generations"][0]["run_history"] = "not a list"
        raw = json.dumps(manifest).encode("utf-8")
    manager.manifest_path.write_bytes(raw)
    with pytest.raises(GenerationManifestError, match="manifest"):
        manager.list_generations()
    assert manager.manifest_path.read_bytes() == raw
