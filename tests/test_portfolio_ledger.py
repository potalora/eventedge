"""Core PortfolioLedger SQLite schema, idempotency, conflict, provenance, marking, and multi-cohort isolation tests."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import sqlite3

import pytest

from tradingagents.strategies.execution import (
    AccountSnapshot,
    BenchmarkObservation,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger import connection as ledger_connection
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    MissingMarkError,
    PortfolioLedger,
)

UTC = timezone.utc
REQUIRED_TABLES = {
    "schema_metadata", "metric_epochs", "session_runs", "signals", "order_intents",
    "intent_signals", "fills", "lots", "lot_closures", "corporate_actions",
    "lot_action_applications", "cash_events", "borrow_accruals", "financing_accruals",
    "dividend_receivables", "marks", "account_snapshots", "benchmark_observations",
}


def _signal(*, signal_id: str = "signal-1", epoch_id: str = "epoch-1", policy_id: str = "policy-1") -> SignalRecord:
    return SignalRecord(
        signal_id=signal_id, epoch_id=epoch_id, policy_id=policy_id, event_key=f"ev-{signal_id}",
        strategy="litigation", ticker="AAPL", direction="long",
        event_at=datetime(2026, 7, 31, 20, tzinfo=UTC), observed_at=datetime(2026, 7, 31, 20, 5, tzinfo=UTC),
        reference_session=date(2026, 7, 31), reference_close=Decimal("100.00"),
        decision_at=datetime(2026, 7, 31, 22, tzinfo=UTC), evidence_hash="evidence-1",
    )


def _intent(*, requested_qty: int = 10, intent_id: str = "intent-1", signal_ids: tuple[str, ...] = ("signal-1",), cohort_id: str = "horizon_30d_size_5k") -> OrderIntent:
    return OrderIntent(intent_id=intent_id, signal_ids=signal_ids, cohort_id=cohort_id, side="buy", requested_qty=requested_qty,
                       created_at=datetime(2026, 7, 31, 22, 5, tzinfo=UTC), eligible_session=date(2026, 8, 3),
                       price_rule="next_session_open", status="pending", stop_price=None, external_order_id=None)


def _fill(*, fill_id: str = "fill-1", intent_id: str = "intent-1", side: str = "buy", session: date = date(2026, 8, 3),
          fill_price: Decimal = Decimal("100.10"), quantity: int = 10, slippage: Decimal = Decimal("1.00")) -> Fill:
    ts = datetime(2026, 8, 3, 22, tzinfo=UTC)
    return Fill(fill_id, intent_id, side, session, ts, ts, Decimal("100.00"), fill_price, quantity, slippage, Decimal("0"), Decimal("0"))


def _bar(ticker: str, session: date, close: Decimal) -> MarketBar:
    return MarketBar(ticker=ticker, session=session, open=close, high=close, low=close, close=close, source="fixture", fetched_at=datetime(2026, 8, 3, 22, tzinfo=UTC), adjusted=False)


def test_schema_pragmas_idempotency_conflicts_and_reopen(tmp_path) -> None:
    path = tmp_path / "portfolio.db"
    cohort = "horizon_30d_size_5k"
    ledger = PortfolioLedger(path, cohort, Decimal("5000.00"))
    try:
        tables = {r[0] for r in ledger.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert REQUIRED_TABLES <= tables
        assert ledger.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert ledger.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert ledger.connection.execute("PRAGMA synchronous").fetchone()[0] == 2

        sig, sig2, intent = _signal(), _signal(signal_id="signal-2"), _intent()
        ledger.record_signal(sig)
        ledger.record_signal(sig)
        ledger.record_signal(sig2)
        ledger.stage_intent(intent)
        ledger.stage_intent(intent)
        assert ledger.pending_intents(intent.eligible_session) == [intent]

        with pytest.raises(LedgerConflictError, match="signals identity signal-1"):
            ledger.record_signal(SignalRecord(**{**sig.__dict__, "evidence_hash": "changed"}))
        with pytest.raises(LedgerConflictError, match="order_intents identity intent-1"):
            ledger.stage_intent(_intent(requested_qty=11))
        with pytest.raises(LedgerConflictError, match="order_intents identity intent-1"):
            ledger.stage_intent(_intent(signal_ids=("signal-2",)))
    finally:
        ledger.close()

    # Reopen preserves pending intent & opening cash; different initial cash conflicts cleanly.
    reopened = PortfolioLedger(path, cohort, Decimal("5000.00"))
    try:
        assert reopened.pending_intents(date(2026, 8, 3)) == [_intent()]
        assert [tuple(r) for r in reopened.connection.execute("SELECT cash_event_id, amount, event_type FROM cash_events")] == [
            (stable_id("cash", cohort, "opening"), "5000.00", "opening")
        ]
    finally:
        reopened.close()
    with pytest.raises(LedgerConflictError, match="cash_events identity"):
        PortfolioLedger(path, cohort, Decimal("4000.00"))


def test_signals_by_ids_index_provenance_validation_and_constructor_cleanup(tmp_path, monkeypatch) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", "cohort", Decimal("5000"))
    try:
        for s in (_signal(signal_id="wanted-b"), _signal(signal_id="wanted-a"), *[_signal(signal_id=f"u-{i:03d}") for i in range(50)]):
            ledger.record_signal(s)
        stmts: list[str] = []
        ledger.connection.set_trace_callback(stmts.append)
        assert tuple(s.signal_id for s in ledger.signals_by_ids(("wanted-b", "wanted-a"))) == ("wanted-a", "wanted-b")
        ledger.connection.set_trace_callback(None)
        assert any("WHERE signal_id IN" in s for s in stmts)
        plan = ledger.connection.execute("EXPLAIN QUERY PLAN SELECT * FROM signals WHERE signal_id IN (?, ?)", ("wanted-a", "wanted-b")).fetchall()
        assert any("SEARCH signals USING INDEX" in r[3] for r in plan)

        # Invalid signal provenance rejected cleanly.
        ledger.record_signal(_signal(signal_id="s-ep2", epoch_id="epoch-2"))
        ledger.record_signal(_signal(signal_id="s-p2", policy_id="policy-2"))
        for sids, msg in (((), "at least one signal"), (("missing",), "missing signal IDs"), (("wanted-a", "s-ep2"), "one epoch_id"), (("wanted-a", "s-p2"), "one policy_id")):
            with pytest.raises(ValueError, match=msg):
                ledger.stage_intent(_intent(intent_id="bad", signal_ids=sids, cohort_id="cohort"))

        # Unique signal_order enforced on intent_signals.
        ordered = _intent(intent_id="ord", signal_ids=("wanted-b", "wanted-a"), cohort_id="cohort")
        ledger.stage_intent(ordered)
        with pytest.raises(sqlite3.IntegrityError):
            with ledger.transaction() as c:
                c.execute("INSERT INTO intent_signals(intent_id, signal_id, signal_order) VALUES (?, ?, ?)", (ordered.intent_id, "u-000", 0))
    finally:
        ledger.close()

    # Constructor closes connection on init failure.
    class _Conn:
        closed = False
        row_factory = None
        def execute(self, *_a, **_kw): return None
        def close(self): self.closed = True

    tc = _Conn()
    monkeypatch.setattr(ledger_connection, "connect_sqlite", lambda *_a, **_kw: tc)
    monkeypatch.setattr(ledger_connection, "_read_schema_version", lambda *_a, **_kw: 3)
    monkeypatch.setattr(PortfolioLedger, "_initialize_cohort", lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        PortfolioLedger(tmp_path / "fail.db", "c", Decimal("5000"))
    assert tc.closed is True


def test_fill_replay_marking_conflicts_open_trimming_and_typed_reads(tmp_path) -> None:
    path = tmp_path / "p.db"
    session = date(2026, 8, 3)
    ts = datetime(2026, 8, 3, 22, tzinfo=UTC)
    intent, fill = _intent(), _fill()
    ledger = PortfolioLedger(path, intent.cohort_id, Decimal("5000"))
    try:
        ledger.record_signal(_signal())
        ledger.stage_intent(intent)
        s1 = ledger.apply_fill(intent, fill)
        summary1 = ledger._accounting_summary()

        # Missing mark fails closed without partial writes; duplicate mark idempotent; drift conflicts.
        with pytest.raises(MissingMarkError, match="AAPL"):
            ledger.mark(session, {}, "epoch-1", ts)
        assert ledger.connection.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0
        snap = ledger.mark(session, {"AAPL": _bar("AAPL", session, Decimal("105.00"))}, "epoch-1", ts)
        assert snap.net_equity == Decimal("5049.00")
        assert ledger.mark(session, {"AAPL": _bar("AAPL", session, Decimal("105.00"))}, "epoch-1", ts) == snap
        with pytest.raises(LedgerConflictError):
            ledger.mark(session, {"AAPL": _bar("AAPL", session, Decimal("104.00"))}, "epoch-1", ts)

        # Typed ordered reads & epoch filtering.
        assert isinstance(ledger.read_snapshots(epoch_id="epoch-1", valid_only=True)[0], AccountSnapshot)
        assert [f.fill_id for f in ledger.read_fills(epoch_id="epoch-1")] == ["fill-1"]
        assert ledger.read_fills(epoch_id="other") == []
        with ledger.transaction() as c:
            c.execute("INSERT INTO benchmark_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ("b1", "epoch-1", session.isoformat(), "SPY", "600.00", "total_return_adjusted", "alpaca", ts.isoformat(), 1, ""))
        obs = ledger.read_benchmark_observations(epoch_id="epoch-1")
        assert len(obs) == 1 and isinstance(obs[0], BenchmarkObservation) and obs[0].close == Decimal("600.00")
        post_mark_state = ledger.account_state()
        post_mark_summary = ledger._accounting_summary()
    finally:
        ledger.close()

    # Reopen fill replay is a true noop; price drift conflicts.
    reopened = PortfolioLedger(path, intent.cohort_id, Decimal("5000"))
    try:
        assert reopened.apply_fill(intent, fill) == post_mark_state and reopened._accounting_summary() == post_mark_summary
        with pytest.raises(LedgerConflictError, match="fills identity fill-1"):
            reopened.apply_fill(intent, Fill(**{**fill.__dict__, "fill_price": Decimal("100.11")}))
    finally:
        reopened.close()

    # T+1 open trimming allowed for next_session_open entries (<= requested), rejected for oversized or exits.
    trim_l = PortfolioLedger(tmp_path / "trim.db", "horizon_30d_size_5k", Decimal("5000"))
    try:
        trim_l.record_signal(_signal())
        e1 = _intent(intent_id="e1")
        trim_l.stage_intent(e1)
        trim_l.apply_fill(e1, _fill(fill_id="ft", intent_id="e1", quantity=7, slippage=Decimal("0.70")))
        assert trim_l.open_positions()[0]["quantity"] == 7
        e2 = _intent(intent_id="e2")
        trim_l.stage_intent(e2)
        with pytest.raises(ValueError, match="fill quantity does not match"):
            trim_l.apply_fill(e2, _fill(fill_id="fo", intent_id="e2", quantity=11))
        lot_id = str(trim_l.connection.execute("SELECT lot_id FROM lots WHERE open_qty > 0").fetchone()[0])
        ex = OrderIntent("ex1", ("signal-1",), "horizon_30d_size_5k", "sell", 7, datetime(2026, 8, 3, 21, tzinfo=UTC), date(2026, 8, 4), "next_session_open", "pending", None, None)
        trim_l.stage_exit_intent(ex, ((lot_id, 7),))
        with pytest.raises(ValueError, match="fill quantity does not match"):
            trim_l.apply_fill(ex, _fill(fill_id="fex", intent_id="ex1", side="sell", session=date(2026, 8, 4), quantity=5))
    finally:
        trim_l.close()


def test_multi_cohort_shared_db_isolation_and_regime_snapshot(tmp_path) -> None:
    db = GenerationDB.for_state_dir(tmp_path)
    ca = PortfolioLedger(db, "horizon_30d_size_5k", Decimal("5000.00"))
    cb = PortfolioLedger(db, "horizon_30d_size_10k", Decimal("10000.00"))
    session, ts, sig = date(2026, 8, 3), datetime(2026, 8, 3, 22, tzinfo=UTC), _signal()
    try:
        ca.record_signal_with_journal(sig, {"score": 0.85}, ts, {"eligible": True})
        cb.record_signal_with_journal(sig, {"score": 0.85}, ts, {"eligible": True})
        assert len(ca.read_signal_observations(epoch_id="epoch-1")) == 1
        ia, ib = _intent(intent_id="ia", cohort_id="horizon_30d_size_5k"), _intent(intent_id="ib", cohort_id="horizon_30d_size_10k")
        ca.stage_intent(ia)
        cb.stage_intent(ib)
        ca.apply_fill(ia, _fill(fill_id="fa", intent_id="ia"))
        cb.apply_fill(ib, _fill(fill_id="fb", intent_id="ib"))
        bar = _bar("AAPL", session, Decimal("105.00"))
        assert ca.mark(session, {"AAPL": bar}, "epoch-1", ts).net_equity == Decimal("5049.00")
        assert cb.mark(session, {"AAPL": bar}, "epoch-1", ts).net_equity == Decimal("10049.00")
        assert ca.connection.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 1 and db.check_integrity() is True
    finally:
        ca.close()
        cb.close()

    db.save_regime_snapshot({"regime": "calm", "vix_close": 14.5}, session=session, epoch_id="epoch-1", horizon="30d", execution_valid=True, staging_valid=True)
    db.save_regime_snapshot({"regime": "calm", "vix_close": 14.5}, session=session, epoch_id="epoch-1", horizon="30d", execution_valid=True, staging_valid=True)
    assert db.load_latest_regime()["regime"] == "calm" and not (tmp_path / "regime_snapshots.json").exists()

    with pytest.raises(ValueError, match="cohort_id is required"):
        PortfolioLedger.open_existing(db)
    ro_a = PortfolioLedger.open_existing(db, cohort_id="horizon_30d_size_5k")
    try:
        assert ro_a.opening_cash() == Decimal("5000.00") and len(ro_a.read_snapshots()) == 1
    finally:
        ro_a.close()
