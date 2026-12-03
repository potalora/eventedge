"""Unified single-SQLite-per-generation database schema and accessor.

Replaces the 17-database-per-generation layout (16 per-cohort ``portfolio.db``
files + 1 ``metrics_v2.sqlite3``) with a single WAL-mode ``generation.sqlite3``
separating shared once-per-session tables from cohort-scoped tables indexed by
``cohort_id``.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Mapping

from tradingagents.strategies.orchestration._io import open_sqlite, snapshot_sqlite

logger = logging.getLogger(__name__)


GENERATION_DB_FILENAME: str = "generation.sqlite3"
SCHEMA_VERSION: int = 2
SCHEMA_NAME: str = "eventedge_generation_db_v2"
DEFAULT_BUSY_TIMEOUT_MS: int = 10000

SHARED_TABLES: frozenset[str] = frozenset(
    {
        "schema_metadata",
        "metric_epochs",
        "signals",
        "signal_candidate_contexts",
        "marks",
        "corporate_actions",
        "dividend_events",
        "benchmark_observations",
        "strategy_health",
        "regime_snapshots",
        "outcomes",
        "candidate_input_issues",
    }
)

COHORT_TABLES: frozenset[str] = frozenset(
    {
        "accounting_state",
        "session_runs",
        "committee_decisions",
        "order_intents",
        "intent_signals",
        "fills",
        "lots",
        "lot_closures",
        "cash_events",
        "borrow_accruals",
        "financing_accruals",
        "dividend_receivables",
        "account_snapshots",
        "staging_runs",
        "policy_audit_records",
    }
)

ALL_TABLES: frozenset[str] = SHARED_TABLES | COHORT_TABLES

# Canonical DDL: shared tables first, then cohort-scoped tables in FK order,
# followed by explicit covering/lookup indexes.
DDL_STATEMENTS: tuple[str, ...] = (
    # ------------------------------------------------------------------
    # Shared tables (14) — written once per session across all cohorts
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS schema_metadata (
        metadata_key TEXT PRIMARY KEY,
        metadata_value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS metric_epochs (
        epoch_id TEXT PRIMARY KEY,
        generation_id TEXT NOT NULL,
        schema_version INTEGER NOT NULL,
        status TEXT NOT NULL,
        start_session TEXT NOT NULL,
        end_session TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS signals (
        signal_id TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        policy_id TEXT NOT NULL,
        event_key TEXT NOT NULL,
        strategy TEXT NOT NULL,
        ticker TEXT NOT NULL,
        direction TEXT NOT NULL,
        event_at TEXT,
        observed_at TEXT NOT NULL,
        reference_session TEXT NOT NULL,
        reference_close TEXT NOT NULL,
        decision_at TEXT NOT NULL,
        evidence_hash TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS signal_candidate_contexts (
        signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id),
        payload_json TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        captured_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS marks (
        mark_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL,
        session TEXT NOT NULL,
        open TEXT,
        high TEXT,
        low TEXT,
        close TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        adjusted INTEGER NOT NULL CHECK(adjusted IN (0, 1)),
        UNIQUE(ticker, session)
    )""",
    """CREATE TABLE IF NOT EXISTS corporate_actions (
        action_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL,
        session TEXT NOT NULL,
        action_type TEXT NOT NULL,
        ratio TEXT,
        cash_per_share TEXT,
        payment_date TEXT,
        source TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        verified INTEGER NOT NULL CHECK(verified IN (0, 1))
    )""",
    """CREATE TABLE IF NOT EXISTS dividend_events (
        dividend_event_id TEXT PRIMARY KEY,
        action_id TEXT UNIQUE REFERENCES corporate_actions(action_id),
        ticker TEXT NOT NULL,
        ex_session TEXT NOT NULL,
        payment_date TEXT,
        cash_per_share TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS benchmark_observations (
        observation_id TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        session TEXT NOT NULL,
        symbol TEXT NOT NULL,
        close TEXT NOT NULL,
        return_basis TEXT NOT NULL,
        source TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        valid INTEGER NOT NULL CHECK(valid IN (0, 1)),
        invalid_reason TEXT NOT NULL DEFAULT '',
        UNIQUE(epoch_id, session, symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS strategy_health (
        health_id TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        session TEXT NOT NULL,
        strategy TEXT NOT NULL,
        status TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS regime_snapshots (
        session TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        regime_label TEXT NOT NULL,
        vix_close TEXT,
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        captured_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS outcomes (
        outcome_id TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        signal_id TEXT,
        strategy TEXT NOT NULL,
        ticker TEXT NOT NULL,
        entry_session TEXT NOT NULL,
        exit_session TEXT NOT NULL,
        horizon_sessions INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS candidate_input_issues (
        issue_id TEXT PRIMARY KEY,
        epoch_id TEXT NOT NULL,
        session TEXT NOT NULL,
        dependency_kind TEXT NOT NULL,
        ticker TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(epoch_id, session, dependency_kind, ticker)
    )""",
    # ------------------------------------------------------------------
    # Cohort-scoped tables (15) — partitioned & indexed by cohort_id
    # ------------------------------------------------------------------
    """CREATE TABLE IF NOT EXISTS accounting_state (
        cohort_id TEXT PRIMARY KEY,
        cash TEXT NOT NULL,
        realized_pnl TEXT NOT NULL,
        slippage_cost TEXT NOT NULL,
        commission_cost TEXT NOT NULL,
        other_fees TEXT NOT NULL,
        borrow_cost TEXT NOT NULL,
        financing_cost TEXT NOT NULL,
        dividend_cash TEXT NOT NULL,
        high_water_mark TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS session_runs (
        session_run_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        session TEXT NOT NULL,
        valid INTEGER NOT NULL CHECK(valid IN (0, 1)),
        invalid_reason TEXT NOT NULL DEFAULT '',
        started_at TEXT,
        completed_at TEXT,
        UNIQUE(cohort_id, session)
    )""",
    """CREATE TABLE IF NOT EXISTS committee_decisions (
        cohort_id TEXT NOT NULL,
        session TEXT NOT NULL,
        epoch_id TEXT NOT NULL,
        policy_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(cohort_id, session, epoch_id, policy_id)
    )""",
    """CREATE TABLE IF NOT EXISTS order_intents (
        intent_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        side TEXT NOT NULL,
        requested_qty INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        eligible_session TEXT NOT NULL,
        price_rule TEXT NOT NULL,
        status TEXT NOT NULL,
        stop_price TEXT,
        external_order_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS intent_signals (
        cohort_id TEXT NOT NULL,
        intent_id TEXT NOT NULL REFERENCES order_intents(intent_id),
        signal_id TEXT NOT NULL REFERENCES signals(signal_id),
        signal_order INTEGER NOT NULL,
        PRIMARY KEY(intent_id, signal_id),
        UNIQUE(intent_id, signal_order)
    )""",
    """CREATE TABLE IF NOT EXISTS fills (
        fill_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        intent_id TEXT NOT NULL REFERENCES order_intents(intent_id),
        side TEXT NOT NULL,
        session TEXT NOT NULL,
        effective_at TEXT NOT NULL,
        processed_at TEXT NOT NULL,
        reference_price TEXT NOT NULL,
        fill_price TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        slippage TEXT NOT NULL,
        commission TEXT NOT NULL,
        other_fees TEXT NOT NULL,
        UNIQUE(intent_id, session)
    )""",
    """CREATE TABLE IF NOT EXISTS lots (
        lot_id TEXT PRIMARY KEY,
        fill_id TEXT NOT NULL REFERENCES fills(fill_id),
        cohort_id TEXT NOT NULL,
        ticker TEXT NOT NULL,
        direction TEXT NOT NULL,
        opened_session TEXT NOT NULL,
        entry_price TEXT NOT NULL,
        original_qty INTEGER NOT NULL,
        open_qty INTEGER NOT NULL,
        margin_reserved TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS lot_closures (
        closure_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        lot_id TEXT NOT NULL REFERENCES lots(lot_id),
        fill_id TEXT NOT NULL REFERENCES fills(fill_id),
        quantity INTEGER NOT NULL,
        realized_pnl TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS cash_events (
        cash_event_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        session TEXT,
        event_type TEXT NOT NULL,
        amount TEXT NOT NULL,
        effective_at TEXT NOT NULL,
        detail TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS borrow_accruals (
        accrual_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        lot_id TEXT REFERENCES lots(lot_id),
        session TEXT NOT NULL,
        amount TEXT NOT NULL,
        annual_rate TEXT NOT NULL,
        flagged INTEGER NOT NULL CHECK(flagged IN (0, 1))
    )""",
    """CREATE TABLE IF NOT EXISTS financing_accruals (
        accrual_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        session TEXT NOT NULL,
        amount TEXT NOT NULL,
        annual_rate TEXT NOT NULL,
        flagged INTEGER NOT NULL CHECK(flagged IN (0, 1))
    )""",
    """CREATE TABLE IF NOT EXISTS dividend_receivables (
        receivable_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        event_id TEXT NOT NULL REFERENCES dividend_events(dividend_event_id),
        lot_id TEXT REFERENCES lots(lot_id),
        session TEXT NOT NULL,
        direction TEXT NOT NULL,
        amount TEXT NOT NULL,
        payment_date TEXT,
        settled_session TEXT,
        UNIQUE(cohort_id, event_id, lot_id)
    )""",
    """CREATE TABLE IF NOT EXISTS account_snapshots (
        snapshot_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        epoch_id TEXT NOT NULL,
        session TEXT NOT NULL,
        valuation_at TEXT NOT NULL,
        cash TEXT NOT NULL,
        long_market_value TEXT NOT NULL,
        short_liability TEXT NOT NULL,
        gross_exposure TEXT NOT NULL,
        net_exposure TEXT NOT NULL,
        margin_used TEXT NOT NULL,
        buying_power TEXT NOT NULL,
        realized_pnl TEXT NOT NULL,
        unrealized_pnl TEXT NOT NULL,
        gross_equity TEXT NOT NULL,
        slippage_cost TEXT NOT NULL,
        commission_cost TEXT NOT NULL,
        other_fees TEXT NOT NULL,
        borrow_cost TEXT NOT NULL,
        financing_cost TEXT NOT NULL,
        dividend_cash TEXT NOT NULL,
        net_equity TEXT NOT NULL,
        high_water_mark TEXT NOT NULL,
        valid INTEGER NOT NULL CHECK(valid IN (0, 1)),
        invalid_reason TEXT NOT NULL DEFAULT '',
        dividend_receivable TEXT NOT NULL DEFAULT '0',
        UNIQUE(cohort_id, session)
    )""",
    """CREATE TABLE IF NOT EXISTS staging_runs (
        staging_run_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        session TEXT NOT NULL,
        epoch_id TEXT NOT NULL,
        policy_id TEXT NOT NULL,
        completed_at TEXT NOT NULL,
        post_state_digest TEXT NOT NULL,
        UNIQUE(cohort_id, session, epoch_id, policy_id)
    )""",
    """CREATE TABLE IF NOT EXISTS policy_audit_records (
        cohort_id TEXT NOT NULL,
        record_type TEXT NOT NULL,
        record_id TEXT NOT NULL,
        session TEXT NOT NULL,
        epoch_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY(cohort_id, record_type, record_id)
    )""",
    # ------------------------------------------------------------------
    # Indexes — shared tables
    # ------------------------------------------------------------------
    """CREATE INDEX IF NOT EXISTS ix_signals_session_strategy
        ON signals(reference_session, strategy, ticker)""",
    """CREATE INDEX IF NOT EXISTS ix_signals_epoch_policy
        ON signals(epoch_id, policy_id, reference_session)""",
    """CREATE INDEX IF NOT EXISTS ix_corporate_actions_ticker_session
        ON corporate_actions(ticker, session)""",
    """CREATE INDEX IF NOT EXISTS ix_dividend_events_ticker_ex
        ON dividend_events(ticker, ex_session)""",
    """CREATE INDEX IF NOT EXISTS ix_strategy_health_epoch_session
        ON strategy_health(epoch_id, session, strategy)""",
    """CREATE INDEX IF NOT EXISTS ix_regime_snapshots_epoch
        ON regime_snapshots(epoch_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_outcomes_epoch_strategy
        ON outcomes(epoch_id, strategy, entry_session)""",
    """CREATE INDEX IF NOT EXISTS ix_candidate_input_issues_epoch_session
        ON candidate_input_issues(epoch_id, session)""",
    # ------------------------------------------------------------------
    # Indexes — cohort-scoped tables (every table indexed by cohort_id)
    # ------------------------------------------------------------------
    """CREATE INDEX IF NOT EXISTS ix_session_runs_cohort_session
        ON session_runs(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_committee_decisions_cohort_session
        ON committee_decisions(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_order_intents_cohort_pending
        ON order_intents(cohort_id, status, side, eligible_session, created_at, intent_id)""",
    """CREATE INDEX IF NOT EXISTS ix_intent_signals_cohort_intent
        ON intent_signals(cohort_id, intent_id)""",
    """CREATE INDEX IF NOT EXISTS ix_fills_cohort_session
        ON fills(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_lots_cohort_ticker_open
        ON lots(cohort_id, ticker, opened_session, lot_id) WHERE open_qty > 0""",
    """CREATE INDEX IF NOT EXISTS ix_lots_cohort_ticker_direction_open
        ON lots(cohort_id, ticker, direction, opened_session, lot_id) WHERE open_qty > 0""",
    """CREATE INDEX IF NOT EXISTS ix_lot_closures_cohort_lot
        ON lot_closures(cohort_id, lot_id)""",
    """CREATE INDEX IF NOT EXISTS ix_cash_events_cohort_event
        ON cash_events(cohort_id, event_type, session)""",
    """CREATE INDEX IF NOT EXISTS ix_borrow_accruals_cohort_session
        ON borrow_accruals(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_financing_accruals_cohort_session
        ON financing_accruals(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_dividend_receivables_cohort_session
        ON dividend_receivables(cohort_id, session, settled_session)""",
    """CREATE INDEX IF NOT EXISTS ix_account_snapshots_cohort_session
        ON account_snapshots(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_staging_runs_cohort_session
        ON staging_runs(cohort_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_policy_audit_cohort_type_session
        ON policy_audit_records(cohort_id, record_type, session, epoch_id)""",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json_and_sha256(payload: Mapping[str, Any]) -> tuple[str, str]:
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    encoded = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=str,
    )
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return encoded, digest


