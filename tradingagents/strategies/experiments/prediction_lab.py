"""Standalone forward-only prediction-market paper lab (decoupled from equities).

Stores snapshots, forecasts, 1h/24h CLV observations, and binary resolutions in
a standalone ``prediction_lab.sqlite3`` (exact 5 tables, schema v2 with
``INTEGER`` UTC epoch-μs ``*_us`` columns, WAL/FK/FULL via ``_io.open_sqlite``).
Enforces Tier-1 DB isolation via ``_common.assert_not_tier1_db``, Python and
SQLite-trigger forward-only & append-only guards (including post-close and
post-resolution CLV upper bounds), duplicate forecast rejection, conflicting
snapshot detection, executable-side ``edge_vs_book``, and ``stats.summarize_sample``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Mapping, Sequence

from tradingagents.strategies.data_sources.prediction_markets import (
    DEFAULT_MAX_PAGES,
    MAX_RESPONSE_BYTES,
    VALID_VENUES,
    PredictionMarketQuote,
    _build_validated_book,
    fetch_all_prediction_markets,
)
from tradingagents.strategies.experiments._common import (
    FORBIDDEN_DB_BASENAMES,
    SQLITE_MAGIC,
    TIER1_FORBIDDEN_TABLES,
    assert_not_tier1_db,
    assert_sqlite_quick_check,
    classify_sqlite_error,
    fmt_num,
    format_utc_iso,
    from_epoch_us,
    parse_utc_timestamp,
    read_file_header,
    require_finite_float,
    to_epoch_us,
    write_report_files,
)
from tradingagents.strategies.experiments.stats import summarize_sample
from tradingagents.strategies.orchestration._io import open_sqlite
from tradingagents.strategies.state.generation_db import effective_immutable

SCHEMA_VERSION: int = 2
DEFAULT_LOG_LOSS_EPS: float = 1e-6
VALID_SIDES: frozenset[str] = frozenset({"yes", "no"})
VALID_CLV_HORIZONS: tuple[int, ...] = (1, 24)
LAB_TABLES: frozenset[str] = frozenset(
    {"schema_metadata", "market_snapshots", "forecasts", "clv_observations", "resolutions"}
)
_APPEND_TABLES: tuple[str, ...] = ("forecasts", "clv_observations", "resolutions")
_ROWID_GUARD_TABLES: tuple[str, ...] = ("market_snapshots", *_APPEND_TABLES)
_EXPECTED_TRIGGERS: frozenset[str] = frozenset({
    "trg_snapshots_referenced_immutable", "trg_snapshots_referenced_no_delete",
    "trg_snapshots_no_replace", "trg_snapshots_no_replace_update",
    "trg_forecasts_forward_only", "trg_clv_forward_only",
    *(f"trg_{t}_{s}" for t in _ROWID_GUARD_TABLES for s in ("no_rowid_replace", "positive_rowid")),
    *(f"trg_{t}_{s}" for t in _APPEND_TABLES for s in ("immutable", "no_delete", "no_replace")),
})
DEFAULT_LAB_THRESHOLDS: dict[str, Any] = {
    "min_resolved_forecasts": 50, "min_clv_observations": 30,
    "min_bss_vs_mid": 0.02, "min_clv_mean": 0.005, "alpha": 0.05,
    "log_loss_eps": DEFAULT_LOG_LOSS_EPS,
}
_US_PER_HOUR, _US_PER_24H = 3_600_000_000, 86_400_000_000
_MIN_EPOCH_US: int = to_epoch_us(datetime.min.replace(tzinfo=timezone.utc))
_MAX_EPOCH_US: int = to_epoch_us(datetime.max.replace(tzinfo=timezone.utc))
_ROUND_DIGITS: int = 10
_SNAPSHOT_COMPARE_COLS: tuple[str, ...] = (
    "yes_bid", "yes_ask", "yes_mid", "spread", "last_price", "close_time_us",
)


class ForwardOnlyViolationError(ValueError):
    """Raised whenever a forecast or CLV observation violates causal ordering."""


def _us_chk(col: str, *, null: bool = False) -> str:
    expr = f"(typeof({col}) = 'integer' AND {col} BETWEEN {_MIN_EPOCH_US} AND {_MAX_EPOCH_US})"
    return f"({col} IS NULL OR {expr})" if null else expr


def _rng_chk(col: str, lo: float = 0.0, hi: float = 1.0, *, null: bool = False) -> str:
    expr = (
        f"(typeof({col}) IN ('integer', 'real') AND {col} >= {lo} AND {col} <= {hi} "
        f"AND {col} > -9e999 AND {col} < 9e999)"
    )
    return f"({col} IS NULL OR {expr})" if null else expr


def _nonneg_chk(col: str, *, null: bool = True) -> str:
    expr = f"(typeof({col}) IN ('integer', 'real') AND {col} >= 0.0 AND {col} < 9e999)"
    return f"({col} IS NULL OR {expr})" if null else expr


_SNAP_REF_TRIGGERS: tuple[str, ...] = tuple(
    f"CREATE TRIGGER IF NOT EXISTS trg_snapshots_referenced_{sfx} BEFORE {act} ON market_snapshots "
    "WHEN EXISTS (SELECT 1 FROM forecasts f WHERE f.snapshot_id = OLD.snapshot_id) "
    "OR EXISTS (SELECT 1 FROM clv_observations c WHERE c.ref_snapshot_id = OLD.snapshot_id) "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: referenced snapshot is immutable'); END"
    for sfx, act in (("immutable", "UPDATE"), ("no_delete", "DELETE"))
)
_SNAP_CONFLICT_PRED: str = (
    "("
    "    (s.venue = NEW.venue AND s.market_id = NEW.market_id AND s.observed_at_us = NEW.observed_at_us) "
    "    OR (NEW.snapshot_id IS NOT NULL AND s.snapshot_id = NEW.snapshot_id)"
    ") AND ("
    "    EXISTS (SELECT 1 FROM forecasts f WHERE f.snapshot_id = s.snapshot_id) "
    "    OR EXISTS (SELECT 1 FROM clv_observations c WHERE c.ref_snapshot_id = s.snapshot_id) "
    "    OR s.venue IS NOT NEW.venue OR s.market_id IS NOT NEW.market_id "
    "    OR s.title IS NOT NEW.title OR s.topic IS NOT NEW.topic "
    "    OR s.yes_bid IS NOT NEW.yes_bid OR s.yes_ask IS NOT NEW.yes_ask "
    "    OR s.yes_mid IS NOT NEW.yes_mid OR s.spread IS NOT NEW.spread "
    "    OR s.last_price IS NOT NEW.last_price OR s.volume IS NOT NEW.volume "
    "    OR s.open_interest IS NOT NEW.open_interest OR s.status IS NOT NEW.status "
    "    OR s.observed_at_us IS NOT NEW.observed_at_us OR s.close_time_us IS NOT NEW.close_time_us"
    ")"
)
_SNAP_NO_REPLACE_TRIGGER: str = (
    "CREATE TRIGGER IF NOT EXISTS trg_snapshots_no_replace BEFORE INSERT ON market_snapshots "
    f"WHEN EXISTS (SELECT 1 FROM market_snapshots s WHERE {_SNAP_CONFLICT_PRED}) "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: referenced or conflicting snapshot cannot be replaced'); END"
)
_SNAP_NO_REPLACE_UPDATE_TRIGGER: str = (
    "CREATE TRIGGER IF NOT EXISTS trg_snapshots_no_replace_update BEFORE UPDATE ON market_snapshots "
    "WHEN NEW.snapshot_id IS NULL OR NEW.snapshot_id < 1 OR NEW.rowid < 1 "
    f"OR EXISTS (SELECT 1 FROM market_snapshots s WHERE s.snapshot_id != OLD.snapshot_id AND ({_SNAP_CONFLICT_PRED})) "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: invalid, referenced, or conflicting snapshot update'); END"
)
_APPEND_ONLY_TRIGGERS: tuple[str, ...] = tuple(
    f"CREATE TRIGGER IF NOT EXISTS trg_{tbl}_{sfx} BEFORE {act} ON {tbl} "
    f"BEGIN SELECT RAISE(ABORT, 'forward_only: {tbl} are append-only'); END"
    for tbl in _APPEND_TABLES for sfx, act in (("immutable", "UPDATE"), ("no_delete", "DELETE"))
)
def _make_rowid_guard_triggers(tables: Sequence[str]) -> tuple[str, ...]:
    """Generate uniform positive-rowid BEFORE/AFTER INSERT triggers for every lab data table."""
    stmts: list[str] = []
    for tbl in tables:
        dup = f" OR EXISTS (SELECT 1 FROM {tbl} WHERE rowid = NEW.rowid)" if tbl in _APPEND_TABLES else ""
        stmts.extend((
            f"CREATE TRIGGER IF NOT EXISTS trg_{tbl}_no_rowid_replace BEFORE INSERT ON {tbl} "
            f"WHEN NEW.rowid < -1 OR NEW.rowid = 0{dup} "
            f"BEGIN SELECT RAISE(ABORT, 'forward_only: rowid guard in {tbl}'); END",
            f"CREATE TRIGGER IF NOT EXISTS trg_{tbl}_positive_rowid AFTER INSERT ON {tbl} "
            f"WHEN NEW.rowid < 1 "
            f"BEGIN SELECT RAISE(ABORT, 'forward_only: non-positive rowid in {tbl}'); END",
        ))
    return tuple(stmts)


_APPEND_NO_REPLACE_TRIGGERS: tuple[str, ...] = (
    "CREATE TRIGGER IF NOT EXISTS trg_forecasts_no_replace BEFORE INSERT ON forecasts "
    "WHEN EXISTS ("
    "    SELECT 1 FROM forecasts "
    "    WHERE (snapshot_id = NEW.snapshot_id AND model_id = NEW.model_id AND side = NEW.side) "
    "       OR (NEW.forecast_id IS NOT NULL AND forecast_id = NEW.forecast_id)"
    ") "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: append-only duplicate in forecasts'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_clv_observations_no_replace BEFORE INSERT ON clv_observations "
    "WHEN EXISTS ("
    "    SELECT 1 FROM clv_observations "
    "    WHERE (forecast_id = NEW.forecast_id AND horizon_hours = NEW.horizon_hours) "
    "       OR (NEW.clv_id IS NOT NULL AND clv_id = NEW.clv_id)"
    ") "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: append-only duplicate in clv_observations'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_resolutions_no_replace BEFORE INSERT ON resolutions "
    "WHEN EXISTS ("
    "    SELECT 1 FROM resolutions "
    "    WHERE (venue = NEW.venue AND market_id = NEW.market_id) "
    "       OR (NEW.resolution_id IS NOT NULL AND resolution_id = NEW.resolution_id)"
    ") "
    "BEGIN SELECT RAISE(ABORT, 'forward_only: append-only duplicate in resolutions'); END",
    *_make_rowid_guard_triggers(_ROWID_GUARD_TABLES),
)
_DDL_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS schema_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id INTEGER PRIMARY KEY CHECK (snapshot_id >= 1),
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    title TEXT NOT NULL, topic TEXT,
    yes_bid REAL CHECK {_rng_chk('yes_bid', null=True)},
    yes_ask REAL CHECK {_rng_chk('yes_ask', null=True)},
    yes_mid REAL NOT NULL CHECK {_rng_chk('yes_mid')},
    spread REAL CHECK {_rng_chk('spread', null=True)},
    last_price REAL CHECK {_rng_chk('last_price', null=True)},
    volume REAL CHECK {_nonneg_chk('volume')},
    open_interest REAL CHECK {_nonneg_chk('open_interest')},
    status TEXT NOT NULL DEFAULT 'open',
    observed_at_us INTEGER NOT NULL CHECK {_us_chk('observed_at_us')},
    close_time_us INTEGER CHECK {_us_chk('close_time_us', null=True)},
    CHECK (yes_bid IS NULL OR yes_ask IS NULL OR yes_bid <= yes_ask),
    UNIQUE (venue, market_id, observed_at_us)
)""",
    "CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup ON market_snapshots (venue, market_id, observed_at_us)",
    f"""CREATE TABLE IF NOT EXISTS forecasts (
    forecast_id INTEGER PRIMARY KEY CHECK (forecast_id >= 1),
    snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(snapshot_id) ON DELETE RESTRICT,
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    model_id TEXT NOT NULL CHECK (length(trim(model_id)) > 0),
    side TEXT NOT NULL CHECK (side IN ('yes', 'no')),
    p_model REAL NOT NULL CHECK {_rng_chk('p_model')},
    yes_bid REAL CHECK {_rng_chk('yes_bid', null=True)},
    yes_ask REAL CHECK {_rng_chk('yes_ask', null=True)},
    yes_mid REAL NOT NULL CHECK {_rng_chk('yes_mid')},
    edge_vs_book REAL NOT NULL CHECK {_rng_chk('edge_vs_book', -1.0, 1.0)},
    edge_vs_mid REAL NOT NULL CHECK {_rng_chk('edge_vs_mid', -1.0, 1.0)},
    snapshot_observed_at_us INTEGER NOT NULL CHECK {_us_chk('snapshot_observed_at_us')},
    close_time_us INTEGER NOT NULL CHECK {_us_chk('close_time_us')},
    created_at_us INTEGER NOT NULL CHECK {_us_chk('created_at_us')},
    rationale TEXT,
    CHECK (snapshot_observed_at_us <= created_at_us),
    CHECK (created_at_us < close_time_us),
    CHECK ((side = 'yes' AND yes_ask IS NOT NULL) OR (side = 'no' AND yes_bid IS NOT NULL)),
    UNIQUE (snapshot_id, model_id, side)
)""",
    "CREATE INDEX IF NOT EXISTS idx_forecasts_market ON forecasts (venue, market_id, created_at_us)",
    "CREATE INDEX IF NOT EXISTS idx_forecasts_model ON forecasts (model_id, created_at_us)",
    f"""CREATE TABLE IF NOT EXISTS clv_observations (
    clv_id INTEGER PRIMARY KEY CHECK (clv_id >= 1),
    forecast_id INTEGER NOT NULL REFERENCES forecasts(forecast_id) ON DELETE RESTRICT,
    ref_snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(snapshot_id) ON DELETE RESTRICT,
    horizon_hours INTEGER NOT NULL CHECK (horizon_hours IN (1, 24)),
    forecast_created_at_us INTEGER NOT NULL CHECK {_us_chk('forecast_created_at_us')},
    ref_observed_at_us INTEGER NOT NULL CHECK {_us_chk('ref_observed_at_us')},
    entry_yes_mid REAL NOT NULL CHECK {_rng_chk('entry_yes_mid')},
    ref_yes_mid REAL NOT NULL CHECK {_rng_chk('ref_yes_mid')},
    entry_book_price REAL NOT NULL CHECK {_rng_chk('entry_book_price')},
    clv_vs_mid REAL NOT NULL CHECK {_rng_chk('clv_vs_mid', -1.0, 1.0)},
    clv_vs_book REAL NOT NULL CHECK {_rng_chk('clv_vs_book', -1.0, 1.0)},
    CHECK (ref_observed_at_us > forecast_created_at_us),
    UNIQUE (forecast_id, horizon_hours)
)""",
    "CREATE INDEX IF NOT EXISTS idx_clv_horizon ON clv_observations (horizon_hours, forecast_id)",
    f"""CREATE TABLE IF NOT EXISTS resolutions (
    resolution_id INTEGER PRIMARY KEY CHECK (resolution_id >= 1),
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    outcome INTEGER NOT NULL CHECK (outcome IN (0, 1)),
    resolved_at_us INTEGER NOT NULL CHECK {_us_chk('resolved_at_us')},
    source TEXT,
    UNIQUE (venue, market_id)
)""",
    *_SNAP_REF_TRIGGERS,
    _SNAP_NO_REPLACE_TRIGGER,
    _SNAP_NO_REPLACE_UPDATE_TRIGGER,
    *_APPEND_ONLY_TRIGGERS,
    *_APPEND_NO_REPLACE_TRIGGERS,
    f"""CREATE TRIGGER IF NOT EXISTS trg_forecasts_forward_only BEFORE INSERT ON forecasts
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM market_snapshots s
        WHERE s.snapshot_id = NEW.snapshot_id AND s.venue = NEW.venue AND s.market_id = NEW.market_id
          AND s.observed_at_us = NEW.snapshot_observed_at_us AND s.close_time_us IS NOT NULL
          AND s.close_time_us = NEW.close_time_us
    ) THEN RAISE(ABORT, 'forward_only: snapshot mismatch or missing close_time') END;
    SELECT CASE WHEN NEW.created_at_us < NEW.snapshot_observed_at_us
        THEN RAISE(ABORT, 'forward_only: created_at precedes snapshot observed_at') END;
    SELECT CASE WHEN NEW.created_at_us >= NEW.close_time_us
        THEN RAISE(ABORT, 'forward_only: created_at at or after close_time') END;
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM resolutions r
        WHERE r.venue = NEW.venue AND r.market_id = NEW.market_id AND r.resolved_at_us <= NEW.created_at_us
    ) THEN RAISE(ABORT, 'forward_only: market already resolved at or before created_at') END;
END""",
    f"""CREATE TRIGGER IF NOT EXISTS trg_clv_forward_only BEFORE INSERT ON clv_observations
BEGIN
    SELECT CASE WHEN NOT ({_us_chk('NEW.forecast_created_at_us')} AND {_us_chk('NEW.ref_observed_at_us')})
        THEN RAISE(ABORT, 'forward_only: invalid epoch_us timestamp') END;
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM forecasts f JOIN market_snapshots s ON s.snapshot_id = NEW.ref_snapshot_id
        WHERE f.forecast_id = NEW.forecast_id AND f.venue = s.venue AND f.market_id = s.market_id
          AND f.created_at_us = NEW.forecast_created_at_us AND s.observed_at_us = NEW.ref_observed_at_us
    ) THEN RAISE(ABORT, 'forward_only: clv forecast/snapshot mismatch') END;
    SELECT CASE WHEN (NEW.ref_observed_at_us - NEW.forecast_created_at_us) < (
        CASE NEW.horizon_hours WHEN 1 THEN {_US_PER_HOUR} ELSE {_US_PER_24H} END
    ) THEN RAISE(ABORT, 'forward_only: ref_snapshot precedes forecast created_at + horizon_hours') END;
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM forecasts f WHERE f.forecast_id = NEW.forecast_id AND NEW.ref_observed_at_us >= f.close_time_us
    ) THEN RAISE(ABORT, 'forward_only: ref_snapshot at or after close_time') END;
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM forecasts f JOIN resolutions r ON r.venue = f.venue AND r.market_id = f.market_id
        WHERE f.forecast_id = NEW.forecast_id AND NEW.ref_observed_at_us >= r.resolved_at_us
    ) THEN RAISE(ABORT, 'forward_only: ref_snapshot at or after resolution') END;
END""",
)


