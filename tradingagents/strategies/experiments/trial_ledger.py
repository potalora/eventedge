"""Append-only 1-table SQLite experiment trial ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import Any, Mapping

from tradingagents.strategies.experiments._common import (
    SQLITE_MAGIC,
    assert_not_tier1_db,
    format_utc_iso,
    loads_json_strict,
    parse_utc_timestamp,
    read_file_header,
    require_finite_float,
    to_epoch_us,
)
from tradingagents.strategies.experiments.stats import (
    DeflatedSharpeResult,
    benjamini_hochberg,
    deflated_sharpe_ratio,
)
from tradingagents.strategies.orchestration._io import _validate_mode, atomic_write_text, open_sqlite
from tradingagents.strategies.state.generation_db import effective_immutable

SCHEMA_VERSION: int = 1
_SQLITE_INT64_MAX: int = (1 << 63) - 1
_FIELDS: tuple[str, ...] = (
    "schema_version", "trial_id", "recorded_at", "experiment_kind", "label",
    "git_commit", "config_sha256", "dataset_fingerprint", "n_obs",
    "primary_metric", "sharpe", "p_value", "hypothesis_count", "metadata",
)
_REQUIRED_KEYS: frozenset[str] = frozenset(_FIELDS)
_DDL_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS trials (
        trial_id TEXT PRIMARY KEY NOT NULL,
        schema_version INTEGER NOT NULL CHECK(schema_version = 1),
        recorded_at_us INTEGER NOT NULL,
        recorded_at_utc TEXT NOT NULL,
        experiment_kind TEXT NOT NULL CHECK(length(trim(experiment_kind)) > 0),
        label TEXT NOT NULL CHECK(length(trim(label)) > 0),
        git_commit TEXT NOT NULL CHECK(length(trim(git_commit)) > 0),
        config_sha256 TEXT NOT NULL CHECK(length(trim(config_sha256)) > 0),
        dataset_fingerprint TEXT NOT NULL CHECK(length(trim(dataset_fingerprint)) > 0),
        n_obs INTEGER NOT NULL CHECK(n_obs >= 0),
        primary_metric REAL,
        sharpe REAL,
        p_value REAL CHECK(p_value IS NULL OR (p_value >= 0.0 AND p_value <= 1.0)),
        hypothesis_count INTEGER NOT NULL CHECK(hypothesis_count >= 1),
        metadata_json TEXT NOT NULL
    )""",
    "CREATE TRIGGER IF NOT EXISTS trg_trials_no_duplicate BEFORE INSERT ON trials WHEN EXISTS (SELECT 1 FROM trials WHERE trial_id = NEW.trial_id) BEGIN SELECT RAISE(ABORT, 'duplicate trial_id: trials ledger is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_trials_no_rowid_replace BEFORE INSERT ON trials WHEN NEW.rowid < -1 OR NEW.rowid = 0 OR EXISTS (SELECT 1 FROM trials WHERE rowid = NEW.rowid) BEGIN SELECT RAISE(ABORT, 'duplicate or invalid rowid: trials ledger is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_trials_valid_rowid AFTER INSERT ON trials WHEN NEW.rowid < 1 BEGIN SELECT RAISE(ABORT, 'invalid rowid: trials ledger is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_trials_no_update BEFORE UPDATE ON trials BEGIN SELECT RAISE(ABORT, 'trials ledger is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_trials_no_delete BEFORE DELETE ON trials BEGIN SELECT RAISE(ABORT, 'trials ledger is append-only'); END",
)


def _freeze(val: Any) -> Any:
    if isinstance(val, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in val.items()})
    return tuple(_freeze(v) for v in val) if isinstance(val, list) else val


def _thaw(val: Any) -> Any:
    if isinstance(val, Mapping):
        return {k: _thaw(v) for k, v in val.items()}
    return [_thaw(v) for v in val] if isinstance(val, (list, tuple)) else val


def _validate_path(path: str | Path, *, must_exist: bool) -> tuple[Path, int]:
    target = assert_not_tier1_db(path, reject_symlink=True)
    if not os.path.lexists(str(target)):
        if must_exist:
            raise FileNotFoundError(target)
        return target, 0
    size, header = read_file_header(target, len(SQLITE_MAGIC), reject_symlink=True)
    if size > 0 and header != SQLITE_MAGIC:
        raise ValueError(f"trial ledger is not a SQLite database (non-SQLite/legacy file rejected): {target}")
    return target, size


