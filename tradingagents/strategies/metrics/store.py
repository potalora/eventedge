"""Unified SQLite persistence for derived metrics-v2 records.

Backed by ``GenerationDB`` (``generation.sqlite3``) via ``open_sqlite`` /
``closing()`` with ``PRAGMA busy_timeout=10000``.
"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from tradingagents.strategies.execution.ids import stable_id
from tradingagents.strategies.state.generation_db import (
    DEFAULT_BUSY_TIMEOUT_MS,
    GenerationDB,
)

from .calendar import XNYSCalendar
from .models import (
    CandidateInputIssue,
    MetricEpoch,
    OutcomeRecord,
    StrategyHealthRecord,
)


_AUXILIARY_METRIC_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS outcome_inputs (
        input_id TEXT PRIMARY KEY,
        ticker TEXT NOT NULL,
        session TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (ticker, session)
    )""",
)


class MetricStore:
    """SQLite persistence for immutable, derived metrics-v2 records."""

    def __init__(
        self,
        db_or_path: GenerationDB | str | Path,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> None:
        self._calendar = XNYSCalendar()
        self._read_only = False
        self._immutable = False
        if isinstance(db_or_path, GenerationDB):
            if db_or_path.readonly:
                raise PermissionError(
                    "cannot initialize writable MetricStore on readonly GenerationDB"
                )
            self.db = db_or_path
        else:
            self.db = GenerationDB(Path(db_or_path), busy_timeout_ms=busy_timeout_ms)
        self.path = self.db.path
        with self.db.transaction(immediate=True) as conn:
            for stmt in _AUXILIARY_METRIC_DDL:
                conn.execute(stmt)

    @classmethod
    def open_existing(
        cls,
        db_or_path: GenerationDB | str | Path,
        *,
        immutable: bool = False,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> MetricStore:
        """Open an existing metric store in strict read-only mode."""
        if isinstance(db_or_path, GenerationDB):
            db = db_or_path
        else:
            target = Path(db_or_path)
            if not target.is_file():
                raise FileNotFoundError(target)
            db = GenerationDB.open_readonly(
                target, busy_timeout_ms=busy_timeout_ms, immutable=immutable
            )
        store = cls.__new__(cls)
        store.db = db
        store.path = db.path
        store._calendar = XNYSCalendar()
        store._read_only = True
        store._immutable = bool(immutable or db.immutable)
        return store

    @property
    def read_only(self) -> bool:
        return self._read_only

    def _connect(self):
        return self.db.connect(readonly=self._read_only)

    @staticmethod
    def _json(record: object) -> str:
        return json.dumps(
            asdict(record),
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    @staticmethod
    def _epoch(payload: str) -> MetricEpoch:
        data = json.loads(payload)
        data["start_session"] = date.fromisoformat(data["start_session"])
        if data["end_session"] is not None:
            data["end_session"] = date.fromisoformat(data["end_session"])
        return MetricEpoch(**data)

    @staticmethod
    def _outcome(payload: str) -> OutcomeRecord:
        data = json.loads(payload)
        if "analysis_status" not in data:
            data.update(
                analysis_status="legacy_unknown",
                analysis_valid=False,
                analysis_admitted=False,
            )
        data["entry_session"] = date.fromisoformat(data["entry_session"])
        data["exit_session"] = date.fromisoformat(data["exit_session"])
        for field in ("entry_price", "exit_price", "raw_return", "signed_return"):
            if data[field] is not None:
                data[field] = Decimal(data[field])
        return OutcomeRecord(**data)

    @staticmethod
    def _health(payload: str) -> StrategyHealthRecord:
        data = json.loads(payload)
        data["session"] = date.fromisoformat(data["session"])
        return StrategyHealthRecord(**data)

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit must be positive")

    @staticmethod
    def _insert_immutable(
        conn: sqlite3.Connection,
        *,
        table: str,
        id_column: str,
        record_id: str,
        payload: str,
        values: tuple[object, ...],
        insert_sql: str,
    ) -> None:
        row = conn.execute(
            f"SELECT payload_json FROM {table} WHERE {id_column} = ?",
            (record_id,),
        ).fetchone()
        if row is None:
            conn.execute(insert_sql, values)
            return
        if row[0] != payload:
            raise ValueError(
                f"immutable {id_column} {record_id!r} has unequal payload"
            )

    # ------------------------------------------------------------------
    # Metric Epochs
    # ------------------------------------------------------------------

    def save_epoch(self, epoch: MetricEpoch) -> None:
        payload = self._json(epoch)
        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT payload_json FROM metric_epochs WHERE epoch_id = ?",
                (epoch.epoch_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != payload:
                    raise ValueError(
                        f"immutable epoch_id {epoch.epoch_id!r} has unequal payload"
                    )
                return
            if epoch.status != "open" or epoch.end_session is not None:
                raise ValueError("new metric epoch must be open with no end session")
            conn.execute(
                """INSERT INTO metric_epochs (
                       epoch_id, generation_id, schema_version, status,
                       start_session, end_session, payload_json
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch.epoch_id,
                    epoch.generation_id,
                    int(epoch.metric_schema_version),
                    epoch.status,
                    epoch.start_session.isoformat(),
                    None,
                    payload,
                ),
            )

    def load_epoch(self, epoch_id: str) -> MetricEpoch:
        with self.db.connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT payload_json FROM metric_epochs WHERE epoch_id = ?",
                (epoch_id,),
            ).fetchone()
        if row is None:
            raise KeyError(epoch_id)
        return self._epoch(row[0])

    def current_epoch(self) -> MetricEpoch | None:
        with self.db.connect(readonly=True) as conn:
            row = conn.execute(
                """SELECT payload_json FROM metric_epochs
                   ORDER BY start_session DESC, epoch_id DESC LIMIT 1"""
            ).fetchone()
        return self._epoch(row[0]) if row else None

    def close_epoch(
        self,
        epoch_id: str,
        end_session: date,
        reason: str,
        invalid: bool = False,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> MetricEpoch:
        if not self._calendar.is_session(end_session):
            raise ValueError(f"{end_session} is not an XNYS session")
        target_status = "invalid" if invalid else "closed"

        def _apply(active_conn: sqlite3.Connection) -> MetricEpoch:
            row = active_conn.execute(
                "SELECT payload_json FROM metric_epochs WHERE epoch_id = ?",
                (epoch_id,),
            ).fetchone()
            if row is None:
                raise KeyError(epoch_id)
            current = self._epoch(row[0])
            updated = replace(
                current,
                end_session=end_session,
                status=target_status,
                boundary_reason=reason,
            )
            if current == updated:
                return current
            if current.status != "open":
                raise ValueError(f"conflicting epoch closure for {epoch_id!r}")
            if end_session < current.start_session:
                raise ValueError("epoch end session cannot precede start session")
            active_conn.execute(
                """UPDATE metric_epochs
                   SET status = ?, end_session = ?, payload_json = ?
                   WHERE epoch_id = ?""",
                (target_status, end_session.isoformat(), self._json(updated), epoch_id),
            )
            return updated

        if conn is not None:
            return _apply(conn)
        with self.db.transaction(immediate=True) as tx_conn:
            return _apply(tx_conn)

    def invalidate_epoch(
        self,
        epoch_id: str,
        end_session: date,
        reason: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> MetricEpoch:
        return self.close_epoch(epoch_id, end_session, reason, invalid=True, conn=conn)

    # ------------------------------------------------------------------
    # Outcomes & Strategy Health
    # ------------------------------------------------------------------

    def upsert_outcome(self, outcome: OutcomeRecord) -> None:
        payload = self._json(outcome)
        with self.db.transaction(immediate=True) as conn:
            self._insert_immutable(
                conn,
                table="outcomes",
                id_column="outcome_id",
                record_id=outcome.outcome_id,
                payload=payload,
                values=(
                    outcome.outcome_id,
                    outcome.epoch_id,
                    outcome.signal_id,
                    outcome.strategy,
                    outcome.ticker,
                    outcome.entry_session.isoformat(),
                    outcome.exit_session.isoformat(),
                    int(outcome.holding_sessions),
                    payload,
                ),
                insert_sql=(
                    "INSERT INTO outcomes ("
                    "outcome_id, epoch_id, signal_id, strategy, ticker, "
                    "entry_session, exit_session, horizon_sessions, payload_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
            )

    def save_outcome_input(self, ticker: str, session: date, record: dict) -> None:
        identity = f"{ticker}/{session.isoformat()}"
        payload = json.dumps(
            record, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
        )
        with self.db.transaction(immediate=True) as conn:
            self._insert_immutable(
                conn,
                table="outcome_inputs",
                id_column="input_id",
                record_id=identity,
                payload=payload,
                values=(identity, ticker, session.isoformat(), payload),
                insert_sql="INSERT INTO outcome_inputs VALUES (?, ?, ?, ?)",
            )

    def load_outcome_input(self, ticker: str, session: date) -> dict | None:
        with self.db.connect(readonly=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcome_inputs'"
            ).fetchone()
            if exists is None:
                return None
            row = conn.execute(
                "SELECT payload_json FROM outcome_inputs WHERE ticker = ? AND session = ?",
                (ticker, session.isoformat()),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def outcome_ids(self) -> set[str]:
        with self.db.connect(readonly=True) as conn:
            return {row[0] for row in conn.execute("SELECT outcome_id FROM outcomes")}

    def load_outcome(self, outcome_id: str) -> OutcomeRecord:
        with self.db.connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT payload_json FROM outcomes WHERE outcome_id = ?",
                (outcome_id,),
            ).fetchone()
        if row is None:
            raise KeyError(outcome_id)
        return self._outcome(row[0])

    def read_outcomes(
        self, epoch_id: str, *, limit: int | None = None
    ) -> tuple[OutcomeRecord, ...]:
        if limit is not None:
            self._validate_limit(limit)
        sql = (
            "SELECT payload_json FROM outcomes WHERE epoch_id = ? "
            "ORDER BY exit_session, outcome_id"
        )
        params: tuple[object, ...] = (epoch_id,)
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        with self.db.connect(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(self._outcome(row[0]) for row in rows)

    def save_strategy_health(self, health: StrategyHealthRecord) -> None:
        payload = self._json(health)
        with self.db.transaction(immediate=True) as conn:
            self._insert_immutable(
                conn,
                table="strategy_health",
                id_column="health_id",
                record_id=health.health_id,
                payload=payload,
                values=(
                    health.health_id,
                    health.epoch_id,
                    health.session.isoformat(),
                    health.strategy,
                    health.status,
                    payload,
                ),
                insert_sql=(
                    "INSERT INTO strategy_health ("
                    "health_id, epoch_id, session, strategy, status, payload_json"
                    ") VALUES (?, ?, ?, ?, ?, ?)"
                ),
            )

    def load_strategy_health(self, health_id: str) -> StrategyHealthRecord:
        with self.db.connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT payload_json FROM strategy_health WHERE health_id = ?",
                (health_id,),
            ).fetchone()
        if row is None:
            raise KeyError(health_id)
        return self._health(row[0])

    def read_strategy_health(
        self,
        epoch_id: str | None = None,
        *,
        session: date | None = None,
        limit: int = 1_000,
    ) -> tuple[StrategyHealthRecord, ...]:
        self._validate_limit(limit)
        clauses: list[str] = []
        values: list[object] = []
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            values.append(epoch_id)
        if session is not None:
            clauses.append("session = ?")
            values.append(session.isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.connect(readonly=True) as conn:
            rows = conn.execute(
                f"SELECT payload_json FROM strategy_health {where} "
                "ORDER BY session, health_id LIMIT ?",
                (*values, limit),
            ).fetchall()
        return tuple(self._health(row[0]) for row in rows)

    # ------------------------------------------------------------------
    # Lightweight skipped-candidate input issues
    # ------------------------------------------------------------------

    @staticmethod
    def _decode_issue(row: tuple) -> CandidateInputIssue:
        issue_id, epoch_id, session_str, dep_kind, ticker, payload_json, created_at = row
        payload = json.loads(payload_json) if payload_json else {}
        if (
            not isinstance(payload, dict)
            or not (set(payload) <= {"reason_code", "detail"})
            or not isinstance(payload.get("reason_code"), str)
            or not payload["reason_code"]
            or not isinstance(payload.get("detail", ""), str)
        ):
            raise ValueError("tampered candidate_input_issues payload")
        return CandidateInputIssue(
            issue_id=str(issue_id),
            epoch_id=str(epoch_id),
            session=date.fromisoformat(str(session_str)),
            dependency_kind=str(dep_kind),
            ticker=str(ticker),
            reason_code=str(payload["reason_code"]),
            created_at=str(created_at),
            detail=str(payload.get("detail") or ""),
        )

    def record_candidate_input_issue(
        self,
        *,
        epoch_id: str,
        session: date,
        dependency_kind: str,
        ticker: str,
        reason_code: str,
        detail: str = "",
        created_at: str | None = None,
    ) -> CandidateInputIssue:
        """Idempotently persist one skipped non-held candidate input issue."""
        norm_ticker = str(ticker).strip().upper()
        stamp = created_at or datetime.now(timezone.utc).isoformat()
        issue_id = stable_id(
            "candidate_input_issue",
            epoch_id,
            session.isoformat(),
            dependency_kind,
            norm_ticker,
        )
        record = CandidateInputIssue(
            issue_id=issue_id,
            epoch_id=epoch_id,
            session=session,
            dependency_kind=dependency_kind,
            ticker=norm_ticker,
            reason_code=reason_code,
            created_at=stamp,
            detail=detail[:256],
        )
        self.save_candidate_input_issue(record)
        return record

    def save_candidate_input_issue(self, record: CandidateInputIssue) -> None:
        payload = json.dumps(
            {"reason_code": record.reason_code, "detail": record.detail},
            sort_keys=True,
            separators=(",", ":"),
        )
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO candidate_input_issues (
                       issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.issue_id,
                    record.epoch_id,
                    record.session.isoformat(),
                    record.dependency_kind,
                    record.ticker,
                    payload,
                    record.created_at,
                ),
            )

    def load_candidate_input_issue(
        self, *, epoch_id: str, session: date, dependency_kind: str, ticker: str
    ) -> CandidateInputIssue | None:
        with self.db.connect(readonly=True) as conn:
            row = conn.execute(
                """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
                   FROM candidate_input_issues
                   WHERE epoch_id = ? AND session = ? AND dependency_kind = ? AND ticker = ?""",
                (epoch_id, session.isoformat(), dependency_kind, str(ticker).strip().upper()),
            ).fetchone()
        return self._decode_issue(row) if row is not None else None

    def read_candidate_input_issues(
        self, epoch_id: str, session: date | None = None, *, limit: int = 1_000
    ) -> tuple[CandidateInputIssue, ...]:
        self._validate_limit(limit)
        with self.db.connect(readonly=True) as conn:
            if session is None:
                rows = conn.execute(
                    """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
                       FROM candidate_input_issues
                       WHERE epoch_id = ?
                       ORDER BY session DESC, dependency_kind, ticker
                       LIMIT ?""",
                    (epoch_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
                       FROM candidate_input_issues
                       WHERE epoch_id = ? AND session = ?
                       ORDER BY dependency_kind, ticker
                       LIMIT ?""",
                    (epoch_id, session.isoformat(), limit),
                ).fetchall()
        return tuple(self._decode_issue(r) for r in rows)

    def read_session_candidate_input_issues(
        self, epoch_id: str, session: date
    ) -> tuple[CandidateInputIssue, ...]:
        return self.read_candidate_input_issues(epoch_id, session, limit=10_000)
