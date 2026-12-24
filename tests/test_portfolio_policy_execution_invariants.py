"""Regression coverage for policy-aware next-open execution invariants."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import GenerationConfig, SIZE_PROFILES
from tradingagents.strategies.execution import Fill, MarketBar, OrderIntent, SignalRecord, stable_id
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import MissingMarkError, PortfolioLedger
from tradingagents.strategies.trading.portfolio_policy import PortfolioRiskContext
from tradingagents.strategies.trading_calendar import session_close

UTC = timezone.utc
FRIDAY, MONDAY, TUESDAY = date(2026, 7, 31), date(2026, 8, 3), date(2026, 8, 4)
PROCESSED = datetime(2026, 8, 3, 22, tzinfo=UTC)
_VOL_TICKERS = {
    "AAPL", "DUE", "FIRST", "FUTURE", "GAP", "HELD", "HIGH",
    "LOW0", "LOW1", "LOW2", "LOW3", "MSFT", "NEW", "OLD", "SECOND", "SMALL", "TODAY", "TOO_BIG",
}


class _Prices:
    def __init__(self, bars: dict[tuple[str, date], MarketBar]) -> None:
        self.bars = bars

    def get_daily_bars(self, tickers, start, end, adjusted=False):
        return {k: v for k, v in self.bars.items() if k[0] in tickers and start <= k[1] <= end}

    def get_corporate_actions(self, tickers, session):
        return []

    def get_total_return_closes(self, symbols, start, end):
        return {(s, d): AdjustedClose(s, d, Decimal("100"), "fixture", PROCESSED) for s in symbols for d in (start, end)}


def _bar(ticker: str, session: date, open_: str = "100", close: str = "100") -> MarketBar:
    o, c = Decimal(open_), Decimal(close)
    return MarketBar(ticker, session, o, max(o, c), min(o, c), c, "alpaca-sip-1d-raw", PROCESSED, False)


def _profile(*, max_positions: int = 5, max_position_pct: float = 0.25):
    return replace(
        SIZE_PROFILES["5k"], max_positions=max_positions, max_position_pct=max_position_pct,
        cash_reserve_pct=0.0, sector_concentration_cap=1.0,
        max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0,
    )


def _config(profile) -> GenerationConfig:
    return replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=float(profile.total_capital),
        risk_gate=replace(
            DEFAULT_GENERATION_CONFIG.risk_gate, max_positions=profile.max_positions,
            max_position_pct=profile.max_position_pct, min_position_value=profile.min_position_value,
            long_only=not profile.short_eligible,
        ),
    )


def _signal(ticker: str, ref: date, *, suffix: str) -> SignalRecord:
    cutoff = session_close(ref)
    return SignalRecord(
        stable_id("signal", ticker, ref, suffix), "epoch", "policy", f"event-{suffix}", "strategy",
        ticker, "long", cutoff, cutoff, ref, Decimal("100"), cutoff, stable_id("evidence", suffix),
    )


def _stage_entry(
    ledger: PortfolioLedger, executor: SessionExecutor, ticker: str, eligible: date, qty: int,
    *, suffix: str, vols: dict[str, object] | None = None, ref: date = FRIDAY,
) -> OrderIntent:
    sig = _signal(ticker, ref, suffix=suffix)
    ledger.record_signal(sig)
    policy = executor.portfolio_policy_config
    assert policy is not None
    meta = {
        "sector": "Test", "event_key": sig.event_key, "source_event_keys": [f"source-{suffix}"],
        "strategy_tags": [sig.strategy], "risk_tags": [f"event:{suffix}"],
        "annualized_volatility": dict(vols) if vols is not None else {t: policy.annualized_volatility_floor for t in _VOL_TICKERS},
    }
    intent = OrderIntent(
        stable_id("intent", ticker, eligible, qty, suffix), (sig.signal_id,), ledger.cohort_id,
        "buy", qty, session_close(ref), eligible, "next_session_open", "pending", None, None,
    )
    ledger.stage_intent(intent, meta=meta)
    return intent


def _apply_fill(ledger: PortfolioLedger, intent: OrderIntent, session: date) -> Fill:
    f = Fill(
        stable_id("fill", intent.intent_id, session), intent.intent_id, intent.side, session,
        PROCESSED, PROCESSED, Decimal("100"), Decimal("100"), intent.requested_qty,
        Decimal("0"), Decimal("0"), Decimal("0"),
    )
    ledger.apply_fill(intent, f)
    return f


def _stage_sell(ledger: PortfolioLedger, ticker: str, lot_id: str, qty: int, suffix: str) -> OrderIntent:
    sig = _signal(ticker, FRIDAY, suffix=suffix)
    ledger.record_signal(sig)
    ex = OrderIntent(
        f"exit-{suffix}", (sig.signal_id,), ledger.cohort_id, "sell", qty,
        session_close(FRIDAY), MONDAY, "next_session_open", "pending", None, None,
    )
    ledger.stage_exit_intent(ex, ((lot_id, qty),))
    return ex


def _term_reason(ledger: PortfolioLedger, intent_id: str) -> str | None:
    return ledger.connection.execute(
        "SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (intent_id,)
    ).fetchone()[0]


def test_exit_runs_before_execution_policy_binding_and_frees_entry_capacity(tmp_path) -> None:
    profile = _profile(max_position_pct=0.95)
    ledger = PortfolioLedger(tmp_path / "p.db", "cohort", Decimal("5000"))
    try:
        ex = SessionExecutor(ledger, _config(profile), size_profile=profile)
        old = _stage_entry(ledger, ex, "OLD", FRIDAY, 49, suffix="old")
        exit_intent = _stage_sell(ledger, "OLD", stable_id("lot", _apply_fill(ledger, old, FRIDAY).fill_id), 49, "old")
        entry = _stage_entry(ledger, ex, "NEW", MONDAY, 40, suffix="new")
        res = ex.execute_open_and_mark(MONDAY, "epoch", _Prices({("OLD", MONDAY): _bar("OLD", MONDAY), ("NEW", MONDAY): _bar("NEW", MONDAY)}), {}, PROCESSED)
        assert res.valid and ledger.intent(exit_intent.intent_id).status == "filled" and ledger.intent(entry.intent_id).status == "filled"
    finally:
        ledger.close()


def test_execution_context_excludes_self_prices_due_at_open_and_keeps_future_reservations(tmp_path) -> None:
    profile = _profile(max_position_pct=0.25)
    ledger = PortfolioLedger(tmp_path / "p.db", "cohort", Decimal("5000"))
    try:
        ex = SessionExecutor(ledger, _config(profile), size_profile=profile)
        current = _stage_entry(ledger, ex, "GAP", MONDAY, 5, suffix="gap")
        future = _stage_entry(ledger, ex, "FUTURE", TUESDAY, 7, suffix="future")
        baseline = PortfolioRiskContext(
            portfolio_value=5000.0, cash=5000.0, positions=(), pending_positions=(), sectors={},
            annualized_volatility={}, earnings_dates={}, short_interest={}, borrow_available={},
            margin_used=0.0, consumed_event_keys=frozenset(), config=ex.portfolio_policy_config,
        )
        ctx = ex._current_intent_policy_context(MONDAY, current.intent_id, {"GAP": Decimal("250")}, {}, baseline)
        assert [p.ticker for p in ctx.pending_positions] == ["FUTURE"]
        assert ctx.pending_positions[0].weight == pytest.approx(0.14)
        all_pending = ex._policy_pending_with_execution_prices(MONDAY, ledger.policy_pending_entry_projection(), {"GAP": Decimal("250")})
        assert {r["intent_id"] for r in all_pending} == {current.intent_id, future.intent_id}
        assert next(r for r in all_pending if r["intent_id"] == current.intent_id)["marked_value"] == Decimal("1250")
    finally:
        ledger.close()


def test_post_exit_fill_revalidation_uses_exact_staged_volatility(tmp_path) -> None:
    profile = _profile(max_positions=6)
    ledger = PortfolioLedger(tmp_path / "p.db", "cohort", Decimal("5000"))
    try:
        cfg = _config(profile)
        cfg = replace(cfg, risk_gate=replace(cfg.risk_gate, per_strategy_max=10))
        ex = SessionExecutor(ledger, cfg, size_profile=profile)
        vols = {**{f"LOW{i}": 0.15 for i in range(4)}, "HIGH": 1.0}
        existing = []
        for i in range(4):
            it = _stage_entry(ledger, ex, f"LOW{i}", FRIDAY, 5, suffix=f"low-{i}", vols=vols)
            existing.append((it, _apply_fill(ledger, it, FRIDAY)))
        ledger.record_marks(MONDAY, {f"LOW{i}": _bar(f"LOW{i}", MONDAY) for i in range(4)}, PROCESSED)
        _stage_sell(ledger, "LOW0", stable_id("lot", existing[0][1].fill_id), existing[0][0].requested_qty, "low-0")
        cand = _stage_entry(ledger, ex, "HIGH", MONDAY, 2, suffix="high", vols=vols)
        bars = {(t, MONDAY): _bar(t, MONDAY) for t in ("LOW0", "LOW1", "LOW2", "LOW3", "HIGH")}
        res = ex.execute_open_and_mark(MONDAY, "epoch", _Prices(bars), {}, PROCESSED)
        assert res.valid and ledger.intent(cand.intent_id).status == "rejected"
        assert _term_reason(ledger, cand.intent_id) == "portfolio_policy:max_risk_contribution"
        assert ledger.intent_meta(cand.intent_id)["annualized_volatility"]["HIGH"] == 1.0
        assert {p["ticker"] for p in ledger.open_positions()} == {"LOW1", "LOW2", "LOW3"}
    finally:
        ledger.close()


def test_sequential_intent_rebuild_preserves_current_pending_and_self_volatility(tmp_path) -> None:
    profile = _profile(max_positions=6)
    ledger = PortfolioLedger(tmp_path / "p.db", "cohort", Decimal("5000"))
    try:
        ex = SessionExecutor(ledger, _config(profile), size_profile=profile)
        _apply_fill(ledger, _stage_entry(ledger, ex, "HELD", MONDAY, 2, suffix="held"), MONDAY)
        due = _stage_entry(ledger, ex, "DUE", MONDAY, 1, suffix="due")
        _stage_entry(ledger, ex, "FUTURE", TUESDAY, 1, suffix="future")
        baseline = PortfolioRiskContext(
            portfolio_value=5000.0, cash=4800.0, positions=(), pending_positions=(),
            sectors={"HELD": "Held", "DUE": "Due", "FUTURE": "Future"},
            annualized_volatility={"HELD": 0.75, "DUE": 1.0, "FUTURE": 0.85},
            earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0,
            consumed_event_keys=frozenset(), config=ex.portfolio_policy_config,
        )
        rebuilt = ex._current_intent_policy_context(MONDAY, due.intent_id, {"DUE": Decimal("100"), "HELD": Decimal("100")}, {}, baseline)
        assert [p.ticker for p in rebuilt.positions] == ["HELD"]
        assert [p.ticker for p in rebuilt.pending_positions] == ["FUTURE"]
        assert rebuilt.annualized_volatility == {"HELD": 0.75, "DUE": 1.0, "FUTURE": 0.85}
    finally:
        ledger.close()


def test_tampered_volatility_and_unmarked_lot_fail_closed(tmp_path) -> None:
    profile = _profile(max_positions=6)
    ledger = PortfolioLedger(tmp_path / "p1.db", "cohort", Decimal("5000"))
    try:
        ex = SessionExecutor(ledger, _config(profile), size_profile=profile)
        entry = _stage_entry(ledger, ex, "AAPL", MONDAY, 1, suffix="bad-vol", vols={"AAPL": "not-a-number"})
        with pytest.raises(ValueError, match="not-a-number"):
            ex.execute_open_and_mark(MONDAY, "epoch", _Prices({("AAPL", MONDAY): _bar("AAPL", MONDAY)}), {}, PROCESSED)
        assert ledger.intent(entry.intent_id).status == "pending" and ledger.read_fills(MONDAY, MONDAY) == []
    finally:
        ledger.close()

    ledger2 = PortfolioLedger(tmp_path / "p2.db", "cohort", Decimal("5000"))
    try:
        ex2 = SessionExecutor(ledger2, _config(profile), size_profile=profile)
        _apply_fill(ledger2, _stage_entry(ledger2, ex2, "TODAY", MONDAY, 2, suffix="today"), MONDAY)
        assert ledger2.policy_open_lot_projection(MONDAY)[0]["mark"] == Decimal("100")
        _apply_fill(ledger2, _stage_entry(ledger2, ex2, "OLD", FRIDAY, 2, suffix="unmarked"), FRIDAY)
        with pytest.raises(MissingMarkError, match="missing persisted raw mark for OLD/2026-08-03"):
            ledger2.policy_open_lot_projection(MONDAY)
    finally:
        ledger2.close()


def test_due_entry_ordering_rejection_capacity_and_crash_rollback(tmp_path) -> None:
    # Earlier due fill consumes max_positions=1 before second due entry.
    p1 = _profile(max_positions=1)
    l1 = PortfolioLedger(tmp_path / "l1.db", "cohort", Decimal("5000"))
    try:
        ex1 = SessionExecutor(l1, _config(p1), size_profile=p1)
        first = _stage_entry(l1, ex1, "FIRST", MONDAY, 5, suffix="first")
        second = _stage_entry(l1, ex1, "SECOND", MONDAY, 5, suffix="second")
        res = ex1.execute_open_and_mark(MONDAY, "epoch", _Prices({("FIRST", MONDAY): _bar("FIRST", MONDAY), ("SECOND", MONDAY): _bar("SECOND", MONDAY)}), {}, PROCESSED)
        assert res.valid and l1.intent(first.intent_id).status == "filled" and l1.intent(second.intent_id).status == "rejected"
        assert _term_reason(l1, second.intent_id) == "portfolio_policy:max_positions"
    finally:
        l1.close()

    # Earlier due rejection does not reserve capacity for later entry.
    p2 = _profile(max_position_pct=0.25)
    l2 = PortfolioLedger(tmp_path / "l2.db", "cohort", Decimal("5000"))
    try:
        ex2 = SessionExecutor(l2, _config(p2), size_profile=p2)
        rej = _stage_entry(l2, ex2, "TOO_BIG", MONDAY, 20, suffix="too-big")
        acc = _stage_entry(l2, ex2, "SMALL", MONDAY, 5, suffix="small")
        res = ex2.execute_open_and_mark(MONDAY, "epoch", _Prices({("TOO_BIG", MONDAY): _bar("TOO_BIG", MONDAY), ("SMALL", MONDAY): _bar("SMALL", MONDAY)}), {}, PROCESSED)
        assert res.valid and l2.intent(rej.intent_id).status == "rejected" and l2.intent(acc.intent_id).status == "filled"
    finally:
        l2.close()

    # Entry phase crash rolls back cleanly and restart succeeds.
    p3 = _profile()
    cfg3 = _config(p3)
    l3 = PortfolioLedger(tmp_path / "l3.db", "cohort", Decimal("5000"))
    try:
        ex3 = SessionExecutor(l3, cfg3, size_profile=p3)
        entry = _stage_entry(l3, ex3, "AAPL", MONDAY, 2, suffix="restart")
        with pytest.raises(RuntimeError, match="injected entry crash"):
            SessionExecutor(l3, cfg3, size_profile=p3, after_phase_mutation=lambda ph: (_ for _ in ()).throw(RuntimeError("injected entry crash")) if ph == "execute_entries" else None).execute_open_and_mark(
                MONDAY, "epoch", _Prices({("AAPL", MONDAY): _bar("AAPL", MONDAY)}), {}, PROCESSED
            )
        assert l3.intent(entry.intent_id).status == "pending" and l3.read_fills(MONDAY, MONDAY) == []
        assert SessionExecutor(l3, cfg3, size_profile=p3).execute_open_and_mark(
            MONDAY, "epoch", _Prices({("AAPL", MONDAY): _bar("AAPL", MONDAY)}), {}, PROCESSED
        ).valid and l3.intent(entry.intent_id).status == "filled"
    finally:
        l3.close()
