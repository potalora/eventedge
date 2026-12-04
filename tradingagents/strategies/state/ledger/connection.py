"""SQLite connection, schema initialization, and canonical codec helpers.

Wraps ``GenerationDB`` (WAL mode, ``PRAGMA busy_timeout=10000``,
``PRAGMA foreign_keys=ON``, ``PRAGMA synchronous=FULL``) via shared
``orchestration._io.connect_sqlite`` and enforces ``contextlib.closing``.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, datetime, time, timezone
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
from typing import Iterator, Mapping, TypeVar

from tradingagents.strategies.execution.ids import (
    canonical_json as _canonical_json,
    canonical_json_value as _canonical_json_value,
    stable_id,
)
from tradingagents.strategies.orchestration._io import connect_sqlite
from tradingagents.strategies.orchestration.trading_calendar import session_close
from tradingagents.strategies.state.generation_db import (
    DDL_STATEMENTS,
    DEFAULT_BUSY_TIMEOUT_MS,
    SCHEMA_NAME,
    SCHEMA_VERSION as GENERATION_SCHEMA_VERSION,
    SUPPORTED_READONLY_SCHEMA_VERSIONS,
    GenerationDB,
    _SAVEPOINT_COUNTER,
    effective_immutable,
)


SCHEMA_VERSION = GENERATION_SCHEMA_VERSION
_OPENING_AT = datetime(1970, 1, 1)
_T = TypeVar("_T")


class LedgerConflictError(ValueError):
    """A stable ledger identity was reused with different content."""


class MissingMarkError(ValueError):
    """An authoritative valuation was attempted without every required mark."""


_IDENTITY_COLUMNS = {
    "schema_metadata": "metadata_key",
    "signals": "signal_id",
    "order_intents": "intent_id",
    "cash_events": "cash_event_id",
}
_ALLOWED_INSERT_COLUMNS = {
    "schema_metadata": frozenset({"metadata_key", "metadata_value"}),
    "signals": frozenset(
        {
            "signal_id",
            "epoch_id",
            "policy_id",
            "event_key",
            "strategy",
            "ticker",
            "direction",
            "event_at",
            "observed_at",
            "reference_session",
            "reference_close",
            "decision_at",
            "evidence_hash",
        }
    ),
    "order_intents": frozenset(
        {
            "intent_id",
            "cohort_id",
            "side",
            "requested_qty",
            "created_at",
            "eligible_session",
            "price_rule",
            "status",
            "stop_price",
            "external_order_id",
            "terminal_at",
            "terminal_reason",
            "meta_json",
        }
    ),
    "cash_events": frozenset(
        {
            "cash_event_id",
            "cohort_id",
            "session",
            "event_type",
            "amount",
            "effective_at",
            "detail",
        }
    ),
}


def _decimal(value: str | Decimal) -> Decimal:
    return Decimal(value)


def _date(value: str | date) -> date:
    return (
        value
        if isinstance(value, date) and not isinstance(value, datetime)
        else date.fromisoformat(value)
    )


def _datetime(value: str | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _encode(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bool):
        return int(value)
    return value


def _require_timezone_aware(value: datetime, label: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise MissingMarkError(f"{label} must be timezone-aware")


def _session_timestamp(session: date) -> datetime:
    return datetime.combine(session, time.min, tzinfo=timezone.utc)


def _session_close_timestamp(session: date) -> datetime:
    return session_close(session)


def _read_schema_version(conn: sqlite3.Connection) -> int:
    meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_metadata'"
    ).fetchone()
    if meta is None:
        raise ValueError("schema_metadata table missing")
    row = conn.execute(
        "SELECT metadata_value FROM schema_metadata WHERE metadata_key = 'schema_version'"
    ).fetchone()
    if row is None:
        raise ValueError("schema_version metadata missing")
    return int(row["metadata_value"])


class LedgerConnection:
    """Base connection & transaction management backed by ``GenerationDB``."""

    db: GenerationDB
    path: Path
    cohort_id: str
    _connection: sqlite3.Connection
    _read_only: bool
    _owns_connection: bool
    _session_opening_equity: dict[date, Decimal]
    _active_p0_session: date | None

    def _init_connection(
        self,
        path_or_db: Path | str | GenerationDB,
        cohort_id: str,
        initial_cash: Decimal,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        if not isinstance(initial_cash, Decimal):
            raise TypeError("initial_cash must be Decimal")
        if not isinstance(cohort_id, str) or not cohort_id.strip():
            raise ValueError("cohort_id must be a nonempty string")
        self._owns_connection = True
        self._session_opening_equity = {}
        self._active_p0_session = None
        if isinstance(path_or_db, GenerationDB):
            if path_or_db.readonly:
                raise PermissionError(
                    "cannot initialize writable ledger on readonly GenerationDB"
                )
            self.db = path_or_db
            self.path = path_or_db.path
            self.cohort_id = cohort_id
            self._read_only = False
            shared = connection if connection is not None else path_or_db.shared_connection
            if shared is not None:
                self._connection = shared
                self._owns_connection = False
            else:
                self._connection = connect_sqlite(
                    self.path,
                    readonly=False,
                    busy_timeout_ms=busy_timeout_ms,
                    isolation_level=None,
                )
        elif str(path_or_db) == ":memory:":
            self.path = Path(":memory:")
            self.db = None  # type: ignore[assignment]
            self.cohort_id = cohort_id
            self._read_only = False
            if connection is not None:
                self._connection = connection
                self._owns_connection = False
            else:
                conn = sqlite3.connect(":memory:", isolation_level=None)
                conn.row_factory = sqlite3.Row
                conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
                conn.execute("PRAGMA foreign_keys=ON")
                for stmt in DDL_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata (metadata_key, metadata_value) VALUES (?, ?)",
                    ("schema_version", str(SCHEMA_VERSION)),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_metadata (metadata_key, metadata_value) VALUES (?, ?)",
                    ("schema_name", SCHEMA_NAME),
                )
                self._connection = conn
        else:
            self.path = Path(path_or_db)
            self.db = GenerationDB(self.path, busy_timeout_ms=busy_timeout_ms)
            self.cohort_id = cohort_id
            self._read_only = False
            if connection is not None:
                self._connection = connection
                self._owns_connection = False
            else:
                self._connection = connect_sqlite(
                    self.path,
                    readonly=False,
                    busy_timeout_ms=busy_timeout_ms,
                    isolation_level=None,
                )
        try:
            version = _read_schema_version(self._connection)
            if version != SCHEMA_VERSION:
                raise ValueError(
                    f"writable PortfolioLedger requires schema v{SCHEMA_VERSION}, got v{version}"
                )
            self._initialize_cohort(initial_cash)
        except BaseException:
            self.close()
            raise

    @classmethod
    def _open_readonly_connection(
        cls,
        path_or_db: Path | str | GenerationDB,
        *,
        cohort_id: str | None = None,
        immutable: bool = False,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> tuple[GenerationDB, Path, str, sqlite3.Connection]:
        if isinstance(path_or_db, GenerationDB):
            db = path_or_db
            path = db.path
            use_immutable = effective_immutable(path, immutable or db.immutable)
        else:
            path = Path(path_or_db)
            if not os.path.lexists(path):
                raise FileNotFoundError(path)
            use_immutable = effective_immutable(path, immutable)
            db = GenerationDB.open_readonly(
                path, busy_timeout_ms=busy_timeout_ms, immutable=use_immutable
            )
        conn = connect_sqlite(
            path,
            readonly=True,
            busy_timeout_ms=busy_timeout_ms,
            immutable=use_immutable,
            isolation_level=None,
        )
        try:
            version = _read_schema_version(conn)
            if version not in SUPPORTED_READONLY_SCHEMA_VERSIONS:
                raise ValueError(
                    f"unsupported ledger schema_version {version}; "
                    f"supported read-only versions: {sorted(SUPPORTED_READONLY_SCHEMA_VERSIONS)}"
                )
            resolved_cohort = cohort_id
            if resolved_cohort is None:
                cohort_rows = conn.execute(
                    "SELECT cohort_id FROM accounting_state ORDER BY cohort_id"
                ).fetchall()
                if len(cohort_rows) == 1:
                    resolved_cohort = str(cohort_rows[0]["cohort_id"])
                else:
                    meta_row = conn.execute(
                        "SELECT metadata_value FROM schema_metadata WHERE metadata_key = 'cohort_id'"
                    ).fetchone()
                    if meta_row is not None and len(cohort_rows) <= 1:
                        resolved_cohort = str(meta_row["metadata_value"])
                    elif not cohort_rows:
                        raise ValueError(f"not an initialized PortfolioLedger: {path}")
                    else:
                        raise ValueError(
                            f"cohort_id is required when opening multi-cohort database: {path}"
                        )
            cash_row = conn.execute(
                """SELECT amount FROM cash_events
                   WHERE cohort_id = ? AND event_type = 'opening'
                   ORDER BY cash_event_id LIMIT 1""",
                (resolved_cohort,),
            ).fetchone()
            if cash_row is None:
                raise ValueError(
                    f"ledger has no opening cash event for {resolved_cohort!r}: {path}"
                )
            Decimal(str(cash_row["amount"]))
        except BaseException:
            conn.close()
            raise
        return db, path, resolved_cohort, conn

    @property
    def connection(self) -> sqlite3.Connection:
        """Expose the connection for bounded administrative inspection/tests."""
        return self._connection

    def close(self) -> None:
        if not getattr(self, "_owns_connection", True):
            return
        conn = getattr(self, "_connection", None)
        if conn is not None:
            with closing(conn):
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._connection.in_transaction:
            sp_name = f"sp_{next(_SAVEPOINT_COUNTER)}"
            self._connection.execute(f"SAVEPOINT {sp_name}")
            try:
                yield self._connection
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    self._connection.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            else:
                if self._connection.in_transaction:
                    self._connection.execute(f"RELEASE SAVEPOINT {sp_name}")
            return
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
        except BaseException:
            if self._connection.in_transaction:
                self._connection.execute("ROLLBACK")
            raise
        else:
            if self._connection.in_transaction:
                self._connection.execute("COMMIT")

    def _initialize_cohort(self, initial_cash: Decimal) -> None:
        with self.transaction():
            opening_id = stable_id("cash", self.cohort_id, "opening")
            self._insert_idempotent(
                "cash_events",
                "cash_event_id",
                opening_id,
                {
                    "cash_event_id": opening_id,
                    "cohort_id": self.cohort_id,
                    "session": None,
                    "event_type": "opening",
                    "amount": initial_cash,
                    "effective_at": _OPENING_AT,
                    "detail": "initial cohort capital",
                },
            )

    def _insert_row_idempotent(
        self,
        table: str,
        id_column: str,
        values: Mapping[str, object],
        *,
        compare_columns: tuple[str, ...] | None = None,
    ) -> bool:
        """Insert one row by primary key; raise LedgerConflictError if payload differs."""
        encoded = {key: _encode(value) for key, value in values.items()}
        identity = encoded[id_column]
        existing = self._connection.execute(
            f"SELECT * FROM {table} WHERE {id_column} = ?", (identity,)
        ).fetchone()
        if existing is not None:
            cols = compare_columns or tuple(encoded)
            if any(existing[col] != encoded[col] for col in cols):
                raise LedgerConflictError(f"conflicting {table} identity {identity}")
            return False
        cols_sql = ", ".join(encoded)
        marks_sql = ", ".join("?" for _ in encoded)
        self._connection.execute(
            f"INSERT INTO {table} ({cols_sql}) VALUES ({marks_sql})",
            tuple(encoded.values()),
        )
        return True

    def _insert_idempotent(
        self,
        table: str,
        identity_column: str,
        identity: str,
        values: dict[str, object],
    ) -> bool:
        if _IDENTITY_COLUMNS.get(table) != identity_column:
            raise ValueError(f"unapproved ledger table or identity column: {table}")
        if (
            set(values) != _ALLOWED_INSERT_COLUMNS[table]
            or values.get(identity_column) != identity
        ):
            raise ValueError(f"unapproved ledger columns for {table}")
        return self._insert_row_idempotent(table, identity_column, values)

    @staticmethod
    def _encode(value: object) -> object:
        return _encode(value)

    @staticmethod
    def _require_timezone_aware(value: datetime, label: str) -> None:
        _require_timezone_aware(value, label)

    @staticmethod
    def _session_timestamp(session: date) -> datetime:
        return _session_timestamp(session)

    @staticmethod
    def _session_close_timestamp(session: date) -> datetime:
        return _session_close_timestamp(session)
