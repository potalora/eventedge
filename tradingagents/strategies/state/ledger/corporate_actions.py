"""Corporate actions (splits, cash dividends, payment terms, quarantines)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_FLOOR
import sqlite3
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
    _canonical_json,
    _date,
    _decimal,
    _encode,
    _require_timezone_aware,
    _session_close_timestamp,
    _session_timestamp,
)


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

    def corporate_action_batch_state_errors(
        self,
        session: date,
        actions: tuple[CorporateAction, ...],
        *,
        allow_prior: bool = False,
    ) -> tuple[str, ...]:
        """Validate a complete action batch against live lot/intent state."""
        errors: list[str] = []
        unique_actions: list[CorporateAction] = []
        seen_actions: dict[str, CorporateAction] = {}
        for action in sorted(
            actions,
            key=lambda item: (
                item.session,
                item.action_type != "split",
                item.ticker,
                item.action_id,
            ),
        ):
            existing_action = seen_actions.get(action.action_id)
            if existing_action is not None:
                if existing_action != action:
                    errors.append(
                        f"conflicting corporate action identity {action.action_id}"
                    )
                continue
            seen_actions[action.action_id] = action
            unique_actions.append(action)
        lot_entries: dict[str, list[tuple[Decimal, Decimal, date]]] = {}
        pending_exits: dict[str, list[dict[str, object]]] = {}
        for action in unique_actions:
            ticker = action.ticker
            if ticker in lot_entries:
                continue
            lot_entries[ticker] = [
                (
                    Decimal(int(row["original_qty"])),
                    Decimal(int(row["open_qty"])),
                    _date(row["opened_session"]),
                )
                for row in self._connection.execute(
                    """SELECT original_qty, open_qty, opened_session FROM lots
                       WHERE cohort_id = ? AND ticker = ? AND open_qty > 0
                       ORDER BY lot_id""",
                    (self.cohort_id, ticker),
                )
            ]
            pending = self._pending_exit_rows_for_ticker(ticker)
            pending_exits[ticker] = [
                {
                    "intent_id": str(row["intent_id"]),
                    "requested_qty": Decimal(int(row["requested_qty"])),
                    "eligible_session": _date(row["eligible_session"]),
                    "has_stop": row["stop_price"] is not None,
                    "allocations": [
                        (
                            str(alloc["lot_id"]),
                            Decimal(int(alloc["quantity"])),
                            _date(alloc["opened_session"]),
                        )
                        for alloc in self._exit_intent_lot_rows(str(row["intent_id"]))
                    ],
                }
                for row in pending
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
                if not prior_split or entry[2] < action.session
            ]
            if prior_split and not matching_lots:
                continue
            scaled_lot_entries = [
                (orig * ratio, qty * ratio, opened)
                if (not prior_split or opened < action.session)
                else (orig, qty, opened)
                for orig, qty, opened in lot_entries[action.ticker]
            ]
            scaled_exits: list[dict[str, object]] = []
            quantities_to_check: list[Decimal] = [
                val
                for orig, qty, _ in scaled_lot_entries
                for val in (orig, qty)
            ]
            mixed_stop_error = False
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
                        scaled_exits.append(exit_entry)
                        continue
                    if has_post and exit_entry["has_stop"]:
                        mixed_stop_error = True
                        break
                    new_allocs = [
                        (
                            lot_id,
                            qty * ratio
                            if (not prior_split or opened < action.session)
                            else qty,
                            opened,
                        )
                        for lot_id, qty, opened in allocs
                    ]
                    if has_post:
                        new_requested = sum(
                            (qty for _, qty, _ in new_allocs), Decimal(0)
                        )
                    else:
                        req_qty = exit_entry["requested_qty"]
                        assert isinstance(req_qty, Decimal)
                        new_requested = req_qty * ratio
                    quantities_to_check.append(new_requested)
                    quantities_to_check.extend(qty for _, qty, _ in new_allocs)
                    scaled_exits.append(
                        {
                            **exit_entry,
                            "requested_qty": new_requested,
                            "allocations": new_allocs,
                        }
                    )
                else:
                    elig = exit_entry["eligible_session"]
                    assert isinstance(elig, date)
                    if prior_split and elig > action.session:
                        scaled_exits.append(exit_entry)
                        continue
                    req_qty = exit_entry["requested_qty"]
                    assert isinstance(req_qty, Decimal)
                    new_requested = req_qty * ratio
                    quantities_to_check.append(new_requested)
                    scaled_exits.append(
                        {**exit_entry, "requested_qty": new_requested}
                    )
            if mixed_stop_error:
                errors.append(f"mixed pre/post-split stop intent {action.action_id}")
                continue
            if any(
                quantity != quantity.to_integral_value()
                for quantity in quantities_to_check
            ):
                errors.append(
                    f"split produces fractional share quantity {action.action_id}"
                )
                continue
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
    ) -> tuple[str, ...]:
        """Validate structural and state-dependent action invariants without mutation."""
        errors: list[str] = list(
            self.corporate_action_batch_state_errors(
                session, actions, allow_prior=allow_prior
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
                session, batch, processed, allow_prior=allow_prior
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
                for action in sorted(
                    actions,
                    key=lambda item: (
                        item.session,
                        item.action_type != "split",
                        item.ticker,
                        item.action_id,
                    ),
                )
            }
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
                    events.extend(
                        self._apply_split(action, processed, run_session=session)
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
    def _scale_exact_int(quantity: int, ratio: Decimal) -> int:
        scaled = Decimal(quantity) * ratio
        if scaled != scaled.to_integral_value():
            raise ValueError(
                f"split produces fractional share quantity: {quantity} * {ratio}"
            )
        return int(scaled)

    @staticmethod
    def _scale_entry_floor_int(quantity: int, ratio: Decimal) -> int:
        scaled = Decimal(quantity) * ratio
        return int(scaled.to_integral_value(rounding=ROUND_FLOOR))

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
    ) -> list[LedgerEvent]:
        assert action.ratio is not None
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
        for lot in lots:
            original_qty = int(lot["original_qty"])
            open_qty = int(lot["open_qty"])
            self._connection.execute(
                """UPDATE lots SET original_qty = ?, open_qty = ?, entry_price = ?,
                   margin_reserved = ? WHERE lot_id = ?""",
                (
                    self._scale_exact_int(original_qty, action.ratio),
                    self._scale_exact_int(open_qty, action.ratio),
                    _encode(_decimal(lot["entry_price"]) / action.ratio),
                    _encode(_decimal(lot["margin_reserved"])),
                    lot["lot_id"],
                ),
            )
            self._connection.execute(
                "INSERT INTO lot_action_applications VALUES (?, ?, ?, ?, ?)",
                (
                    stable_id("lot_action", action.action_id, lot["lot_id"]),
                    action.action_id,
                    lot["lot_id"],
                    _encode(processed_at),
                    f"split ratio {format(action.ratio, 'f')}",
                ),
            )
        for row in self._pending_exit_rows_for_ticker(action.ticker):
            intent_id = str(row["intent_id"])
            old_qty = int(row["requested_qty"])
            old_stop = (
                _decimal(row["stop_price"]) if row["stop_price"] is not None else None
            )
            allocs = self._exit_intent_lot_rows(intent_id)
            if allocs:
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
                scaled_pre_total = 0
                for alloc in pre_allocs:
                    new_alloc_qty = self._scale_exact_int(
                        int(alloc["quantity"]), action.ratio
                    )
                    scaled_pre_total += new_alloc_qty
                    self._connection.execute(
                        """UPDATE exit_intent_lots
                           SET quantity = ?
                           WHERE intent_id = ? AND lot_id = ?""",
                        (new_alloc_qty, intent_id, alloc["lot_id"]),
                    )
                if post_allocs:
                    new_qty = scaled_pre_total + sum(
                        int(alloc["quantity"]) for alloc in post_allocs
                    )
                    new_stop = None
                else:
                    new_qty = self._scale_exact_int(old_qty, action.ratio)
                    new_stop = old_stop / action.ratio if old_stop is not None else None
            else:
                if prior_split and _date(row["eligible_session"]) > action.session:
                    continue
                new_qty = self._scale_exact_int(old_qty, action.ratio)
                new_stop = old_stop / action.ratio if old_stop is not None else None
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
            if len(ref_closes) == 1:
                base_ref_close = next(iter(ref_closes))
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
        return [
            LedgerEvent(
                stable_id("split", self.cohort_id, action.action_id),
                action.session,
                "split",
                Decimal("0"),
                False,
                f"applied split {action.action_id}",
            )
        ]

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
            or (quantity == 0 and stored.status == "rejected")
        ) and stop == stored.stop_price

    def _matches_split_adjusted_exit_lots(
        self, intent_id: str, lot_quantities: tuple[tuple[str, int], ...]
    ) -> bool:
        stored_rows = self._connection.execute(
            """SELECT lot_id, quantity FROM exit_intent_lots
               WHERE intent_id = ? ORDER BY lot_id""",
            (intent_id,),
        ).fetchall()
        if not stored_rows:
            return False
        stored_map = {str(row["lot_id"]): int(row["quantity"]) for row in stored_rows}
        supplied_map = {lot_id: quantity for lot_id, quantity in lot_quantities}
        if set(supplied_map) != set(stored_map):
            return False
        if any(quantity <= 0 for quantity in supplied_map.values()):
            return False
        adjustments = self._connection.execute(
            """SELECT a.action_id, ca.ratio
               FROM intent_action_adjustments a
               JOIN corporate_actions ca ON ca.action_id = a.action_id
               WHERE a.intent_id = ?
               ORDER BY a.adjustment_sequence""",
            (intent_id,),
        ).fetchall()
        if not adjustments:
            return False
        action_ids = [str(row["action_id"]) for row in adjustments]
        placeholders = ", ".join("?" for _ in action_ids)
        applied_lot_actions = {
            (str(row["action_id"]), str(row["lot_id"]))
            for row in self._connection.execute(
                f"""SELECT action_id, lot_id FROM lot_action_applications
                    WHERE action_id IN ({placeholders})""",
                tuple(action_ids),
            ).fetchall()
        }
        for lot_id, supplied_qty in supplied_map.items():
            qty = Decimal(supplied_qty)
            for adj in adjustments:
                action_id = str(adj["action_id"])
                if (action_id, lot_id) in applied_lot_actions and adj["ratio"] is not None:
                    qty *= _decimal(adj["ratio"])
            if qty != qty.to_integral_value() or int(qty) != stored_map[lot_id]:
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
