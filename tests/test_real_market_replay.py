"""End-to-end market replay tests using genuine captured 1-year OHLCV & corporate actions."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.execution import Fill, OrderIntent, SignalRecord, stable_id
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.price_source import AlpacaCorporateActionsSource, AlpacaSIPPriceSource
from tradingagents.strategies.orchestration.operational_report import check_session_invariants
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close, session_open

COHORT = "horizon_3m_size_100k"
EPOCH = "epoch-real-tape"
_ET = ZoneInfo("America/New_York")
_REAL_PROVIDER_LIMITS = dict(request_policy.PROVIDER_LIMITS)
_EXEC_CFG = {"execution": {"mode": "paper"}, "paper_ledger": {"benchmark_symbols": ["SPY"]}}


def _after_close(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 17, 0, tzinfo=_ET).astimezone(timezone.utc)


def _stage_entry(ledger: PortfolioLedger, *, ticker: str, qty: int, signal_day: date, ref_price: Decimal, tag: str) -> tuple[str, str]:
    sig_id = stable_id("sig", COHORT, ticker, tag)
    close = session_close(signal_day)
    ledger.record_signal(SignalRecord(sig_id, EPOCH, "policy-3m", stable_id("ev", ticker, tag), "earnings_call", ticker, "long", close, close, signal_day, ref_price, close, stable_id("hash", ticker, tag)))
    intent_id = stable_id("int", COHORT, ticker, tag)
    ledger.stage_intent(OrderIntent(intent_id, (sig_id,), COHORT, "buy", qty, close, next_session(signal_day), "next_session_open", "pending", None, None))
    return sig_id, intent_id


def _ensure_resting_stops(ledger: PortfolioLedger, day: date) -> None:
    rows = ledger.connection.execute(
        """SELECT l.lot_id, l.open_qty, l.entry_price,
                  (SELECT isg.signal_id FROM fills f JOIN intent_signals isg ON isg.intent_id=f.intent_id WHERE f.fill_id=l.fill_id LIMIT 1) AS signal_id,
                  COALESCE((SELECT SUM(el.quantity) FROM exit_intent_lots el JOIN order_intents o ON o.intent_id=el.intent_id WHERE el.lot_id=l.lot_id AND o.status='pending'), 0) AS covered_qty
           FROM lots l WHERE l.cohort_id=? AND l.open_qty>0""",
        (COHORT,),
    ).fetchall()
    for row in rows:
        uncovered = int(row["open_qty"]) - int(row["covered_qty"])
        if uncovered <= 0:
            continue
        lot_id, stop_px = str(row["lot_id"]), (Decimal(str(row["entry_price"])) * Decimal("0.50")).quantize(Decimal("0.0001"))
        ledger.stage_exit_intent(OrderIntent(stable_id("stop", COHORT, lot_id, day.isoformat()), (str(row["signal_id"]),), COHORT, "sell", uncovered, session_close(day), next_session(day), "resting_stop", "pending", stop_px, None), ((lot_id, uncovered),))


def _run_session(ledger: PortfolioLedger, day: date, cache_dir: Path) -> object:
    proc = _after_close(day)
    with RealWireReplay(session_date=day.isoformat(), now=proc, cache_dir=cache_dir) as replay:
        assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
        price_src = AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(), actions_source=AlpacaCorporateActionsSource(now=lambda: proc), now=lambda: proc)
        res = SessionExecutor(ledger, _EXEC_CFG).execute_open_and_mark(day, EPOCH, price_src, {}, proc)
        assert res.valid and res.snapshot is not None and any("data.alpaca.markets/v2/stocks/bars" in u for _, u in replay.requests)
        _ensure_resting_stops(ledger, day)
        assert check_session_invariants(ledger.connection, session=day.isoformat(), epoch_id=EPOCH, cohorts=(COHORT,), staged_cohorts=(COHORT,), strict_ledger=True) == []
        return res


@pytest.mark.parametrize(("ticker", "qty", "sig_day", "fill_day", "split_day", "next_day", "ref", "ratio"), [
    ("XLE", 10, date(2025, 12, 3), date(2025, 12, 4), date(2025, 12, 5), date(2025, 12, 8), Decimal("91.83"), 2),
    ("CRWD", 5, date(2026, 6, 30), date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 6), Decimal("763.14"), 4),
])
def test_real_market_replay_forward_splits_xle_and_crwd(tmp_path: Path, ticker, qty, sig_day, fill_day, split_day, next_day, ref, ratio) -> None:
    ledger = PortfolioLedger(tmp_path / f"{ticker.lower()}.db", COHORT, Decimal("100000"))
    try:
        _stage_entry(ledger, ticker=ticker, qty=qty, signal_day=sig_day, ref_price=ref, tag=ticker.lower())
        _run_session(ledger, fill_day, tmp_path / "yf")
        before = ledger.connection.execute("SELECT open_qty, entry_price FROM lots WHERE ticker=?", (ticker,)).fetchone()
        assert int(before["open_qty"]) == qty
        _run_session(ledger, split_day, tmp_path / "yf")
        after = ledger.connection.execute("SELECT open_qty, entry_price FROM lots WHERE ticker=?", (ticker,)).fetchone()
        assert int(after["open_qty"]) == qty * ratio and Decimal(after["entry_price"]) == Decimal(before["entry_price"]) / Decimal(str(ratio))
        _run_session(ledger, next_day, tmp_path / "yf")
    finally:
        ledger.close()


@pytest.mark.parametrize(("ticker", "signal_day", "fill_day", "split_day", "fill_price", "held_qty", "expected_whole"), [
    ("WEAT", date(2025, 11, 21), date(2025, 11, 24), date(2025, 11, 25), Decimal("4.15"), 13, 2),
    ("AGL", date(2026, 3, 27), date(2026, 3, 30), date(2026, 3, 31), Decimal("0.3939"), 60, 2),
])
def test_real_market_replay_reverse_splits_trigger_split_cash_in_lieu(tmp_path: Path, ticker, signal_day, fill_day, split_day, fill_price, held_qty, expected_whole) -> None:
    ledger = PortfolioLedger(tmp_path / f"{ticker.lower()}.db", COHORT, Decimal("100000"))
    try:
        _, iid = _stage_entry(ledger, ticker=ticker, qty=held_qty, signal_day=signal_day, ref_price=fill_price, tag=ticker.lower())
        it = ledger.intent(iid)
        ledger.apply_fill(it, Fill(stable_id("fill", COHORT, ticker, ticker.lower()), it.intent_id, "buy", fill_day, session_open(fill_day), session_close(fill_day), fill_price, fill_price, held_qty, Decimal("0"), Decimal("0"), Decimal("0")))
        _run_session(ledger, fill_day, tmp_path / "yf")
        assert int(ledger.connection.execute("SELECT open_qty FROM lots WHERE ticker=?", (ticker,)).fetchone()["open_qty"]) == held_qty
        _run_session(ledger, split_day, tmp_path / "yf")
        assert int(ledger.connection.execute("SELECT open_qty FROM lots WHERE ticker=?", (ticker,)).fetchone()["open_qty"]) == expected_whole
        cil = ledger.connection.execute("SELECT amount, session FROM cash_events WHERE event_type='split_cash_in_lieu'").fetchall()
        assert len(cil) == 1 and cil[0]["session"] == split_day.isoformat() and Decimal(cil[0]["amount"]) > Decimal("0")
        _run_session(ledger, next_session(split_day), tmp_path / "yf")
    finally:
        ledger.close()


def test_real_market_replay_cash_dividend_and_multi_session_lifecycle(tmp_path: Path) -> None:
    l_div = PortfolioLedger(tmp_path / "aapl_div.db", COHORT, Decimal("100000"))
    try:
        _stage_entry(l_div, ticker="AAPL", qty=20, signal_day=date(2025, 11, 6), ref_price=Decimal("269.79"), tag="aapl_div")
        cash0 = _run_session(l_div, date(2025, 11, 7), tmp_path / "yf").snapshot.cash
        assert _run_session(l_div, date(2025, 11, 10), tmp_path / "yf").snapshot.cash == cash0
        assert l_div.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='dividend'").fetchone()[0] == 0
        _run_session(l_div, date(2025, 11, 11), tmp_path / "yf")
        assert _run_session(l_div, date(2025, 11, 12), tmp_path / "yf").snapshot.cash == cash0
        r_pay = _run_session(l_div, date(2025, 11, 13), tmp_path / "yf")
        divs = l_div.connection.execute("SELECT session, amount FROM cash_events WHERE event_type='dividend'").fetchall()
        assert len(divs) == 1 and divs[0]["session"] == "2025-11-13" and Decimal(divs[0]["amount"]) == Decimal("5.2000")
        assert r_pay.snapshot.cash == cash0 + Decimal("5.2000")
    finally:
        l_div.close()

    l_multi = PortfolioLedger(tmp_path / "multi.db", COHORT, Decimal("100000"))
    try:
        sig_aapl, _ = _stage_entry(l_multi, ticker="AAPL", qty=10, signal_day=date(2026, 11, 30), ref_price=Decimal("354.00"), tag="m_aapl")
        _stage_entry(l_multi, ticker="LMT", qty=5, signal_day=date(2026, 11, 30), ref_price=Decimal("610.65"), tag="m_lmt")
        _stage_entry(l_multi, ticker="MDLN", qty=20, signal_day=date(2026, 11, 30), ref_price=Decimal("40.24"), tag="m_mdln")
        sessions = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)]
        _run_session(l_multi, sessions[0], tmp_path / "yf")
        open_lots = l_multi.connection.execute("SELECT lot_id, ticker, open_qty FROM lots WHERE open_qty>0 ORDER BY ticker").fetchall()
        assert [(r["ticker"], int(r["open_qty"])) for r in open_lots] == [("AAPL", 10), ("LMT", 5), ("MDLN", 20)]
        _run_session(l_multi, sessions[1], tmp_path / "yf")
        aapl_lot = str(next(r["lot_id"] for r in open_lots if r["ticker"] == "AAPL"))
        for sr in l_multi.connection.execute("SELECT o.intent_id FROM order_intents o JOIN exit_intent_lots el ON el.intent_id=o.intent_id WHERE el.lot_id=? AND o.status='pending' AND o.price_rule='resting_stop'", (aapl_lot,)).fetchall():
            l_multi.cancel_intent(str(sr["intent_id"]), session_close(sessions[1]), "superseded_by_exit")
        l_multi.stage_exit_intent(OrderIntent(stable_id("exit", COHORT, "AAPL", "m_aapl"), (sig_aapl,), COHORT, "sell", 10, session_close(sessions[1]), sessions[2], "next_session_open", "pending", None, None), ((aapl_lot, 10),))
        _run_session(l_multi, sessions[2], tmp_path / "yf")
        _run_session(l_multi, sessions[3], tmp_path / "yf")
        assert [(r["ticker"], int(r["open_qty"])) for r in l_multi.connection.execute("SELECT ticker, open_qty FROM lots WHERE open_qty>0 ORDER BY ticker")] == [("LMT", 5), ("MDLN", 20)]
        assert l_multi.connection.execute("SELECT COUNT(*) FROM account_snapshots WHERE valid=1").fetchone()[0] == 4
        assert previous_session(sessions[1]) == sessions[0]
    finally:
        l_multi.close()
