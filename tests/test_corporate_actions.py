from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from tradingagents.strategies.execution import CorporateAction, Fill, MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger

UTC = timezone.utc
SESSION = date(2026, 8, 3)
COHORT = "horizon_30d_size_5k"
WHEN = datetime(2026, 8, 3, 22, tzinfo=UTC)


def _signal(sid: str, direction: str = "long") -> SignalRecord:
    now = datetime(2026, 8, 1, 22, tzinfo=UTC)
    return SignalRecord(sid, "epoch", "policy", sid, "test", "AAPL", direction, now, now, date(2026, 8, 1), Decimal("100"), now, sid)


def _intent(iid: str, sid: str, side: str, qty: int = 10, stop: str | None = None) -> OrderIntent:
    return OrderIntent(iid, (sid,), COHORT, side, qty, datetime(2026, 8, 1, 22, tzinfo=UTC), SESSION, "resting_stop" if stop else "next_session_open", "pending", Decimal(stop) if stop else None, None)


def _fill(it: OrderIntent, price: str = "100") -> Fill:
    return Fill(f"fill-{it.intent_id}", it.intent_id, it.side, SESSION, WHEN, WHEN, Decimal(price), Decimal(price), it.requested_qty, Decimal("0"), Decimal("0"), Decimal("0"))


def _action(aid: str, kind: str, *, verified: bool = True, ratio: str | None = None, cash: str | None = None) -> CorporateAction:
    return CorporateAction(aid, "AAPL", SESSION, kind, Decimal(ratio) if ratio else None, Decimal(cash) if cash else None, "fixture", WHEN, verified)


def _first_lot(ledger: PortfolioLedger, qty: int) -> tuple[tuple[str, int], ...]:
    lid = str(ledger.connection.execute("SELECT lot_id FROM lots WHERE cohort_id=? AND ticker='AAPL' AND open_qty>0 ORDER BY lot_id LIMIT 1", (ledger.cohort_id,)).fetchone()[0])
    return ((lid, qty),)


def _opened_long(ledger: PortfolioLedger) -> tuple[OrderIntent, OrderIntent]:
    entry, exit_ = _intent("entry", "entry-signal", "buy"), _intent("exit", "exit-signal", "sell", stop="95")
    ledger.record_signal(_signal("entry-signal")); ledger.record_signal(_signal("exit-signal"))
    ledger.stage_intent(entry); ledger.apply_fill(entry, _fill(entry))
    ledger.stage_exit_intent(exit_, _first_lot(ledger, exit_.requested_qty))
    return entry, exit_


def test_split_and_dividend_adjust_lots_and_replay_deterministically(tmp_path):
    l1 = PortfolioLedger(tmp_path / "split.db", COHORT, Decimal("5000"))
    try:
        _, exit_ = _opened_long(l1)
        events = l1.apply_corporate_actions(SESSION, [_action("split-1", "split", ratio="2")])
        assert tuple(l1.connection.execute("SELECT original_qty, open_qty, entry_price, margin_reserved FROM lots").fetchone()) == (20, 20, "50", "0")
        assert l1.pending_intents(SESSION) == [OrderIntent(**{**exit_.__dict__, "requested_qty": 20, "stop_price": Decimal("47.5")})]
        assert events[0].amount == Decimal("0") and l1.apply_corporate_actions(SESSION, [_action("split-1", "split", ratio="2")]) == []
        l1.stage_exit_intent(exit_, _first_lot(l1, exit_.requested_qty))
        assert l1.pending_intents(SESSION)[0].requested_qty == 20
        assert l1.connection.execute("SELECT COUNT(*) FROM lot_action_applications").fetchone()[0] == 1
    finally:
        l1.close()

    l2 = PortfolioLedger(tmp_path / "div.db", COHORT, Decimal("5000"))
    try:
        _opened_long(l2)
        sh = _intent("short", "short-signal", "short")
        l2.record_signal(_signal("short-signal", "short")); l2.stage_intent(sh); l2.apply_fill(sh, _fill(sh), borrow_rate=Decimal("0.01"))
        ev = l2.apply_corporate_actions(SESSION, [_action("dividend-1", "cash_dividend", cash="1.25")])
        assert [e.amount for e in ev] == [Decimal("12.5000"), Decimal("-12.5000")]
        assert l2.account_state().cash == Decimal("5000.0000")
        assert l2.apply_corporate_actions(SESSION, [_action("dividend-1", "cash_dividend", cash="1.25")]) == []
        assert l2.connection.execute("SELECT COUNT(*) FROM dividend_receivables").fetchone()[0] == 2
    finally:
        l2.close()


