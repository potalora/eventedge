"""Accounting book: signals, intents, FIFO fills, accruals, marks, snapshots, and projections."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import sqlite3
from typing import Mapping, Sequence, TypedDict

from tradingagents.strategies.execution import (
    AccountSnapshot,
    AccountState,
    BenchmarkObservation,
    CorporateAction,
    Fill,
    LedgerEvent,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import (
    quantize_cash,
    validate_new_short_borrow_rate,
)
from tradingagents.strategies.execution.price_source import (
    BarValidationError,
    validate_required_bars,
)
from tradingagents.strategies.trading_calendar import previous_session

from .corporate_actions import (
    _later_ratio_for_action,
    _split_action_sort_key,
    parse_split_application_detail,
    parse_split_cil_realized_pnl,
    scale_split_quantity,
)
from .connection import (
    LedgerConflictError,
    MissingMarkError,
    _canonical_json,
    _date,
    _datetime,
    _decimal,
    _encode,
    _require_timezone_aware,
    _session_close_timestamp,
)


_CONTEXT_ENVELOPE_MARKER = "__eventedge_signal_context_v2__"


def _unpack_signal_context(
    raw_json: str | None,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    if raw_json is None:
        return None, None
    parsed = json.loads(raw_json)
    if isinstance(parsed, dict) and parsed.get(_CONTEXT_ENVELOPE_MARKER) is True:
        candidate_ctx = parsed.get("candidate_context")
        journal_payload = parsed.get("journal_payload")
        return (
            candidate_ctx if isinstance(candidate_ctx, dict) else {},
            journal_payload if isinstance(journal_payload, dict) else {},
        )
    return (parsed if isinstance(parsed, dict) else {}), {}


class IntentMeta(TypedDict, total=False):
    """Canonical schema for ``order_intents.meta_json`` (no runtime wrapper)."""

    sector: str
    event_key: str
    source_event_keys: list[str]
    strategy_tags: list[str]
    risk_tags: list[str]
    annualized_volatility: dict[str, float]
    candidate_annualized_volatility: float
    staged_cap_notional: str
    exit_reason: str
    signal_ref_close: str
    split_adjustment_ratio: str
    pre_split_exit_lots: list[list[object]]


def _decode_intent_meta(raw_json: object) -> IntentMeta:
    if raw_json is None:
        return {}
    if not isinstance(raw_json, str):
        raise LedgerConflictError(
            f"corrupt order_intents.meta_json: expected str, got {type(raw_json).__name__}"
        )
    if not raw_json.strip():
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as error:
        raise LedgerConflictError(
            f"corrupt order_intents.meta_json: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise LedgerConflictError(
            f"corrupt order_intents.meta_json: expected JSON object, got {type(parsed).__name__}"
        )
    return parsed  # type: ignore[return-value]


def resolve_split_adjusted_reference_close(
    base_ref_close: Decimal | None, meta: Mapping[str, object]
) -> Decimal:
    """Adjust *base_ref_close* by canonical ``split_adjustment_ratio``.

    Falls back to legacy ``signal_ref_close`` only when ``split_adjustment_ratio``
    is absent. Raises ``ValueError`` on missing/invalid ``base_ref_close`` or
    invalid/non-positive metadata.
    """
    if (
        base_ref_close is None
        or not isinstance(base_ref_close, Decimal)
        or not base_ref_close.is_finite()
        or base_ref_close <= 0
    ):
        raise ValueError("invalid reference_close")
    raw_split_ratio = meta.get("split_adjustment_ratio")
    if raw_split_ratio is not None:
        try:
            split_ratio = _decimal(str(raw_split_ratio))
        except (ValueError, ArithmeticError) as error:
            raise ValueError(
                "invalid split_adjustment_ratio on intent metadata"
            ) from error
        if not split_ratio.is_finite() or split_ratio <= 0:
            raise ValueError("invalid split_adjustment_ratio on intent metadata")
        return base_ref_close / split_ratio
    raw_adj_ref = meta.get("signal_ref_close")
    if raw_adj_ref is not None:
        try:
            adj_ref = _decimal(str(raw_adj_ref))
        except (ValueError, ArithmeticError) as error:
            raise ValueError("invalid signal_ref_close on intent metadata") from error
        if not adj_ref.is_finite() or adj_ref <= 0:
            raise ValueError("invalid signal_ref_close on intent metadata")
        return adj_ref
    return base_ref_close


class LedgerBookMixin:
    """Signals, order intents, FIFO fills, accruals, marks, benchmarks, snapshots."""

    # ------------------------------------------------------------------
    # Signals & Committee Decisions
    # ------------------------------------------------------------------

    def record_signal(self, signal: SignalRecord) -> None:
        with self.transaction():
            self._record_signal(signal)

    def _record_signal(self, signal: SignalRecord) -> None:
        self._insert_idempotent(
            "signals",
            "signal_id",
            signal.signal_id,
            {
                "signal_id": signal.signal_id,
                "epoch_id": signal.epoch_id,
                "policy_id": signal.policy_id,
                "event_key": signal.event_key,
                "strategy": signal.strategy,
                "ticker": signal.ticker,
                "direction": signal.direction,
                "event_at": signal.event_at,
                "observed_at": signal.observed_at,
                "reference_session": signal.reference_session,
                "reference_close": signal.reference_close,
                "decision_at": signal.decision_at,
                "evidence_hash": signal.evidence_hash,
            },
        )

    def record_signal_with_journal(
        self,
        signal: SignalRecord,
        payload: dict[str, object],
        queued_at: datetime,
        candidate_context: dict[str, object] | None = None,
    ) -> None:
        """Atomically persist a signal and its immutable context/journal payload."""
        _require_timezone_aware(queued_at, "queued_at")
        envelope = {
            _CONTEXT_ENVELOPE_MARKER: True,
            "candidate_context": candidate_context or {},
            "journal_payload": payload,
        }
        context_json = json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), default=str
        )
        context_hash = stable_id("signal_candidate_context", context_json)
        with self.transaction():
            self._record_signal(signal)
            existing = self._connection.execute(
                "SELECT * FROM signal_candidate_contexts WHERE signal_id = ?",
                (signal.signal_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["payload_json"] != context_json
                    or existing["payload_hash"] != context_hash
                ):
                    raise LedgerConflictError(
                        f"conflicting candidate/journal payload for signal {signal.signal_id}"
                    )
                return
            self._connection.execute(
                "INSERT INTO signal_candidate_contexts VALUES (?, ?, ?, ?)",
                (
                    signal.signal_id,
                    context_json,
                    context_hash,
                    _encode(queued_at),
                ),
            )

    def signal_observation(
        self, signal_id: str
    ) -> tuple[SignalRecord, dict[str, object], dict[str, object]] | None:
        """Read one immutable first observation and its candidate/journal context."""
        row = self._connection.execute(
            """SELECT s.*, c.payload_json AS context_json
               FROM signals s
               JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
               WHERE s.signal_id = ?""",
            (signal_id,),
        ).fetchone()
        if row is None:
            return None
        candidate_ctx, journal_payload = _unpack_signal_context(row["context_json"])
        return (
            self._signal_from_row(row),
            candidate_ctx if candidate_ctx is not None else {},
            journal_payload if journal_payload is not None else {},
        )

    def read_signal_observations(
        self,
        start_session: date | None = None,
        end_session: date | None = None,
        epoch_id: str | None = None,
        policy_id: str | None = None,
    ) -> list[tuple[SignalRecord, dict[str, object] | None, dict[str, object] | None]]:
        """Batch-read signals joined with candidate/journal context in ONE query."""
        clauses = ["1 = 1"]
        values: list[object] = []
        if start_session is not None:
            clauses.append("s.reference_session >= ?")
            values.append(_encode(start_session))
        if end_session is not None:
            clauses.append("s.reference_session <= ?")
            values.append(_encode(end_session))
        if epoch_id is not None:
            clauses.append("s.epoch_id = ?")
            values.append(epoch_id)
        if policy_id is not None:
            clauses.append("s.policy_id = ?")
            values.append(policy_id)
        rows = self._connection.execute(
            "SELECT s.*, c.payload_json AS context_json "
            "FROM signals s "
            "LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id "
            "WHERE "
            + " AND ".join(clauses)
            + " ORDER BY s.reference_session, s.signal_id",
            values,
        ).fetchall()
        results: list[
            tuple[SignalRecord, dict[str, object] | None, dict[str, object] | None]
        ] = []
        for row in rows:
            candidate_ctx, journal_payload = _unpack_signal_context(row["context_json"])
            results.append(
                (self._signal_from_row(row), candidate_ctx, journal_payload)
            )
        return results

    def _has_skipped_events_table(self) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'skipped_events'"
        ).fetchone() is not None

    @staticmethod
    def _terminal_evaluated_cte(*, include_skipped: bool) -> str:
        """Shared CTE defining terminally evaluated ``(policy_id, event_key, strategy)`` tuples."""
        skipped = (
            "\nUNION SELECT policy_id, event_key, strategy FROM skipped_events "
            "WHERE epoch_id = :epoch_id AND session < :before_session"
            if include_skipped else ""
        )
        return (
            "WITH prior_signals AS ("
            " SELECT s.signal_id, s.policy_id, s.event_key, s.strategy, s.reference_session, c.payload_json AS context_json,"
            " CASE WHEN c.payload_json IS NULL THEN 1 WHEN json_valid(c.payload_json) = 0 THEN 0"
            " WHEN c.payload_json LIKE '%\"cutoff-late\"%' THEN 0 ELSE 1 END AS is_sql_terminal"
            " FROM signals s LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id"
            " WHERE s.epoch_id = :epoch_id AND s.reference_session < :before_session"
            "), terminal_events AS ("
            f" SELECT policy_id, event_key, strategy FROM prior_signals WHERE is_sql_terminal = 1{skipped}"
            ")"
        )

    def read_prior_evaluated_events(
        self, epoch_id: str, before_session: date
    ) -> tuple[dict[str, set[tuple[str, str]]], dict[str, set[tuple[str, str]]]]:
        """Return ``(prior_any_by_policy, prior_timely_by_policy)`` incl. ``skipped_events``."""
        inc = self._has_skipped_events_table()
        skipped_sel = (
            " UNION ALL SELECT policy_id, event_key, strategy, NULL AS context_json, 1 AS is_sql_terminal"
            " FROM skipped_events WHERE epoch_id = :epoch_id AND session < :before_session"
            if inc else ""
        )
        rows = self._connection.execute(
            f"{self._terminal_evaluated_cte(include_skipped=inc)} "
            "SELECT policy_id, event_key, strategy, CASE WHEN is_sql_terminal = 1 THEN NULL ELSE context_json END AS context_json,"
            f" is_sql_terminal FROM prior_signals{skipped_sel}",
            {"epoch_id": epoch_id, "before_session": _encode(before_session)},
        ).fetchall()
        prior_any: dict[str, set[tuple[str, str]]] = {}
        prior_timely: dict[str, set[tuple[str, str]]] = {}
        for row in rows:
            pid, key = str(row["policy_id"]), (str(row["event_key"]), str(row["strategy"]))
            prior_any.setdefault(pid, set()).add(key)
            if int(row["is_sql_terminal"]) == 1:
                prior_timely.setdefault(pid, set()).add(key)
            else:
                _, jrn = _unpack_signal_context(row["context_json"])
                if jrn is None or jrn.get("status", "timely") != "cutoff-late":
                    prior_timely.setdefault(pid, set()).add(key)
        return prior_any, prior_timely

    def read_pending_cutoff_late_signals(
        self, epoch_id: str, policy_id: str, before_session: date
    ) -> list[tuple[SignalRecord, dict[str, object], dict[str, object]]]:
        """Return prior-session cutoff-late observations not yet terminally evaluated or skipped."""
        cte = self._terminal_evaluated_cte(include_skipped=self._has_skipped_events_table())
        rows = self._connection.execute(
            f"{cte} SELECT s.*, c.payload_json AS context_json FROM signals s"
            " JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id"
            " WHERE s.epoch_id = :epoch_id AND s.policy_id = :policy_id AND s.reference_session < :before_session"
            " AND NOT EXISTS (SELECT 1 FROM terminal_events t WHERE t.policy_id = s.policy_id"
            " AND t.event_key = s.event_key AND t.strategy = s.strategy)"
            " ORDER BY s.reference_session, s.signal_id",
            {"epoch_id": epoch_id, "policy_id": policy_id, "before_session": _encode(before_session)},
        ).fetchall()
        consumed: set[tuple[str, str]] = set()
        candidates: list[tuple[SignalRecord, dict[str, object], dict[str, object]]] = []
        for row in rows:
            rec = self._signal_from_row(row)
            ctx, jrn = _unpack_signal_context(row["context_json"])
            if ctx is None or jrn is None or jrn.get("status", "timely") != "cutoff-late":
                consumed.add((rec.event_key, rec.strategy))
            else:
                candidates.append((rec, ctx, jrn))
        return [item for item in candidates if (item[0].event_key, item[0].strategy) not in consumed]

    def committee_decision(
        self, session: date, epoch_id: str, policy_id: str
    ) -> dict | None:
        row = self._connection.execute(
            """SELECT payload_json, payload_sha256 FROM committee_decisions
               WHERE cohort_id = ? AND session = ? AND epoch_id = ? AND policy_id = ?""",
            (self.cohort_id, session.isoformat(), epoch_id, policy_id),
        ).fetchone()
        if row is None:
            return None
        actual_sha = hashlib.sha256(row["payload_json"].encode("utf-8")).hexdigest()
        if actual_sha != row["payload_sha256"]:
            raise LedgerConflictError(
                f"committee_decisions digest mismatch for {self.cohort_id}/{session}"
            )
        return json.loads(row["payload_json"])

    def record_committee_decision(
        self, session: date, epoch_id: str, policy_id: str, payload: dict
    ) -> None:
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        created_at = datetime.now(timezone.utc).isoformat()
        with self.transaction():
            old = self.committee_decision(session, epoch_id, policy_id)
            if old is not None:
                if old != json.loads(encoded):
                    raise LedgerConflictError(
                        "committee decision changed after acquisition"
                    )
                return
            self._connection.execute(
                """INSERT INTO committee_decisions (
                       cohort_id, session, epoch_id, policy_id,
                       payload_json, payload_sha256, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.cohort_id,
                    session.isoformat(),
                    epoch_id,
                    policy_id,
                    encoded,
                    digest,
                    created_at,
                ),
            )

    # ------------------------------------------------------------------
    # Order Intents & Open Positions
    # ------------------------------------------------------------------

    def stage_intent(
        self,
        intent: OrderIntent,
        *,
        meta: IntentMeta | Mapping[str, object] | None = None,
    ) -> None:
        if intent.side in {"sell", "cover"}:
            raise ValueError(
                "exit intents must be staged via stage_exit_intent with explicit lot allocations"
            )
        self._stage_intent_row(intent, meta=meta)

    def _stage_intent_row(
        self,
        intent: OrderIntent,
        *,
        meta: IntentMeta | Mapping[str, object] | None = None,
    ) -> None:
        if intent.cohort_id != self.cohort_id:
            raise ValueError("intent cohort_id does not match ledger cohort_id")
        meta_json = _canonical_json(dict(meta)) if meta else "{}"
        with self.transaction():
            if not intent.signal_ids:
                raise ValueError("intent must reference at least one signal")
            if len(set(intent.signal_ids)) != len(intent.signal_ids):
                raise ValueError("intent signal_ids must be unique")
            placeholders = ", ".join("?" for _ in intent.signal_ids)
            provenance_rows = self._connection.execute(
                "SELECT signal_id, epoch_id, policy_id FROM signals WHERE signal_id IN "
                f"({placeholders})",
                intent.signal_ids,
            ).fetchall()
            provenance_by_id = {row["signal_id"]: row for row in provenance_rows}
            missing = [
                sid for sid in intent.signal_ids if sid not in provenance_by_id
            ]
            if missing:
                raise ValueError(
                    "intent references missing signal IDs: " + ", ".join(missing)
                )
            if (
                len({provenance_by_id[s]["epoch_id"] for s in intent.signal_ids}) != 1
            ):
                raise ValueError("intent signals must share one epoch_id")
            if (
                len({provenance_by_id[s]["policy_id"] for s in intent.signal_ids}) != 1
            ):
                raise ValueError("intent signals must share one policy_id")
            existing_row = self._connection.execute(
                "SELECT * FROM order_intents WHERE intent_id = ?", (intent.intent_id,)
            ).fetchone()
            if existing_row is not None and self._matches_split_adjusted_intent(
                intent, self._intent_from_row(existing_row)
            ):
                return
            inserted = self._insert_idempotent(
                "order_intents",
                "intent_id",
                intent.intent_id,
                {
                    "intent_id": intent.intent_id,
                    "cohort_id": intent.cohort_id,
                    "side": intent.side,
                    "requested_qty": intent.requested_qty,
                    "created_at": intent.created_at,
                    "eligible_session": intent.eligible_session,
                    "price_rule": intent.price_rule,
                    "status": intent.status,
                    "stop_price": intent.stop_price,
                    "external_order_id": intent.external_order_id,
                    "terminal_at": None,
                    "terminal_reason": "",
                    "meta_json": meta_json,
                },
            )
            if not inserted:
                existing_signal_ids = tuple(
                    item[0]
                    for item in self._connection.execute(
                        "SELECT signal_id FROM intent_signals WHERE intent_id = ? "
                        "ORDER BY signal_order, signal_id",
                        (intent.intent_id,),
                    )
                )
                if existing_signal_ids != intent.signal_ids:
                    raise LedgerConflictError(
                        f"conflicting order_intents identity {intent.intent_id}"
                    )
                return
            for signal_order, signal_id in enumerate(intent.signal_ids):
                self._connection.execute(
                    """INSERT INTO intent_signals (cohort_id, intent_id, signal_id, signal_order)
                       VALUES (?, ?, ?, ?)""",
                    (self.cohort_id, intent.intent_id, signal_id, signal_order),
                )

    def intent_meta(self, intent_id: str) -> IntentMeta:
        """Return compact policy metadata persisted on an order intent."""
        row = self._connection.execute(
            "SELECT meta_json FROM order_intents WHERE intent_id = ? AND cohort_id = ?",
            (intent_id, self.cohort_id),
        ).fetchone()
        if row is None:
            return {}
        return _decode_intent_meta(row["meta_json"])

    def stage_exit_intent(
        self,
        intent: OrderIntent,
        lot_quantities: tuple[tuple[str, int], ...],
        *,
        meta: IntentMeta | Mapping[str, object] | None = None,
    ) -> None:
        """Stage an exit with exact, durable lot ownership."""
        if intent.side not in {"sell", "cover"}:
            raise ValueError("exit intent must be sell or cover")
        if (
            not lot_quantities
            or sum(quantity for _, quantity in lot_quantities) != intent.requested_qty
        ):
            raise ValueError("exit lot quantities must exactly cover requested_qty")
        if len({lot_id for lot_id, _ in lot_quantities}) != len(lot_quantities):
            raise ValueError("exit lot IDs must be unique")
        with self.transaction():
            existing_intent_row = self._connection.execute(
                "SELECT * FROM order_intents WHERE intent_id = ?",
                (intent.intent_id,),
            ).fetchone()
            if existing_intent_row is not None and self._matches_split_adjusted_intent(
                intent, self._intent_from_row(existing_intent_row)
            ):
                if self._matches_split_adjusted_exit_lots(
                    intent.intent_id, lot_quantities
                ):
                    return
                raise LedgerConflictError(
                    f"conflicting exit lot ownership {intent.intent_id}"
                )
            for lot_id, quantity in lot_quantities:
                row = self._connection.execute(
                    """SELECT direction, open_qty FROM lots
                       WHERE lot_id = ? AND cohort_id = ?""",
                    (lot_id, self.cohort_id),
                ).fetchone()
                if row is None or quantity <= 0 or quantity > int(row["open_qty"]):
                    raise ValueError(f"invalid exit lot allocation {lot_id}")
                expected_direction = "long" if intent.side == "sell" else "short"
                if row["direction"] != expected_direction:
                    raise ValueError(f"exit side does not match lot {lot_id}")
                occupied = self._connection.execute(
                    """SELECT eil.intent_id FROM exit_intent_lots eil
                       JOIN order_intents i ON i.intent_id = eil.intent_id
                       WHERE eil.lot_id = ? AND i.status = 'pending'""",
                    (lot_id,),
                ).fetchone()
                if occupied is not None and occupied["intent_id"] != intent.intent_id:
                    raise ValueError(f"lot {lot_id} already has a pending exit")
            self._stage_intent_row(intent, meta=meta)
            for lot_id, quantity in lot_quantities:
                existing = self._connection.execute(
                    """SELECT quantity FROM exit_intent_lots
                       WHERE intent_id = ? AND lot_id = ?""",
                    (intent.intent_id, lot_id),
                ).fetchone()
                if existing is not None:
                    if int(existing["quantity"]) != quantity:
                        raise LedgerConflictError(
                            f"conflicting exit lot ownership {intent.intent_id}/{lot_id}"
                        )
                    continue
                self._connection.execute(
                    "INSERT INTO exit_intent_lots VALUES (?, ?, ?)",
                    (intent.intent_id, lot_id, quantity),
                )

    def _due_intent_rows(self, session: date) -> list[sqlite3.Row]:
        """Return the one canonical set of intents executable in ``session``."""
        return self._connection.execute(
            """SELECT * FROM order_intents
               WHERE cohort_id = ? AND status = 'pending' AND (
                   (price_rule = 'next_session_open' AND eligible_session = ?)
                   OR (price_rule = 'resting_stop' AND eligible_session <= ?)
               )
               ORDER BY created_at, intent_id""",
            (self.cohort_id, _encode(session), _encode(session)),
        ).fetchall()

    def pending_intents(self, session: date) -> list[OrderIntent]:
        return [self._intent_from_row(row) for row in self._due_intent_rows(session)]

    def reject_intent(
        self, intent_id: str, occurred_at: datetime, reason: str
    ) -> OrderIntent:
        return self._terminalize_intent(intent_id, "rejected", occurred_at, reason)

    def cancel_intent(
        self, intent_id: str, occurred_at: datetime, reason: str
    ) -> OrderIntent:
        return self._terminalize_intent(intent_id, "cancelled", occurred_at, reason)

    def cancel_overdue_next_open_intents(
        self, session: date, occurred_at: datetime
    ) -> tuple[OrderIntent, ...]:
        """Cancel next-open intents whose one eligible execution session passed."""
        _require_timezone_aware(occurred_at, "occurred_at")
        with self.transaction():
            rows = self._connection.execute(
                """SELECT intent_id FROM order_intents
                   WHERE cohort_id = ? AND status = 'pending'
                     AND price_rule = 'next_session_open' AND eligible_session < ?
                   ORDER BY eligible_session, created_at, intent_id""",
                (self.cohort_id, _encode(session)),
            ).fetchall()
            return tuple(
                self._terminalize_intent(
                    str(row["intent_id"]),
                    "cancelled",
                    occurred_at,
                    "missed exact eligible session",
                )
                for row in rows
            )

    def _terminalize_intent(
        self,
        intent_id: str,
        status: str,
        occurred_at: datetime,
        reason: str,
    ) -> OrderIntent:
        _require_timezone_aware(occurred_at, "occurred_at")
        if status not in {"rejected", "cancelled"}:
            raise ValueError(f"unsupported terminal intent status {status}")
        if not reason:
            raise ValueError(f"intent {status} reason is required")
        with self.transaction():
            row = self._connection.execute(
                "SELECT * FROM order_intents WHERE intent_id = ? AND cohort_id = ?",
                (intent_id, self.cohort_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown order intent {intent_id}")
            if row["status"] == status:
                if (
                    row["terminal_at"] != _encode(occurred_at)
                    or row["terminal_reason"] != reason
                ):
                    replay_label = (
                        "rejection" if status == "rejected" else "cancellation"
                    )
                    raise LedgerConflictError(
                        f"conflicting {replay_label} replay for intent {intent_id}"
                    )
                return self._intent_from_row(row)
            if row["status"] != "pending":
                raise ValueError(
                    f"cannot {status} terminal intent {intent_id}/{row['status']}"
                )
            self._connection.execute(
                """UPDATE order_intents
                   SET status = ?, terminal_at = ?, terminal_reason = ?
                   WHERE intent_id = ?""",
                (status, _encode(occurred_at), reason, intent_id),
            )
            updated = self._connection.execute(
                "SELECT * FROM order_intents WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            assert updated is not None
            return self._intent_from_row(updated)

    def intent(self, intent_id: str) -> OrderIntent | None:
        row = self._connection.execute(
            "SELECT * FROM order_intents WHERE intent_id = ? AND cohort_id = ?",
            (intent_id, self.cohort_id),
        ).fetchone()
        return self._intent_from_row(row) if row is not None else None

    def signals_for_intent(self, intent_id: str) -> tuple[SignalRecord, ...]:
        rows = self._connection.execute(
            """SELECT s.* FROM intent_signals isg
               JOIN signals s ON s.signal_id = isg.signal_id
               JOIN order_intents i ON i.intent_id = isg.intent_id
               WHERE isg.intent_id = ? AND i.cohort_id = ?
               ORDER BY isg.signal_order, s.signal_id""",
            (intent_id, self.cohort_id),
        ).fetchall()
        return tuple(self._signal_from_row(row) for row in rows)

    def open_positions(self) -> list[dict[str, object]]:
        rows = self._connection.execute(
            """SELECT ticker, direction, open_qty, entry_price
               FROM lots
               WHERE cohort_id = ? AND open_qty > 0
               ORDER BY ticker, direction, opened_session, lot_id""",
            (self.cohort_id,),
        ).fetchall()
        grouped: dict[tuple[str, str], tuple[int, Decimal]] = {}
        for row in rows:
            key = (row["ticker"], row["direction"])
            quantity, basis = grouped.get(key, (0, Decimal("0")))
            open_qty = int(row["open_qty"])
            grouped[key] = (
                quantity + open_qty,
                basis + _decimal(row["entry_price"]) * open_qty,
            )
        return [
            {
                "ticker": ticker,
                "quantity": quantity,
                "avg_price": basis / quantity,
                "instrument_type": "stock",
                "side": direction,
            }
            for (ticker, direction), (quantity, basis) in grouped.items()
        ]

    def open_exit_positions(self) -> list[dict[str, object]]:
        rows = self._connection.execute(
            """SELECT l.lot_id, l.ticker, l.direction, l.open_qty,
                      l.entry_price, l.opened_session, f.intent_id
               FROM lots l JOIN fills f ON f.fill_id = l.fill_id
               WHERE l.cohort_id = ? AND l.open_qty > 0
               ORDER BY l.ticker, l.direction, l.opened_session, l.lot_id""",
            (self.cohort_id,),
        ).fetchall()
        positions: list[dict[str, object]] = []
        for row in rows:
            signals = self.signals_for_intent(row["intent_id"])
            if not signals:
                raise LedgerConflictError(
                    f"open lot {row['lot_id']} has no signal provenance"
                )
            positions.append(
                {
                    "lot_id": row["lot_id"],
                    "ticker": row["ticker"],
                    "direction": row["direction"],
                    "quantity": int(row["open_qty"]),
                    "entry_price": _decimal(row["entry_price"]),
                    "opened_session": _date(row["opened_session"]),
                    "signal_ids": tuple(signal.signal_id for signal in signals),
                    "strategies": tuple(
                        sorted({signal.strategy for signal in signals})
                    ),
                    "epoch_id": signals[0].epoch_id,
                    "policy_id": signals[0].policy_id,
                }
            )
        return positions

    def pending_exit_intents(
        self, ticker: str, lot_id: str | None = None
    ) -> list[OrderIntent]:
        lot_clause = " AND eil.lot_id = ?" if lot_id is not None else ""
        values: tuple[object, ...] = (
            (self.cohort_id, ticker, lot_id)
            if lot_id is not None
            else (self.cohort_id, ticker)
        )
        rows = self._connection.execute(
            """SELECT DISTINCT i.* FROM order_intents i
               JOIN intent_signals isg ON isg.intent_id = i.intent_id
               JOIN signals s ON s.signal_id = isg.signal_id
               JOIN exit_intent_lots eil ON eil.intent_id = i.intent_id
               WHERE i.cohort_id = ? AND i.status = 'pending'
                 AND i.side IN ('sell', 'cover') AND s.ticker = ?"""
            + lot_clause
            + " ORDER BY i.created_at, i.intent_id",
            values,
        ).fetchall()
        return [self._intent_from_row(row) for row in rows]

    # ------------------------------------------------------------------
    # Policy Projections & Consumed Event Keys (Direct SQL JOINs)
    # ------------------------------------------------------------------

    def consumed_event_keys(self, *, limit: int = 65_536) -> frozenset[str]:
        """Return event identities consumed by authoritative filled entry intents."""
        rows = self._connection.execute(
            """SELECT DISTINCT s.event_key
               FROM order_intents i
               JOIN intent_signals isg ON isg.intent_id = i.intent_id
               JOIN signals s ON s.signal_id = isg.signal_id
               WHERE i.cohort_id = ? AND i.status = 'filled'
                 AND i.side IN ('buy', 'short')
               ORDER BY s.event_key LIMIT ?""",
            (self.cohort_id, int(limit) + 1),
        ).fetchall()
        if len(rows) > limit:
            raise LedgerConflictError(
                f"consumed-event projection limit {limit} exceeded; refusing truncation"
            )
        return frozenset(str(row["event_key"]) for row in rows if row["event_key"])

    def policy_pending_entry_projection(
        self, exclude_intent_id: str | None = None, *, limit: int = 256
    ) -> tuple[dict[str, object], ...]:
        """Return outstanding entry intents with metadata from ``order_intents.meta_json``."""
        clauses = ["cohort_id = ?", "status = 'pending'", "side IN ('buy', 'short')"]
        values: list[object] = [self.cohort_id]
        if exclude_intent_id is not None:
            clauses.append("intent_id != ?")
            values.append(str(exclude_intent_id))
        rows = self._connection.execute(
            "SELECT * FROM order_intents WHERE "
            + " AND ".join(clauses)
            + " ORDER BY eligible_session, created_at, intent_id LIMIT ?",
            (*values, int(limit) + 1),
        ).fetchall()
        if len(rows) > limit:
            raise LedgerConflictError(
                f"pending policy projection limit {limit} exceeded; refusing truncation"
            )
        projection: list[dict[str, object]] = []
        for row in rows:
            intent = self._intent_from_row(row)
            signals = self.signals_by_ids(intent.signal_ids)
            tickers = {s.ticker for s in signals}
            ref_closes = {s.reference_close for s in signals}
            if (
                len(signals) != len(intent.signal_ids)
                or len(tickers) != 1
                or len(ref_closes) != 1
            ):
                raise LedgerConflictError(
                    f"ambiguous signal provenance for pending intent {intent.intent_id}"
                )
            ref_close = next(iter(ref_closes))
            if ref_close is None or not ref_close.is_finite() or ref_close <= 0:
                raise LedgerConflictError(
                    f"pending intent {intent.intent_id} has invalid reference_close"
                )
            meta = _decode_intent_meta(row["meta_json"])
            try:
                ref_close = resolve_split_adjusted_reference_close(ref_close, meta)
            except ValueError as error:
                raise LedgerConflictError(
                    f"pending intent {intent.intent_id} has {error}"
                ) from error
            default_strategies = tuple(sorted({s.strategy for s in signals}))
            projection.append(
                {
                    "intent_id": intent.intent_id,
                    "ticker": next(iter(tickers)),
                    "direction": "long" if intent.side == "buy" else "short",
                    "quantity": intent.requested_qty,
                    "reference_close": ref_close,
                    "marked_value": Decimal(intent.requested_qty) * ref_close,
                    "eligible_session": intent.eligible_session,
                    "event_key": str(meta.get("event_key") or signals[0].event_key),
                    "source_event_keys": tuple(
                        str(v) for v in (meta.get("source_event_keys") or ())
                    ),
                    "strategy_tags": tuple(
                        str(v)
                        for v in (meta.get("strategy_tags") or default_strategies)
                    ),
                    "risk_tags": tuple(
                        str(v) for v in (meta.get("risk_tags") or ())
                    ),
                    "sector": str(meta.get("sector") or "Unknown"),
                }
            )
        return tuple(projection)

    def policy_open_lot_projection(
        self,
        session: date,
        *,
        limit: int = 256,
        prices: Mapping[str, Decimal] | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Return marked open lots using persisted raw marks or supplied opening prices."""
        if type(session) is not date:
            raise TypeError("session must be an exact date")
        mark_cmp = (
            "<"
            if prices is None
            and self.in_session_execution(session)
            and not self.session_completed(session)
            else "<="
        )
        rows = self._connection.execute(
            f"""SELECT l.*, f.intent_id,
                       f.reference_price AS opening_reference_price,
                       m.close AS mark_close, m.session AS mark_session,
                       m.source AS mark_source
                FROM lots l
                JOIN fills f ON f.fill_id = l.fill_id
                LEFT JOIN marks m ON m.mark_id = (
                    SELECT candidate.mark_id FROM marks candidate
                    WHERE candidate.ticker = l.ticker
                      AND candidate.adjusted = 0
                      AND candidate.session >= l.opened_session
                      AND candidate.session {mark_cmp} ?
                    ORDER BY candidate.session DESC, candidate.mark_id DESC
                    LIMIT 1
                )
                WHERE l.cohort_id = ? AND l.open_qty > 0
                ORDER BY l.ticker, l.direction, l.opened_session, l.lot_id
                LIMIT ?""",
            (_encode(session), self.cohort_id, int(limit) + 1),
        ).fetchall()
        if len(rows) > limit:
            raise LedgerConflictError(
                f"open-lot policy projection limit {limit} exceeded; refusing truncation"
            )
        projection: list[dict[str, object]] = []
        for row in rows:
            opened_session = _date(row["opened_session"])
            if opened_session > session:
                raise LedgerConflictError(
                    f"open lot {row['lot_id']} is from future session"
                )
            intent_id = str(row["intent_id"])
            meta = self.intent_meta(intent_id)
            signals = self.signals_for_intent(intent_id)
            default_strategies = tuple(sorted({s.strategy for s in signals}))
            default_event_key = signals[0].event_key if signals else ""
            if prices is not None:
                mark = prices.get(str(row["ticker"]))
                if not isinstance(mark, Decimal):
                    raise MissingMarkError(
                        f"missing exact opening mark for {row['ticker']}"
                    )
                mark_session, mark_source = session, "bound_session_open"
            elif row["mark_close"] is None:
                if opened_session != session:
                    raise MissingMarkError(
                        f"missing persisted raw mark for {row['ticker']}/{session}"
                    )
                mark = _decimal(row["opening_reference_price"])
                mark_session, mark_source = session, "opening_reference"
            else:
                mark = _decimal(row["mark_close"])
                mark_session = _date(row["mark_session"])
                mark_source = str(row["mark_source"])
            qty = int(row["open_qty"])
            if not mark.is_finite() or mark <= 0:
                raise MissingMarkError(
                    f"invalid persisted raw mark for {row['ticker']}/{session}"
                )
            if qty <= 0:
                raise LedgerConflictError(
                    f"invalid open quantity for lot {row['lot_id']}"
                )
            projection.append(
                {
                    "lot_id": str(row["lot_id"]),
                    "intent_id": intent_id,
                    "ticker": str(row["ticker"]),
                    "direction": str(row["direction"]),
                    "quantity": qty,
                    "marked_value": Decimal(qty) * mark,
                    "mark": mark,
                    "mark_session": mark_session,
                    "mark_source": mark_source,
                    "event_key": str(meta.get("event_key") or default_event_key),
                    "source_event_keys": tuple(
                        str(v) for v in (meta.get("source_event_keys") or ())
                    ),
                    "strategy_tags": tuple(
                        str(v)
                        for v in (meta.get("strategy_tags") or default_strategies)
                    ),
                    "risk_tags": tuple(
                        str(v) for v in (meta.get("risk_tags") or ())
                    ),
                    "sector": str(meta.get("sector") or "Unknown"),
                }
            )
        return tuple(projection)

    # ------------------------------------------------------------------
    # Read Queries
    # ------------------------------------------------------------------

    def read_snapshots(
        self,
        start_session: date | None = None,
        end_session: date | None = None,
        epoch_id: str | None = None,
        valid_only: bool = False,
    ) -> list[AccountSnapshot]:
        clauses, values = self._session_filters(
            "account_snapshots", start_session, end_session, epoch_id
        )
        if valid_only:
            clauses.append("valid = 1")
        rows = self._connection.execute(
            "SELECT * FROM account_snapshots WHERE cohort_id = ? AND "
            + " AND ".join(clauses)
            + " ORDER BY session, snapshot_id",
            (self.cohort_id, *values),
        ).fetchall()
        return [self._snapshot_from_row(row) for row in rows]

    def read_benchmark_observations(
        self,
        start_session: date | None = None,
        end_session: date | None = None,
        epoch_id: str | None = None,
    ) -> list[BenchmarkObservation]:
        clauses, values = self._session_filters(
            "benchmark_observations", start_session, end_session, epoch_id
        )
        rows = self._connection.execute(
            "SELECT * FROM benchmark_observations WHERE "
            + " AND ".join(clauses)
            + " ORDER BY session, symbol, observation_id",
            values,
        ).fetchall()
        return [self._benchmark_from_row(row) for row in rows]

    def latest_benchmark_observations_before(
        self,
        session: date,
        epoch_id: str,
        symbols: Sequence[str] | None = None,
    ) -> dict[str, BenchmarkObservation]:
        """Return latest persisted benchmark observation per symbol strictly before *session*."""
        rows = self.read_benchmark_observations(
            None, session - timedelta(days=1), epoch_id
        )
        wanted = set(symbols) if symbols is not None else None
        latest: dict[str, BenchmarkObservation] = {}
        for row in rows:
            if not row.valid:
                continue
            if wanted is not None and row.symbol not in wanted:
                continue
            prev = latest.get(row.symbol)
            if prev is None or row.session > prev.session:
                latest[row.symbol] = row
        return latest

    def cohort_signal_ids(
        self,
        *,
        epoch_id: str | None = None,
        policy_id: str | None = None,
        end_session: date | None = None,
    ) -> set[str]:
        """Return signal_ids owned by this cohort (isolated via horizon-unique policy_id)."""
        clauses = ["1 = 1"]
        values: list[object] = []
        if epoch_id is not None:
            clauses.append("s.epoch_id = ?")
            values.append(epoch_id)
        if policy_id is not None:
            clauses.append("s.policy_id = ?")
            values.append(policy_id)
        if end_session is not None:
            clauses.append("s.reference_session <= ?")
            values.append(_encode(end_session))
        filter_sql = " AND ".join(clauses)

        cohort_count = int(
            self._connection.execute(
                "SELECT COUNT(*) FROM accounting_state"
            ).fetchone()[0]
        )
        if cohort_count <= 1 or policy_id is not None:
            rows = self._connection.execute(
                f"SELECT s.signal_id FROM signals s WHERE {filter_sql}",
                values,
            ).fetchall()
            return {str(row["signal_id"]) for row in rows}

        rows = self._connection.execute(
            f"""SELECT s.signal_id FROM signals s
                WHERE ({filter_sql})
                  AND (
                    s.signal_id IN (
                        SELECT signal_id FROM intent_signals WHERE cohort_id = ?
                    )
                    OR s.policy_id IN (
                        SELECT DISTINCT policy_id FROM staging_runs WHERE cohort_id = ?
                        UNION
                        SELECT DISTINCT policy_id FROM committee_decisions WHERE cohort_id = ?
                    )
                  )""",
            (*values, self.cohort_id, self.cohort_id, self.cohort_id),
        ).fetchall()
        return {str(row["signal_id"]) for row in rows}

    def read_signals(
        self,
        start_session: date | None = None,
        end_session: date | None = None,
        epoch_id: str | None = None,
        policy_id: str | None = None,
    ) -> list[SignalRecord]:
        clauses = ["1 = 1"]
        values: list[object] = []
        if start_session is not None:
            clauses.append("reference_session >= ?")
            values.append(_encode(start_session))
        if end_session is not None:
            clauses.append("reference_session <= ?")
            values.append(_encode(end_session))
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            values.append(epoch_id)
        if policy_id is not None:
            clauses.append("policy_id = ?")
            values.append(policy_id)
        rows = self._connection.execute(
            "SELECT * FROM signals WHERE "
            + " AND ".join(clauses)
            + " ORDER BY reference_session, signal_id",
            values,
        ).fetchall()
        return [self._signal_from_row(row) for row in rows]

    def signals_by_ids(self, signal_ids: tuple[str, ...]) -> tuple[SignalRecord, ...]:
        if not signal_ids:
            return ()
        placeholders = ", ".join("?" for _ in signal_ids)
        rows = self._connection.execute(
            f"SELECT * FROM signals WHERE signal_id IN ({placeholders}) "
            "ORDER BY signal_id",
            signal_ids,
        ).fetchall()
        return tuple(self._signal_from_row(row) for row in rows)

    def read_fills(
        self,
        start_session: date | None = None,
        end_session: date | None = None,
        epoch_id: str | None = None,
    ) -> list[Fill]:
        clauses = ["f.cohort_id = ?"]
        values: list[object] = [self.cohort_id]
        if start_session is not None:
            clauses.append("f.session >= ?")
            values.append(_encode(start_session))
        if end_session is not None:
            clauses.append("f.session <= ?")
            values.append(_encode(end_session))
        if epoch_id is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM intent_signals isg JOIN signals s "
                "ON s.signal_id = isg.signal_id WHERE isg.intent_id = "
                "f.intent_id AND s.epoch_id = ?)"
            )
            values.append(epoch_id)
        rows = self._connection.execute(
            "SELECT f.* FROM fills f WHERE "
            + " AND ".join(clauses)
            + " ORDER BY f.session, f.fill_id",
            values,
        ).fetchall()
        return [self._fill_from_row(row) for row in rows]

    def opening_cash(self) -> Decimal:
        row = self._connection.execute(
            """SELECT amount FROM cash_events
               WHERE cohort_id = ? AND event_type = 'opening'
               ORDER BY cash_event_id LIMIT 1""",
            (self.cohort_id,),
        ).fetchone()
        if row is None:
            raise LedgerConflictError(f"missing opening cash for {self.cohort_id}")
        return _decimal(row["amount"])

    # ------------------------------------------------------------------
    # Borrow & Financing Accruals
    # ------------------------------------------------------------------

    def accrue_borrow(
        self,
        session: date,
        close_marks: dict[str, MarketBar],
        rates: dict[str, Decimal | None],
        valuation_at: datetime,
        *,
        carried_calendar: bool = False,
        validated_at: datetime | None = None,
        max_fetch_age: timedelta | None = None,
    ) -> LedgerEvent:
        """Accrue ACT/365 borrow once per short ticker at that session close."""
        _require_timezone_aware(valuation_at, "valuation_at")
        with self.transaction():
            lots = list(self._open_lots_for_direction("short"))
            prior_session_row = (
                self._connection.execute(
                    "SELECT session FROM account_snapshots "
                    "WHERE cohort_id = ? AND session < ? AND valid = 1 "
                    "ORDER BY session DESC LIMIT 1",
                    (self.cohort_id, session.isoformat()),
                ).fetchone()
                if carried_calendar
                else None
            )
            prior_session_val = (
                _date(prior_session_row["session"])
                if prior_session_row is not None
                else None
            )
            if prior_session_val is not None:
                seen_lot_ids = {str(lot["lot_id"]) for lot in lots}
                cil_closed_rows = self._connection.execute(
                    """SELECT DISTINCT l.* FROM lots l
                       JOIN lot_action_applications a ON a.lot_id = l.lot_id
                       JOIN corporate_actions ca ON ca.action_id = a.action_id
                       WHERE l.cohort_id = ? AND l.direction = 'short'
                         AND l.open_qty = 0 AND l.opened_session <= ?
                         AND ca.action_type = 'split'
                         AND ca.session > ? AND ca.session <= ?
                         AND NOT EXISTS (
                             SELECT 1 FROM lot_closures lc
                             JOIN fills f ON f.fill_id = lc.fill_id
                             WHERE lc.lot_id = l.lot_id AND f.session <= ?
                               AND f.session > ?
                         )
                       ORDER BY l.lot_id""",
                    (
                        self.cohort_id,
                        prior_session_val.isoformat(),
                        prior_session_val.isoformat(),
                        session.isoformat(),
                        session.isoformat(),
                        prior_session_val.isoformat(),
                    ),
                ).fetchall()
                for crow in cil_closed_rows:
                    if str(crow["lot_id"]) not in seen_lot_ids:
                        lots.append(crow)
                        seen_lot_ids.add(str(crow["lot_id"]))
            tickers = sorted({lot["ticker"] for lot in lots})
            marks = self._validate_session_bars(
                session,
                close_marks,
                tickers,
                validated_at or valuation_at,
                max_fetch_age=max_fetch_age,
            )
            events: list[LedgerEvent] = []
            for ticker in tickers:
                rate = rates.get(ticker)
                flagged = rate is None
                annual_rate = (
                    self._cost_model.existing_short_missing_borrow_rate
                    if flagged
                    else rate
                )
                if (
                    not isinstance(annual_rate, Decimal)
                    or not annual_rate.is_finite()
                    or annual_rate < 0
                ):
                    raise ValueError(f"invalid borrow rate for existing short {ticker}")
                quantity = sum(
                    (
                        Decimal(lot["open_qty"])
                        for lot in lots
                        if lot["ticker"] == ticker
                    ),
                    Decimal("0"),
                )
                notional = quantity * marks[ticker].close
                days = 1
                if carried_calendar:
                    if prior_session_val is None:
                        days = 0
                    else:
                        prior_session = prior_session_val
                        days = (session - prior_session).days
                        mark = self._connection.execute(
                            "SELECT close FROM marks "
                            "WHERE ticker = ? AND session = ? AND adjusted = 0",
                            (ticker, prior_session.isoformat()),
                        ).fetchone()
                        if mark is None:
                            raise MissingMarkError(
                                f"missing carried mark {ticker}/{prior_session}"
                            )
                        carried_quantity = Decimal("0")
                        for lot in lots:
                            if lot["ticker"] != ticker:
                                continue
                            lot_qty = Decimal(lot["open_qty"])
                            for split in self._connection.execute(
                                """SELECT ca.ratio, a.detail FROM lot_action_applications a
                                   JOIN corporate_actions ca ON ca.action_id = a.action_id
                                   WHERE a.lot_id = ? AND ca.action_type = 'split'
                                     AND ca.session > ? AND ca.session <= ?
                                   ORDER BY ca.session DESC, a.applied_at DESC, ca.action_id DESC""",
                                (
                                    lot["lot_id"],
                                    prior_session.isoformat(),
                                    session.isoformat(),
                                ),
                            ):
                                detail_map = parse_split_application_detail(
                                    split["detail"]
                                )
                                if (
                                    detail_map is not None
                                    and isinstance(detail_map.get("old_open_qty"), int)
                                    and not isinstance(detail_map.get("old_open_qty"), bool)
                                    and isinstance(detail_map.get("new_open_qty"), int)
                                    and not isinstance(detail_map.get("new_open_qty"), bool)
                                    and lot_qty == Decimal(detail_map["new_open_qty"])
                                ):
                                    lot_qty = Decimal(detail_map["old_open_qty"])
                                else:
                                    rem = (
                                        _decimal(detail_map["remainder"])
                                        if detail_map is not None
                                        and "remainder" in detail_map
                                        else Decimal("0")
                                    )
                                    lot_qty = (lot_qty + rem) / _decimal(split["ratio"])
                            carried_quantity += lot_qty
                        notional = carried_quantity * _decimal(mark["close"])
                amount = self._cost_model.borrow_charge(notional * days, annual_rate)
                accrual_id = stable_id("borrow", self.cohort_id, session, ticker)
                event = LedgerEvent(
                    accrual_id,
                    session,
                    "borrow",
                    amount,
                    flagged,
                    "existing short borrow fallback rate"
                    if flagged
                    else "short borrow ACT/365",
                )
                inserted = self._insert_row_idempotent(
                    "borrow_accruals",
                    "accrual_id",
                    {
                        "accrual_id": accrual_id,
                        "cohort_id": self.cohort_id,
                        "lot_id": None,
                        "session": session,
                        "amount": amount,
                        "annual_rate": annual_rate,
                        "flagged": flagged,
                    },
                )
                if inserted:
                    self._insert_named_cash_event(
                        stable_id("cash", self.cohort_id, "borrow", accrual_id),
                        session,
                        "borrow",
                        -amount,
                        marks[ticker].fetched_at,
                        f"borrow {ticker} {accrual_id}",
                    )
                events.append(event)
        if not events:
            return LedgerEvent(
                stable_id("borrow", self.cohort_id, session, "none"),
                session,
                "borrow",
                Decimal("0.0000"),
                False,
                "no open short lots",
            )
        if len(events) == 1:
            return events[0]
        return LedgerEvent(
            stable_id("borrow_batch", self.cohort_id, session),
            session,
            "borrow",
            sum((event.amount for event in events), Decimal("0.0000")),
            any(event.flagged for event in events),
            "per-ticker short borrow ACT/365",
        )

    def accrue_financing(
        self,
        session: date,
        annual_rate: Decimal,
        processed_at: datetime | None = None,
        *,
        carried_calendar: bool = False,
    ) -> LedgerEvent:
        """Accrue debit-cash financing once; positive idle cash has a zero yield."""
        if (
            not isinstance(annual_rate, Decimal)
            or not annual_rate.is_finite()
            or annual_rate < 0
        ):
            raise ValueError("annual financing rate must be a non-negative Decimal")
        effective_at = processed_at or _session_close_timestamp(session)
        _require_timezone_aware(effective_at, "processed_at")
        accrual_id = stable_id("financing", self.cohort_id, session)
        with self.transaction():
            existing = self._connection.execute(
                "SELECT * FROM financing_accruals WHERE accrual_id = ?", (accrual_id,)
            ).fetchone()
            if existing is not None:
                identity = (
                    accrual_id,
                    self.cohort_id,
                    _encode(session),
                    _encode(annual_rate),
                    0,
                )
                columns = ("accrual_id", "cohort_id", "session", "annual_rate", "flagged")
                if any(
                    existing[column] != value
                    for column, value in zip(columns, identity)
                ):
                    raise LedgerConflictError(
                        f"conflicting financing accrual {accrual_id}"
                    )
                return LedgerEvent(
                    accrual_id,
                    session,
                    "financing",
                    _decimal(existing["amount"]),
                    False,
                    "debit financing ACT/365",
                )
            if annual_rate == Decimal("0"):
                return LedgerEvent(
                    accrual_id,
                    session,
                    "financing",
                    Decimal("0"),
                    False,
                    "zero financing rate",
                )
            debit_balance = max(-self._accounting_summary()["cash"], Decimal("0"))
            days = 1
            if carried_calendar:
                previous = self._connection.execute(
                    "SELECT session, cash FROM account_snapshots "
                    "WHERE cohort_id = ? AND session < ? AND valid = 1 "
                    "ORDER BY session DESC LIMIT 1",
                    (self.cohort_id, session.isoformat()),
                ).fetchone()
                days = (session - _date(previous["session"])).days if previous else 0
                debit_balance = (
                    max(-_decimal(previous["cash"]), Decimal(0))
                    if previous
                    else Decimal(0)
                )
            amount = self._cost_model.financing_charge(
                debit_balance * days, annual_rate
            )
            event = LedgerEvent(
                accrual_id,
                session,
                "financing",
                amount,
                False,
                "debit financing ACT/365",
            )
            self._connection.execute(
                "INSERT INTO financing_accruals VALUES (?, ?, ?, ?, ?, ?)",
                (
                    accrual_id,
                    self.cohort_id,
                    _encode(session),
                    _encode(amount),
                    _encode(annual_rate),
                    0,
                ),
            )
            self._insert_named_cash_event(
                stable_id("cash", self.cohort_id, "financing", accrual_id),
                session,
                "financing",
                -amount,
                effective_at,
                f"financing {accrual_id}",
            )
            return event

    # ------------------------------------------------------------------
    # Fills & FIFO Lot Accounting
    # ------------------------------------------------------------------

    def apply_fill(
        self,
        intent: OrderIntent,
        fill: Fill,
        *,
        borrow_rate: Decimal | None = None,
    ) -> AccountState:
        """Apply one fully validated fill and every linked mutation atomically."""
        with self.transaction():
            stored_row = self._connection.execute(
                "SELECT * FROM order_intents WHERE intent_id = ? AND cohort_id = ?",
                (intent.intent_id, self.cohort_id),
            ).fetchone()
            if stored_row is None:
                raise ValueError(f"unknown order intent {intent.intent_id}")
            stored_intent = self._intent_from_row(stored_row)
            existing_fill = self._connection.execute(
                "SELECT * FROM fills WHERE fill_id = ?", (fill.fill_id,)
            ).fetchone()
            if (
                intent != stored_intent
                and not (
                    existing_fill is not None
                    and self._same_intent_except_status(intent, stored_intent)
                )
                and not self._matches_split_adjusted_intent(intent, stored_intent)
            ):
                raise LedgerConflictError(
                    f"conflicting order_intents identity {intent.intent_id}"
                )
            self._validate_fill(stored_intent, fill)
            fill_row = {
                "fill_id": fill.fill_id,
                "cohort_id": self.cohort_id,
                "intent_id": fill.intent_id,
                "side": fill.side,
                "session": fill.session,
                "effective_at": fill.effective_at,
                "processed_at": fill.processed_at,
                "reference_price": fill.reference_price,
                "fill_price": fill.fill_price,
                "quantity": fill.quantity,
                "slippage": fill.slippage,
                "commission": fill.commission,
                "other_fees": fill.other_fees,
            }
            if existing_fill is not None:
                self._insert_row_idempotent("fills", "fill_id", fill_row)
                stored_status = self._connection.execute(
                    "SELECT status FROM order_intents WHERE intent_id = ?",
                    (fill.intent_id,),
                ).fetchone()
                if stored_status is None or stored_status["status"] != "filled":
                    raise LedgerConflictError(
                        f"fill replay {fill.fill_id} has incomplete intent state"
                    )
            else:
                ticker = self._ticker_for_intent(stored_intent.intent_id)
                self.assert_session_tradeable(fill.session, ticker)
                if stored_intent.status != "pending":
                    raise ValueError(
                        f"order intent {stored_intent.intent_id} is not pending"
                    )
                if stored_intent.side == "short":
                    validate_new_short_borrow_rate(
                        borrow_rate, self._borrow_cost_reject_above
                    )
                duplicate_session = self._connection.execute(
                    "SELECT fill_id FROM fills WHERE intent_id = ? AND session = ?",
                    (stored_intent.intent_id, _encode(fill.session)),
                ).fetchone()
                if duplicate_session is not None:
                    raise LedgerConflictError(
                        "conflicting fills for intent/session "
                        f"{stored_intent.intent_id}/{fill.session}"
                    )
                self._insert_row_idempotent("fills", "fill_id", fill_row)
                if stored_intent.side in {"buy", "short"}:
                    self._insert_open_lot(stored_intent, fill, ticker)
                else:
                    self._close_lots(stored_intent, fill, ticker)
                cash_delta = self._cash_delta(stored_intent.side, fill)
                self._insert_cash_event(fill, cash_delta)
                self._connection.execute(
                    """UPDATE order_intents
                       SET status = 'filled', terminal_at = ?,
                           terminal_reason = 'authoritative fill applied'
                       WHERE intent_id = ?""",
                    (_encode(fill.processed_at), stored_intent.intent_id),
                )
        return self.account_state()

    def _validate_fill(self, intent: OrderIntent, fill: Fill) -> None:
        if fill.intent_id != intent.intent_id:
            raise ValueError("fill intent_id does not match order intent")
        if (
            intent.price_rule == "next_session_open"
            and fill.session != intent.eligible_session
        ):
            raise ValueError("fill session does not match eligible session")
        if (
            intent.price_rule == "resting_stop"
            and fill.session < intent.eligible_session
        ):
            raise ValueError("resting stop fill session precedes eligible session")
        if fill.side != intent.side:
            raise ValueError("fill side does not match order intent")
        if fill.quantity <= 0:
            raise ValueError("fill quantity must be positive")
        if intent.price_rule == "next_session_open" and intent.side in {"buy", "short"}:
            if fill.quantity > intent.requested_qty:
                raise ValueError("fill quantity does not match requested quantity")
        elif fill.quantity != intent.requested_qty:
            raise ValueError("fill quantity does not match requested quantity")
        for label, value, strictly_positive in (
            ("reference_price", fill.reference_price, True),
            ("fill_price", fill.fill_price, True),
            ("slippage", fill.slippage, False),
            ("commission", fill.commission, False),
            ("other_fees", fill.other_fees, False),
        ):
            if not value.is_finite() or (
                value <= 0 if strictly_positive else value < 0
            ):
                raise ValueError(f"fill {label} is invalid")

    def _ticker_for_intent(self, intent_id: str) -> str:
        rows = self._connection.execute(
            """SELECT DISTINCT s.ticker FROM intent_signals isg
               JOIN signals s ON s.signal_id = isg.signal_id
               WHERE isg.intent_id = ? ORDER BY s.ticker""",
            (intent_id,),
        ).fetchall()
        if len(rows) != 1:
            raise ValueError(
                f"intent {intent_id} must have exactly one unambiguous ticker provenance"
            )
        return rows[0]["ticker"]

    @staticmethod
    def _same_intent_except_status(supplied: OrderIntent, stored: OrderIntent) -> bool:
        return (
            supplied.intent_id,
            supplied.signal_ids,
            supplied.cohort_id,
            supplied.side,
            supplied.requested_qty,
            supplied.created_at,
            supplied.eligible_session,
            supplied.price_rule,
            supplied.stop_price,
            supplied.external_order_id,
        ) == (
            stored.intent_id,
            stored.signal_ids,
            stored.cohort_id,
            stored.side,
            stored.requested_qty,
            stored.created_at,
            stored.eligible_session,
            stored.price_rule,
            stored.stop_price,
            stored.external_order_id,
        )

    def _insert_open_lot(self, intent: OrderIntent, fill: Fill, ticker: str) -> None:
        direction = "long" if intent.side == "buy" else "short"
        margin = (
            fill.fill_price * fill.quantity * self._cost_model.margin_requirement
            if direction == "short"
            else Decimal("0")
        )
        self._connection.execute(
            "INSERT INTO lots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stable_id("lot", fill.fill_id),
                fill.fill_id,
                self.cohort_id,
                ticker,
                direction,
                _encode(fill.session),
                _encode(fill.fill_price),
                fill.quantity,
                fill.quantity,
                _encode(margin),
            ),
        )

    def _close_lots(self, intent: OrderIntent, fill: Fill, ticker: str) -> Decimal:
        direction = "long" if intent.side == "sell" else "short"
        ownership = self._connection.execute(
            """SELECT lot_id, quantity FROM exit_intent_lots
               WHERE intent_id = ? ORDER BY lot_id""",
            (intent.intent_id,),
        ).fetchall()
        allocations: list[tuple[sqlite3.Row, int]] = []
        if not ownership:
            raise ValueError(f"exit intent {intent.intent_id} lacks lot allocation")
        if sum(int(row["quantity"]) for row in ownership) != fill.quantity:
            raise ValueError("exit fill does not match owned lot quantity")
        for allocation in ownership:
            lot = self._connection.execute(
                """SELECT * FROM lots WHERE lot_id = ? AND cohort_id = ?
                   AND ticker = ? AND direction = ?""",
                (allocation["lot_id"], self.cohort_id, ticker, direction),
            ).fetchone()
            close_qty = int(allocation["quantity"])
            if lot is None or int(lot["open_qty"]) < close_qty:
                raise ValueError(
                    f"exit fill has insufficient owned lot {allocation['lot_id']}"
                )
            allocations.append((lot, close_qty))
        realized_total = Decimal("0")
        for lot, close_qty in allocations:
            lot_open_qty = int(lot["open_qty"])
            entry_price = _decimal(lot["entry_price"])
            realized = (
                (fill.fill_price - entry_price) * close_qty
                if direction == "long"
                else (entry_price - fill.fill_price) * close_qty
            )
            existing_margin = _decimal(lot["margin_reserved"])
            released_margin = (
                existing_margin
                if close_qty == lot_open_qty
                else existing_margin * Decimal(close_qty) / Decimal(lot_open_qty)
            )
            self._connection.execute(
                "INSERT INTO lot_closures VALUES (?, ?, ?, ?, ?, ?)",
                (
                    stable_id("lot_closure", fill.fill_id, lot["lot_id"]),
                    self.cohort_id,
                    lot["lot_id"],
                    fill.fill_id,
                    close_qty,
                    _encode(realized),
                ),
            )
            self._connection.execute(
                "UPDATE lots SET open_qty = ?, margin_reserved = ? WHERE lot_id = ?",
                (
                    lot_open_qty - close_qty,
                    _encode(existing_margin - released_margin),
                    lot["lot_id"],
                ),
            )
            realized_total += realized
        return realized_total

    @staticmethod
    def _cash_delta(side: str, fill: Fill) -> Decimal:
        notional = fill.fill_price * fill.quantity
        fees = fill.commission + fill.other_fees
        return {
            "buy": -notional - fees,
            "sell": notional - fees,
            "short": notional - fees,
            "cover": -notional - fees,
        }[side]

    def _insert_cash_event(self, fill: Fill, amount: Decimal) -> None:
        self._insert_named_cash_event(
            stable_id("cash", self.cohort_id, "fill", fill.fill_id),
            fill.session,
            "fill",
            amount,
            fill.effective_at,
            f"fill {fill.fill_id}",
        )

    def _insert_named_cash_event(
        self,
        cash_event_id: str,
        session: date,
        event_type: str,
        amount: Decimal,
        effective_at: datetime,
        detail: str,
    ) -> None:
        self._connection.execute(
            "INSERT INTO cash_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                cash_event_id,
                self.cohort_id,
                _encode(session),
                event_type,
                _encode(amount),
                _encode(effective_at),
                detail,
            ),
        )

    # ------------------------------------------------------------------
    # Marks, Benchmarks, Valuation & Snapshots
    # ------------------------------------------------------------------

    def mark(
        self,
        session: date,
        close_marks: dict[str, MarketBar],
        epoch_id: str,
        valuation_at: datetime,
    ) -> AccountSnapshot:
        _require_timezone_aware(valuation_at, "valuation_at")
        with self.transaction():
            self._record_marks(session, close_marks, valuation_at)
            return self._snapshot_account(session, epoch_id, valuation_at)

    def record_marks(
        self,
        session: date,
        close_marks: dict[str, MarketBar],
        valuation_at: datetime,
        *,
        validated_at: datetime | None = None,
        persist_all: bool = False,
        max_fetch_age: timedelta | None = None,
    ) -> None:
        _require_timezone_aware(valuation_at, "valuation_at")
        validation_time = validated_at or valuation_at
        _require_timezone_aware(validation_time, "validated_at")
        with self.transaction():
            self._record_marks(
                session,
                close_marks,
                validation_time,
                persist_all=persist_all,
                max_fetch_age=max_fetch_age,
            )

    def record_candidate_marks(self, bars: Mapping[str, MarketBar]) -> None:
        """Persist already-validated raw unadjusted candidate bars idempotently."""
        if not bars:
            return
        with self.transaction():
            for ticker, bar in sorted(bars.items()):
                if bar.adjusted:
                    raise MissingMarkError(f"candidate mark must be raw/unadjusted for {ticker}")
                self._insert_mark(ticker, bar)

    def read_marks(self, session: date) -> dict[str, MarketBar]:
        """Read all persisted raw unadjusted marks for ``session``."""
        rows = self._connection.execute(
            """SELECT * FROM marks
               WHERE session = ? AND adjusted = 0
               ORDER BY ticker""",
            (_encode(session),),
        ).fetchall()
        bars: dict[str, MarketBar] = {}
        for row in rows:
            close = _decimal(row["close"])
            ticker = str(row["ticker"])
            bars[ticker] = MarketBar(
                ticker,
                session,
                _decimal(row["open"]) if row["open"] is not None else close,
                _decimal(row["high"]) if row["high"] is not None else close,
                _decimal(row["low"]) if row["low"] is not None else close,
                close,
                str(row["source"]),
                _datetime(row["observed_at"]),
                bool(row["adjusted"]),
            )
        return bars

    def snapshot_account(
        self, session: date, epoch_id: str, valuation_at: datetime
    ) -> AccountSnapshot:
        _require_timezone_aware(valuation_at, "valuation_at")
        with self.transaction():
            return self._snapshot_account(session, epoch_id, valuation_at)

    def record_benchmark_observation(self, observation: BenchmarkObservation) -> None:
        """Persist one conflict-safe shared adjusted benchmark observation."""
        if observation.cohort_id != self.cohort_id:
            raise ValueError("benchmark cohort_id does not match ledger")
        if observation.return_basis not in {
            "total_return_adjusted",
            "paired_total_return_index_v2",
        }:
            raise ValueError("unsupported benchmark return basis")
        if (
            not observation.close.is_finite()
            or observation.close <= 0
            or not observation.source
        ):
            raise ValueError("invalid benchmark observation")
        _require_timezone_aware(observation.observed_at, "observed_at")
        row_values = {
            "observation_id": observation.observation_id,
            "epoch_id": observation.epoch_id,
            "session": observation.session,
            "symbol": observation.symbol,
            "close": observation.close,
            "return_basis": observation.return_basis,
            "source": observation.source,
            "observed_at": observation.observed_at,
            "valid": observation.valid,
            "invalid_reason": observation.invalid_reason,
        }
        compare_cols = (
            "epoch_id",
            "session",
            "symbol",
            "close",
            "return_basis",
            "source",
            "valid",
            "invalid_reason",
        )
        with self.transaction():
            existing_by_id = self._connection.execute(
                "SELECT * FROM benchmark_observations WHERE observation_id = ?",
                (observation.observation_id,),
            ).fetchone()
            if existing_by_id is not None:
                self._insert_row_idempotent(
                    "benchmark_observations",
                    "observation_id",
                    row_values,
                    compare_columns=compare_cols,
                )
                return
            occupied = self._connection.execute(
                """SELECT * FROM benchmark_observations
                   WHERE epoch_id = ? AND session = ? AND symbol = ?""",
                (
                    observation.epoch_id,
                    _encode(observation.session),
                    observation.symbol,
                ),
            ).fetchone()
            if occupied is not None:
                encoded = {k: _encode(v) for k, v in row_values.items()}
                if any(occupied[col] != encoded[col] for col in compare_cols):
                    raise LedgerConflictError(
                        f"conflicting benchmark session {observation.symbol}/{observation.session}"
                    )
                return
            self._insert_row_idempotent(
                "benchmark_observations", "observation_id", row_values
            )

    def session_realized_net(self, session: date) -> Decimal:
        rows = self._connection.execute(
            """SELECT c.realized_pnl FROM lot_closures c
               JOIN fills f ON f.fill_id = c.fill_id
               WHERE c.cohort_id = ? AND f.session = ?""",
            (self.cohort_id, session.isoformat()),
        ).fetchall()
        pnl = sum((_decimal(r["realized_pnl"]) for r in rows), Decimal(0))
        for fill in self.read_fills(session, session):
            pnl -= fill.commission + fill.other_fees
        rows = self._connection.execute(
            "SELECT event_type, amount, detail FROM cash_events WHERE cohort_id = ? AND session = ? "
            "AND event_type IN ('borrow', 'financing', 'dividend', 'split_cash_in_lieu')",
            (self.cohort_id, session.isoformat()),
        ).fetchall()
        for r in rows:
            if r["event_type"] == "split_cash_in_lieu":
                pnl += parse_split_cil_realized_pnl(r["detail"])
            else:
                pnl += _decimal(r["amount"])
        return pnl

    def cooling_tickers(self, session: date, sessions: int) -> set[str]:
        if sessions <= 0:
            return set()
        start = session
        for _ in range(sessions - 1):
            start = previous_session(start)
        rows = self._connection.execute(
            """SELECT DISTINCT i.* FROM fills f
               JOIN order_intents i ON i.intent_id = f.intent_id
               WHERE f.cohort_id = ? AND f.session >= ? AND f.session <= ?
                 AND f.side IN ('sell', 'cover')""",
            (self.cohort_id, start.isoformat(), session.isoformat()),
        ).fetchall()
        cooling: set[str] = set()
        for row in rows:
            if row["price_rule"] == "resting_stop":
                cooling.add(self._ticker_for_intent(str(row["intent_id"])))
                continue
            meta = _decode_intent_meta(row["meta_json"])
            exit_reason = meta.get("exit_reason")
            if (
                isinstance(exit_reason, str)
                and exit_reason.strip().lower() == "stop_loss"
            ):
                cooling.add(self._ticker_for_intent(str(row["intent_id"])))
        return cooling

    def compute_opening_equity(
        self,
        session: date,
        prices: Mapping[str, Decimal],
        actions: tuple[CorporateAction, ...] = (),
        *,
        split_reference_prices: Mapping[str | tuple[str, date], Decimal] | None = None,
    ) -> Decimal:
        """Compute exact pre-fill opening equity with session splits and ex-date dividends."""
        summary = self._accounting_summary()
        equity = summary["cash"] + self.dividend_receivable()
        unique_actions = sorted(
            {a.action_id: a for a in actions}.values(),
            key=_split_action_sort_key,
        )
        unapplied_splits = [
            act
            for act in unique_actions
            if act.action_type == "split" and not self._cohort_applied_action(act.action_id)
        ]
        applied_rows = self._connection.execute(
            """SELECT a.action_id AS action_id, a.lot_id AS lot_id
               FROM lot_action_applications a
               JOIN lots l ON l.lot_id = a.lot_id
               WHERE l.cohort_id = ? AND l.open_qty > 0
               UNION
               SELECT r.action_id AS action_id, r.lot_id AS lot_id
               FROM dividend_receivables r
               JOIN lots l ON l.lot_id = r.lot_id
               WHERE r.cohort_id = ? AND l.open_qty > 0""",
            (self.cohort_id, self.cohort_id),
        ).fetchall()
        applied = {(str(row["action_id"]), str(row["lot_id"])) for row in applied_rows}
        for lot in self.open_exit_positions():
            quantity = Decimal(int(lot["quantity"]))
            sign = Decimal(1) if lot["direction"] == "long" else Decimal(-1)
            for action in unique_actions:
                if (
                    action.ticker != lot["ticker"]
                    or (action.action_id, lot["lot_id"]) in applied
                    or (
                        action.session < session
                        and lot["opened_session"] >= action.session
                    )
                ):
                    continue
                if action.action_type == "split" and action.ratio is not None:
                    whole_int, rem = scale_split_quantity(int(quantity), action.ratio)
                    if rem > 0:
                        later_ratio = _later_ratio_for_action(
                            action, unapplied_splits
                        )
                        cil_price = self._resolve_split_cil_price(
                            action,
                            session,
                            split_reference_prices if split_reference_prices is not None else prices,
                            later_ratio,
                        )
                        if cil_price is None:
                            raise ValueError(
                                f"missing cash-in-lieu reference price for fractional split {action.action_id}"
                            )
                        equity += sign * quantize_cash(rem * cil_price)
                    quantity = Decimal(whole_int)
                elif (
                    action.action_type == "cash_dividend"
                    and action.cash_per_share is not None
                ):
                    equity += sign * quantize_cash(quantity * action.cash_per_share)
            equity += sign * quantity * prices[str(lot["ticker"])]
        return equity

    def bind_session_opening_equity(
        self,
        session: date,
        prices: Mapping[str, Decimal],
        actions: tuple[CorporateAction, ...] = (),
        *,
        split_reference_prices: Mapping[str | tuple[str, date], Decimal] | None = None,
    ) -> Decimal:
        equity = self.compute_opening_equity(
            session,
            prices,
            actions,
            split_reference_prices=split_reference_prices,
        )
        self._session_opening_equity[session] = equity
        return equity

    def clear_session_opening_equity(self, session: date) -> None:
        self._session_opening_equity.pop(session, None)

    def opening_equity(self, session: date, prices: Mapping[str, Decimal]) -> Decimal:
        bound = self._session_opening_equity.get(session)
        if bound is not None:
            return bound
        return self.account_state(
            max_mark_session=session,
            include_max_mark_session=False,
        ).net_equity

    def account_state(
        self,
        prices: Mapping[str, Decimal] | None = None,
        *,
        max_mark_session: date | None = None,
        include_max_mark_session: bool = True,
    ) -> AccountState:
        if (
            prices is None
            and max_mark_session is None
            and self._active_p0_session is not None
            and not self.session_completed(self._active_p0_session)
        ):
            max_mark_session = self._active_p0_session
            include_max_mark_session = False
        open_lots = self._open_lots(
            include_latest_mark=True,
            max_mark_session=max_mark_session,
            include_max_mark_session=include_max_mark_session,
        )
        summary = self._accounting_summary()
        long_value = Decimal("0")
        short_liability = Decimal("0")
        margin_used = Decimal("0")
        for lot in open_lots:
            mark = (
                _decimal(lot["mark_close"])
                if lot["mark_close"] is not None
                else _decimal(lot["entry_price"])
            )
            if prices is not None:
                mark = prices.get(str(lot["ticker"]))
                if not isinstance(mark, Decimal) or not mark.is_finite() or mark <= 0:
                    raise MissingMarkError(
                        f"missing exact opening mark for {lot['ticker']}"
                    )
            value = _decimal(lot["open_qty"]) * mark
            if lot["direction"] == "long":
                long_value += value
            else:
                short_liability += value
                margin_used += max(
                    _decimal(lot["margin_reserved"]),
                    value * self._cost_model.margin_requirement,
                )
        div_recv = self.dividend_receivable()
        net_equity = summary["cash"] + long_value - short_liability + div_recv
        return AccountState(
            self.cohort_id,
            summary["cash"],
            long_value,
            short_liability,
            margin_used,
            summary["cash"] - margin_used + self.dividend_payable_reserve(),
            net_equity,
            max(summary["high_water_mark"], net_equity),
            div_recv,
        )

    def _open_lots_for_direction(self, direction: str) -> list[sqlite3.Row]:
        if direction not in {"long", "short"}:
            raise ValueError("unsupported lot direction")
        return self._connection.execute(
            """SELECT * FROM lots WHERE cohort_id = ? AND direction = ? AND open_qty > 0
               ORDER BY ticker, opened_session, lot_id""",
            (self.cohort_id, direction),
        ).fetchall()

    def _validate_session_bars(
        self,
        session: date,
        close_marks: dict[str, MarketBar],
        tickers: list[str],
        valuation_at: datetime,
        *,
        max_fetch_age: timedelta | None = None,
    ) -> dict[str, MarketBar]:
        if not tickers:
            return {}
        validated: dict[str, MarketBar] = {}
        for ticker in tickers:
            bar = close_marks.get(ticker)
            if bar is None:
                raise MissingMarkError(f"missing mark for {ticker}/{session}")
            if bar.ticker != ticker or bar.session != session:
                raise MissingMarkError(f"untrusted mark for {ticker}/{session}")
            _require_timezone_aware(bar.fetched_at, "bar.fetched_at")
            validated[ticker] = bar
        try:
            kwargs = (
                {"max_fetch_age": max_fetch_age}
                if max_fetch_age is not None
                else {}
            )
            validate_required_bars(
                {(ticker, session): bar for ticker, bar in validated.items()},
                set(tickers),
                session,
                valuation_at,
                **kwargs,
            )
        except BarValidationError as error:
            raise MissingMarkError(str(error)) from error
        return validated

    def _open_lots(
        self,
        *,
        include_latest_mark: bool = False,
        max_mark_session: date | None = None,
        include_max_mark_session: bool = True,
    ) -> list[sqlite3.Row]:
        params: list[object] = []
        if include_latest_mark:
            if (
                max_mark_session is None
                and self._active_p0_session is not None
                and not self.session_completed(self._active_p0_session)
            ):
                max_mark_session = self._active_p0_session
                include_max_mark_session = False
            upper_clause = ""
            if max_mark_session is not None:
                op = "<=" if include_max_mark_session else "<"
                upper_clause = f" AND m.session {op} ?"
                params.append(_encode(max_mark_session))
            mark_column = (
                f""", (
                SELECT m.close FROM marks m
                WHERE m.ticker = l.ticker
                  AND m.adjusted = 0
                  AND m.session >= l.opened_session{upper_clause}
                ORDER BY m.session DESC, m.mark_id DESC LIMIT 1
            ) AS mark_close"""
            )
        else:
            mark_column = ""
        params.append(self.cohort_id)
        return self._connection.execute(
            "SELECT l.*"
            + mark_column
            + " FROM lots l WHERE cohort_id = ? AND open_qty > 0 "
            "ORDER BY ticker, direction, opened_session, lot_id",
            tuple(params),
        ).fetchall()

    def _insert_mark(self, ticker: str, bar: MarketBar) -> None:
        mark_id = stable_id("mark", ticker, bar.session)
        existing = self._connection.execute(
            "SELECT * FROM marks WHERE ticker = ? AND session = ?",
            (ticker, _encode(bar.session)),
        ).fetchone()
        if existing is not None:
            expected = {
                "ticker": ticker,
                "session": _encode(bar.session),
                "open": _encode(bar.open),
                "high": _encode(bar.high),
                "low": _encode(bar.low),
                "close": _encode(bar.close),
                "source": bar.source,
                "adjusted": 0,
            }
            if any(existing[col] != val for col, val in expected.items()):
                raise LedgerConflictError(f"conflicting marks identity {mark_id}")
            return
        self._connection.execute(
            """INSERT INTO marks (
                   mark_id, ticker, session, open, high, low, close,
                   source, observed_at, adjusted
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                mark_id,
                ticker,
                _encode(bar.session),
                _encode(bar.open),
                _encode(bar.high),
                _encode(bar.low),
                _encode(bar.close),
                bar.source,
                _encode(bar.fetched_at),
                0,
            ),
        )

    def _record_marks(
        self,
        session: date,
        close_marks: dict[str, MarketBar],
        valuation_at: datetime,
        *,
        persist_all: bool = False,
        max_fetch_age: timedelta | None = None,
    ) -> None:
        open_lots = self._open_lots()
        required_tickers = sorted({lot["ticker"] for lot in open_lots})
        marks_by_ticker = self._validate_session_bars(
            session,
            close_marks,
            required_tickers,
            valuation_at,
            max_fetch_age=max_fetch_age,
        )
        if persist_all and close_marks:
            extra_tickers = sorted(set(close_marks) - set(marks_by_ticker))
            if extra_tickers:
                extra_bars = self._validate_session_bars(
                    session,
                    close_marks,
                    extra_tickers,
                    valuation_at,
                    max_fetch_age=max_fetch_age,
                )
                marks_by_ticker = {**marks_by_ticker, **extra_bars}
        for ticker, bar in sorted(marks_by_ticker.items()):
            self._insert_mark(ticker, bar)

    def _snapshot_account(
        self, session: date, epoch_id: str, valuation_at: datetime
    ) -> AccountSnapshot:
        open_lots = self._open_lots()
        tickers = sorted({lot["ticker"] for lot in open_lots})
        marks_by_ticker: dict[str, MarketBar] = {}
        for ticker in tickers:
            row = self._connection.execute(
                "SELECT * FROM marks WHERE ticker = ? AND session = ? AND adjusted = 0",
                (ticker, _encode(session)),
            ).fetchone()
            if row is None:
                raise MissingMarkError(f"missing persisted mark for {ticker}/{session}")
            close = _decimal(row["close"])
            marks_by_ticker[ticker] = MarketBar(
                ticker,
                session,
                _decimal(row["open"]) if row["open"] is not None else close,
                _decimal(row["high"]) if row["high"] is not None else close,
                _decimal(row["low"]) if row["low"] is not None else close,
                close,
                row["source"],
                _datetime(row["observed_at"]),
                bool(row["adjusted"]),
            )
        invalid_reason = self._session_invalid_reason(session)
        if invalid_reason is None:
            for ticker in tickers:
                ticker_reason = self._session_invalid_reason(session, ticker)
                if ticker_reason is not None:
                    invalid_reason = f"quarantined {ticker}: {ticker_reason}"
                    break
        snapshot = self._build_snapshot(
            session,
            epoch_id,
            valuation_at,
            open_lots,
            marks_by_ticker,
            valid=invalid_reason is None,
            invalid_reason=invalid_reason or "",
        )
        snapshot_row = {
            "snapshot_id": snapshot.snapshot_id,
            "cohort_id": snapshot.cohort_id,
            "epoch_id": snapshot.epoch_id,
            "session": snapshot.session,
            "valuation_at": snapshot.valuation_at,
            "cash": snapshot.cash,
            "long_market_value": snapshot.long_market_value,
            "short_liability": snapshot.short_liability,
            "gross_exposure": snapshot.gross_exposure,
            "net_exposure": snapshot.net_exposure,
            "margin_used": snapshot.margin_used,
            "buying_power": snapshot.buying_power,
            "realized_pnl": snapshot.realized_pnl,
            "unrealized_pnl": snapshot.unrealized_pnl,
            "gross_equity": snapshot.gross_equity,
            "slippage_cost": snapshot.slippage_cost,
            "commission_cost": snapshot.commission_cost,
            "other_fees": snapshot.other_fees,
            "borrow_cost": snapshot.borrow_cost,
            "financing_cost": snapshot.financing_cost,
            "dividend_cash": snapshot.dividend_cash,
            "net_equity": snapshot.net_equity,
            "high_water_mark": snapshot.high_water_mark,
            "valid": snapshot.valid,
            "invalid_reason": snapshot.invalid_reason,
            "dividend_receivable": snapshot.dividend_receivable,
        }
        existing = self._connection.execute(
            "SELECT * FROM account_snapshots WHERE snapshot_id = ?",
            (snapshot.snapshot_id,),
        ).fetchone()
        if existing is not None:
            self._insert_row_idempotent("account_snapshots", "snapshot_id", snapshot_row)
            return snapshot
        occupied = self._connection.execute(
            "SELECT snapshot_id FROM account_snapshots WHERE cohort_id = ? AND session = ?",
            (self.cohort_id, _encode(session)),
        ).fetchone()
        if occupied is not None:
            raise LedgerConflictError(
                f"conflicting account_snapshots session {self.cohort_id}/{session}"
            )
        self._insert_row_idempotent("account_snapshots", "snapshot_id", snapshot_row)
        return snapshot

    def _build_snapshot(
        self,
        session: date,
        epoch_id: str,
        valuation_at: datetime,
        open_lots: list[sqlite3.Row],
        marks_by_ticker: dict[str, MarketBar],
        *,
        valid: bool = True,
        invalid_reason: str = "",
    ) -> AccountSnapshot:
        summary = self._accounting_summary()
        long_market_value = Decimal("0")
        short_liability = Decimal("0")
        unrealized_pnl = Decimal("0")
        margin_used = Decimal("0")
        for lot in open_lots:
            quantity = Decimal(lot["open_qty"])
            entry = _decimal(lot["entry_price"])
            close = marks_by_ticker[lot["ticker"]].close
            if lot["direction"] == "long":
                long_market_value += quantity * close
                unrealized_pnl += (close - entry) * quantity
            else:
                short_liability += quantity * close
                unrealized_pnl += (entry - close) * quantity
                margin_used += max(
                    _decimal(lot["margin_reserved"]),
                    quantity * close * self._cost_model.margin_requirement,
                )
        div_recv = self.dividend_receivable()
        net_equity = summary["cash"] + long_market_value - short_liability + div_recv
        gross_exposure = long_market_value + short_liability
        net_exposure = long_market_value - short_liability
        cumulative_costs = (
            summary["slippage_cost"]
            + summary["commission_cost"]
            + summary["other_fees"]
            + summary["borrow_cost"]
            + summary["financing_cost"]
        )
        gross_equity = net_equity + cumulative_costs
        assert (
            net_equity
            == summary["cash"] + long_market_value - short_liability + div_recv
        )
        assert gross_equity - cumulative_costs == net_equity
        return AccountSnapshot(
            stable_id("snapshot", self.cohort_id, epoch_id, session),
            self.cohort_id,
            epoch_id,
            session,
            valuation_at,
            summary["cash"],
            long_market_value,
            short_liability,
            gross_exposure,
            net_exposure,
            margin_used,
            summary["cash"] - margin_used + self.dividend_payable_reserve(),
            summary["realized_pnl"],
            unrealized_pnl,
            gross_equity,
            summary["slippage_cost"],
            summary["commission_cost"],
            summary["other_fees"],
            summary["borrow_cost"],
            summary["financing_cost"],
            summary["dividend_cash"],
            net_equity,
            max(summary["high_water_mark"], net_equity),
            valid,
            invalid_reason,
            div_recv,
        )

    def _accounting_summary(self) -> dict[str, Decimal]:
        """Compute exact Python ``Decimal`` accounting totals directly from source rows."""
        cash_rows = self._connection.execute(
            "SELECT event_type, amount, detail FROM cash_events WHERE cohort_id = ?",
            (self.cohort_id,),
        ).fetchall()
        opening_amounts = [
            _decimal(r["amount"]) for r in cash_rows if r["event_type"] == "opening"
        ]
        if not opening_amounts:
            raise LedgerConflictError(
                f"missing accounting summary for {self.cohort_id}"
            )
        opening_cash = opening_amounts[0]
        cash = sum((_decimal(r["amount"]) for r in cash_rows), Decimal("0"))
        dividend_cash = sum(
            (_decimal(r["amount"]) for r in cash_rows if r["event_type"] == "dividend"),
            Decimal("0"),
        )
        split_cil_realized = sum(
            (
                parse_split_cil_realized_pnl(r["detail"])
                for r in cash_rows
                if r["event_type"] == "split_cash_in_lieu"
            ),
            Decimal("0"),
        )
        realized_pnl = split_cil_realized + sum(
            (
                _decimal(r["realized_pnl"])
                for r in self._connection.execute(
                    "SELECT realized_pnl FROM lot_closures WHERE cohort_id = ?",
                    (self.cohort_id,),
                )
            ),
            Decimal("0"),
        )
        fill_rows = self._connection.execute(
            "SELECT slippage, commission, other_fees FROM fills WHERE cohort_id = ?",
            (self.cohort_id,),
        ).fetchall()
        slippage_cost = sum((_decimal(r["slippage"]) for r in fill_rows), Decimal("0"))
        commission_cost = sum(
            (_decimal(r["commission"]) for r in fill_rows), Decimal("0")
        )
        other_fees = sum((_decimal(r["other_fees"]) for r in fill_rows), Decimal("0"))
        borrow_cost = sum(
            (
                _decimal(r["amount"])
                for r in self._connection.execute(
                    "SELECT amount FROM borrow_accruals WHERE cohort_id = ?",
                    (self.cohort_id,),
                )
            ),
            Decimal("0"),
        )
        financing_cost = sum(
            (
                _decimal(r["amount"])
                for r in self._connection.execute(
                    "SELECT amount FROM financing_accruals WHERE cohort_id = ?",
                    (self.cohort_id,),
                )
            ),
            Decimal("0"),
        )
        hwm_rows = self._connection.execute(
            "SELECT high_water_mark FROM account_snapshots WHERE cohort_id = ? AND valid = 1",
            (self.cohort_id,),
        ).fetchall()
        high_water_mark = max(
            (_decimal(r["high_water_mark"]) for r in hwm_rows),
            default=opening_cash,
        )
        return {
            "cash": cash,
            "realized_pnl": realized_pnl,
            "slippage_cost": slippage_cost,
            "commission_cost": commission_cost,
            "other_fees": other_fees,
            "borrow_cost": borrow_cost,
            "financing_cost": financing_cost,
            "dividend_cash": dividend_cash,
            "high_water_mark": max(high_water_mark, opening_cash),
        }

    # ------------------------------------------------------------------
    # Row Decoders
    # ------------------------------------------------------------------

    def _session_filters(
        self,
        table: str,
        start_session: date | None,
        end_session: date | None,
        epoch_id: str | None,
    ) -> tuple[list[str], list[object]]:
        if table not in {"account_snapshots", "benchmark_observations"}:
            raise ValueError("unapproved session table")
        clauses = ["1 = 1"]
        values: list[object] = []
        if start_session is not None:
            clauses.append("session >= ?")
            values.append(_encode(start_session))
        if end_session is not None:
            clauses.append("session <= ?")
            values.append(_encode(end_session))
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            values.append(epoch_id)
        return clauses, values

    def _intent_from_row(self, row: sqlite3.Row) -> OrderIntent:
        signal_ids = tuple(
            item[0]
            for item in self._connection.execute(
                "SELECT signal_id FROM intent_signals WHERE intent_id = ? "
                "ORDER BY signal_order, signal_id",
                (row["intent_id"],),
            )
        )
        return OrderIntent(
            row["intent_id"],
            signal_ids,
            row["cohort_id"],
            row["side"],
            row["requested_qty"],
            _datetime(row["created_at"]),
            _date(row["eligible_session"]),
            row["price_rule"],
            row["status"],
            _decimal(row["stop_price"]) if row["stop_price"] is not None else None,
            row["external_order_id"],
        )

    @staticmethod
    def _signal_from_row(row: sqlite3.Row) -> SignalRecord:
        return SignalRecord(
            row["signal_id"],
            row["epoch_id"],
            row["policy_id"],
            row["event_key"],
            row["strategy"],
            row["ticker"],
            row["direction"],
            _datetime(row["event_at"]) if row["event_at"] is not None else None,
            _datetime(row["observed_at"]),
            _date(row["reference_session"]),
            _decimal(row["reference_close"])
            if row["reference_close"] is not None
            else None,
            _datetime(row["decision_at"]),
            row["evidence_hash"],
        )

    @staticmethod
    def _fill_from_row(row: sqlite3.Row) -> Fill:
        return Fill(
            row["fill_id"],
            row["intent_id"],
            row["side"],
            _date(row["session"]),
            _datetime(row["effective_at"]),
            _datetime(row["processed_at"]),
            _decimal(row["reference_price"]),
            _decimal(row["fill_price"]),
            row["quantity"],
            _decimal(row["slippage"]),
            _decimal(row["commission"]),
            _decimal(row["other_fees"]),
        )

    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row) -> AccountSnapshot:
        decimal_columns = (
            "cash",
            "long_market_value",
            "short_liability",
            "gross_exposure",
            "net_exposure",
            "margin_used",
            "buying_power",
            "realized_pnl",
            "unrealized_pnl",
            "gross_equity",
            "slippage_cost",
            "commission_cost",
            "other_fees",
            "borrow_cost",
            "financing_cost",
            "dividend_cash",
            "net_equity",
            "high_water_mark",
        )
        values = [_decimal(row[column]) for column in decimal_columns]
        return AccountSnapshot(
            row["snapshot_id"],
            row["cohort_id"],
            row["epoch_id"],
            _date(row["session"]),
            _datetime(row["valuation_at"]),
            *values,
            bool(row["valid"]),
            row["invalid_reason"],
            _decimal(row["dividend_receivable"]),
        )

    def _benchmark_from_row(self, row: sqlite3.Row) -> BenchmarkObservation:
        return BenchmarkObservation(
            row["observation_id"],
            self.cohort_id,
            row["epoch_id"],
            _date(row["session"]),
            row["symbol"],
            _decimal(row["close"]),
            row["return_basis"],
            row["source"],
            _datetime(row["observed_at"]),
            bool(row["valid"]),
            row["invalid_reason"],
        )