@dataclass(frozen=True, kw_only=True)
class TrialRecord:
    """Deeply immutable single-trial record persisted in the SQLite ``trials`` table."""

    schema_version: int = SCHEMA_VERSION
    trial_id: str; recorded_at: str; experiment_kind: str; label: str
    git_commit: str; config_sha256: str; dataset_fingerprint: str; n_obs: int
    primary_metric: float | None; sharpe: float | None; p_value: float | None
    hypothesis_count: int = 1
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported TrialRecord schema_version: {self.schema_version!r}")
        for attr in ("trial_id", "experiment_kind", "label", "git_commit", "config_sha256", "dataset_fingerprint"):
            val = getattr(self, attr)
            if type(val) is not str or not val.strip():
                raise ValueError(f"{attr} must be a non-empty string")
        rec_utc = format_utc_iso(parse_utc_timestamp(self.recorded_at, field_name="recorded_at"))
        if type(self.n_obs) is not int or not (0 <= self.n_obs <= _SQLITE_INT64_MAX):
            raise ValueError(f"n_obs must be an int in [0, {_SQLITE_INT64_MAX}], got {self.n_obs!r}")
        if type(self.hypothesis_count) is not int or not (1 <= self.hypothesis_count <= _SQLITE_INT64_MAX):
            raise ValueError(f"hypothesis_count must be an int in [1, {_SQLITE_INT64_MAX}], got {self.hypothesis_count!r}")
        pm = require_finite_float(self.primary_metric, "primary_metric", allow_none=True)
        sr = require_finite_float(self.sharpe, "sharpe", allow_none=True)
        pv = require_finite_float(self.p_value, "p_value", allow_none=True)
        if pv is not None and not (0.0 <= pv <= 1.0):
            raise ValueError(f"p_value must be in [0, 1], got {pv}")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        meta = loads_json_strict(json.dumps(_thaw(self.metadata), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False))
        if not isinstance(meta, dict):
            raise ValueError("metadata must serialize to a JSON object")
        sr_std = require_finite_float(meta.get("trial_sr_std"), "metadata.trial_sr_std", allow_none=True)
        if sr_std is not None and sr_std < 0.0:
            raise ValueError(f"metadata.trial_sr_std must be >= 0, got {sr_std}")
        object.__setattr__(self, "recorded_at", rec_utc)
        object.__setattr__(self, "primary_metric", pm)
        object.__setattr__(self, "sharpe", sr)
        object.__setattr__(self, "p_value", pv)
        object.__setattr__(self, "metadata", _freeze(meta))

    def to_dict(self) -> dict[str, Any]:
        return {k: (_thaw(self.metadata) if k == "metadata" else getattr(self, k)) for k in _FIELDS}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrialRecord:
        if not isinstance(data, Mapping):
            raise ValueError("trial record must be a JSON object")
        missing, extra = _REQUIRED_KEYS - set(data), set(data) - _REQUIRED_KEYS
        if missing or extra:
            raise ValueError(f"trial record key mismatch: missing={sorted(missing)} extra={sorted(extra)}")
        return cls(**{k: data[k] for k in _FIELDS})


@dataclass(frozen=True)
class TrialLedgerEntry:
    record: TrialRecord
    deflated_sharpe: DeflatedSharpeResult | None
    bh_q_value: float | None
    bh_rejected: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "deflated_sharpe": self.deflated_sharpe.to_dict() if self.deflated_sharpe else None,
            "bh_q_value": self.bh_q_value,
            "bh_rejected": self.bh_rejected,
        }


@dataclass(frozen=True)
class TrialLedgerSummary:
    path: str; alpha: float; total_records: int; total_trials: int
    n_p_values: int; n_bh_rejected: int; entries: tuple[TrialLedgerEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "alpha": self.alpha, "total_records": self.total_records,
            "total_trials": self.total_trials, "n_p_values": self.n_p_values,
            "n_bh_rejected": self.n_bh_rejected, "entries": [e.to_dict() for e in self.entries],
        }


