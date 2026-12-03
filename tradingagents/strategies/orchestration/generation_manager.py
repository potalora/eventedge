"""Generation manifest lifecycle management for EventEdge.

Manages immutable generation records in ``data/generations/manifest.json``
(compatible with legacy ``gen_001..gen_007`` manifests and dashboard readers),
frozen ``generation-config.json`` snapshots, ``generation.sqlite3`` bootstrap,
run-history recording, and the 2-generation single-session churn circuit breaker.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from tradingagents.strategies.config import (
    FROZEN_CONFIG_NAME,
    read_generation_config_bytes,
)
from tradingagents.strategies.orchestration._io import (
    _fsync_directory,
    atomic_write_json,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)

logger = logging.getLogger(__name__)

_MAX_RUN_HISTORY = 100
_GEN_ID_RE = re.compile(r"gen_[0-9]{3,}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_VALID_STATUSES = frozenset({"active", "paused", "retired"})


@dataclass
class GenerationInfo:
    """Metadata for a single EventEdge generation."""

    gen_id: str
    git_commit: str
    git_branch: str
    worktree_path: str
    state_dir: str
    created_at: str
    status: str
    description: str
    run_history: list[dict[str, Any]] = field(default_factory=list)
    config_file: str | None = None
    config_sha256: str | None = None
    source_retirement: dict[str, Any] | None = None
    code_revision: dict[str, Any] | None = None
    retired_reason: str | None = None

    @classmethod
    def from_manifest_row(cls, row: Mapping[str, Any]) -> GenerationInfo:
        allowed = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in row.items() if k in allowed}
        return cls(**filtered)


class GenerationManifestError(ValueError):
    """Raised when ``manifest.json`` or a generation lifecycle request is invalid."""


class CircuitBreakerError(GenerationManifestError):
    """Raised when the 2-generation single-session churn circuit breaker trips."""


def _is_completed_history_entry(entry: Mapping[str, Any]) -> bool:
    outcome = entry.get("outcome")
    if isinstance(outcome, str):
        return outcome in {"clean", "degraded"}
    return entry.get("success") is True and entry.get("execution_valid") is not False


def _resolve_state_dir(repo_root: Path, raw_state_dir: str) -> Path:
    path = Path(raw_state_dir)
    return path if path.is_absolute() else (repo_root / path)


def _count_completed_sessions(repo_root: Path, row: Mapping[str, Any]) -> int:
    """Count distinct completed sessions from ``generation.sqlite3`` or ``run_history``."""
    db_count = 0
    state_dir = _resolve_state_dir(repo_root, str(row.get("state_dir", "")))
    db_path = state_dir / GENERATION_DB_FILENAME
    if db_path.is_file():
        try:
            db = GenerationDB.open_readonly(db_path)
            with db.connect(readonly=True) as conn:
                rec = conn.execute(
                    "SELECT COUNT(DISTINCT session) AS n FROM session_runs WHERE valid = 1"
                ).fetchone()
                db_count = int(rec["n"]) if rec is not None else 0
        except Exception:
            db_count = 0

    history_dates = {
        str(entry["date"])
        for entry in (row.get("run_history") or [])
        if isinstance(entry, Mapping)
        and isinstance(entry.get("date"), str)
        and entry["date"]
        and _is_completed_history_entry(entry)
    }
    return max(db_count, len(history_dates))


class GenerationManager:
    """Manage EventEdge generation metadata in ``data/generations/manifest.json``."""

    def __init__(
        self,
        repo_root: str | Path,
        generations_dir: str = "data/generations",
    ) -> None:
        self._repo_root = Path(repo_root).resolve()
        self._generations_dir = (self._repo_root / generations_dir).resolve()
        self._manifest_path = self._generations_dir / "manifest.json"
        self._generations_dir.mkdir(parents=True, exist_ok=True)

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    @property
    def generations_dir(self) -> Path:
        return self._generations_dir

    @property
    def manifest_path(self) -> Path:
        return self._manifest_path

    # ------------------------------------------------------------------
    # Read API
    # ------------------------------------------------------------------

    def list_generations(self) -> list[GenerationInfo]:
        manifest = self._load_manifest()
        return [GenerationInfo.from_manifest_row(row) for row in manifest["generations"]]

    def get_generation(self, gen_id: str) -> GenerationInfo | None:
        manifest = self._load_manifest()
        row = self._find_gen(manifest, gen_id)
        return None if row is None else GenerationInfo.from_manifest_row(row)

    def active_generations(self) -> list[GenerationInfo]:
        return [g for g in self.list_generations() if g.status == "active"]

    def check_two_gen_circuit_breaker(self) -> tuple[bool, str | None]:
        """Return ``(tripped, reason)`` if the last 2 generations each completed <= 1 session."""
        manifest = self._load_manifest()
        rows = manifest["generations"]
        if len(rows) < 2:
            return False, None
        recent = rows[-2:]
        counts = [(str(r["gen_id"]), _count_completed_sessions(self._repo_root, r)) for r in recent]
        if all(count <= 1 for _, count in counts):
            summary = ", ".join(f"{gid}={cnt}" for gid, cnt in counts)
            return (
                True,
                f"2-generation single-session circuit breaker triggered ({summary} completed sessions); "
                "diagnose shared fault boundary or pass --force-circuit-breaker",
            )
        return False, None

    # ------------------------------------------------------------------
    # Lifecycle mutations
    # ------------------------------------------------------------------

    def start_generation(
        self,
        description: str,
        *,
        config_file: str | Path | None = None,
        force_circuit_breaker: bool = False,
        git_commit: str | None = None,
        git_branch: str | None = None,
    ) -> GenerationInfo:
        """Create a new generation, freeze its config, initialize SQLite, and update manifest."""
        if not isinstance(description, str) or not description.strip():
            raise GenerationManifestError("generation description must not be empty")
        if not force_circuit_breaker:
            tripped, reason = self.check_two_gen_circuit_breaker()
            if tripped:
                raise CircuitBreakerError(reason or "2-generation circuit breaker triggered")

        profile = read_generation_config_bytes(config_file) if config_file is not None else None
        manifest = self._load_manifest()

        commit = git_commit if git_commit is not None else self._git_output("rev-parse", "HEAD")
        branch = (
            git_branch
            if git_branch is not None
            else self._git_output("rev-parse", "--abbrev-ref", "HEAD")
        )
        gen_id = self._next_gen_id(manifest)
        state_dir = self._generations_dir / gen_id
        self._reject_symlinks(state_dir)
        if state_dir.exists():
            raise GenerationManifestError(f"generation state directory already exists: {state_dir}")

        state_dir.mkdir(parents=True, exist_ok=False)
        frozen_config: Path | None = None
        if profile is not None:
            raw_bytes, _, file_sha = profile
            frozen_config = state_dir / FROZEN_CONFIG_NAME
            self._write_bytes_atomic(frozen_config, raw_bytes)
        else:
            file_sha = None

        # Bootstrap unified generation.sqlite3 so read-only status/dashboard work immediately.
        GenerationDB(state_dir / GENERATION_DB_FILENAME)

        info = GenerationInfo(
            gen_id=gen_id,
            git_commit=commit,
            git_branch=branch,
            worktree_path="",
            state_dir=str(state_dir),
            created_at=datetime.now(timezone.utc).isoformat(),
            status="active",
            description=description.strip(),
            run_history=[],
            config_file=str(frozen_config) if frozen_config is not None else None,
            config_sha256=file_sha,
        )
        record = self._serialize_info(info)
        manifest["generations"].append(record)
        self._save_manifest(manifest)
        logger.info("Started generation %s at %s", gen_id, commit[:12])
        return info

    def pause_generation(self, gen_id: str) -> GenerationInfo:
        manifest = self._load_manifest()
        row = self._require_gen(manifest, gen_id)
        if row["status"] == "retired":
            raise ValueError(f"Cannot pause retired generation {gen_id}")
        row["status"] = "paused"
        self._save_manifest(manifest)
        logger.info("Paused generation %s", gen_id)
        return GenerationInfo.from_manifest_row(row)

    def resume_generation(self, gen_id: str) -> GenerationInfo:
        manifest = self._load_manifest()
        row = self._require_gen(manifest, gen_id)
        if row["status"] != "paused":
            raise ValueError(f"Can only resume paused generations, {gen_id} is {row['status']}")
        row["status"] = "active"
        self._save_manifest(manifest)
        logger.info("Resumed generation %s", gen_id)
        return GenerationInfo.from_manifest_row(row)

    def retire_generation(
        self,
        gen_id: str,
        *,
        reason: str | None = None,
        delete_worktree: bool = True,
    ) -> GenerationInfo:
        """Mark a generation retired, preserving ``generation.sqlite3`` and pruning any legacy worktree."""
        manifest = self._load_manifest()
        row = self._require_gen(manifest, gen_id)
        row["status"] = "retired"
        if reason is not None and reason.strip():
            row["retired_reason"] = reason.strip()
        self._save_manifest(manifest)

        worktree_raw = str(row.get("worktree_path") or "").strip()
        if delete_worktree and worktree_raw:
            worktree_path = Path(worktree_raw)
            if not worktree_path.is_absolute():
                worktree_path = self._repo_root / worktree_path
            if worktree_path.exists() and not worktree_path.is_symlink():
                try:
                    subprocess.run(
                        ["git", "worktree", "remove", str(worktree_path), "--force"],
                        cwd=self._repo_root,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    logger.info("Removed legacy worktree for %s", gen_id)
                except (OSError, subprocess.CalledProcessError) as exc:
                    stderr = getattr(exc, "stderr", "") or str(exc)
                    logger.warning("Failed to remove worktree for %s: %s", gen_id, stderr.strip())

        logger.info("Retired generation %s", gen_id)
        return GenerationInfo.from_manifest_row(row)

    def record_run_history(
        self,
        gen_id: str,
        entry: Mapping[str, Any],
        *,
        max_entries: int = _MAX_RUN_HISTORY,
    ) -> None:
        """Atomically append one bounded run-history entry for ``gen_id``."""
        manifest = self._load_manifest()
        row = self._require_gen(manifest, gen_id)
        history = list(row.get("run_history") or [])
        history.append(dict(entry))
        row["run_history"] = history[-max_entries:]
        self._save_manifest(manifest)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _git_output(self, *args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=self._repo_root,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise GenerationManifestError(f"git {' '.join(args)} failed in {self._repo_root}") from exc

    @staticmethod
    def _reject_symlinks(path: Path) -> None:
        if any(item.is_symlink() for item in (path, *path.parents)):
            raise GenerationManifestError(f"generation path contains symlink: {path}")

    @staticmethod
    def _serialize_info(info: GenerationInfo) -> dict[str, Any]:
        record = asdict(info)
        for optional in ("config_file", "config_sha256", "source_retirement", "code_revision", "retired_reason"):
            if record.get(optional) is None:
                record.pop(optional, None)
        return record

    @staticmethod
    def _next_gen_id(manifest: Mapping[str, Any]) -> str:
        max_num = 0
        for row in manifest["generations"]:
            try:
                max_num = max(max_num, int(str(row["gen_id"]).split("_")[1]))
            except (IndexError, ValueError):
                continue
        return f"gen_{max_num + 1:03d}"

    @staticmethod
    def _find_gen(manifest: Mapping[str, Any], gen_id: str) -> dict[str, Any] | None:
        for row in manifest["generations"]:
            if row["gen_id"] == gen_id:
                return row
        return None

    def _require_gen(self, manifest: Mapping[str, Any], gen_id: str) -> dict[str, Any]:
        row = self._find_gen(manifest, gen_id)
        if row is None:
            raise ValueError(f"Generation {gen_id} not found")
        return row

    def _load_manifest(self) -> dict[str, Any]:
        try:
            raw = self._manifest_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            return {"generations": []}
        except (ValueError, OSError) as exc:
            raise GenerationManifestError("generation manifest is unreadable or malformed") from exc
        self._validate_manifest(data)
        return data

    @staticmethod
    def _validate_manifest(data: Any) -> None:
        if not isinstance(data, dict) or not isinstance(data.get("generations"), list):
            raise GenerationManifestError("generation manifest requires a generations list")
        required_str = ("gen_id", "git_commit", "git_branch", "worktree_path", "state_dir", "created_at", "status", "description")
        seen: set[str] = set()
        for row in data["generations"]:
            if not isinstance(row, dict):
                raise GenerationManifestError("generation manifest record must be a JSON object")
            for key in required_str:
                if not isinstance(row.get(key), str):
                    raise GenerationManifestError(f"generation manifest missing or invalid {key}")
            if not isinstance(row.get("run_history"), list) or any(not isinstance(e, dict) for e in row["run_history"]):
                raise GenerationManifestError("generation manifest has invalid run_history")
            gen_id = row["gen_id"]
            if not _GEN_ID_RE.fullmatch(gen_id) or gen_id in seen:
                raise GenerationManifestError("generation manifest has invalid or duplicate gen_id")
            if row["status"] not in _VALID_STATUSES:
                raise GenerationManifestError(f"generation manifest has invalid status {row['status']!r}")
            if "config_file" in row or "config_sha256" in row:
                if (
                    not isinstance(row.get("config_file"), str)
                    or not isinstance(row.get("config_sha256"), str)
                    or not _SHA256_RE.fullmatch(row["config_sha256"])
                ):
                    raise GenerationManifestError("generation manifest has invalid configuration identity")
            seen.add(gen_id)

    def _save_manifest(self, data: Mapping[str, Any]) -> None:
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._manifest_path, data)

    @staticmethod
    def _write_bytes_atomic(path: Path, body: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            _fsync_directory(path.parent)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
