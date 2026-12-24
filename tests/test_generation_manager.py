"""Tests for GenerationManager manifest lifecycle and circuit breaker."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.config import build_cohorts_for_config, read_generation_config_bytes
from tradingagents.strategies.orchestration.generation_manager import (
    CircuitBreakerError,
    GenerationManager,
    GenerationManifestError,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


def _seed_db_session(
    state_dir: str | Path, session: str, *, cohorts: tuple[str, ...] = CANONICAL_COHORTS,
    include_staging: bool = True, include_snapshots: bool = True, valid: int = 1, snapshot_valid: int = 1,
) -> None:
    db = GenerationDB(Path(state_dir) / GENERATION_DB_FILENAME)
    with db.connect() as conn:
        for cid in cohorts:
            conn.execute(
                "INSERT INTO session_runs (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at) VALUES (?, ?, ?, ?, '', ?, ?)",
                (f"sr-{cid}-{session}", cid, session, valid, f"{session}T23:00:00+00:00", f"{session}T23:01:00+00:00"),
            )
            if include_staging:
                conn.execute(
                    "INSERT INTO staging_runs (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest) VALUES (?, ?, ?, 'ep1', 'pol1', ?, 'dig')",
                    (f"st-{cid}-{session}", cid, session, f"{session}T23:01:00+00:00"),
                )
            if include_snapshots:
                conn.execute(
                    """INSERT INTO account_snapshots
                       (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash, long_market_value, short_liability,
                        gross_exposure, net_exposure, margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                        slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost, dividend_cash,
                        net_equity, high_water_mark, valid, invalid_reason)
                       VALUES (?, ?, 'ep1', ?, ?, '5000', '0', '0', '0', '0', '0', '5000', '0', '0', '5000',
                               '0', '0', '0', '0', '0', '0', '5000', '5000', ?, '')""",
                    (f"sn-{cid}-{session}", cid, session, f"{session}T23:01:00+00:00", snapshot_valid),
                )
        conn.commit()


@pytest.fixture
def git_repo(tmp_path):
    env = {
        **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@test.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@test.com",
    }
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True, env=env)
    (tmp_path / "hello.py").write_text("print('hello')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    return tmp_path


@pytest.fixture
def manager(git_repo):
    return GenerationManager(repo_root=str(git_repo), generations_dir="data/generations")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_generation_start_retire_and_atomic_manifest_guards(git_repo, manager, monkeypatch):
    # Reject empty description, preexisting state, and symlinks.
    with pytest.raises(GenerationManifestError, match="empty"):
        manager.start_generation("   ")
    pre = git_repo / "data" / "generations" / "gen_001"
    pre.mkdir(parents=True); (pre / "sentinel.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(GenerationManifestError, match="already exists"):
        manager.start_generation("conflict")
    assert (pre / "sentinel.txt").read_text(encoding="utf-8") == "keep" and manager.list_generations() == []
    target = git_repo / "foreign"; target.mkdir(); shutil.rmtree(pre)
    pre.symlink_to(target, target_is_directory=True)
    with pytest.raises(GenerationManifestError, match="already exists|symlink"):
        manager.start_generation("symlinked")
    pre.unlink()

    # Normal start initializes SQLite without worktree, increments gen_id, and captures commit/branch.
    g1 = manager.start_generation("first gen", config_file=GEMINI4_PROFILE)
    assert Path(g1.state_dir).is_dir() and (Path(g1.state_dir) / GENERATION_DB_FILENAME).is_file()
    assert g1.config_file and Path(g1.config_file).is_file() and g1.config_sha256
    assert g1.gen_id == "gen_001" and g1.git_commit == _git(git_repo, "rev-parse", "HEAD") and g1.git_branch == _git(git_repo, "rev-parse", "--abbrev-ref", "HEAD")

    # Second gen + retire preserves SQLite bytes.
    g2 = manager.start_generation("second")
    assert g2.gen_id == "gen_002"
    db_path = Path(g1.state_dir) / GENERATION_DB_FILENAME
    db_bytes = db_path.read_bytes()
    retired = manager.retire_generation(g1.gen_id, reason="superseded")
    assert retired.status == "retired" and retired.retired_reason == "superseded" and db_path.read_bytes() == db_bytes

    # Manifest write failure preserves prior manifest bytes.
    before = manager.manifest_path.read_bytes()
    orig_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda s, d, *a, **kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "disk full")) if Path(d).name == "manifest.json" else orig_replace(s, d, *a, **kw))
    with pytest.raises(OSError, match="disk full"):
        manager.start_generation("third", force_circuit_breaker=True)
    assert manager.manifest_path.read_bytes() == before and [g.gen_id for g in manager.list_generations()] == ["gen_001", "gen_002"]


def test_circuit_breaker_history_precedence_and_truncation(manager, tmp_path):
    g1, g2 = manager.start_generation("g1"), manager.start_generation("g2")
    manager.record_run_history(g1.gen_id, {"date": "2026-10-14", "outcome": "clean", "success": True})
    manager.record_run_history(g2.gen_id, {"date": "2026-10-15", "outcome": "degraded", "success": False})
    tripped, reason = manager.check_two_gen_circuit_breaker()
    assert tripped is True and reason is not None
    with pytest.raises(CircuitBreakerError, match="circuit breaker"):
        manager.start_generation("g3 blocked")
    g3 = manager.start_generation("g3 forced", force_circuit_breaker=True)
    for idx in range(5):
        manager.record_run_history(g3.gen_id, {"date": f"2026-10-{10 + idx:02d}", "outcome": "clean"}, max_entries=3)
    assert [r["date"] for r in manager.get_generation(g3.gen_id).run_history] == ["2026-10-12", "2026-10-13", "2026-10-14"]
    assert manager.check_two_gen_circuit_breaker() == (False, None) and manager.start_generation("g4").gen_id == "gen_004"


@pytest.mark.parametrize("mode", ["failed_overrides_valid", "incomplete_db", "latest_wins", "truncated_history"])
def test_circuit_breaker_sqlite_and_history_edge_cases(manager, tmp_path, mode):
    cfg_path = tmp_path / "matrix.json"
    cfg_path.write_bytes(GEMINI4_PROFILE.read_bytes())
    _, loaded, _ = read_generation_config_bytes(cfg_path)
    cohorts = tuple(c.name for c in build_cohorts_for_config(loaded))
    assert len(cohorts) == 16
    g1 = manager.start_generation("g1", config_file=cfg_path)
    g2 = manager.start_generation("g2", config_file=cfg_path)
    _seed_db_session(g1.state_dir, "2026-11-27", cohorts=cohorts)
    _seed_db_session(g2.state_dir, "2026-11-30", cohorts=cohorts)

    if mode == "failed_overrides_valid":
        manager.record_run_history(g1.gen_id, {"date": "2026-11-27", "outcome": "degraded", "success": False, "execution_valid": True})
        _seed_db_session(g2.state_dir, "2026-12-01", cohorts=cohorts)
        manager.record_run_history(g2.gen_id, {"date": "2026-11-30", "outcome": "clean", "success": True, "execution_valid": True})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed", "success": False, "execution_valid": None})
        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and "gen_001=1, gen_002=1" in (reason or "")
    elif mode == "incomplete_db":
        _seed_db_session(g2.state_dir, "2026-12-01", cohorts=cohorts, include_staging=False)
        _seed_db_session(g2.state_dir, "2026-12-02", cohorts=cohorts, include_snapshots=False)
        _seed_db_session(g2.state_dir, "2026-12-03", cohorts=cohorts, snapshot_valid=0)
        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and "gen_001=1, gen_002=1" in (reason or "")
    elif mode == "latest_wins":
        _seed_db_session(g2.state_dir, "2026-12-01", cohorts=cohorts)
        manager.record_run_history(g2.gen_id, {"date": "2026-11-30", "outcome": "clean"})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed"})
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "clean"})
        assert manager.check_two_gen_circuit_breaker() == (False, None)
        manager.record_run_history(g2.gen_id, {"date": "2026-12-01", "outcome": "failed"})
        tripped, reason = manager.check_two_gen_circuit_breaker()
        assert tripped is True and "gen_002=1" in (reason or "")
    else:
        _seed_db_session(g2.state_dir, "2026-12-01", cohorts=cohorts)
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
        if damage == "missing_roster": manifest = {}
        elif damage == "wrong_roster": manifest["generations"] = {}
        elif damage == "duplicate_id": manifest["generations"] *= 2
        elif damage == "bad_status": manifest["generations"][0]["status"] = "typo"
        else: manifest["generations"][0]["run_history"] = "not a list"
        raw = json.dumps(manifest).encode("utf-8")
    manager.manifest_path.write_bytes(raw)
    with pytest.raises(GenerationManifestError, match="manifest"):
        manager.list_generations()
    assert manager.manifest_path.read_bytes() == raw
