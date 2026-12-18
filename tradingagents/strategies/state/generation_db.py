"""Unified single-SQLite-per-generation database schema (v3) and accessor.

Stores all shared once-per-session tables and cohort-scoped tables in a single
WAL-mode ``generation.sqlite3`` (29 tables + 1 read-only ``accounting_state``
VIEW).
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
import hashlib
import itertools
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable, Iterator, Mapping

from tradingagents.strategies._io import (
    connect_sqlite,
    open_sqlite,
    snapshot_sqlite,
)
from tradingagents.strategies.ids import sha256_canonical, stable_id
from tradingagents.strategies.metrics.models import (
    VALID_CANDIDATE_ISSUE_SEVERITIES,
    VALID_CANDIDATE_REASON_CODES,
    CandidateInputIssue,
    CandidateIssueSeverity,
    MetricEpoch,
    StrategyHealthRecord,
    parse_candidate_issue_payload,
)
from tradingagents.strategies.trading_calendar import XNYSCalendar

logger = logging.getLogger(__name__)


GENERATION_DB_FILENAME: str = "generation.sqlite3"
SCHEMA_VERSION: int = 3
SCHEMA_NAME: str = "eventedge_generation_db_v3"
SUPPORTED_READONLY_SCHEMA_VERSIONS: frozenset[int] = frozenset({3})
DEFAULT_BUSY_TIMEOUT_MS: int = 10000

SHARED_TABLES: frozenset[str] = frozenset(
    {
        "schema_metadata",
        "metric_epochs",
        "signals",
        "signal_candidate_contexts",
        "marks",
        "corporate_actions",
        "benchmark_observations",
        "strategy_health",
        "regime_snapshots",
        "outcomes",
        "candidate_input_issues",
        "skipped_events",
    }
)

V3_OPTIONAL_READONLY_TABLES: frozenset[str] = frozenset({"skipped_events"})

COHORT_TABLES: frozenset[str] = frozenset(
    {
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
        "exit_intent_lots",
        "lot_action_applications",
        "intent_action_adjustments",
        "ticker_quarantines",
    }
)

V3_TABLES: frozenset[str] = SHARED_TABLES | COHORT_TABLES
V3_VIEWS: frozenset[str] = frozenset({"accounting_state"})
ALL_TABLES: frozenset[str] = V3_TABLES

# Canonical v3 DDL: 12 shared tables + 17 cohort/ledger tables + 1 VIEW + indexes.
DDL_STATEMENTS: tuple[str, ...] = (
    # ------------------------------------------------------------------
    # Shared tables (12) — written once per session across all cohorts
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
        reference_close TEXT,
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
        payment_observed_at TEXT,
        source TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        verified INTEGER NOT NULL CHECK(verified IN (0, 1))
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
    """CREATE TABLE IF NOT EXISTS skipped_events (
        epoch_id TEXT NOT NULL,
        policy_id TEXT NOT NULL,
        session TEXT NOT NULL,
        event_key TEXT NOT NULL,
        strategy TEXT NOT NULL,
        PRIMARY KEY(epoch_id, policy_id, session, event_key, strategy)
    )""",
    # ------------------------------------------------------------------
    # Cohort-scoped & ledger-engine tables (17)
    # ------------------------------------------------------------------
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
        status TEXT NOT NULL CHECK(status IN ('pending','filled','rejected','cancelled','expired')),
        stop_price TEXT,
        external_order_id TEXT,
        terminal_at TEXT,
        terminal_reason TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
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
        action_id TEXT NOT NULL REFERENCES corporate_actions(action_id),
        lot_id TEXT REFERENCES lots(lot_id),
        session TEXT NOT NULL,
        direction TEXT NOT NULL,
        amount TEXT NOT NULL,
        payment_date TEXT,
        settled_session TEXT,
        UNIQUE(cohort_id, action_id, lot_id)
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
    """CREATE TABLE IF NOT EXISTS exit_intent_lots (
        intent_id TEXT NOT NULL REFERENCES order_intents(intent_id),
        lot_id TEXT NOT NULL REFERENCES lots(lot_id),
        quantity INTEGER NOT NULL,
        PRIMARY KEY(intent_id, lot_id),
        UNIQUE(lot_id, intent_id)
    )""",
    """CREATE TABLE IF NOT EXISTS lot_action_applications (
        application_id TEXT PRIMARY KEY,
        action_id TEXT NOT NULL REFERENCES corporate_actions(action_id),
        lot_id TEXT NOT NULL REFERENCES lots(lot_id),
        applied_at TEXT NOT NULL,
        detail TEXT NOT NULL,
        UNIQUE(action_id, lot_id)
    )""",
    """CREATE TABLE IF NOT EXISTS intent_action_adjustments (
        adjustment_id TEXT PRIMARY KEY,
        action_id TEXT NOT NULL REFERENCES corporate_actions(action_id),
        intent_id TEXT NOT NULL REFERENCES order_intents(intent_id),
        adjustment_sequence INTEGER NOT NULL,
        original_qty INTEGER NOT NULL,
        adjusted_qty INTEGER NOT NULL,
        original_stop_price TEXT,
        adjusted_stop_price TEXT,
        applied_at TEXT NOT NULL,
        UNIQUE(action_id, intent_id)
    )""",
    """CREATE TABLE IF NOT EXISTS ticker_quarantines (
        quarantine_id TEXT PRIMARY KEY,
        cohort_id TEXT NOT NULL,
        ticker TEXT NOT NULL,
        reason TEXT NOT NULL,
        quarantined_at TEXT NOT NULL,
        UNIQUE(cohort_id, ticker, reason)
    )""",
    # ------------------------------------------------------------------
    # Read-only compatibility VIEW for cohort discovery (exact Decimal
    # totals are computed in Python by PortfolioLedger._accounting_summary)
    # ------------------------------------------------------------------
    """CREATE VIEW IF NOT EXISTS accounting_state AS
        SELECT DISTINCT cohort_id
        FROM cash_events
        WHERE event_type = 'opening'""",
    # ------------------------------------------------------------------
    # Indexes — shared tables
    # ------------------------------------------------------------------
    """CREATE INDEX IF NOT EXISTS ix_signals_session_strategy
        ON signals(reference_session, strategy, ticker)""",
    """CREATE INDEX IF NOT EXISTS ix_signals_epoch_policy
        ON signals(epoch_id, policy_id, reference_session)""",
    """CREATE INDEX IF NOT EXISTS ix_corporate_actions_ticker_session
        ON corporate_actions(ticker, session)""",
    """CREATE INDEX IF NOT EXISTS ix_strategy_health_epoch_session
        ON strategy_health(epoch_id, session, strategy)""",
    """CREATE INDEX IF NOT EXISTS ix_regime_snapshots_epoch
        ON regime_snapshots(epoch_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_outcomes_epoch_strategy
        ON outcomes(epoch_id, strategy, entry_session)""",
    """CREATE INDEX IF NOT EXISTS ix_candidate_input_issues_epoch_session
        ON candidate_input_issues(epoch_id, session)""",
    """CREATE INDEX IF NOT EXISTS ix_skipped_events_epoch_policy
        ON skipped_events(epoch_id, policy_id, session)""",
    # ------------------------------------------------------------------
    # Indexes — cohort-scoped tables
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
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SAVEPOINT_COUNTER = itertools.count(1)


def effective_immutable(path: Path, requested_immutable: bool) -> bool:
    """Only honor SQLite immutable=1 when requested and no active WAL/SHM sidecar exists."""
    if not requested_immutable:
        return False
    wal_path = Path(f"{path}-wal")
    shm_path = Path(f"{path}-shm")
    try:
        if wal_path.exists() and wal_path.stat().st_size > 0:
            return False
        if shm_path.exists():
            return False
    except OSError:
        return False
    return True


class GenerationDB:
    """Unified single-SQLite-per-generation database handle.

    Every connection is opened through ``strategies._io`` with WAL mode,
    ``PRAGMA busy_timeout=10000``, ``PRAGMA foreign_keys=ON``, and
    ``PRAGMA synchronous=FULL``.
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
        self._calendar = XNYSCalendar()
        if self.readonly:
            if shared_connection:
                raise ValueError("shared_connection=True requires readonly=False")
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            version = self.schema_version()
            if version not in SUPPORTED_READONLY_SCHEMA_VERSIONS:
                raise ValueError(
                    f"unsupported generation database schema_version: {version}"
                )
            present_tables = self.table_names()
            present_relations = present_tables | self.view_names()
            missing = (V3_TABLES - V3_OPTIONAL_READONLY_TABLES) - present_tables
            if "accounting_state" not in present_relations:
                missing = missing | {"accounting_state"}
            if missing:
                raise ValueError(
                    f"generation database schema incomplete; missing tables: {sorted(missing)}"
                )
        else:
            if self.immutable:
                raise ValueError("immutable=True requires readonly=True")
            if shared_connection:
                self._shared_connection = connect_sqlite(
                    self.path,
                    readonly=False,
                    busy_timeout_ms=self.busy_timeout_ms,
                    isolation_level=None,
                )
                self._shared_conn_thread_id = threading.get_ident()
            try:
                self.initialize()
            except BaseException:
                self.close()
                raise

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
        """Open an existing v3 generation database in strict read-only mode."""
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
        immutable: bool | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """Yield a managed SQLite connection with closing() enforced."""
        use_ro = self.readonly if readonly is None else bool(readonly)
        if self.readonly and not use_ro:
            raise PermissionError("GenerationDB was opened readonly")
        shared = self.shared_connection
        if (
            shared is not None
            and not self.readonly
            and (not use_ro or shared.in_transaction)
        ):
            yield shared
            return
        req_immutable = (
            self.immutable
            if immutable is None
            else (bool(immutable) or self.immutable)
        )
        use_immutable = (
            effective_immutable(self.path, req_immutable) if use_ro else False
        )
        with open_sqlite(
            self.path,
            readonly=use_ro,
            busy_timeout_ms=self.busy_timeout_ms,
            immutable=use_immutable,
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
                sp_name = f"sp_{next(_SAVEPOINT_COUNTER)}"
                shared.execute(f"SAVEPOINT {sp_name}")
                try:
                    yield shared
                except BaseException:
                    if shared.in_transaction:
                        shared.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        shared.execute(f"RELEASE SAVEPOINT {sp_name}")
                    raise
                else:
                    if shared.in_transaction:
                        shared.execute(f"RELEASE SAVEPOINT {sp_name}")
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

    @staticmethod
    def _validate_writable_schema_version(conn: sqlite3.Connection) -> None:
        meta_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_metadata'"
        ).fetchone()
        if meta_exists is not None:
            row = conn.execute(
                "SELECT metadata_value FROM schema_metadata WHERE metadata_key = 'schema_version'"
            ).fetchone()
            if row is not None and int(row["metadata_value"]) != SCHEMA_VERSION:
                raise ValueError(
                    f"cannot open schema v{row['metadata_value']} generation database "
                    f"for write (expected schema v{SCHEMA_VERSION}); "
                    "use open_readonly() for historical generations"
                )

    @staticmethod
    def _signals_reference_close_notnull(conn: sqlite3.Connection) -> bool:
        table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'signals'"
        ).fetchone()
        if table_exists is None:
            return False
        for col in conn.execute("PRAGMA table_info(signals)").fetchall():
            if str(col["name"]) == "reference_close":
                return int(col["notnull"]) == 1
        return False

    def initialize(self) -> None:
        """Idempotently create all 29 v3 tables, 1 view, indexes, and schema_metadata."""
        if self.readonly:
            raise PermissionError("cannot initialize readonly GenerationDB")
        created_at = _utc_now_iso()
        with self.connect(readonly=False) as conn:
            self._validate_writable_schema_version(conn)
            if self._signals_reference_close_notnull(conn):
                if conn.in_transaction:
                    raise RuntimeError(
                        "cannot migrate signals table inside an active transaction"
                    )
                conn.execute("PRAGMA foreign_keys = OFF")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self._validate_writable_schema_version(conn)
                    if self._signals_reference_close_notnull(conn):
                        conn.execute("DROP TABLE IF EXISTS signals__migrated")
                        conn.execute(
                            """CREATE TABLE signals__migrated (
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
                                reference_close TEXT,
                                decision_at TEXT NOT NULL,
                                evidence_hash TEXT NOT NULL
                            )"""
                        )
                        conn.execute(
                            """INSERT INTO signals__migrated (
                                signal_id,
                                epoch_id,
                                policy_id,
                                event_key,
                                strategy,
                                ticker,
                                direction,
                                event_at,
                                observed_at,
                                reference_session,
                                reference_close,
                                decision_at,
                                evidence_hash
                            )
                            SELECT
                                signal_id,
                                epoch_id,
                                policy_id,
                                event_key,
                                strategy,
                                ticker,
                                direction,
                                event_at,
                                observed_at,
                                reference_session,
                                reference_close,
                                decision_at,
                                evidence_hash
                            FROM signals"""
                        )
                        conn.execute("DROP TABLE signals")
                        conn.execute(
                            "ALTER TABLE signals__migrated RENAME TO signals"
                        )
                        conn.execute(
                            """CREATE INDEX IF NOT EXISTS ix_signals_session_strategy
                                ON signals(reference_session, strategy, ticker)"""
                        )
                        conn.execute(
                            """CREATE INDEX IF NOT EXISTS ix_signals_epoch_policy
                                ON signals(epoch_id, policy_id, reference_session)"""
                        )
                        if conn.execute("PRAGMA foreign_key_check").fetchall():
                            raise RuntimeError(
                                "signals migration failed foreign_key_check"
                            )
                    conn.execute("COMMIT")
                finally:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    conn.execute("PRAGMA foreign_keys = ON")

        with self.transaction(immediate=True) as conn:
            self._validate_writable_schema_version(conn)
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
            meta_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_metadata'"
            ).fetchone()
            if meta_exists is None:
                raise ValueError("schema_metadata table missing")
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

    def view_names(self) -> frozenset[str]:
        """Return all user view names present in the database."""
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view' AND name NOT LIKE 'sqlite_%'"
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
        captured_at = str(snapshot.get("timestamp") or _utc_now_iso())
        comparable_payload = {k: v for k, v in snapshot.items() if k != "timestamp"}
        payload_json, payload_sha256 = sha256_canonical(comparable_payload)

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
                if (
                    existing["payload_sha256"] == payload_sha256
                    and existing["payload_json"] == payload_json
                ):
                    return
                existing_payload = json.loads(existing["payload_json"])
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

    # ------------------------------------------------------------------
    # Metric Epochs, Strategy Health, Candidate Input Issues & Skipped Events
    # ------------------------------------------------------------------

    def _require_writable(self) -> None:
        if self.readonly:
            raise PermissionError("cannot write to readonly GenerationDB")

    @staticmethod
    def _record_json(record: object) -> str:
        return json.dumps(
            asdict(record),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    _ISSUE_SELECT_COLS = "issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at"

    @staticmethod
    def _decode_epoch(payload: str) -> MetricEpoch:
        data = json.loads(payload)
        data["start_session"] = date.fromisoformat(data["start_session"])
        if data["end_session"] is not None:
            data["end_session"] = date.fromisoformat(data["end_session"])
        return MetricEpoch(**data)

    @staticmethod
    def _decode_health(payload: str) -> StrategyHealthRecord:
        data = json.loads(payload)
        data["session"] = date.fromisoformat(data["session"])
        return StrategyHealthRecord(**data)

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be positive")

    @staticmethod
    def _insert_immutable(
        conn: sqlite3.Connection, table: str, id_col: str, rec_id: str,
        payload: str, values: tuple[object, ...], insert_sql: str,
    ) -> None:
        row = conn.execute(f"SELECT payload_json FROM {table} WHERE {id_col} = ?", (rec_id,)).fetchone()
        if row is None:
            conn.execute(insert_sql, values)
        elif row[0] != payload:
            raise ValueError(f"immutable {id_col} {rec_id!r} has unequal payload")

    def save_epoch(self, epoch: MetricEpoch) -> None:
        self._require_writable()
        payload = self._record_json(epoch)
        with self.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT payload_json FROM metric_epochs WHERE epoch_id = ?", (epoch.epoch_id,)).fetchone()
            if existing is not None:
                if existing[0] != payload:
                    raise ValueError(f"immutable epoch_id {epoch.epoch_id!r} has unequal payload")
                return
            if epoch.status != "open" or epoch.end_session is not None:
                raise ValueError("new metric epoch must be open with no end session")
            conn.execute(
                "INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (epoch.epoch_id, epoch.generation_id, int(epoch.metric_schema_version), epoch.status, epoch.start_session.isoformat(), None, payload),
            )

    def load_epoch(self, epoch_id: str) -> MetricEpoch:
        with self.connect(readonly=True) as conn:
            row = conn.execute("SELECT payload_json FROM metric_epochs WHERE epoch_id = ?", (epoch_id,)).fetchone()
        if row is None:
            raise KeyError(epoch_id)
        return self._decode_epoch(row[0])

    def current_epoch(self, *, conn: sqlite3.Connection | None = None) -> MetricEpoch | None:
        sql = "SELECT payload_json FROM metric_epochs ORDER BY start_session DESC, epoch_id DESC LIMIT 1"
        if conn is not None:
            row = conn.execute(sql).fetchone()
        else:
            with self.connect(readonly=True) as active_conn:
                row = active_conn.execute(sql).fetchone()
        return self._decode_epoch(row[0]) if row else None

    def close_epoch(
        self, epoch_id: str, end_session: date, reason: str, invalid: bool = False,
        *, conn: sqlite3.Connection | None = None,
    ) -> MetricEpoch:
        self._require_writable()
        if not self._calendar.is_session(end_session):
            raise ValueError(f"{end_session} is not an XNYS session")
        target = "invalid" if invalid else "closed"

        def _apply(active: sqlite3.Connection) -> MetricEpoch:
            row = active.execute("SELECT payload_json FROM metric_epochs WHERE epoch_id = ?", (epoch_id,)).fetchone()
            if row is None:
                raise KeyError(epoch_id)
            current = self._decode_epoch(row[0])
            updated = replace(current, end_session=end_session, status=target, boundary_reason=reason)
            if current == updated:
                return current
            if current.status != "open":
                raise ValueError(f"conflicting epoch closure for {epoch_id!r}")
            if end_session < current.start_session:
                raise ValueError("epoch end session cannot precede start session")
            active.execute(
                "UPDATE metric_epochs SET status = ?, end_session = ?, payload_json = ? WHERE epoch_id = ?",
                (target, end_session.isoformat(), self._record_json(updated), epoch_id),
            )
            return updated

        if conn is not None:
            return _apply(conn)
        with self.transaction(immediate=True) as tx_conn:
            return _apply(tx_conn)

    def invalidate_epoch(
        self, epoch_id: str, end_session: date, reason: str, *, conn: sqlite3.Connection | None = None
    ) -> MetricEpoch:
        return self.close_epoch(epoch_id, end_session, reason, invalid=True, conn=conn)

    def save_strategy_health(self, health: StrategyHealthRecord) -> None:
        self._require_writable()
        payload = self._record_json(health)
        with self.transaction(immediate=True) as conn:
            self._insert_immutable(
                conn, "strategy_health", "health_id", health.health_id, payload,
                (health.health_id, health.epoch_id, health.session.isoformat(), health.strategy, health.status, payload),
                "INSERT INTO strategy_health (health_id, epoch_id, session, strategy, status, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
            )

    def read_strategy_health(
        self, epoch_id: str | None = None, *, session: date | None = None, limit: int = 1_000
    ) -> tuple[StrategyHealthRecord, ...]:
        self._validate_limit(limit)
        clauses, values = [], []
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            values.append(epoch_id)
        if session is not None:
            clauses.append("session = ?")
            values.append(session.isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                f"SELECT payload_json FROM strategy_health {where} ORDER BY session, health_id LIMIT ?",
                (*values, limit),
            ).fetchall()
        return tuple(self._decode_health(row[0]) for row in rows)

    @staticmethod
    def _decode_issue(row: Any) -> CandidateInputIssue:
        issue_id, epoch_id, sess_str, dep_kind, ticker, payload_json, created_at = row
        ok, rc, detail, sev, _ = parse_candidate_issue_payload(payload_json, str(dep_kind), allow_affected_cohorts=False)
        if not ok:
            raise ValueError("tampered candidate_input_issues payload")
        return CandidateInputIssue(str(issue_id), str(epoch_id), date.fromisoformat(str(sess_str)), str(dep_kind), str(ticker), rc, str(created_at), detail, sev)

    def record_candidate_input_issue(
        self, *, epoch_id: str, session: date, dependency_kind: str, ticker: str,
        reason_code: str, detail: str = "", created_at: str | None = None,
        severity: CandidateIssueSeverity = "provider_outage",
    ) -> CandidateInputIssue:
        """Idempotently persist one skipped non-held candidate input issue."""
        norm = str(ticker).strip().upper()
        issue_id = stable_id("candidate_input_issue", epoch_id, session.isoformat(), dependency_kind, norm)
        rec = CandidateInputIssue(issue_id, epoch_id, session, dependency_kind, norm, reason_code, created_at or _utc_now_iso(), detail[:256], severity)
        self.save_candidate_input_issue(rec)
        return rec

    def save_candidate_input_issue(self, record: CandidateInputIssue) -> None:
        self._require_writable()
        if not isinstance(record.reason_code, str) or record.reason_code not in VALID_CANDIDATE_REASON_CODES:
            raise ValueError(f"invalid candidate input issue reason_code: {record.reason_code!r}")
        if not isinstance(record.severity, str) or record.severity not in VALID_CANDIDATE_ISSUE_SEVERITIES:
            raise ValueError(f"invalid candidate input issue severity: {record.severity!r}")
        payload = json.dumps({"reason_code": record.reason_code, "detail": record.detail, "severity": record.severity}, sort_keys=True, separators=(",", ":"))
        with self.transaction(immediate=True) as conn:
            conn.execute(
                f"INSERT OR IGNORE INTO candidate_input_issues ({self._ISSUE_SELECT_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (record.issue_id, record.epoch_id, record.session.isoformat(), record.dependency_kind, record.ticker, payload, record.created_at),
            )

    def load_candidate_input_issue(
        self, *, epoch_id: str, session: date, dependency_kind: str, ticker: str
    ) -> CandidateInputIssue | None:
        with self.connect(readonly=True) as conn:
            row = conn.execute(
                f"SELECT {self._ISSUE_SELECT_COLS} FROM candidate_input_issues "
                "WHERE epoch_id = ? AND session = ? AND dependency_kind = ? AND ticker = ?",
                (epoch_id, session.isoformat(), dependency_kind, str(ticker).strip().upper()),
            ).fetchone()
        return self._decode_issue(row) if row is not None else None

    def read_candidate_input_issues(
        self, epoch_id: str, session: date | None = None, *, limit: int = 1_000
    ) -> tuple[CandidateInputIssue, ...]:
        self._validate_limit(limit)
        where = "WHERE epoch_id = ?" + (" AND session = ?" if session is not None else "")
        order = "ORDER BY dependency_kind, ticker" if session is not None else "ORDER BY session DESC, dependency_kind, ticker"
        params = (epoch_id, session.isoformat(), limit) if session is not None else (epoch_id, limit)
        with self.connect(readonly=True) as conn:
            rows = conn.execute(f"SELECT {self._ISSUE_SELECT_COLS} FROM candidate_input_issues {where} {order} LIMIT ?", params).fetchall()
        return tuple(self._decode_issue(r) for r in rows)

    def read_session_candidate_input_issues(self, epoch_id: str, session: date) -> tuple[CandidateInputIssue, ...]:
        return self.read_candidate_input_issues(epoch_id, session, limit=10_000)

    def inspect_session_candidate_input_issues(self, epoch_id: str, session: date) -> tuple[bool, list[dict[str, Any]]]:
        """Inspect persisted session issues fail-closed; returns ``(all_valid, raw_refs)``."""
        all_valid, refs = True, []
        with self.connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json "
                "FROM candidate_input_issues WHERE epoch_id = ? AND session = ? ORDER BY dependency_kind, ticker",
                (epoch_id, session.isoformat()),
            ).fetchall()
        for r_id, r_ep, r_sess, r_dep, r_tk, r_json in rows:
            ok, r_code, _, r_sev, _ = parse_candidate_issue_payload(r_json, str(r_dep), allow_affected_cohorts=False)
            all_valid = all_valid and ok
            refs.append({"issue_id": str(r_id), "epoch_id": str(r_ep), "session": str(r_sess), "dependency_kind": str(r_dep), "reason_code": r_code, "severity": r_sev, "ticker": str(r_tk)})
        return all_valid, refs

    def save_skipped_events(
        self, *, epoch_id: str, policy_id: str, session: date, events: Iterable[tuple[str, str]]
    ) -> int:
        """Persist isolated skipped ``(event_key, strategy)`` pairs idempotently."""
        self._require_writable()
        rows = sorted({(epoch_id, policy_id, session.isoformat(), str(ek).strip(), str(st).strip()) for ek, st in events if str(ek).strip() and str(st).strip()})
        if not rows:
            return 0
        with self.transaction(immediate=True) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO skipped_events (epoch_id, policy_id, session, event_key, strategy) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def read_skipped_events(
        self, epoch_id: str, *, policy_id: str | None = None, before_session: date | None = None, session: date | None = None
    ) -> frozenset[tuple[str, str]]:
        """Read skipped ``(event_key, strategy)`` pairs (empty on pre-gen_015 28-table DBs)."""
        with self.connect(readonly=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'skipped_events'").fetchone() is None:
                return frozenset()
            clauses, vals = ["epoch_id = ?"], [epoch_id]
            for col, val in (("policy_id = ?", policy_id), ("session < ?", before_session.isoformat() if before_session else None), ("session = ?", session.isoformat() if session else None)):
                if val is not None:
                    clauses.append(col)
                    vals.append(val)
            rows = conn.execute("SELECT event_key, strategy FROM skipped_events WHERE " + " AND ".join(clauses), vals).fetchall()
        return frozenset((str(r["event_key"]), str(r["strategy"])) for r in rows)


__all__ = [
    "GENERATION_DB_FILENAME",
    "SCHEMA_VERSION",
    "SCHEMA_NAME",
    "SUPPORTED_READONLY_SCHEMA_VERSIONS",
    "DEFAULT_BUSY_TIMEOUT_MS",
    "SHARED_TABLES",
    "V3_OPTIONAL_READONLY_TABLES",
    "COHORT_TABLES",
    "V3_TABLES",
    "V3_VIEWS",
    "ALL_TABLES",
    "DDL_STATEMENTS",
    "GenerationDB",
]
