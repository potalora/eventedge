from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from tradingagents.strategies.execution import MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge, ZeroShareIntentError
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig, build_portfolio_risk_context

UTC = timezone.utc
FRIDAY, MONDAY, TUESDAY = date(2026, 7, 31), date(2026, 8, 3), date(2026, 8, 4)
EXEC_AT = datetime(2026, 8, 3, 22, tzinfo=UTC)


def _signal(
    *,
    signal_id: str = "signal",
    strategy: str = "litigation",
    ticker: str = "AAPL",
    direction: str = "long",
    event_at: datetime | None = datetime(2026, 7, 31, 19, tzinfo=UTC),
    observed_at: datetime = datetime(2026, 7, 31, 19, 30, tzinfo=UTC),
    decision_at: datetime = datetime(2026, 7, 31, 20, tzinfo=UTC),
) -> SignalRecord:
    return SignalRecord(
        signal_id, "epoch", "policy", f"event-{signal_id}", strategy, ticker, direction,
        event_at, observed_at, FRIDAY, Decimal("100"), decision_at, f"evidence-{signal_id}",
    )


def _rec(direction: str = "long", *, ticker: str = "AAPL", contributors: list[str] | None = None) -> TradeRecommendation:
    return TradeRecommendation(ticker, direction, 0.10, 0.8, "test", contributors or ["litigation"])


def _bar(
    session: date = MONDAY,
    *,
    ticker: str = "AAPL",
    open_: str = "101",
    low: str = "99",
    high: str = "103",
    close: str = "102",
    fetched_at: datetime | None = None,
    adjusted: bool = False,
) -> MarketBar:
    ts = fetched_at or datetime.combine(session, datetime.min.time(), tzinfo=UTC).replace(hour=22)
    return MarketBar(ticker, session, Decimal(open_), Decimal(high), Decimal(low), Decimal(close), "fixture", ts, adjusted)


@contextmanager
def _open_bridge(tmp_path, *, long_only: bool = False, risk_overrides: dict | None = None):
    risk = {"long_only": long_only, "min_position_value": 1, "max_position_pct": 0.20, **(risk_overrides or {})}
    config = {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": 5000,
            "risk_gate": risk,
            "short_selling": {"borrow_cost_reject_above": "0.05"},
        },
    }
    ledger = PortfolioLedger(tmp_path / "ledger.db", "cohort", Decimal("5000"), short_selling_config=config["autoresearch"]["short_selling"])
    try:
        yield ExecutionBridge(config, ledger=ledger), ledger
    finally:
        ledger.close()


def _policy_ctx(
    acct,
    *,
    current_positions=(),
    pending_positions=(),
    tickers=("AAPL", "MSFT"),
    max_positions: int = 8,
    max_short_exposure_pct: float = 0.25,
    margin_cash_buffer_pct: float = 0.91,
):
    cfg = PortfolioPolicyConfig(
        profile_name="50k", version="portfolio_policy_v1",
        max_positions=max_positions, max_position_pct=0.20,
        max_sector_exposure_pct=1.0, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0,
        short_eligible=True, max_short_exposure_pct=max_short_exposure_pct, max_single_short_pct=0.20,
        max_correlated_shorts=4, cash_reserve_pct=0.0, margin_cash_buffer_pct=margin_cash_buffer_pct,
        volatility_lookback_sessions=60, annualized_volatility_floor=0.15, max_open_chase_pct=0.05,
    )
    return build_portfolio_risk_context(
        portfolio_value=float(acct.net_equity), cash=float(acct.cash),
        current_positions=list(current_positions), pending_positions=list(pending_positions),
        price_cache=None, annualized_volatility_evidence={t: 0.25 for t in tickers},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=float(acct.margin_used), consumed_event_keys=frozenset(),
        config=cfg, require_borrow=False,
    )


