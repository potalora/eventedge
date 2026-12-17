"""Corporate actions (splits, cash dividends, payment terms, quarantines)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from fractions import Fraction
import json
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.strategies.execution import (
    CorporateAction,
    LedgerEvent,
    OrderIntent,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import quantize_cash
from tradingagents.strategies.orchestration.trading_calendar import (
    is_session,
    next_session,
    session_close,
    session_open,
)

from .connection import (
    LedgerConflictError,
    _canonical_json,
    _date,
    _decimal,
    _encode,
    _require_timezone_aware,
    _session_close_timestamp,
    _session_timestamp,
)


_SPLIT_FRACTION_MAX_DENOM = 10_000
_SPLIT_FRACTION_REL_TOL = Decimal("1e-12")


def _snap_split_fraction(ratio: Decimal) -> Fraction | None:
    """Snap float-derived repeating split ratios (e.g. yfinance 1/3) to exact rationals."""
    if not ratio.is_finite() or ratio <= 0:
        return None
    frac = Fraction(ratio).limit_denominator(_SPLIT_FRACTION_MAX_DENOM)
    if frac.numerator <= 0:
        return None
    approx = Decimal(frac.numerator) / Decimal(frac.denominator)
    if abs(approx - ratio) <= _SPLIT_FRACTION_REL_TOL * max(Decimal("1"), ratio):
        return frac
    return None


def scale_split_quantity(quantity: int, ratio: Decimal) -> tuple[int, Decimal]:
    """Return ``(whole_shares, fractional_remainder)`` for an integer share quantity."""
    frac = _snap_split_fraction(ratio)
    if frac is not None:
        whole, rem_num = divmod(quantity * frac.numerator, frac.denominator)
        rem = (
            Decimal("0")
            if rem_num == 0
            else Decimal(rem_num) / Decimal(frac.denominator)
        )
        return whole, rem
    scaled = Decimal(quantity) * ratio
    whole = int(scaled.to_integral_value(rounding=ROUND_FLOOR))
    return whole, scaled - Decimal(whole)


def scale_split_price(price: Decimal, ratio: Decimal) -> Decimal:
    """Scale a per-share price by ``1 / ratio``, honoring snapped repeating rationals."""
    frac = _snap_split_fraction(ratio)
    if frac is not None:
        return (price * Decimal(frac.denominator)) / Decimal(frac.numerator)
    return price / ratio


def parse_split_application_detail(detail: Any) -> dict[str, Any] | None:
    """Decode structured JSON detail stored on fractional split lot applications."""
    if detail is None:
        return None
    if not isinstance(detail, str):
        raise ValueError("split application detail must be a string")
    if not detail.startswith("{"):
        return None
    parsed = json.loads(detail)
    if not isinstance(parsed, dict) or parsed.get("kind") != "split":
        raise ValueError("invalid split application detail JSON object")
    return parsed


def parse_split_cil_realized_pnl(detail: str | None) -> Decimal:
    """Parse exact Decimal realized_pnl from a ``split_cash_in_lieu`` cash event."""
    if not isinstance(detail, str) or not detail.startswith("{"):
        raise ValueError("split_cash_in_lieu detail must be a JSON object")
    parsed = json.loads(detail)
    if not isinstance(parsed, dict) or "realized_pnl" not in parsed:
        raise ValueError("split_cash_in_lieu detail missing realized_pnl")
    try:
        value = Decimal(str(parsed["realized_pnl"]))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid split_cash_in_lieu realized_pnl: {exc}") from exc
    if not value.is_finite():
        raise ValueError("non-finite split_cash_in_lieu realized_pnl")
    return value


def _split_action_sort_key(action: CorporateAction) -> tuple[date, bool, str, str]:
    return (
        action.session,
        action.action_type != "split",
        action.ticker,
        action.action_id,
    )


def _later_same_day_split_ratio(
    action: CorporateAction, ordered_actions: list[CorporateAction], idx: int
) -> Decimal:
    """Product of split ratios applied after ``action`` on the same ticker/session."""
    factor = Decimal("1")
    for later in ordered_actions[idx + 1 :]:
        if (
            later.action_type == "split"
            and later.ticker == action.ticker
            and later.session == action.session
            and later.ratio is not None
            and later.ratio.is_finite()
            and later.ratio > 0
        ):
            factor *= later.ratio
    return factor


def _later_ratio_for_action(
    action: CorporateAction, unapplied_splits: list[CorporateAction]
) -> Decimal:
    """Lookup later same-day split ratio product for ``action`` in ``unapplied_splits``."""
    for idx, candidate in enumerate(unapplied_splits):
        if candidate.action_id == action.action_id:
            return _later_same_day_split_ratio(action, unapplied_splits, idx)
    return Decimal("1")


class CorporateActionsMixin:
    """Splits, dividend accruals/settlements, batch validation, and quarantines."""

    def quarantine_ticker(self, ticker: str, reason: str) -> None:
        with self.transaction():
            self._quarantine_ticker(
                ticker, reason, _session_timestamp(date(1970, 1, 1))
            )

    def reject_corporate_action_batch(
        self,
        session: date,
        actions: tuple[CorporateAction, ...],
        governed_tickers: tuple[str, ...],
        errors: tuple[str, ...],
        rejected_at: datetime,
        *,
        preserve_committed_session: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> str:
        """Reject one response, optionally preserving an interleaved commit."""
        if conn is not None and conn is not self._connection:
            previous_conn = self._connection
            self._connection = conn
            try:
                return self.reject_corporate_action_batch(
                    session,
                    actions,
                    governed_tickers,
                    errors,
                    rejected_at,
                    preserve_committed_session=preserve_committed_session,
                )
            finally:
                self._connection = previous_conn
        _require_timezone_aware(rejected_at, "rejected_at")
        if not errors:
            raise ValueError("corporate action batch rejection requires errors")
        reason = "invalid corporate action batch: " + "; ".join(sorted(set(errors)))
        governed = set(governed_tickers)
        held = {str(position["ticker"]) for position in self.open_positions()}
        affected = sorted(
            {
                action.ticker
                for action in actions
                if action.ticker in governed and action.ticker in held
            }
        )
        with self.transaction():
            if not preserve_committed_session and not self.session_invalid_reason(
                session
            ):
                self.invalidate_session_and_cancel_due(session, reason, rejected_at)
            for ticker in affected:
                self._quarantine_ticker(ticker, reason, rejected_at)
        return reason

    def _resolve_split_cil_price(
        self,
        action: CorporateAction,
        run_session: date,
        split_reference_prices: Mapping[str, Decimal] | None,
        later_ratio: Decimal = Decimal("1"),
    ) -> Decimal | None:
        """Return valid positive post-split reference price for cash-in-lieu settlement."""
        base: Decimal | None = None
        if (
            action.session == run_session
            and split_reference_prices is not None
            and action.ticker in split_reference_prices
        ):
            raw = split_reference_prices[action.ticker]
            if not isinstance(raw, Decimal):
                return None
            base = raw
        if base is None:
            row = self._connection.execute(
                "SELECT open FROM marks WHERE ticker = ? AND session = ? AND adjusted = 0",
                (action.ticker, _encode(action.session)),
            ).fetchone()
            if row is not None and row["open"] is not None:
                try:
                    base = _decimal(row["open"])
                except (InvalidOperation, ValueError):
                    return None
        if base is None or not base.is_finite() or base <= 0:
            return None
        price = base * later_ratio
        return price if price.is_finite() and price > 0 else None

    def corporate_action_batch_state_errors(
        self,
        session: date,
        actions: tuple[CorporateAction, ...],
        *,
        allow_prior: bool = False,
        split_reference_prices: Mapping[str, Decimal] | None = None,
    ) -> tuple[str, ...]:
        """Validate a complete action batch against live lot/intent state."""
        errors: list[str] = []
        unique_actions: list[CorporateAction] = []
        seen_actions: dict[str, CorporateAction] = {}
        for action in sorted(actions, key=_split_action_sort_key):
            existing_action = seen_actions.get(action.action_id)
            if existing_action is not None:
                if existing_action != action:
                    errors.append(
                        f"conflicting corporate action identity {action.action_id}"
                    )
                continue
            seen_actions[action.action_id] = action
            unique_actions.append(action)
        lot_entries: dict[str, list[tuple[str, str, int, date]]] = {}
        pending_exits: dict[str, list[dict[str, object]]] = {}
        for action in unique_actions:
            ticker = action.ticker
            if ticker in lot_entries:
                continue
            lot_entries[ticker] = [
                (
                    str(row["lot_id"]),
                    str(row["direction"]),
                    int(row["open_qty"]),
                    _date(row["opened_session"]),
                )
                for row in self._connection.execute(
                    """SELECT lot_id, direction, open_qty, opened_session FROM lots
                       WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                       ORDER BY lot_id""",
                    (self.cohort_id, ticker),
                )
            ]
            pending = self._pending_exit_rows_for_ticker(ticker)
            pending_exits[ticker] = [
                {
                    "intent_id": str(row["intent_id"]),
                    "side": str(row["side"]),
                    "requested_qty": int(row["requested_qty"]),
                    "eligible_session": _date(row["eligible_session"]),
                    "has_stop": row["stop_price"] is not None,
                    "allocations": [
                        (
                            str(alloc["lot_id"]),
                            int(alloc["quantity"]),
                            _date(alloc["opened_session"]),
                        )
                        for alloc in self._exit_intent_lot_rows(str(row["intent_id"]))
                    ],
                }
                for row in pending
            ]
        unapplied_splits = [
            act
            for act in unique_actions
            if act.action_type == "split" and not self._cohort_applied_action(act.action_id)
        ]
        for action in unique_actions:
            existing = self._connection.execute(
                "SELECT * FROM corporate_actions WHERE action_id = ?",
                (action.action_id,),
            ).fetchone()
            if existing is not None:
                if not self._same_corporate_action(
                    existing,
                    action,
                    ignore_observation_time=True,
                ):
                    errors.append(
                        f"conflicting corporate action identity {action.action_id}"
                    )
                if action.action_type != "split" or self._cohort_applied_action(
                    action.action_id
                ):
                    continue
            if action.session > session or (
                action.session != session and not allow_prior
            ):
                errors.append(f"corporate action session mismatch {action.action_id}")
                continue
            if action.action_type != "split":
                continue
            ratio = action.ratio
            if ratio is None or not ratio.is_finite() or ratio <= 0:
                errors.append(f"invalid split ratio {action.action_id}")
                continue
            prior_split = action.session < session
            matching_lots = [
                entry
                for entry in lot_entries[action.ticker]
                if entry[2] > 0 and (not prior_split or entry[3] < action.session)
            ]
            if prior_split and not matching_lots:
                continue
            needs_cil_price = False
            scaled_lot_entries: list[tuple[str, str, int, date]] = []
            for lot_id, direction, qty, opened in lot_entries[action.ticker]:
                if qty > 0 and (not prior_split or opened < action.session):
                    floored, rem = scale_split_quantity(qty, ratio)
                    if rem > 0:
                        needs_cil_price = True
                    scaled_lot_entries.append((lot_id, direction, floored, opened))
                else:
                    scaled_lot_entries.append((lot_id, direction, qty, opened))
            if needs_cil_price:
                later_ratio = _later_ratio_for_action(action, unapplied_splits)
                if (
                    self._resolve_split_cil_price(
                        action, session, split_reference_prices, later_ratio
                    )
                    is None
                ):
                    errors.append(
                        f"missing cash-in-lieu reference price for fractional split {action.action_id}"
                    )
                    continue
            mixed_stop_error = False
            scaled_exits: list[dict[str, object]] = []
            allocated_by_lot: dict[str, int] = {}
            unallocated_exits: list[dict[str, object]] = []
            for exit_entry in pending_exits[action.ticker]:
                allocs = exit_entry["allocations"]
                assert isinstance(allocs, list)
                if allocs:
                    has_pre = any(
                        not prior_split or opened < action.session
                        for _, _, opened in allocs
                    )
                    has_post = any(
                        prior_split and opened >= action.session
                        for _, _, opened in allocs
                    )
                    if not has_pre:
                        for lid, qty, _ in allocs:
                            allocated_by_lot[lid] = allocated_by_lot.get(lid, 0) + qty
                        scaled_exits.append(exit_entry)
                        continue
                    if has_post and exit_entry["has_stop"]:
                        mixed_stop_error = True
                        break
                    new_allocs: list[tuple[str, int, date]] = []
                    for lot_id, qty, opened in allocs:
                        if not prior_split or opened < action.session:
                            nq, _ = scale_split_quantity(qty, ratio)
                            if nq > 0:
                                new_allocs.append((lot_id, nq, opened))
                                allocated_by_lot[lot_id] = allocated_by_lot.get(lot_id, 0) + nq
                        else:
                            new_allocs.append((lot_id, qty, opened))
                            allocated_by_lot[lot_id] = allocated_by_lot.get(lot_id, 0) + qty
                    new_req = sum(qty for _, qty, _ in new_allocs)
                    if new_req > 0:
                        scaled_exits.append(
                            {**exit_entry, "requested_qty": new_req, "allocations": new_allocs}
                        )
                else:
                    unallocated_exits.append(exit_entry)
            if mixed_stop_error:
                errors.append(f"mixed pre/post-split stop intent {action.action_id}")
                continue
            free_pool: dict[str, int] = {"long": 0, "short": 0}
            for lot_id, direction, qty, opened in scaled_lot_entries:
                if prior_split and opened >= action.session:
                    continue
                free_pool[direction] += max(0, qty - allocated_by_lot.get(lot_id, 0))
            for exit_entry in unallocated_exits:
                elig = exit_entry["eligible_session"]
                assert isinstance(elig, date)
                if prior_split and elig > action.session:
                    scaled_exits.append(exit_entry)
                    continue
                target_dir = "long" if exit_entry["side"] == "sell" else "short"
                req_qty = int(exit_entry["requested_qty"])
                floored_req, _ = scale_split_quantity(req_qty, ratio)
                new_req = min(free_pool[target_dir], floored_req)
                free_pool[target_dir] -= new_req
                if new_req > 0:
                    scaled_exits.append({**exit_entry, "requested_qty": new_req})
            lot_entries[action.ticker] = scaled_lot_entries
            pending_exits[action.ticker] = scaled_exits
        return tuple(sorted(set(errors)))

    def corporate_action_batch_errors(
        self,
        session: date,
        actions: tuple[CorporateAction, ...],
        processed_at: datetime,
        *,
        allow_prior: bool = False,
        split_reference_prices: Mapping[str, Decimal] | None = None,
    ) -> tuple[str, ...]:
        """Validate structural and state-dependent action invariants without mutation."""
        errors: list[str] = list(
            self.corporate_action_batch_state_errors(
                session,
                actions,
                allow_prior=allow_prior,
                split_reference_prices=split_reference_prices,
            )
        )
        seen: dict[str, CorporateAction] = {}
        terms: dict[tuple[date, str, str], str] = {}
        for action in actions:
            key = (action.session, action.ticker, action.action_type)
            if (
                action.action_type == "cash_dividend"
                and key in terms
                and terms[key] != action.action_id
            ):
                errors.append(
                    f"ambiguous corporate action terms {action.ticker}/{action.action_type}"
                )
            terms[key] = action.action_id
            if action.action_id in seen and seen[action.action_id] != action:
                errors.append(f"conflicting corporate action {action.action_id}")
            seen[action.action_id] = action
            action_is_session = is_session(action.session)
            if not action_is_session:
                errors.append(f"non-session corporate action {action.action_id}")
            if action.session > session or (
                action.session != session and not allow_prior
            ):
                errors.append(f"corporate action session mismatch {action.action_id}")
            if not action.source.strip():
                errors.append(f"missing source corporate action {action.action_id}")
            if not action.verified:
                errors.append(f"unverified corporate action {action.action_id}")
            if (
                action.fetched_at.tzinfo is None
                or action.fetched_at.utcoffset() is None
            ):
                errors.append(f"naive corporate action {action.action_id}")
            elif action.fetched_at > processed_at:
                errors.append(f"future corporate action {action.action_id}")
            elif action_is_session and action.fetched_at < session_close(action.session):
                errors.append(f"pre-close corporate action {action.action_id}")
            if action.action_type == "split":
                if (
                    action.ratio is None
                    or not action.ratio.is_finite()
                    or action.ratio <= 0
                    or action.cash_per_share is not None
                ):
                    errors.append(f"invalid split {action.action_id}")
            elif action.action_type == "cash_dividend":
                if (
                    action.cash_per_share is None
                    or not action.cash_per_share.is_finite()
                    or action.cash_per_share < 0
                    or action.ratio is not None
                ):
                    errors.append(f"invalid dividend {action.action_id}")
            else:
                errors.append(f"unsupported corporate action {action.action_id}")
            if action.payment_observed_at is not None:
                observed = action.payment_observed_at
                if (
                    observed.tzinfo is None
                    or observed.utcoffset() is None
                    or observed > processed_at
                    or observed.astimezone(ZoneInfo("America/New_York")).date() > session
                    or not action.payment_source
                    or not action.payment_reference
                    or action.payment_date is None
                ):
                    errors.append(
                        f"invalid dividend payment observation {action.action_id}"
                    )
            if action.payment_date is not None and (
                action.action_type != "cash_dividend"
                or action.payment_date < action.session
            ):
                errors.append(f"invalid dividend payment date {action.action_id}")
        return tuple(sorted(set(errors)))

    def apply_corporate_actions(
        self,
        session: date,
        actions: list[CorporateAction],
        processed_at: datetime | None = None,
        *,
        allow_prior: bool = False,
        split_reference_prices: Mapping[str, Decimal] | None = None,
    ) -> list[LedgerEvent]:
        """Apply verified actions once per cohort, or durably quarantine invalid batches."""
        processed = processed_at or max(
            (action.fetched_at for action in actions),
            default=_session_close_timestamp(session),
        )
        _require_timezone_aware(processed, "processed_at")
        if any(
            action.fetched_at.tzinfo is not None
            and action.fetched_at.utcoffset() is not None
            and processed < action.fetched_at
            for action in actions
        ):
            raise ValueError("processed_at precedes corporate action observation")
        events: list[LedgerEvent] = []
        with self.transaction():
            batch = tuple(actions)
            errors = self.corporate_action_batch_errors(
                session,
                batch,
                processed,
                allow_prior=allow_prior,
                split_reference_prices=split_reference_prices,
            )
            if errors:
                reason = self.reject_corporate_action_batch(
                    session,
                    batch,
                    tuple(sorted({action.ticker for action in batch})),
                    errors,
                    processed,
                )
                return [
                    LedgerEvent(
                        stable_id("action_invalid", self.cohort_id, session, reason),
                        session,
                        "corporate_action_invalid",
                        Decimal("0"),
                        True,
                        reason,
                    )
                ]
            unique_actions = {
                action.action_id: action
                for action in sorted(actions, key=_split_action_sort_key)
            }
            ordered_unapplied_splits = [
                act
                for act in unique_actions.values()
                if act.action_type == "split" and not self._cohort_applied_action(act.action_id)
            ]
            for action in unique_actions.values():
                existing = self._connection.execute(
                    "SELECT * FROM corporate_actions WHERE action_id = ?",
                    (action.action_id,),
                ).fetchone()
                if existing is not None:
                    self._accept_dividend_payment_terms(action, session, processed)
                    if self._cohort_applied_action(action.action_id):
                        continue
                else:
                    self._connection.execute(
                        """INSERT INTO corporate_actions (
                               action_id, ticker, session, action_type, ratio,
                               cash_per_share, payment_date, payment_observed_at,
                               source, fetched_at, verified
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        self._corporate_action_values(action),
                    )
                    self._accept_dividend_payment_terms(action, session, processed)

                if action.action_type == "split":
                    later_ratio = _later_ratio_for_action(
                        action, ordered_unapplied_splits
                    )
                    events.extend(
                        self._apply_split(
                            action,
                            processed,
                            run_session=session,
                            split_reference_prices=split_reference_prices,
                            later_ratio=later_ratio,
                        )
                    )
                elif action.action_type == "cash_dividend":
                    events.extend(
                        self._apply_dividend(action, processed, run_session=session)
                    )
        return events

    def _cohort_applied_action(self, action_id: str) -> bool:
        """Whether this cohort has already applied ``action_id`` to its lots/intents."""
        lot_hit = self._connection.execute(
            """SELECT 1 FROM lot_action_applications a
               JOIN lots l ON l.lot_id = a.lot_id
               WHERE a.action_id = ? AND l.cohort_id = ? LIMIT 1""",
            (action_id, self.cohort_id),
        ).fetchone()
        if lot_hit is not None:
            return True
        intent_hit = self._connection.execute(
            """SELECT 1 FROM intent_action_adjustments a
               JOIN order_intents i ON i.intent_id = a.intent_id
               WHERE a.action_id = ? AND i.cohort_id = ? LIMIT 1""",
            (action_id, self.cohort_id),
        ).fetchone()
        if intent_hit is not None:
            return True
        div_hit = self._connection.execute(
            """SELECT 1 FROM dividend_receivables
               WHERE action_id = ? AND cohort_id = ? LIMIT 1""",
            (action_id, self.cohort_id),
        ).fetchone()
        return div_hit is not None

    def _corporate_action_values(self, action: CorporateAction) -> tuple[object, ...]:
        return (
            action.action_id,
            action.ticker,
            _encode(action.session),
            action.action_type,
            _encode(action.ratio) if action.ratio is not None else None,
            _encode(action.cash_per_share)
            if action.cash_per_share is not None
            else None,
            action.payment_date.isoformat() if action.payment_date else None,
            action.payment_observed_at.isoformat()
            if action.payment_observed_at is not None
            else None,
            action.source,
            _encode(action.fetched_at),
            _encode(action.verified),
        )

    def _same_corporate_action(
        self,
        row: sqlite3.Row,
        action: CorporateAction,
        *,
        ignore_observation_time: bool = True,
    ) -> bool:
        columns = (
            "action_id",
            "ticker",
            "session",
            "action_type",
            "ratio",
            "cash_per_share",
            "source",
            "fetched_at",
            "verified",
        )
        expected_values = (
            action.action_id,
            action.ticker,
            _encode(action.session),
            action.action_type,
            _encode(action.ratio) if action.ratio is not None else None,
            _encode(action.cash_per_share)
            if action.cash_per_share is not None
            else None,
            action.source,
            _encode(action.fetched_at),
            _encode(action.verified),
        )
        payment_date = row["payment_date"] if "payment_date" in row.keys() else None
        incoming = action.payment_date.isoformat() if action.payment_date else None
        terms_match = (
            payment_date == incoming
            or incoming is None
            or (
                payment_date is None
                and bool(
                    action.payment_source
                    and action.payment_reference
                    and action.payment_observed_at
                )
            )
        )
        return terms_match and all(
            (ignore_observation_time and column == "fetched_at")
            or row[column] == value
            for column, value in zip(columns, expected_values)
        )

    def _accept_dividend_payment_terms(
        self, action: CorporateAction, session: date, processed: datetime
    ) -> None:
        _ = (session, processed)
        if action.payment_date is None or action.payment_observed_at is None:
            return
        pay_iso = action.payment_date.isoformat()
        obs_iso = action.payment_observed_at.isoformat()
        self._connection.execute(
            """UPDATE corporate_actions
               SET payment_date = COALESCE(payment_date, ?),
                   payment_observed_at = COALESCE(payment_observed_at, ?)
               WHERE action_id = ?""",
            (pay_iso, obs_iso, action.action_id),
        )
        self._connection.execute(
            """UPDATE dividend_receivables
               SET payment_date = ?
               WHERE cohort_id = ? AND action_id = ?
                 AND payment_date IS NULL AND settled_session IS NULL""",
            (pay_iso, self.cohort_id, action.action_id),
        )

    def pending_dividend_actions(self) -> tuple[CorporateAction, ...]:
        """Unknown payable terms for retained entitlements, including closed lots."""
        rows = self._connection.execute(
            """SELECT DISTINCT a.* FROM corporate_actions a
               JOIN dividend_receivables r ON r.action_id = a.action_id
               WHERE r.cohort_id = ? AND r.payment_date IS NULL
                 AND r.settled_session IS NULL
               ORDER BY a.action_id""",
            (self.cohort_id,),
        ).fetchall()
        return tuple(
            CorporateAction(
                row["action_id"],
                row["ticker"],
                _date(row["session"]),
                row["action_type"],
                None,
                _decimal(row["cash_per_share"]),
                row["source"],
                datetime.fromisoformat(row["fetched_at"]),
                bool(row["verified"]),
            )
            for row in rows
        )

    @staticmethod
    def _scale_entry_floor_int(quantity: int, ratio: Decimal) -> int:
        whole, _ = scale_split_quantity(quantity, ratio)
        return whole

    def _exit_intent_lot_rows(self, intent_id: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            """SELECT eil.lot_id, eil.quantity, l.opened_session
               FROM exit_intent_lots eil
               JOIN lots l ON l.lot_id = eil.lot_id
               WHERE eil.intent_id = ?
               ORDER BY eil.lot_id""",
            (intent_id,),
        ).fetchall()

    def _apply_split(
        self,
        action: CorporateAction,
        processed_at: datetime,
        *,
        run_session: date | None = None,
        split_reference_prices: Mapping[str, Decimal] | None = None,
        later_ratio: Decimal = Decimal("1"),
    ) -> list[LedgerEvent]:
        assert action.ratio is not None
        effective_session = run_session if run_session is not None else action.session
        prior_split = run_session is not None and action.session < run_session
        pending_entries = [
            (row, intent_signals)
            for row in self._pending_entry_rows_for_ticker(action.ticker)
            for intent_signals in (self.signals_for_intent(str(row["intent_id"])),)
            if intent_signals
            and all(sig.reference_session < action.session for sig in intent_signals)
        ]
        if prior_split:
            lots = self._connection.execute(
                """SELECT * FROM lots WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                   AND opened_session < ?
                   ORDER BY opened_session, lot_id""",
                (self.cohort_id, action.ticker, _encode(action.session)),
            ).fetchall()
            if not lots and not pending_entries:
                return []
        else:
            lots = self._connection.execute(
                """SELECT * FROM lots WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                   ORDER BY opened_session, lot_id""",
                (self.cohort_id, action.ticker),
            ).fetchall()
        events: list[LedgerEvent] = []
        cil_price_cached: Decimal | None = None
        if not lots and not pending_entries:
            # Record a 0->0 tombstone if an earlier same-day split closed the cohort's lot(s),
            # so `_cohort_applied_action` marks this chained split applied against later entries.
            zeroed_same_day = self._connection.execute(
                """SELECT DISTINCT l.lot_id, l.original_qty
                   FROM lots l
                   JOIN lot_action_applications a ON a.lot_id = l.lot_id
                   JOIN corporate_actions ca ON ca.action_id = a.action_id
                   WHERE l.cohort_id = ? AND l.ticker = ? AND l.open_qty = 0
                     AND ca.action_type = 'split' AND ca.session = ?
                   ORDER BY l.lot_id""",
                (self.cohort_id, action.ticker, _encode(action.session)),
            ).fetchall()
            for zrow in zeroed_same_day:
                zlid = str(zrow["lot_id"])
                zorig = int(zrow["original_qty"])
                tomb_detail = _canonical_json(
                    {
                        "kind": "split",
                        "ratio": _encode(action.ratio),
                        "old_original_qty": zorig,
                        "new_original_qty": zorig,
                        "old_open_qty": 0,
                        "new_open_qty": 0,
                        "remainder": "0",
                    }
                )
                self._connection.execute(
                    "INSERT INTO lot_action_applications VALUES (?, ?, ?, ?, ?)",
                    (
                        stable_id("lot_action", action.action_id, zlid),
                        action.action_id,
                        zlid,
                        _encode(processed_at),
                        tomb_detail,
                    ),
                )
        snapped_frac = _snap_split_fraction(action.ratio)
        for lot in lots:
            lot_id = str(lot["lot_id"])
            direction = str(lot["direction"])
            original_qty = int(lot["original_qty"])
            open_qty = int(lot["open_qty"])
            old_entry = _decimal(lot["entry_price"])
            orig_whole, orig_rem = scale_split_quantity(original_qty, action.ratio)
            new_open, remainder = scale_split_quantity(open_qty, action.ratio)
            new_entry = scale_split_price(old_entry, action.ratio)
            old_margin = _decimal(lot["margin_reserved"])
            exact_orig = orig_rem == 0
            if remainder == 0 and exact_orig:
                new_orig = orig_whole
                new_margin = old_margin
                app_detail = f"split ratio {format(action.ratio, 'f')}"
            else:
                new_orig = max(1, new_open, orig_whole)
                detail_payload: dict[str, Any] = {
                    "kind": "split",
                    "ratio": _encode(action.ratio),
                    "old_original_qty": original_qty,
                    "new_original_qty": new_orig,
                    "old_open_qty": open_qty,
                    "new_open_qty": new_open,
                    "remainder": _encode(remainder),
                }
                if remainder > 0:
                    if cil_price_cached is None:
                        cil_price_cached = self._resolve_split_cil_price(
                            action,
                            effective_session,
                            split_reference_prices,
                            later_ratio,
                        )
                    if cil_price_cached is None:
                        raise ValueError(
                            f"missing cash-in-lieu reference price for fractional split {action.action_id}"
                        )
                    gross = quantize_cash(remainder * cil_price_cached)
                    cash_amount = gross if direction == "long" else -gross
                    basis = Decimal(open_qty) * old_entry - Decimal(new_open) * new_entry
                    cil_realized = (
                        gross - basis if direction == "long" else basis - gross
                    )
                    if new_open == 0:
                        new_margin = Decimal("0")
                    elif snapped_frac is not None:
                        new_margin = (
                            old_margin
                            * Decimal(new_open * snapped_frac.denominator)
                            / Decimal(open_qty * snapped_frac.numerator)
                        )
                    else:
                        new_margin = (
                            old_margin
                            * Decimal(new_open)
                            / (Decimal(open_qty) * action.ratio)
                        )
                    cash_event_id = stable_id(
                        "split_cil", self.cohort_id, action.action_id, lot_id
                    )
                    cash_detail = _canonical_json(
                        {
                            "action_id": action.action_id,
                            "lot_id": lot_id,
                            "ticker": action.ticker,
                            "direction": direction,
                            "ratio": _encode(action.ratio),
                            "fractional_qty": _encode(remainder),
                            "cil_price": _encode(cil_price_cached),
                            "entry_price": _encode(new_entry),
                            "realized_pnl": _encode(cil_realized),
                        }
                    )
                    self._insert_named_cash_event(
                        cash_event_id,
                        effective_session,
                        "split_cash_in_lieu",
                        cash_amount,
                        processed_at,
                        cash_detail,
                    )
                    detail_payload.update(
                        {
                            "cil_price": _encode(cil_price_cached),
                            "cash_amount": _encode(cash_amount),
                            "realized_pnl": _encode(cil_realized),
                        }
                    )
                    events.append(
                        LedgerEvent(
                            cash_event_id,
                            effective_session,
                            "split_cash_in_lieu",
                            cash_amount,
                            False,
                            f"cash-in-lieu for split {action.action_id} lot {lot_id}",
                        )
                    )
                else:
                    new_margin = old_margin
                app_detail = _canonical_json(detail_payload)
            self._connection.execute(
                """UPDATE lots SET original_qty = ?, open_qty = ?, entry_price = ?,
                   margin_reserved = ? WHERE lot_id = ?""",
                (
                    new_orig,
                    new_open,
                    _encode(new_entry),
                    _encode(new_margin),
                    lot_id,
                ),
            )
            self._connection.execute(
                "INSERT INTO lot_action_applications VALUES (?, ?, ?, ?, ?)",
                (
                    stable_id("lot_action", action.action_id, lot_id),
                    action.action_id,
                    lot_id,
                    _encode(processed_at),
                    app_detail,
                ),
            )
        exit_rows = self._pending_exit_rows_for_ticker(action.ticker)
        unallocated_rows: list[sqlite3.Row] = []
        for row in exit_rows:
            intent_id = str(row["intent_id"])
            allocs = self._exit_intent_lot_rows(intent_id)
            if not allocs:
                unallocated_rows.append(row)
                continue
            old_qty = int(row["requested_qty"])
            old_stop = (
                _decimal(row["stop_price"]) if row["stop_price"] is not None else None
            )
            pre_allocs = [
                alloc
                for alloc in allocs
                if not prior_split or _date(alloc["opened_session"]) < action.session
            ]
            post_allocs = [
                alloc
                for alloc in allocs
                if prior_split and _date(alloc["opened_session"]) >= action.session
            ]
            if not pre_allocs:
                continue
            if post_allocs and old_stop is not None:
                raise ValueError(
                    f"mixed pre/post-split stop intent {action.action_id}"
                )
            if "meta_json" in row.keys():
                meta = self.intent_meta(intent_id)
                if "pre_split_exit_lots" not in meta:
                    meta["pre_split_exit_lots"] = [
                        [str(alloc["lot_id"]), int(alloc["quantity"])]
                        for alloc in allocs
                    ]
                    self._connection.execute(
                        "UPDATE order_intents SET meta_json = ? WHERE intent_id = ?",
                        (_canonical_json(meta), intent_id),
                    )
            scaled_pre_total = 0
            any_pre_lot_still_open = False
            for alloc in pre_allocs:
                lid = str(alloc["lot_id"])
                new_alloc_qty, _ = scale_split_quantity(
                    int(alloc["quantity"]), action.ratio
                )
                scaled_pre_total += new_alloc_qty
                if new_alloc_qty > 0:
                    self._connection.execute(
                        """UPDATE exit_intent_lots
                           SET quantity = ?
                           WHERE intent_id = ? AND lot_id = ?""",
                        (new_alloc_qty, intent_id, lid),
                    )
                else:
                    self._connection.execute(
                        "DELETE FROM exit_intent_lots WHERE intent_id = ? AND lot_id = ?",
                        (intent_id, lid),
                    )
                    lrow = self._connection.execute(
                        "SELECT open_qty FROM lots WHERE lot_id = ?", (lid,)
                    ).fetchone()
                    if lrow is not None and int(lrow["open_qty"]) > 0:
                        any_pre_lot_still_open = True
            new_qty = scaled_pre_total + sum(
                int(alloc["quantity"]) for alloc in post_allocs
            )
            new_stop = (
                None
                if post_allocs
                else (
                    scale_split_price(old_stop, action.ratio)
                    if old_stop is not None
                    else None
                )
            )
            if new_qty <= 0:
                self._connection.execute(
                    "UPDATE order_intents SET stop_price = ? WHERE intent_id = ?",
                    (_encode(new_stop) if new_stop is not None else None, intent_id),
                )
                cancel_prefix = (
                    "split_exit_allocation_below_one_share"
                    if any_pre_lot_still_open
                    else "split_cash_in_lieu_closed_lot"
                )
                self.cancel_intent(
                    intent_id,
                    processed_at,
                    f"{cancel_prefix}: {action.action_id}",
                )
            else:
                self._connection.execute(
                    "UPDATE order_intents SET requested_qty = ?, stop_price = ? WHERE intent_id = ?",
                    (
                        new_qty,
                        _encode(new_stop) if new_stop is not None else None,
                        intent_id,
                    ),
                )
            self._connection.execute(
                "INSERT INTO intent_action_adjustments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    stable_id("intent_action", action.action_id, intent_id),
                    action.action_id,
                    intent_id,
                    self._next_adjustment_sequence(intent_id),
                    old_qty,
                    new_qty,
                    _encode(old_stop) if old_stop is not None else None,
                    _encode(new_stop) if new_stop is not None else None,
                    _encode(processed_at),
                ),
            )
        if unallocated_rows:
            allocated_open = {
                str(r["lot_id"]): int(r["allocated"])
                for r in self._connection.execute(
                    """SELECT eil.lot_id, COALESCE(SUM(eil.quantity), 0) AS allocated
                       FROM exit_intent_lots eil
                       JOIN order_intents i ON i.intent_id = eil.intent_id
                       JOIN lots l ON l.lot_id = eil.lot_id
                       WHERE l.cohort_id = ? AND l.ticker = ? AND i.status = 'pending'
                       GROUP BY eil.lot_id""",
                    (self.cohort_id, action.ticker),
                ).fetchall()
            }
            lot_query = (
                """SELECT lot_id, direction, open_qty FROM lots
                   WHERE cohort_id = ? AND ticker = ? AND open_qty > 0 AND opened_session < ?"""
                if prior_split
                else """SELECT lot_id, direction, open_qty FROM lots
                        WHERE cohort_id = ? AND ticker = ? AND open_qty > 0"""
            )
            lot_params = (
                (self.cohort_id, action.ticker, _encode(action.session))
                if prior_split
                else (self.cohort_id, action.ticker)
            )
            free_pool: dict[str, int] = {"long": 0, "short": 0}
            for lrow in self._connection.execute(lot_query, lot_params).fetchall():
                free_pool[str(lrow["direction"])] += max(
                    0, int(lrow["open_qty"]) - allocated_open.get(str(lrow["lot_id"]), 0)
                )
            for row in unallocated_rows:
                if prior_split and _date(row["eligible_session"]) > action.session:
                    continue
                intent_id = str(row["intent_id"])
                old_qty = int(row["requested_qty"])
                old_stop = (
                    _decimal(row["stop_price"]) if row["stop_price"] is not None else None
                )
                target_dir = "long" if str(row["side"]) == "sell" else "short"
                floored_qty, _ = scale_split_quantity(old_qty, action.ratio)
                new_qty = min(free_pool[target_dir], floored_qty)
                free_pool[target_dir] -= new_qty
                new_stop = (
                    scale_split_price(old_stop, action.ratio)
                    if old_stop is not None
                    else None
                )
                if new_qty <= 0:
                    self._connection.execute(
                        "UPDATE order_intents SET stop_price = ? WHERE intent_id = ?",
                        (_encode(new_stop) if new_stop is not None else None, intent_id),
                    )
                    cancel_prefix = (
                        "split_exit_allocation_below_one_share"
                        if floored_qty == 0 and free_pool[target_dir] > 0
                        else "split_cash_in_lieu_closed_lot"
                    )
                    self.cancel_intent(
                        intent_id,
                        processed_at,
                        f"{cancel_prefix}: {action.action_id}",
                    )
                else:
                    self._connection.execute(
                        "UPDATE order_intents SET requested_qty = ?, stop_price = ? WHERE intent_id = ?",
                        (
                            new_qty,
                            _encode(new_stop) if new_stop is not None else None,
                            intent_id,
                        ),
                    )
                self._connection.execute(
                    "INSERT INTO intent_action_adjustments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        stable_id("intent_action", action.action_id, intent_id),
                        action.action_id,
                        intent_id,
                        self._next_adjustment_sequence(intent_id),
                        old_qty,
                        new_qty,
                        _encode(old_stop) if old_stop is not None else None,
                        _encode(new_stop) if new_stop is not None else None,
                        _encode(processed_at),
                    ),
                )
        for row, intent_signals in pending_entries:
            intent_id = str(row["intent_id"])
            old_qty = int(row["requested_qty"])
            new_qty = self._scale_entry_floor_int(old_qty, action.ratio)
            meta = self.intent_meta(intent_id)
            raw_prev_ratio = meta.get("split_adjustment_ratio")
            prev_ratio = (
                _decimal(str(raw_prev_ratio))
                if raw_prev_ratio is not None
                else Decimal("1")
            )
            if not prev_ratio.is_finite() or prev_ratio <= 0:
                raise ValueError(
                    f"invalid split_adjustment_ratio on intent {intent_id}"
                )
            new_ratio = (prev_ratio * action.ratio).normalize()
            meta["split_adjustment_ratio"] = _encode(new_ratio)
            ref_closes = {sig.reference_close for sig in intent_signals}
            if None in ref_closes:
                raise LedgerConflictError(
                    f"pending intent {intent_id} has null reference_close"
                )
            if len(ref_closes) == 1:
                base_ref_close = next(iter(ref_closes))
                if (
                    base_ref_close is None
                    or not base_ref_close.is_finite()
                    or base_ref_close <= 0
                ):
                    raise LedgerConflictError(
                        f"pending intent {intent_id} has invalid reference_close"
                    )
                meta["signal_ref_close"] = _encode(
                    (base_ref_close / new_ratio).normalize()
                )
            has_meta_col = "meta_json" in row.keys()
            if new_qty <= 0:
                if has_meta_col:
                    self._connection.execute(
                        "UPDATE order_intents SET meta_json = ? WHERE intent_id = ?",
                        (_canonical_json(meta), intent_id),
                    )
                self.reject_intent(
                    intent_id,
                    processed_at,
                    f"reverse_split_below_one_share: {old_qty} * {format(action.ratio, 'f')} < 1",
                )
            elif has_meta_col:
                self._connection.execute(
                    "UPDATE order_intents SET requested_qty = ?, meta_json = ? WHERE intent_id = ?",
                    (new_qty, _canonical_json(meta), intent_id),
                )
            else:
                self._connection.execute(
                    "UPDATE order_intents SET requested_qty = ? WHERE intent_id = ?",
                    (new_qty, intent_id),
                )
            self._connection.execute(
                "INSERT INTO intent_action_adjustments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    stable_id("intent_action", action.action_id, intent_id),
                    action.action_id,
                    intent_id,
                    self._next_adjustment_sequence(intent_id),
                    old_qty,
                    new_qty,
                    None,
                    None,
                    _encode(processed_at),
                ),
            )
        events.insert(
            0,
            LedgerEvent(
                stable_id("split", self.cohort_id, action.action_id),
                action.session,
                "split",
                Decimal("0"),
                False,
                f"applied split {action.action_id}",
            ),
        )
        return events

    def _apply_dividend(
        self,
        action: CorporateAction,
        processed_at: datetime,
        *,
        run_session: date | None = None,
    ) -> list[LedgerEvent]:
        _ = processed_at
        assert action.cash_per_share is not None
        if run_session is not None and action.session < run_session:
            lots = self._connection.execute(
                """SELECT * FROM lots WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                   AND opened_session < ?
                   ORDER BY direction, opened_session, lot_id""",
                (self.cohort_id, action.ticker, _encode(action.session)),
            ).fetchall()
        else:
            lots = self._connection.execute(
                """SELECT * FROM lots WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                   ORDER BY direction, opened_session, lot_id""",
                (self.cohort_id, action.ticker),
            ).fetchall()
        if not lots:
            return []
        pay_iso = action.payment_date.isoformat() if action.payment_date else None
        events: list[LedgerEvent] = []
        for lot in lots:
            gross = quantize_cash(Decimal(lot["open_qty"]) * action.cash_per_share)
            amount = gross if lot["direction"] == "long" else -gross
            receivable_id = stable_id("dividend", action.action_id, lot["lot_id"])
            self._connection.execute(
                """INSERT INTO dividend_receivables (
                       receivable_id, cohort_id, action_id, lot_id, session,
                       direction, amount, payment_date, settled_session
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (
                    receivable_id,
                    self.cohort_id,
                    action.action_id,
                    lot["lot_id"],
                    _encode(action.session),
                    lot["direction"],
                    _encode(amount),
                    pay_iso,
                ),
            )
            events.append(
                LedgerEvent(
                    receivable_id,
                    action.session,
                    "dividend",
                    amount,
                    False,
                    lot["direction"],
                )
            )
        return events

    def _dividend_receivable_rows(
        self, settled_session: date | None = None
    ) -> list[sqlite3.Row]:
        return self._connection.execute(
            """SELECT * FROM dividend_receivables
               WHERE cohort_id = ?
                 AND (settled_session IS NULL OR settled_session = ?)
               ORDER BY receivable_id""",
            (self.cohort_id, settled_session.isoformat() if settled_session else None),
        ).fetchall()

    def dividend_receivable(self) -> Decimal:
        """Signed entitlement: receivable for longs, payable for shorts."""
        return sum(
            (_decimal(row["amount"]) for row in self._dividend_receivable_rows()),
            Decimal(0),
        )

    def dividend_payable_reserve(self) -> Decimal:
        return sum(
            (
                min(_decimal(row["amount"]), Decimal(0))
                for row in self._dividend_receivable_rows()
            ),
            Decimal(0),
        )

    def settle_dividends(self, session: date, processed_at: datetime) -> None:
        """Transfer only verified payable entitlements into cash, once."""
        with self.transaction():
            for row in self._connection.execute(
                """SELECT r.*, a.payment_observed_at AS observed_at
                   FROM dividend_receivables r
                   JOIN corporate_actions a ON a.action_id = r.action_id
                   WHERE r.cohort_id = ? AND r.settled_session IS NULL
                     AND r.payment_date <= ?
                   ORDER BY r.receivable_id""",
                (self.cohort_id, session.isoformat()),
            ).fetchall():
                if row["observed_at"] and datetime.fromisoformat(
                    row["observed_at"]
                ) >= session_open(session):
                    continue
                amount = _decimal(row["amount"])
                self._insert_named_cash_event(
                    stable_id("dividend_payment", self.cohort_id, row["receivable_id"]),
                    session,
                    "dividend",
                    amount,
                    processed_at,
                    f"payment of {row['receivable_id']}",
                )
                self._connection.execute(
                    "UPDATE dividend_receivables SET settled_session = ? WHERE receivable_id = ?",
                    (session.isoformat(), row["receivable_id"]),
                )

    def inventory_action_requirements(
        self, session: date
    ) -> dict[date, tuple[str, ...]]:
        """Missing XNYS action dates for carried lots; never invent missed fills."""
        row = self._connection.execute(
            "SELECT MAX(session) FROM account_snapshots WHERE cohort_id = ? AND valid = 1 AND session < ?",
            (self.cohort_id, session.isoformat()),
        ).fetchone()
        boundary = _date(row[0]) if row[0] else None
        needed: dict[date, set[str]] = {}
        for lot in self._open_lots():
            acquired = _date(lot["opened_session"])
            day = next_session(max(acquired, boundary) if boundary else acquired)
            while day < session:
                needed.setdefault(day, set()).add(str(lot["ticker"]))
                day = next_session(day)
        return {day: tuple(sorted(tickers)) for day, tickers in sorted(needed.items())}

    def _matches_split_adjusted_intent(
        self, supplied: OrderIntent, stored: OrderIntent
    ) -> bool:
        if (
            supplied.intent_id,
            supplied.signal_ids,
            supplied.cohort_id,
            supplied.side,
            supplied.created_at,
            supplied.eligible_session,
            supplied.price_rule,
            supplied.external_order_id,
        ) != (
            stored.intent_id,
            stored.signal_ids,
            stored.cohort_id,
            stored.side,
            stored.created_at,
            stored.eligible_session,
            stored.price_rule,
            stored.external_order_id,
        ):
            return False
        rows = self._connection.execute(
            """SELECT * FROM intent_action_adjustments WHERE intent_id = ?
               ORDER BY adjustment_sequence""",
            (stored.intent_id,),
        ).fetchall()
        if not rows:
            return False
        quantity = supplied.requested_qty
        stop = supplied.stop_price
        for row in rows:
            if quantity != int(row["original_qty"]):
                return False
            old_stop = (
                _decimal(row["original_stop_price"])
                if row["original_stop_price"] is not None
                else None
            )
            if stop != old_stop:
                return False
            quantity = int(row["adjusted_qty"])
            stop = (
                _decimal(row["adjusted_stop_price"])
                if row["adjusted_stop_price"] is not None
                else None
            )
        return (
            quantity == stored.requested_qty
            or (quantity == 0 and stored.status in ("rejected", "cancelled"))
        ) and stop == stored.stop_price

    def _matches_split_adjusted_exit_lots(
        self, intent_id: str, lot_quantities: tuple[tuple[str, int], ...]
    ) -> bool:
        stored_rows = self._connection.execute(
            """SELECT lot_id, quantity FROM exit_intent_lots
               WHERE intent_id = ? ORDER BY lot_id""",
            (intent_id,),
        ).fetchall()
        adjustments = self._connection.execute(
            """SELECT a.action_id, a.adjusted_qty, ca.ratio
               FROM intent_action_adjustments a
               JOIN corporate_actions ca ON ca.action_id = a.action_id
               WHERE a.intent_id = ?
               ORDER BY a.adjustment_sequence""",
            (intent_id,),
        ).fetchall()
        if not adjustments:
            return False
        final_adjusted_qty = int(adjustments[-1]["adjusted_qty"])
        stored_map = {str(row["lot_id"]): int(row["quantity"]) for row in stored_rows}
        supplied_map = {lot_id: quantity for lot_id, quantity in lot_quantities}
        if not set(stored_map).issubset(set(supplied_map)):
            return False
        if sum(stored_map.values()) != final_adjusted_qty:
            return False
        if not stored_rows:
            intent_row = self._connection.execute(
                "SELECT status FROM order_intents WHERE intent_id = ?",
                (intent_id,),
            ).fetchone()
            if intent_row is None or str(intent_row["status"]) != "cancelled" or final_adjusted_qty != 0:
                return False
        if any(quantity <= 0 for quantity in supplied_map.values()):
            return False
        meta = self.intent_meta(intent_id)
        recorded_pre = meta.get("pre_split_exit_lots")
        if recorded_pre is not None:
            if not isinstance(recorded_pre, list):
                return False
            expected_pre: dict[str, int] = {}
            for pair in recorded_pre:
                if (
                    not isinstance(pair, list)
                    or len(pair) != 2
                    or not isinstance(pair[0], str)
                    or not isinstance(pair[1], int)
                    or isinstance(pair[1], bool)
                ):
                    return False
                expected_pre[pair[0]] = pair[1]
            if supplied_map != expected_pre:
                return False
        elif not stored_rows:
            # Unallocated cancelled exit had no exit_intent_lots originally; reject ownership replay.
            return False
        action_ids = [str(row["action_id"]) for row in adjustments]
        placeholders = ", ".join("?" for _ in action_ids)
        applied_lot_actions = {
            (str(row["action_id"]), str(row["lot_id"]))
            for row in self._connection.execute(
                f"""SELECT a.action_id, a.lot_id
                    FROM lot_action_applications a
                    JOIN lots l ON l.lot_id = a.lot_id
                    WHERE a.action_id IN ({placeholders}) AND l.cohort_id = ?""",
                (*action_ids, self.cohort_id),
            ).fetchall()
        }
        for lot_id, supplied_qty in supplied_map.items():
            qty = supplied_qty
            for adj in adjustments:
                action_id = str(adj["action_id"])
                if (action_id, lot_id) in applied_lot_actions and adj["ratio"] is not None:
                    qty, _ = scale_split_quantity(qty, _decimal(adj["ratio"]))
            if qty != stored_map.get(lot_id, 0):
                return False
        return True

    def _next_adjustment_sequence(self, intent_id: str) -> int:
        row = self._connection.execute(
            """SELECT COALESCE(MAX(adjustment_sequence), 0) AS latest
               FROM intent_action_adjustments WHERE intent_id = ?""",
            (intent_id,),
        ).fetchone()
        return int(row["latest"]) + 1

    def _pending_exit_rows_for_ticker(self, ticker: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            """SELECT DISTINCT i.* FROM order_intents i
               JOIN intent_signals isg ON isg.intent_id = i.intent_id
               JOIN signals s ON s.signal_id = isg.signal_id
               WHERE i.cohort_id = ? AND i.status = 'pending'
                 AND i.side IN ('sell', 'cover') AND s.ticker = ?
                 AND NOT EXISTS (
                    SELECT 1 FROM intent_signals other_isg
                    JOIN signals other_s ON other_s.signal_id = other_isg.signal_id
                    WHERE other_isg.intent_id = i.intent_id AND other_s.ticker != ?
                 ) ORDER BY i.intent_id""",
            (self.cohort_id, ticker, ticker),
        ).fetchall()

    def _pending_entry_rows_for_ticker(self, ticker: str) -> list[sqlite3.Row]:
        return self._connection.execute(
            """SELECT DISTINCT i.* FROM order_intents i
               JOIN intent_signals isg ON isg.intent_id = i.intent_id
               JOIN signals s ON s.signal_id = isg.signal_id
               WHERE i.cohort_id = ? AND i.status = 'pending'
                 AND i.side IN ('buy', 'short') AND s.ticker = ?
                 AND NOT EXISTS (
                    SELECT 1 FROM intent_signals other_isg
                    JOIN signals other_s ON other_s.signal_id = other_isg.signal_id
                    WHERE other_isg.intent_id = i.intent_id AND other_s.ticker != ?
                 ) ORDER BY i.intent_id""",
            (self.cohort_id, ticker, ticker),
        ).fetchall()

    def _quarantine_ticker(
        self, ticker: str, reason: str, quarantined_at: datetime
    ) -> None:
        self._connection.execute(
            "INSERT OR IGNORE INTO ticker_quarantines VALUES (?, ?, ?, ?, ?)",
            (
                stable_id("ticker_quarantine", self.cohort_id, ticker, reason),
                self.cohort_id,
                ticker,
                reason,
                _encode(quarantined_at),
            ),
        )
