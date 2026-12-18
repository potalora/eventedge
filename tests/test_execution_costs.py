from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tradingagents.strategies.execution import Fill, MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.execution.cost_model import PaperCostModel, validate_new_short_borrow_rate
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading_calendar import session_close

UTC = timezone.utc
SESSION = date(2026, 8, 3)
COHORT = "horizon_30d_size_5k"
OPEN_AT = datetime(2026, 8, 3, 13, 30, tzinfo=UTC)
RUN_AT = datetime(2026, 8, 3, 22, tzinfo=UTC)


def _signal(sid: str = "signal") -> SignalRecord:
    now = datetime(2026, 8, 1, 22, tzinfo=UTC)
    return SignalRecord(sid, "epoch", "policy", sid, "test", "AAPL", "short", now, now, date(2026, 8, 1), Decimal("100"), now, f"evidence-{sid}")


def _intent(side: str, iid: str | None = None) -> OrderIntent:
    return OrderIntent(iid or f"{side}-intent", ("signal",), COHORT, side, 10, datetime(2026, 8, 1, 22, tzinfo=UTC), SESSION, "next_session_open", "pending", None, None)


def _bar(close: str = "100", *, session: date = SESSION, captured: datetime = RUN_AT) -> MarketBar:
    v = Decimal(close)
    return MarketBar("AAPL", session, v, v, v, v, "fixture", captured, False)


def _stage_short(ledger: PortfolioLedger) -> OrderIntent:
    it = _intent("short")
    ledger.record_signal(_signal()); ledger.stage_intent(it)
    ledger.apply_fill(it, Fill("short-fill", it.intent_id, "short", SESSION, OPEN_AT, RUN_AT, Decimal("100"), Decimal("99.900"), 10, Decimal("1.0000"), Decimal("0"), Decimal("0")), borrow_rate=Decimal("0.01"))
    return it


def test_cost_model_slippage_and_config_validation():
    model = PaperCostModel()
    buy, cover, sell, short = (model.fill(_intent(s), Decimal("100"), OPEN_AT, RUN_AT) for s in ("buy", "cover", "sell", "short"))
    assert buy.fill_price == cover.fill_price == Decimal("100.100")
    assert sell.fill_price == short.fill_price == Decimal("99.900")
    assert buy.slippage == Decimal("1.0000") and buy.commission == buy.other_fees == Decimal("0.0000")
    assert buy.fill_id == model.fill(_intent("buy"), Decimal("100"), OPEN_AT, RUN_AT).fill_id
    for bad in ({"slippage_bps": "Infinity"}, {"commission_per_fill": "NaN"}, {"other_fee_per_fill": "-0.0001"}, {"existing_short_missing_borrow_rate": "Infinity"}):
        with pytest.raises(ValueError):
            PaperCostModel(bad)