def _inspect_lab_schema(
    conn: sqlite3.Connection, label: Path, *, quick_check: bool = True
) -> tuple[bool, set[str]]:
    try:
        rows = conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')").fetchall()
        tables = {
            name
            for r in rows
            if r["type"] == "table"
            and not (name := str(r["name"]).lower()).startswith("sqlite_")
        }
        views = sorted({str(r["name"]).lower() for r in rows if r["type"] == "view"})
        triggers = {str(r["name"]) for r in rows if r["type"] == "trigger"}
        if not tables and not views:
            if quick_check:
                assert_sqlite_quick_check(conn, label, label="SQLite database")
            return False, triggers
        missing = sorted(LAB_TABLES - tables)
        extra = sorted(tables - LAB_TABLES)
        if missing or extra or views:
            parts = (
                ([f"missing {missing}"] if missing else [])
                + ([f"unexpected {extra}"] if extra else [])
                + ([f"unexpected views {views}"] if views else [])
            )
            raise ValueError(f"incompatible prediction_lab schema in {label}: {', '.join(parts)}")
        if quick_check:
            assert_sqlite_quick_check(conn, label, label="SQLite database")
        row = conn.execute("SELECT value FROM schema_metadata WHERE key = 'schema_version'").fetchone()
    except sqlite3.DatabaseError as exc:
        raise classify_sqlite_error(exc, label, label="SQLite database") from exc
    ver = str(row["value"]) if row is not None else None
    if ver != str(SCHEMA_VERSION):
        raise ValueError(f"unsupported prediction_lab schema_version {ver!r} in {label}; expected {SCHEMA_VERSION}")
    return True, triggers


