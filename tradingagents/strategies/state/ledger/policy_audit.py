"""Direct JSON CRUD and projections over ``policy_audit_records``."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
import sqlite3
from typing import Mapping

from tradingagents.strategies.execution import stable_id

from .connection import (
    LedgerConflictError,
    MissingMarkError,
    _canonical_json,
    _date,
    _datetime,
    _decimal,
    _encode,
    _require_timezone_aware,
)

RECORD_SIGNAL_PROVENANCE = "signal_policy_provenance"
RECORD_INTENT_PROVENANCE = "intent_policy_provenance"
RECORD_CANDIDATE_DECISION = "policy_candidate_decision"
RECORD_STAGING_MANIFEST = "policy_staging_audit_manifest"
RECORD_SESSION_CONTEXT = "policy_session_context"


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_exact_date(value: object, label: str) -> date:
    if type(value) is not date:
        raise TypeError(f"{label} must be an exact date")
    return value


def _normalized_string_tuple(
    values: tuple[str, ...], label: str, *, allow_empty: bool = True
) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{label} must be a tuple of strings")
    normalized = tuple(sorted({str(v).strip() for v in values if str(v).strip()}))
    if not allow_empty and not normalized:
        raise ValueError(f"{label} must not be empty")
    if len(normalized) > 256:
        raise ValueError(f"{label} must contain at most 256 values")
    return normalized


def _normalized_policy_payload(
    *,
    policy_version: str,
    event_key: str,
    source_event_keys: tuple[str, ...],
    strategy_tags: tuple[str, ...],
    risk_tags: tuple[str, ...],
    sector: str,
    journal_only: bool,
    order_eligible: bool,
    decision: str,
    reason_codes: tuple[str, ...],
    bound_context_digest: str,
    signal_ids: tuple[str, ...] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "policy_version": str(policy_version).strip(),
        "event_key": str(event_key).strip(),
        "source_event_keys": _normalized_string_tuple(source_event_keys, "source_event_keys"),
        "strategy_tags": _normalized_string_tuple(strategy_tags, "strategy_tags", allow_empty=False),
        "risk_tags": _normalized_string_tuple(risk_tags, "risk_tags"),
        "sector": str(sector).strip() or "Unknown",
        "journal_only": bool(journal_only),
        "order_eligible": bool(order_eligible),
        "decision": str(decision).strip(),
        "reason_codes": _normalized_string_tuple(reason_codes, "reason_codes", allow_empty=False),
        "bound_context_digest": str(bound_context_digest).strip(),
    }
    if signal_ids is not None:
        if isinstance(signal_ids, (str, bytes)):
            raise TypeError("signal_ids must be a tuple of strings")
        exact = tuple(str(v).strip() for v in signal_ids)
        if not exact or any(not v for v in exact) or len(set(exact)) != len(exact) or len(exact) > 256:
            raise ValueError("signal_ids must be nonempty and unique")
        payload["signal_ids"] = exact
    for req in ("policy_version", "event_key", "decision", "bound_context_digest"):
        if not payload[req]:
            raise ValueError(f"{req} must not be empty")
    if payload["journal_only"] and payload["order_eligible"]:
        raise ValueError("journal-only provenance cannot be order eligible")
    if payload["decision"] not in {"accepted", "trimmed", "rejected"}:
        raise ValueError("decision must be accepted, trimmed, or rejected")
    return payload


def _projection_limit(limit: int, *, maximum: int = 256) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise TypeError("policy projection limit must be an integer")
    if limit < 1 or limit > maximum:
        raise ValueError(f"policy projection limit must be between 1 and {maximum}")
    return limit


def _require_bound(rows: list[sqlite3.Row], limit: int, label: str) -> list[sqlite3.Row]:
    if len(rows) > limit:
        raise LedgerConflictError(f"{label} projection limit {limit} exceeded; refusing truncation")
    return rows


def _exact_sorted_ids(values: tuple[str, ...], label: str, *, max_items: int = 4096) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{label} must be a tuple of strings")
    items = list(values)
    for v in items:
        if not isinstance(v, str):
            raise TypeError(f"{label} must contain only str IDs")
        if not v or v != v.strip():
            raise ValueError(f"{label} must contain exact nonempty unpadded IDs")
    if len(set(items)) != len(items):
        raise ValueError(f"{label} must contain unique nonempty IDs")
    if len(items) > max_items:
        raise ValueError(f"{label} exceeds bound {max_items}")
    return tuple(sorted(items))


class PolicyAuditMixin:
    """Direct JSON CRUD and projections over cohort-scoped ``policy_audit_records``."""

    def _write_record(
        self,
        *,
        record_type: str,
        record_id: str,
        session: date,
        epoch_id: str,
        payload: Mapping[str, object],
        created_at: datetime,
        conflict_label: str,
    ) -> sqlite3.Row:
        payload_json = _canonical_json(payload)
        payload_sha256 = _sha256_hex(payload_json)
        encoded_session = _encode(session)
        with self.transaction():
            existing = self._connection.execute(
                """SELECT * FROM policy_audit_records
                   WHERE cohort_id = ? AND record_type = ? AND record_id = ?""",
                (self.cohort_id, record_type, record_id),
            ).fetchone()
            if existing is not None:
                if (
                    existing["session"] != encoded_session
                    or existing["epoch_id"] != epoch_id
                    or existing["payload_json"] != payload_json
                ):
                    raise LedgerConflictError(f"conflicting {conflict_label} {record_id}")
                return existing
            self._connection.execute(
                """INSERT INTO policy_audit_records (
                       cohort_id, record_type, record_id, session, epoch_id,
                       payload_json, payload_sha256, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.cohort_id,
                    record_type,
                    record_id,
                    encoded_session,
                    epoch_id,
                    payload_json,
                    payload_sha256,
                    _encode(created_at),
                ),
            )
            row = self._connection.execute(
                """SELECT * FROM policy_audit_records
                   WHERE cohort_id = ? AND record_type = ? AND record_id = ?""",
                (self.cohort_id, record_type, record_id),
            ).fetchone()
            assert row is not None
            return row

    def _read_record(self, record_type: str, record_id: str) -> sqlite3.Row | None:
        return self._connection.execute(
            """SELECT * FROM policy_audit_records
               WHERE cohort_id = ? AND record_type = ? AND record_id = ?""",
            (self.cohort_id, record_type, record_id),
        ).fetchone()

    @staticmethod
    def _loads_payload(row: sqlite3.Row, label: str) -> dict[str, object]:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise LedgerConflictError(f"malformed {label} {row['record_id']}") from exc
        if not isinstance(payload, dict):
            raise LedgerConflictError(f"malformed {label} {row['record_id']}")
        return payload

    # ------------------------------------------------------------------
    # 1. Policy session context binding (staging / execution)
    # ------------------------------------------------------------------

    def bind_policy_session_context(
        self,
        session: date,
        *,
        binding_kind: str = "staging",
        epoch_id: str,
        policy_version: str,
        policy_config: Mapping[str, object],
        context: Mapping[str, object],
        bound_at: datetime,
    ) -> dict[str, object]:
        session = _require_exact_date(session, "session")
        _require_timezone_aware(bound_at, "bound_at")
        if binding_kind not in {"staging", "execution"}:
            raise ValueError("binding_kind must be staging or execution")
        epoch_id = str(epoch_id).strip()
        policy_version = str(policy_version).strip()
        if not epoch_id or not policy_version:
            raise ValueError("epoch_id and policy_version must not be empty")
        configured_version = policy_config.get("version")
        if configured_version is not None and str(configured_version) != policy_version:
            raise ValueError("policy_config version does not match policy_version")

        config_json = _canonical_json(policy_config)
        context_json = _canonical_json(context)
        config_digest = stable_id("policy_config", config_json)
        context_digest = stable_id("policy_context", context_json)
        binding_payload_json = _canonical_json(
            {
                "cohort_id": self.cohort_id,
                "session": _encode(session),
                "binding_kind": binding_kind,
                "epoch_id": epoch_id,
                "policy_version": policy_version,
                "policy_config_digest": config_digest,
                "context_digest": context_digest,
            }
        )
        envelope = {
            "cohort_id": self.cohort_id,
            "session": _encode(session),
            "binding_kind": binding_kind,
            "epoch_id": epoch_id,
            "policy_version": policy_version,
            "policy_config_json": config_json,
            "policy_config_digest": config_digest,
            "context_json": context_json,
            "context_digest": context_digest,
            "payload_json": binding_payload_json,
            "payload_digest": stable_id("policy_binding", binding_payload_json),
        }
        row = self._write_record(
            record_type=RECORD_SESSION_CONTEXT,
            record_id=f"{session.isoformat()}:{binding_kind}",
            session=session,
            epoch_id=epoch_id,
            payload=envelope,
            created_at=bound_at,
            conflict_label=f"policy session context {self.cohort_id}/{session}/{binding_kind}",
        )
        return self._decode_session_context(row)

    def read_policy_session_context(
        self, session: date, *, binding_kind: str = "staging"
    ) -> dict[str, object] | None:
        session = _require_exact_date(session, "session")
        if binding_kind not in {"staging", "execution"}:
            raise ValueError("binding_kind must be staging or execution")
        row = self._read_record(RECORD_SESSION_CONTEXT, f"{session.isoformat()}:{binding_kind}")
        return None if row is None else self._decode_session_context(row)

    def _decode_session_context(self, row: sqlite3.Row) -> dict[str, object]:
        env = self._loads_payload(row, "policy session context")
        try:
            config_json = str(env["policy_config_json"])
            context_json = str(env["context_json"])
            return {
                "cohort_id": str(row["cohort_id"]),
                "session": _date(row["session"]),
                "binding_kind": str(env["binding_kind"]),
                "epoch_id": str(row["epoch_id"]),
                "policy_version": str(env["policy_version"]),
                "policy_config": json.loads(config_json),
                "policy_config_json": config_json,
                "policy_config_digest": str(env["policy_config_digest"]),
                "context": json.loads(context_json),
                "context_json": context_json,
                "context_digest": str(env["context_digest"]),
                "payload_json": str(env["payload_json"]),
                "payload_digest": str(env["payload_digest"]),
                "bound_at": _datetime(row["created_at"]),
            }
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise LedgerConflictError(f"tampered policy session context {row['record_id']}") from exc

    # ------------------------------------------------------------------
    # 2. Signal policy provenance
    # ------------------------------------------------------------------

    def record_signal_policy_provenance(
        self,
        signal_id: str,
        *,
        policy_version: str,
        event_key: str,
        source_event_keys: tuple[str, ...],
        strategy_tags: tuple[str, ...],
        risk_tags: tuple[str, ...],
        sector: str,
        journal_only: bool,
        order_eligible: bool,
        decision: str,
        reason_codes: tuple[str, ...],
        bound_context_digest: str,
        captured_at: datetime,
    ) -> dict[str, object]:
        _require_timezone_aware(captured_at, "captured_at")
        signals = self.signals_by_ids((signal_id,))
        if len(signals) != 1:
            raise ValueError(f"unknown signal {signal_id}")
        signal = signals[0]
        payload = _normalized_policy_payload(
            policy_version=policy_version,
            event_key=event_key,
            source_event_keys=source_event_keys,
            strategy_tags=strategy_tags,
            risk_tags=risk_tags,
            sector=sector,
            journal_only=journal_only,
            order_eligible=order_eligible,
            decision=decision,
            reason_codes=reason_codes,
            bound_context_digest=bound_context_digest,
        )
        if payload["decision"] not in {"accepted", "rejected"} or bool(payload["order_eligible"]) != (
            payload["decision"] == "accepted"
        ):
            raise ValueError("signal decision must be accepted iff ingress order eligible")
        if payload["event_key"] != signal.event_key:
            raise LedgerConflictError(f"signal policy event key mismatch for {signal_id}")
        if signal.strategy not in payload["strategy_tags"]:  # type: ignore[operator]
            raise LedgerConflictError(f"signal policy strategy mismatch for {signal_id}")
        binding = self.read_policy_session_context(signal.reference_session, binding_kind="staging")
        if (
            binding is None
            or binding["epoch_id"] != signal.epoch_id
            or binding["policy_version"] != payload["policy_version"]
            or binding["context_digest"] != payload["bound_context_digest"]
        ):
            raise LedgerConflictError(f"signal policy binding mismatch for {signal_id}")
        row = self._write_record(
            record_type=RECORD_SIGNAL_PROVENANCE,
            record_id=signal_id,
            session=signal.reference_session,
            epoch_id=signal.epoch_id,
            payload=payload,
            created_at=captured_at,
            conflict_label="signal policy provenance",
        )
        return self._decode_signal_provenance(row)

    def read_signal_policy_provenance(self, signal_id: str) -> dict[str, object] | None:
        row = self._read_record(RECORD_SIGNAL_PROVENANCE, signal_id)
        return None if row is None else self._decode_signal_provenance(row)

    def _decode_signal_provenance(self, row: sqlite3.Row) -> dict[str, object]:
        signal_id = str(row["record_id"])
        p = self._loads_payload(row, "signal policy provenance")
        payload_json = str(row["payload_json"])
        try:
            decoded: dict[str, object] = {
                "signal_id": signal_id,
                "policy_version": str(p["policy_version"]),
                "event_key": str(p["event_key"]),
                "source_event_keys": tuple(str(v) for v in p["source_event_keys"]),  # type: ignore[union-attr]
                "strategy_tags": tuple(str(v) for v in p["strategy_tags"]),  # type: ignore[union-attr]
                "risk_tags": tuple(str(v) for v in p["risk_tags"]),  # type: ignore[union-attr]
                "sector": str(p["sector"]),
                "journal_only": bool(p["journal_only"]),
                "order_eligible": bool(p["order_eligible"]),
                "decision": str(p["decision"]),
                "reason_codes": tuple(str(v) for v in p["reason_codes"]),  # type: ignore[union-attr]
                "bound_context_digest": str(p["bound_context_digest"]),
                "payload_json": payload_json,
                "payload_digest": stable_id("policy_payload", "signal", signal_id, payload_json),
                "captured_at": _datetime(row["created_at"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerConflictError(f"tampered signal policy provenance {signal_id}") from exc
        signals = self.signals_by_ids((signal_id,))
        if (
            len(signals) != 1
            or signals[0].event_key != decoded["event_key"]
            or signals[0].strategy not in decoded["strategy_tags"]  # type: ignore[operator]
        ):
            raise LedgerConflictError(f"mismatched signal policy provenance {signal_id}")
        return decoded

    # ------------------------------------------------------------------
    # 3. Intent policy provenance
    # ------------------------------------------------------------------

    def record_intent_policy_provenance(
        self,
        intent_id: str,
        *,
        signal_ids: tuple[str, ...],
        policy_version: str,
        event_key: str,
        source_event_keys: tuple[str, ...],
        strategy_tags: tuple[str, ...],
        risk_tags: tuple[str, ...],
        sector: str,
        journal_only: bool,
        order_eligible: bool,
        decision: str,
        reason_codes: tuple[str, ...],
        bound_context_digest: str,
        captured_at: datetime,
    ) -> dict[str, object]:
        _require_timezone_aware(captured_at, "captured_at")
        stored_intent = self.intent(intent_id)
        if stored_intent is None:
            raise ValueError(f"unknown order intent {intent_id}")
        payload = _normalized_policy_payload(
            policy_version=policy_version,
            event_key=event_key,
            source_event_keys=source_event_keys,
            strategy_tags=strategy_tags,
            risk_tags=risk_tags,
            sector=sector,
            journal_only=journal_only,
            order_eligible=order_eligible,
            decision=decision,
            reason_codes=reason_codes,
            bound_context_digest=bound_context_digest,
            signal_ids=signal_ids,
        )
        if tuple(payload["signal_ids"]) != stored_intent.signal_ids:  # type: ignore[arg-type]
            raise LedgerConflictError(f"intent policy signal provenance mismatch for {intent_id}")
        if payload["decision"] not in {"accepted", "trimmed"} or not payload["order_eligible"] or payload["journal_only"]:
            raise LedgerConflictError(f"invalid entry intent policy decision {intent_id}")
        entry_intent = stored_intent.side in {"buy", "short"}
        for sid in stored_intent.signal_ids:
            companion = self.read_signal_policy_provenance(sid)
            if companion is None:
                raise LedgerConflictError(f"missing signal policy provenance {sid} for {intent_id}")
            if entry_intent and (companion["journal_only"] or not companion["order_eligible"]):
                raise LedgerConflictError(f"ineligible signal policy provenance {sid} for {intent_id}")
        signals = self.signals_by_ids(stored_intent.signal_ids)
        epoch_id = signals[0].epoch_id if signals else ""
        row = self._write_record(
            record_type=RECORD_INTENT_PROVENANCE,
            record_id=intent_id,
            session=stored_intent.eligible_session,
            epoch_id=epoch_id,
            payload=payload,
            created_at=captured_at,
            conflict_label="intent policy provenance",
        )
        return self._decode_intent_provenance(row)

    def read_intent_policy_provenance(self, intent_id: str) -> dict[str, object] | None:
        row = self._read_record(RECORD_INTENT_PROVENANCE, intent_id)
        return None if row is None else self._decode_intent_provenance(row)

    def _decode_intent_provenance(self, row: sqlite3.Row) -> dict[str, object]:
        intent_id = str(row["record_id"])
        p = self._loads_payload(row, "intent policy provenance")
        payload_json = str(row["payload_json"])
        try:
            return {
                "intent_id": intent_id,
                "policy_version": str(p["policy_version"]),
                "event_key": str(p["event_key"]),
                "source_event_keys": tuple(str(v) for v in p["source_event_keys"]),  # type: ignore[union-attr]
                "strategy_tags": tuple(str(v) for v in p["strategy_tags"]),  # type: ignore[union-attr]
                "risk_tags": tuple(str(v) for v in p["risk_tags"]),  # type: ignore[union-attr]
                "sector": str(p["sector"]),
                "journal_only": bool(p["journal_only"]),
                "order_eligible": bool(p["order_eligible"]),
                "decision": str(p["decision"]),
                "reason_codes": tuple(str(v) for v in p["reason_codes"]),  # type: ignore[union-attr]
                "bound_context_digest": str(p["bound_context_digest"]),
                "signal_ids": tuple(str(v) for v in p["signal_ids"]),  # type: ignore[union-attr]
                "payload_json": payload_json,
                "payload_digest": stable_id("policy_payload", "intent", intent_id, payload_json),
                "captured_at": _datetime(row["created_at"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerConflictError(f"tampered intent policy provenance {intent_id}") from exc

    # ------------------------------------------------------------------
    # 4. Policy candidate decisions
    # ------------------------------------------------------------------

    def record_policy_candidate_decision(
        self,
        session: date,
        *,
        epoch_id: str,
        policy_version: str,
        ticker: str,
        direction: str,
        event_key: str,
        signal_ids: tuple[str, ...],
        requested_weight: float,
        approved_weight: float,
        decision: str,
        reason_codes: tuple[str, ...],
        bound_context_digest: str,
        captured_at: datetime,
    ) -> dict[str, object]:
        session = _require_exact_date(session, "session")
        _require_timezone_aware(captured_at, "captured_at")
        if direction not in {"long", "short"}:
            raise ValueError("candidate policy direction must be long or short")
        if decision not in {"accepted", "trimmed", "rejected"}:
            raise ValueError("candidate policy decision is invalid")
        if (
            not math.isfinite(requested_weight)
            or not math.isfinite(approved_weight)
            or requested_weight <= 0
            or approved_weight < 0
            or approved_weight > requested_weight
        ):
            raise ValueError("candidate policy weights are invalid")
        if decision == "accepted" and approved_weight != requested_weight:
            raise ValueError("accepted candidate must preserve requested weight")
        if decision == "trimmed" and not (0 < approved_weight < requested_weight):
            raise ValueError("trimmed candidate must reduce to positive weight")
        if decision == "rejected" and approved_weight != 0:
            raise ValueError("rejected candidate must approve zero weight")
        exact_ids = tuple(str(v).strip() for v in signal_ids)
        if not exact_ids or exact_ids != tuple(sorted(set(exact_ids))) or any(not v for v in exact_ids):
            raise ValueError("candidate policy signal_ids must be sorted, nonempty, and unique")
        signals = self.signals_by_ids(exact_ids)
        if len(signals) != len(exact_ids) or any(
            s.epoch_id != epoch_id or s.reference_session != session or s.ticker != ticker or s.direction != direction
            for s in signals
        ):
            raise LedgerConflictError("candidate policy signal provenance mismatch")
        companions = [self.read_signal_policy_provenance(sid) for sid in exact_ids]
        if any(c is None or not c["order_eligible"] or c["policy_version"] != policy_version or c["bound_context_digest"] != bound_context_digest for c in companions):
            raise LedgerConflictError("candidate policy companion mismatch")
        if event_key != sorted(str(c["event_key"]) for c in companions if c is not None)[0]:
            raise LedgerConflictError("candidate policy event identity mismatch")
        payload = {
            "cohort_id": self.cohort_id,
            "session": _encode(session),
            "epoch_id": str(epoch_id),
            "policy_version": str(policy_version),
            "ticker": str(ticker),
            "direction": direction,
            "event_key": str(event_key),
            "signal_ids": list(exact_ids),
            "requested_weight": format(Decimal(str(requested_weight)), "f"),
            "approved_weight": format(Decimal(str(approved_weight)), "f"),
            "decision": decision,
            "reason_codes": list(_normalized_string_tuple(reason_codes, "reason_codes", allow_empty=False)),
            "bound_context_digest": str(bound_context_digest),
        }
        payload_json = _canonical_json(payload)
        decision_id = stable_id("policy_candidate_decision", payload_json)
        candidate_key = (str(policy_version), str(ticker), direction, str(event_key), exact_ids)
        with self.transaction():
            existing_rows = self._connection.execute(
                """SELECT * FROM policy_audit_records
                   WHERE cohort_id = ? AND record_type = ? AND session = ? AND epoch_id = ?""",
                (self.cohort_id, RECORD_CANDIDATE_DECISION, _encode(session), epoch_id),
            ).fetchall()
            for existing in existing_rows:
                stored = self._decode_candidate_decision(existing)
                stored_key = (
                    str(stored["policy_version"]),
                    str(stored["ticker"]),
                    str(stored["direction"]),
                    str(stored["event_key"]),
                    tuple(stored["signal_ids"]),  # type: ignore[arg-type]
                )
                if stored_key == candidate_key:
                    if stored["payload_json"] != payload_json:
                        raise LedgerConflictError(f"conflicting policy candidate decision {decision_id}")
                    return stored
            row = self._write_record(
                record_type=RECORD_CANDIDATE_DECISION,
                record_id=decision_id,
                session=session,
                epoch_id=epoch_id,
                payload=payload,
                created_at=captured_at,
                conflict_label="policy candidate decision",
            )
        return self._decode_candidate_decision(row)

    def read_policy_candidate_decisions(
        self,
        start: date | None = None,
        end: date | None = None,
        *,
        epoch_id: str | None = None,
        limit: int = 4096,
    ) -> tuple[dict[str, object], ...]:
        limit = _projection_limit(limit, maximum=4096)
        clauses = ["cohort_id = ?", "record_type = ?"]
        values: list[object] = [self.cohort_id, RECORD_CANDIDATE_DECISION]
        if start is not None:
            clauses.append("session >= ?")
            values.append(_encode(_require_exact_date(start, "start")))
        if end is not None:
            clauses.append("session <= ?")
            values.append(_encode(_require_exact_date(end, "end")))
        if epoch_id is not None:
            exact_epoch = str(epoch_id).strip()
            if not exact_epoch:
                raise ValueError("epoch_id must not be empty")
            clauses.append("epoch_id = ?")
            values.append(exact_epoch)
        rows = self._connection.execute(
            "SELECT * FROM policy_audit_records WHERE " + " AND ".join(clauses) + " ORDER BY session, record_id LIMIT ?",
            (*values, limit + 1),
        ).fetchall()
        return tuple(self._decode_candidate_decision(r) for r in _require_bound(rows, limit, "policy candidate decision"))

    def _decode_candidate_decision(self, row: sqlite3.Row) -> dict[str, object]:
        p = self._loads_payload(row, "policy candidate decision")
        decision_id = str(row["record_id"])
        payload_json = str(row["payload_json"])
        try:
            return {
                "decision_id": decision_id,
                **p,
                "session": _date(row["session"]),
                "signal_ids": tuple(str(v) for v in p["signal_ids"]),  # type: ignore[union-attr]
                "reason_codes": tuple(str(v) for v in p["reason_codes"]),  # type: ignore[union-attr]
                "requested_weight": float(p["requested_weight"]),  # type: ignore[arg-type]
                "approved_weight": float(p["approved_weight"]),  # type: ignore[arg-type]
                "payload_json": payload_json,
                "payload_digest": stable_id("policy_candidate_payload", decision_id, payload_json),
                "captured_at": _datetime(row["created_at"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerConflictError(f"tampered policy candidate decision {decision_id}") from exc

    # ------------------------------------------------------------------
    # 5. Policy staging audit manifests (cohort-scoped signal ownership)
    # ------------------------------------------------------------------

    def _cohort_staging_ingress(
        self, session: date, epoch_id: str, policy_id: str, input_signal_ids: tuple[str, ...] | None
    ) -> tuple[str, ...]:
        rows = self._connection.execute(
            """SELECT signal_id FROM signals
               WHERE reference_session = ? AND epoch_id = ? AND policy_id = ?
               ORDER BY signal_id""",
            (_encode(session), epoch_id, policy_id),
        ).fetchall()
        scoped_ids = [str(r["signal_id"]) for r in rows]
        if input_signal_ids is not None:
            scoped_set = set(scoped_ids)
            members = set(input_signal_ids)
            if not members <= scoped_set:
                raise LedgerConflictError("policy staging input scope mismatch")
            owned: set[str] = set()
            ingress: list[str] = []
            for sid in scoped_ids:
                comp = self.read_signal_policy_provenance(sid)
                if comp is None:
                    if sid in members:
                        raise LedgerConflictError("missing staging signal policy provenance")
                    continue
                owned.add(sid)
                if comp["order_eligible"]:
                    ingress.append(sid)
            if owned != members:
                raise LedgerConflictError("policy staging input membership mismatch")
            return tuple(ingress)

        owned_ids = self.cohort_signal_ids(epoch_id=epoch_id, policy_id=policy_id, end_session=session)
        ingress = []
        for sid in scoped_ids:
            if sid not in owned_ids:
                other = self._connection.execute(
                    """SELECT 1 FROM policy_audit_records
                       WHERE cohort_id != ? AND record_type = ? AND record_id = ?
                       LIMIT 1""",
                    (self.cohort_id, RECORD_SIGNAL_PROVENANCE, sid),
                ).fetchone()
                if other is not None:
                    continue
            comp = self.read_signal_policy_provenance(sid)
            if comp is None:
                raise LedgerConflictError("missing staging signal policy provenance")
            if comp["order_eligible"]:
                ingress.append(sid)
        return tuple(ingress)

    def record_policy_staging_audit_manifest(
        self,
        session: date,
        *,
        epoch_id: str,
        policy_id: str,
        policy_version: str,
        bound_context_digest: str,
        ingress_signal_ids: tuple[str, ...],
        candidate_decision_ids: tuple[str, ...],
        committee_not_selected_ids: tuple[str, ...],
        recorded_at: datetime,
        input_signal_ids: tuple[str, ...] | None = None,
    ) -> dict[str, object]:
        session = _require_exact_date(session, "session")
        _require_timezone_aware(recorded_at, "recorded_at")
        epoch_id, policy_id = str(epoch_id).strip(), str(policy_id).strip()
        policy_version, bound_context_digest = str(policy_version).strip(), str(bound_context_digest).strip()
        if not all((epoch_id, policy_id, policy_version, bound_context_digest)):
            raise ValueError("policy staging manifest identity must not be empty")
        inputs = None if input_signal_ids is None else _exact_sorted_ids(input_signal_ids, "input_signal_ids")
        ingress = _exact_sorted_ids(ingress_signal_ids, "ingress_signal_ids")
        decision_ids = _exact_sorted_ids(candidate_decision_ids, "candidate_decision_ids")
        nonselected = _exact_sorted_ids(committee_not_selected_ids, "committee_not_selected_ids")
        binding = self.read_policy_session_context(session, binding_kind="staging")
        if (
            binding is None
            or binding["epoch_id"] != epoch_id
            or binding["policy_version"] != policy_version
            or binding["context_digest"] != bound_context_digest
        ):
            raise LedgerConflictError("policy staging manifest binding mismatch")
        if ingress != self._cohort_staging_ingress(session, epoch_id, policy_id, inputs):
            raise LedgerConflictError("policy staging ingress partition mismatch")
        covered: set[str] = set()
        for did in decision_ids:
            drow = self._read_record(RECORD_CANDIDATE_DECISION, did)
            if drow is None:
                raise LedgerConflictError(f"missing policy candidate decision {did}")
            d = self._decode_candidate_decision(drow)
            if (
                d["session"] != session
                or d["epoch_id"] != epoch_id
                or d["policy_version"] != policy_version
                or d["bound_context_digest"] != bound_context_digest
            ):
                raise LedgerConflictError("policy staging candidate scope mismatch")
            contributors = set(str(v) for v in d["signal_ids"])  # type: ignore[union-attr]
            if covered & contributors:
                raise LedgerConflictError("policy staging candidate contributors overlap")
            covered.update(contributors)
        if set(nonselected) & covered or covered | set(nonselected) != set(ingress):
            raise LedgerConflictError("policy staging decision partition mismatch")
        payload: dict[str, object] = {
            "cohort_id": self.cohort_id,
            "session": _encode(session),
            "epoch_id": epoch_id,
            "policy_id": policy_id,
            "policy_version": policy_version,
            "bound_context_digest": bound_context_digest,
            "ingress_signal_ids": list(ingress),
            "candidate_decision_ids": list(decision_ids),
            "committee_not_selected_ids": list(nonselected),
        }
        if inputs is not None:
            payload["input_signal_ids"] = list(inputs)
        row = self._write_record(
            record_type=RECORD_STAGING_MANIFEST,
            record_id=f"{session.isoformat()}:{epoch_id}:{policy_id}",
            session=session,
            epoch_id=epoch_id,
            payload=payload,
            created_at=recorded_at,
            conflict_label="policy staging audit manifest",
        )
        return self._decode_staging_manifest(row, require_complete=False)

    def read_policy_staging_audit_manifests(
        self, *, epoch_id: str | None = None, limit: int = 256
    ) -> tuple[dict[str, object], ...]:
        limit = _projection_limit(limit, maximum=4096)
        clauses = ["cohort_id = ?", "record_type = ?"]
        values: list[object] = [self.cohort_id, RECORD_STAGING_MANIFEST]
        if epoch_id is not None:
            exact_epoch = str(epoch_id).strip()
            if not exact_epoch:
                raise ValueError("epoch_id must not be empty")
            clauses.append("epoch_id = ?")
            values.append(exact_epoch)
        rows = self._connection.execute(
            "SELECT * FROM policy_audit_records WHERE " + " AND ".join(clauses) + " ORDER BY session, record_id LIMIT ?",
            (*values, limit + 1),
        ).fetchall()
        return tuple(self._decode_staging_manifest(r) for r in _require_bound(rows, limit, "staging audit manifest"))

    def _decode_staging_manifest(
        self, row: sqlite3.Row, *, require_complete: bool = True
    ) -> dict[str, object]:
        p = self._loads_payload(row, "policy staging audit manifest")
        try:
            if "input_signal_ids" in p and not isinstance(p["input_signal_ids"], list):
                raise TypeError("input_signal_ids must be an array")
            inputs = (
                _exact_sorted_ids(tuple(p["input_signal_ids"]), "input_signal_ids")  # type: ignore[arg-type]
                if "input_signal_ids" in p
                else None
            )
            ingress = _exact_sorted_ids(tuple(p["ingress_signal_ids"]), "ingress_signal_ids")  # type: ignore[arg-type]
            decisions = _exact_sorted_ids(tuple(p["candidate_decision_ids"]), "candidate_decision_ids")  # type: ignore[arg-type]
            nonselected = _exact_sorted_ids(tuple(p["committee_not_selected_ids"]), "committee_not_selected_ids")  # type: ignore[arg-type]
            session_date = _date(row["session"])
            epoch_id = str(row["epoch_id"])
            policy_id = str(p["policy_id"])
            recorded_at = _datetime(row["created_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerConflictError(f"tampered policy staging audit manifest {row['record_id']}") from exc
        if require_complete:
            if not self.staging_completed(session_date, epoch_id, policy_id):
                raise LedgerConflictError("policy staging audit is incomplete")
            actual_ingress = self._cohort_staging_ingress(session_date, epoch_id, policy_id, inputs)
            if actual_ingress != ingress:
                raise LedgerConflictError("policy staging audit ingress mismatch")
        payload_json = str(row["payload_json"])
        manifest_id = stable_id("policy_staging_audit_manifest", payload_json)
        result: dict[str, object] = {
            "manifest_id": manifest_id,
            **p,
            "session": session_date,
            "ingress_signal_ids": ingress,
            "candidate_decision_ids": decisions,
            "committee_not_selected_ids": nonselected,
            "payload_json": payload_json,
            "payload_digest": stable_id("policy_staging_audit_payload", manifest_id, payload_json),
            "recorded_at": recorded_at,
        }
        if inputs is not None:
            result["input_signal_ids"] = inputs
        return result

    # ------------------------------------------------------------------
    # 6. Projections & consumed event keys
    # ------------------------------------------------------------------

    def policy_pending_entry_projection(
        self, exclude_intent_id: str | None = None, *, limit: int = 256
    ) -> tuple[dict[str, object], ...]:
        """Return every outstanding entry intent with its bound policy provenance."""
        limit = _projection_limit(limit)
        clauses = ["cohort_id = ?", "status = 'pending'", "side IN ('buy', 'short')"]
        values: list[object] = [self.cohort_id]
        if exclude_intent_id is not None:
            clauses.append("intent_id != ?")
            values.append(str(exclude_intent_id))
        rows = self._connection.execute(
            "SELECT * FROM order_intents WHERE "
            + " AND ".join(clauses)
            + " ORDER BY eligible_session, created_at, intent_id LIMIT ?",
            (*values, limit + 1),
        ).fetchall()
        projection: list[dict[str, object]] = []
        for row in _require_bound(rows, limit, "pending policy"):
            intent = self._intent_from_row(row)
            prov = self.read_intent_policy_provenance(intent.intent_id)
            if prov is None or prov["journal_only"] or not prov["order_eligible"]:
                raise LedgerConflictError(f"missing or ineligible pending entry provenance {intent.intent_id}")
            signals = self.signals_by_ids(intent.signal_ids)
            tickers = {s.ticker for s in signals}
            ref_closes = {s.reference_close for s in signals}
            if len(signals) != len(intent.signal_ids) or len(tickers) != 1 or len(ref_closes) != 1:
                raise LedgerConflictError(f"ambiguous signal provenance for pending intent {intent.intent_id}")
            ref_close = next(iter(ref_closes))
            if not ref_close.is_finite() or ref_close <= 0:
                raise LedgerConflictError(f"pending intent {intent.intent_id} has invalid reference_close")
            projection.append(
                {
                    "intent_id": intent.intent_id,
                    "ticker": next(iter(tickers)),
                    "direction": "long" if intent.side == "buy" else "short",
                    "quantity": intent.requested_qty,
                    "reference_close": ref_close,
                    "marked_value": Decimal(intent.requested_qty) * ref_close,
                    "eligible_session": intent.eligible_session,
                    "event_key": prov["event_key"],
                    "source_event_keys": prov["source_event_keys"],
                    "strategy_tags": prov["strategy_tags"],
                    "risk_tags": prov["risk_tags"],
                    "sector": prov["sector"],
                    "policy_version": prov["policy_version"],
                    "bound_context_digest": prov["bound_context_digest"],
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
        """Return marked open lots using persisted raw ledger marks or supplied opening prices."""
        session = _require_exact_date(session, "session")
        limit = _projection_limit(limit)
        mark_cmp = (
            "<"
            if prices is None and self.in_session_execution(session) and not self.session_completed(session)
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
            (_encode(session), self.cohort_id, limit + 1),
        ).fetchall()
        projection: list[dict[str, object]] = []
        for row in _require_bound(rows, limit, "open-lot policy"):
            opened_session = _date(row["opened_session"])
            if opened_session > session:
                raise LedgerConflictError(f"open lot {row['lot_id']} is from future session")
            prov = self.read_intent_policy_provenance(str(row["intent_id"]))
            if prov is None:
                raise LedgerConflictError(f"missing intent policy provenance {row['intent_id']}")
            if prices is not None:
                mark = prices.get(str(row["ticker"]))
                if not isinstance(mark, Decimal):
                    raise MissingMarkError(f"missing exact opening mark for {row['ticker']}")
                mark_session, mark_source = session, "bound_session_open"
            elif row["mark_close"] is None:
                if opened_session != session:
                    raise MissingMarkError(f"missing persisted raw mark for {row['ticker']}/{session}")
                mark, mark_session, mark_source = _decimal(row["opening_reference_price"]), session, "opening_reference"
            else:
                mark, mark_session, mark_source = _decimal(row["mark_close"]), _date(row["mark_session"]), str(row["mark_source"])
            qty = int(row["open_qty"])
            if not mark.is_finite() or mark <= 0:
                raise MissingMarkError(f"invalid persisted raw mark for {row['ticker']}/{session}")
            if qty <= 0:
                raise LedgerConflictError(f"invalid open quantity for lot {row['lot_id']}")
            projection.append(
                {
                    "lot_id": str(row["lot_id"]),
                    "intent_id": str(row["intent_id"]),
                    "ticker": str(row["ticker"]),
                    "direction": str(row["direction"]),
                    "quantity": qty,
                    "marked_value": Decimal(qty) * mark,
                    "mark": mark,
                    "mark_session": mark_session,
                    "mark_source": mark_source,
                    "event_key": prov["event_key"],
                    "source_event_keys": prov["source_event_keys"],
                    "strategy_tags": prov["strategy_tags"],
                    "risk_tags": prov["risk_tags"],
                    "sector": prov["sector"],
                    "policy_version": prov["policy_version"],
                    "bound_context_digest": prov["bound_context_digest"],
                }
            )
        return tuple(projection)

    def consumed_event_keys(self, *, limit: int = 4096) -> frozenset[str]:
        """Return event identities consumed by authoritative filled entry intents."""
        limit = _projection_limit(limit, maximum=4096)
        rows = self._connection.execute(
            """SELECT intent_id FROM order_intents
               WHERE cohort_id = ? AND status = 'filled' AND side IN ('buy', 'short')
               ORDER BY eligible_session, created_at, intent_id LIMIT ?""",
            (self.cohort_id, limit + 1),
        ).fetchall()
        consumed: set[str] = set()
        for row in _require_bound(rows, limit, "consumed-event"):
            intent_id = str(row["intent_id"])
            prov = self.read_intent_policy_provenance(intent_id)
            if prov is None or prov["journal_only"] or not prov["order_eligible"]:
                raise LedgerConflictError(f"missing or ineligible filled entry provenance {intent_id}")
            for sid in prov["signal_ids"]:  # type: ignore[union-attr]
                sprov = self.read_signal_policy_provenance(str(sid))
                if sprov is None:
                    raise LedgerConflictError(f"missing signal policy provenance {sid} for {intent_id}")
                consumed.add(str(sprov["event_key"]))
                if len(consumed) > limit:
                    raise LedgerConflictError(f"consumed-event projection limit {limit} exceeded; refusing truncation")
        return frozenset(consumed)
