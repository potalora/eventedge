from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import sqlite3

import pytest

from tradingagents.strategies.execution import (
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    MissingMarkError,
    PortfolioLedger,
)


UTC = timezone.utc
COHORT = "horizon_30d_size_5k"
FRIDAY = date(2026, 7, 31)
MONDAY = date(2026, 8, 3)
TUESDAY = date(2026, 8, 4)
CAPTURED_AT = datetime(2026, 7, 31, 20, tzinfo=UTC)


def _ledger(tmp_path) -> PortfolioLedger:
    return PortfolioLedger(tmp_path / "portfolio.db", COHORT, Decimal("5000"))


def _signal(
    signal_id: str = "signal-1",
    *,
    ticker: str = "AAPL",
    event_key: str = "event-1",
    strategy: str = "litigation",
    reference_close: Decimal = Decimal("100"),
) -> SignalRecord:
    return SignalRecord(
        signal_id=signal_id,
        epoch_id="epoch-1",
        policy_id="param-policy-1",
        event_key=event_key,
        strategy=strategy,
        ticker=ticker,
        direction="long",
        event_at=CAPTURED_AT,
        observed_at=CAPTURED_AT,
        reference_session=FRIDAY,
        reference_close=reference_close,
        decision_at=CAPTURED_AT,
        evidence_hash=f"evidence-{signal_id}",
    )


def _intent(
    intent_id: str = "intent-1",
    *,
    signal_ids: tuple[str, ...] = ("signal-1",),
    side: str = "buy",
    requested_qty: int = 10,
    eligible_session: date = MONDAY,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        signal_ids=signal_ids,
        cohort_id=COHORT,
        side=side,
        requested_qty=requested_qty,
        created_at=CAPTURED_AT,
        eligible_session=eligible_session,
        price_rule="next_session_open",
        status="pending",
        stop_price=None,
        external_order_id=None,
    )


def _fill(intent_id: str = "intent-1", *, session: date = MONDAY) -> Fill:
    effective = datetime(2026, 8, session.day, 13, 30, tzinfo=UTC)
    return Fill(
        fill_id=f"fill-{intent_id}",
        intent_id=intent_id,
        side="buy",
        session=session,
        effective_at=effective,
        processed_at=effective,
        reference_price=Decimal("101"),
        fill_price=Decimal("101.10"),
        quantity=10,
        slippage=Decimal("1"),
        commission=Decimal("0"),
        other_fees=Decimal("0"),
    )


def _bar(session: date, close: Decimal) -> MarketBar:
    return MarketBar(
        ticker="AAPL",
        session=session,
        open=close,
        high=close,
        low=close,
        close=close,
        source="fixture",
        fetched_at=datetime(2026, 8, session.day, 21, tzinfo=UTC),
        adjusted=False,
    )


def _stage_policy_entry(
    ledger: PortfolioLedger,
    *,
    signal: SignalRecord | None = None,
    intent: OrderIntent | None = None,
    sector: str = "Technology",
) -> tuple[SignalRecord, OrderIntent]:
    signal = signal or _signal()
    intent = intent or _intent(signal_ids=(signal.signal_id,))
    ledger.record_signal(signal)
    ledger.stage_intent(
        intent,
        meta={
            "event_key": signal.event_key,
            "source_event_keys": [f"source:{signal.event_key}"],
            "strategy_tags": [signal.strategy],
            "risk_tags": [f"event:{signal.event_key}"],
            "sector": sector,
        },
    )
    return signal, intent


def test_intent_meta_is_persisted_and_reopenable(tmp_path) -> None:
    path = tmp_path / "portfolio.db"
    ledger = _ledger(tmp_path)
    try:
        _, intent = _stage_policy_entry(ledger)
        meta = ledger.intent_meta(intent.intent_id)
        assert meta["event_key"] == "event-1"
        assert meta["source_event_keys"] == ["source:event-1"]
        assert meta["strategy_tags"] == ["litigation"]
        assert meta["sector"] == "Technology"
    finally:
        ledger.close()

    reopened = PortfolioLedger.open_existing(path, cohort_id=COHORT)
    try:
        meta = reopened.intent_meta("intent-1")
        assert meta["event_key"] == "event-1"
        assert meta["sector"] == "Technology"
    finally:
        reopened.close()


def test_policy_session_apis_reject_datetime_before_read(tmp_path) -> None:
    ledger = _ledger(tmp_path)
    wrong_type = datetime(2026, 7, 31, 20, tzinfo=UTC)
    try:
        with pytest.raises(TypeError, match="session must be an exact date"):
            ledger.policy_open_lot_projection(wrong_type)  # type: ignore[arg-type]
    finally:
        ledger.close()


