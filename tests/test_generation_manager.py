"""Tests for GenerationManager manifest lifecycle and circuit breaker."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess

import pytest

from tradingagents.strategies.orchestration.generation_manager import (
    CircuitBreakerError,
    GenerationManager,
    GenerationManifestError,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME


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

        assert info.worktree_path == ""
        assert Path(info.state_dir).is_dir()
        assert (Path(info.state_dir) / GENERATION_DB_FILENAME).is_file()
        assert info.config_file is not None and Path(info.config_file).is_file()
        assert info.config_sha256 is not None

        manifest_path = git_repo / "data" / "generations" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert len(manifest["generations"]) == 1
        assert manifest["generations"][0]["gen_id"] == "gen_001"
        assert manifest["generations"][0]["git_commit"] == _head_sha(git_repo)
        assert manifest["generations"][0]["worktree_path"] == ""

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
    def test_pause_and_resume(self, manager):
        info = manager.start_generation("lifecycle test")

        paused = manager.pause_generation(info.gen_id)
        assert paused.status == "paused"
        assert manager.active_generations() == []

        resumed = manager.resume_generation(info.gen_id)
        assert resumed.status == "active"
        assert [g.gen_id for g in manager.active_generations()] == [info.gen_id]

        manager.retire_generation(info.gen_id, reason="done")
        with pytest.raises(ValueError, match="Cannot pause retired"):
            manager.pause_generation(info.gen_id)

    def test_retire_preserves_sqlite_and_removes_legacy_worktree(self, git_repo, manager):
        info = manager.start_generation("to retire")
        db_path = Path(info.state_dir) / GENERATION_DB_FILENAME
        db_bytes = db_path.read_bytes()

        worktree = git_repo / ".worktrees" / info.gen_id
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(git_repo), "worktree", "add", "--detach", str(worktree)],
            check=True,
            capture_output=True,
        )
        manifest = json.loads(manager.manifest_path.read_text(encoding="utf-8"))
        manifest["generations"][0]["worktree_path"] = str(worktree)
        manager.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        retired = manager.retire_generation(info.gen_id, reason="superseded", delete_worktree=True)
        assert retired.status == "retired"
        assert retired.retired_reason == "superseded"
        assert not worktree.exists()
        assert db_path.read_bytes() == db_bytes

    def test_retire_keeps_worktree_when_requested(self, git_repo, manager):
        info = manager.start_generation("keep worktree")
        worktree = git_repo / ".worktrees" / info.gen_id
        worktree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(git_repo), "worktree", "add", "--detach", str(worktree)],
            check=True,
            capture_output=True,
        )
        manifest = json.loads(manager.manifest_path.read_text(encoding="utf-8"))
        manifest["generations"][0]["worktree_path"] = str(worktree)
        manager.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        retired = manager.retire_generation(info.gen_id, delete_worktree=False)
        assert retired.status == "retired"
        assert worktree.is_dir()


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