def test_borrow_and_financing_idempotency_conflicts_and_audit_times(tmp_path):
    p1 = tmp_path / "l1.db"
    l1 = PortfolioLedger(p1, COHORT, Decimal("5000"))
    try:
        _stage_short(l1)
        borrow = l1.accrue_borrow(SESSION, {"AAPL": _bar()}, {"AAPL": Decimal("0.365")}, datetime(2026, 8, 3, 23, tzinfo=UTC))
        assert borrow.amount == Decimal("1.0000")
        assert l1.accrue_borrow(SESSION, {"AAPL": _bar()}, {"AAPL": Decimal("0.365")}, datetime(2026, 8, 3, 23, tzinfo=UTC)) == borrow
        fin = l1.accrue_financing(SESSION, Decimal("0.10"))
        assert fin.amount == Decimal("0.0000")
    finally:
        l1.close()
    r1 = PortfolioLedger(p1, COHORT, Decimal("5000"))
    try:
        assert r1.accrue_borrow(SESSION, {"AAPL": _bar()}, {"AAPL": Decimal("0.365")}, datetime(2026, 8, 3, 23, tzinfo=UTC)) == borrow
        assert r1.accrue_financing(SESSION, Decimal("0.10")) == fin and r1.account_state().cash == Decimal("5998.0000")
        assert r1.connection.execute("SELECT COUNT(*) FROM borrow_accruals").fetchone()[0] == 1
        assert r1.connection.execute("SELECT COUNT(*) FROM financing_accruals").fetchone()[0] == 1
    finally:
        r1.close()

    # Nonzero financing replay + conflict across restart + zero-rate short-circuit.
    p2 = tmp_path / "l2.db"
    l2 = PortfolioLedger(p2, COHORT, Decimal("500"))
    try:
        order = _intent("buy"); l2.record_signal(_signal()); l2.stage_intent(order)
        l2.apply_fill(order, PaperCostModel().fill(order, Decimal("100"), OPEN_AT, RUN_AT))
        ev = l2.accrue_financing(SESSION, Decimal("0.365"))
        assert ev.amount == Decimal("0.5010")
        cash_after = l2.account_state().cash
    finally:
        l2.close()
    r2 = PortfolioLedger(p2, COHORT, Decimal("500"))
    try:
        assert r2.accrue_financing(SESSION, Decimal("0.365")) == ev and r2.account_state().cash == cash_after
        assert r2.connection.execute("SELECT COUNT(*) FROM financing_accruals").fetchone()[0] == 1
        assert r2.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='financing'").fetchone()[0] == 1
        for bad_rate in (Decimal("0.364"), Decimal("0")):
            with pytest.raises(LedgerConflictError, match="conflicting financing accrual"):
                r2.accrue_financing(SESSION, bad_rate)
    finally:
        r2.close()

    l_zero = PortfolioLedger(tmp_path / "zero.db", COHORT, Decimal("500"))
    try:
        ze = l_zero.accrue_financing(SESSION, Decimal("0"))
        assert ze.amount == Decimal("0") and ze.flagged is False
        assert l_zero.connection.execute("SELECT COUNT(*) FROM financing_accruals").fetchone()[0] == 0
        assert l_zero.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='financing'").fetchone()[0] == 0
    finally:
        l_zero.close()

    # Default audit time uses XNYS regular & early closes.
    for day in (SESSION, date(2026, 11, 27)):
        ld = PortfolioLedger(tmp_path / f"d_{day}.db", COHORT, Decimal("5000"))
        try:
            ld.accrue_financing(day, Decimal("0.10"))
            ts = datetime.fromisoformat(ld.connection.execute("SELECT effective_at FROM cash_events WHERE event_type='financing'").fetchone()[0])
            assert ts.tzinfo is not None and ts == session_close(day)
        finally:
            ld.close()


def test_short_borrow_fallback_rejections_and_stale_mark_guard(tmp_path):
    l1 = PortfolioLedger(tmp_path / "fb1.db", COHORT, Decimal("5000"))
    try:
        _stage_short(l1)
        ev = l1.accrue_borrow(SESSION, {"AAPL": _bar()}, {"AAPL": None}, datetime(2026, 8, 3, 23, tzinfo=UTC))
        assert ev.amount == Decimal("0.8219") and ev.flagged is True
        assert tuple(l1.connection.execute("SELECT flagged, annual_rate FROM borrow_accruals").fetchone()) == (1, "0.30")
    finally:
        l1.close()

    with pytest.raises(ValueError, match="missing borrow rate"):
        validate_new_short_borrow_rate(None, Decimal("0.05"))
    with pytest.raises(ValueError, match="exceeds"):
        validate_new_short_borrow_rate(Decimal("0.051"), Decimal("0.05"))
    assert validate_new_short_borrow_rate(Decimal("0.05"), Decimal("0.05")) == Decimal("0.05")

    for rate, msg in ((None, "missing borrow rate"), (Decimal("NaN"), "invalid borrow rate"), (Decimal("0.051"), "exceeds")):
        lb = PortfolioLedger(tmp_path / f"bad_{msg}.db", COHORT, Decimal("5000"))
        try:
            it = _intent("short"); lb.record_signal(_signal()); lb.stage_intent(it)
            with pytest.raises(ValueError, match=msg):
                lb.apply_fill(it, PaperCostModel().fill(it, Decimal("100"), OPEN_AT, RUN_AT), borrow_rate=rate)
            assert lb.connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        finally:
            lb.close()

    with pytest.raises(ValueError, match="invalid paper ledger config"):
        PortfolioLedger(tmp_path / "bad_cfg.db", COHORT, Decimal("5000"), short_selling_config={"borrow_cost_reject_above": "Infinity"})

    l2 = PortfolioLedger(tmp_path / "fb2.db", COHORT, Decimal("5000"), paper_ledger_config={"existing_short_missing_borrow_rate": "0.365"})
    try:
        _stage_short(l2)
        cutoff = datetime(2026, 8, 3, 23, tzinfo=UTC)
        assert l2.accrue_borrow(SESSION, {"AAPL": _bar()}, {"AAPL": None}, cutoff).amount == Decimal("1.0000")
        stale = _bar(session=date(2026, 8, 4), captured=cutoff - timedelta(hours=24, seconds=1))
        with pytest.raises(ValueError, match="stale"):
            l2.accrue_borrow(date(2026, 8, 4), {"AAPL": stale}, {"AAPL": None}, cutoff)
    finally:
        l2.close()
