"""Native boundary regressions for the accounting audit and causal paper clock."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
import json

import httpx, pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.execution import CorporateAction, Fill, MarketBar, OrderIntent, SignalRecord, stable_id
from tradingagents.strategies.execution.price_source import AdjustedClose, AlpacaCorporateActionsSource, CorporateActionValidationError
from tradingagents.strategies.orchestration.metric_epoch_context import build_epoch_context
from tradingagents.strategies.orchestration.session_executor import SessionExecutor, SessionInputBundle
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close, session_open

THU, FRI, MON = date(2026, 7, 30), date(2026, 7, 31), date(2026, 8, 3)


def at(s: date):
    return session_close(s) + timedelta(hours=2)


def bar(t: str, s: date = MON, p: str = "100", low: str | None = None) -> MarketBar:
    px = D(p)
    return MarketBar(t, s, px, px + 1, D(low) if low else px - 1, px, "alpaca-sip-1d-raw", at(s), False)


def cfg(**risk) -> dict:
    return {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": 10000,
            "portfolio_policy": DEFAULT_GENERATION_CONFIG.portfolio_policy.to_dict(),
            "risk_gate": {"long_only": False, "min_position_value": 1, "max_position_pct": 1, "max_positions": 8, "per_strategy_max": 8, **risk},
            "short_selling": {"borrow_cost_reject_above": "0.05"},
            "paper_ledger": {"pricing_version": "raw-alpaca-sip-v1", "slippage_bps": "10", "benchmark_symbols": ["SPY", "BIL"]},
        },
    }


def _alloc_lots(l: PortfolioLedger, t: str, side: str, qty: int) -> tuple[tuple[str, int], ...]:
    rows = l.connection.execute(
        "SELECT lot_id, open_qty FROM lots WHERE cohort_id = ? AND ticker = ? AND direction = ? AND open_qty > 0 ORDER BY opened_session, lot_id",
        (l.cohort_id, t, "long" if side == "sell" else "short"),
    ).fetchall()
    rem, out = qty, []
    for lid, oq in rows:
        if rem <= 0:
            break
        take = min(rem, int(oq))
        if take > 0:
            out.append((str(lid), take)); rem -= take
    return tuple(out)


def intent(l: PortfolioLedger, key: str, t: str = "AAPL", side: str = "buy", qty: int = 10, ref: date = FRI, due: date = MON, stop: str | None = None) -> OrderIntent:
    stamp = session_close(ref)
    sig = SignalRecord(f"s-{key}", "epoch", "policy", f"e-{key}", "strategy", t, "short" if side in ("short", "cover") else "long", stamp, stamp, ref, D("100"), stamp, key)
    l.record_signal(sig)
    o = OrderIntent(f"i-{key}", (sig.signal_id,), l.cohort_id, side, qty, stamp, due, "resting_stop" if stop else "next_session_open", "pending", D(stop) if stop else None, None)
    l.stage_exit_intent(o, _alloc_lots(l, t, side, qty)) if side in ("sell", "cover") else l.stage_intent(o)
    return o


def seed(l: PortfolioLedger, t: str = "AAPL", qty: int = 10, side: str = "buy", mark: bool = True) -> OrderIntent:
    o = intent(l, f"seed-{t}", t, side, qty, THU, FRI)
    l.apply_fill(o, Fill(f"f-{t}", o.intent_id, side, FRI, session_open(FRI), at(FRI), D("100"), D("100"), qty, D(0), D(0), D(0)), borrow_rate=D(".01") if side == "short" else None)
    if mark:
        l.mark(FRI, {t: bar(t, FRI)}, "epoch", at(FRI))
    return o


def bundle(bars: dict[str, MarketBar], actions=(), benchmarks=("SPY", "BIL")) -> SessionInputBundle:
    bm = {(s, MON): AdjustedClose(s, MON, D(100), "fixture-adjusted", at(MON), previous_session(MON), D(100)) for s in benchmarks}
    return SessionInputBundle(MON, tuple(sorted(bars)), {(t, MON): b for t, b in bars.items()}, tuple(actions), bm)


@contextmanager
def _open_ledger(tmp_path, cash: int = 1000):
    l = PortfolioLedger(tmp_path / "p.db", "cohort", D(cash))
    try:
        yield l
    finally:
        l.close()


@pytest.fixture
def ledger(tmp_path):
    with _open_ledger(tmp_path, 10000) as l:
        yield l


def _crash_on(target_phase: str):
    return lambda p: (_ for _ in ()).throw(RuntimeError("crash")) if p == target_phase else None


def test_net_daily_loss_is_durable_at_admission(ledger):
    seed(ledger); intent(ledger, "exit", side="sell"); new = intent(ledger, "new", "MSFT", qty=1)
    b = bundle({"AAPL": bar("AAPL", p="60"), "MSFT": bar("MSFT")})
    with pytest.raises(RuntimeError):
        SessionExecutor(ledger, cfg(), after_phase_commit=_crash_on("execute_exits")).execute_open_and_mark(MON, "epoch", b, {}, at(MON))
    assert SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", b, {}, at(MON)).valid and ledger.intent(new.intent_id).status == "rejected"


def test_split_open_mark_and_costed_cap(ledger):
    profile = replace(SIZE_PROFILES["5k"], total_capital=10000, max_position_pct=0.1, cash_reserve_pct=0.0, sector_concentration_cap=1.0, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0)
    seed(ledger); new = intent(ledger, "new", "MSFT", qty=11)
    r = SessionExecutor(ledger, cfg(max_position_pct=0.1), size_profile=profile).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p="50"), "MSFT": bar("MSFT")}, [CorporateAction("split", "AAPL", MON, "split", D(2), None, "fixture", at(MON), True)]), {}, at(MON))
    assert r.valid and ledger.intent(new.intent_id).status == "rejected"


@pytest.mark.parametrize("stop_price,opening,low,expected", [("95", "90", "89", "rejected"), ("95", "100", "90", "rejected")])
def test_stop_cooldown_and_intraday_cash_causality(tmp_path, stop_price, opening, low, expected):
    with _open_ledger(tmp_path) as l:
        seed(l); intent(l, "stop", side="sell", stop=stop_price); new = intent(l, "new", qty=1)
        c = cfg(); c["autoresearch"]["risk_discipline"] = {"reentry_cooldown_days": 7}
        r = SessionExecutor(l, c).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p=opening, low=low)}), {}, at(MON))
        assert r.valid and l.intent(new.intent_id).status == expected
        assert l.read_fills(MON, MON)[0].effective_at == (session_open(MON) if opening == "90" else session_close(MON))


def test_cost_reserve(tmp_path):
    profile = replace(SIZE_PROFILES["5k"], total_capital=1000, max_position_pct=1.0, cash_reserve_pct=0.1, sector_concentration_cap=1.0, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0)
    with _open_ledger(tmp_path) as l:
        new = intent(l, "new", "MSFT", qty=9)
        c = cfg(); c["autoresearch"]["total_capital"] = 1000
        r = SessionExecutor(l, c, size_profile=profile).execute_open_and_mark(MON, "epoch", bundle({"MSFT": bar("MSFT")}), {}, at(MON))
        fills = l.read_fills(MON, MON)
        assert r.valid and l.intent(new.intent_id).status == "filled" and len(fills) == 1 and fills[0].quantity == 8 and l.account_state().cash >= D("100")


@pytest.mark.parametrize("payload", [
    {"corporate_actions": {"cash_dividends": [{"symbol": "AAPL", "ex_date": str(MON), "rate": None}], "forward_splits": [], "reverse_splits": []}, "next_page_token": None},
    {"corporate_actions": {"cash_dividends": [{"symbol": "AAPL", "ex_date": str(MON), "rate": float("nan")}], "forward_splits": [], "reverse_splits": []}, "next_page_token": None},
    {"corporate_actions": {"cash_dividends": ["malformed"]}, "next_page_token": None},
    {"corporate_actions": {"forward_splits": ["malformed"]}, "next_page_token": None},
])
def test_missing_or_malformed_action_evidence_rejects(monkeypatch, payload):
    monkeypatch.setenv("ALPACA_API_KEY", "test"); monkeypatch.setenv("ALPACA_SECRET_KEY", "test")
    raw = json.dumps(payload, allow_nan=True).encode("utf-8")
    src = AlpacaCorporateActionsSource(now=lambda: at(MON), get=lambda *a, **kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw))
    with pytest.raises(CorporateActionValidationError):
        src.get_corporate_actions(["AAPL"], MON)


def test_split_before_dividend_independent_of_ids(ledger):
    seed(ledger)
    ledger.apply_corporate_actions(MON, [CorporateAction("z-split", "AAPL", MON, "split", D(2), None, "fixture", at(MON), True), CorporateAction("a-dividend", "AAPL", MON, "cash_dividend", None, D(1), "fixture", at(MON), True)], at(MON))
    assert ledger.account_state().cash == D(9000) and ledger.account_state().dividend_receivable == D(20)


def test_weekend_short_cost_survives_close_and_late_resume(ledger):
    seed(ledger, side="short"); intent(ledger, "cover", side="cover")
    b = bundle({"AAPL": bar("AAPL")})
    with pytest.raises(RuntimeError):
        SessionExecutor(ledger, cfg(), after_phase_commit=_crash_on("execute_entries")).execute_open_and_mark(MON, "epoch", b, {"AAPL": D(".01")}, at(MON))
    r = SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", b, {"AAPL": D(".01")}, at(MON))
    assert r.valid and r.snapshot.borrow_cost == D("0.0822")


def test_winning_exits_offset_losing_exits_in_daily_gate(ledger):
    seed(ledger, mark=False); seed(ledger, t="WIN", mark=False)
    ledger.mark(FRI, {t: bar(t, FRI) for t in ("AAPL", "WIN")}, "epoch", at(FRI))
    intent(ledger, "loss", side="sell"); intent(ledger, "win", "WIN", "sell"); new = intent(ledger, "new", "MSFT", qty=1)
    r = SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p="60"), "WIN": bar("WIN", p="140"), "MSFT": bar("MSFT")}), {}, at(MON))
    assert r.valid and ledger.intent(new.intent_id).status == "filled" and ledger.session_realized_net(MON) == D("-2")


@pytest.mark.parametrize("phase", ["accrue_borrow", "execute_entries"])
@pytest.mark.parametrize("carried", [True, False])
def test_short_delayed_resume_uses_bound_validation_and_exactly_once_cost(ledger, phase, carried):
    seed(ledger, side="short") if carried else intent(ledger, "new", side="short")
    b = bundle({"AAPL": bar("AAPL")})
    with pytest.raises(RuntimeError):
        SessionExecutor(ledger, cfg(), after_phase_commit=_crash_on(phase)).execute_open_and_mark(MON, "epoch", b, {"AAPL": D(".01")}, at(MON))
    r = SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", b, {"AAPL": D(".01")}, at(MON))
    assert r.valid and r.snapshot.borrow_cost == (D(".0822") if carried else D(0))
    assert SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", b, {"AAPL": D(".01")}, at(MON) + timedelta(days=8)).snapshot == r.snapshot


def test_marked_short_collateral_and_intraday_stop_isolation(tmp_path):
    with _open_ledger(tmp_path / "short") as l:
        seed(l, side="short"); new = intent(l, "new", "MSFT", qty=1)
        r = SessionExecutor(l, cfg(max_drawdown_pct=1)).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p="140"), "MSFT": bar("MSFT")}), {"AAPL": D(".01")}, at(MON))
        assert r.valid and l.intent(new.intent_id).status == "rejected" and r.snapshot.margin_used == D(2100) and l.account_state().buying_power < 0
    with _open_ledger(tmp_path / "stop") as l2:
        seed(l2); intent(l2, "stop", side="sell", stop="95"); new2 = intent(l2, "new", "MSFT", qty=1)
        r2 = SessionExecutor(l2, cfg()).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", low="90"), "MSFT": bar("MSFT")}), {}, at(MON))
        assert r2.valid and l2.intent(new2.intent_id).status == "rejected" and l2.read_fills(MON, MON)[0].effective_at == session_close(MON)


def test_cooldown_counts_exchange_sessions_and_uses_persisted_stops(ledger):
    seed(ledger); intent(ledger, "stop", side="sell", stop="95")
    SessionExecutor(ledger, cfg()).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p="90")}), {}, at(MON))
    cursor = MON
    for _ in range(7):
        assert ledger.cooling_tickers(cursor, 7) == {"AAPL"}
        cursor = next_session(cursor)
    assert ledger.cooling_tickers(cursor, 7) == set()


def _policy_cfg(profile):
    return replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=float(profile.total_capital),
        risk_gate=replace(
            DEFAULT_GENERATION_CONFIG.risk_gate,
            max_positions=profile.max_positions,
            max_position_pct=profile.max_position_pct,
            min_position_value=profile.min_position_value,
            long_only=not profile.short_eligible,
        ),
    )


def _stage_policy_entry(l: PortfolioLedger, ex: SessionExecutor, tk: str, eligible: date, qty: int, *, suffix: str, ref: date = FRI, ref_close: D = D(100)) -> OrderIntent:
    cutoff = session_close(ref)
    sig = SignalRecord(stable_id("signal", tk, ref, suffix), "epoch", "policy", f"event-{suffix}", "strategy", tk, "long", cutoff, cutoff, ref, ref_close, cutoff, stable_id("evidence", suffix))
    l.record_signal(sig)
    policy = ex.portfolio_policy_config
    assert policy is not None
    meta = {"sector": "Test", "event_key": sig.event_key, "source_event_keys": [f"source-{suffix}"], "strategy_tags": [sig.strategy], "risk_tags": [f"event:{suffix}"], "annualized_volatility": {t: policy.annualized_volatility_floor for t in ("AAPL", "HELD", "MSFT")}}
    o = OrderIntent(stable_id("intent", tk, eligible, qty, suffix), (sig.signal_id,), l.cohort_id, "buy", qty, cutoff, eligible, "next_session_open", "pending", None, None)
    l.stage_intent(o, meta=meta)
    return o


@pytest.mark.parametrize("split", [False, True])
def test_default_shared_policy_uses_net_loss_and_coherent_split_open(tmp_path, split):
    profile = SIZE_PROFILES["5k"]
    with _open_ledger(tmp_path, 5000) as l:
        ex = SessionExecutor(l, _policy_cfg(profile), size_profile=profile)
        held = _stage_policy_entry(l, ex, "AAPL", FRI, 5, suffix="held", ref=THU)
        l.apply_fill(held, Fill("seed", held.intent_id, "buy", FRI, session_open(FRI), at(FRI), D(100), D(100), 5, D(0), D(0), D(0)))
        l.mark(FRI, {"AAPL": bar("AAPL", FRI)}, "epoch", at(FRI))
        if split:
            new = _stage_policy_entry(l, ex, "MSFT", MON, 13, suffix="new", ref_close=D(95))
            actions, price = (CorporateAction("split", "AAPL", MON, "split", D(2), None, "fixture", at(MON), True),), "50"
        else:
            new = _stage_policy_entry(l, ex, "MSFT", MON, 2, suffix="new")
            l.stage_exit_intent(OrderIntent("exit", held.signal_ids, l.cohort_id, "sell", 5, session_close(FRI), MON, "next_session_open", "pending", None, None), _alloc_lots(l, "AAPL", "sell", 5))
            actions, price = (), "60"
        r = ex.execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p=price), "MSFT": bar("MSFT")}, actions, ex.benchmark_symbols), {}, at(MON))
        assert ex.policy_enabled and r.valid and l.intent(new.intent_id).status == "rejected"


def test_calendar_financing_epoch_rotation_borrow_fail_closed_and_dup_split(ledger):
    # Contract/cooldown changes rotate epoch identity
    base = build_epoch_context(generation_id="gen_004", generation_commit="abc123", config=DEFAULT_GENERATION_CONFIG)
    cd = build_epoch_context(generation_id="gen_004", generation_commit="abc123", config=replace(DEFAULT_GENERATION_CONFIG, risk_discipline=replace(DEFAULT_GENERATION_CONFIG.risk_discipline, reentry_cooldown_days=14)))
    ct = build_epoch_context(generation_id="gen_004", generation_commit="abc123", config=replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, execution_clock_version="exact-next-xnys-open-v1", cost_model_version="adverse-equity-fill-v1")))
    assert len({base.config_hash, cd.config_hash, ct.config_hash}) == 3

    # Calendar financing uses prior debit and replays
    seed(ledger, qty=110); intent(ledger, "exit", side="sell", qty=110)
    b, c = bundle({"AAPL": bar("AAPL")}), cfg()
    c["autoresearch"]["paper_ledger"]["margin_financing_rate"] = "0.365"
    r = SessionExecutor(ledger, c).execute_open_and_mark(MON, "epoch", b, {}, at(MON))
    assert r.valid and r.snapshot.financing_cost == D(3)
    assert SessionExecutor(ledger, c).execute_open_and_mark(MON, "epoch", b, {}, at(MON) + timedelta(days=7)).snapshot == r.snapshot


def test_missing_borrow_rate_and_duplicate_identical_split(tmp_path):
    with _open_ledger(tmp_path / "br", 10000) as l1:
        new = intent(l1, "new", side="short")
        r = SessionExecutor(l1, cfg(), size_profile=SIZE_PROFILES["50k"]).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL")}), {}, at(MON))
        assert r.valid and l1.intent(new.intent_id).status == "rejected"
    with _open_ledger(tmp_path / "sp", 10000) as l2:
        seed(l2); intent(l2, "exit", side="sell"); new2 = intent(l2, "new", "MSFT", qty=1)
        sp = CorporateAction("split", "AAPL", MON, "split", D(2), None, "fixture", at(MON), True)
        r2 = SessionExecutor(l2, cfg()).execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL", p="34.5"), "MSFT": bar("MSFT")}, [sp, sp]), {}, at(MON))
        assert r2.valid and l2.intent(new2.intent_id).status == "rejected" and l2.opening_equity(MON, {"AAPL": D("34.5"), "MSFT": D(100)}) == D(9690)


@pytest.mark.parametrize("held_pending", [False, True])
def test_costed_policy_rebases_existing_and_pending_exposure(tmp_path, held_pending):
    profile = SIZE_PROFILES["5k"]
    with _open_ledger(tmp_path, 5000) as l:
        ex = SessionExecutor(l, _policy_cfg(profile), size_profile=profile)
        for tk, qty in (("AAPL", 10), ("HELD", 5)):
            if tk == "HELD" and held_pending:
                _stage_policy_entry(l, ex, tk, date(2026, 8, 4), qty, suffix=tk)
            else:
                st = _stage_policy_entry(l, ex, tk, FRI, qty, suffix=tk, ref=THU)
                l.apply_fill(st, Fill(f"seed-{tk}", st.intent_id, "buy", FRI, session_open(FRI), at(FRI), D(100), D(100), qty, D(0), D(0), D(0)))
        l.mark(FRI, {"AAPL": bar("AAPL", FRI)} if held_pending else {t: bar(t, FRI) for t in ("AAPL", "HELD")}, "epoch", at(FRI))
        new = _stage_policy_entry(l, ex, "MSFT", MON, 10, suffix="new")
        r = ex.execute_open_and_mark(MON, "epoch", bundle({"AAPL": bar("AAPL"), "HELD": bar("HELD"), "MSFT": bar("MSFT", p="99.96")}, benchmarks=ex.benchmark_symbols), {}, at(MON))
        fills = l.read_fills(MON, MON)
        assert r.valid and l.intent(new.intent_id).status == "filled" and len(fills) == 1 and fills[0].quantity == 9 and l.account_state().net_equity < D(5000)