def _validate_path_and_size(db_path: str | Path, *, readonly: bool = False) -> tuple[Path, int | None]:
    # reject_symlink=False lets assert_not_tier1_db report Tier-1 symlink targets first.
    raw = assert_not_tier1_db(db_path, reject_symlink=False)
    if not readonly and raw.is_symlink():
        raise ValueError(f"refusing to open symlink SQLite database for write: {raw}")
    resolved = raw.resolve(strict=False)
    if not os.path.lexists(str(resolved)):
        return raw, None
    size, header = read_file_header(resolved, len(SQLITE_MAGIC), reject_symlink=False)
    if size > 0 and header != SQLITE_MAGIC:
        raise ValueError(f"prediction_lab path is not a SQLite database: {raw}")
    return raw, size


def validate_lab_db_path(db_path: str | Path, *, readonly: bool = False) -> Path:
    """Reject ``generation.sqlite3`` (raw or symlink target), non-SQLite files, and Tier-1 DBs."""
    return _validate_path_and_size(db_path, readonly=readonly)[0]


@contextmanager
def _open_lab_ro(target: Path) -> Iterator[tuple[sqlite3.Connection, bool]]:
    resolved = target.resolve(strict=False)
    try:
        with open_sqlite(
            target, readonly=True, immutable=effective_immutable(resolved, True), isolation_level=None
        ) as conn:
            ready, _ = _inspect_lab_schema(conn, target)
            yield conn, ready
    except sqlite3.DatabaseError as exc:
        raise classify_sqlite_error(exc, target, label="SQLite database") from exc


