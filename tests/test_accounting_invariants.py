from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from tradingagents.strategies.execution import Fill, MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger

UTC = timezone.utc
SESSION = date(2026, 8, 3)
COHORT = "horizon_30d_size_5k"
WHEN = datetime(2026, 8, 3, 22, tzinfo=UTC)


def signal(signal_id: str = "signal-1", ticker: str = "AAPL") -> SignalRecord:
    now = datetime(2026, 7, 31, 22, tzinfo=UTC)
    return SignalRecord(signal_id, "epoch-1", "policy-1", signal_id, "test", ticker, "long", now, now, date(2026, 7, 31), Decimal("100"), now, f"evidence-{signal_id}")


def intent(intent_id: str, side: str, quantity: int = 10, signal_ids: tuple[str, ...] = ("signal-1",)) -> OrderIntent:
    return OrderIntent(intent_id, signal_ids, COHORT, side, quantity, datetime(2026, 7, 31, 22, tzinfo=UTC), SESSION, "next_session_open", "pending", None, None)


def fill(fill_id: str, intent_id: str, side: str, price: str, quantity: int = 10, slippage: str = "0") -> Fill:
    return Fill(fill_id, intent_id, side, SESSION, WHEN, WHEN, Decimal("100"), Decimal(price), quantity, Decimal(slippage), Decimal("0"), Decimal("0"))


def bar(ticker: str, close: str, *, session: date = SESSION, captured: datetime = WHEN, adjusted: bool = False, ohl: str | None = None) -> MarketBar:
    c = Decimal(close)
    o = Decimal(ohl) if ohl is not None else c
    return MarketBar(ticker, session, o, o, o, c, "fixture", captured, adjusted)


def stage(ledger: PortfolioLedger, order: OrderIntent, *signals: SignalRecord) -> None:
    for s in signals:
        ledger.record_signal(s)
    if order.side in {"sell", "cover"}:
        ticker = ledger.signals_by_ids(order.signal_ids)[0].ticker
        direction = "long" if order.side == "sell" else "short"
        rows = ledger.connection.execute(
            "SELECT lot_id, open_qty FROM lots WHERE cohort_id=? AND ticker=? AND direction=? AND open_qty>0 ORDER BY opened_session, lot_id",
            (ledger.cohort_id, ticker, direction),
        ).fetchall()
        rem, allocs = order.requested_qty, []
        for lid, qty in rows:
            if rem <= 0:
                break
            take = min(rem, int(qty))
            if take > 0:
                allocs.append((str(lid), take))
                rem -= take
        ledger.stage_exit_intent(order, tuple(allocs))
    else:
        ledger.stage_intent(order)


def test_long_and_short_roundtrips_costs_margin_and_realized_pnl(tmp_path):
    l1 = PortfolioLedger(tmp_path / "long.db", COHORT, Decimal("5000"))
    try:
        buy = intent("buy", "buy"); stage(l1, buy, signal())
        assert l1.apply_fill(buy, fill("buy-fill", "buy", "buy", "100.10", slippage="1.00")).cash == Decimal("3999.00")
        assert tuple(l1.connection.execute("SELECT slippage, commission, other_fees FROM fills WHERE fill_id='buy-fill'").fetchone()) == ("1.00", "0", "0")
        sell = intent("sell", "sell"); stage(l1, sell, signal("signal-sell"))
        assert l1.apply_fill(sell, fill("sell-fill", "sell", "sell", "109.89")).cash == Decimal("5097.90")
        assert l1.connection.execute("SELECT open_qty FROM lots").fetchone()[0] == 0
        assert tuple(l1.connection.execute("SELECT quantity, realized_pnl FROM lot_closures").fetchone()) == (10, "97.90")
    finally:
        l1.close()

    l2 = PortfolioLedger(tmp_path / "short.db", COHORT, Decimal("5000"))
    try:
        sh = intent("short", "short"); stage(l2, sh, signal())
        st = l2.apply_fill(sh, fill("short-fill", "short", "short", "99.90"), borrow_rate=Decimal("0.01"))
        assert st.cash == Decimal("5999.00") and st.margin_used == Decimal("1498.500")
        cov = intent("cover", "cover"); stage(l2, cov, signal("signal-cover"))
        st = l2.apply_fill(cov, fill("cover-fill", "cover", "cover", "90.09"))
        assert st.cash == Decimal("5098.10") and st.margin_used == Decimal("0.000")
        assert tuple(l2.connection.execute("SELECT quantity, realized_pnl FROM lot_closures").fetchone()) == (10, "98.10")
    finally:
        l2.close()


