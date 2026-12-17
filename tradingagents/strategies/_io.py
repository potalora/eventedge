"""Shared atomic I/O, strict JSON, SQLite, timestamp, and taxonomy primitives.

This module intentionally depends only on the Python standard library so every
layer of EventEdge (config, state, metrics, data_sources, modules, orchestration,
scripts) can share one durable, leak-free implementation without circular imports.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import numbers
import os
from pathlib import Path
import random
import re
import sqlite3
import stat
import tempfile
import time
from typing import Any, Iterator
from urllib.parse import quote


COHORT_HORIZONS: tuple[str, ...] = ("30d", "3m", "6m", "1y")
COHORT_SIZES: tuple[str, ...] = ("5k", "10k", "50k", "100k")
CANONICAL_COHORTS: tuple[str, ...] = tuple(
    f"horizon_{horizon}_size_{size}"
    for horizon in COHORT_HORIZONS
    for size in COHORT_SIZES
)

# Secrets-only .env allowlist: ambient .env can NEVER inject strategy behavior keys
# such as BLOCKED_TICKERS.
SECRET_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_BASE_URL",
        "ALPACA_API_KEY",
        "ALPACA_SECRET_KEY",
        "FINNHUB_API_KEY",
        "FRED_API_KEY",
        "USDA_NASS_API_KEY",
    }
)

CAP_TIERS: tuple[str, ...] = ("micro", "small", "mid", "large", "mega", "etf_or_unknown")
_DEFAULT_MAX_JSON_BYTES = 16 * 1024 * 1024
_ISO_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2}|\d{8})[Tt ]"
    r"(?P<time>\d{2}:\d{2}(?::\d{2}(?:\.(?P<f1>\d+))?)?|\d{4}(?:\d{2}(?:\.(?P<f2>\d+))?)?)"
    r"(?P<tz>[Zz]|[+-]\d{2}(?::?\d{2})?)?$"
)


@dataclass(frozen=True)
class SourceTaxonomy:
    """Explicit Tier-1 / Tier-2 classification of active EventEdge sources."""

    accounting_sources: frozenset[str] = frozenset(
        {
            "alpaca_sip",
            "yfinance_actions_benchmarks",
        }
    )
    strategy_sources: frozenset[str] = frozenset(
        {
            "finnhub",
            "yfinance_research",
            "usaspending",
            "noaa",
            "usda",
            "drought_monitor",
            "cftc",
            "fred",
        }
    )
    optional_enrichment: frozenset[str] = frozenset(
        {
            "yfinance_profile",
        }
    )

    @property
    def all_sources(self) -> frozenset[str]:
        return (
            self.accounting_sources
            | self.strategy_sources
            | self.optional_enrichment
        )

    def tier_for(self, source: str) -> str:
        if source in self.accounting_sources:
            return "tier1_accounting"
        if source in self.strategy_sources:
            return "tier2_strategy"
        if source in self.optional_enrichment:
            return "tier2_optional_enrichment"
        raise KeyError(f"Unknown or retired source: {source!r}")

    def is_tier1(self, source: str) -> bool:
        return source in self.accounting_sources

    def is_tier2(self, source: str) -> bool:
        return (
            source in self.strategy_sources
            or source in self.optional_enrichment
        )

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "accounting_sources": sorted(self.accounting_sources),
            "strategy_sources": sorted(self.strategy_sources),
            "optional_enrichment": sorted(self.optional_enrichment),
        }


SOURCE_TAXONOMY = SourceTaxonomy()


def parse_utc_timestamp(value: str | datetime, *, field_name: str = "timestamp") -> datetime:
    """Parse a timezone-aware ISO-8601 string or datetime into UTC (py3.10 safe)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware (naive datetime rejected)")
        try:
            return value.astimezone(timezone.utc)
        except OverflowError as exc:
            raise ValueError(f"{field_name} out of UTC range: {value!r}") from exc
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty timezone-aware ISO-8601 string")
    match = _ISO_TS_RE.match(value.strip())
    if match is None:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {value!r}")
    tz_raw = match.group("tz")
    if not tz_raw:
        raise ValueError(f"{field_name} must be timezone-aware (naive timestamp rejected): {value!r}")
    d_part, t_part = match.group("date"), match.group("time").split(".", 1)[0]
    if ("-" in d_part) != (":" in t_part):
        raise ValueError(f"{field_name} mixes basic and extended ISO-8601 formats: {value!r}")
    if len(d_part) == 8:
        d_part = f"{d_part[:4]}-{d_part[4:6]}-{d_part[6:8]}"
    if ":" not in t_part:
        t_part = f"{t_part[:2]}:{t_part[2:4]}" + (f":{t_part[4:6]}" if len(t_part) == 6 else "")
    frac = match.group("f1") or match.group("f2")
    frac_norm = f".{frac[:6].ljust(6, '0')}" if frac else ""
    tz_norm = (
        "+00:00"
        if tz_raw in ("Z", "z")
        else (
            f"{tz_raw}:00"
            if len(tz_raw) == 3
            else (f"{tz_raw[:3]}:{tz_raw[3:]}" if len(tz_raw) == 5 else tz_raw)
        )
    )
    try:
        parsed = datetime.fromisoformat(f"{d_part}T{t_part}{frac_norm}{tz_norm}")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware: {value!r}")
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} is not a valid UTC timestamp: {value!r}") from exc


