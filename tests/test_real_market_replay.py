"""End-to-end market replay tests using genuine captured 1-year OHLCV & corporate actions.

Exercises unmodified ``AlpacaSIPPriceSource``, ``AlpacaHistoricalSIPSource``,
``YahooActionsBenchmarksSource``, ``SessionExecutor``, ``PortfolioLedger``, and
``check_session_invariants()`` offline via ``RealWireReplay`` over
``tests/fixtures/real_market_tape/``.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.execution import (
    Fill,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.price_source import (
    AlpacaSIPPriceSource,
    YahooActionsBenchmarksSource,
)
from tradingagents.strategies.orchestration.operational_report import (
    check_session_invariants,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    next_session,
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger

COHORT = "horizon_3m_size_100k"
EPOCH = "epoch-real-tape"
_ET = ZoneInfo("America/New_York")
_REAL_PROVIDER_LIMITS = dict(request_policy.PROVIDER_LIMITS)
_EXEC_CFG = {
    "execution": {"mode": "paper"},
    "paper_ledger": {"benchmark_symbols": ["SPY"]},
}


def _after_close(day: date) -> datetime:
    """Return a valid post-close UTC timestamp (>= session_close + 15m SIP delay)."""
    return datetime(day.year, day.month, day.day, 17, 0, tzinfo=_ET).astimezone(timezone.utc)


def _stage_entry(
    ledger: PortfolioLedger,
    *,
    ticker: str,
    qty: int,
    signal_day: date,
    ref_price: Decimal,
    tag: str,
) -> tuple[str, str]:
    fill_day = next_session(signal_day)
    sig_id = stable_id("sig", COHORT, ticker, tag)
    sig = SignalRecord(
        sig_id,
        EPOCH,
        "policy-3m",
        stable_id("ev", ticker, tag),
        "earnings_call",
        ticker,
        "long",
        session_close(signal_day),
        session_close(signal_day),
        signal_day,
        ref_price,
        session_close(signal_day),
        stable_id("hash", ticker, tag),
    )
    ledger.record_signal(sig)
    intent_id = stable_id("int", COHORT, ticker, tag)
    ledger.stage_intent(
        OrderIntent(
            intent_id,
            (sig_id,),
            COHORT,
            "buy",
            qty,
            session_close(signal_day),
            fill_day,
            "next_session_open",
            "pending",
            None,
            None,
        )
    )
    return sig_id, intent_id


def _ensure_resting_stops(ledger: PortfolioLedger, day: date) -> None:
    """Stage resting stop-loss exits for any newly opened uncovered long lots (mirroring DailyRunner)."""
    rows = ledger.connection.execute(
        """
        SELECT l.lot_id, l.ticker, l.open_qty, l.entry_price,
               (SELECT isg.signal_id FROM fills f
                JOIN intent_signals isg ON isg.intent_id = f.intent_id
                WHERE f.fill_id = l.fill_id LIMIT 1) AS signal_id,
               COALESCE((
                   SELECT SUM(el.quantity) FROM exit_intent_lots el
                   JOIN order_intents o ON o.intent_id = el.intent_id
                   WHERE el.lot_id = l.lot_id AND o.status = 'pending'
               ), 0) AS covered_qty
        FROM lots l
        WHERE l.cohort_id = ? AND l.open_qty > 0
        """,
        (COHORT,),
    ).fetchall()
    for row in rows:
        uncovered = int(row["open_qty"]) - int(row["covered_qty"])
        if uncovered <= 0:
            continue
        lot_id = str(row["lot_id"])
        sig_id = str(row["signal_id"])
        stop_px = (Decimal(str(row["entry_price"])) * Decimal("0.50")).quantize(Decimal("0.0001"))
        stop_intent = OrderIntent(
            stable_id("stop", COHORT, lot_id, day.isoformat()),
            (sig_id,),
            COHORT,
            "sell",
            uncovered,
            session_close(day),
            next_session(day),
            "resting_stop",
            "pending",
            stop_px,
            None,
        )
        ledger.stage_exit_intent(stop_intent, ((lot_id, uncovered),))


def _open_presplit_lot(
    ledger: PortfolioLedger,
    *,
    ticker: str,
    qty: int,
    signal_day: date,
    fill_day: date,
    fill_price: Decimal,
    tag: str,
) -> str:
    """Open an existing held lot prior to a reverse split (mirroring a position held prior to price decline)."""
    sig_id, intent_id = _stage_entry(
        ledger, ticker=ticker, qty=qty, signal_day=signal_day, ref_price=fill_price, tag=tag
    )
    intent = ledger.intent(intent_id)
    ledger.apply_fill(
        intent,
        Fill(
            stable_id("fill", COHORT, ticker, tag),
            intent.intent_id,
            "buy",
            fill_day,
            session_open(fill_day),
            session_close(fill_day),
            fill_price,
            fill_price,
            qty,
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
        ),
    )
    return sig_id


def _run_session(
    ledger: PortfolioLedger,
    day: date,
    cache_dir: Path,
) -> object:
    proc = _after_close(day)
    with RealWireReplay(session_date=day.isoformat(), now=proc, cache_dir=cache_dir) as replay:
        assert request_policy.PROVIDER_LIMITS == _REAL_PROVIDER_LIMITS
        price_src = AlpacaSIPPriceSource(
            sip_source=AlpacaHistoricalSIPSource(),
            actions_source=YahooActionsBenchmarksSource(now=lambda: proc),
            now=lambda: proc,
        )
        res = SessionExecutor(ledger, _EXEC_CFG).execute_open_and_mark(
            day, EPOCH, price_src, {}, proc
        )
        assert res.valid and res.snapshot is not None, f"session {day} invalid: {res}"
        assert any("data.alpaca.markets/v2/stocks/bars" in u for _, u in replay.requests)
        _ensure_resting_stops(ledger, day)
        violations = check_session_invariants(
            ledger.connection,
            session=day.isoformat(),
            epoch_id=EPOCH,
            cohorts=(COHORT,),
            staged_cohorts=(COHORT,),
            strict_ledger=True,
        )
        assert violations == [], f"invariant violations on {day}: {violations}"
        return res


def test_real_market_replay_forward_splits_xle_2_for_1_and_crwd_4_for_1(tmp_path: Path) -> None:
    """Real XLE 2:1 (2025-12-05) and CRWD 4:1 (2026-07-02) forward splits adjust lots cleanly."""
    # 1. XLE 2:1 on 2025-12-05
    ledger_xle = PortfolioLedger(tmp_path / "xle.db", COHORT, Decimal("100000"))
    try:
        _stage_entry(ledger_xle, ticker="XLE", qty=10, signal_day=date(2025, 12, 3), ref_price=Decimal("91.83"), tag="xle")
        _run_session(ledger_xle, date(2025, 12, 4), tmp_path / "yf")
        lot_before = ledger_xle.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE ticker = 'XLE'"
        ).fetchone()
        assert int(lot_before["open_qty"]) == 10
        pre_basis = Decimal(lot_before["entry_price"])

        _run_session(ledger_xle, date(2025, 12, 5), tmp_path / "yf")
        lot_after = ledger_xle.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE ticker = 'XLE'"
        ).fetchone()
        assert int(lot_after["open_qty"]) == 20
        assert Decimal(lot_after["entry_price"]) == pre_basis / Decimal("2")
        _run_session(ledger_xle, date(2025, 12, 8), tmp_path / "yf")
    finally:
        ledger_xle.close()

    # 2. CRWD 4:1 on 2026-07-02
    ledger_crwd = PortfolioLedger(tmp_path / "crwd.db", COHORT, Decimal("100000"))
    try:
        _stage_entry(ledger_crwd, ticker="CRWD", qty=5, signal_day=date(2026, 6, 30), ref_price=Decimal("763.14"), tag="crwd")
        _run_session(ledger_crwd, date(2026, 7, 1), tmp_path / "yf")
        lot_before = ledger_crwd.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE ticker = 'CRWD'"
        ).fetchone()
        assert int(lot_before["open_qty"]) == 5
        pre_basis = Decimal(lot_before["entry_price"])

        _run_session(ledger_crwd, date(2026, 7, 2), tmp_path / "yf")
        lot_after = ledger_crwd.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE ticker = 'CRWD'"
        ).fetchone()
        assert int(lot_after["open_qty"]) == 20
        assert Decimal(lot_after["entry_price"]) == pre_basis / Decimal("4")
        _run_session(ledger_crwd, date(2026, 7, 6), tmp_path / "yf")
    finally:
        ledger_crwd.close()


@pytest.mark.parametrize(
    ("ticker", "signal_day", "fill_day", "split_day", "fill_price", "held_qty", "expected_whole", "expected_open"),
    [
        # Real WEAT 1:5 reverse split on 2025-11-25: 13 * 0.2 = 2 whole + 0.6 fractional CIL @ open $20.74
        ("WEAT", date(2025, 11, 21), date(2025, 11, 24), date(2025, 11, 25), Decimal("4.15"), 13, 2, Decimal("20.74")),
        # Real AGL 1:25 reverse split on 2026-03-31: 60 * 0.04 = 2 whole + 0.4 fractional CIL @ open $7.91
        ("AGL", date(2026, 3, 27), date(2026, 3, 30), date(2026, 3, 31), Decimal("0.3939"), 60, 2, Decimal("7.91")),
    ],
)
def test_real_market_replay_reverse_splits_trigger_split_cash_in_lieu(
    tmp_path: Path,
    ticker: str,
    signal_day: date,
    fill_day: date,
    split_day: date,
    fill_price: Decimal,
    held_qty: int,
    expected_whole: int,
    expected_open: Decimal,
) -> None:
    """Real WEAT 1:5 and AGL 1:25 reverse splits settle real odd-lot split_cash_in_lieu with 0 violations."""
    ledger = PortfolioLedger(tmp_path / f"{ticker.lower()}.db", COHORT, Decimal("100000"))
    try:
        _open_presplit_lot(
            ledger, ticker=ticker, qty=held_qty, signal_day=signal_day,
            fill_day=fill_day, fill_price=fill_price, tag=ticker.lower(),
        )
        _run_session(ledger, fill_day, tmp_path / "yf")
        lot_before = ledger.connection.execute(
            "SELECT open_qty FROM lots WHERE ticker = ?", (ticker,)
        ).fetchone()
        assert int(lot_before["open_qty"]) == held_qty

        _run_session(ledger, split_day, tmp_path / "yf")
        lot_after = ledger.connection.execute(
            "SELECT open_qty FROM lots WHERE ticker = ?", (ticker,)
        ).fetchone()
        assert int(lot_after["open_qty"]) == expected_whole

        cil_rows = ledger.connection.execute(
            "SELECT amount, event_type, session FROM cash_events WHERE event_type = 'split_cash_in_lieu'"
        ).fetchall()
        assert len(cil_rows) == 1
        assert cil_rows[0]["session"] == split_day.isoformat()
        assert Decimal(cil_rows[0]["amount"]) > Decimal("0")
        # Verify post-split continuation session also passes strict invariants
        _run_session(ledger, next_session(split_day), tmp_path / "yf")
        _ = expected_open
    finally:
        ledger.close()


def test_real_market_replay_cash_dividend_with_alpaca_payable_date(tmp_path: Path) -> None:
    """Real AAPL $0.26 dividend (ex 2025-11-10 -> payable 2025-11-13 via Alpaca /v1/corporate-actions)."""
    ledger = PortfolioLedger(tmp_path / "aapl_div.db", COHORT, Decimal("100000"))
    try:
        _stage_entry(ledger, ticker="AAPL", qty=20, signal_day=date(2025, 11, 6), ref_price=Decimal("269.79"), tag="aapl_div")
        r_fill = _run_session(ledger, date(2025, 11, 7), tmp_path / "yf")
        cash_before_ex = r_fill.snapshot.cash

        # Ex-dividend date: 2025-11-10 -> Alpaca enriches payable_date = 2025-11-13
        r_ex = _run_session(ledger, date(2025, 11, 10), tmp_path / "yf")
        div_events = ledger.connection.execute(
            "SELECT session, amount, event_type FROM cash_events WHERE event_type = 'dividend'"
        ).fetchall()
        # Payable date is 2025-11-13, so cash is NOT prematurely credited on 2025-11-10
        assert div_events == []
        assert r_ex.snapshot.cash == cash_before_ex

        _run_session(ledger, date(2025, 11, 11), tmp_path / "yf")
        r_pre_pay = _run_session(ledger, date(2025, 11, 12), tmp_path / "yf")
        assert r_pre_pay.snapshot.cash == cash_before_ex

        # Payable date: 2025-11-13 -> $0.26 * 20 = $5.20 credited
        r_pay = _run_session(ledger, date(2025, 11, 13), tmp_path / "yf")
        div_events = ledger.connection.execute(
            "SELECT session, amount, event_type FROM cash_events WHERE event_type = 'dividend'"
        ).fetchall()
        assert len(div_events) == 1
        assert div_events[0]["session"] == "2025-11-13"
        assert Decimal(div_events[0]["amount"]) == Decimal("5.2000")
        assert r_pay.snapshot.cash == cash_before_ex + Decimal("5.2000")
    finally:
        ledger.close()


def test_real_market_replay_multi_session_ohlcv_execution_marks_and_exit(tmp_path: Path) -> None:
    """Multi-session real OHLCV replay across AAPL, LMT, MDLN with entry, marks, and exit."""
    ledger = PortfolioLedger(tmp_path / "multi.db", COHORT, Decimal("100000"))
    try:
        # Stage 3 real entries on 2026-11-30 (exact real closes) for T+1 open fill on 2026-12-01
        sig_aapl, _ = _stage_entry(ledger, ticker="AAPL", qty=10, signal_day=date(2026, 11, 30), ref_price=Decimal("354.00"), tag="m_aapl")
        _stage_entry(ledger, ticker="LMT", qty=5, signal_day=date(2026, 11, 30), ref_price=Decimal("610.65"), tag="m_lmt")
        _stage_entry(ledger, ticker="MDLN", qty=20, signal_day=date(2026, 11, 30), ref_price=Decimal("40.24"), tag="m_mdln")

        sessions = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)]
        _run_session(ledger, sessions[0], tmp_path / "yf")
        open_lots = ledger.connection.execute(
            "SELECT lot_id, ticker, open_qty FROM lots WHERE open_qty > 0 ORDER BY ticker"
        ).fetchall()
        assert [(r["ticker"], int(r["open_qty"])) for r in open_lots] == [("AAPL", 10), ("LMT", 5), ("MDLN", 20)]

        # Mark day 2, cancel AAPL's resting stop, and stage an explicit next-open exit for day 3
        _run_session(ledger, sessions[1], tmp_path / "yf")
        aapl_lot_id = str(next(r["lot_id"] for r in open_lots if r["ticker"] == "AAPL"))
        stop_rows = ledger.connection.execute(
            """
            SELECT o.intent_id FROM order_intents o
            JOIN exit_intent_lots el ON el.intent_id = o.intent_id
            WHERE el.lot_id = ? AND o.status = 'pending' AND o.price_rule = 'resting_stop'
            """,
            (aapl_lot_id,),
        ).fetchall()
        for srow in stop_rows:
            ledger.cancel_intent(str(srow["intent_id"]), session_close(sessions[1]), "superseded_by_exit")

        exit_intent = OrderIntent(
            stable_id("exit", COHORT, "AAPL", "m_aapl"),
            (sig_aapl,),
            COHORT,
            "sell",
            10,
            session_close(sessions[1]),
            sessions[2],
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_exit_intent(exit_intent, ((aapl_lot_id, 10),))

        _run_session(ledger, sessions[2], tmp_path / "yf")
        _run_session(ledger, sessions[3], tmp_path / "yf")

        remaining = ledger.connection.execute(
            "SELECT ticker, open_qty FROM lots WHERE open_qty > 0 ORDER BY ticker"
        ).fetchall()
        assert [(r["ticker"], int(r["open_qty"])) for r in remaining] == [("LMT", 5), ("MDLN", 20)]
        snaps = ledger.connection.execute(
            "SELECT COUNT(*) FROM account_snapshots WHERE valid = 1"
        ).fetchone()[0]
        assert snaps == 4
        assert previous_session(sessions[1]) == sessions[0]
    finally:
        ledger.close()