def test_unverified_and_conflicting_actions_quarantine_and_fail_closed_across_restart(tmp_path):
    p1 = tmp_path / "q1.db"
    l1 = PortfolioLedger(p1, COHORT, Decimal("5000"))
    try:
        _opened_long(l1)
        before = tuple(l1.connection.execute("SELECT open_qty, entry_price FROM lots").fetchone())
        assert l1.apply_corporate_actions(SESSION, [_action("unverified", "split", verified=False, ratio="2")])[0].flagged is True
        assert tuple(l1.connection.execute("SELECT open_qty, entry_price FROM lots").fetchone()) == before
        assert l1.connection.execute("SELECT COUNT(*) FROM ticker_quarantines").fetchone()[0] == 1
        assert l1.session_is_valid(SESSION) is False
        with pytest.raises(ValueError, match="invalid"):
            l1.assert_session_tradeable(SESSION, "AAPL")
        bar_t = MarketBar("AAPL", SESSION, *(Decimal("100"),) * 4, "fixture", datetime(2026, 8, 3, 23, tzinfo=UTC), False)
        snap = l1.mark(SESSION, {"AAPL": bar_t}, "epoch", datetime(2026, 8, 3, 23, tzinfo=UTC))
        assert snap.valid is False and "unverified" in snap.invalid_reason

        nxt = date(2026, 8, 4)
        later = MarketBar("AAPL", nxt, *(Decimal("100"),) * 4, "fixture", datetime(2026, 8, 4, 23, tzinfo=UTC), False)
        assert l1.mark(nxt, {"AAPL": later}, "epoch", datetime(2026, 8, 4, 23, tzinfo=UTC)).valid is False
    finally:
        l1.close()
    reopened = PortfolioLedger(p1, COHORT, Decimal("5000"))
    try:
        assert reopened.mark(nxt, {"AAPL": later}, "epoch", datetime(2026, 8, 4, 23, tzinfo=UTC)).valid is False
    finally:
        reopened.close()

    l2 = PortfolioLedger(tmp_path / "conflict.db", COHORT, Decimal("5000"))
    try:
        _opened_long(l2)
        l2.apply_corporate_actions(SESSION, [_action("conflict", "split", ratio="2")])
        assert l2.apply_corporate_actions(SESSION, [_action("conflict", "split", ratio="3")])[0].flagged is True
        l2.apply_corporate_actions(SESSION, [_action("conflict", "split", ratio="4")])
        assert l2.connection.execute("SELECT ratio FROM corporate_actions WHERE action_id='conflict'").fetchone()[0] == "2"
        assert l2.connection.execute("SELECT open_qty FROM lots").fetchone()[0] == 20
        assert not l2.session_is_valid(SESSION, "AAPL")
    finally:
        l2.close()


def test_split_chain_causal_order_and_audit_time_validation(tmp_path):
    p = tmp_path / "chain.db"
    l1 = PortfolioLedger(p, COHORT, Decimal("5000"))
    try:
        _, exit_ = _opened_long(l1)
        l1.apply_corporate_actions(SESSION, [_action("a", "split", ratio="2"), _action("b", "split", ratio="3")])
        assert l1.pending_intents(SESSION)[0].requested_qty == 60
    finally:
        l1.close()
    reopened = PortfolioLedger(p, COHORT, Decimal("5000"))
    try:
        reopened.stage_exit_intent(exit_, _first_lot(reopened, exit_.requested_qty))
        assert reopened.pending_intents(SESSION)[0].requested_qty == 60
        assert [r[0] for r in reopened.connection.execute("SELECT adjustment_sequence FROM intent_action_adjustments ORDER BY adjustment_sequence")] == [1, 2]
    finally:
        reopened.close()

    l2 = PortfolioLedger(tmp_path / "timed.db", COHORT, Decimal("5000"))
    try:
        _opened_long(l2)
        act = _action("timed", "split", ratio="2")
        l2.apply_corporate_actions(SESSION, [act])
        assert datetime.fromisoformat(l2.connection.execute("SELECT applied_at FROM lot_action_applications").fetchone()[0]) >= act.fetched_at
        with pytest.raises(ValueError, match="precedes"):
            l2.apply_corporate_actions(SESSION, [_action("too-early", "split", ratio="2")], act.fetched_at.replace(hour=1))
        assert l2.connection.execute("SELECT COUNT(*) FROM corporate_actions WHERE action_id='too-early'").fetchone()[0] == 0
    finally:
        l2.close()