def format_utc_iso(dt: datetime) -> str:
    """Format an aware ``datetime`` as fixed-width ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    if not isinstance(dt, datetime):
        raise ValueError(f"dt must be a timezone-aware datetime, got {type(dt).__name__}")
    u = parse_utc_timestamp(dt, field_name="dt")
    return f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{u.microsecond:06d}Z"


def require_finite_float(value: Any, name: str, *, allow_none: bool = False) -> float | None:
    """Validate *value* is a real finite number (rejecting ``bool``, ``NaN``, ``Inf``)."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must be a finite real number, got None")
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    try:
        num = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite real number, got {value!r}") from None
    if not math.isfinite(num):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    return num


def _parse_text_float(value: Any, *, positive: bool = False) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, bytes, bytearray, Decimal, numbers.Real)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if (math.isfinite(num) and (not positive or num > 0.0)) else None


def classify_cap_tier(market_cap: float | None) -> str:
    """Classify pre-session USD market cap into canonical tiers without imputing 0."""
    val = _parse_text_float(market_cap, positive=True)
    if val is None:
        return "etf_or_unknown"
    for cutoff, label in ((3e8, "micro"), (2e9, "small"), (1e10, "mid"), (2e11, "large")):
        if val < cutoff:
            return label
    return "mega"


def _fsync_directory(directory: Path) -> None:
    """Flush directory entry metadata so os.replace survives power loss."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    dir_fd = os.open(str(directory), flags)
    try:
        os.fsync(dir_fd)
    except OSError:
        # Some virtual filesystems reject fsync on directory descriptors.
        pass
    finally:
        os.close(dir_fd)


def _validate_mode(mode: int) -> int:
    if type(mode) is not int or not 0 <= mode <= 0o7777:
        raise ValueError(f"invalid file mode: {mode!r}")
    return mode


def _validate_busy_timeout(busy_timeout_ms: int) -> int:
    if type(busy_timeout_ms) is not int or busy_timeout_ms < 0:
        raise ValueError(f"busy_timeout_ms must be a non-negative int, got {busy_timeout_ms!r}")
    return busy_timeout_ms


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    mode: int = 0o600,
) -> Path:
    """Atomically write UTF-8 text: temp file + fsync + chmod + os.replace + dir fsync."""
    if not isinstance(content, str):
        raise TypeError("content must be str")
    mode = _validate_mode(mode)
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"refusing atomic write to symlink: {target}")
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        _fsync_directory(parent)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: str | Path,
    payload: Any,
    *,
    mode: int = 0o600,
    indent: int | None = 2,
    sort_keys: bool = True,
) -> Path:
    """Atomically write strict JSON (NaN/Infinity forbidden) with trailing newline."""
    separators = (",", ":") if indent is None else None
    serialized = json.dumps(
        payload,
        indent=indent,
        sort_keys=sort_keys,
        separators=separators,
        ensure_ascii=True,
        allow_nan=False,
    )
    return atomic_write_text(path, serialized + "\n", mode=mode)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_nonstandard_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token!r}")


def _read_regular_file_text(
    path: Path,
    *,
    max_bytes: int,
    reject_symlinks: bool,
) -> str:
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive int")
    abs_path = path.absolute()
    if reject_symlinks and abs_path.is_symlink():
        raise ValueError(f"symlink not permitted: {path}")
    flags = os.O_RDONLY
    if reject_symlinks and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = os.open(str(abs_path), flags)
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"not a regular file: {path}")
            if info.st_size > max_bytes:
                raise ValueError(
                    f"JSON file exceeds max_bytes ({info.st_size} > {max_bytes}): {path}"
                )
            raw = handle.read(max_bytes + 1)
    except OSError:
        raise
    if len(raw) > max_bytes:
        raise ValueError(f"JSON file exceeds max_bytes ({max_bytes}): {path}")
    return raw.decode("utf-8")


def _assert_finite_numbers(root: Any) -> None:
    """Iteratively validate that parsed JSON containers hold only finite floats."""
    stack: list[Any] = [root]
    while stack:
        cur = stack.pop()
        if type(cur) is float:
            if not math.isfinite(cur):
                raise ValueError("non-finite JSON number")
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def loads_json_strict(raw: bytes | str, *, max_bytes: int = _DEFAULT_MAX_JSON_BYTES) -> Any:
    """Parse raw UTF-8 JSON bytes/str, rejecting NaN/Infinity, overflow, deep recursion, and duplicate keys."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive int")
    if isinstance(raw, (bytes, bytearray, memoryview)):
        buf = bytes(raw)
        if len(buf) > max_bytes:
            raise ValueError(f"JSON payload exceeds max_bytes ({max_bytes})")
        try:
            text = buf.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("JSON payload is not valid UTF-8") from exc
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_bytes:
            raise ValueError(f"JSON payload exceeds max_bytes ({max_bytes})")
        text = raw
    else:
        raise TypeError(f"expected bytes or str, got {type(raw).__name__}")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonstandard_constant,
        )
    except RecursionError as exc:
        raise ValueError("JSON payload exceeds maximum nesting depth") from exc
    _assert_finite_numbers(parsed)
    return parsed


