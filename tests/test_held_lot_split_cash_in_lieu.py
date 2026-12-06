"""Behavioral regression tests for held-lot fractional split cash-in-lieu settlement."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json
import pytest

from tests.conftest import deny_live_sockets
from tests.test_session_executor import FakePriceSource
from tradingagents.strategies.execution import (
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import quantize_cash
from tradingagents.strategies.orchestration.operational_report import (
    check_session_invariants,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    session_close,
    session_open,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger

COHORT = "horizon_30d_size_5k"
EPOCH = "epoch-cil"
THU = date(2026, 7, 30)
FRI = date(2026, 7, 31)
MON = date(2026, 8, 3)
TUE = date(2026, 8, 4)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _bar(ticker: str, day: date, open_px: str, close_px: str | None = None) -> MarketBar:
    op = Decimal(open_px)
    cl = Decimal(close_px if close_px is not None else open_px)
    hi = max(op, cl)
    lo = min(op, cl)
    return MarketBar(ticker, day, op, hi, lo, cl, "alpaca_sip", session_close(day), False)


def _open_lot(
    ledger: PortfolioLedger,
    *,
    ticker: str = "SMCP",
    qty: int = 3,
    price: str = "100",
    direction: str = "long",
    ref_day: date = THU,
    fill_day: date = FRI,
    tag: str = "entry",
    with_stop: str | None = None,
) -> tuple[str, str, OrderIntent | None]:
    sig_id = stable_id("sig", COHORT, ticker, direction, tag)
    sig = SignalRecord(
        sig_id,
        EPOCH,
        "policy-30d",
        stable_id("ev", ticker, tag),
        "earnings_call",
        ticker,
        direction,
        session_close(ref_day),
        session_close(ref_day),
        ref_day,
        Decimal(price),
        session_close(ref_day),
        stable_id("hash", ticker, tag),
    )
    ledger.record_signal(sig)
    side = "buy" if direction == "long" else "short"
    intent = OrderIntent(
        stable_id("int", COHORT, ticker, tag),
        (sig_id,),
        COHORT,
        side,
        qty,
        session_close(ref_day),
        fill_day,
        "next_session_open",
        "pending",
        None,
        None,
    )
    ledger.stage_intent(intent)
    px = Decimal(price)
    ledger.apply_fill(
        intent,
        Fill(
            stable_id("fill", COHORT, ticker, tag),
            intent.intent_id,
            side,
            fill_day,
            session_open(fill_day),
            session_close(fill_day),
            px,
            px,
            qty,
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
        ),
        borrow_rate=Decimal("0.02") if direction == "short" else None,
    )
    lot_id = str(
        ledger.connection.execute(
            "SELECT lot_id FROM lots WHERE fill_id = ?",
            (stable_id("fill", COHORT, ticker, tag),),
        ).fetchone()["lot_id"]
    )
    stop_intent: OrderIntent | None = None
    if with_stop is not None:
        exit_side = "sell" if direction == "long" else "cover"
        stop_intent = OrderIntent(
            stable_id("stop", COHORT, ticker, tag),
            (sig_id,),
            COHORT,
            exit_side,
            qty,
            session_close(fill_day),
            MON,
            "resting_stop",
            "pending",
            Decimal(with_stop),
            None,
        )
        ledger.stage_exit_intent(stop_intent, ((lot_id, qty),))
    return lot_id, sig_id, stop_intent


def _split(
    aid: str,
    ticker: str,
    day: date,
    ratio: str | Decimal,
    fetched: datetime | None = None,
) -> CorporateAction:
    return CorporateAction(
        aid,
        ticker,
        day,
        "split",
        ratio if isinstance(ratio, Decimal) else Decimal(ratio),
        None,
        "yfinance",
        fetched or session_close(day),
        True,
    )


def _check_clean(ledger: PortfolioLedger, day: date, *, staged: bool = True) -> None:
    violations = check_session_invariants(
        ledger.connection,
        session=day.isoformat(),
        epoch_id=EPOCH,
        cohorts=(COHORT,),
        staged_cohorts=(COHORT,) if staged else (),
        strict_ledger=True,
    )
    assert violations == [], f"unexpected invariant violations: {violations}"


def test_long_odd_lot_reverse_split_settles_cash_in_lieu_and_adjusts_stop(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        lot_id, _, stop = _open_lot(ledger, qty=3, price="100", with_stop="92")
        assert stop is not None
        # 1:2 reverse split: 3 -> 1 whole share + 0.5 remainder @ open $220 (post-split basis $200).
        split = _split("rev-1-2", "SMCP", MON, "0.5")
        src = FakePriceSource(
            bars={("SMCP", MON): _bar("SMCP", MON, "220", "220")},
            actions=[split],
        )
        cfg = {"execution": {"mode": "paper"}, "paper_ledger": {"benchmark_symbols": ["SPY"]}}
        proc = datetime(2026, 8, 3, 22, tzinfo=session_close(MON).tzinfo)
        res = SessionExecutor(ledger, cfg).execute_open_and_mark(
            MON, EPOCH, src, {}, proc
        )
        assert res.valid and res.snapshot is not None
        lot = ledger.connection.execute(
            "SELECT original_qty, open_qty, entry_price FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert (int(lot["original_qty"]), int(lot["open_qty"])) == (1, 1)
        assert Decimal(lot["entry_price"]) == Decimal("200")
        # Cash: 5000 - 300 + 0.5 * 220 = 4810; LMV: 1 * 220 = 220; Net equity: 5030 (exact: 4700 + 1.5*220).
        assert res.snapshot.cash == Decimal("4810.0000")
        assert res.snapshot.long_market_value == Decimal("220")
        assert res.snapshot.net_equity == Decimal("5030.0000")
        assert res.snapshot.realized_pnl == Decimal("10.0000")  # (220 - 200) * 0.5
        assert res.snapshot.unrealized_pnl == Decimal("20")  # (220 - 200) * 1
        assert ledger.session_realized_net(MON) == Decimal("10.0000")
        adj_stop = ledger.intent(stop.intent_id)
        assert adj_stop.status == "pending"
        assert adj_stop.requested_qty == 1
        assert adj_stop.stop_price == Decimal("184")
        _check_clean(ledger, MON, staged=True)

        # Idempotent replay of split & exit staging preserves exact state.
        ledger.apply_corporate_actions(
            MON, [split], session_close(MON), split_reference_prices={"SMCP": Decimal("220")}
        )
        ledger.stage_exit_intent(stop, ((lot_id, 3),))
        replay = SessionExecutor(ledger, cfg).execute_open_and_mark(
            MON, EPOCH, src, {}, proc
        )
        assert replay.snapshot == res.snapshot
    finally:
        ledger.close()


def test_single_share_reverse_split_closes_lot_and_cancels_stop(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        lot_id, _, stop = _open_lot(ledger, qty=1, price="100", with_stop="90")
        assert stop is not None
        split = _split("rev-single", "SMCP", MON, "0.5")
        src = FakePriceSource(
            bars={("SMCP", MON): _bar("SMCP", MON, "180", "180")},
            actions=[split],
        )
        cfg = {"execution": {"mode": "paper"}, "paper_ledger": {"benchmark_symbols": ["SPY"]}}
        proc = datetime(2026, 8, 3, 22, tzinfo=session_close(MON).tzinfo)
        res = SessionExecutor(ledger, cfg).execute_open_and_mark(
            MON, EPOCH, src, {}, proc
        )
        assert res.valid and res.snapshot is not None
        lot = ledger.connection.execute(
            "SELECT original_qty, open_qty FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert int(lot["original_qty"]) == 1
        assert int(lot["open_qty"]) == 0
        # Cash: 5000 - 100 + 0.5 * 180 = 4990; realized = (180 - 200) * 0.5 = -10.
        assert res.snapshot.cash == Decimal("4990.0000")
        assert res.snapshot.long_market_value == Decimal("0")
        assert res.snapshot.realized_pnl == Decimal("-10.0000")
        assert res.snapshot.net_equity == Decimal("4990.0000")
        adj_stop = ledger.intent(stop.intent_id)
        assert adj_stop.status == "cancelled"
        assert adj_stop.requested_qty == 1  # kept positive for OrderIntent deserialization
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM exit_intent_lots WHERE intent_id = ?", (stop.intent_id,)
            ).fetchone()[0]
            == 0
        )
        # Idempotent re-staging of original stop succeeds against cancelled split-adjusted row.
        ledger.stage_exit_intent(stop, ((lot_id, 1),))
        _check_clean(ledger, MON, staged=True)
    finally:
        ledger.close()


def test_long_odd_lot_three_for_two_forward_split_settles_half_share(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        lot_id, _, stop = _open_lot(ledger, qty=3, price="150", with_stop="135")
        assert stop is not None
        # 3 * 1.5 = 4.5 -> 4 whole shares + 0.5 remainder @ $110 (new basis $100).
        split = _split("fwd-3-2", "SMCP", MON, "1.5")
        ledger.apply_corporate_actions(
            MON, [split], session_close(MON), split_reference_prices={"SMCP": Decimal("110")}
        )
        snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "110", "110")}, EPOCH, session_close(MON))
        assert snap.cash == Decimal("4605.0000")  # 5000 - 450 + 55
        assert snap.long_market_value == Decimal("440")  # 4 * 110
        assert snap.realized_pnl == Decimal("5.0000")  # (110 - 100) * 0.5
        assert snap.net_equity == Decimal("5045.0000")  # 4550 + 4.5 * 110
        assert ledger.intent(stop.intent_id).requested_qty == 4
        assert ledger.intent(stop.intent_id).stop_price == Decimal("90")
        _check_clean(ledger, MON, staged=True)
    finally:
        ledger.close()


def test_short_odd_lot_reverse_split_debits_cash_releases_margin_and_unscales_borrow(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("10000"))
    try:
        lot_id, _, stop = _open_lot(
            ledger, qty=3, price="100", direction="short", with_stop="110"
        )
        assert stop is not None
        ledger.mark(FRI, {"SMCP": _bar("SMCP", FRI, "100", "100")}, EPOCH, session_close(FRI))
        old_margin = Decimal(
            ledger.connection.execute(
                "SELECT margin_reserved FROM lots WHERE lot_id = ?", (lot_id,)
            ).fetchone()["margin_reserved"]
        )
        # 3 short -> 1 short + 0.5 bought back @ $180 (new entry basis $200 -> +$10 gain).
        split = _split("short-rev", "SMCP", MON, "0.5")
        ledger.apply_corporate_actions(
            MON, [split], session_close(MON), split_reference_prices={"SMCP": Decimal("180")}
        )
        row = ledger.connection.execute(
            "SELECT open_qty, entry_price, margin_reserved FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert int(row["open_qty"]) == 1
        assert Decimal(row["entry_price"]) == Decimal("200")
        # Margin scales proportionally: old_margin * (1 / 1.5).
        assert Decimal(row["margin_reserved"]) == old_margin * Decimal("1") / Decimal("1.5")
        snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "180", "180")}, EPOCH, session_close(MON))
        # Cash: 10000 + 300 - 0.5 * 180 = 10210; short liability: 1 * 180 = 180; equity: 10030.
        assert snap.cash == Decimal("10210.0000")
        assert snap.short_liability == Decimal("180")
        assert snap.realized_pnl == Decimal("10.0000")
        assert snap.net_equity == Decimal("10030.0000")
        # Borrow accrual un-scales (1 + 0.5) / 0.5 == 3 pre-split shares across FRI->MON.
        event = ledger.accrue_borrow(
            MON,
            {"SMCP": _bar("SMCP", MON, "180", "180")},
            {"SMCP": Decimal("0.0365")},
            session_close(MON),
            carried_calendar=True,
        )
        # 3 shares * $100 prior close * 3 calendar days * 0.0365 / 365 = $0.09 (positive charge or negative cash).
        assert abs(event.amount) == Decimal("0.0900")
        # Second 1:2 split closes remaining 1 short share and zeroes margin_reserved.
        split2 = _split("short-rev-2", "SMCP", TUE, "0.5")
        ledger.apply_corporate_actions(
            TUE, [split2], session_close(TUE), split_reference_prices={"SMCP": Decimal("360")}
        )
        row2 = ledger.connection.execute(
            "SELECT open_qty, margin_reserved FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert int(row2["open_qty"]) == 0
        assert Decimal(row2["margin_reserved"]) == Decimal("0")
        ledger.mark(TUE, {"SMCP": _bar("SMCP", TUE, "360", "360")}, EPOCH, session_close(TUE))
        _check_clean(ledger, TUE, staged=True)
    finally:
        ledger.close()


def test_same_day_fractional_split_and_dividend_matches_compute_opening_equity(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        _open_lot(ledger, qty=3, price="100", with_stop="90")
        split = _split("s-div", "SMCP", MON, "0.5")
        div = CorporateAction(
            "d-same",
            "SMCP",
            MON,
            "cash_dividend",
            None,
            Decimal("2.00"),
            "yfinance",
            session_close(MON),
            True,
        )
        prices = {"SMCP": Decimal("210")}
        predicted = ledger.compute_opening_equity(MON, prices, (div, split))
        ledger.apply_corporate_actions(
            MON, [div, split], session_close(MON), split_reference_prices=prices
        )
        snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "210", "210")}, EPOCH, session_close(MON))
        # Dividend applies to 1 surviving whole share ($2), NOT 1.5 shares ($3).
        assert snap.dividend_receivable == Decimal("2.0000")
        assert predicted == snap.net_equity
        _check_clean(ledger, MON, staged=True)
    finally:
        ledger.close()


def test_chained_same_day_fractional_splits_use_adjusted_intermediate_cil_price(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        _open_lot(ledger, qty=7, price="100", with_stop="90")
        # Split a: 7 * 0.5 = 3.5 -> 3 whole + 0.5 CIL at post-a/pre-b price = 400 * 0.5 = 200 ($100).
        # Split b: 3 * 0.5 = 1.5 -> 1 whole + 0.5 CIL at final open price = 400 ($200).
        # Total value: 1*400 + 100 + 200 = 700 (equals original 7 * 100 = 700, 0 PnL).
        sa = _split("a-split", "SMCP", MON, "0.5")
        sb = _split("b-split", "SMCP", MON, "0.5")
        ledger.apply_corporate_actions(
            MON, [sb, sa], session_close(MON), split_reference_prices={"SMCP": Decimal("400")}
        )
        snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "400", "400")}, EPOCH, session_close(MON))
        assert snap.net_equity == Decimal("5000.0000")
        assert snap.realized_pnl == Decimal("0.0000")
        assert snap.long_market_value == Decimal("400")
        _check_clean(ledger, MON, staged=True)
    finally:
        ledger.close()


def test_multi_lot_exit_drops_zeroed_lot_and_keeps_surviving_lot(tmp_path) -> None:
    ledger2 = PortfolioLedger(tmp_path / "l2.db", COHORT, Decimal("5000"))
    try:
        l1, s1, _ = _open_lot(ledger2, qty=1, price="100", tag="one")
        l2, _, _ = _open_lot(ledger2, qty=2, price="100", tag="two")
        combo = OrderIntent(
            "exit-combo", (s1,), COHORT, "sell", 3, session_close(FRI), MON, "resting_stop", "pending", Decimal("90"), None
        )
        ledger2.stage_exit_intent(combo, ((l1, 1), (l2, 2)))
        ledger2.apply_corporate_actions(
            MON,
            [_split("rev", "SMCP", MON, "0.5")],
            session_close(MON),
            split_reference_prices={"SMCP": Decimal("200")},
        )
        updated = ledger2.intent("exit-combo")
        assert updated.status == "pending"
        assert updated.requested_qty == 1
        assert updated.stop_price == Decimal("180")
        rows = ledger2.connection.execute(
            "SELECT lot_id, quantity FROM exit_intent_lots WHERE intent_id = 'exit-combo'"
        ).fetchall()
        assert [(str(r["lot_id"]), int(r["quantity"])) for r in rows] == [(l2, 1)]
        ledger2.stage_exit_intent(combo, ((l1, 1), (l2, 2)))
        ledger2.mark(MON, {"SMCP": _bar("SMCP", MON, "200", "200")}, EPOCH, session_close(MON))
        _check_clean(ledger2, MON, staged=True)
    finally:
        ledger2.close()


def test_missing_cil_reference_price_fails_closed_without_mutation(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        lot_id, _, stop = _open_lot(ledger, qty=3, price="100", with_stop="92")
        assert stop is not None
        events = ledger.apply_corporate_actions(
            MON, [_split("rev-nopx", "SMCP", MON, "0.5")], session_close(MON)
        )
        assert len(events) == 1 and events[0].flagged
        assert "missing cash-in-lieu reference price" in events[0].detail
        assert ledger.connection.execute("SELECT open_qty FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()[0] == 3
        assert ledger.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type = 'split_cash_in_lieu'").fetchone()[0] == 0
    finally:
        ledger.close()


def test_repeating_one_for_three_split_conserves_exact_ledger_state(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "l.db", COHORT, Decimal("5000"))
    try:
        ratio = Decimal("1") / Decimal("3")
        _open_lot(ledger, qty=5, price="90", with_stop="81")
        ledger.apply_corporate_actions(
            MON,
            [_split("rev-1-3", "SMCP", MON, ratio)],
            session_close(MON),
            split_reference_prices={"SMCP": Decimal("270")},
        )
        snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "270", "270")}, EPOCH, session_close(MON))
        expected_rem = Decimal(5) * ratio - Decimal(1)
        expected_cil = quantize_cash(expected_rem * Decimal("270"))
        assert snap.cash == Decimal("5000") - Decimal("450") + expected_cil
        assert snap.long_market_value == Decimal("270")
        _check_clean(ledger, MON, staged=True)
        # Tampering split_cash_in_lieu detail trips invariant check.
        ledger.connection.execute(
            "UPDATE cash_events SET detail = ? WHERE event_type = 'split_cash_in_lieu'",
            (json.dumps({"realized_pnl": "99999"}),),
        )
        bad = check_session_invariants(
            ledger.connection,
            session=MON.isoformat(),
            epoch_id=EPOCH,
            cohorts=(COHORT,),
            staged_cohorts=(COHORT,),
            strict_ledger=True,
        )
        assert any(v.get("field") == "realized_pnl" for v in bad)
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("qty", "ratio_str", "expected_open", "expected_entry"),
    [
        (3, "0.3333333333333333", 1, Decimal("300")),
        (6, "0.16666666666666666", 1, Decimal("600")),
        (7, "0.14285714285714285", 1, Decimal("700")),
        (15, "0.06666666666666667", 1, Decimal("1500")),
        (3, "1.3333333333333333", 4, Decimal("75")),
    ],
)
def test_yfinance_repeating_decimal_exact_multiples_keep_whole_shares_without_spurious_cil(
    tmp_path, qty: int, ratio_str: str, expected_open: int, expected_entry: Decimal
) -> None:
    ledger = PortfolioLedger(tmp_path / f"yf_{qty}.db", COHORT, Decimal("50000"))
    try:
        lot_id, _, stop = _open_lot(ledger, qty=qty, price="100", with_stop="90")
        assert stop is not None
        # Exact rational multiple needs NO cash-in-lieu reference price at all.
        events = ledger.apply_corporate_actions(
            MON, [_split(f"yf-{qty}", "SMCP", MON, ratio_str)], session_close(MON)
        )
        assert not any(ev.flagged for ev in events)
        assert not any(ev.event_type == "split_cash_in_lieu" for ev in events)
        row = ledger.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert int(row["open_qty"]) == expected_open
        assert Decimal(row["entry_price"]) == expected_entry
        assert ledger.intent(stop.intent_id).requested_qty == expected_open
        ledger.mark(
            MON,
            {"SMCP": _bar("SMCP", MON, str(expected_entry), str(expected_entry))},
            EPOCH,
            session_close(MON),
        )
        _check_clean(ledger, MON, staged=True)
    finally:
        ledger.close()


def test_zero_basis_drift_on_three_for_two_and_one_for_three_splits(tmp_path) -> None:
    for tag, qty, ratio, px in [
        ("3-2", 1, Decimal("1.5"), Decimal("70")),
        ("1-3", 5, Decimal("1") / Decimal("3"), Decimal("270")),
        ("1-3-zero", 1, Decimal("1") / Decimal("3"), Decimal("300")),
    ]:
        ledger = PortfolioLedger(tmp_path / f"drift_{tag}.db", COHORT, Decimal("5000"))
        try:
            _open_lot(ledger, qty=qty, price="100", with_stop="90", tag=tag)
            ledger.apply_corporate_actions(
                MON,
                [_split(f"sp-{tag}", "SMCP", MON, ratio)],
                session_close(MON),
                split_reference_prices={"SMCP": px},
            )
            snap = ledger.mark(MON, {"SMCP": _bar("SMCP", MON, str(px), str(px))}, EPOCH, session_close(MON))
            assert (snap.realized_pnl + snap.unrealized_pnl) == (snap.net_equity - Decimal("5000"))
            _check_clean(ledger, MON, staged=True)
        finally:
            ledger.close()


def test_non_decimal_ref_price_and_adjusted_mark_fail_closed(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "p0.db", COHORT, Decimal("5000"))
    try:
        _open_lot(ledger, qty=3, price="100", with_stop="90")
        # Persist an unadjusted MON mark to verify invalid explicit non-Decimal never falls back to marks.
        ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "200", "200")}, EPOCH, session_close(MON))
        split = _split("bad-ref", "SMCP", MON, "0.5")
        for bad_val in (None, float("nan"), "200", 200):
            errs = ledger.corporate_action_batch_state_errors(
                MON, (split,), split_reference_prices={"SMCP": bad_val}  # type: ignore[dict-item]
            )
            assert any("missing cash-in-lieu reference price" in e for e in errs)
        # Adjusted mark (adjusted=1) must not be accepted as fallback either.
        ledger.connection.execute(
            "UPDATE marks SET adjusted = 1 WHERE ticker = 'SMCP' AND session = ?",
            (MON.isoformat(),),
        )
        errs_adj = ledger.corporate_action_batch_state_errors(MON, (split,))
        assert any("missing cash-in-lieu reference price" in e for e in errs_adj)
        # compute_opening_equity must also fail closed when CIL price is missing.
        with pytest.raises(ValueError, match="missing cash-in-lieu reference price"):
            ledger.compute_opening_equity(MON, {"SMCP": Decimal("0")}, (split,))
    finally:
        ledger.close()


def test_unallocated_exits_clamp_by_direction_pool_and_allocated_ownership(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "unalloc.db", COHORT, Decimal("20000"))
    try:
        _, s_long, _ = _open_lot(ledger, qty=10, price="100", direction="long", tag="l10")
        _, s_sh1, _ = _open_lot(ledger, qty=1, price="100", direction="short", tag="s1")
        _, _, _ = _open_lot(ledger, qty=1, price="100", direction="short", tag="s2")
        cov = OrderIntent("cov-unalloc", (s_sh1,), COHORT, "cover", 2, session_close(FRI), MON, "next_session_open", "pending", None, None)
        ledger.stage_intent(cov)
        s_a = OrderIntent("sell-a", (s_long,), COHORT, "sell", 6, session_close(FRI), MON, "next_session_open", "pending", None, None)
        s_b = OrderIntent("sell-b", (s_long,), COHORT, "sell", 6, session_close(FRI), MON, "next_session_open", "pending", None, None)
        ledger.stage_intent(s_a)
        ledger.stage_intent(s_b)
        ledger.apply_corporate_actions(
            MON, [_split("mix", "SMCP", MON, "0.5")], session_close(MON), split_reference_prices={"SMCP": Decimal("200")}
        )
        # Both short 1-share lots floor to 0 -> unallocated cover MUST cancel (not borrow long capacity!).
        assert ledger.intent("cov-unalloc").status == "cancelled"
        # Long 10 -> 5 shares: sell-a gets min(5, 3)=3, sell-b gets min(2, 3)=2 (never 3+3=6!).
        assert ledger.intent("sell-a").requested_qty == 3
        assert ledger.intent("sell-b").requested_qty == 2
    finally:
        ledger.close()


def test_accrue_borrow_includes_cil_closed_short_and_out_of_order_splits(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "brw.db", COHORT, Decimal("10000"))
    try:
        _open_lot(ledger, qty=1, price="100", direction="short", tag="s1")
        ledger.mark(FRI, {"SMCP": _bar("SMCP", FRI, "100", "100")}, EPOCH, session_close(FRI))
        ledger.apply_corporate_actions(
            MON, [_split("close-s", "SMCP", MON, "0.5")], session_close(MON), split_reference_prices={"SMCP": Decimal("200")}
        )
        ev = ledger.accrue_borrow(
            MON, {"SMCP": _bar("SMCP", MON, "200", "200")}, {"SMCP": Decimal("0.0365")}, session_close(MON), carried_calendar=True
        )
        # 1 pre-split short * $100 * 3 calendar days * 0.0365 / 365 = $0.03.
        assert abs(ev.amount) == Decimal("0.0300")
    finally:
        ledger.close()

    # Separate-call same-day splits applied out of lexical order (z before a).
    ledger2 = PortfolioLedger(tmp_path / "brw2.db", COHORT, Decimal("10000"))
    try:
        _open_lot(ledger2, qty=3, price="100", direction="short", tag="s3", with_stop="110")
        ledger2.mark(FRI, {"SMCP": _bar("SMCP", FRI, "100", "100")}, EPOCH, session_close(FRI))
        t1 = datetime(2026, 8, 3, 21, 0, tzinfo=session_close(MON).tzinfo)
        t2 = datetime(2026, 8, 3, 21, 5, tzinfo=session_close(MON).tzinfo)
        ledger2.apply_corporate_actions(
            MON, [_split("z-split", "SMCP", MON, "1.5", fetched=t1)], t1, split_reference_prices={"SMCP": Decimal("66")}
        )
        ledger2.apply_corporate_actions(
            MON, [_split("a-split", "SMCP", MON, "0.5", fetched=t2)], t2, split_reference_prices={"SMCP": Decimal("132")}
        )
        ev2 = ledger2.accrue_borrow(
            MON, {"SMCP": _bar("SMCP", MON, "132", "132")}, {"SMCP": Decimal("0.0365")}, t2, carried_calendar=True
        )
        # Must recover exact 3 pre-split shares -> $0.09 (not 3.3333...).
        assert abs(ev2.amount) == Decimal("0.0900")
        ledger2.mark(MON, {"SMCP": _bar("SMCP", MON, "132", "132")}, EPOCH, t2)
        _check_clean(ledger2, MON, staged=True)
    finally:
        ledger2.close()


def test_exit_replay_rejects_swapped_lots_cross_cohort_and_unallocated_cancelled(tmp_path) -> None:
    from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError

    db = tmp_path / "shared.db"
    c1 = PortfolioLedger(db, COHORT, Decimal("10000"))
    c2 = PortfolioLedger(db, "horizon_30d_size_10k", Decimal("10000"))
    try:
        l1, s1, _ = _open_lot(c1, qty=2, price="100", tag="l1")
        l2, _, _ = _open_lot(c1, qty=3, price="100", tag="l2")
        combo = OrderIntent("combo-swap", (s1,), COHORT, "sell", 5, session_close(FRI), MON, "next_session_open", "pending", None, None)
        c1.stage_exit_intent(combo, ((l1, 2), (l2, 3)))
        c1.apply_corporate_actions(
            MON, [_split("sp-swap", "SMCP", MON, "0.5")], session_close(MON), split_reference_prices={"SMCP": Decimal("200")}
        )
        # Exact replay passes; swapped quantities MUST raise LedgerConflictError.
        c1.stage_exit_intent(combo, ((l1, 2), (l2, 3)))
        with pytest.raises(LedgerConflictError):
            c1.stage_exit_intent(combo, ((l1, 3), (l2, 2)))

        # Unallocated cancelled exit must NOT accept fake stage_exit_intent ownership replay.
        l3, s3, _ = _open_lot(c1, ticker="UNAL", qty=1, price="100", tag="u1")
        unalloc = OrderIntent("unalloc-exit", (s3,), COHORT, "sell", 1, session_close(FRI), MON, "next_session_open", "pending", None, None)
        c1.stage_intent(unalloc)
        c1.apply_corporate_actions(
            MON, [_split("sp-unal", "UNAL", MON, "0.5")], session_close(MON), split_reference_prices={"UNAL": Decimal("200")}
        )
        assert c1.intent("unalloc-exit").status == "cancelled"
        with pytest.raises(LedgerConflictError):
            c1.stage_exit_intent(unalloc, ((l3, 1),))

        # Tampering lot_action_applications detail JSON to {"kind":"other"} MUST fail invariant check.
        c1.mark(
            MON,
            {"SMCP": _bar("SMCP", MON, "200", "200"), "UNAL": _bar("UNAL", MON, "200", "200")},
            EPOCH,
            session_close(MON),
        )
        c1.connection.execute(
            "UPDATE lot_action_applications SET detail = '{\"kind\":\"other\"}' WHERE lot_id = ?", (l2,)
        )
        bad = check_session_invariants(
            c1.connection, session=MON.isoformat(), epoch_id=EPOCH, cohorts=(COHORT,), staged_cohorts=(), strict_ledger=True
        )
        assert any(v.get("reason") == "invalid_split_application_detail" for v in bad)
    finally:
        c1.close()
        c2.close()


def test_chained_same_day_zeroing_split_tombstone_blocks_replay_onto_new_lot(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "chain0.db", COHORT, Decimal("10000"))
    try:
        _open_lot(ledger, qty=1, price="100", tag="first")
        sa = _split("a-zero", "SMCP", MON, "0.5")
        sb = _split("b-zero", "SMCP", MON, "0.5")
        ledger.apply_corporate_actions(
            MON, [sa, sb], session_close(MON), split_reference_prices={"SMCP": Decimal("400")}
        )
        # Open a new post-split lot later on MON, then replay [sa, sb]: sb MUST NOT touch lot2!
        lot2, _, _ = _open_lot(ledger, qty=1, price="400", ref_day=FRI, fill_day=MON, tag="second")
        ledger.apply_corporate_actions(
            MON, [sa, sb], session_close(MON), split_reference_prices={"SMCP": Decimal("400")}
        )
        assert ledger.connection.execute("SELECT open_qty FROM lots WHERE lot_id = ?", (lot2,)).fetchone()[0] == 1
        ledger.mark(MON, {"SMCP": _bar("SMCP", MON, "400", "400")}, EPOCH, session_close(MON))
        _check_clean(ledger, MON, staged=False)
    finally:
        ledger.close()