@contextmanager
def _open_lab_db(db_path: str | Path, *, readonly: bool = False, init_schema: bool = True) -> Iterator[sqlite3.Connection]:
    target, file_size = _validate_path_and_size(db_path, readonly=readonly)
    if readonly:
        with _open_lab_ro(target) as (conn, _):
            yield conn
        return
    preflight_checked = False
    if file_size is not None and file_size > 0:
        with _open_lab_ro(target):
            pass
        preflight_checked = True
    try:
        with open_sqlite(target, readonly=False, isolation_level=None) as conn:
            conn.execute("PRAGMA recursive_triggers = ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                ready, triggers = _inspect_lab_schema(conn, target, quick_check=not preflight_checked)
                if init_schema and (not ready or not _EXPECTED_TRIGGERS.issubset(triggers)):
                    for stmt in _DDL_STATEMENTS:
                        conn.execute(stmt)
                    if not ready:
                        now_utc = format_utc_iso(datetime.now(timezone.utc))
                        conn.executemany(
                            "INSERT OR IGNORE INTO schema_metadata (key, value) VALUES (?, ?)",
                            (("schema_version", str(SCHEMA_VERSION)), ("kind", "prediction_lab"), ("created_at", now_utc)),
                        )
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT")
    except sqlite3.IntegrityError:
        raise
    except sqlite3.DatabaseError as exc:
        raise classify_sqlite_error(exc, target, label="SQLite database") from exc


def init_prediction_lab_db(db_path: str | Path) -> Path:
    """Validate DB isolation and initialize the standalone 5-table schema v2."""
    with _open_lab_db(db_path, readonly=False, init_schema=True):
        pass
    return Path(db_path).expanduser().resolve()


def _req_venue(value: Any) -> str:
    if not isinstance(value, str) or value.strip().lower() not in VALID_VENUES:
        raise ValueError(f"venue must be one of {sorted(VALID_VENUES)}, got {value!r}")
    return value.strip().lower()


def _req_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _req_pos_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _req_range(value: Any, name: str, *, lo: float = 0.0, hi: float | None = 1.0, strict: bool = False) -> float:
    try:
        num = require_finite_float(value, name)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    assert num is not None
    if ((num <= lo) if strict else (num < lo)) or (hi is not None and ((num >= hi) if strict else (num > hi))):
        raise ValueError(f"{name} out of valid range [{lo}, {hi}], got {value!r}")
    return num


def _row_with_iso(row: sqlite3.Row, *us_cols: str) -> dict[str, Any]:
    out = dict(row)
    for col in us_cols:
        val = out.pop(col)
        out[col[:-3]] = None if val is None else from_epoch_us(int(val), field_name=col)
    return out


def _insert_row(conn: sqlite3.Connection, sql: str, params: Sequence[Any], *, duplicate_msg: str | None = None) -> int:
    try:
        return int(conn.execute(sql, params).lastrowid)
    except sqlite3.IntegrityError as exc:
        msg = str(exc)
        if duplicate_msg and ("append-only duplicate" in msg or "UNIQUE" in msg.upper()):
            raise ValueError(duplicate_msg) from None
        if "forward_only:" in msg:
            raise ForwardOnlyViolationError(msg) from None
        raise


def _coerce_snapshot_row(item: PredictionMarketQuote | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, PredictionMarketQuote):
        raw: Mapping[str, Any] = asdict(item)
    elif isinstance(item, Mapping):
        raw = item
    else:
        raise ValueError("snapshot item must be a PredictionMarketQuote or mapping")
    venue, market_id = _req_venue(raw.get("venue")), _req_str(raw.get("market_id"), "market_id")
    yes_bid = None if raw.get("yes_bid") is None else round(_req_range(raw.get("yes_bid"), "yes_bid"), _ROUND_DIGITS)
    yes_ask = None if raw.get("yes_ask") is None else round(_req_range(raw.get("yes_ask"), "yes_ask"), _ROUND_DIGITS)
    raw_mid = None if raw.get("yes_mid") is None else round(_req_range(raw.get("yes_mid"), "yes_mid"), _ROUND_DIGITS)
    last_px = None if raw.get("last_price") is None else round(_req_range(raw.get("last_price"), "last_price"), _ROUND_DIGITS)
    try:
        yes_bid, yes_ask, yes_mid, spread = _build_validated_book(yes_bid, yes_ask, midpoint=raw_mid, last_price=last_px)
    except ValueError as exc:
        raise ValueError(f"{str(exc).replace('midpoint', 'yes_mid')} for {venue}:{market_id}") from None
    raw_close = raw.get("close_time")
    close_us = to_epoch_us(raw_close, field_name="close_time") if raw_close is not None and not (isinstance(raw_close, str) and not raw_close.strip()) else None
    return {
        "venue": venue, "market_id": market_id,
        "title": raw["title"].strip() if isinstance(raw.get("title"), str) and raw["title"].strip() else market_id,
        "topic": raw["topic"].strip().lower() if isinstance(raw.get("topic"), str) and raw["topic"].strip() else None,
        "yes_bid": yes_bid, "yes_ask": yes_ask, "yes_mid": yes_mid, "spread": spread, "last_price": last_px,
        "volume": None if raw.get("volume") is None else _req_range(raw.get("volume"), "volume", hi=None),
        "open_interest": None if raw.get("open_interest") is None else _req_range(raw.get("open_interest"), "open_interest", hi=None),
        "status": raw["status"].strip().lower() if isinstance(raw.get("status"), str) and raw["status"].strip() else "open",
        "observed_at_us": to_epoch_us(raw.get("observed_at"), field_name="observed_at"),  # type: ignore[arg-type]
        "close_time_us": close_us,
    }


def snapshot_markets(
    db_path: str | Path, quotes: Sequence[PredictionMarketQuote | Mapping[str, Any]] | None = None,
    *, venue: str = "all", client: Any = None, observed_at: str | datetime | None = None,
    enrich_clob: bool = True, filter_mapped_only: bool = True, series_ticker: str | None = None,
    limit: int = 100, max_pages: int = DEFAULT_MAX_PAGES, max_bytes: int = MAX_RESPONSE_BYTES, timeout: float = 15.0,
) -> dict[str, Any]:
    """Persist validated snapshots; allow identical idempotent repeats, reject conflicting ones."""
    default_obs = format_utc_iso(
        datetime.now(timezone.utc)
        if observed_at is None
        else parse_utc_timestamp(observed_at, field_name="observed_at")
    )
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    if quotes is None:
        v_norm = str(venue).strip().lower()
        venues: tuple[str, ...] = ("kalshi", "polymarket") if v_norm == "all" else (_req_venue(v_norm),)
        batch = fetch_all_prediction_markets(
            venues=venues, enrich_clob=enrich_clob, filter_mapped_only=filter_mapped_only,
            series_ticker=series_ticker, observed_at=default_obs, limit=limit,
            max_pages=max_pages, timeout=timeout, max_bytes=max_bytes, client=client,
        )
        rows = [_coerce_snapshot_row(q) for q in batch.quotes]
        rejections, errors, venues_used = list(batch.rejections), list(batch.errors), list(batch.venues)
    else:
        rows = [_coerce_snapshot_row(item) for item in quotes]
        venues_used = sorted({r["venue"] for r in rows})

    inserted = duplicates = 0
    snapshot_ids: list[int] = []
    with _open_lab_db(db_path, readonly=False) as conn:
        for row in rows:
            existing = conn.execute(
                "SELECT snapshot_id, yes_bid, yes_ask, yes_mid, spread, last_price, close_time_us "
                "FROM market_snapshots WHERE venue = ? AND market_id = ? AND observed_at_us = ?",
                (row["venue"], row["market_id"], row["observed_at_us"]),
            ).fetchone()
            if existing is not None:
                if diffs := [c for c in _SNAPSHOT_COMPARE_COLS if existing[c] != row[c]]:
                    raise ValueError(f"conflicting duplicate snapshot for {row['venue']}:{row['market_id']} at {from_epoch_us(row['observed_at_us'])}: {diffs}")
                duplicates += 1
                snapshot_ids.append(int(existing["snapshot_id"]))
                continue
            cur = conn.execute(
                "INSERT INTO market_snapshots (venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, "
                "last_price, volume, open_interest, status, observed_at_us, close_time_us) VALUES "
                "(:venue, :market_id, :title, :topic, :yes_bid, :yes_ask, :yes_mid, :spread, "
                ":last_price, :volume, :open_interest, :status, :observed_at_us, :close_time_us)", row,
            )
            inserted += 1
            snapshot_ids.append(int(cur.lastrowid))
    return {
        "inserted_count": inserted, "duplicate_count": duplicates, "rejected_count": len(rejections),
        "snapshot_ids": snapshot_ids, "rejections": rejections, "errors": errors, "venues": venues_used,
    }


def record_forecast(
    db_path: str | Path, *, snapshot_id: int, model_id: str, side: str,
    p_model: float, created_at: str | datetime, rationale: str | None = None,
) -> dict[str, Any]:
    """Record a unique forward-only binary YES/NO forecast with executable-side edge."""
    sid, model_clean = _req_pos_int(snapshot_id, "snapshot_id"), _req_str(model_id, "model_id")
    if not isinstance(side, str) or side.strip().lower() not in VALID_SIDES:
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    side_norm, p_val = side.strip().lower(), _req_range(p_model, "p_model")
    created_us = to_epoch_us(created_at, field_name="created_at")
    with _open_lab_db(db_path, readonly=False) as conn:
        snap = conn.execute("SELECT * FROM market_snapshots WHERE snapshot_id = ?", (sid,)).fetchone()
        if snap is None:
            raise ValueError(f"unknown snapshot_id: {sid}")
        snap_obs_us, close_raw = int(snap["observed_at_us"]), snap["close_time_us"]
        if close_raw is None:
            raise ForwardOnlyViolationError(f"snapshot {sid} is missing close_time")
        close_us = int(close_raw)
        if created_us < snap_obs_us:
            raise ForwardOnlyViolationError(f"created_at ({from_epoch_us(created_us)}) precedes snapshot observed_at ({from_epoch_us(snap_obs_us)})")
        if created_us >= close_us:
            raise ForwardOnlyViolationError(f"created_at ({from_epoch_us(created_us)}) is at or after close_time ({from_epoch_us(close_us)})")
        prior = conn.execute("SELECT resolved_at_us FROM resolutions WHERE venue = ? AND market_id = ? AND resolved_at_us <= ?", (snap["venue"], snap["market_id"], created_us)).fetchone()
        if prior is not None:
            raise ForwardOnlyViolationError(f"market {snap['venue']}:{snap['market_id']} already resolved at {from_epoch_us(int(prior['resolved_at_us']))} <= {from_epoch_us(created_us)}")
        yes_bid, yes_ask, yes_mid = snap["yes_bid"], snap["yes_ask"], float(snap["yes_mid"])
        if side_norm == "yes":
            if yes_ask is None:
                raise ValueError(f"snapshot {sid} missing yes_ask for side='yes'")
            edge_book, edge_mid = round(p_val - float(yes_ask), _ROUND_DIGITS), round(p_val - yes_mid, _ROUND_DIGITS)
        else:
            if yes_bid is None:
                raise ValueError(f"snapshot {sid} missing yes_bid for side='no'")
            edge_book, edge_mid = round(float(yes_bid) - p_val, _ROUND_DIGITS), round(yes_mid - p_val, _ROUND_DIGITS)
        fid = _insert_row(
            conn,
            "INSERT INTO forecasts (snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
            "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us, rationale) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, snap["venue"], snap["market_id"], model_clean, side_norm, p_val, yes_bid, yes_ask, yes_mid, edge_book, edge_mid, snap_obs_us, close_us, created_us, rationale),
            duplicate_msg=f"duplicate forecast already recorded for snapshot {sid}, model {model_clean!r}, side {side_norm!r}",
        )
        return _row_with_iso(conn.execute("SELECT * FROM forecasts WHERE forecast_id = ?", (fid,)).fetchone(), "snapshot_observed_at_us", "close_time_us", "created_at_us")


def record_clv(db_path: str | Path, *, forecast_id: int, ref_snapshot_id: int, horizon_hours: int) -> dict[str, Any]:
    """Record a 1h or 24h pre-close, pre-resolution post-forecast CLV observation."""
    fid, rsid = _req_pos_int(forecast_id, "forecast_id"), _req_pos_int(ref_snapshot_id, "ref_snapshot_id")
    if type(horizon_hours) is not int or horizon_hours not in VALID_CLV_HORIZONS:
        raise ValueError(f"horizon_hours must be one of {VALID_CLV_HORIZONS}, got {horizon_hours!r}")
    with _open_lab_db(db_path, readonly=False) as conn:
        fc = conn.execute("SELECT * FROM forecasts WHERE forecast_id = ?", (fid,)).fetchone()
        if fc is None:
            raise ValueError(f"unknown forecast_id: {fid}")
        ref = conn.execute("SELECT * FROM market_snapshots WHERE snapshot_id = ?", (rsid,)).fetchone()
        if ref is None:
            raise ValueError(f"unknown ref_snapshot_id: {rsid}")
        if (fc["venue"], fc["market_id"]) != (ref["venue"], ref["market_id"]):
            raise ValueError(f"ref_snapshot market {ref['venue']}:{ref['market_id']} does not match forecast market {fc['venue']}:{fc['market_id']}")
        fc_us, ref_us, close_us = int(fc["created_at_us"]), int(ref["observed_at_us"]), int(fc["close_time_us"])
        min_ref_us = fc_us + (_US_PER_HOUR if horizon_hours == 1 else _US_PER_24H)
        if ref_us < min_ref_us:
            bound = from_epoch_us(min_ref_us) if min_ref_us <= _MAX_EPOCH_US else f"overflow>{from_epoch_us(_MAX_EPOCH_US)}"
            raise ForwardOnlyViolationError(f"ref_snapshot ({from_epoch_us(ref_us)}) precedes created_at + {horizon_hours}h ({bound})")
        if ref_us >= close_us:
            raise ForwardOnlyViolationError(f"ref_snapshot ({from_epoch_us(ref_us)}) is at or after close_time ({from_epoch_us(close_us)})")
        res = conn.execute("SELECT resolved_at_us FROM resolutions WHERE venue = ? AND market_id = ? AND resolved_at_us <= ?", (fc["venue"], fc["market_id"], ref_us)).fetchone()
        if res is not None:
            raise ForwardOnlyViolationError(f"ref_snapshot ({from_epoch_us(ref_us)}) is at or after market resolution ({from_epoch_us(int(res['resolved_at_us']))})")
        entry_mid, ref_mid = float(fc["yes_mid"]), float(ref["yes_mid"])
        if fc["side"] == "yes":
            entry_book = float(fc["yes_ask"])
            clv_mid, clv_book = round(ref_mid - entry_mid, _ROUND_DIGITS), round(ref_mid - entry_book, _ROUND_DIGITS)
        else:
            entry_book = float(fc["yes_bid"])
            clv_mid, clv_book = round(entry_mid - ref_mid, _ROUND_DIGITS), round(entry_book - ref_mid, _ROUND_DIGITS)
        cid = _insert_row(
            conn,
            "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
            "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fid, rsid, horizon_hours, fc_us, ref_us, entry_mid, ref_mid, entry_book, clv_mid, clv_book),
            duplicate_msg=f"CLV observation already recorded for forecast {fid} at {horizon_hours}h",
        )
        return _row_with_iso(conn.execute("SELECT * FROM clv_observations WHERE clv_id = ?", (cid,)).fetchone(), "forecast_created_at_us", "ref_observed_at_us")


def record_resolution(
    db_path: str | Path, *, venue: str, market_id: str, outcome: int | bool,
    resolved_at: str | datetime, source: str | None = None,
) -> dict[str, Any]:
    """Record an append-only binary market resolution (``outcome`` in ``{0, 1}`` or ``bool``)."""
    v_norm, m_clean = _req_venue(venue), _req_str(market_id, "market_id")
    if isinstance(outcome, bool) or (type(outcome) is int and outcome in (0, 1)):
        out_int = int(outcome)
    else:
        raise ValueError(f"outcome must be 0, 1, or bool, got {outcome!r}")
    res_us = to_epoch_us(resolved_at, field_name="resolved_at")
    with _open_lab_db(db_path, readonly=False) as conn:
        rid = _insert_row(
            conn, "INSERT INTO resolutions (venue, market_id, outcome, resolved_at_us, source) VALUES (?, ?, ?, ?, ?)",
            (v_norm, m_clean, out_int, res_us, source), duplicate_msg=f"resolution already recorded for {v_norm}:{m_clean}",
        )
        return _row_with_iso(conn.execute("SELECT * FROM resolutions WHERE resolution_id = ?", (rid,)).fetchone(), "resolved_at_us")


def _summarize_series(values: Sequence[float], *, n_resamples: int, seed: int, alpha: float, min_n: int | None = None, label: str = "metric") -> dict[str, Any]:
    s = summarize_sample(values, alpha=alpha, seed=seed, n_resamples=n_resamples)
    n, ci = s["n"], s["bootstrap_ci"] or {}
    status, limiter = (
        ("no_data", f"no_{label}_observations") if n == 0
        else ("low_sample", f"{label}_n_below_threshold({n}<{min_n})") if (min_n is not None and n < min_n)
        else (s["status"], s["limiter"]) if s["limiter"] == "numeric_overflow"
        else ("ok", "none")
    )
    return {
        "n": n, "mean": s["mean"], "median": s["median"], "std": s["std"],
        "positive_rate": s["hit_rate"], "t_stat": s["t_stat"], "p_value": s["p_value"],
        "ci_lower": ci.get("lower"), "ci_upper": ci.get("upper"), "std_error": ci.get("std_error"),
        "noise_floor_95": s["noise_floor"], "status": status, "limiter": limiter,
    }


def _log_loss(preds: Sequence[float], outcomes: Sequence[int], eps: float) -> float:
    return sum(-(y * math.log(min(max(p, eps), 1.0 - eps)) + (1 - y) * math.log(1.0 - min(max(p, eps), 1.0 - eps))) for p, y in zip(preds, outcomes)) / float(len(preds))


def _calibration_buckets(preds: Sequence[float], outcomes: Sequence[int], n_buckets: int) -> tuple[list[dict[str, Any]], float | None]:
    grouped: list[tuple[list[float], list[int]]] = [([], []) for _ in range(n_buckets)]
    for p, y in zip(preds, outcomes):
        idx = min(n_buckets - 1, int(p * n_buckets))
        grouped[idx][0].append(p)
        grouped[idx][1].append(y)
    total, ece_acc, buckets = len(preds), 0.0, []
    for idx, (bp, by) in enumerate(grouped):
        cnt = len(bp)
        mean_p, emp = (sum(bp) / float(cnt) if cnt else None), (sum(by) / float(cnt) if cnt else None)
        gap = (mean_p - emp) if (mean_p is not None and emp is not None) else None
        if gap is not None:
            ece_acc += (cnt / float(total)) * abs(gap)
        buckets.append({
            "bucket_index": idx, "lower": round(idx / float(n_buckets), 6), "upper": round((idx + 1) / float(n_buckets), 6),
            "count": cnt, "mean_pred": mean_p, "empirical_rate": emp, "calibration_gap": gap,
        })
    return buckets, (ece_acc if total else None)


def _score_resolved_forecasts(rows: Sequence[sqlite3.Row], *, n_buckets: int, n_resamples: int, seed: int, alpha: float, eps: float) -> tuple[dict[str, Any], list[dict[str, Any]], float | None, list[str]]:
    min_res, n_res = DEFAULT_LAB_THRESHOLDS["min_resolved_forecasts"], len(rows)
    if n_res == 0:
        gain = _summarize_series([], n_resamples=n_resamples, seed=seed, alpha=alpha, min_n=min_res, label="resolved")
        buckets, _ = _calibration_buckets([], [], n_buckets)
        return ({
            "n_resolved": 0, "brier_score": None, "baseline_brier_mid": None, "baseline_brier_book": None,
            "bss_vs_mid": None, "bss_vs_book": None, "brier_gain_vs_mid": gain,
            "log_loss": None, "baseline_log_loss_mid": None, "baseline_log_loss_book": None, "log_loss_eps": eps, "ece": None,
        }, buckets, None, ["no_resolved_forecasts"])
    preds, mids = [float(r["p_model"]) for r in rows], [float(r["yes_mid"]) for r in rows]
    books = [float(r["yes_ask"]) if r["side"] == "yes" else float(r["yes_bid"]) for r in rows]
    outcomes = [int(r["outcome"]) for r in rows]
    m_se, mid_se = [(p - y) ** 2 for p, y in zip(preds, outcomes)], [(m - y) ** 2 for m, y in zip(mids, outcomes)]
    b_model, b_mid = sum(m_se) / float(n_res), sum(mid_se) / float(n_res)
    b_book = sum((b - y) ** 2 for b, y in zip(books, outcomes)) / float(n_res)
    limiters = (["baseline_brier_mid_zero"] if b_mid == 0.0 else []) + (["baseline_brier_book_zero"] if b_book == 0.0 else []) + ([f"resolved_n_below_threshold({n_res}<{min_res})"] if n_res < min_res else [])
    buckets, ece = _calibration_buckets(preds, outcomes, n_buckets)
    gain = _summarize_series([m - p for m, p in zip(mid_se, m_se)], n_resamples=n_resamples, seed=seed, alpha=alpha, min_n=min_res, label="resolved_brier_gain")
    return ({
        "n_resolved": n_res, "brier_score": b_model, "baseline_brier_mid": b_mid, "baseline_brier_book": b_book,
        "bss_vs_mid": (1.0 - b_model / b_mid) if b_mid > 0.0 else None, "bss_vs_book": (1.0 - b_model / b_book) if b_book > 0.0 else None,
        "brier_gain_vs_mid": gain, "log_loss": _log_loss(preds, outcomes, eps),
        "baseline_log_loss_mid": _log_loss(mids, outcomes, eps), "baseline_log_loss_book": _log_loss(books, outcomes, eps),
        "log_loss_eps": eps, "ece": ece,
    }, buckets, 1.0 / (2.0 * math.sqrt(n_res)), limiters)


def _score_clv_horizons(clv_rows: Sequence[sqlite3.Row], *, n_resamples: int, seed: int, alpha: float) -> tuple[dict[str, dict[str, Any]], list[str]]:
    min_clv, out, limiters = DEFAULT_LAB_THRESHOLDS["min_clv_observations"], {}, []
    for h in VALID_CLV_HORIZONS:
        key = f"{h}h"
        summary = _summarize_series([float(r["clv_vs_mid"]) for r in clv_rows if int(r["horizon_hours"]) == h], n_resamples=n_resamples, seed=seed + h, alpha=alpha, min_n=min_clv, label=f"clv_{key}")
        summary["vs_book"] = _summarize_series([float(r["clv_vs_book"]) for r in clv_rows if int(r["horizon_hours"]) == h], n_resamples=n_resamples, seed=seed + h + 100, alpha=alpha, min_n=min_clv, label=f"clv_{key}_book")
        if summary["limiter"] != "none":
            limiters.append(summary["limiter"])
        out[key] = summary
    return out, limiters


def score_prediction_lab(
    db_path: str | Path, *, model_id: str | None = None, venue: str | None = None,
    n_buckets: int = 10, n_resamples: int = 1000, seed: int = 0,
    alpha: float = 0.05, log_loss_eps: float = DEFAULT_LOG_LOSS_EPS,
) -> dict[str, Any]:
    """Read-only probabilistic, CLV, edge, and calibration scoring report (empty DB safe)."""
    if type(n_buckets) is not int or not (2 <= n_buckets <= 20):
        raise ValueError(f"n_buckets must be an int in [2, 20], got {n_buckets!r}")
    if type(n_resamples) is not int or n_resamples < 1:
        raise ValueError(f"n_resamples must be an int >= 1, got {n_resamples!r}")
    if type(seed) is not int:
        raise ValueError(f"seed must be an int, got {seed!r}")
    alpha_f = _req_range(alpha, "alpha", lo=0.0, hi=1.0, strict=True)
    eps_f = _req_range(log_loss_eps, "log_loss_eps", lo=0.0, hi=0.5, strict=True)
    v_filter, m_filter = (_req_venue(venue) if venue is not None else None), (_req_str(model_id, "model_id") if model_id is not None else None)
    clauses = (["f.model_id = ?"] if m_filter else []) + (["f.venue = ?"] if v_filter else [])
    params = ([m_filter] if m_filter else []) + ([v_filter] if v_filter else [])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    v_where, v_params = (" WHERE venue = ?", (v_filter,)) if v_filter else ("", ())

    target, file_size = _validate_path_and_size(db_path, readonly=True)
    snap_count = res_count = 0
    forecasts: list[sqlite3.Row] = []
    clv_rows: list[sqlite3.Row] = []
    uninitialized = file_size is None or file_size == 0
    if not uninitialized:
        with _open_lab_ro(target) as (conn, ready):
            if not ready:
                uninitialized = True
            else:
                snap_count = int(conn.execute(f"SELECT COUNT(*) FROM market_snapshots{v_where}", v_params).fetchone()[0])
                res_count = int(conn.execute(f"SELECT COUNT(*) FROM resolutions{v_where}", v_params).fetchone()[0])
                forecasts = conn.execute(
                    f"SELECT f.*, r.outcome, r.resolved_at_us FROM forecasts f "
                    f"LEFT JOIN resolutions r ON r.venue = f.venue AND r.market_id = f.market_id "
                    f"{where_sql} ORDER BY f.created_at_us, f.forecast_id", params,
                ).fetchall()
                clv_rows = conn.execute(
                    f"SELECT c.forecast_id, c.horizon_hours, c.ref_observed_at_us, c.clv_vs_mid, c.clv_vs_book, "
                    f"f.close_time_us, r.resolved_at_us FROM clv_observations c "
                    f"JOIN forecasts f ON f.forecast_id = c.forecast_id "
                    f"LEFT JOIN resolutions r ON r.venue = f.venue AND r.market_id = f.market_id "
                    f"{where_sql} ORDER BY c.clv_id", params,
                ).fetchall()

    excluded_ids = {int(r["forecast_id"]) for r in forecasts if r["outcome"] is not None and int(r["resolved_at_us"]) <= int(r["created_at_us"])}
    valid_forecasts = [r for r in forecasts if int(r["forecast_id"]) not in excluded_ids]
    cand_clv = [r for r in clv_rows if int(r["forecast_id"]) not in excluded_ids]
    valid_clv = [r for r in cand_clv if int(r["ref_observed_at_us"]) < int(r["close_time_us"]) and (r["resolved_at_us"] is None or int(r["ref_observed_at_us"]) < int(r["resolved_at_us"]))]
    excluded, excluded_clv = len(excluded_ids), len(cand_clv) - len(valid_clv)
    eligible = [r for r in valid_forecasts if r["outcome"] is not None]
    prob_scoring, buckets, prob_nf, res_limiters = _score_resolved_forecasts(eligible, n_buckets=n_buckets, n_resamples=n_resamples, seed=seed, alpha=alpha_f, eps=eps_f)
    clv_out, clv_limiters = _score_clv_horizons(valid_clv, n_resamples=n_resamples, seed=seed, alpha=alpha_f)
    edge_book = _summarize_series([float(r["edge_vs_book"]) for r in valid_forecasts], n_resamples=n_resamples, seed=seed + 201, alpha=alpha_f, label="edge_vs_book")
    edge_mid = _summarize_series([float(r["edge_vs_mid"]) for r in valid_forecasts], n_resamples=n_resamples, seed=seed + 202, alpha=alpha_f, label="edge_vs_mid")
    min_res, min_clv = DEFAULT_LAB_THRESHOLDS["min_resolved_forecasts"], DEFAULT_LAB_THRESHOLDS["min_clv_observations"]
    status = "no_data" if not valid_forecasts else ("ok" if len(eligible) >= min_res and clv_out["24h"]["n"] >= min_clv else "low_sample")
    limiters = (["uninitialized_lab_db"] if uninitialized else []) + ([f"excluded_post_resolution_forecasts({excluded})"] if excluded else []) + ([f"excluded_post_resolution_clv({excluded_clv})"] if excluded_clv else []) + res_limiters + clv_limiters
    disclosures = [
        f"Standalone paper lab isolated from Tier-1 generation.sqlite3; resolved_n={len(eligible)} (threshold>={min_res}), clv_1h_n={clv_out['1h']['n']}, clv_24h_n={clv_out['24h']['n']} (threshold>={min_clv}).",
        f"BSS = 1 - Brier_model / Brier_baseline (None when baseline Brier == 0); log-loss clips to [{eps_f:g}, 1 - {eps_f:g}].",
    ] + ([f"Excluded {excluded} forecast(s) with resolved_at <= created_at."] if excluded else []) + ([f"Excluded {excluded_clv} CLV observation(s) at or after close_time/resolution."] if excluded_clv else [])
    return {
        "schema_version": SCHEMA_VERSION, "status": status, "filters": {"model_id": m_filter, "venue": v_filter},
        "thresholds": {**DEFAULT_LAB_THRESHOLDS, "alpha": alpha_f, "log_loss_eps": eps_f},
        "counts": {
            "snapshots": snap_count, "forecasts": len(forecasts), "resolved_forecasts": len(eligible),
            "unresolved_forecasts": len(forecasts) - len(eligible) - excluded,
            "excluded_post_resolution_forecasts": excluded, "excluded_post_resolution_clv": excluded_clv,
            "clv_1h": clv_out["1h"]["n"], "clv_24h": clv_out["24h"]["n"], "resolutions": res_count,
        },
        "probability_scoring": prob_scoring, "edge": {"edge_vs_book": edge_book, "edge_vs_mid": edge_mid},
        "clv": clv_out, "calibration_buckets": buckets,
        "noise_floor": {
            "binomial_prob_se": prob_nf, "brier_gain_95": prob_scoring["brier_gain_vs_mid"]["noise_floor_95"],
            "clv_1h_95": clv_out["1h"]["noise_floor_95"], "clv_24h_95": clv_out["24h"]["noise_floor_95"],
        },
        "limiters": limiters, "disclosures": disclosures,
    }


def format_prediction_lab_json(report: Mapping[str, Any], *, indent: int | None = 2) -> str:
    """Serialize a strict JSON report (``allow_nan=False``)."""
    return json.dumps(report, indent=indent, sort_keys=True, separators=(",", ":") if indent is None else None, ensure_ascii=True, allow_nan=False)


def format_prediction_lab_markdown(report: Mapping[str, Any]) -> str:
    """Render a compact Markdown scorecard with noise-floor disclosures."""
    c, ps, edge, clv = report["counts"], report["probability_scoring"], report["edge"], report["clv"]
    lines = [
        f"# Prediction Lab Scorecard (`status={report['status']}`)", "",
        f"- **Snapshots:** {c['snapshots']} | **Forecasts:** {c['forecasts']} | **Resolved:** {c['resolved_forecasts']} | **CLV 1h/24h:** {c['clv_1h']}/{c['clv_24h']}",
        "", "## Probability & Edge Scoring", "| Metric | Value | Baseline (Mid) | Baseline (Book) |", "|---|---:|---:|---:|",
        f"| Brier Score | {fmt_num(ps['brier_score'])} | {fmt_num(ps['baseline_brier_mid'])} | {fmt_num(ps['baseline_brier_book'])} |",
        f"| Brier Skill Score (BSS) | n/a | {fmt_num(ps['bss_vs_mid'])} | {fmt_num(ps['bss_vs_book'])} |",
        f"| Log-Loss (eps={ps['log_loss_eps']:g}) | {fmt_num(ps['log_loss'])} | {fmt_num(ps['baseline_log_loss_mid'])} | {fmt_num(ps['baseline_log_loss_book'])} |",
        f"| Expected Calibration Error | {fmt_num(ps['ece'])} | n/a | n/a |", "",
        "| Series | n | Mean | Median | Pos Rate | t-stat | p-value | 95% Boot CI |", "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for label, s in (("edge_vs_book", edge["edge_vs_book"]), ("edge_vs_mid", edge["edge_vs_mid"]), ("clv_1h (vs mid)", clv["1h"]), ("clv_24h (vs mid)", clv["24h"])):
        ci_txt = "n/a" if s["ci_lower"] is None else f"[{fmt_num(s['ci_lower'])}, {fmt_num(s['ci_upper'])}]"
        lines.append(f"| {label} | {s['n']} | {fmt_num(s['mean'])} | {fmt_num(s['median'])} | {fmt_num(s['positive_rate'], 3)} | {fmt_num(s['t_stat'], 3)} | {fmt_num(s['p_value'], 4)} | {ci_txt} |")
    if non_empty := [b for b in report["calibration_buckets"] if b["count"] > 0]:
        lines.extend(["", "## Calibration Buckets (Non-Empty)", "| Range | n | Mean Pred | Empirical Rate | Gap |", "|---|---:|---:|---:|---:|"])
        lines.extend(f"| [{b['lower']:.2f}, {b['upper']:.2f}] | {b['count']} | {fmt_num(b['mean_pred'])} | {fmt_num(b['empirical_rate'])} | {fmt_num(b['calibration_gap'])} |" for b in non_empty)
    if report["limiters"]:
        lines.extend(["", f"- **Limiters:** {', '.join(report['limiters'])}"])
    lines.extend(f"- **Disclosure:** {d}" for d in report["disclosures"])
    return "\n".join(lines) + "\n"


def write_prediction_lab_report(out_dir: str | Path, report: Mapping[str, Any], *, stem: str = "prediction_lab", mode: int = 0o600) -> dict[str, str]:
    """Atomically write ``<stem>.json`` and ``<stem>.md`` via ``_common.write_report_files``."""
    return write_report_files(out_dir, stem, report, format_prediction_lab_markdown(report), mode=mode)


__all__ = [
    "DEFAULT_LAB_THRESHOLDS", "DEFAULT_LOG_LOSS_EPS", "FORBIDDEN_DB_BASENAMES", "LAB_TABLES",
    "SCHEMA_VERSION", "TIER1_FORBIDDEN_TABLES", "VALID_CLV_HORIZONS", "VALID_SIDES",
    "ForwardOnlyViolationError", "format_prediction_lab_json", "format_prediction_lab_markdown",
    "init_prediction_lab_db", "record_clv", "record_forecast", "record_resolution",
    "score_prediction_lab", "snapshot_markets", "validate_lab_db_path", "write_prediction_lab_report",
]