def load_json_strict(
    path_or_text: str | Path,
    *,
    max_bytes: int = _DEFAULT_MAX_JSON_BYTES,
    reject_symlinks: bool = True,
) -> Any:
    """Parse JSON from a Path or text string, rejecting duplicate keys and NaN/Inf."""
    if isinstance(path_or_text, os.PathLike):
        text = _read_regular_file_text(
            Path(path_or_text),
            max_bytes=max_bytes,
            reject_symlinks=reject_symlinks,
        )
    elif isinstance(path_or_text, str):
        stripped = path_or_text.lstrip()
        if stripped.startswith(("{", "[")):
            if len(path_or_text.encode("utf-8")) > max_bytes:
                raise ValueError(f"JSON text exceeds max_bytes ({max_bytes})")
            text = path_or_text
        elif "\n" not in path_or_text and os.path.lexists(path_or_text):
            text = _read_regular_file_text(
                Path(path_or_text),
                max_bytes=max_bytes,
                reject_symlinks=reject_symlinks,
            )
        else:
            if len(path_or_text.encode("utf-8")) > max_bytes:
                raise ValueError(f"JSON text exceeds max_bytes ({max_bytes})")
            text = path_or_text
    else:
        raise TypeError(f"expected str or PathLike, got {type(path_or_text).__name__}")

    parsed = json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_nonstandard_constant,
    )
    _assert_finite_numbers(parsed)
    return parsed


