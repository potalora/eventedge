"""Append-only, file-locked JSONL experiment trial ledger.

Tracks cumulative hypotheses across offline audits, ablations, and standalone
paper labs so Deflated Sharpe Ratio (DSR) and Benjamini-Hochberg FDR are
recomputed across the full ledger family rather than per run.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import stat
from typing import Any, Mapping

from tradingagents.strategies.experiments.stats import (
    DeflatedSharpeResult,
    benjamini_hochberg,
    deflated_sharpe_ratio,
)

SCHEMA_VERSION: int = 1
_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "trial_id",
        "recorded_at",
        "experiment_kind",
        "label",
        "git_commit",
        "config_sha256",
        "dataset_fingerprint",
        "n_obs",
        "primary_metric",
        "sharpe",
        "p_value",
        "hypothesis_count",
        "metadata",
    }
)


def _req_str(value: Any, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _req_int(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an int >= {minimum}, got {value!r}")
    return value


def _opt_finite_float(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number or None, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return num


def _validate_tz_iso(value: str, name: str) -> str:
    text = _req_str(value, name)
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid ISO-8601 timestamp: {text!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware: {text!r}")
    return text


def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k!r}")
        out[k] = v
    return out


def _reject_const(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token!r}")


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | (os.O_DIRECTORY if hasattr(os, "O_DIRECTORY") else 0)
    fd = os.open(str(directory), flags)
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _open_nofollow(path: Path, flags: int, mode: int = 0o600) -> int:
    abs_path = path.absolute()
    if abs_path.is_symlink():
        raise ValueError(f"refusing symlink trial ledger path: {path}")
    open_flags = flags | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0)
    try:
        fd = os.open(str(abs_path), open_flags, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlink trial ledger path: {path}") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"trial ledger path is not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass(frozen=True, kw_only=True)
class TrialRecord:
    """Immutable single-trial record persisted in ``trial_ledger.jsonl``."""

    schema_version: int = SCHEMA_VERSION
    trial_id: str
    recorded_at: str
    experiment_kind: str
    label: str
    git_commit: str
    config_sha256: str
    dataset_fingerprint: str
    n_obs: int
    primary_metric: float | None
    sharpe: float | None
    p_value: float | None
    hypothesis_count: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported TrialRecord schema_version: {self.schema_version!r}")
        for attr in ("trial_id", "experiment_kind", "label", "git_commit", "config_sha256", "dataset_fingerprint"):
            _req_str(getattr(self, attr), attr)
        _validate_tz_iso(self.recorded_at, "recorded_at")
        _req_int(self.n_obs, "n_obs", 0)
        pm = _opt_finite_float(self.primary_metric, "primary_metric")
        sr = _opt_finite_float(self.sharpe, "sharpe")
        pv = _opt_finite_float(self.p_value, "p_value")
        if pv is not None and not (0.0 <= pv <= 1.0):
            raise ValueError(f"p_value must be in [0, 1], got {pv}")
        _req_int(self.hypothesis_count, "hypothesis_count", 1)
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        meta_copy = json.loads(json.dumps(dict(self.metadata), allow_nan=False, sort_keys=True))
        if "trial_sr_std" in meta_copy and meta_copy["trial_sr_std"] is not None:
            sr_std = _opt_finite_float(meta_copy["trial_sr_std"], "metadata.trial_sr_std")
            if sr_std is not None and sr_std < 0.0:
                raise ValueError(f"metadata.trial_sr_std must be >= 0, got {sr_std}")
        object.__setattr__(self, "primary_metric", pm)
        object.__setattr__(self, "sharpe", sr)
        object.__setattr__(self, "p_value", pv)
        object.__setattr__(self, "metadata", meta_copy)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrialRecord:
        if not isinstance(data, Mapping):
            raise ValueError("trial record must be a JSON object")
        keys = set(data.keys())
        missing, extra = _REQUIRED_KEYS - keys, keys - _REQUIRED_KEYS
        if missing:
            raise ValueError(f"trial record missing keys: {sorted(missing)}")
        if extra:
            raise ValueError(f"trial record has unexpected keys: {sorted(extra)}")
        return cls(**{k: data[k] for k in _REQUIRED_KEYS})


@dataclass(frozen=True)
class TrialLedgerEntry:
    """One ledger record enriched with family-wide DSR and BH-FDR outputs."""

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
    """Full trial ledger family with cumulative multiple-testing adjustments."""

    path: str
    alpha: float
    total_records: int
    total_trials: int
    n_p_values: int
    n_bh_rejected: int
    entries: tuple[TrialLedgerEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "alpha": self.alpha,
            "total_records": self.total_records,
            "total_trials": self.total_trials,
            "n_p_values": self.n_p_values,
            "n_bh_rejected": self.n_bh_rejected,
            "entries": [entry.to_dict() for entry in self.entries],
        }


def append_trial_record(path: str | Path, record: TrialRecord, *, mode: int = 0o600) -> Path:
    """Atomically append one strict JSONL record under ``fcntl.flock`` + ``fsync``."""
    if not isinstance(record, TrialRecord):
        raise TypeError("record must be a TrialRecord instance")
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"refusing symlink trial ledger path: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    existed = target.exists()

    line = json.dumps(
        record.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    payload = (line + "\n").encode("utf-8")
    fd = _open_nofollow(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            prior_size = os.fstat(fd).st_size
            written = 0
            try:
                view = memoryview(payload)
                while written < len(payload):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            except BaseException:
                if written > 0:
                    try:
                        os.ftruncate(fd, prior_size)
                    except OSError:
                        pass
                raise
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    if not existed:
        _fsync_dir(target.parent)
    return target


def read_trial_ledger(path: str | Path, *, alpha: float = 0.05) -> TrialLedgerSummary:
    """Read a JSONL trial ledger fail-closed and recompute cumulative DSR + BH-FDR."""
    alpha_f = _opt_finite_float(alpha, "alpha")
    if alpha_f is None or not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")

    target = Path(path)
    fd = _open_nofollow(target, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        try:
            with os.fdopen(os.dup(fd), "rb") as handle:
                raw_bytes = handle.read()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"trial ledger is not valid UTF-8: {target}") from exc

    records: list[TrialRecord] = []
    if text:
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        for line_no, line in enumerate(lines, start=1):
            if not line.strip():
                raise ValueError(f"empty/blank line at {target}:{line_no} (corrupt trial ledger)")
            try:
                parsed = json.loads(
                    line, object_pairs_hook=_reject_dup_keys, parse_constant=_reject_const
                )
                records.append(TrialRecord.from_dict(parsed))
            except ValueError as exc:
                raise ValueError(f"corrupt trial ledger record at {target}:{line_no}: {exc}") from exc

    total_trials = sum(r.hypothesis_count for r in records)
    p_indices = [i for i, rec in enumerate(records) if rec.p_value is not None]
    p_vals = [float(records[i].p_value) for i in p_indices]  # type: ignore[arg-type]
    bh = benjamini_hochberg(p_vals, alpha=alpha_f)
    q_by_idx = {orig: bh.q_values[pos] for pos, orig in enumerate(p_indices)}
    rej_by_idx = {orig: bh.rejected[pos] for pos, orig in enumerate(p_indices)}

    entries: list[TrialLedgerEntry] = []
    for idx, rec in enumerate(records):
        dsr_res: DeflatedSharpeResult | None = None
        if rec.sharpe is not None and rec.n_obs >= 3:
            meta = rec.metadata
            try:
                dsr_res = deflated_sharpe_ratio(
                    rec.sharpe,
                    rec.n_obs,
                    n_trials=total_trials,
                    skewness=meta.get("skewness", 0.0),
                    kurtosis=meta.get("kurtosis", 3.0),
                    benchmark_sr=meta.get("benchmark_sr", 0.0),
                    trial_sr_std=meta.get("trial_sr_std"),
                )
            except ValueError:
                dsr_res = DeflatedSharpeResult(
                    None, "invalid_variance", None, None, None, None, rec.sharpe, rec.n_obs, total_trials
                )
        entries.append(
            TrialLedgerEntry(rec, dsr_res, q_by_idx.get(idx), rej_by_idx.get(idx))
        )

    return TrialLedgerSummary(
        str(target), alpha_f, len(records), total_trials, len(p_vals), bh.n_rejected, tuple(entries)
    )


__all__ = [
    "SCHEMA_VERSION",
    "TrialLedgerEntry",
    "TrialLedgerSummary",
    "TrialRecord",
    "append_trial_record",
    "read_trial_ledger",
]