def test_fifo_closures_rollback_and_ambiguous_provenance_fail_closed(monkeypatch, tmp_path):
    ledger = PortfolioLedger(tmp_path / "fifo.db", COHORT, Decimal("5000"))
    try:
        f1, f2 = intent("first", "buy", 4), intent("second", "buy", 6, ("signal-2",))
        stage(ledger, f1, signal()); stage(ledger, f2, signal("signal-2"))
        ledger.apply_fill(f1, fill("first-fill", "first", "buy", "100", 4))
        ledger.apply_fill(f2, fill("second-fill", "second", "buy", "110", 6))
        ex = intent("exit", "sell", 10, ("signal-3",)); stage(ledger, ex, signal("signal-3"))
        ledger.apply_fill(ex, fill("exit-fill", "exit", "sell", "120", 10))
        assert [tuple(r) for r in ledger.connection.execute("SELECT quantity, realized_pnl FROM lot_closures ORDER BY closure_id")] == [(4, "80"), (6, "60")]

        failing = intent("failing", "buy", 1, ("signal-4",)); stage(ledger, failing, signal("signal-4"))
        before_state = ledger.account_state()
        before_ce = ledger.connection.execute("SELECT COUNT(*) FROM cash_events").fetchone()[0]
        before_sum = tuple(ledger.connection.execute("SELECT * FROM accounting_state").fetchone())
        orig = ledger._insert_cash_event
        monkeypatch.setattr(ledger, "_insert_cash_event", lambda *a, **kw: (orig(*a, **kw), (_ for _ in ()).throw(RuntimeError("injected cash failure"))))
        with pytest.raises(RuntimeError, match="injected cash failure"):
            ledger.apply_fill(failing, fill("failing-fill", "failing", "buy", "50", 1))
        assert ledger.connection.execute("SELECT COUNT(*) FROM fills WHERE fill_id='failing-fill'").fetchone()[0] == 0
        assert ledger.connection.execute("SELECT COUNT(*) FROM lots WHERE fill_id='failing-fill'").fetchone()[0] == 0
        assert ledger.connection.execute("SELECT status FROM order_intents WHERE intent_id='failing'").fetchone()[0] == "pending"
        assert ledger.connection.execute("SELECT COUNT(*) FROM cash_events").fetchone()[0] == before_ce
        assert ledger.account_state() == before_state and tuple(ledger.connection.execute("SELECT * FROM accounting_state").fetchone()) == before_sum
    finally:
        ledger.close()

    l_amb = PortfolioLedger(tmp_path / "amb.db", COHORT, Decimal("5000"))
    try:
        amb = intent("ambiguous", "buy", signal_ids=("signal-1", "signal-2"))
        stage(l_amb, amb, signal(), signal("signal-2", "MSFT"))
        with pytest.raises(ValueError, match="unambiguous ticker"):
            l_amb.apply_fill(amb, fill("ambiguous-fill", "ambiguous", "buy", "100"))
        assert l_amb.connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        assert l_amb.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='fill'").fetchone()[0] == 0
        assert l_amb.connection.execute("SELECT status FROM order_intents WHERE intent_id='ambiguous'").fetchone()[0] == "pending"
    finally:
        l_amb.close()


@pytest.mark.parametrize("side,open_side", [("sell", "short"), ("cover", "buy")])
def test_close_side_without_matching_lot_fails_closed(tmp_path, side, open_side):
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("5000"))
    try:
        opening = intent("open", open_side); stage(ledger, opening, signal())
        ledger.apply_fill(opening, fill("open-fill", "open", open_side, "100"), **({"borrow_rate": Decimal("0.01")} if open_side == "short" else {}))
        closing = intent("close", side); ledger.record_signal(signal("close-signal"))
        lot_id = str(ledger.connection.execute("SELECT lot_id FROM lots WHERE cohort_id=? AND open_qty>0 LIMIT 1", (ledger.cohort_id,)).fetchone()[0])
        with pytest.raises(ValueError, match="stage_exit_intent"):
            ledger.stage_intent(closing)
        with pytest.raises(ValueError, match="exit side does not match lot"):
            ledger.stage_exit_intent(closing, ((lot_id, closing.requested_qty),))
        assert ledger.connection.execute("SELECT COUNT(*) FROM order_intents WHERE intent_id='close'").fetchone()[0] == 0
    finally:
        ledger.close()