def test_friday_close_recommendation_stages_monday_intent_without_mutation(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal()
        ledger.record_signal(sig)
        before = ledger.account_state()
        intent = bridge.stage_intent(_rec(), (sig,), before, sig.decision_at, MONDAY)
        assert (intent.created_at, intent.eligible_session, intent.price_rule, intent.status, intent.requested_qty) == (
            sig.decision_at, MONDAY, "next_session_open", "pending", 5,
        )
        assert ledger.pending_intents(MONDAY) == [intent] and ledger.account_state() == before and ledger.read_fills() == []


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("price", ["500", "500.01"])
def test_whole_share_boundary_never_increases_approved_allocation(tmp_path, direction, price):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = replace(_signal(direction=direction), reference_close=Decimal(price))
        ledger.record_signal(sig)
        before = ledger.account_state()
        if price == "500":
            assert bridge.stage_intent(_rec(direction), (sig,), before, sig.decision_at, MONDAY).requested_qty == 1
        else:
            with pytest.raises(ZeroShareIntentError, match="zero shares"):
                bridge.stage_intent(_rec(direction), (sig,), before, sig.decision_at, MONDAY)
            assert ledger.pending_intents(MONDAY) == []
        assert ledger.account_state() == before and ledger.read_fills() == []


@pytest.mark.parametrize("weight", [0, -0.1, float("nan"), float("inf"), "bad"])
def test_invalid_sizing_is_not_a_zero_share_rejection(tmp_path, weight):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal()
        ledger.record_signal(sig)
        with pytest.raises(ValueError) as caught:
            bridge.stage_intent(replace(_rec(), position_size_pct=weight), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        assert not isinstance(caught.value, ZeroShareIntentError) and ledger.pending_intents(MONDAY) == []


def test_mixed_direction_exact_contributors_stage_winning_direction(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        long_sig = _signal(signal_id="long", strategy="litigation")
        short_sig = _signal(signal_id="short", strategy="congressional_trades", direction="short")
        ledger.record_signal(long_sig); ledger.record_signal(short_sig)
        rec = TradeRecommendation("AAPL", "long", 0.10, 0.8, "majority long", ["litigation", "congressional_trades"])
        intent = bridge.stage_intent(rec, (short_sig, long_sig), ledger.account_state(), long_sig.decision_at, MONDAY)
        assert intent.side == "buy" and intent.signal_ids == ("long", "short")
        assert ledger.signals_for_intent(intent.intent_id) == (long_sig, short_sig)


@pytest.mark.parametrize("contributors", [["litigation"], ["litigation", "earnings_call"]])
def test_stage_intent_rejects_missing_or_substituted_contributors(tmp_path, contributors):
    with _open_bridge(tmp_path) as (bridge, ledger):
        s1, s2 = _signal(signal_id="first", strategy="litigation"), _signal(signal_id="second", strategy="congressional_trades")
        ledger.record_signal(s1); ledger.record_signal(s2)
        with pytest.raises(ValueError, match="contributing strategies"):
            bridge.stage_intent(TradeRecommendation("AAPL", "long", 0.10, 0.8, "invalid", contributors), (s1, s2), ledger.account_state(), s1.decision_at, MONDAY)


@pytest.mark.parametrize("sig,decision_at", [
    (_signal(signal_id="late-event", event_at=datetime(2026, 7, 31, 20, 1, tzinfo=UTC)), None),
    (_signal(signal_id="late-observation", observed_at=datetime(2026, 7, 31, 20, 1, tzinfo=UTC)), None),
    (_signal(signal_id="late-decision", decision_at=datetime(2026, 7, 31, 20, 1, tzinfo=UTC)), None),
    (_signal(signal_id="late-intent-decision"), datetime(2026, 7, 31, 20, 1, tzinfo=UTC)),
])
def test_cutoff_late_signal_or_decision_cannot_create_intent(tmp_path, sig, decision_at):
    with _open_bridge(tmp_path) as (bridge, ledger):
        ledger.record_signal(sig)
        with pytest.raises(ValueError, match="session cutoff"):
            bridge.stage_intent(_rec(), (sig,), ledger.account_state(), decision_at or sig.decision_at, MONDAY)
        assert ledger.pending_intents(MONDAY) == []


def test_due_intent_fills_only_at_raw_monday_open(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig); before = ledger.account_state()
        intent = bridge.stage_intent(_rec(), (sig,), before, sig.decision_at, MONDAY)
        res = bridge.execute_due_intent(intent, _bar(), before, {"strategy": "litigation", "processing_at": EXEC_AT}, PaperCostModel())
        assert res.status == "filled" and res.fill is not None
        assert (res.fill.reference_price, res.fill.fill_price) == (Decimal("101"), Decimal("101.101"))
        assert ledger.read_fills() == [res.fill] and ledger.account_state().cash == Decimal("4494.4950")


def test_due_intent_rejects_adjusted_or_wrong_session_bar(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig); before = ledger.account_state()
        intent = bridge.stage_intent(_rec(), (sig,), before, sig.decision_at, MONDAY)
        with pytest.raises(ValueError, match="raw"):
            bridge.execute_due_intent(intent, _bar(adjusted=True), before, {"processing_at": EXEC_AT}, PaperCostModel())
        with pytest.raises(ValueError, match="eligible session"):
            bridge.execute_due_intent(intent, _bar(TUESDAY), before, {"processing_at": datetime(2026, 8, 4, 22, tzinfo=UTC)}, PaperCostModel())
        assert ledger.read_fills() == []


def test_unknown_borrow_short_is_rejected_before_fill(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(direction="short"); ledger.record_signal(sig); before = ledger.account_state()
        intent = bridge.stage_intent(_rec("short"), (sig,), before, sig.decision_at, MONDAY)
        res = bridge.execute_due_intent(intent, _bar(), before, {"strategy": "litigation", "borrow_rate": None, "processing_at": EXEC_AT}, PaperCostModel())
        assert res.status == "rejected" and "borrow" in res.reason and res.fill is None
        assert ledger.read_fills() == [] and ledger.account_state() == before and ledger.intent(intent.intent_id).status == "rejected"
        row = ledger.connection.execute("SELECT status, terminal_reason FROM order_intents WHERE intent_id = ?", (intent.intent_id,)).fetchone()
        assert row["status"] == "rejected" and "borrow" in row["terminal_reason"]


def test_reject_intent_conflicting_replay_raises(tmp_path):
    with _open_bridge(tmp_path) as (_, ledger):
        sig = _signal(); ledger.record_signal(sig)
        intent = OrderIntent("rejection-replay", (sig.signal_id,), "cohort", "buy", 5, sig.decision_at, MONDAY, "next_session_open", "pending", None, None)
        ledger.stage_intent(intent)
        first = ledger.reject_intent(intent.intent_id, EXEC_AT, "risk gate rejected")
        assert ledger.reject_intent(intent.intent_id, EXEC_AT, "risk gate rejected") == first
        with pytest.raises(LedgerConflictError, match="conflicting rejection replay"):
            ledger.reject_intent(intent.intent_id, EXEC_AT + timedelta(seconds=1), "different rejection")


def test_resting_stop_survives_eligible_day_and_fills_on_later_raw_bar(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig)
        entry = bridge.stage_intent(_rec(), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        assert bridge.execute_due_intent(entry, _bar(open_="100"), ledger.account_state(), {"strategy": "litigation", "processing_at": EXEC_AT}, PaperCostModel()).status == "filled"
        lot_id = str(ledger.connection.execute("SELECT lot_id FROM lots WHERE cohort_id = ? AND ticker = 'AAPL' AND open_qty > 0", (ledger.cohort_id,)).fetchone()[0])
        stop = OrderIntent("resting-stop", (sig.signal_id,), "cohort", "sell", entry.requested_qty, sig.decision_at, MONDAY, "resting_stop", "pending", Decimal("95"), None)
        ledger.stage_exit_intent(stop, ((lot_id, entry.requested_qty),))
        assert bridge.execute_due_intent(stop, _bar(open_="100", low="96", high="103"), ledger.account_state(), {"processing_at": EXEC_AT}, PaperCostModel()).status == "pending"
        assert ledger.pending_intents(MONDAY) == [stop]
        trig = bridge.execute_due_intent(stop, _bar(TUESDAY, open_="90", high="92", low="89", close="91"), ledger.account_state(), {"processing_at": datetime(2026, 8, 4, 22, tzinfo=UTC)}, PaperCostModel())
        assert trig.status == "filled" and trig.fill is not None and trig.fill.reference_price == Decimal("90") and bridge.ledger.open_positions() == []


def test_terminal_intent_is_rejected_as_terminal_on_replay(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig)
        intent = bridge.stage_intent(_rec(), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        bridge.execute_due_intent(intent, _bar(), ledger.account_state(), {"processing_at": EXEC_AT}, PaperCostModel())
        with pytest.raises(ValueError, match="already terminal"):
            bridge.execute_due_intent(intent, _bar(), ledger.account_state(), {"processing_at": EXEC_AT}, PaperCostModel())


@pytest.mark.parametrize(("fetched_at", "processing_at", "message"), [
    (datetime(2026, 8, 3, 23, tzinfo=UTC), EXEC_AT, "future"),
    (datetime(2026, 8, 2, 19, tzinfo=UTC), EXEC_AT, "stale"),
    (datetime(2026, 8, 3, 19, tzinfo=UTC), EXEC_AT, "before session close"),
])
def test_execution_rejects_future_or_stale_bar_against_independent_processing_cutoff(tmp_path, fetched_at, processing_at, message):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig)
        intent = bridge.stage_intent(_rec(), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        with pytest.raises(ValueError, match=message):
            bridge.execute_due_intent(intent, _bar(fetched_at=fetched_at), ledger.account_state(), {"processing_at": processing_at}, PaperCostModel())
        assert ledger.intent(intent.intent_id).status == "pending" and ledger.read_fills() == []


def test_prior_pending_entry_reserves_current_opening_buying_power(tmp_path):
    with _open_bridge(tmp_path) as (bridge, ledger):
        cur_sig, prior_sig = _signal(), _signal(signal_id="prior-signal", strategy="supply_chain", ticker="MSFT")
        ledger.record_signal(prior_sig); ledger.record_signal(cur_sig)
        prior = OrderIntent("z-prior", (prior_sig.signal_id,), "cohort", "buy", 30, prior_sig.decision_at, MONDAY, "next_session_open", "pending", None, None)
        current = OrderIntent("a-current", (cur_sig.signal_id,), "cohort", "buy", 30, cur_sig.decision_at + timedelta(minutes=1), MONDAY, "next_session_open", "pending", None, None)
        ledger.stage_intent(prior); ledger.stage_intent(current)
        res = bridge.execute_due_intent(current, _bar(open_="100"), ledger.account_state(), {"processing_at": EXEC_AT, "opening_prices": {"AAPL": Decimal("100"), "MSFT": Decimal("100")}}, PaperCostModel())
        assert res.status == "rejected" and "buying_power" in res.reason and "after pending entries" in res.reason
        assert ledger.intent(current.intent_id).status == "rejected" and ledger.intent(prior.intent_id).status == "pending" and ledger.read_fills() == []


def test_restart_uses_authoritative_high_water_mark_for_drawdown(tmp_path):
    with _open_bridge(tmp_path, risk_overrides={"max_drawdown_pct": 0.10}) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig)
        intent = bridge.stage_intent(_rec(), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        ledger.connection.execute(
            """INSERT INTO account_snapshots
               (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash, long_market_value, short_liability,
                gross_exposure, net_exposure, margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost, dividend_cash,
                dividend_receivable, net_equity, high_water_mark, valid, invalid_reason)
               VALUES ('snap-hwm', 'cohort', 'epoch', '2026-07-31', '2026-07-31T20:00:00+00:00',
                       '6000', '0', '0', '0', '0', '0', '6000', '0', '0', '6000',
                       '0', '0', '0', '0', '0', '0', '0', '6000', '6000', 1, '')"""
        )
        res = ExecutionBridge(bridge.config, ledger=ledger).execute_due_intent(intent, _bar(), ledger.account_state(), {"processing_at": EXEC_AT}, PaperCostModel())
        assert res.status == "rejected" and "max_drawdown" in res.reason


@pytest.mark.parametrize("prior_filled", [True, False])
def test_short_margin_participates_in_margin_limit_for_filled_and_pending(tmp_path, prior_filled):
    with _open_bridge(tmp_path, risk_overrides={"long_only": False}) as (bridge, ledger):
        s1 = _signal(signal_id="prior", ticker="AAPL", direction="short", decision_at=datetime(2026, 7, 31, 19, 59, tzinfo=UTC))
        s2 = _signal(signal_id="second-short", strategy="supply_chain", ticker="MSFT", direction="short")
        ledger.record_signal(s1); ledger.record_signal(s2)
        first = bridge.stage_intent(_rec("short"), (s1,), ledger.account_state(), s1.decision_at, MONDAY)
        if prior_filled:
            assert bridge.execute_due_intent(first, _bar(open_="100"), ledger.account_state(), {"borrow_rate": Decimal("0.02"), "processing_at": EXEC_AT}, PaperCostModel()).status == "filled"
            bridge = ExecutionBridge(bridge.config, ledger=ledger)
        second_rec = _rec("short", ticker="MSFT", contributors=["supply_chain"])
        second = bridge.stage_intent(second_rec, (s2,), ledger.account_state(), s2.decision_at, MONDAY)
        acct = ledger.account_state()
        pos = [{"ticker": "AAPL", "direction": "short", "marked_value": 500.0}]
        # IR-M2: stage_intent now defaults staged_cap_notional=str(allocation), so with
        # margin_cash_buffer_pct=0.91 T+1 open trims 5 -> 3 shares; at 0.96 remaining
        # free-cash capacity is 0 so the second short is rejected outright.
        ctx_reject = _policy_ctx(acct, current_positions=pos if prior_filled else (), pending_positions=() if prior_filled else pos, margin_cash_buffer_pct=0.96)
        extra_reject = {"borrow_rate": Decimal("0.02"), "processing_at": EXEC_AT, "portfolio_context": ctx_reject, "recommendation": second_rec}
        if not prior_filled:
            extra_reject["opening_prices"] = {"AAPL": Decimal("100")}
        res = bridge.execute_due_intent(second, _bar(ticker="MSFT", open_="100"), acct, extra_reject, PaperCostModel())
        assert res.status == "rejected" and "margin_cash_buffer" in res.reason

        # Also verify trimming 5 -> 4/3 shares under margin_cash_buffer_pct=0.91 (IR-M2 default staged_cap_notional)
        s3 = _signal(signal_id="third-short", strategy="supply_chain", ticker="GOOG", direction="short")
        ledger.record_signal(s3)
        third_rec = _rec("short", ticker="GOOG", contributors=["supply_chain"])
        third = bridge.stage_intent(third_rec, (s3,), ledger.account_state(), s3.decision_at, MONDAY)
        ctx_trim_g = _policy_ctx(acct, current_positions=pos if prior_filled else (), pending_positions=() if prior_filled else pos, tickers=("AAPL", "MSFT", "GOOG"), margin_cash_buffer_pct=0.91)
        extra_trim = {"borrow_rate": Decimal("0.02"), "processing_at": EXEC_AT, "portfolio_context": ctx_trim_g, "recommendation": third_rec}
        if not prior_filled:
            extra_trim["opening_prices"] = {"AAPL": Decimal("100")}
        res_trim = bridge.execute_due_intent(third, _bar(ticker="GOOG", open_="100"), acct, extra_trim, PaperCostModel())
        assert res_trim.status == "filled" and res_trim.fill is not None and 0 < res_trim.fill.quantity < third.requested_qty


@pytest.mark.parametrize(("risk_overrides", "prior_ticker", "current_ticker", "expected"), [
    ({"max_positions": 1}, "MSFT", "AAPL", "max_positions"),
    ({}, "AAPL", "AAPL", "duplicate"),
    ({"per_strategy_max": 1}, "MSFT", "AAPL", "per_strategy_max"),
])
def test_prior_pending_entries_participate_in_portfolio_constraints(tmp_path, risk_overrides, prior_ticker, current_ticker, expected):
    with _open_bridge(tmp_path, risk_overrides=risk_overrides) as (bridge, ledger):
        s1 = _signal(signal_id="prior", ticker=prior_ticker, decision_at=datetime(2026, 7, 31, 19, 59, tzinfo=UTC))
        s2 = _signal(signal_id="current", ticker=current_ticker)
        ledger.record_signal(s1); ledger.record_signal(s2)
        prior = bridge.stage_intent(_rec(ticker=prior_ticker), (s1,), ledger.account_state(), s1.decision_at, MONDAY)
        current = bridge.stage_intent(_rec(ticker=current_ticker), (s2,), ledger.account_state(), s2.decision_at, MONDAY)
        acct = ledger.account_state()
        ctx = _policy_ctx(
            acct,
            pending_positions=[{"ticker": prior_ticker, "direction": "long", "marked_value": 505.0}],
            tickers=(prior_ticker, current_ticker),
            max_positions=int(risk_overrides.get("max_positions", 8)),
            max_short_exposure_pct=0.50,
            margin_cash_buffer_pct=0.0,
        )
        res = bridge.execute_due_intent(
            current, _bar(ticker=current_ticker), acct,
            {"processing_at": EXEC_AT, "opening_prices": {prior_ticker: Decimal("101")}, "portfolio_context": ctx, "recommendation": _rec(ticker=current_ticker)},
            PaperCostModel(),
        )
        assert ledger.intent(prior.intent_id).status == "pending" and res.status == "rejected" and expected in res.reason


@pytest.mark.parametrize("invalid_price", ["NaN", "Infinity", "-Infinity"])
def test_invalid_pending_opening_price_fails_before_any_ledger_mutation(tmp_path, invalid_price):
    with _open_bridge(tmp_path) as (bridge, ledger):
        s1 = _signal(signal_id="prior", strategy="supply_chain", ticker="MSFT", decision_at=datetime(2026, 7, 31, 19, 59, tzinfo=UTC))
        s2 = _signal(signal_id="current")
        ledger.record_signal(s1); ledger.record_signal(s2)
        prior = bridge.stage_intent(_rec(ticker="MSFT", contributors=["supply_chain"]), (s1,), ledger.account_state(), s1.decision_at, MONDAY)
        current = bridge.stage_intent(_rec(), (s2,), ledger.account_state(), s2.decision_at, MONDAY)
        before = ledger.account_state()
        with pytest.raises(ValueError, match="invalid opening price"):
            bridge.execute_due_intent(current, _bar(), before, {"processing_at": EXEC_AT, "opening_prices": {"MSFT": Decimal(invalid_price)}}, PaperCostModel())
        assert ledger.intent(prior.intent_id).status == "pending" and ledger.intent(current.intent_id).status == "pending"
        assert ledger.read_fills() == [] and ledger.account_state() == before


@pytest.mark.parametrize("invalid_high_water", ["NaN", "Infinity", "-Infinity", "-1"])
def test_invalid_authoritative_account_fails_before_any_ledger_mutation(tmp_path, invalid_high_water):
    with _open_bridge(tmp_path) as (bridge, ledger):
        sig = _signal(); ledger.record_signal(sig)
        intent = bridge.stage_intent(_rec(), (sig,), ledger.account_state(), sig.decision_at, MONDAY)
        before = ledger.account_state()
        invalid = replace(before, high_water_mark=Decimal(invalid_high_water))
        with patch.object(ledger, "account_state", return_value=invalid):
            with pytest.raises(ValueError, match="authoritative high_water_mark"):
                bridge.execute_due_intent(intent, _bar(), invalid, {"processing_at": EXEC_AT}, PaperCostModel())
        assert ledger.intent(intent.intent_id).status == "pending" and ledger.read_fills() == [] and ledger.account_state() == before


def test_exact_decimal_cost_parity_approved_qty_cap_and_short_bp_deposit(tmp_path):
    """IR-B3 (exact Decimal cost parity px=33.34), IR-B1 (approved_qty parity), IR-B2 (short BP/0.50 cap)."""
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.config import RiskGateSettings
    from tradingagents.strategies.trading_calendar import previous_session, session_close

    dec_at = session_close(FRIDAY)
    exec_at = session_close(MONDAY) + timedelta(minutes=20)
    cost_model = PaperCostModel()

    # IR-B3: exact Decimal parity on px=33.34 qty=1 -> fills with buying_power == 0 (never negative).
    px = Decimal("33.34")
    est = cost_model.estimate_entry_cost(1, px, "buy")
    expected_fill = px * (Decimal("1") + cost_model.slippage_bps / Decimal("10000"))
    assert est == abs(expected_fill - px)

    cfg_b3 = replace(DEFAULT_GENERATION_CONFIG, risk_gate=RiskGateSettings(min_position_value=1.0, max_position_pct=1.0))
    l_b3 = PortfolioLedger(tmp_path / "b3.db", "c_b3", px + est)
    try:
        sig = SignalRecord("s-b3", "ep", "pol", "ek-b3", "earnings_call", "TINY", "long", dec_at, dec_at, FRIDAY, px, dec_at, "ev-b3")
        l_b3.record_signal(sig)
        bridge_b3 = ExecutionBridge(cfg_b3, ledger=l_b3)
        intent_b3 = bridge_b3.stage_intent(
            TradeRecommendation("TINY", "long", 1.0, 0.9, "exact", ["earnings_call"]),
            (sig,), l_b3.account_state(), dec_at, MONDAY, approved_qty=1,
        )
        assert bridge_b3.execute_due_intent(intent_b3, _bar(MONDAY, ticker="TINY", open_="33.34", low="33.34", high="33.34", close="33.34", fetched_at=exec_at), l_b3.account_state(), {"processing_at": exec_at}, cost_model).status == "filled"
        acct_after = l_b3.account_state()
        assert acct_after.cash >= Decimal("0") and acct_after.buying_power == Decimal("0")
    finally:
        l_b3.close()

    # IR-B1: stage_intent honors exact approved_qty without exceeding staged_cap_notional.
    cfg_b1 = replace(DEFAULT_GENERATION_CONFIG, risk_gate=RiskGateSettings(min_position_value=100.0, max_position_pct=0.25))
    l_b1 = PortfolioLedger(tmp_path / "b1.db", "c_b1", Decimal("10000"))
    try:
        s_a = SignalRecord("s-a", "ep", "pol", "ek-a", "earnings_call", "AAA", "long", dec_at, dec_at, FRIDAY, Decimal("250"), dec_at, "ev-a")
        l_b1.record_signal(s_a)
        bridge_b1 = ExecutionBridge(cfg_b1, ledger=l_b1)
        staged = bridge_b1.stage_intent(
            TradeRecommendation("AAA", "long", 0.25, 0.9, "r1", ["earnings_call"]),
            (s_a,), l_b1.account_state(), dec_at, MONDAY,
            meta={"staged_cap_notional": "2500"}, approved_qty=9,
        )
        assert staged.requested_qty == 9 and Decimal(staged.requested_qty) * Decimal("250") <= Decimal("2500")
    finally:
        l_b1.close()

    # IR-B2: short stage_intent without approved_qty caps at buying_power / 0.50.
    cfg_b2 = replace(DEFAULT_GENERATION_CONFIG, risk_gate=RiskGateSettings(long_only=False, min_position_value=100.0, max_position_pct=0.95))
    l_b2 = PortfolioLedger(tmp_path / "b2.db", "c_b2", Decimal("10000"))
    try:
        zero_cost = PaperCostModel({"slippage_bps": 0, "commission_per_fill": 0, "other_fee_per_fill": 0})
        bridge_b2 = ExecutionBridge(cfg_b2, ledger=l_b2)
        s_hold = SignalRecord("s-hold", "ep", "pol", "ek-hold", "earnings_call", "SPY", "long", dec_at - timedelta(days=2), dec_at - timedelta(days=2), previous_session(FRIDAY), Decimal("100"), dec_at - timedelta(days=2), "ev-hold")
        l_b2.record_signal(s_hold)
        hold_i = OrderIntent("int-hold", ("s-hold",), "c_b2", "buy", 90, s_hold.decision_at, FRIDAY, "next_session_open", "pending", None, None)
        l_b2.stage_intent(hold_i)
        spy_bar = _bar(FRIDAY, ticker="SPY", open_="100", low="100", high="100", close="100", fetched_at=dec_at + timedelta(minutes=5))
        assert bridge_b2.execute_due_intent(hold_i, spy_bar, l_b2.account_state(), {"processing_at": dec_at + timedelta(minutes=10)}, zero_cost).status == "filled"
        l_b2.record_marks(FRIDAY, {"SPY": spy_bar}, dec_at + timedelta(minutes=5), persist_all=True)

        s_sh = SignalRecord("s-sh", "ep", "pol", "ek-sh", "supply_chain", "MSFT", "short", dec_at, dec_at, FRIDAY, Decimal("100"), dec_at, "ev-sh")
        l_b2.record_signal(s_sh)
        acct_b2 = l_b2.account_state(max_mark_session=FRIDAY)
        assert acct_b2.net_equity == Decimal("10000") and acct_b2.buying_power == Decimal("1000")
        sh_intent = bridge_b2.stage_intent(
            TradeRecommendation("MSFT", "short", 0.30, 0.85, "short", ["supply_chain"]),
            (s_sh,), acct_b2, dec_at, MONDAY,
        )
        assert sh_intent.requested_qty == 20
        assert Decimal(l_b2.intent_meta(sh_intent.intent_id)["staged_cap_notional"]) == Decimal("2000")
    finally:
        l_b2.close()