def _assert_no_foreign_tables(conn: sqlite3.Connection, target: Path, *, require_trials: bool = False) -> bool:
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    has_trials = False
    unexpected: list[str] = []
    for r in rows:
        obj_type, obj_name = str(r["type"]).lower(), str(r["name"])
        if obj_type == "table" and obj_name == "trials":
            has_trials = True
        else:
            unexpected.append(f"{obj_type}:{obj_name}")
    if require_trials and not has_trials:
        raise ValueError(f"corrupt trial ledger database (missing trials table): {target}")
    if unexpected:
        raise ValueError(
            f"refusing unrelated SQLite database {target} with unexpected schema objects {sorted(unexpected)}"
        )
    return has_trials


def _assert_sqlite_quick_check(conn: sqlite3.Connection, target: Path) -> None:
    row = conn.execute("PRAGMA quick_check(1)").fetchone()
    if row is None or str(row[0]).lower() != "ok":
        detail = row[0] if row is not None else "empty quick_check result"
        raise ValueError(f"corrupt trial ledger database {target}: {detail}")


def append_trial_record(path: str | Path, record: TrialRecord, *, mode: int = 0o600) -> Path:
    """Atomically append one ``TrialRecord`` to the append-only SQLite ledger."""
    if not isinstance(record, TrialRecord):
        raise TypeError("record must be a TrialRecord instance")
    mode = _validate_mode(mode)
    target, prior_size = _validate_path(path, must_exist=False)
    existed = os.path.lexists(str(target)) and prior_size > 0
    rec_us = to_epoch_us(record.recorded_at, field_name="recorded_at")
    meta_json = json.dumps(_thaw(record.metadata), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    try:
        if existed:
            with open_sqlite(target, readonly=True, immutable=effective_immutable(target.resolve(), True)) as ro_conn:
                _assert_no_foreign_tables(ro_conn, target)
                _assert_sqlite_quick_check(ro_conn, target)
        with open_sqlite(target, isolation_level=None) as conn:
            conn.execute("PRAGMA recursive_triggers = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                _assert_no_foreign_tables(conn, target)
                for stmt in _DDL_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO trials (trial_id, schema_version, recorded_at_us, recorded_at_utc, "
                    "experiment_kind, label, git_commit, config_sha256, dataset_fingerprint, n_obs, "
                    "primary_metric, sharpe, p_value, hypothesis_count, metadata_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.trial_id, record.schema_version, rec_us, record.recorded_at,
                        record.experiment_kind, record.label, record.git_commit, record.config_sha256,
                        record.dataset_fingerprint, record.n_obs, record.primary_metric,
                        record.sharpe, record.p_value, record.hypothesis_count, meta_json,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                msg_upper = str(exc).upper()
                if "DUPLICATE TRIAL_ID" in msg_upper or "UNIQUE" in msg_upper or "PRIMARY KEY" in msg_upper:
                    raise ValueError(f"duplicate trial_id: {record.trial_id}") from None
                raise ValueError(f"trial ledger integrity error: {exc}") from exc
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"corrupt trial ledger database {target}: {exc}") from exc
    if not existed:
        try:
            os.chmod(target, mode)
        except OSError:
            pass
    return target


def read_trial_ledger(path: str | Path, *, alpha: float = 0.05) -> TrialLedgerSummary:
    """Read the SQLite trial ledger fail-closed and recompute DSR + BH-FDR (``n_tests=total_trials``)."""
    alpha_f = require_finite_float(alpha, "alpha")
    if alpha_f is None or not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    target, size = _validate_path(path, must_exist=True)
    if size == 0:
        return TrialLedgerSummary(str(target), alpha_f, 0, 0, 0, 0, ())
    try:
        with open_sqlite(target, readonly=True, immutable=effective_immutable(target.resolve(), True)) as conn:
            _assert_no_foreign_tables(conn, target, require_trials=True)
            _assert_sqlite_quick_check(conn, target)
            rows = conn.execute(
                "SELECT trial_id, schema_version, recorded_at_us, recorded_at_utc, experiment_kind, "
                "label, git_commit, config_sha256, dataset_fingerprint, n_obs, primary_metric, "
                "sharpe, p_value, hypothesis_count, metadata_json FROM trials ORDER BY rowid ASC"
            ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"corrupt trial ledger database {target}: {exc}") from exc

    records: list[TrialRecord] = []
    for idx, r in enumerate(rows, start=1):
        try:
            rec = TrialRecord(
                schema_version=r["schema_version"], trial_id=r["trial_id"], recorded_at=r["recorded_at_utc"],
                experiment_kind=r["experiment_kind"], label=r["label"], git_commit=r["git_commit"],
                config_sha256=r["config_sha256"], dataset_fingerprint=r["dataset_fingerprint"],
                n_obs=r["n_obs"], primary_metric=r["primary_metric"], sharpe=r["sharpe"],
                p_value=r["p_value"], hypothesis_count=r["hypothesis_count"],
                metadata=loads_json_strict(r["metadata_json"]),
            )
            if r["recorded_at_us"] != to_epoch_us(rec.recorded_at, field_name="recorded_at"):
                raise ValueError("recorded_at_us mismatch with recorded_at_utc")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"corrupt trial ledger record at {target} row {idx}: {exc}") from exc
        records.append(rec)

    total_trials = sum(r.hypothesis_count for r in records)
    p_idx = [i for i, rec in enumerate(records) if rec.p_value is not None]
    p_vals = [float(records[i].p_value) for i in p_idx]  # type: ignore[arg-type]
    bh = benjamini_hochberg(p_vals, alpha=alpha_f, n_tests=total_trials)
    q_map = {orig: bh.q_values[pos] for pos, orig in enumerate(p_idx)}
    rej_map = {orig: bh.rejected[pos] for pos, orig in enumerate(p_idx)}

    entries: list[TrialLedgerEntry] = []
    for i, rec in enumerate(records):
        dsr_res: DeflatedSharpeResult | None = None
        if rec.sharpe is not None and rec.n_obs >= 3:
            m = rec.metadata
            try:
                dsr_res = deflated_sharpe_ratio(
                    rec.sharpe, rec.n_obs, n_trials=total_trials,
                    skewness=0.0 if m.get("skewness") is None else m["skewness"],
                    kurtosis=3.0 if m.get("kurtosis") is None else m["kurtosis"],
                    benchmark_sr=0.0 if m.get("benchmark_sr") is None else m["benchmark_sr"],
                    trial_sr_std=m.get("trial_sr_std"),
                )
            except ValueError:
                dsr_res = DeflatedSharpeResult(None, "invalid_variance", None, None, None, None, rec.sharpe, rec.n_obs, total_trials)
        entries.append(TrialLedgerEntry(rec, dsr_res, q_map.get(i), rej_map.get(i)))
    return TrialLedgerSummary(str(target), alpha_f, len(records), total_trials, len(p_vals), bh.n_rejected, tuple(entries))


def export_trial_ledger_jsonl(db_path: str | Path, out_path: str | Path, *, mode: int = 0o600) -> Path:
    """Export a validated SQLite trial ledger atomically to strict JSONL."""
    out_target = assert_not_tier1_db(out_path, reject_symlink=True)
    db_res = Path(db_path).expanduser().resolve(strict=False)
    out_res = out_target.resolve(strict=False)
    same_target = out_res == db_res
    if not same_target and os.path.exists(str(db_res)) and os.path.exists(str(out_res)):
        try:
            same_target = os.path.samefile(str(db_res), str(out_res))
        except OSError:
            same_target = False
    if same_target or (
        out_res.parent == db_res.parent
        and any(out_res.name.lower() == f"{db_res.name.lower()}{sfx}" for sfx in ("-wal", "-shm", "-journal"))
    ):
        raise ValueError(f"refusing to overwrite trial ledger database or sidecar {db_path}: {out_path}")
    lines = [
        json.dumps(e.record.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        for e in read_trial_ledger(db_path).entries
    ]
    return atomic_write_text(out_target, ("\n".join(lines) + "\n") if lines else "", mode=mode)


__all__ = [
    "SCHEMA_VERSION", "TrialLedgerEntry", "TrialLedgerSummary", "TrialRecord",
    "append_trial_record", "export_trial_ledger_jsonl", "read_trial_ledger",
]