def test_pending_projection_includes_future_entries_and_supports_self_exclusion(
    tmp_path,
) -> None:
    ledger = _ledger(tmp_path)
    try:
        first_signal = _signal()
        first_intent = _intent()
        _stage_policy_entry(ledger, signal=first_signal, intent=first_intent)

        future_signal = _signal(
            "signal-2",
            ticker="MSFT",
            event_key="event-2",
            strategy="earnings_call",
            reference_close=Decimal("50"),
        )
        future_intent = _intent(
            "intent-2",
            signal_ids=(future_signal.signal_id,),
            requested_qty=4,
            eligible_session=TUESDAY,
        )
        _stage_policy_entry(ledger, signal=future_signal, intent=future_intent)

        projection = ledger.policy_pending_entry_projection()
        assert [row["intent_id"] for row in projection] == ["intent-1", "intent-2"]
        assert [row["marked_value"] for row in projection] == [
            Decimal("1000"),
            Decimal("200"),
        ]
        assert projection[1]["eligible_session"] == TUESDAY
        assert [
            row["intent_id"]
            for row in ledger.policy_pending_entry_projection(
                exclude_intent_id="intent-1"
            )
        ] == ["intent-2"]
    finally:
        ledger.close()


def test_pending_projection_rejects_ambiguous_signal_provenance(tmp_path) -> None:
    ledger = _ledger(tmp_path)
    try:
        first = _signal()
        second = _signal(
            "signal-2", event_key="event-2", reference_close=Decimal("101")
        )
        ledger.record_signal(first)
        ledger.record_signal(second)
        ambiguous = _intent("intent-2", signal_ids=(first.signal_id, second.signal_id))
        ledger.stage_intent(ambiguous, meta={"sector": "Technology"})
        with pytest.raises(LedgerConflictError, match="ambiguous signal provenance"):
            ledger.policy_pending_entry_projection()
    finally:
        ledger.close()


def test_open_lot_projection_uses_fill_only_same_session_then_requires_raw_mark(
    tmp_path,
) -> None:
    ledger = _ledger(tmp_path)
    try:
        _, intent = _stage_policy_entry(ledger)
        ledger.apply_fill(intent, _fill())

        same_session = ledger.policy_open_lot_projection(MONDAY)
        assert same_session[0]["marked_value"] == Decimal("1010")
        assert same_session[0]["mark_source"] == "opening_reference"

        with pytest.raises(MissingMarkError, match="AAPL"):
            ledger.policy_open_lot_projection(TUESDAY)

        ledger.record_marks(
            TUESDAY,
            {"AAPL": _bar(TUESDAY, Decimal("105"))},
            datetime(2026, 8, 4, 21, tzinfo=UTC),
        )
        marked = ledger.policy_open_lot_projection(TUESDAY)
        assert marked[0]["marked_value"] == Decimal("1050")
        assert marked[0]["mark_source"] == "fixture"
    finally:
        ledger.close()


def test_consumed_event_keys_require_filled_entry_and_readonly_reopen(tmp_path) -> None:
    path = tmp_path / "portfolio.db"
    ledger = _ledger(tmp_path)
    try:
        _, intent = _stage_policy_entry(ledger)
        assert ledger.consumed_event_keys() == frozenset()
        ledger.apply_fill(intent, _fill())
        assert ledger.consumed_event_keys() == frozenset({"event-1"})
    finally:
        ledger.close()

    reopened = PortfolioLedger.open_existing(path, cohort_id=COHORT)
    try:
        assert reopened.consumed_event_keys() == frozenset({"event-1"})
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reopened.record_signal(_signal("signal-ro", event_key="event-ro"))
    finally:
        reopened.close()


def test_consumed_event_keys_include_every_filled_contributor_only(tmp_path) -> None:
    ledger = _ledger(tmp_path)
    try:
        first = _signal("signal-a", event_key="event-a")
        second = _signal("signal-b", event_key="event-b")
        ledger.record_signal(first)
        ledger.record_signal(second)
        filled = _intent(
            "intent-filled", signal_ids=(first.signal_id, second.signal_id)
        )
        ledger.stage_intent(filled, meta={"event_key": "event-a", "sector": "Technology"})

        pending_signal = _signal("signal-pending", event_key="event-pending")
        pending = _intent("intent-pending", signal_ids=(pending_signal.signal_id,))
        _stage_policy_entry(ledger, signal=pending_signal, intent=pending)
        rejected_signal = _signal("signal-rejected", event_key="event-rejected")
        rejected = _intent(
            "intent-rejected", signal_ids=(rejected_signal.signal_id,)
        )
        _stage_policy_entry(ledger, signal=rejected_signal, intent=rejected)
        ledger.reject_intent(
            rejected.intent_id,
            datetime(2026, 8, 3, 12, tzinfo=UTC),
            "test rejection",
        )

        assert ledger.consumed_event_keys() == frozenset()
        ledger.apply_fill(filled, _fill(filled.intent_id))

        assert ledger.consumed_event_keys() == frozenset({"event-a", "event-b"})
    finally:
        ledger.close()


def test_policy_projections_are_hard_bounded_without_silent_truncation(tmp_path) -> None:
    ledger = _ledger(tmp_path)
    try:
        for index in range(3):
            signal = _signal(
                f"signal-{index}",
                event_key=f"event-{index}",
                reference_close=Decimal("10"),
            )
            intent = _intent(
                f"intent-{index}",
                signal_ids=(signal.signal_id,),
                requested_qty=1,
                eligible_session=MONDAY,
            )
            _stage_policy_entry(ledger, signal=signal, intent=intent)

        with pytest.raises(LedgerConflictError, match="projection limit"):
            ledger.policy_pending_entry_projection(limit=2)
    finally:
        ledger.close()