@pytest.mark.parametrize(("close_marks", "valuation_at", "message"), [
    ({}, WHEN, "missing"),
    ({"AAPL": bar("MSFT", "105")}, WHEN, "untrusted"),
    ({"AAPL": bar("AAPL", "105", session=date(2026, 8, 4))}, WHEN, "untrusted"),
    ({"AAPL": bar("AAPL", "105", adjusted=True)}, WHEN, "adjusted"),
    ({"AAPL": bar("AAPL", "0", ohl="105")}, WHEN, "invalid"),
    ({"AAPL": bar("AAPL", "105", captured=datetime(2026, 8, 3, 22, 1, tzinfo=UTC))}, WHEN, "future"),
    ({"AAPL": bar("AAPL", "105", captured=datetime(2026, 8, 2, 21, 59, 59, tzinfo=UTC))}, WHEN, "stale"),
    ({"AAPL": bar("AAPL", "105")}, datetime(2026, 8, 3, 22), "timezone-aware"),
    ({"AAPL": bar("AAPL", "105", captured=datetime(2026, 8, 3, 22))}, WHEN, "timezone-aware"),
])
def test_mark_rejects_untrusted_provenance_before_any_persistence(tmp_path, close_marks, valuation_at, message):
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("5000"))
    try:
        order = intent("buy", "buy"); stage(ledger, order, signal())
        ledger.apply_fill(order, fill("buy-fill", "buy", "buy", "100"))
        with pytest.raises(ValueError, match=message):
            ledger.mark(SESSION, close_marks, "epoch-1", valuation_at)
        assert ledger.connection.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0
        assert ledger.connection.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0] == 0
    finally:
        ledger.close()


def test_mark_reconciles_hwm_survives_restart_and_hot_reads_use_summary(tmp_path):
    path = tmp_path / "ledger.db"
    ledger = PortfolioLedger(path, COHORT, Decimal("5000"))
    try:
        order = intent("buy", "buy"); stage(ledger, order, signal())
        ledger.apply_fill(order, fill("buy-fill", "buy", "buy", "100.10", slippage="1.00"))
        traces: list[str] = []
        ledger.connection.set_trace_callback(traces.append)
        snap = ledger.mark(SESSION, {"AAPL": bar("AAPL", "105")}, "epoch-1", WHEN)
        ledger.connection.set_trace_callback(None)
        assert snap.long_market_value == Decimal("1050") and snap.net_equity == Decimal("5049.00")
        assert snap.gross_equity == Decimal("5050.00") and snap.gross_equity - snap.slippage_cost == snap.net_equity
        assert snap.high_water_mark == ledger.account_state().high_water_mark == ledger._accounting_summary()["high_water_mark"] == Decimal("5049.00")
        assert snap.cash == Decimal("3999.00") and snap.realized_pnl == Decimal("0") and snap.slippage_cost == Decimal("1.00")
        assert all(
            "WHERE SNAPSHOT_ID" in s.upper() or ("WHERE COHORT_ID =" in s.upper() and ("AND SESSION =" in s.upper() or "AND VALID = 1" in s.upper()))
            for s in traces if "FROM ACCOUNT_SNAPSHOTS" in s.upper()
        )

        sell = intent("sell", "sell"); stage(ledger, sell, signal("sell-signal"))
        ledger.apply_fill(sell, fill("sell-fill", "sell", "sell", "109.89"))
        expected = ledger._accounting_summary()
        assert [r[0] for r in ledger.connection.execute("SELECT cohort_id FROM accounting_state")] == [COHORT]
        traces2: list[str] = []
        ledger.connection.set_trace_callback(traces2.append)
        assert ledger.account_state().cash == Decimal("5097.90")
        ledger.connection.set_trace_callback(None)
        assert not any("FROM ACCOUNT_SNAPSHOTS" in s.upper() for s in traces2 if "HIGH_WATER_MARK" not in s.upper())
    finally:
        ledger.close()

    reopened = PortfolioLedger(path, COHORT, Decimal("5000"))
    try:
        assert reopened._accounting_summary() == expected and reopened.account_state().cash == Decimal("5097.90")
    finally:
        reopened.close()
