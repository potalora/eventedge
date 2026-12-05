"""Standalone forward-only prediction-market paper lab (decoupled from equities).

Stores snapshots, forecasts, 1h/24h CLV observations, and binary resolutions in
a standalone ``prediction_lab.sqlite3`` (5 tables, WAL/FK/FULL via
``_io.open_sqlite``). Enforces Tier-1 DB isolation (raw + resolved symlink
basename check + ``sqlite_master`` inspection), canonical fixed-width UTC
ISO-8601 timestamps, Python + SQLite-trigger forward-only guards, executable-
side ``edge_vs_book``, and scoring via ``experiments.stats``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
from typing import Any, Iterator, Mapping, Sequence

from tradingagents.strategies.data_sources.prediction_markets import (
    MAX_RESPONSE_BYTES,
    VALID_VENUES,
    PredictionMarketQuote,
    fetch_all_prediction_markets,
    normalize_utc_timestamp,
    parse_utc_timestamp,
)
from tradingagents.strategies.experiments.stats import bootstrap_ci, ttest_1samp
from tradingagents.strategies.orchestration._io import open_sqlite

SCHEMA_VERSION: int = 1
DEFAULT_LOG_LOSS_EPS: float = 1e-6
VALID_SIDES: frozenset[str] = frozenset({"yes", "no"})
VALID_CLV_HORIZONS: tuple[int, ...] = (1, 24)
FORBIDDEN_DB_BASENAMES: frozenset[str] = frozenset({"generation.sqlite3"})
TIER1_FORBIDDEN_TABLES: frozenset[str] = frozenset(
    {"lots", "fills", "order_intents", "account_snapshots"}
)
LAB_TABLES: frozenset[str] = frozenset(
    {"schema_metadata", "market_snapshots", "forecasts", "clv_observations", "resolutions"}
)
_EXPECTED_TRIGGERS: frozenset[str] = frozenset(
    {
        "trg_snapshots_referenced_immutable",
        "trg_forecasts_forward_only",
        "trg_forecasts_immutable",
        "trg_clv_forward_only",
        "trg_clv_immutable",
    }
)
DEFAULT_LAB_THRESHOLDS: dict[str, Any] = {
    "min_resolved_forecasts": 50,
    "min_clv_observations": 30,
    "min_bss_vs_mid": 0.02,
    "min_clv_mean": 0.005,
    "alpha": 0.05,
    "log_loss_eps": DEFAULT_LOG_LOSS_EPS,
}
_UTC_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z"
_ROUND_DIGITS: int = 10


class ForwardOnlyViolationError(ValueError):
    """Raised whenever a forecast or CLV observation violates causal ordering."""


def _utc_check(col: str, *, nullable: bool = False) -> str:
    expr = f"(length({col}) = 27 AND {col} GLOB '{_UTC_GLOB}')"
    return f"({col} IS NULL OR {expr})" if nullable else expr


_SCHEMA_DDL = f"""
CREATE TABLE IF NOT EXISTS schema_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    title TEXT NOT NULL, topic TEXT,
    yes_bid REAL CHECK (yes_bid IS NULL OR (yes_bid >= 0.0 AND yes_bid <= 1.0)),
    yes_ask REAL CHECK (yes_ask IS NULL OR (yes_ask >= 0.0 AND yes_ask <= 1.0)),
    yes_mid REAL NOT NULL CHECK (yes_mid >= 0.0 AND yes_mid <= 1.0),
    spread REAL CHECK (spread IS NULL OR (spread >= 0.0 AND spread <= 1.0)),
    last_price REAL CHECK (last_price IS NULL OR (last_price >= 0.0 AND last_price <= 1.0)),
    volume REAL CHECK (volume IS NULL OR volume >= 0.0),
    open_interest REAL CHECK (open_interest IS NULL OR open_interest >= 0.0),
    status TEXT NOT NULL DEFAULT 'open',
    observed_at TEXT NOT NULL CHECK {_utc_check('observed_at')},
    close_time TEXT CHECK {_utc_check('close_time', nullable=True)},
    CHECK (yes_bid IS NULL OR yes_ask IS NULL OR yes_bid <= yes_ask),
    UNIQUE (venue, market_id, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_market_snapshots_lookup ON market_snapshots (venue, market_id, observed_at);
CREATE TABLE IF NOT EXISTS forecasts (
    forecast_id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(snapshot_id) ON DELETE RESTRICT,
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    model_id TEXT NOT NULL CHECK (length(trim(model_id)) > 0),
    side TEXT NOT NULL CHECK (side IN ('yes', 'no')),
    p_model REAL NOT NULL CHECK (p_model >= 0.0 AND p_model <= 1.0),
    yes_bid REAL CHECK (yes_bid IS NULL OR (yes_bid >= 0.0 AND yes_bid <= 1.0)),
    yes_ask REAL CHECK (yes_ask IS NULL OR (yes_ask >= 0.0 AND yes_ask <= 1.0)),
    yes_mid REAL NOT NULL CHECK (yes_mid >= 0.0 AND yes_mid <= 1.0),
    edge_vs_book REAL NOT NULL CHECK (edge_vs_book >= -1.0 AND edge_vs_book <= 1.0),
    edge_vs_mid REAL NOT NULL CHECK (edge_vs_mid >= -1.0 AND edge_vs_mid <= 1.0),
    snapshot_observed_at TEXT NOT NULL CHECK {_utc_check('snapshot_observed_at')},
    close_time TEXT NOT NULL CHECK {_utc_check('close_time')},
    created_at TEXT NOT NULL CHECK {_utc_check('created_at')},
    rationale TEXT,
    CHECK (snapshot_observed_at <= created_at),
    CHECK (created_at < close_time),
    CHECK ((side = 'yes' AND yes_ask IS NOT NULL) OR (side = 'no' AND yes_bid IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_forecasts_market ON forecasts (venue, market_id, created_at);
CREATE INDEX IF NOT EXISTS idx_forecasts_model ON forecasts (model_id, created_at);
CREATE TABLE IF NOT EXISTS clv_observations (
    clv_id INTEGER PRIMARY KEY,
    forecast_id INTEGER NOT NULL REFERENCES forecasts(forecast_id) ON DELETE RESTRICT,
    ref_snapshot_id INTEGER NOT NULL REFERENCES market_snapshots(snapshot_id) ON DELETE RESTRICT,
    horizon_hours INTEGER NOT NULL CHECK (horizon_hours IN (1, 24)),
    forecast_created_at TEXT NOT NULL CHECK {_utc_check('forecast_created_at')},
    ref_observed_at TEXT NOT NULL CHECK {_utc_check('ref_observed_at')},
    entry_yes_mid REAL NOT NULL CHECK (entry_yes_mid >= 0.0 AND entry_yes_mid <= 1.0),
    ref_yes_mid REAL NOT NULL CHECK (ref_yes_mid >= 0.0 AND ref_yes_mid <= 1.0),
    entry_book_price REAL NOT NULL CHECK (entry_book_price >= 0.0 AND entry_book_price <= 1.0),
    clv_vs_mid REAL NOT NULL CHECK (clv_vs_mid >= -1.0 AND clv_vs_mid <= 1.0),
    clv_vs_book REAL NOT NULL CHECK (clv_vs_book >= -1.0 AND clv_vs_book <= 1.0),
    CHECK (ref_observed_at > forecast_created_at),
    UNIQUE (forecast_id, horizon_hours)
);
CREATE INDEX IF NOT EXISTS idx_clv_horizon ON clv_observations (horizon_hours, forecast_id);
CREATE TABLE IF NOT EXISTS resolutions (
    resolution_id INTEGER PRIMARY KEY,
    venue TEXT NOT NULL CHECK (venue IN ('kalshi', 'polymarket')),
    market_id TEXT NOT NULL CHECK (length(trim(market_id)) > 0),
    outcome INTEGER NOT NULL CHECK (outcome IN (0, 1)),
    resolved_at TEXT NOT NULL CHECK {_utc_check('resolved_at')},
    source TEXT,
    UNIQUE (venue, market_id)
);
CREATE TRIGGER IF NOT EXISTS trg_snapshots_referenced_immutable
BEFORE UPDATE ON market_snapshots
WHEN EXISTS (SELECT 1 FROM forecasts f WHERE f.snapshot_id = OLD.snapshot_id)
  OR EXISTS (SELECT 1 FROM clv_observations c WHERE c.ref_snapshot_id = OLD.snapshot_id)
BEGIN SELECT RAISE(ABORT, 'forward_only: referenced snapshot is immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_forecasts_forward_only
BEFORE INSERT ON forecasts
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM market_snapshots s
        WHERE s.snapshot_id = NEW.snapshot_id AND s.venue = NEW.venue AND s.market_id = NEW.market_id
          AND s.observed_at = NEW.snapshot_observed_at AND s.close_time IS NOT NULL AND s.close_time = NEW.close_time
    ) THEN RAISE(ABORT, 'forward_only: snapshot mismatch or missing close_time') END;
    SELECT CASE WHEN NEW.created_at < NEW.snapshot_observed_at
        THEN RAISE(ABORT, 'forward_only: created_at precedes snapshot observed_at') END;
    SELECT CASE WHEN NEW.created_at >= NEW.close_time
        THEN RAISE(ABORT, 'forward_only: created_at at or after close_time') END;
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM resolutions r
        WHERE r.venue = NEW.venue AND r.market_id = NEW.market_id AND r.resolved_at <= NEW.created_at
    ) THEN RAISE(ABORT, 'forward_only: market already resolved at or before created_at') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_forecasts_immutable
BEFORE UPDATE ON forecasts
BEGIN SELECT RAISE(ABORT, 'forward_only: forecasts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_clv_forward_only
BEFORE INSERT ON clv_observations
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM forecasts f JOIN market_snapshots s ON s.snapshot_id = NEW.ref_snapshot_id
        WHERE f.forecast_id = NEW.forecast_id AND f.venue = s.venue AND f.market_id = s.market_id
          AND f.created_at = NEW.forecast_created_at AND s.observed_at = NEW.ref_observed_at
    ) THEN RAISE(ABORT, 'forward_only: clv forecast/snapshot mismatch') END;
    SELECT CASE WHEN NEW.ref_observed_at < (
        replace(datetime(substr(NEW.forecast_created_at, 1, 19), '+' || NEW.horizon_hours || ' hours'), ' ', 'T')
        || substr(NEW.forecast_created_at, 20)
    ) THEN RAISE(ABORT, 'forward_only: ref_snapshot precedes forecast created_at + horizon_hours') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_clv_immutable
BEFORE UPDATE ON clv_observations
BEGIN SELECT RAISE(ABORT, 'forward_only: clv_observations are append-only'); END;
"""


def _inspect_schema(conn: sqlite3.Connection, label: Path) -> tuple[set[str], set[str]]:
    rows = conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')").fetchall()
    tables_views = {str(r["name"]).lower() for r in rows if r["type"] in ("table", "view")}
    overlap = sorted(tables_views & TIER1_FORBIDDEN_TABLES)
    if overlap:
        raise ValueError(f"refusing to open database containing Tier-1 equity tables {overlap}: {label}")
    triggers = {str(r["name"]) for r in rows if r["type"] == "trigger"}
    return tables_views, triggers


def validate_lab_db_path(db_path: str | Path, *, readonly: bool = False) -> Path:
    """Reject ``generation.sqlite3`` (raw or symlink target) and Tier-1 equity DBs."""
    text = str(db_path).strip()
    if not text or text == ":memory:" or text.startswith("file:"):
        raise ValueError(f"prediction_lab requires a regular file path, got {db_path!r}")
    raw = Path(db_path).expanduser()
    resolved = raw.resolve()
    if raw.name.lower() in FORBIDDEN_DB_BASENAMES or resolved.name.lower() in FORBIDDEN_DB_BASENAMES:
        raise ValueError(f"refusing to use Tier-1 filename {resolved.name!r} for prediction_lab: {raw}")
    if not readonly and raw.is_symlink():
        raise ValueError(f"refusing to open symlink SQLite database for write: {raw}")
    if resolved.exists():
        if not resolved.is_file():
            raise ValueError(f"prediction_lab path is not a regular file: {resolved}")
        with open_sqlite(resolved, readonly=True) as probe:
            _inspect_schema(probe, resolved)
    return raw


@contextmanager
def _open_lab_db(db_path: str | Path, *, readonly: bool = False, init_schema: bool = True) -> Iterator[sqlite3.Connection]:
    target = validate_lab_db_path(db_path, readonly=readonly)
    with open_sqlite(target, readonly=readonly) as conn:
        tables_views, triggers = _inspect_schema(conn, target)
        if not readonly and init_schema and not (LAB_TABLES.issubset(tables_views) and _EXPECTED_TRIGGERS.issubset(triggers)):
            conn.executescript(_SCHEMA_DDL)
            now_utc = normalize_utc_timestamp(datetime.now(timezone.utc), field_name="created_at")
            conn.executemany(
                "INSERT OR IGNORE INTO schema_metadata (key, value) VALUES (?, ?)",
                (("schema_version", str(SCHEMA_VERSION)), ("kind", "prediction_lab"), ("created_at", now_utc)),
            )
        yield conn


def init_prediction_lab_db(db_path: str | Path) -> Path:
    """Validate DB isolation and initialize the standalone 5-table schema."""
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


def _req_float(value: Any, name: str, *, lo: float = 0.0, hi: float | None = 1.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < lo or (hi is not None and num > hi):
        raise ValueError(f"{name} out of valid range [{lo}, {hi}], got {value!r}")
    return num


def _coerce_snapshot_row(item: PredictionMarketQuote | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, PredictionMarketQuote):
        raw: Mapping[str, Any] = asdict(item)
    elif isinstance(item, Mapping):
        raw = item
    else:
        raise ValueError("snapshot item must be a PredictionMarketQuote or mapping")
    venue = _req_venue(raw.get("venue"))
    market_id = _req_str(raw.get("market_id"), "market_id")
    yes_bid = None if raw.get("yes_bid") is None else _req_float(raw.get("yes_bid"), "yes_bid")
    yes_ask = None if raw.get("yes_ask") is None else _req_float(raw.get("yes_ask"), "yes_ask")
    if yes_bid is not None and yes_ask is not None and yes_bid > yes_ask:
        raise ValueError(f"crossed book for {venue}:{market_id}: yes_bid > yes_ask")
    last_price = None if raw.get("last_price") is None else _req_float(raw.get("last_price"), "last_price")
    if raw.get("yes_mid") is not None:
        yes_mid = _req_float(raw.get("yes_mid"), "yes_mid")
        if yes_bid is not None and yes_ask is not None and not (yes_bid <= yes_mid <= yes_ask):
            raise ValueError(f"yes_mid ({yes_mid}) outside [yes_bid={yes_bid}, yes_ask={yes_ask}] for {venue}:{market_id}")
    elif yes_bid is not None and yes_ask is not None:
        yes_mid = round((yes_bid + yes_ask) / 2.0, _ROUND_DIGITS)
    elif last_price is not None:
        yes_mid = last_price
    else:
        raise ValueError(f"missing yes_mid (or two-sided book) for {venue}:{market_id}")
    raw_close = raw.get("close_time")
    close_time = (
        normalize_utc_timestamp(raw_close, field_name="close_time")
        if raw_close is not None and not (isinstance(raw_close, str) and not raw_close.strip()) else None
    )
    return {
        "venue": venue, "market_id": market_id,
        "title": raw["title"].strip() if isinstance(raw.get("title"), str) and raw["title"].strip() else market_id,
        "topic": raw["topic"].strip().lower() if isinstance(raw.get("topic"), str) and raw["topic"].strip() else None,
        "yes_bid": yes_bid, "yes_ask": yes_ask, "yes_mid": yes_mid,
        "spread": round(yes_ask - yes_bid, _ROUND_DIGITS) if yes_bid is not None and yes_ask is not None else None,
        "last_price": last_price,
        "volume": None if raw.get("volume") is None else _req_float(raw.get("volume"), "volume", hi=None),
        "open_interest": None if raw.get("open_interest") is None else _req_float(raw.get("open_interest"), "open_interest", hi=None),
        "status": raw["status"].strip().lower() if isinstance(raw.get("status"), str) and raw["status"].strip() else "open",
        "observed_at": normalize_utc_timestamp(raw.get("observed_at"), field_name="observed_at"),
        "close_time": close_time,
    }


def snapshot_markets(
    db_path: str | Path, quotes: Sequence[PredictionMarketQuote | Mapping[str, Any]] | None = None,
    *, venue: str = "all", client: Any = None, observed_at: str | datetime | None = None,
    enrich_clob: bool = True, limit: int = 100, max_bytes: int = MAX_RESPONSE_BYTES, timeout: float = 15.0,
) -> dict[str, Any]:
    """Persist validated market snapshots (provided directly or fetched from public REST)."""
    default_obs = normalize_utc_timestamp(observed_at, field_name="observed_at") if observed_at is not None else None
    rejections: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    if quotes is None:
        v_norm = str(venue).strip().lower()
        venues: tuple[str, ...] = ("kalshi", "polymarket") if v_norm == "all" else (_req_venue(v_norm),)
        batch = fetch_all_prediction_markets(
            venues=venues, enrich_clob=enrich_clob, observed_at=default_obs,
            limit=limit, timeout=timeout, max_bytes=max_bytes, client=client,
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
            cur = conn.execute(
                """INSERT OR IGNORE INTO market_snapshots (
                    venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread,
                    last_price, volume, open_interest, status, observed_at, close_time
                ) VALUES (
                    :venue, :market_id, :title, :topic, :yes_bid, :yes_ask, :yes_mid, :spread,
                    :last_price, :volume, :open_interest, :status, :observed_at, :close_time
                )""",
                row,
            )
            if cur.rowcount == 1:
                inserted += 1
                snapshot_ids.append(int(cur.lastrowid))
            else:
                duplicates += 1
                found = conn.execute(
                    "SELECT snapshot_id FROM market_snapshots WHERE venue = ? AND market_id = ? AND observed_at = ?",
                    (row["venue"], row["market_id"], row["observed_at"]),
                ).fetchone()
                snapshot_ids.append(int(found["snapshot_id"]))
    return {
        "inserted_count": inserted, "duplicate_count": duplicates,
        "rejected_count": len(rejections), "snapshot_ids": snapshot_ids,
        "rejections": rejections, "errors": errors, "venues": venues_used,
    }


def record_forecast(
    db_path: str | Path, *, snapshot_id: int, model_id: str, side: str,
    p_model: float, created_at: str | datetime, rationale: str | None = None,
) -> dict[str, Any]:
    """Record a forward-only binary YES/NO forecast with executable-side edge."""
    sid = _req_pos_int(snapshot_id, "snapshot_id")
    model_clean = _req_str(model_id, "model_id")
    if not isinstance(side, str) or side.strip().lower() not in VALID_SIDES:
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    side_norm = side.strip().lower()
    p_val = _req_float(p_model, "p_model")
    created_utc = normalize_utc_timestamp(created_at, field_name="created_at")

    with _open_lab_db(db_path, readonly=False) as conn:
        snap = conn.execute("SELECT * FROM market_snapshots WHERE snapshot_id = ?", (sid,)).fetchone()
        if snap is None:
            raise ValueError(f"unknown snapshot_id: {sid}")
        snap_obs, close_time = str(snap["observed_at"]), snap["close_time"]
        if close_time is None:
            raise ForwardOnlyViolationError(f"snapshot {sid} is missing close_time")
        close_utc = str(close_time)
        if created_utc < snap_obs:
            raise ForwardOnlyViolationError(f"created_at ({created_utc}) precedes snapshot observed_at ({snap_obs})")
        if created_utc >= close_utc:
            raise ForwardOnlyViolationError(f"created_at ({created_utc}) is at or after close_time ({close_utc})")
        prior = conn.execute(
            "SELECT resolved_at FROM resolutions WHERE venue = ? AND market_id = ? AND resolved_at <= ?",
            (snap["venue"], snap["market_id"], created_utc),
        ).fetchone()
        if prior is not None:
            raise ForwardOnlyViolationError(
                f"market {snap['venue']}:{snap['market_id']} already resolved at {prior['resolved_at']} <= {created_utc}"
            )
        yes_bid, yes_ask, yes_mid = snap["yes_bid"], snap["yes_ask"], float(snap["yes_mid"])
        if side_norm == "yes":
            if yes_ask is None:
                raise ValueError(f"snapshot {sid} missing yes_ask for side='yes'")
            edge_book, edge_mid = round(p_val - float(yes_ask), _ROUND_DIGITS), round(p_val - yes_mid, _ROUND_DIGITS)
        else:
            if yes_bid is None:
                raise ValueError(f"snapshot {sid} missing yes_bid for side='no'")
            edge_book, edge_mid = round(float(yes_bid) - p_val, _ROUND_DIGITS), round(yes_mid - p_val, _ROUND_DIGITS)
        try:
            cur = conn.execute(
                """INSERT INTO forecasts (
                    snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid,
                    edge_vs_book, edge_vs_mid, snapshot_observed_at, close_time, created_at, rationale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sid, snap["venue"], snap["market_id"], model_clean, side_norm, p_val, yes_bid, yes_ask,
                 yes_mid, edge_book, edge_mid, snap_obs, close_utc, created_utc, rationale),
            )
        except sqlite3.IntegrityError as exc:
            if "forward_only:" in str(exc):
                raise ForwardOnlyViolationError(str(exc)) from None
            raise
        return dict(conn.execute("SELECT * FROM forecasts WHERE forecast_id = ?", (int(cur.lastrowid),)).fetchone())


def record_clv(db_path: str | Path, *, forecast_id: int, ref_snapshot_id: int, horizon_hours: int) -> dict[str, Any]:
    """Record a 1h or 24h post-forecast Closing Line Value (CLV) observation."""
    fid = _req_pos_int(forecast_id, "forecast_id")
    rsid = _req_pos_int(ref_snapshot_id, "ref_snapshot_id")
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
        min_ref = parse_utc_timestamp(str(fc["created_at"])) + timedelta(hours=horizon_hours)
        if parse_utc_timestamp(str(ref["observed_at"])) < min_ref:
            raise ForwardOnlyViolationError(
                f"ref_snapshot ({ref['observed_at']}) precedes created_at + {horizon_hours}h ({normalize_utc_timestamp(min_ref)})"
            )
        entry_mid, ref_mid = float(fc["yes_mid"]), float(ref["yes_mid"])
        if fc["side"] == "yes":
            entry_book = float(fc["yes_ask"])
            clv_mid, clv_book = round(ref_mid - entry_mid, _ROUND_DIGITS), round(ref_mid - entry_book, _ROUND_DIGITS)
        else:
            entry_book = float(fc["yes_bid"])
            clv_mid, clv_book = round(entry_mid - ref_mid, _ROUND_DIGITS), round(entry_book - ref_mid, _ROUND_DIGITS)
        try:
            cur = conn.execute(
                """INSERT INTO clv_observations (
                    forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at, ref_observed_at,
                    entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (fid, rsid, horizon_hours, fc["created_at"], ref["observed_at"],
                 entry_mid, ref_mid, entry_book, clv_mid, clv_book),
            )
        except sqlite3.IntegrityError as exc:
            msg = str(exc)
            if "forward_only:" in msg:
                raise ForwardOnlyViolationError(msg) from None
            if "UNIQUE" in msg.upper():
                raise ValueError(f"CLV observation already recorded for forecast {fid} at {horizon_hours}h") from None
            raise
        return dict(conn.execute("SELECT * FROM clv_observations WHERE clv_id = ?", (int(cur.lastrowid),)).fetchone())


def record_resolution(
    db_path: str | Path, *, venue: str, market_id: str, outcome: int | bool,
    resolved_at: str | datetime, source: str | None = None,
) -> dict[str, Any]:
    """Record a binary market resolution (``outcome`` in ``{0, 1}`` or ``bool``)."""
    v_norm, m_clean = _req_venue(venue), _req_str(market_id, "market_id")
    if isinstance(outcome, bool):
        out_int = int(outcome)
    elif type(outcome) is int and outcome in (0, 1):
        out_int = outcome
    else:
        raise ValueError(f"outcome must be 0, 1, or bool, got {outcome!r}")
    res_utc = normalize_utc_timestamp(resolved_at, field_name="resolved_at")
    with _open_lab_db(db_path, readonly=False) as conn:
        try:
            cur = conn.execute(
                "INSERT INTO resolutions (venue, market_id, outcome, resolved_at, source) VALUES (?, ?, ?, ?, ?)",
                (v_norm, m_clean, out_int, res_utc, source),
            )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" in str(exc).upper():
                raise ValueError(f"resolution already recorded for {v_norm}:{m_clean}") from None
            raise
        return dict(conn.execute("SELECT * FROM resolutions WHERE resolution_id = ?", (int(cur.lastrowid),)).fetchone())


def _summarize_series(
    values: Sequence[float], *, n_resamples: int, seed: int, alpha: float,
    min_n: int | None = None, label: str = "metric",
) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {
            "n": 0, "mean": None, "median": None, "std": None, "positive_rate": None,
            "t_stat": None, "p_value": None, "ci_lower": None, "ci_upper": None,
            "std_error": None, "noise_floor_95": None, "status": "no_data",
            "limiter": f"no_{label}_observations",
        }
    tt = ttest_1samp(values, popmean=0.0)
    ci = bootstrap_ci(values, n_resamples=n_resamples, alpha=alpha, seed=seed)
    low = min_n is not None and n < min_n
    return {
        "n": n, "mean": tt.mean, "median": float(median(values)), "std": tt.std,
        "positive_rate": sum(1 for v in values if v > 0.0) / float(n),
        "t_stat": tt.t_stat, "p_value": tt.p_value,
        "ci_lower": ci.lower, "ci_upper": ci.upper, "std_error": ci.std_error,
        "noise_floor_95": (1.96 * tt.std / math.sqrt(n)) if (tt.std is not None and n >= 2) else None,
        "status": "low_sample" if low else "ok",
        "limiter": f"{label}_n_below_threshold({n}<{min_n})" if low else "none",
    }


def _log_loss(preds: Sequence[float], outcomes: Sequence[int], eps: float) -> float:
    return sum(
        -(y * math.log(min(max(p, eps), 1.0 - eps)) + (1 - y) * math.log(1.0 - min(max(p, eps), 1.0 - eps)))
        for p, y in zip(preds, outcomes)
    ) / float(len(preds))


def _calibration_buckets(preds: Sequence[float], outcomes: Sequence[int], n_buckets: int) -> tuple[list[dict[str, Any]], float | None]:
    grouped: list[tuple[list[float], list[int]]] = [([], []) for _ in range(n_buckets)]
    for p, y in zip(preds, outcomes):
        idx = min(n_buckets - 1, int(p * n_buckets))
        grouped[idx][0].append(p)
        grouped[idx][1].append(y)
    total, ece_acc, buckets = len(preds), 0.0, []
    for idx, (bp, by) in enumerate(grouped):
        cnt = len(bp)
        mean_p = (sum(bp) / float(cnt)) if cnt else None
        emp = (sum(by) / float(cnt)) if cnt else None
        gap = (mean_p - emp) if (mean_p is not None and emp is not None) else None
        if gap is not None:
            ece_acc += (cnt / float(total)) * abs(gap)
        buckets.append({
            "bucket_index": idx, "lower": round(idx / float(n_buckets), 6),
            "upper": round((idx + 1) / float(n_buckets), 6), "count": cnt,
            "mean_pred": mean_p, "empirical_rate": emp, "calibration_gap": gap,
        })
    return buckets, (ece_acc if total else None)


def _score_resolved_forecasts(
    rows: Sequence[sqlite3.Row], *, n_buckets: int, n_resamples: int, seed: int, alpha: float, eps: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], float | None, list[str]]:
    min_res = DEFAULT_LAB_THRESHOLDS["min_resolved_forecasts"]
    n_res = len(rows)
    if n_res == 0:
        gain = _summarize_series([], n_resamples=n_resamples, seed=seed, alpha=alpha, min_n=min_res, label="resolved")
        buckets, _ = _calibration_buckets([], [], n_buckets)
        return ({
            "n_resolved": 0, "brier_score": None, "baseline_brier_mid": None, "baseline_brier_book": None,
            "bss_vs_mid": None, "bss_vs_book": None, "brier_gain_vs_mid": gain,
            "log_loss": None, "baseline_log_loss_mid": None, "baseline_log_loss_book": None,
            "log_loss_eps": eps, "ece": None,
        }, buckets, None, ["no_resolved_forecasts"])

    preds = [float(r["p_model"]) for r in rows]
    mids = [float(r["yes_mid"]) for r in rows]
    books = [float(r["yes_ask"]) if r["side"] == "yes" else float(r["yes_bid"]) for r in rows]
    outcomes = [int(r["outcome"]) for r in rows]
    m_se = [(p - y) ** 2 for p, y in zip(preds, outcomes)]
    mid_se = [(m - y) ** 2 for m, y in zip(mids, outcomes)]
    b_model, b_mid = sum(m_se) / float(n_res), sum(mid_se) / float(n_res)
    b_book = sum((b - y) ** 2 for b, y in zip(books, outcomes)) / float(n_res)
    limiters: list[str] = []
    if b_mid == 0.0:
        limiters.append("baseline_brier_mid_zero")
    if b_book == 0.0:
        limiters.append("baseline_brier_book_zero")
    if n_res < min_res:
        limiters.append(f"resolved_n_below_threshold({n_res}<{min_res})")
    buckets, ece = _calibration_buckets(preds, outcomes, n_buckets)
    gain = _summarize_series(
        [m - p for m, p in zip(mid_se, m_se)],
        n_resamples=n_resamples, seed=seed, alpha=alpha, min_n=min_res, label="resolved_brier_gain",
    )
    return ({
        "n_resolved": n_res, "brier_score": b_model, "baseline_brier_mid": b_mid, "baseline_brier_book": b_book,
        "bss_vs_mid": (1.0 - b_model / b_mid) if b_mid > 0.0 else None,
        "bss_vs_book": (1.0 - b_model / b_book) if b_book > 0.0 else None,
        "brier_gain_vs_mid": gain, "log_loss": _log_loss(preds, outcomes, eps),
        "baseline_log_loss_mid": _log_loss(mids, outcomes, eps),
        "baseline_log_loss_book": _log_loss(books, outcomes, eps), "log_loss_eps": eps, "ece": ece,
    }, buckets, 1.0 / (2.0 * math.sqrt(n_res)), limiters)


def _score_clv_horizons(
    clv_rows: Sequence[sqlite3.Row], *, n_resamples: int, seed: int, alpha: float,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    min_clv = DEFAULT_LAB_THRESHOLDS["min_clv_observations"]
    out: dict[str, dict[str, Any]] = {}
    limiters: list[str] = []
    for h in VALID_CLV_HORIZONS:
        key = f"{h}h"
        summary = _summarize_series(
            [float(r["clv_vs_mid"]) for r in clv_rows if int(r["horizon_hours"]) == h],
            n_resamples=n_resamples, seed=seed + h, alpha=alpha, min_n=min_clv, label=f"clv_{key}",
        )
        summary["vs_book"] = _summarize_series(
            [float(r["clv_vs_book"]) for r in clv_rows if int(r["horizon_hours"]) == h],
            n_resamples=n_resamples, seed=seed + h + 100, alpha=alpha, min_n=min_clv, label=f"clv_{key}_book",
        )
        if summary["limiter"] != "none":
            limiters.append(summary["limiter"])
        out[key] = summary
    return out, limiters


def score_prediction_lab(
    db_path: str | Path, *, model_id: str | None = None, venue: str | None = None,
    n_buckets: int = 10, n_resamples: int = 1000, seed: int = 0,
    alpha: float = 0.05, log_loss_eps: float = DEFAULT_LOG_LOSS_EPS,
) -> dict[str, Any]:
    """Read-only probabilistic, CLV, edge, and calibration scoring report."""
    if type(n_buckets) is not int or not (2 <= n_buckets <= 20):
        raise ValueError(f"n_buckets must be an int in [2, 20], got {n_buckets!r}")
    if type(n_resamples) is not int or n_resamples < 1:
        raise ValueError(f"n_resamples must be an int >= 1, got {n_resamples!r}")
    if type(seed) is not int:
        raise ValueError(f"seed must be an int, got {seed!r}")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(float(alpha)) or not (0.0 < float(alpha) < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha!r}")
    if isinstance(log_loss_eps, bool) or not isinstance(log_loss_eps, (int, float)) or not (0.0 < float(log_loss_eps) < 0.5):
        raise ValueError(f"log_loss_eps must lie in (0, 0.5), got {log_loss_eps!r}")
    v_filter = _req_venue(venue) if venue is not None else None
    m_filter = _req_str(model_id, "model_id") if model_id is not None else None
    clauses = (["f.model_id = ?"] if m_filter else []) + (["f.venue = ?"] if v_filter else [])
    params = ([m_filter] if m_filter else []) + ([v_filter] if v_filter else [])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    v_where, v_params = (" WHERE venue = ?", (v_filter,)) if v_filter else ("", ())

    with _open_lab_db(db_path, readonly=True, init_schema=False) as conn:
        snap_count = int(conn.execute(f"SELECT COUNT(*) FROM market_snapshots{v_where}", v_params).fetchone()[0])
        res_count = int(conn.execute(f"SELECT COUNT(*) FROM resolutions{v_where}", v_params).fetchone()[0])
        forecasts = conn.execute(
            f"SELECT f.*, r.outcome, r.resolved_at FROM forecasts f "
            f"LEFT JOIN resolutions r ON r.venue = f.venue AND r.market_id = f.market_id "
            f"{where_sql} ORDER BY f.created_at, f.forecast_id",
            params,
        ).fetchall()
        clv_rows = conn.execute(
            f"SELECT c.forecast_id, c.horizon_hours, c.clv_vs_mid, c.clv_vs_book FROM clv_observations c "
            f"JOIN forecasts f ON f.forecast_id = c.forecast_id {where_sql} ORDER BY c.clv_id",
            params,
        ).fetchall()

    excluded_ids = {
        int(r["forecast_id"]) for r in forecasts
        if r["outcome"] is not None and str(r["resolved_at"]) <= str(r["created_at"])
    }
    valid_forecasts = [r for r in forecasts if int(r["forecast_id"]) not in excluded_ids]
    valid_clv_rows = [r for r in clv_rows if int(r["forecast_id"]) not in excluded_ids]
    eligible = [r for r in valid_forecasts if r["outcome"] is not None]
    excluded = len(excluded_ids)
    prob_scoring, buckets, prob_nf, res_limiters = _score_resolved_forecasts(
        eligible, n_buckets=n_buckets, n_resamples=n_resamples, seed=seed, alpha=alpha, eps=float(log_loss_eps),
    )
    clv_out, clv_limiters = _score_clv_horizons(valid_clv_rows, n_resamples=n_resamples, seed=seed, alpha=alpha)
    edge_book = _summarize_series([float(r["edge_vs_book"]) for r in valid_forecasts], n_resamples=n_resamples, seed=seed + 201, alpha=alpha, label="edge_vs_book")
    edge_mid = _summarize_series([float(r["edge_vs_mid"]) for r in valid_forecasts], n_resamples=n_resamples, seed=seed + 202, alpha=alpha, label="edge_vs_mid")

    limiters = ([f"excluded_post_resolution_forecasts({excluded})"] if excluded else []) + res_limiters + clv_limiters
    min_res, min_clv = DEFAULT_LAB_THRESHOLDS["min_resolved_forecasts"], DEFAULT_LAB_THRESHOLDS["min_clv_observations"]
    status = "no_data" if not valid_forecasts else ("ok" if len(eligible) >= min_res and clv_out["24h"]["n"] >= min_clv else "low_sample")
    disclosures = [
        f"Standalone paper lab isolated from Tier-1 generation.sqlite3; resolved_n={len(eligible)} (threshold>={min_res}), clv_1h_n={clv_out['1h']['n']}, clv_24h_n={clv_out['24h']['n']} (threshold>={min_clv}).",
        f"BSS = 1 - Brier_model / Brier_baseline (None when baseline Brier == 0); log-loss clips to [{float(log_loss_eps):g}, 1 - {float(log_loss_eps):g}].",
    ] + ([f"Excluded {excluded} forecast(s) with resolved_at <= created_at."] if excluded else [])

    return {
        "schema_version": SCHEMA_VERSION, "status": status,
        "filters": {"model_id": m_filter, "venue": v_filter},
        "thresholds": {**DEFAULT_LAB_THRESHOLDS, "alpha": alpha, "log_loss_eps": float(log_loss_eps)},
        "counts": {
            "snapshots": snap_count, "forecasts": len(forecasts), "resolved_forecasts": len(eligible),
            "unresolved_forecasts": len(forecasts) - len(eligible) - excluded,
            "excluded_post_resolution_forecasts": excluded,
            "clv_1h": clv_out["1h"]["n"], "clv_24h": clv_out["24h"]["n"], "resolutions": res_count,
        },
        "probability_scoring": prob_scoring,
        "edge": {"edge_vs_book": edge_book, "edge_vs_mid": edge_mid},
        "clv": clv_out, "calibration_buckets": buckets,
        "noise_floor": {
            "binomial_prob_se": prob_nf, "brier_gain_95": prob_scoring["brier_gain_vs_mid"]["noise_floor_95"],
            "clv_1h_95": clv_out["1h"]["noise_floor_95"], "clv_24h_95": clv_out["24h"]["noise_floor_95"],
        },
        "limiters": limiters, "disclosures": disclosures,
    }


def format_prediction_lab_json(report: Mapping[str, Any], *, indent: int | None = 2) -> str:
    """Serialize a strict JSON report (``allow_nan=False``)."""
    return json.dumps(
        report, indent=indent, sort_keys=True, separators=(",", ":") if indent is None else None,
        ensure_ascii=True, allow_nan=False,
    )


def _fmt(val: float | None, digits: int = 4) -> str:
    return "n/a" if val is None else f"{val:.{digits}f}"


def format_prediction_lab_markdown(report: Mapping[str, Any]) -> str:
    """Render a compact Markdown scorecard with noise-floor disclosures."""
    c, ps, edge, clv = report["counts"], report["probability_scoring"], report["edge"], report["clv"]
    lines = [
        f"# Prediction Lab Scorecard (`status={report['status']}`)", "",
        f"- **Snapshots:** {c['snapshots']} | **Forecasts:** {c['forecasts']} | **Resolved:** {c['resolved_forecasts']} | **CLV 1h/24h:** {c['clv_1h']}/{c['clv_24h']}",
        "", "## Probability & Edge Scoring",
        "| Metric | Value | Baseline (Mid) | Baseline (Book) |", "|---|---:|---:|---:|",
        f"| Brier Score | {_fmt(ps['brier_score'])} | {_fmt(ps['baseline_brier_mid'])} | {_fmt(ps['baseline_brier_book'])} |",
        f"| Brier Skill Score (BSS) | n/a | {_fmt(ps['bss_vs_mid'])} | {_fmt(ps['bss_vs_book'])} |",
        f"| Log-Loss (eps={ps['log_loss_eps']:g}) | {_fmt(ps['log_loss'])} | {_fmt(ps['baseline_log_loss_mid'])} | {_fmt(ps['baseline_log_loss_book'])} |",
        f"| Expected Calibration Error | {_fmt(ps['ece'])} | n/a | n/a |", "",
        "| Series | n | Mean | Median | Pos Rate | t-stat | p-value | 95% Boot CI |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for label, s in (("edge_vs_book", edge["edge_vs_book"]), ("edge_vs_mid", edge["edge_vs_mid"]), ("clv_1h (vs mid)", clv["1h"]), ("clv_24h (vs mid)", clv["24h"])):
        ci_txt = "n/a" if s["ci_lower"] is None else f"[{_fmt(s['ci_lower'])}, {_fmt(s['ci_upper'])}]"
        lines.append(f"| {label} | {s['n']} | {_fmt(s['mean'])} | {_fmt(s['median'])} | {_fmt(s['positive_rate'], 3)} | {_fmt(s['t_stat'], 3)} | {_fmt(s['p_value'], 4)} | {ci_txt} |")
    non_empty = [b for b in report["calibration_buckets"] if b["count"] > 0]
    if non_empty:
        lines.extend(["", "## Calibration Buckets (Non-Empty)", "| Range | n | Mean Pred | Empirical Rate | Gap |", "|---|---:|---:|---:|---:|"])
        lines.extend(f"| [{b['lower']:.2f}, {b['upper']:.2f}] | {b['count']} | {_fmt(b['mean_pred'])} | {_fmt(b['empirical_rate'])} | {_fmt(b['calibration_gap'])} |" for b in non_empty)
    if report["limiters"]:
        lines.extend(["", f"- **Limiters:** {', '.join(report['limiters'])}"])
    lines.extend(f"- **Disclosure:** {d}" for d in report["disclosures"])
    return "\n".join(lines) + "\n"


__all__ = [
    "DEFAULT_LAB_THRESHOLDS", "DEFAULT_LOG_LOSS_EPS", "FORBIDDEN_DB_BASENAMES", "LAB_TABLES",
    "SCHEMA_VERSION", "TIER1_FORBIDDEN_TABLES", "VALID_CLV_HORIZONS", "VALID_SIDES",
    "ForwardOnlyViolationError", "format_prediction_lab_json", "format_prediction_lab_markdown",
    "init_prediction_lab_db", "record_clv", "record_forecast", "record_resolution",
    "score_prediction_lab", "snapshot_markets", "validate_lab_db_path",
]
