"""Offline acceptance matrix for the authoritative P0 execution ledger."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tradingagents.strategies.execution import (
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading_calendar import next_session, session_close, session_open

UTC = timezone.utc
WED, THU, FRIDAY, MONDAY = date(2026, 7, 29), date(2026, 7, 30), date(2026, 7, 31), date(2026, 8, 3)
COHORT = "acceptance"

CASES = (
    "close_signal_never_fills_same_session",
    "weekend_holiday_and_early_close_next_open",
    "late_event_cannot_create_intent",
    "adjusted_bar_fails_before_mutation",
    "long_and_short_pnl_reconcile",
    "long_and_short_stop_gap_reconcile",
    "costs_borrow_financing_apply_once_after_restart",
    "exits_restore_buying_power_before_entries",
    "missing_mark_invalidates_without_zero_pnl",
    "transaction_crash_rolls_back",
    "rerun_does_not_duplicate_economic_effects",
    "split_and_directional_dividend_apply_once",
)


def _at_close(session: date, *, hours: int = 2) -> datetime:
    return session_close(session) + timedelta(hours=hours)


def _bar(
    ticker: str,
    session: date,
    *,
    open_: str = "100",
    close: str = "101",
    high: str | None = None,
    low: str | None = None,
    adjusted: bool = False,
) -> MarketBar:
    op, cl = Decimal(open_), Decimal(close)
    return MarketBar(
        ticker, session, op,
        Decimal(high) if high is not None else max(op, cl) + 1,
        Decimal(low) if low is not None else min(op, cl) - 1,
        cl, "acceptance-raw", _at_close(session), adjusted,
    )


def _signal(
    ticker: str,
    ref: date,
    *,
    direction: str = "long",
    epoch_id: str = "epoch-acceptance",
    policy_id: str = "policy-acceptance",
    suffix: str = "base",
    event_at: datetime | None = None,
) -> SignalRecord:
    obs = event_at or session_close(ref) - timedelta(minutes=30)
    ek = f"{ticker}-{ref}-{suffix}"
    return SignalRecord(
        stable_id("signal", epoch_id, policy_id, ek, "acceptance_strategy", ticker, direction, ref),
        epoch_id, policy_id, ek, "acceptance_strategy", ticker, direction,
        event_at or obs, obs, ref, Decimal("100"), obs, stable_id("evidence", ek),
    )


def _intent(
    ledger: PortfolioLedger,
    signal: SignalRecord,
    side: str,
    qty: int,
    due: date,
    *,
    price_rule: str = "next_session_open",
    stop_price: str | None = None,
    owned_lot: str | None = None,
) -> OrderIntent:
    ledger.record_signal(signal)
    order = OrderIntent(
        stable_id("intent", ledger.cohort_id, signal.signal_id, side, qty, due, price_rule, stop_price),
        (signal.signal_id,), ledger.cohort_id, side, qty, signal.decision_at, due,
        price_rule, "pending", Decimal(stop_price) if stop_price is not None else None, None,
    )
    ledger.stage_intent(order) if owned_lot is None else ledger.stage_exit_intent(order, ((owned_lot, qty),))
    return order


def _apply_fill(
    ledger: PortfolioLedger,
    order: OrderIntent,
    ref_price: str = "100",
    *,
    cost_model: PaperCostModel | None = None,
    borrow_rate: Decimal | None = None,
) -> Fill:
    fill = (cost_model or PaperCostModel()).fill(order, Decimal(ref_price), session_open(order.eligible_session), _at_close(order.eligible_session))
    ledger.apply_fill(order, fill, borrow_rate=borrow_rate)
    return fill


def _open_lot(
    ledger: PortfolioLedger,
    ticker: str,
    side: str,
    qty: int,
    suffix: str,
    *,
    ref: date = WED,
    due: date = THU,
    price: str = "100",
    cost_model: PaperCostModel | None = None,
    borrow_rate: Decimal | None = None,
) -> tuple[OrderIntent, Fill, str]:
    direction = "short" if side == "short" else "long"
    order = _intent(ledger, _signal(ticker, ref, direction=direction, suffix=suffix), side, qty, due)
    fill = _apply_fill(ledger, order, price, cost_model=cost_model, borrow_rate=borrow_rate)
    return order, fill, stable_id("lot", fill.fill_id)


class _PriceSource:
    def __init__(self, bars: dict[tuple[str, date], MarketBar]) -> None:
        self.bars = bars
        self.raw_requests: list[tuple[tuple[str, ...], date, date, bool]] = []

    def get_daily_bars(self, tickers: list[str], start: date, end: date, adjusted: bool = False) -> dict[tuple[str, date], MarketBar]:
        self.raw_requests.append((tuple(tickers), start, end, adjusted))
        return {k: v for k, v in self.bars.items() if k[0] in tickers and start <= k[1] <= end}

    def get_corporate_actions(self, tickers: list[str], session: date) -> list[object]:
        return []

    def get_total_return_closes(self, symbols, start: date, end: date):
        return {(s, d): AdjustedClose(s, d, Decimal("100"), "acceptance-adjusted", _at_close(end)) for s in symbols for d in (start, end)}


def _config() -> dict[str, object]:
    return {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": 5000,
            "risk_gate": {"long_only": False, "min_position_value": 1, "max_position_pct": 1.0, "max_positions": 8, "per_strategy_max": 8},
            "short_selling": {"borrow_cost_reject_above": "0.05"},
            "paper_ledger": {"slippage_bps": "10", "margin_financing_rate": "0", "benchmark_symbols": ["SPY", "BIL"]},
        },
    }


def _count(ledger: PortfolioLedger, query: str, params: tuple = ()) -> int:
    return int(ledger.connection.execute(query, params).fetchone()[0])


@pytest.mark.parametrize("case", CASES, ids=CASES)
def test_execution_ledger_acceptance(case: str, tmp_path, monkeypatch) -> None:
    def forbid_llm(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("execution acceptance must make zero LLM calls")

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", forbid_llm)
    ledger = PortfolioLedger(tmp_path / "portfolio.db", COHORT, Decimal("5000"))
    try:
        if case == "close_signal_never_fills_same_session":
            _, _, lot_id = _open_lot(ledger, "AAPL", "buy", 2, "entry")
            close_intent = _intent(ledger, _signal("AAPL", FRIDAY, suffix="close"), "sell", 2, MONDAY, owned_lot=lot_id)
            source = _PriceSource({("AAPL", FRIDAY): _bar("AAPL", FRIDAY)})
            result = SessionExecutor(ledger, _config()).execute_open_and_mark(FRIDAY, "epoch-acceptance", source, {}, _at_close(FRIDAY))

            assert result.valid and result.snapshot is not None
            assert ledger.read_fills(FRIDAY, FRIDAY) == [] and ledger.intent(close_intent.intent_id).status == "pending"
            assert _count(ledger, "SELECT open_qty FROM lots WHERE lot_id = ?", (lot_id,)) == 2
            assert source.raw_requests == [(("AAPL",), FRIDAY, FRIDAY, False)]
            stored = ledger.read_signals(FRIDAY, FRIDAY)[0]
            assert (stored.epoch_id, stored.policy_id) == ("epoch-acceptance", "policy-acceptance")
            assert stored.signal_id != _signal("AAPL", FRIDAY, suffix="close", epoch_id="epoch-other").signal_id
            assert stored.signal_id != _signal("AAPL", FRIDAY, suffix="close", policy_id="policy-other").signal_id

        elif case == "weekend_holiday_and_early_close_next_open":
            cal = ((date(2026, 7, 2), date(2026, 7, 6), "HOLIDAY"), (FRIDAY, MONDAY, "WEEKEND"), (date(2026, 11, 25), date(2026, 11, 27), "EARLY"))
            assert [next_session(r) for r, _, _ in cal] == [e for _, e, _ in cal]
            assert session_close(date(2026, 11, 27)) == datetime(2026, 11, 27, 18, tzinfo=UTC)
            bridge = ExecutionBridge(_config(), ledger=ledger)
            expected_eff = []
            for ref, elig, ticker in cal:
                order = _intent(ledger, _signal(ticker, ref, suffix="calendar"), "buy", 1, elig)
                res = bridge.execute_due_intent(order, _bar(ticker, elig, open_="100", close="100"), ledger.account_state(), {"processing_at": _at_close(elig), "opening_prices": {ticker: Decimal("100")}}, PaperCostModel())
                assert res.status == "filled" and res.fill is not None
                expected_eff.append(session_open(elig))
            fills = ledger.read_fills()
            assert [f.effective_at for f in fills] == expected_eff and len({f.fill_id for f in fills}) == 3
            assert _count(ledger, "SELECT COUNT(*) FROM lots WHERE open_qty = 1") == 3

        elif case == "late_event_cannot_create_intent":
            signal = _signal("AAPL", FRIDAY, suffix="late", event_at=session_close(FRIDAY) + timedelta(minutes=1))
            ledger.record_signal(signal)
            with pytest.raises(ValueError, match="session cutoff"):
                ExecutionBridge(_config(), ledger=ledger).stage_intent(
                    TradeRecommendation("AAPL", "long", 0.10, 0.8, "late", ["acceptance_strategy"]),
                    (signal,), ledger.account_state(), signal.decision_at, MONDAY,
                )
            assert _count(ledger, "SELECT COUNT(*) FROM signals") == 1
            assert _count(ledger, "SELECT COUNT(*) FROM order_intents") == 0
            assert ledger.read_fills() == [] and ledger.account_state().cash == Decimal("5000")

        elif case == "adjusted_bar_fails_before_mutation":
            order = _intent(ledger, _signal("AAPL", FRIDAY, suffix="adjusted"), "buy", 2, MONDAY)
            before = ledger.account_state()
            source = _PriceSource({("AAPL", MONDAY): _bar("AAPL", MONDAY, adjusted=True)})
            result = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-acceptance", source, {}, _at_close(MONDAY))
            assert not result.valid and result.snapshot is None and "adjusted" in result.invalid_reason
            assert ledger.account_state() == before and ledger.read_fills() == [] and not ledger.session_completed(MONDAY)
            assert ledger.intent(order.intent_id).status == "cancelled"
            assert source.raw_requests == [(("AAPL",), MONDAY, MONDAY, False)]

        elif case == "long_and_short_pnl_reconcile":
            _, _, long_lot = _open_lot(ledger, "AAPL", "buy", 2, "long-open", price="100")
            _apply_fill(ledger, _intent(ledger, _signal("AAPL", FRIDAY, suffix="long-close"), "sell", 2, MONDAY, owned_lot=long_lot), "110")
            _, _, short_lot = _open_lot(ledger, "TSLA", "short", 2, "short-open", price="200", borrow_rate=Decimal("0.01"))
            _apply_fill(ledger, _intent(ledger, _signal("TSLA", FRIDAY, direction="short", suffix="short-close"), "cover", 2, MONDAY, owned_lot=short_lot), "180")

            closures = [Decimal(r[0]) for r in ledger.connection.execute("SELECT realized_pnl FROM lot_closures ORDER BY realized_pnl")]
            assert closures == [Decimal("19.580"), Decimal("39.240")]
            state = ledger.account_state()
            assert (state.cash, state.margin_used) == (Decimal("5058.820"), Decimal("0.000"))
            summary = ledger._accounting_summary()
            assert (summary["realized_pnl"], summary["slippage_cost"]) == (Decimal("58.820"), Decimal("1.1800"))
            assert _count(ledger, "SELECT COUNT(*) FROM lots WHERE open_qty != 0") == 0

        elif case == "long_and_short_stop_gap_reconcile":
            _, _, long_lot = _open_lot(ledger, "AAPL", "buy", 1, "stop-long-entry")
            _, _, short_lot = _open_lot(ledger, "TSLA", "short", 1, "stop-short-entry", borrow_rate=Decimal("0.01"))
            long_stop = _intent(ledger, _signal("AAPL", FRIDAY, suffix="stop-long-exit"), "sell", 1, MONDAY, price_rule="resting_stop", stop_price="95", owned_lot=long_lot)
            short_stop = _intent(ledger, _signal("TSLA", FRIDAY, direction="short", suffix="stop-short-exit"), "cover", 1, MONDAY, price_rule="resting_stop", stop_price="105", owned_lot=short_lot)
            bridge = ExecutionBridge(_config(), ledger=ledger)
            l_res = bridge.execute_due_intent(long_stop, _bar("AAPL", MONDAY, open_="90", high="96", low="89", close="92"), ledger.account_state(), {"processing_at": _at_close(MONDAY)}, PaperCostModel())
            s_res = bridge.execute_due_intent(short_stop, _bar("TSLA", MONDAY, open_="110", high="111", low="104", close="108"), ledger.account_state(), {"processing_at": _at_close(MONDAY)}, PaperCostModel())
            assert l_res.fill is not None and s_res.fill is not None
            assert (l_res.fill.reference_price, s_res.fill.reference_price) == (Decimal("90"), Decimal("110"))
            assert sorted(Decimal(r[0]) for r in ledger.connection.execute("SELECT realized_pnl FROM lot_closures")) == [Decimal("-10.210"), Decimal("-10.190")]
            assert _count(ledger, "SELECT COUNT(*) FROM lots WHERE open_qty = 0") == 2
            assert len({l_res.fill.fill_id, s_res.fill.fill_id}) == 2

        elif case == "costs_borrow_financing_apply_once_after_restart":
            charged = PaperCostModel({"slippage_bps": "10", "commission_per_fill": "1", "other_fee_per_fill": "0.25"})
            _open_lot(ledger, "AAPL", "buy", 60, "cost-long", cost_model=charged)
            _open_lot(ledger, "TSLA", "short", 5, "cost-short", cost_model=charged, borrow_rate=Decimal("0.01"))
            mark = _bar("TSLA", MONDAY, open_="100", close="100")
            borrow = ledger.accrue_borrow(MONDAY, {"TSLA": mark}, {"TSLA": Decimal("0.365")}, _at_close(MONDAY))
            financing = ledger.accrue_financing(MONDAY, Decimal("0.365"))
            assert (borrow.amount, financing.amount) == (Decimal("0.5000"), Decimal("0.5095"))
            before_restart, path = ledger.account_state(), ledger.path
            ledger.close()
            ledger = PortfolioLedger(path, COHORT, Decimal("5000"))

            assert ledger.accrue_borrow(MONDAY, {"TSLA": mark}, {"TSLA": Decimal("0.365")}, _at_close(MONDAY)) == borrow
            assert ledger.accrue_financing(MONDAY, Decimal("0.365")) == financing
            assert ledger.account_state() == before_restart
            assert _count(ledger, "SELECT COUNT(*) FROM borrow_accruals") == 1
            assert _count(ledger, "SELECT COUNT(*) FROM financing_accruals") == 1
            s = ledger._accounting_summary()
            assert (s["slippage_cost"], s["commission_cost"], s["other_fees"], s["borrow_cost"], s["financing_cost"]) == (
                Decimal("6.5000"), Decimal("2.0000"), Decimal("0.5000"), Decimal("0.5000"), Decimal("0.5095"),
            )
            assert _count(ledger, "SELECT COUNT(*) FROM cash_events WHERE event_type != 'opening'") == 4

        elif case == "exits_restore_buying_power_before_entries":
            _, _, old_lot = _open_lot(ledger, "OLD", "buy", 49, "old-entry")
            assert ledger.account_state().buying_power == Decimal("95.100")
            old_exit = _intent(ledger, _signal("OLD", FRIDAY, suffix="old-exit"), "sell", 49, MONDAY, owned_lot=old_lot)
            new_entry = _intent(ledger, _signal("NEW", FRIDAY, suffix="new-entry"), "buy", 40, MONDAY)
            source = _PriceSource({("OLD", MONDAY): _bar("OLD", MONDAY, open_="100", close="100"), ("NEW", MONDAY): _bar("NEW", MONDAY, open_="100", close="101")})
            result = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-acceptance", source, {}, _at_close(MONDAY))
            assert result.valid and result.snapshot is not None and result.snapshot.buying_power > Decimal("0")
            assert [r[0] for r in ledger.connection.execute("SELECT side FROM fills WHERE session = ? ORDER BY rowid", (MONDAY.isoformat(),))] == ["sell", "buy"]
            assert ledger.intent(old_exit.intent_id).status == "filled" and ledger.intent(new_entry.intent_id).status == "filled"
            assert [tuple(r) for r in ledger.connection.execute("SELECT ticker, open_qty FROM lots ORDER BY ticker")] == [("NEW", 40), ("OLD", 0)]
            assert source.raw_requests == [(("NEW", "OLD"), MONDAY, MONDAY, False)]

        elif case == "missing_mark_invalidates_without_zero_pnl":
            _, _, win_lot = _open_lot(ledger, "WIN", "buy", 1, "winner-entry", ref=date(2026, 7, 28), due=WED)
            _apply_fill(ledger, _intent(ledger, _signal("WIN", THU, suffix="winner-exit"), "sell", 1, FRIDAY, owned_lot=win_lot), "110")
            _open_lot(ledger, "HELD", "buy", 2, "held-entry")
            due = _intent(ledger, _signal("NEW", FRIDAY, suffix="missing-mark-entry"), "buy", 1, MONDAY)
            before, realized_before = ledger.account_state(), ledger._accounting_summary()["realized_pnl"]
            assert realized_before == Decimal("9.790")
            source = _PriceSource({("NEW", MONDAY): _bar("NEW", MONDAY)})
            result = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-acceptance", source, {}, _at_close(MONDAY))
            assert not result.valid and result.snapshot is None and "missing HELD/2026-08-03" in result.invalid_reason
            assert ledger.account_state() == before and ledger._accounting_summary()["realized_pnl"] == realized_before
            assert ledger.read_snapshots(MONDAY, MONDAY) == [] and ledger.read_fills(MONDAY, MONDAY) == []
            assert ledger.intent(due.intent_id).status == "cancelled"
            assert source.raw_requests == [(("HELD", "NEW"), MONDAY, MONDAY, False)]

        elif case == "transaction_crash_rolls_back":
            due = _intent(ledger, _signal("AAPL", FRIDAY, suffix="crash"), "buy", 2, MONDAY)
            source = _PriceSource({("AAPL", MONDAY): _bar("AAPL", MONDAY)})
            with pytest.raises(RuntimeError, match="acceptance injected crash"):
                SessionExecutor(
                    ledger, _config(),
                    after_phase_mutation=lambda p: (_ for _ in ()).throw(RuntimeError("acceptance injected crash")) if p == "execute_entries" else None,
                ).execute_open_and_mark(MONDAY, "epoch-acceptance", source, {}, _at_close(MONDAY))
            assert ledger.read_fills(MONDAY, MONDAY) == [] and _count(ledger, "SELECT COUNT(*) FROM lots") == 0
            assert ledger.account_state().cash == Decimal("5000") and ledger.intent(due.intent_id).status == "pending"
            assert not ledger.session_completed(MONDAY)

        elif case == "rerun_does_not_duplicate_economic_effects":
            due = _intent(ledger, _signal("AAPL", FRIDAY, suffix="rerun"), "buy", 2, MONDAY)
            source = _PriceSource({("AAPL", MONDAY): _bar("AAPL", MONDAY)})
            first = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-acceptance", source, {}, _at_close(MONDAY))
            assert first.valid and first.snapshot is not None
            tables = ("fills", "lots", "cash_events", "marks", "account_snapshots", "benchmark_observations", "session_runs")
            before = {t: _count(ledger, f"SELECT COUNT(*) FROM {t}") for t in tables}
            before_state = ledger.account_state()

            class NoMarketIO:
                def __getattr__(self, name: str) -> object:
                    raise AssertionError(f"rerun attempted market I/O: {name}")

            replay = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-acceptance", NoMarketIO(), {}, _at_close(MONDAY))
            after = {t: _count(ledger, f"SELECT COUNT(*) FROM {t}") for t in tables}
            assert replay.valid and replay.snapshot == first.snapshot
            assert after == before == {"fills": 1, "lots": 1, "cash_events": 2, "marks": 1, "account_snapshots": 1, "benchmark_observations": 2, "session_runs": 1}
            assert ledger.account_state() == before_state and ledger.intent(due.intent_id).status == "filled"
            assert source.raw_requests == [(("AAPL",), MONDAY, MONDAY, False)]

        elif case == "split_and_directional_dividend_apply_once":
            _open_lot(ledger, "AAPL", "buy", 2, "action-long")
            _open_lot(ledger, "AAPL", "short", 1, "action-short", borrow_rate=Decimal("0.01"))
            split = CorporateAction("a-split-acceptance", "AAPL", MONDAY, "split", Decimal("2"), None, "acceptance-action", _at_close(MONDAY), True)
            dividend = CorporateAction("b-dividend-acceptance", "AAPL", MONDAY, "cash_dividend", None, Decimal("1.25"), "acceptance-action", _at_close(MONDAY), True)
            actions = [split, dividend]
            cash_before = ledger.account_state().cash
            assert len(ledger.apply_corporate_actions(MONDAY, actions, _at_close(MONDAY))) == 3
            state_first = ledger.account_state()
            assert dividend.payment_date is None and state_first.cash == cash_before and state_first.dividend_receivable == Decimal("2.5000")
            path = ledger.path
            ledger.close()
            ledger = PortfolioLedger(path, COHORT, Decimal("5000"))
            assert ledger.apply_corporate_actions(MONDAY, actions, _at_close(MONDAY)) == [] and ledger.account_state() == state_first
            assert [tuple(r) for r in ledger.connection.execute("SELECT direction, original_qty, open_qty, entry_price FROM lots ORDER BY direction")] == [
                ("long", 4, 4, "50.050"), ("short", 2, 2, "49.950"),
            ]
            assert [(r[0], Decimal(r[1])) for r in ledger.connection.execute("SELECT direction, amount FROM dividend_receivables ORDER BY direction")] == [
                ("long", Decimal("5.0000")), ("short", Decimal("-2.5000")),
            ]
            assert _count(ledger, "SELECT COUNT(*) FROM corporate_actions") == 2
            assert _count(ledger, "SELECT COUNT(*) FROM lot_action_applications") == 2
            assert ledger._accounting_summary()["dividend_cash"] == Decimal("0")
            assert _count(ledger, "SELECT COUNT(*) FROM cash_events WHERE event_type='dividend'") == 0
            marked = ledger.account_state({"AAPL": Decimal("50")})
            assert marked.cash == cash_before and marked.dividend_receivable == Decimal("2.5000")
            assert marked.net_equity == cash_before + Decimal("200") - Decimal("100") + Decimal("2.5000")
        else:
            raise AssertionError(f"unknown acceptance case: {case}")
    finally:
        ledger.close()
