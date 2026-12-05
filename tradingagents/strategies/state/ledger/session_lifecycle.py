"""Session lifecycle completion, staging idempotency, and invalidation."""

from __future__ import annotations

from datetime import date, datetime
import sqlite3
from typing import Callable

from tradingagents.strategies.execution import stable_id

from .connection import (
    LedgerConflictError,
    _T,
    _encode,
    _require_timezone_aware,
    _session_timestamp,
)


class SessionLifecycleMixin:
    """Native SQLite ACID session completion, staging, and invalidation."""

    def session_completed(self, session: date) -> bool:
        """Whether P0 execution durably committed as valid for this cohort/session."""
        row = self._connection.execute(
            """SELECT 1 FROM session_runs
               WHERE cohort_id = ? AND session = ? AND valid = 1""",
            (self.cohort_id, _encode(session)),
        ).fetchone()
        return row is not None

    def session_failed(self, session: date) -> str | None:
        """Return the recorded invalid_reason if P0 failed for this cohort/session."""
        row = self._connection.execute(
            """SELECT invalid_reason FROM session_runs
               WHERE cohort_id = ? AND session = ? AND valid = 0""",
            (self.cohort_id, _encode(session)),
        ).fetchone()
        if row is None:
            return None
        return str(row["invalid_reason"]) or "session invalid"

    def in_session_execution(self, session: date) -> bool:
        """Whether this ledger is currently executing P0 for ``session``."""
        return getattr(self, "_active_p0_session", None) == session

    def staging_completed(self, session: date, epoch_id: str, policy_id: str) -> bool:
        row = self._connection.execute(
            """SELECT 1 FROM staging_runs WHERE cohort_id = ? AND session = ?
               AND epoch_id = ? AND policy_id = ?""",
            (self.cohort_id, _encode(session), epoch_id, policy_id),
        ).fetchone()
        return row is not None

    def complete_staging(
        self,
        session: date,
        epoch_id: str,
        policy_id: str,
        completed_at: datetime,
        operation: Callable[[], _T],
    ) -> tuple[bool, _T | None]:
        """Atomically persist every staged intent and the staging completion."""
        _require_timezone_aware(completed_at, "completed_at")
        with self.transaction():
            if self.staging_completed(session, epoch_id, policy_id):
                return False, None
            value = operation()
            self._connection.execute(
                "INSERT INTO staging_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    stable_id(
                        "staging_run", self.cohort_id, session, epoch_id, policy_id
                    ),
                    self.cohort_id,
                    _encode(session),
                    epoch_id,
                    policy_id,
                    _encode(completed_at),
                    "",
                ),
            )
            return True, value

    def session_is_valid(self, session: date, ticker: str | None = None) -> bool:
        """Public fail-closed state query for policy/entry execution callers."""
        return self._session_invalid_reason(session, ticker) is None

    def session_invalid_reason(self, session: date, ticker: str | None = None) -> str:
        return self._session_invalid_reason(session, ticker) or ""

    def invalidate_session(self, session: date, reason: str) -> None:
        with self.transaction():
            self._invalidate_session(session, reason, _session_timestamp(session))

    def invalidate_session_and_cancel_due(
        self,
        session: date,
        reason: str,
        processed_at: datetime,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Persist invalidation in ``session_runs`` and cancel due next-open intents."""
        _require_timezone_aware(processed_at, "processed_at")
        if not reason:
            raise ValueError("session invalidation reason is required")

        def _apply() -> None:
            run_id = stable_id("session_run", self.cohort_id, session)
            existing = self._connection.execute(
                "SELECT * FROM session_runs WHERE session_run_id = ?", (run_id,)
            ).fetchone()
            values = (
                run_id,
                self.cohort_id,
                _encode(session),
                0,
                reason,
                _encode(processed_at),
                _encode(processed_at),
            )
            if existing is None:
                self._connection.execute(
                    "INSERT INTO session_runs VALUES (?, ?, ?, ?, ?, ?, ?)", values
                )
            elif existing["valid"] != 0 or existing["invalid_reason"] != reason:
                raise LedgerConflictError(
                    f"conflicting invalid session run {self.cohort_id}/{session}"
                )
            due = self._due_intent_rows(session)
            for row in due:
                if row["price_rule"] == "resting_stop":
                    continue
                self._terminalize_intent(
                    row["intent_id"],
                    "cancelled",
                    processed_at,
                    f"session invalid: {reason}",
                )

        if conn is not None and conn is not self._connection:
            previous_conn = self._connection
            self._connection = conn
            try:
                _apply()
            finally:
                self._connection = previous_conn
            return
        with self.transaction():
            _apply()

    def record_session_complete(self, session: date, processed_at: datetime) -> None:
        """Mark a valid session complete inside the caller's snapshot transaction."""
        _require_timezone_aware(processed_at, "processed_at")
        run_id = stable_id("session_run", self.cohort_id, session)
        row = self._connection.execute(
            "SELECT * FROM session_runs WHERE session_run_id = ?", (run_id,)
        ).fetchone()
        if row is not None:
            if row["valid"] != 1 or row["invalid_reason"]:
                raise LedgerConflictError(
                    f"conflicting completed session run {self.cohort_id}/{session}"
                )
            return
        self._connection.execute(
            "INSERT INTO session_runs VALUES (?, ?, ?, 1, '', ?, ?)",
            (
                run_id,
                self.cohort_id,
                _encode(session),
                _encode(processed_at),
                _encode(processed_at),
            ),
        )

    def assert_session_tradeable(
        self, session: date, ticker: str | None = None
    ) -> None:
        reason = self._session_invalid_reason(session, ticker)
        if reason is not None:
            target = f"/{ticker}" if ticker is not None else ""
            raise ValueError(f"session {session}{target} is invalid: {reason}")

    def _invalidate_session(
        self, session: date, reason: str, invalidated_at: datetime
    ) -> None:
        if not reason:
            raise ValueError("session invalidation reason is required")
        run_id = stable_id("session_run", self.cohort_id, session)
        existing = self._connection.execute(
            "SELECT valid, invalid_reason FROM session_runs WHERE session_run_id = ?",
            (run_id,),
        ).fetchone()
        if existing is None:
            self._connection.execute(
                "INSERT INTO session_runs VALUES (?, ?, ?, 0, ?, ?, ?)",
                (
                    run_id,
                    self.cohort_id,
                    _encode(session),
                    reason,
                    _encode(invalidated_at),
                    _encode(invalidated_at),
                ),
            )
            return
        if existing["valid"] != 0 or existing["invalid_reason"] != reason:
            raise LedgerConflictError(
                f"conflicting invalid session run {self.cohort_id}/{session}"
            )

    def _session_invalid_reason(
        self, session: date, ticker: str | None = None
    ) -> str | None:
        row = self._connection.execute(
            """SELECT invalid_reason FROM session_runs
               WHERE cohort_id = ? AND session = ? AND valid = 0 LIMIT 1""",
            (self.cohort_id, _encode(session)),
        ).fetchone()
        if row is not None:
            return str(row["invalid_reason"]) or "session invalid"
        if ticker is not None:
            row = self._connection.execute(
                """SELECT reason FROM ticker_quarantines
                   WHERE cohort_id = ? AND ticker = ? ORDER BY quarantine_id LIMIT 1""",
                (self.cohort_id, ticker),
            ).fetchone()
            if row is not None:
                return row["reason"]
        return None