class GenerationDB:
    """Unified single-SQLite-per-generation database handle.

    Every connection is opened through ``orchestration._io.open_sqlite`` with
    ``contextlib.closing()``, WAL mode, ``PRAGMA busy_timeout=10000``,
    ``PRAGMA foreign_keys=ON``, and ``PRAGMA synchronous=FULL``.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        readonly: bool = False,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        immutable: bool = False,
        shared_connection: bool = False,
    ) -> None:
        self.path = Path(path)
        self.readonly = bool(readonly)
        self.busy_timeout_ms = busy_timeout_ms
        self.immutable = bool(immutable)
        self._shared_connection: sqlite3.Connection | None = None
        self._shared_conn_thread_id: int | None = None
        if self.readonly:
            if shared_connection:
                raise ValueError("shared_connection=True requires readonly=False")
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            present = self.table_names()
            missing = ALL_TABLES - present
            if missing:
                raise ValueError(
                    f"generation database schema incomplete; missing tables: {sorted(missing)}"
                )
        else:
            if self.immutable:
                raise ValueError("immutable=True requires readonly=True")
            if shared_connection:
                self._shared_connection = self._open_shared_connection()
                self._shared_conn_thread_id = threading.get_ident()
            try:
                self.initialize()
            except BaseException:
                self.close()
                raise

    def _open_shared_connection(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            timeout=self.busy_timeout_ms / 1000.0,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    @property
    def shared_connection(self) -> sqlite3.Connection | None:
        if (
            self._shared_connection is not None
            and threading.get_ident() == self._shared_conn_thread_id
        ):
            return self._shared_connection
        return None

    def close(self) -> None:
        conn = self._shared_connection
        self._shared_connection = None
        self._shared_conn_thread_id = None
        if conn is not None:
            with closing(conn):
                pass

    def __enter__(self) -> GenerationDB:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @classmethod
    def for_state_dir(
        cls,
        state_dir: str | Path,
        *,
        readonly: bool = False,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        immutable: bool = False,
        shared_connection: bool = False,
    ) -> GenerationDB:
        """Open ``<state_dir>/generation.sqlite3``."""
        return cls(
            Path(state_dir) / GENERATION_DB_FILENAME,
            readonly=readonly,
            busy_timeout_ms=busy_timeout_ms,
            immutable=immutable,
            shared_connection=shared_connection,
        )

    @classmethod
    def open_readonly(
        cls,
        path: str | Path,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        immutable: bool = False,
    ) -> GenerationDB:
        """Open an existing generation database in strict read-only mode."""
        return cls(
            path,
            readonly=True,
            busy_timeout_ms=busy_timeout_ms,
            immutable=immutable,
        )

    @contextmanager
    def connect(
        self,
        *,
        readonly: bool | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Yield a managed SQLite connection with closing() enforced."""
        use_ro = self.readonly if readonly is None else bool(readonly)
        if self.readonly and not use_ro:
            raise PermissionError("GenerationDB was opened readonly")
        shared = self.shared_connection
        if shared is not None and not self.readonly:
            yield shared
            return
        with open_sqlite(
            self.path,
            readonly=use_ro,
            busy_timeout_ms=self.busy_timeout_ms,
            immutable=self.immutable if use_ro else False,
        ) as conn:
            yield conn

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """Yield a read-write SQLite connection wrapped in an explicit transaction."""
        if self.readonly:
            raise PermissionError("cannot start write transaction on readonly GenerationDB")
        shared = self.shared_connection
        if shared is not None:
            if shared.in_transaction:
                yield shared
                return
            shared.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield shared
            except BaseException:
                if shared.in_transaction:
                    shared.execute("ROLLBACK")
                raise
            else:
                if shared.in_transaction:
                    shared.execute("COMMIT")
            return
        with open_sqlite(
            self.path,
            readonly=False,
            busy_timeout_ms=self.busy_timeout_ms,
            isolation_level=None,
        ) as conn:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT")

    def initialize(self) -> None:
        """Idempotently create all 28 tables, indexes, and schema_metadata rows."""
        if self.readonly:
            raise PermissionError("cannot initialize readonly GenerationDB")
        created_at = _utc_now_iso()
        with self.transaction(immediate=True) as conn:
            for statement in DDL_STATEMENTS:
                conn.execute(statement)
            conn.execute(
                "INSERT OR IGNORE INTO schema_metadata (metadata_key, metadata_value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_metadata (metadata_key, metadata_value) VALUES (?, ?)",
                ("schema_name", SCHEMA_NAME),
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_metadata (metadata_key, metadata_value) VALUES (?, ?)",
                ("created_at", created_at),
            )

    def schema_version(self) -> int:
        """Return integer schema_version stored in schema_metadata."""
        with self.connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT metadata_value FROM schema_metadata WHERE metadata_key = 'schema_version'"
            ).fetchone()
            if row is None:
                raise ValueError("schema_version metadata missing")
            return int(row["metadata_value"])

    def table_names(self) -> frozenset[str]:
        """Return all user table names present in the database."""
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            return frozenset(row["name"] for row in rows)

    def snapshot(self, dst: str | Path, *, mode: int = 0o600) -> Path:
        """Take a consistent backup snapshot of this generation database."""
        return snapshot_sqlite(
            self.path,
            dst,
            busy_timeout_ms=self.busy_timeout_ms,
            mode=mode,
        )

    def check_integrity(self) -> bool:
        """Verify SQLite integrity_check and foreign_key_check are clean."""
        with self.connect(readonly=True) as conn:
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            if [row[0] for row in integrity_rows] != ["ok"]:
                return False
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            return len(fk_rows) == 0

    def save_regime_snapshot(
        self,
        regime: Mapping[str, Any],
        *,
        session: date | None = None,
        epoch_id: str | None = None,
        horizon: str | None = None,
        execution_valid: bool | None = None,
        staging_valid: bool | None = None,
        candidate_bar_quarantines: tuple[str, ...] = (),
    ) -> None:
        """Persist one idempotent post-resolution regime observation."""
        snapshot = dict(regime)
        if session is not None or epoch_id is not None or horizon is not None:
            if (
                not isinstance(session, date)
                or isinstance(session, datetime)
                or not isinstance(epoch_id, str)
                or not epoch_id.strip()
                or not isinstance(horizon, str)
                or not horizon.strip()
                or not isinstance(execution_valid, bool)
                or not isinstance(staging_valid, bool)
            ):
                raise ValueError("regime snapshot governance metadata is incomplete")
            quarantines = sorted(set(candidate_bar_quarantines))
            if any(not ticker or ticker != ticker.upper() for ticker in quarantines):
                raise ValueError("regime snapshot candidate quarantine is invalid")
            snapshot.update(
                {
                    "session": session.isoformat(),
                    "epoch_id": epoch_id,
                    "horizon": horizon,
                    "screening_status": "valid" if staging_valid else "degraded",
                    "execution_valid": execution_valid,
                    "staging_valid": staging_valid,
                    "candidate_bar_quarantines": quarantines,
                }
            )

        session_str = str(
            snapshot.get("session")
            or datetime.now(timezone.utc).date().isoformat()
        )
        resolved_epoch = str(snapshot.get("epoch_id") or "")
        regime_label = str(
            snapshot.get("overall_regime")
            or snapshot.get("regime")
            or snapshot.get("regime_label")
            or snapshot.get("label")
            or "unknown"
        )
        raw_vix = snapshot.get(
            "vix_close", snapshot.get("vix_level", snapshot.get("vix"))
        )
        vix_close = None if raw_vix is None else str(raw_vix)
        captured_at = str(
            snapshot.get("timestamp") or _utc_now_iso()
        )
        comparable_payload = {k: v for k, v in snapshot.items() if k != "timestamp"}
        payload_json, payload_sha256 = _canonical_json_and_sha256(comparable_payload)

        with self.transaction(immediate=True) as conn:
            existing = conn.execute(
                """SELECT epoch_id, payload_json, payload_sha256
                   FROM regime_snapshots WHERE session = ?""",
                (session_str,),
            ).fetchone()
            if existing is not None:
                actual_sha = hashlib.sha256(
                    existing["payload_json"].encode("utf-8")
                ).hexdigest()
                if actual_sha != existing["payload_sha256"]:
                    raise ValueError(
                        f"regime_snapshots digest mismatch for session {session_str!r}"
                    )
                existing_payload = json.loads(existing["payload_json"])
                if existing_payload == comparable_payload:
                    return
                if (
                    existing_payload.get("staging_valid") is False
                    and staging_valid is True
                ):
                    raise ValueError(
                        "degraded regime snapshot cannot be promoted to clean evidence"
                    )
                raise ValueError("regime snapshot replay has unequal payload")
            conn.execute(
                """INSERT INTO regime_snapshots (
                       session, epoch_id, regime_label, vix_close,
                       payload_json, payload_sha256, captured_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_str,
                    resolved_epoch,
                    regime_label,
                    vix_close,
                    payload_json,
                    payload_sha256,
                    captured_at,
                ),
            )
        logger.info("Saved regime snapshot for session %s", session_str)

    def load_regime_history(self) -> list[dict[str, Any]]:
        """Read all regime snapshots ordered by session (strictly read-only)."""
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                """SELECT session, payload_json, payload_sha256, captured_at
                   FROM regime_snapshots ORDER BY session"""
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            actual_sha = hashlib.sha256(
                row["payload_json"].encode("utf-8")
            ).hexdigest()
            if actual_sha != row["payload_sha256"]:
                raise ValueError(
                    f"regime_snapshots digest mismatch for session {row['session']!r}"
                )
            entry = dict(json.loads(row["payload_json"]))
            entry.setdefault("session", row["session"])
            entry.setdefault("timestamp", row["captured_at"])
            results.append(entry)
        return results

    def load_latest_regime(self) -> dict[str, Any] | None:
        """Load the most recent regime snapshot without any disk writes."""
        history = self.load_regime_history()
        return history[-1] if history else None


__all__ = [
    "GENERATION_DB_FILENAME",
    "SCHEMA_VERSION",
    "SCHEMA_NAME",
    "DEFAULT_BUSY_TIMEOUT_MS",
    "SHARED_TABLES",
    "COHORT_TABLES",
    "ALL_TABLES",
    "DDL_STATEMENTS",
    "GenerationDB",
]
