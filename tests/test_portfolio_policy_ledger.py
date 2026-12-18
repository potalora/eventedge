"""PortfolioLedger policy projections, intent metadata, and consumed-event-key tests."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import sqlite3

import pytest

from tests.helpers.pipeline_harness import make_market_bar
from tradingagents.strategies.execution import Fill, OrderIntent, SignalRecord
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    MissingMarkError,
    PortfolioLedger,
)

UTC = timezone.utc
COHORT = "horizon_30d_size_5k"
FRIDAY, MONDAY, TUESDAY = date(2026, 7, 31), date(2026, 8, 3), date(2026, 8, 4)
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
        signal_id=signal_id, epoch_id="epoch-1", policy_id="param-policy-1", event_key=event_key,
        strategy=strategy, ticker=ticker, direction="long", event_at=CAPTURED_AT, observed_at=CAPTURED_AT,
        reference_session=FRIDAY, reference_close=reference_close, decision_at=CAPTURED_AT, evidence_hash=f"evidence-{signal_id}",
    )


def _intent(intent_id: str = "intent-1", *, signal_ids: tuple[str, ...] = ("signal-1",), side: str = "buy", requested_qty: int = 10, eligible_session: date = MONDAY) -> OrderIntent:
    return OrderIntent(intent_id=intent_id, signal_ids=signal_ids, cohort_id=COHORT, side=side, requested_qty=requested_qty,
                       created_at=CAPTURED_AT, eligible_session=eligible_session, price_rule="next_session_open", status="pending", stop_price=None, external_order_id=None)


def _fill(intent_id: str = "intent-1", *, session: date = MONDAY) -> Fill:
    eff = datetime(2026, 8, session.day, 13, 30, tzinfo=UTC)
    return Fill(fill_id=f"fill-{intent_id}", intent_id=intent_id, side="buy", session=session, effective_at=eff, processed_at=eff,
                reference_price=Decimal("101"), fill_price=Decimal("101.10"), quantity=10, slippage=Decimal("1"), commission=Decimal("0"), other_fees=Decimal("0"))


def _stage_policy_entry(ledger: PortfolioLedger, *, signal: SignalRecord | None = None, intent: OrderIntent | None = None, sector: str = "Technology"):
    signal = signal or _signal()
    intent = intent or _intent(signal_ids=(signal.signal_id,))
    ledger.record_signal(signal)
    ledger.stage_intent(intent, meta={"event_key": signal.event_key, "source_event_keys": [f"source:{signal.event_key}"], "strategy_tags": [signal.strategy], "risk_tags": [f"event:{signal.event_key}"], "sector": sector})
    return signal, intent


def test_intent_meta_persisted_reopenable_and_datetime_rejected(tmp_path) -> None:
    path = tmp_path / "portfolio.db"
    with _ledger(tmp_path) as ledger:
        _, intent = _stage_policy_entry(ledger)
        meta = ledger.intent_meta(intent.intent_id)
        assert (meta["event_key"], meta["source_event_keys"], meta["strategy_tags"], meta["sector"]) == ("event-1", ["source:event-1"], ["litigation"], "Technology")
        with pytest.raises(TypeError, match="session must be an exact date"):
            ledger.policy_open_lot_projection(CAPTURED_AT)  # type: ignore[arg-type]
    with PortfolioLedger.open_existing(path, cohort_id=COHORT) as reopened:
        meta = reopened.intent_meta("intent-1")
        assert meta["event_key"] == "event-1" and meta["sector"] == "Technology"


def test_pending_projection_future_entries_self_exclusion_provenance_and_bounds(tmp_path) -> None:
    with _ledger(tmp_path / "a") as ledger:
        _stage_policy_entry(ledger)
        s2 = _signal("signal-2", ticker="MSFT", event_key="event-2", strategy="earnings_call", reference_close=Decimal("50"))
        _stage_policy_entry(ledger, signal=s2, intent=_intent("intent-2", signal_ids=(s2.signal_id,), requested_qty=4, eligible_session=TUESDAY))
        proj = ledger.policy_pending_entry_projection()
        assert [r["intent_id"] for r in proj] == ["intent-1", "intent-2"]
        assert [r["marked_value"] for r in proj] == [Decimal("1000"), Decimal("200")]
        assert proj[1]["eligible_session"] == TUESDAY
        assert [r["intent_id"] for r in ledger.policy_pending_entry_projection(exclude_intent_id="intent-1")] == ["intent-2"]
        s3 = _signal("signal-3", event_key="event-3", reference_close=Decimal("10"))
        _stage_policy_entry(ledger, signal=s3, intent=_intent("intent-3", signal_ids=(s3.signal_id,), requested_qty=1))
        with pytest.raises(LedgerConflictError, match="projection limit"):
            ledger.policy_pending_entry_projection(limit=2)

    with _ledger(tmp_path / "b") as ledger:
        s1, s2 = _signal(), _signal("signal-2", event_key="event-2", reference_close=Decimal("101"))
        ledger.record_signal(s1)
        ledger.record_signal(s2)
        ledger.stage_intent(_intent("intent-amb", signal_ids=(s1.signal_id, s2.signal_id)), meta={"sector": "Technology"})
        with pytest.raises(LedgerConflictError, match="ambiguous signal provenance"):
            ledger.policy_pending_entry_projection()


def test_open_lot_projection_uses_fill_only_same_session_then_requires_raw_mark(tmp_path) -> None:
    with _ledger(tmp_path) as ledger:
        _, intent = _stage_policy_entry(ledger)
        ledger.apply_fill(intent, _fill())
        same = ledger.policy_open_lot_projection(MONDAY)
        assert (same[0]["marked_value"], same[0]["mark_source"]) == (Decimal("1010"), "opening_reference")
        with pytest.raises(MissingMarkError, match="AAPL"):
            ledger.policy_open_lot_projection(TUESDAY)
        tue_at = datetime(2026, 8, 4, 21, tzinfo=UTC)
        ledger.record_marks(TUESDAY, {"AAPL": make_market_bar("AAPL", TUESDAY, Decimal("105"), high=Decimal("105"), low=Decimal("105"), fetched_at=tue_at)}, tue_at)
        marked = ledger.policy_open_lot_projection(TUESDAY)
        assert (marked[0]["marked_value"], marked[0]["mark_source"]) == (Decimal("1050"), "fixture")


def test_consumed_event_keys_require_filled_contributors_and_readonly_reopen(tmp_path) -> None:
    path = tmp_path / "portfolio.db"
    with _ledger(tmp_path) as ledger:
        sa, sb = _signal("signal-a", event_key="event-a"), _signal("signal-b", event_key="event-b")
        ledger.record_signal(sa)
        ledger.record_signal(sb)
        filled = _intent("intent-filled", signal_ids=(sa.signal_id, sb.signal_id))
        ledger.stage_intent(filled, meta={"event_key": "event-a", "sector": "Technology"})
        _stage_policy_entry(ledger, signal=_signal("sig-p", event_key="event-pending"), intent=_intent("int-p", signal_ids=("sig-p",)))
        _, rej = _stage_policy_entry(ledger, signal=_signal("sig-r", event_key="event-rejected"), intent=_intent("int-r", signal_ids=("sig-r",)))
        ledger.reject_intent(rej.intent_id, datetime(2026, 8, 3, 12, tzinfo=UTC), "test rejection")
        assert ledger.consumed_event_keys() == frozenset()
        ledger.apply_fill(filled, _fill(filled.intent_id))
        assert ledger.consumed_event_keys() == frozenset({"event-a", "event-b"})

    with PortfolioLedger.open_existing(path, cohort_id=COHORT) as reopened:
        assert reopened.consumed_event_keys() == frozenset({"event-a", "event-b"})
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reopened.record_signal(_signal("signal-ro", event_key="event-ro"))