def _is_transient_sqlite_lock(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (5, 6):  # SQLITE_BUSY, SQLITE_LOCKED
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _configure_writable_wal(conn: sqlite3.Connection, timeout_ms: int) -> None:
    """Switch a writable SQLite DB to WAL (if not already WAL) with deadline-bounded lock retry.

    Simultaneous opens on a brand-new SQLite file can hit an instant DELETE->WAL
    SHARED-to-EXCLUSIVE upgrade deadlock that bypasses ``busy_timeout``.
    """
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    attempt = 0
    clamped = False
    current_bt = timeout_ms
    try:
        while True:
            attempt += 1
            try:
                probe_start = time.monotonic()
                row = conn.execute("PRAGMA journal_mode").fetchone()
                cur_mode = str(row[0]).strip().lower() if row is not None else ""
                if cur_mode != "wal":
                    if timeout_ms > 0:
                        now_t = time.monotonic()
                        if now_t - probe_start >= 0.001:
                            wal_rem_ms = max(0, min(timeout_ms, int((deadline - now_t) * 1000.0)))
                            if wal_rem_ms < current_bt:
                                conn.execute(f"PRAGMA busy_timeout={wal_rem_ms}")
                                current_bt = wal_rem_ms
                                clamped = True
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
                conn.execute("PRAGMA synchronous=FULL")
                return
            except sqlite3.OperationalError as exc:
                if timeout_ms <= 0 or not _is_transient_sqlite_lock(exc):
                    raise
                remaining = deadline - time.monotonic()
                base = min(0.04, 0.01 * attempt)
                delay = min(0.08, base * (1.0 + random.random()))
                if remaining <= 0.0 or delay >= remaining:
                    raise
                time.sleep(delay)
                after_sleep = deadline - time.monotonic()
                if after_sleep <= 0.0:
                    raise
                clamped_ms = max(1, min(timeout_ms, int(after_sleep * 1000.0)))
                if clamped_ms < current_bt:
                    conn.execute(f"PRAGMA busy_timeout={clamped_ms}")
                    current_bt = clamped_ms
                    clamped = True
    finally:
        if clamped:
            try:
                conn.execute(f"PRAGMA busy_timeout={timeout_ms}")
            except sqlite3.Error:
                pass


def connect_sqlite(
    path: str | Path,
    *,
    readonly: bool = False,
    busy_timeout_ms: int = 10000,
    immutable: bool = False,
    isolation_level: str | None = "",
) -> sqlite3.Connection:
    """Open and configure one hardened SQLite connection (caller owns closing)."""
    timeout_ms = _validate_busy_timeout(busy_timeout_ms)
    timeout_s = timeout_ms / 1000.0
    target = Path(path)

    if readonly:
        if not target.is_file():
            raise FileNotFoundError(target)
        encoded = quote(str(target.resolve()), safe="/")
        suffix = "&immutable=1" if immutable else ""
        conn = sqlite3.connect(
            f"file:{encoded}?mode=ro{suffix}",
            uri=True,
            timeout=timeout_s,
            isolation_level=isolation_level,
        )
    else:
        if immutable:
            raise ValueError("immutable=True requires readonly=True")
        if target.is_symlink():
            raise ValueError(f"refusing to open symlink SQLite database for write: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(target),
            timeout=timeout_s,
            isolation_level=isolation_level,
        )

    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        else:
            _configure_writable_wal(conn, timeout_ms)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def open_sqlite(
    path: str | Path,
    *,
    readonly: bool = False,
    busy_timeout_ms: int = 10000,
    immutable: bool = False,
    isolation_level: str | None = "",
) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with guaranteed closing() and hardened pragmas.

    Read-write mode enforces WAL, foreign_keys=ON, synchronous=FULL, and
    busy_timeout. Read-only mode opens with URI mode=ro and query_only=ON.
    """
    conn = connect_sqlite(
        path,
        readonly=readonly,
        busy_timeout_ms=busy_timeout_ms,
        immutable=immutable,
        isolation_level=isolation_level,
    )
    with closing(conn):
        if readonly:
            yield conn
        else:
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
            else:
                if conn.in_transaction:
                    conn.commit()


def snapshot_sqlite(
    src: str | Path,
    dst: str | Path,
    *,
    busy_timeout_ms: int = 10000,
    mode: int = 0o600,
) -> Path:
    """Create a crash-safe SQLite snapshot via sqlite3.Connection.backup().

    Works safely even while WAL writers are active on ``src``.
    """
    mode = _validate_mode(mode)
    timeout_ms = _validate_busy_timeout(busy_timeout_ms)
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_file():
        raise FileNotFoundError(src_path)
    if dst_path.is_symlink():
        raise ValueError(f"refusing to write snapshot to symlink: {dst_path}")
    if dst_path.exists() and src_path.resolve() == dst_path.resolve():
        raise ValueError("snapshot src and dst must refer to distinct files")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst_path.parent),
        prefix=f".{dst_path.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with open_sqlite(src_path, readonly=True, busy_timeout_ms=timeout_ms) as src_conn:
            with closing(
                sqlite3.connect(str(tmp_path), timeout=timeout_ms / 1000.0)
            ) as dst_conn:
                src_conn.backup(dst_conn)
                dst_conn.commit()
        # Flush backup bytes before atomic rename.
        sync_fd = os.open(str(tmp_path), os.O_RDONLY)
        try:
            os.fsync(sync_fd)
        finally:
            os.close(sync_fd)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst_path)
        _fsync_directory(dst_path.parent)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return dst_path


__all__ = [
    "CAP_TIERS",
    "COHORT_HORIZONS",
    "COHORT_SIZES",
    "CANONICAL_COHORTS",
    "SECRET_ENV_ALLOWLIST",
    "SOURCE_TAXONOMY",
    "SourceTaxonomy",
    "atomic_write_text",
    "atomic_write_json",
    "classify_cap_tier",
    "connect_sqlite",
    "format_utc_iso",
    "load_json_strict",
    "loads_json_strict",
    "open_sqlite",
    "parse_utc_timestamp",
    "require_finite_float",
    "snapshot_sqlite",
]
