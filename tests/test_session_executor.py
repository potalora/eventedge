from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, GenerationConfig, SIZE_PROFILES
from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.event_identity import canonical_event_key
from tradingagents.strategies.execution import CorporateAction, Fill, MarketBar, OrderIntent, SignalRecord, stable_id
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.orchestration.daily_pipeline import CohortBook, DailyRunner, model_sample_incomplete
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.session_executor import PHASES, SessionExecutor, SessionInputBundle
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close

UTC = timezone.utc
FRIDAY, MONDAY, TUESDAY = date(2026, 7, 31), date(2026, 8, 3), date(2026, 8, 4)
PROCESSED = datetime(2026, 8, 3, 22, tzinfo=UTC)
FRI_PROCESSED = datetime(2026, 7, 31, 22, tzinfo=UTC)
FRI_ADJ = {("SPY", FRIDAY): Decimal("649"), ("BIL", FRIDAY): Decimal("91"), ("VTI", FRIDAY): Decimal("299"), ("VT", FRIDAY): Decimal("129")}
MON_ADJ = {("SPY", MONDAY): Decimal("650"), ("BIL", MONDAY): Decimal("91.1"), ("VTI", MONDAY): Decimal("300"), ("VT", MONDAY): Decimal("130")}
_SYNTH_PATCH = "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon"
_FINALIZE_PATCH = "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee._finalize_recommendations"
_RESOLVE_PATCH = "tradingagents.strategies.orchestration.session_executor.resolve_governed_bars"
_NOW_PATCH = "tradingagents.strategies.orchestration.session_executor._utc_now"


class FakePriceSource:
    def __init__(self, bars=None, actions=None, adjusted=None):
        self.bars = bars or {}
        self.actions = actions or []
        values = adjusted or {"SPY": "650.25", "BIL": "91.10", "VTI": "300", "VT": "130"}
        raw_adj = {
            (sym, sess): (
                val if isinstance(val, AdjustedClose)
                else AdjustedClose(sym, sess, Decimal(str(val)), "fixture-adjusted", datetime.combine(sess, datetime.min.time(), tzinfo=UTC).replace(hour=22))
            )
            for key, val in values.items()
            for sym, sess in [key if isinstance(key, tuple) else (key, MONDAY)]
        }
        self.adjusted = {k: replace(v, previous_session=previous_session(v.session), previous_close=v.close) for k, v in raw_adj.items()}
        self.raw_requests: list[tuple[tuple[str, ...], date, date, bool]] = []

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, adjusted=False):
        self.raw_requests.append((tuple(tickers), start_session, end_session_inclusive, adjusted))
        return {k: v for k, v in self.bars.items() if k[0] in tickers and start_session <= k[1] <= end_session_inclusive}

    def get_corporate_actions(self, tickers, session):
        return [a for a in self.actions if a.ticker in tickers and a.session == session]

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        out = {}
        for sym in symbols:
            cur = self.adjusted.get((sym, end_session_inclusive))
            if cur is not None:
                out[(sym, end_session_inclusive)] = cur
                out[(sym, start_session)] = replace(cur, session=start_session, close=cur.previous_close)
        return out


def _config(**risk_overrides):
    return {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": 1000,
            "risk_gate": {"long_only": False, "min_position_value": 1, "max_position_pct": 1.0, "max_positions": 8, "per_strategy_max": 8, **risk_overrides},
            "short_selling": {"borrow_cost_reject_above": "0.05"},
            "paper_ledger": {"slippage_bps": "10", "margin_financing_rate": "0", "benchmark_symbols": ["SPY", "BIL"]},
        },
    }


def _ledger(tmp_path, cash="1000"):
    return PortfolioLedger(tmp_path / "ledger.db", "cohort", Decimal(cash))


@contextmanager
def _open_ledger(tmp_path, cash="1000"):
    ledger = _ledger(tmp_path, cash=cash)
    try:
        yield ledger
    finally:
        ledger.close()


def _bar(ticker, session=MONDAY, open_="100", close="101", *, source="fixture-raw", fetched_at=None):
    ts = fetched_at or datetime.combine(session, datetime.min.time(), tzinfo=UTC).replace(hour=22)
    op, cl = Decimal(open_), Decimal(close)
    return MarketBar(ticker, session, op, max(op, cl) + Decimal("1"), min(op, cl) - Decimal("1"), cl, source, ts, False)


def _sip_bar(*args, **kwargs):
    return _bar(*args, source="alpaca-sip-1d-raw", **kwargs)


def _div(action_id, ticker="AAPL", amount="1", *, session=MONDAY, source="fixture", observed_at=PROCESSED, verified=True):
    return CorporateAction(action_id, ticker, session, "cash_dividend", None, Decimal(amount), source, observed_at, verified)


def _split(action_id, ticker="AAPL", ratio="2", *, session=MONDAY, source="fixture-action", observed_at=PROCESSED, verified=True):
    return CorporateAction(action_id, ticker, session, "split", Decimal(ratio), None, source, observed_at, verified)


def _signal(ticker, reference_session, *, strategy="strategy", direction="long"):
    cutoff = session_close(reference_session)
    return SignalRecord(
        stable_id("signal", "epoch", strategy, "policy", direction, ticker, reference_session),
        "epoch", "policy", f"event-{ticker}-{reference_session}", strategy, ticker, direction,
        cutoff, cutoff, reference_session, Decimal("100"), cutoff, stable_id("evidence", ticker, reference_session),
    )


def _intent(ledger, ticker, side, eligible_session, qty, *, reference_session=FRIDAY, strategy="strategy"):
    sig = _signal(ticker, reference_session, strategy=strategy, direction="short" if side in {"short", "cover"} else "long")
    ledger.record_signal(sig)
    order = OrderIntent(
        stable_id("intent", ledger.cohort_id, ticker, side, eligible_session, qty),
        (sig.signal_id,), ledger.cohort_id, side, qty, session_close(reference_session),
        eligible_session, "next_session_open", "pending", None, None,
    )
    if side in {"sell", "cover"}:
        direction = "long" if side == "sell" else "short"
        rows = ledger.connection.execute(
            "SELECT lot_id, open_qty FROM lots WHERE cohort_id = ? AND ticker = ? AND direction = ? AND open_qty > 0 ORDER BY opened_session, lot_id",
            (ledger.cohort_id, ticker, direction),
        ).fetchall()
        rem, allocs = qty, []
        for lid, oq in rows:
            if rem <= 0:
                break
            take = min(rem, int(oq))
            if take > 0:
                allocs.append((str(lid), take))
                rem -= take
        ledger.stage_exit_intent(order, tuple(allocs))
    else:
        ledger.stage_intent(order)
    return order


def _open_long(ledger, ticker="OLD", qty=9, *, reference=date(2026, 7, 29), opened=date(2026, 7, 30)):
    order = _intent(ledger, ticker, "buy", opened, qty, reference_session=reference)
    fill = Fill(
        stable_id("fill", order.intent_id, opened, qty), order.intent_id, "buy", opened,
        datetime.combine(opened, datetime.min.time(), tzinfo=UTC).replace(hour=13, minute=30),
        datetime.combine(opened, datetime.min.time(), tzinfo=UTC).replace(hour=22),
        Decimal("100"), Decimal("100"), qty, Decimal("0"), Decimal("0"), Decimal("0"),
    )
    ledger.apply_fill(order, fill)
    return order


def _count(ledger, sql, params=()):
    return int(ledger.connection.execute(sql, params).fetchone()[0])


class _NeverExitStrategy:
    name = "strategy"
    def get_default_params(self, horizon="30d"): return {}
    def check_exit(self, **kwargs): return False, ""


_UNSET_VOLATILITY = object()


def _to_generation_config(config: GenerationConfig | dict | None) -> GenerationConfig:
    if isinstance(config, GenerationConfig):
        return config
    merged = DEFAULT_GENERATION_CONFIG.to_dict()
    ar = config.get("autoresearch", config) if isinstance(config, dict) else {}
    for key in ("total_capital", "thesis_model", "thesis_effort", "bounded_model", "bounded_effort", "portfolio_committee_model", "portfolio_committee_effort", "enabled_strategies", "blocked_tickers"):
        if key in ar:
            merged[key] = ar[key]
    pt = ar.get("paper_trade", {}) if isinstance(ar.get("paper_trade"), dict) else {}
    for k in ("portfolio_committee_model", "portfolio_committee_effort"):
        if k in pt:
            merged[k] = pt[k]
    float_keys = {"borrow_cost_reject_above", "max_position_pct", "min_position_value", "daily_loss_limit_pct", "max_drawdown_pct", "global_stop_loss_pct"}
    for sub in ("paper_ledger", "portfolio_policy", "risk_discipline", "short_selling", "risk_gate"):
        if isinstance(ar.get(sub), dict):
            for k, v in ar[sub].items():
                merged[sub][k] = float(v) if isinstance(v, str) and k in float_keys else v
    return GenerationConfig.from_dict(merged, allow_legacy_keys=True)


class _StageAdapter:
    """Single-cohort test adapter delegating directly to DailyRunner._stage_cohort/_build_exit_specs."""

    def __init__(self, *, config=None, strategies=None, ledger=None, registry=None):
        self.config = deepcopy(config) if isinstance(config, dict) else config
        self.strategies = list(strategies or [_NeverExitStrategy()])
        self.ledger = ledger
        self.data_acquisition = DataAcquisitionService(_to_generation_config(self.config), registry=registry)
        self.ar_config = self.config.setdefault("autoresearch", {}) if isinstance(self.config, dict) else {}

    def _runner_and_book(self, *, size_profile=None, marked_account=None, horizon_override=None):
        typed = _to_generation_config(self.config)
        ar = self.ar_config if isinstance(self.config, dict) else {}
        horizon = str(horizon_override or ar.get("horizon", "30d"))
        pt = ar.get("paper_trade", {}) if isinstance(ar.get("paper_trade"), dict) else {}
        policy_id = str(ar.get("paper_ledger", {}).get("policy_id", "")).strip() or f"foundation-{horizon}"
        profile = size_profile or SIZE_PROFILES["5k"]
        cohort_cfg = typed.with_policy_id(policy_id)
        if size_profile is not None:
            cohort_cfg = cohort_cfg.for_size_profile(profile)
        book = CohortBook(
            config=CohortConfig(self.ledger.cohort_id, str(self.ledger.path.parent), horizon, profile.name, use_llm=bool(pt.get("portfolio_committee_enabled", True))),
            size_profile=profile, cohort_config=cohort_cfg, ledger=self.ledger,
            executor=SessionExecutor(self.ledger, cohort_cfg, size_profile=profile), policy_id=policy_id, marked_account=marked_account,
        )
        runner = object.__new__(DailyRunner)
        runner.config, runner.strategies, runner.data_acquisition, runner.cohorts = typed, list(self.strategies), self.data_acquisition, [book]
        runner._epoch_id = marked_account.epoch_id if marked_account is not None else "epoch"
        runner.generation_db = self.ledger.db
        runner._active_strategy_names = frozenset(s.name for s in runner.strategies)
        runner._disabled_strategies = {}
        runner._session_borrow_cache = None
        runner._borrow_source = None
        return runner, book

    def _build_exit_specs(self, session, cutoff, eligible_session, reference_bars, data, horizon):
        runner, book = self._runner_and_book(horizon_override=horizon)
        return runner._build_exit_specs(book, session, cutoff, eligible_session, reference_bars, data, horizon)

    def screen_and_stage(self, trading_date, data, shared_signals, shared_regime, enrichment, size_profile, marked_account, *, annualized_volatility_evidence=_UNSET_VOLATILITY, model_coverage=None):
        from tests.helpers.pipeline_harness import offline_borrow_source

        session = date.fromisoformat(trading_date)
        runner, book = self._runner_and_book(size_profile=size_profile, marked_account=marked_account)
        if annualized_volatility_evidence is _UNSET_VOLATILITY:
            vol_evidence = {str(s.get("ticker", "")).strip().upper(): 0.25 for s in shared_signals if s.get("ticker")} if size_profile is None else None
        else:
            vol_evidence = annualized_volatility_evidence
        coverage = dict(model_coverage) if model_coverage is not None else ({"complete": False, "reason": "model_deadline_exhausted"} if model_sample_incomplete(shared_signals) else {"complete": True})
        ref_bars = dict(data.get("_execution_reference_bars") or {})
        existing = book.ledger.committee_decision(session, marked_account.epoch_id, book.policy_id)
        if book.ledger.staging_completed(session, marked_account.epoch_id, book.policy_id):
            replay_sigs = book.ledger.read_signals(session, session, epoch_id=marked_account.epoch_id, policy_id=book.policy_id)
            return {
                "signals": [s.__dict__ for s in replay_sigs], "recommendations": [], "intents_staged": [],
                "cutoff_late": [], "regime": dict(shared_regime), "account": marked_account.__dict__,
                "replayed": True, "committee_decision_status": (existing or {}).get("status", {}),
            }
        if existing is None:
            committee = PortfolioCommittee(book.cohort_config, enabled=book.config.use_llm)
            h_recs = committee.synthesize_horizon(horizon=book.config.horizon, signals=list(shared_signals), regime=dict(shared_regime), enrichment=dict(enrichment), model_coverage=coverage)
            h_status = dict(committee.last_decision_status or {"status": "selected" if h_recs else "no_candidates", "model_coverage": dict(coverage), "shared_horizon_synthesis": True})
        else:
            h_recs, h_status = [], {"status": "replayed"}
        borrow_snap = (
            offline_borrow_source(session_close(session)).fetch_snapshot(now=session_close(session))
            if existing is None and any(r.direction == "short" for r in h_recs)
            else None
        )
        prior_any_m, prior_timely_m = book.ledger.read_prior_evaluated_events(marked_account.epoch_id, session)
        with book.ledger.transaction():
            records, raw_timely, late_ids = runner._persist_policy_signals_in_tx(
                book.ledger, session, marked_account.epoch_id, book.policy_id, session_close(session),
                list(shared_signals), (), dict(shared_regime), ref_bars, prior_any_m.get(book.policy_id, set()), prior_timely_m.get(book.policy_id, set()),
            )
            return runner._stage_cohort_in_tx(
                book, session, marked_account.epoch_id, session_close(session), next_session(session),
                list(shared_signals), [], dict(shared_regime), dict(data), ref_bars, vol_evidence or {}, {},
                dict(enrichment), list(h_recs), h_status, coverage, records, raw_timely, late_ids, borrow_snap,
            )


def _friday_stage_setup(tmp_path, *, cash="1000", strategies=None, subdir="state"):
    state_dir = str(tmp_path / subdir)
    config = _config()
    config["autoresearch"].update({"state_dir": state_dir, "horizon": "30d"})
    ledger = PortfolioLedger(Path(state_dir) / "portfolio.db", "cohort", Decimal(cash))
    lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(FRIDAY, "epoch", FakePriceSource(adjusted=FRI_ADJ), {}, FRI_PROCESSED)
    assert lifecycle.snapshot is not None
    return ledger, config, _StageAdapter(config=config, strategies=strategies or [_NeverExitStrategy()], ledger=ledger), lifecycle.snapshot


def _policy_enabled_staging_fixture(tmp_path, *, profile_key="5k", horizon="30d", long_only=True, subdir="state"):
    state_dir = str(tmp_path / subdir)
    profile = SIZE_PROFILES[profile_key]
    config = DEFAULT_GENERATION_CONFIG.to_dict()
    config.update(state_dir=state_dir, horizon=horizon, total_capital=profile.total_capital, paper_trade={"portfolio_committee_enabled": False})
    config["risk_gate"].update(max_positions=profile.max_positions, max_position_pct=profile.max_position_pct, min_position_value=profile.min_position_value, long_only=long_only)
    wrapped = {"autoresearch": config}
    ledger = PortfolioLedger(Path(state_dir) / "portfolio.db", "cohort", Decimal(str(profile.total_capital)))
    lifecycle = SessionExecutor(ledger, wrapped, size_profile=profile).execute_open_and_mark(FRIDAY, "epoch", FakePriceSource(adjusted=FRI_ADJ), {}, FRI_PROCESSED)
    assert lifecycle.snapshot is not None
    engine = _StageAdapter(config=wrapped, strategies=[_NeverExitStrategy()], ledger=ledger)
    cand = {
        "ticker": "AAPL", "direction": "long", "score": 2.0, "strategy": "strategy",
        "event_key": "event-aapl", "source_event_keys": ("native-aapl",), "strategy_tags": ("strategy",),
        "risk_tags": ("event:aapl",), "metadata": {"event_key": "event-aapl", "observed_at": "2026-07-31T19:30:00+00:00"},
    }
    call = {
        "trading_date": FRIDAY.isoformat(), "data": {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
        "shared_signals": [cand], "shared_regime": {}, "enrichment": {"profiles": {"AAPL": {"sector": "Technology"}}},
        "size_profile": profile, "marked_account": lifecycle.snapshot,
    }
    return ledger, engine, call


# ---------------------------------------------------------------------------
# Input bundle, governed bars, and benchmark freshness/clock boundaries
# ---------------------------------------------------------------------------


def test_session_input_bundle_scopes_immutable_governed_evidence():
    shared = SessionInputBundle(MONDAY, ("AAPL", "MSFT"), {("AAPL", MONDAY): _bar("AAPL"), ("MSFT", MONDAY): _bar("MSFT")}, (), FakePriceSource().adjusted, governed_failure_map={"MSFT": "invalid MSFT/2026-08-03"})
    assert shared.for_tickers(("AAPL",)).governed_failure_map == {}
    with pytest.raises(TypeError):
        shared.governed_failure_map["AAPL"] = "invalid AAPL/2026-08-03"


def test_fetch_input_bundle_governed_flag_controls_coordinator():
    source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})
    with patch(_RESOLVE_PATCH, return_value={"AAPL": _bar("AAPL")}) as coord:
        bundle = SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), source, governed=True, processed_at=PROCESSED)
        coord.assert_called_once_with(source, ("AAPL",), MONDAY, now=PROCESSED)
        assert source.raw_requests == [] and bundle.bars == {("AAPL", MONDAY): _bar("AAPL")}

        coord.reset_mock()
        SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), source, governed=False, processed_at=PROCESSED)
        coord.assert_not_called()
        assert len(source.raw_requests) == 1


@pytest.mark.parametrize("spy_fetched,post_now,expect_spy_present", [
    (datetime(2026, 8, 3, 19, tzinfo=UTC), PROCESSED, False),  # pre-close
    (PROCESSED.replace(second=1), PROCESSED.replace(second=2), True),  # after processed_at, before post_now
    (datetime(2026, 8, 4, 22, tzinfo=UTC) - timedelta(hours=24), datetime(2026, 8, 4, 22, tzinfo=UTC), True),  # 24h exact
    (datetime(2026, 8, 4, 22, tzinfo=UTC) - timedelta(hours=24, microseconds=1), datetime(2026, 8, 4, 22, tzinfo=UTC), False),  # >24h stale
    (session_close(MONDAY), PROCESSED.replace(second=2), True),  # exact close
    (session_close(MONDAY) - timedelta(microseconds=1), PROCESSED.replace(second=2), False),  # 1us pre-close
    (PROCESSED.replace(second=3), PROCESSED.replace(second=2), False),  # future vs post_now
])
def test_benchmark_clock_and_freshness_boundaries(spy_fetched, post_now, expect_spy_present):
    source = FakePriceSource(
        {("AAPL", MONDAY): _bar("AAPL")},
        adjusted={
            ("SPY", MONDAY): AdjustedClose("SPY", MONDAY, Decimal("650"), "fixture-adjusted", spy_fetched),
            ("BIL", MONDAY): AdjustedClose("BIL", MONDAY, Decimal("91"), "fixture-adjusted", post_now),
        },
    )
    with patch(_RESOLVE_PATCH, return_value={"AAPL": _bar("AAPL")}), patch(_NOW_PATCH, return_value=post_now, create=True):
        bundle = SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), source, governed=True, processed_at=PROCESSED)
    assert bundle.governed_failure_map == {} and (("SPY", MONDAY) in bundle.benchmarks) is expect_spy_present and ("BIL", MONDAY) in bundle.benchmarks


def test_direct_execution_and_governed_failure_map_semantics(tmp_path):
    class GovernedCapableSource(FakePriceSource):
        def resolve_candidate_daily_bars(self, *a, **kw):
            raise AssertionError("direct execution must not invoke candidate resolution")

    ledger, store = _ledger(tmp_path / "a"), GenerationDB(tmp_path / "a.sqlite3")
    store.initialize()
    try:
        _intent(ledger, "AAPL", "buy", MONDAY, 1)
        src = GovernedCapableSource({("AAPL", MONDAY): _bar("AAPL")})
        assert SessionExecutor(ledger, _config(), generation_db=store).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED).valid
        assert src.raw_requests == [(("AAPL",), MONDAY, MONDAY, False)]
    finally:
        ledger.close()

    # Governed failure map rejects before overdue intent cancellation or DB mutation.
    ledger2, store_path = _ledger(tmp_path / "b"), tmp_path / "b.sqlite3"
    store2 = GenerationDB(store_path); store2.initialize()
    try:
        overdue = _intent(ledger2, "ESS", "buy", FRIDAY, 1)
        bundle = SessionInputBundle(MONDAY, ("ESS",), {}, (), FakePriceSource().adjusted, governed_failure_map={"ESS": f"invalid ESS/{MONDAY}"})
        res = SessionExecutor(ledger2, _config(), generation_db=store2).execute_open_and_mark(MONDAY, "epoch", bundle, {}, PROCESSED)
        assert not res.valid and f"invalid ESS/{MONDAY}" in res.invalid_reason
        assert ledger2.intent(overdue.intent_id).status == "pending" and _count(ledger2, "SELECT COUNT(*) FROM fills") == 0 and _count(ledger2, "SELECT COUNT(*) FROM marks") == 0
        with sqlite3.connect(store_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 0
        assert not ledger2.session_completed(MONDAY)
    finally:
        ledger2.close()


# ---------------------------------------------------------------------------
# Calendar, clock, execution order, crash rollback, corporate actions, splits
# ---------------------------------------------------------------------------


def test_friday_intent_never_fills_until_exact_monday_open(tmp_path):
    with _open_ledger(tmp_path) as ledger:
        intent = _intent(ledger, "AAPL", "buy", MONDAY, 5)
        fri = SessionExecutor(ledger, _config()).execute_open_and_mark(FRIDAY, "epoch", FakePriceSource(adjusted=FRI_ADJ), {}, FRI_PROCESSED)
        assert fri.valid and fri.snapshot is not None and ledger.read_fills(FRIDAY, FRIDAY) == [] and ledger.intent(intent.intent_id).status == "pending"
        mon = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}), {}, PROCESSED)
        assert mon.valid and mon.snapshot is not None
        fill = ledger.read_fills(MONDAY, MONDAY)[0]
        assert fill.effective_at == datetime(2026, 8, 3, 13, 30, tzinfo=UTC) and fill.reference_price == Decimal("100")


def test_overdue_next_open_exit_is_cancelled_and_releases_its_lot(tmp_path):
    tue_proc, tue_adj = datetime(2026, 8, 4, 22, tzinfo=UTC), {("SPY", TUESDAY): "650", ("BIL", TUESDAY): "91"}
    with _open_ledger(tmp_path) as ledger:
        _open_long(ledger, "AAPL", 2)
        overdue = _intent(ledger, "AAPL", "sell", MONDAY, 2)
        lot_id = str(ledger.open_exit_positions()[0]["lot_id"])
        ledger.stage_exit_intent(overdue, ((lot_id, 2),))
        src = lambda: FakePriceSource({("AAPL", TUESDAY): _bar("AAPL", TUESDAY)}, adjusted=tue_adj)
        assert SessionExecutor(ledger, _config()).execute_open_and_mark(TUESDAY, "epoch", src(), {}, tue_proc).valid
        assert ledger.intent(overdue.intent_id).status == "cancelled" and ledger.read_fills(TUESDAY, TUESDAY) == []
        repl = _intent(ledger, "AAPL", "sell", next_session(TUESDAY), 2, reference_session=MONDAY)
        ledger.stage_exit_intent(repl, ((lot_id, 2),))
        assert ledger.intent(repl.intent_id).status == "pending"
        assert SessionExecutor(ledger, _config()).execute_open_and_mark(TUESDAY, "epoch", src(), {}, tue_proc).valid
        row = ledger.connection.execute("SELECT status, terminal_reason FROM order_intents WHERE intent_id = ?", (overdue.intent_id,)).fetchone()
        assert (row["status"], row["terminal_reason"]) == ("cancelled", "missed exact eligible session")


def test_exact_xnys_weekend_holiday_and_early_close_transitions():
    assert next_session(FRIDAY) == MONDAY and next_session(date(2026, 7, 2)) == date(2026, 7, 6)
    assert next_session(date(2026, 11, 25)) == date(2026, 11, 27) and session_close(date(2026, 11, 27)) == datetime(2026, 11, 27, 18, tzinfo=UTC)


@pytest.mark.parametrize(("session", "processed_at", "message"), [
    (date(2026, 8, 1), PROCESSED, "not an XNYS session"),
    (MONDAY, datetime(2026, 8, 3, 22), "timezone-aware"),
    (MONDAY, datetime(2026, 8, 3, 19, tzinfo=UTC), "precedes the exact XNYS close"),
])
def test_invalid_session_clocks_fail_before_fetch_or_mutation(tmp_path, session, processed_at, message):
    source = FakePriceSource()
    with _open_ledger(tmp_path) as ledger:
        with patch.object(source, "get_total_return_closes", side_effect=AssertionError("no fetch")), pytest.raises(ValueError, match=message):
            SessionExecutor(ledger, _config()).execute_open_and_mark(session, "epoch", source, {}, processed_at)
        assert _count(ledger, "SELECT COUNT(*) FROM session_runs") == 0


def test_session_snapshot_rejects_epoch_reinterpretation_without_refetch(tmp_path):
    source = FakePriceSource()
    with _open_ledger(tmp_path) as ledger:
        assert SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-a", source, {}, PROCESSED).valid
        with patch.object(source, "get_total_return_closes", side_effect=AssertionError("no refetch")), pytest.raises(ValueError, match="already belongs to epoch epoch-a"):
            SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch-b", source, {}, PROCESSED)


def test_exits_commit_before_entries_and_missing_held_mark_invalidates(tmp_path):
    with _open_ledger(tmp_path / "a") as l1:
        _open_long(l1); _intent(l1, "OLD", "sell", MONDAY, 9); entry = _intent(l1, "NEW", "buy", MONDAY, 8)
        src = FakePriceSource({("OLD", MONDAY): _bar("OLD", open_="100", close="100"), ("NEW", MONDAY): _bar("NEW", open_="100", close="101")})
        snap = SessionExecutor(l1, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED)
        order = [r["side"] for r in l1.connection.execute("SELECT side FROM fills WHERE session = ? ORDER BY rowid", (MONDAY.isoformat(),))]
        assert snap.valid and snap.snapshot is not None and order == ["sell", "buy"] and l1.intent(entry.intent_id).status == "filled"

    with _open_ledger(tmp_path / "b") as l2:
        _open_long(l2, "HELD", 2); entry2 = _intent(l2, "NEW", "buy", MONDAY, 2); before = l2.account_state()
        snap2 = SessionExecutor(l2, _config()).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("NEW", MONDAY): _bar("NEW")}), {}, PROCESSED)
        assert not snap2.valid and snap2.snapshot is None and "missing HELD/2026-08-03" in snap2.invalid_reason
        assert l2.account_state() == before and l2.intent(entry2.intent_id).status == "cancelled" and l2.read_fills(MONDAY, MONDAY) == [] and not l2.session_completed(MONDAY)


@pytest.mark.parametrize(("invalid_action", "expected_error"), [
    (_div("bad-unverified", verified=False), "unverified corporate action bad-unverified"),
    (_div("bad-source", source=""), "missing source corporate action bad-source"),
    (_div("bad-scope", ticker="MSFT"), "corporate action scope mismatch bad-scope"),
])
def test_invalid_complete_action_batch_is_rejected_atomically_and_quarantined(tmp_path, invalid_action, expected_error):
    with _open_ledger(tmp_path) as ledger:
        _open_long(ledger, "AAPL", 2); due = _intent(ledger, "AAPL", "sell", MONDAY, 2)
        bundle = SessionInputBundle(MONDAY, ("AAPL",), {("AAPL", MONDAY): _bar("AAPL")}, (_div("valid-dividend", amount="2"), invalid_action), FakePriceSource().adjusted)
        res = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", bundle, {}, PROCESSED)
        assert not res.valid and expected_error in res.invalid_reason and ledger.intent(due.intent_id).status == "cancelled"
        assert _count(ledger, "SELECT COUNT(*) FROM corporate_actions") == 0 and _count(ledger, "SELECT COUNT(*) FROM dividend_receivables") == 0 and not ledger.session_is_valid(TUESDAY, "AAPL")
        next_src = FakePriceSource({("AAPL", TUESDAY): _bar("AAPL", TUESDAY)}, adjusted={("SPY", TUESDAY): Decimal("651"), ("BIL", TUESDAY): Decimal("91.2")})
        nxt = SessionExecutor(ledger, _config()).execute_open_and_mark(TUESDAY, "epoch", next_src, {}, datetime(2026, 8, 4, 22, tzinfo=UTC))
        assert not nxt.valid and "quarantined AAPL" in nxt.invalid_reason and next_src.raw_requests == []


def test_crash_rollback_and_resume_for_fills_and_corporate_actions(tmp_path):
    with _open_ledger(tmp_path / "fill") as l1:
        entry = _intent(l1, "AAPL", "buy", MONDAY, 2); src = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})
        with pytest.raises(RuntimeError, match="injected crash after fill"):
            SessionExecutor(l1, _config(), after_phase_mutation=lambda p: (_ for _ in ()).throw(RuntimeError("injected crash after fill")) if p == "execute_entries" else None).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED)
        assert l1.read_fills(MONDAY, MONDAY) == [] and l1.intent(entry.intent_id).status == "pending" and not l1.session_completed(MONDAY)
        assert SessionExecutor(l1, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED).valid and len(l1.read_fills(MONDAY, MONDAY)) == 1

    with _open_ledger(tmp_path / "div") as l2:
        _open_long(l2, "AAPL", 2)
        src2 = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}, actions=[_div(stable_id("action", "AAPL", MONDAY, "dividend"))])
        with pytest.raises(RuntimeError, match="injected crash after commit"):
            SessionExecutor(l2, _config(), after_phase_commit=lambda p: (_ for _ in ()).throw(RuntimeError("injected crash after commit")) if p == "apply_corporate_actions" else None).execute_open_and_mark(MONDAY, "epoch", src2, {}, PROCESSED)
        assert not l2.session_completed(MONDAY) and _count(l2, "SELECT COUNT(*) FROM dividend_receivables") == 0
        assert SessionExecutor(l2, _config()).execute_open_and_mark(MONDAY, "epoch", src2, {}, PROCESSED).valid and _count(l2, "SELECT COUNT(*) FROM dividend_receivables") == 1


def test_mixed_invalid_split_and_conflicting_action_identity_reject_atomically(tmp_path):
    with _open_ledger(tmp_path / "frac", cash="3000") as l1:
        _open_long(l1, "AAPL", 1); due = _intent(l1, "AAPL", "buy", MONDAY, 1)
        res = SessionExecutor(l1, _config()).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}, actions=[_div("a-div", amount="10"), _split("z-split", ratio="1.5", session=FRIDAY)]), {}, PROCESSED)
        assert not res.valid and "fractional" in res.invalid_reason and not l1.session_completed(MONDAY)
        assert _count(l1, "SELECT COUNT(*) FROM dividend_receivables") == 0 and _count(l1, "SELECT COUNT(*) FROM corporate_actions") == 0
        assert l1.intent(due.intent_id).status == "cancelled" and "invalid corporate action batch" in l1.session_invalid_reason(MONDAY, "AAPL")

    with _open_ledger(tmp_path / "conf", cash="3000") as l2:
        _open_long(l2, "AAPL", 2); due2 = _intent(l2, "AAPL", "sell", MONDAY, 2)
        bundle = SessionInputBundle(MONDAY, ("AAPL",), {("AAPL", MONDAY): _bar("AAPL")}, (_div("a-dividend", amount="5"), _split("z-conflict", ratio="2", source="fixture"), _split("z-conflict", ratio="3", source="fixture")), FakePriceSource().adjusted)
        res2 = SessionExecutor(l2, _config()).execute_open_and_mark(MONDAY, "epoch", bundle, {}, PROCESSED)
        assert not res2.valid and "conflicting corporate action z-conflict" in res2.invalid_reason
        assert _count(l2, "SELECT COUNT(*) FROM corporate_actions") == 0 and _count(l2, "SELECT COUNT(*) FROM dividend_receivables") == 0 and l2.intent(due2.intent_id).status == "cancelled"


def test_benchmarks_separate_from_raw_marks_and_complete_replay_zero_io(tmp_path):
    with _open_ledger(tmp_path) as ledger:
        _open_long(ledger, "SPY", 1)
        src = FakePriceSource({("SPY", MONDAY): _bar("SPY", open_="600", close="601")}, adjusted={("SPY", MONDAY): Decimal("650.25"), ("BIL", MONDAY): Decimal("91.10")})
        snap = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED)
        obs = ledger.read_benchmark_observations(MONDAY, MONDAY)
        assert snap.valid and snap.snapshot is not None and [(o.symbol, o.close) for o in obs] == [("BIL", Decimal("100")), ("SPY", Decimal("100"))]
        assert all(o.return_basis == "paired_total_return_index_v2" for o in obs) and obs[1].close != Decimal("601")
        assert snap.completed_phases == PHASES and ledger.session_completed(MONDAY) and src.raw_requests == [(("SPY",), MONDAY, MONDAY, False)]

        class NoMarketIO:
            def __getattr__(self, name):
                raise AssertionError(f"completed replay attempted market I/O: {name}")

        replay = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", NoMarketIO(), {}, PROCESSED)
        assert replay.valid and replay.snapshot == snap.snapshot


def test_shared_action_batch_isolates_malformed_member_to_affected_cohort(tmp_path):
    (tmp_path / "aapl").mkdir(); (tmp_path / "msft").mkdir()
    with _open_ledger(tmp_path / "aapl", cash="3000") as l_aapl, _open_ledger(tmp_path / "msft", cash="3000") as l_msft:
        _open_long(l_aapl, "AAPL", 1); _open_long(l_msft, "MSFT", 1)
        actions = (_div("div-aapl", "AAPL"), _div("div-msft-bad", "MSFT", verified=False))
        shared = SessionInputBundle(MONDAY, ("AAPL", "MSFT"), {("AAPL", MONDAY): _bar("AAPL"), ("MSFT", MONDAY): _bar("MSFT")}, actions, FakePriceSource().adjusted, action_coverage={FRIDAY: ("AAPL", "MSFT")})
        SessionExecutor.validate_shared_action_response(shared.actions, shared.tickers, MONDAY)
        aapl = SessionExecutor(l_aapl, _config()).execute_open_and_mark(MONDAY, "epoch", shared.for_tickers(("AAPL",)), {}, PROCESSED)
        msft = SessionExecutor(l_msft, _config()).execute_open_and_mark(MONDAY, "epoch", shared.for_tickers(("MSFT",)), {}, PROCESSED)
        assert aapl.valid and aapl.snapshot is not None and aapl.snapshot.dividend_cash == 0 and aapl.snapshot.dividend_receivable == Decimal("1.0000")
        assert not msft.valid and "unverified" in msft.invalid_reason and not l_aapl.session_invalid_reason(MONDAY)


@pytest.mark.parametrize("unsafe", ["raw", "benchmark", "action"])
def test_preclose_raw_adjusted_and_action_inputs_fail_before_phases(tmp_path, unsafe):
    pre = datetime(2026, 8, 3, 19, tzinfo=UTC)
    with _open_ledger(tmp_path) as ledger:
        entry = _intent(ledger, "AAPL", "buy", MONDAY, 1)
        bar = _bar("AAPL", fetched_at=pre) if unsafe == "raw" else _bar("AAPL")
        adj = {("SPY", MONDAY): AdjustedClose("SPY", MONDAY, Decimal("650"), "fixture-adjusted", pre), ("BIL", MONDAY): AdjustedClose("BIL", MONDAY, Decimal("91"), "fixture-adjusted", PROCESSED)} if unsafe == "benchmark" else {"SPY": "650", "BIL": "91"}
        actions = [_div("action-preclose", observed_at=pre)] if unsafe == "action" else []
        res = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): bar}, actions=actions, adjusted=adj), {}, PROCESSED)
        if unsafe == "benchmark":
            assert res.valid and ledger.session_completed(MONDAY)
            assert {r["symbol"] for r in ledger.connection.execute("SELECT symbol FROM benchmark_observations WHERE session = ?", (MONDAY.isoformat(),))} == {"BIL"}
        else:
            assert not res.valid and "pre-close" in res.invalid_reason and ledger.intent(entry.intent_id).status == "cancelled" and not ledger.session_completed(MONDAY)


def test_exit_fill_closes_only_its_durably_owned_lot(tmp_path):
    with _open_ledger(tmp_path, cash="2000") as ledger:
        first, second = _open_long(ledger, "AAPL", 2), _open_long(ledger, "AAPL", 3)
        lots = ledger.connection.execute("SELECT l.lot_id, l.open_qty, f.intent_id FROM lots l JOIN fills f ON f.fill_id = l.fill_id ORDER BY l.original_qty").fetchall()
        owned = next(r for r in lots if r["intent_id"] == second.intent_id)
        sig_ids = tuple(s.signal_id for s in ledger.signals_for_intent(second.intent_id))
        ledger.stage_exit_intent(OrderIntent(stable_id("owned_exit", owned["lot_id"], MONDAY), sig_ids, ledger.cohort_id, "sell", 3, session_close(FRIDAY), MONDAY, "next_session_open", "pending", None, None), ((owned["lot_id"], 3),))
        with pytest.raises(ValueError, match="already has a pending exit"):
            ledger.stage_exit_intent(OrderIntent(stable_id("other_exit", owned["lot_id"], MONDAY), sig_ids, ledger.cohort_id, "sell", 1, session_close(FRIDAY), MONDAY, "next_session_open", "pending", None, None), ((owned["lot_id"], 1),))
        res = SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}), {}, PROCESSED)
        assert res.valid and [r["open_qty"] for r in ledger.connection.execute("SELECT open_qty FROM lots ORDER BY original_qty")] == [2, 0]
        closure = ledger.connection.execute("SELECT lot_id, quantity FROM lot_closures").fetchone()
        assert (closure["lot_id"], closure["quantity"]) == (owned["lot_id"], 3) and ledger.intent(first.intent_id).status == "filled"


@pytest.mark.parametrize("price_rule", ["resting_stop", "next_session_open"])
@pytest.mark.parametrize("lot_quantities", [(2,), (1, 2)])
def test_split_scales_every_owned_exit_allocation_and_replays(tmp_path, price_rule, lot_quantities):
    with _open_ledger(tmp_path, cash="3000") as ledger:
        opened = [_open_long(ledger, "AAPL", q) for q in lot_quantities]
        for idx, lot in enumerate(ledger.connection.execute("SELECT lot_id, original_qty FROM lots ORDER BY original_qty, lot_id").fetchall()):
            sids = tuple(s.signal_id for s in ledger.signals_for_intent(opened[idx].intent_id))
            ex = OrderIntent(stable_id("split_exit", lot["lot_id"], price_rule), sids, ledger.cohort_id, "sell", int(lot["original_qty"]), session_close(FRIDAY), MONDAY, price_rule, "pending", Decimal("90") if price_rule == "resting_stop" else None, None)
            ledger.stage_exit_intent(ex, ((lot["lot_id"], int(lot["original_qty"])),))
        src = FakePriceSource({("AAPL", MONDAY): _bar("AAPL", open_="44", close="45")}, actions=[_split("split-aapl-2x")])
        assert SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED).valid
        assert [r["quantity"] for r in ledger.connection.execute("SELECT quantity FROM exit_intent_lots ORDER BY quantity")] == sorted(q * 2 for q in lot_quantities)
        assert sum(f.quantity for f in ledger.read_fills(MONDAY, MONDAY) if f.side == "sell") == sum(lot_quantities) * 2
        assert all(r["open_qty"] == 0 for r in ledger.connection.execute("SELECT open_qty FROM lots"))
        assert SessionExecutor(ledger, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED).valid and len(ledger.read_fills(MONDAY, MONDAY)) == len(lot_quantities)


def test_duplicate_split_and_fractional_per_lot_exit_allocation(tmp_path):
    with _open_ledger(tmp_path / "dup", cash="3000") as l1:
        _open_long(l1, "AAPL", 2)
        sp = _split("split-3-for-2", ratio="1.5")
        src = FakePriceSource({("AAPL", MONDAY): _bar("AAPL", open_="66", close="67")}, actions=[sp, sp])
        first = SessionExecutor(l1, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED)
        lot = l1.connection.execute("SELECT original_qty, open_qty, entry_price FROM lots").fetchone()
        assert first.valid and first.snapshot is not None and (lot["original_qty"], lot["open_qty"]) == (3, 3) and Decimal(lot["entry_price"]) == Decimal("100") / Decimal("1.5")
        assert _count(l1, "SELECT COUNT(*) FROM corporate_actions") == 1 and _count(l1, "SELECT COUNT(*) FROM lot_action_applications") == 1
        replay = SessionExecutor(l1, _config()).execute_open_and_mark(MONDAY, "epoch", src, {}, PROCESSED)
        assert replay.valid and replay.snapshot == first.snapshot and tuple(l1.connection.execute("SELECT original_qty, open_qty, entry_price FROM lots").fetchone()) == tuple(lot)
        assert _count(l1, "SELECT COUNT(*) FROM lot_action_applications") == 1

    with _open_ledger(tmp_path / "frac", cash="3000") as l2:
        first_ord = _open_long(l2, "AAPL", 2); _open_long(l2, "AAPL", 2, reference=date(2026, 7, 30), opened=FRIDAY)
        lots = l2.connection.execute("SELECT lot_id FROM lots ORDER BY lot_id").fetchall()
        sids = tuple(s.signal_id for s in l2.signals_for_intent(first_ord.intent_id))
        ex = OrderIntent(stable_id("frac_exit", MONDAY), sids, l2.cohort_id, "sell", 2, session_close(FRIDAY), MONDAY, "next_session_open", "pending", None, None)
        l2.stage_exit_intent(ex, tuple((r["lot_id"], 1) for r in lots))
        l2.apply_corporate_actions(MONDAY, [_split("split-aapl-3-for-2", ratio="1.5")], PROCESSED)
        assert not l2.session_invalid_reason(MONDAY) and [r["open_qty"] for r in l2.connection.execute("SELECT open_qty FROM lots ORDER BY lot_id")] == [3, 3]
        assert l2.intent(ex.intent_id).requested_qty == 2 and [r["quantity"] for r in l2.connection.execute("SELECT quantity FROM exit_intent_lots ORDER BY lot_id")] == [1, 1]


@pytest.mark.parametrize("open_side", ["buy", "short"])
def test_restart_risk_gate_counts_every_open_lot_contributor_membership(tmp_path, open_side):
    path, opened, ref = tmp_path / "ledger.db", date(2026, 7, 30), date(2026, 7, 29)
    direction = "short" if open_side == "short" else "long"
    ledger = PortfolioLedger(path, "cohort", Decimal("5000"))
    try:
        contribs = tuple(_signal("AAPL", ref, strategy=st, direction=direction) for st in ("alpha", "beta"))
        for s in contribs:
            ledger.record_signal(s)
        order = OrderIntent(stable_id("multi_intent", open_side), tuple(s.signal_id for s in contribs), ledger.cohort_id, open_side, 2, session_close(ref), opened, "next_session_open", "pending", None, None)
        ledger.stage_intent(order)
        ledger.apply_fill(order, Fill(stable_id("multi_fill", open_side), order.intent_id, open_side, opened, datetime(2026, 7, 30, 13, 30, tzinfo=UTC), datetime(2026, 7, 30, 22, tzinfo=UTC), Decimal("100"), Decimal("100"), 2, Decimal("0"), Decimal("0"), Decimal("0")), borrow_rate=Decimal("0.01") if open_side == "short" else None)
    finally:
        ledger.close()

    ledger = PortfolioLedger(path, "cohort", Decimal("5000"))
    try:
        cand = _intent(ledger, "MSFT", "buy", MONDAY, 2, strategy="beta")
        res = SessionExecutor(ledger, _config(per_strategy_max=1)).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _bar("AAPL"), ("MSFT", MONDAY): _bar("MSFT")}), {"AAPL": Decimal("0.01")}, PROCESSED)
        assert res.valid and ledger.intent(cand.intent_id).status == "rejected"
        assert "per_strategy_max: beta" in ledger.connection.execute("SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (cand.intent_id,)).fetchone()["terminal_reason"]
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Production source normalization & real strategy candidate staging
# ---------------------------------------------------------------------------


def _stage_real_strategy_candidate(tmp_path, strategy_name, data):
    strategy = next(item for item in get_paper_trade_strategies() if item.name == strategy_name)
    candidates = strategy.screen(data, FRIDAY.isoformat(), strategy.get_default_params("30d"))
    assert candidates, f"production-shaped {strategy_name} data produced no candidate"
    c = candidates[0]
    ledger, _, engine, snap = _friday_stage_setup(tmp_path, strategies=[strategy], subdir=f"stage-{strategy_name}")
    try:
        sig = {"ticker": c.ticker, "direction": c.direction, "score": c.score, "strategy": strategy_name, "metadata": c.metadata, "event_key": c.event_key, "source_event_keys": c.source_event_keys, "strategy_tags": c.strategy_tags, "risk_tags": c.risk_tags, "journal_only": c.journal_only}
        with patch(_SYNTH_PATCH, return_value=[]):
            res = engine.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {c.ticker: _bar(c.ticker, FRIDAY)}}, [sig], {}, {}, None, snap)
        assert len(res["signals"]) == 1 and res["signals"][0]["strategy"] == strategy_name
    finally:
        ledger.close()


def test_production_finnhub_and_usaspending_normalization_stage_real_candidates(tmp_path):
    raw_news = {"headline": "Quantum milestone after supply chain disruption closes factory", "summary": "PQC deadline and quantum-safe migration after shortage", "source": "fixture-wire", "datetime": int(datetime(2026, 7, 31, 19, tzinfo=UTC).timestamp()), "url": "https://example.test/news-1", "category": "company"}
    adapter = FinnhubSource(api_key="fixture-key")
    with patch.object(adapter, "_request_json", return_value=[raw_news]):
        norm_news = adapter.fetch_company_news("CRWD", "2026-07-24", FRIDAY.isoformat())
    assert norm_news[0]["published_at"] == "2026-07-31T19:00:00+00:00"

    fh = MagicMock(name="finnhub")
    fh.name, fh.is_available.return_value, fh.new_workflow_deadline.return_value = "finnhub", True, 30.0
    fh.fetch_recent_earnings.return_value = [{"symbol": "AAPL", "date": FRIDAY.isoformat(), "year": 2026, "quarter": 2, "epsActual": 2.0, "epsEstimate": 1.0}]
    fh.fetch_earnings_news.side_effect = lambda *a, **kw: [dict(i) for i in norm_news]
    fh.fetch_company_news.side_effect = lambda *a, **kw: [dict(i) for i in norm_news]
    fh.fetch_supply_chains.return_value = {}
    reg = DataSourceRegistry(); reg.register(fh)
    fh_payload = _StageAdapter(config={"autoresearch": {"state_dir": str(tmp_path / "fh"), "total_capital": 1000}}, registry=reg).data_acquisition.fetch_finnhub_data(FRIDAY.isoformat())
    assert fh_payload["transcripts"][0]["published_at"] == "2026-07-31T19:00:00+00:00"
    _stage_real_strategy_candidate(tmp_path, "earnings_call", {"finnhub": fh_payload})
    _stage_real_strategy_candidate(tmp_path, "supply_chain", {"finnhub": fh_payload})

    usa_resp = {"page_metadata": {"page": 1, "hasNext": False}, "results": [{"Award ID": "AWARD-1", "generated_internal_id": "CONT_AWARD_1", "Base Obligation Date": "2026-07-30", "Recipient Name": "Lockheed Martin", "Recipient UEI": "H7PNSVNN5827", "Award Amount": 50_000_000, "Awarding Agency": "DOD", "Start Date": "2026-07-01", "Last Modified Date": "2026-07-30", "Description": "Production contract"}]}
    usa = USASpendingSource()
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: httpx.Response(200, json=usa_resp)):
        contracts = usa.search_contracts(date_from="2026-07-01", date_to=FRIDAY.isoformat())
    assert contracts[0]["last_modified_date"] == "2026-07-30"
    usa.get_recent_large_contracts = MagicMock(return_value=contracts)
    usa_reg = MagicMock(); usa_reg.get.side_effect = lambda n: usa if n == "usaspending" else None
    usa_payload = _StageAdapter(config={"autoresearch": {"state_dir": str(tmp_path / "usa")}}, registry=usa_reg).data_acquisition.fetch_usaspending_data(FRIDAY.isoformat())
    _stage_real_strategy_candidate(tmp_path, "govt_contracts", {"usaspending": usa_payload})


# ---------------------------------------------------------------------------
# Staging, policy gating, volatility evidence, borrow gating, retry/replay
# ---------------------------------------------------------------------------


def test_exit_specs_cover_each_lot_once_and_replay_without_duplicates(tmp_path):
    ledger, _, engine, _ = _friday_stage_setup(tmp_path, cash="2000")
    try:
        _open_long(ledger, "AAPL", 2); _open_long(ledger, "AAPL", 3)
        args = (FRIDAY, session_close(FRIDAY), MONDAY, {"AAPL": _bar("AAPL", FRIDAY, open_="99", close="100")}, {}, "30d")
        specs, cancels = engine._build_exit_specs(*args)
        assert cancels == [] and len(specs) == 2 and sum(i.requested_qty for i, _ in specs) == 5
        ownership = [o for _, o in specs]
        assert len({lid for o in ownership for lid, _ in o}) == 2 and sum(q for o in ownership for _, q in o) == 5
        for intent, owned in specs:
            ledger.stage_exit_intent(intent, owned)
        assert engine._build_exit_specs(*args) == ([], [])
        pending = ledger.pending_exit_intents("AAPL")
        durable = ledger.connection.execute("SELECT lot_id, quantity FROM exit_intent_lots ORDER BY lot_id").fetchall()
        assert len(pending) == 2 and sum(i.requested_qty for i in pending) == 5 and len({r["lot_id"] for r in durable}) == 2 and sum(r["quantity"] for r in durable) == 5
    finally:
        ledger.close()


def test_screen_and_stage_persists_all_events_partitions_late_and_replays(tmp_path):
    ledger, _, engine, snap = _friday_stage_setup(tmp_path)
    try:
        ref = _bar("AAPL", FRIDAY, open_="99", close="100")
        sigs = [
            {"ticker": "AAPL", "direction": "long", "score": 2.0, "strategy": "strategy", "metadata": {"event_key": "timely-event", "observed_at": "2026-07-31T19:30:00+00:00", "llm_analysis": {"conviction": 0.7}}},
            {"ticker": "AAPL", "direction": "long", "score": 2.5, "strategy": "strategy", "metadata": {"event_key": "second-timely-event", "observed_at": "2026-07-31T19:45:00+00:00"}},
            {"ticker": "AAPL", "direction": "long", "score": 3.0, "strategy": "strategy", "metadata": {"event_key": "late-event", "observed_at": "2026-07-31T20:30:00+00:00"}},
        ]
        with patch(_SYNTH_PATCH, return_value=[TradeRecommendation("AAPL", "long", 0.20, 0.8, "test", ["strategy"])]):
            res = engine.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {"AAPL": ref}}, sigs, {"overall_regime": "normal"}, {}, None, snap)
        recs, intents = ledger.read_signals(FRIDAY, FRIDAY), ledger.pending_intents(MONDAY)
        assert len(recs) == 3 and len(res["cutoff_late"]) == 1 and len(intents) == 1 and ledger.read_fills() == []
        assert set(intents[0].signal_ids) == {r.signal_id for r in recs if r.event_key in {"timely-event", "second-timely-event"}}
        sigs[0]["metadata"]["llm_analysis"] = {"conviction": 0.1}
        replay = engine.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {"AAPL": ref}}, sigs, {"overall_regime": "normal"}, {}, None, snap)
        assert replay["replayed"] and len(ledger.read_signals(FRIDAY, FRIDAY)) == 3 and len(ledger.pending_intents(MONDAY)) == 1
    finally:
        ledger.close()


def _add_msft_to_call(call, *, aapl_px=None, msft_px=None):
    second = deepcopy(call["shared_signals"][0])
    second.update(ticker="MSFT", event_key="event-msft", source_event_keys=("native-msft",), risk_tags=("event:msft",), metadata={"event_key": "event-msft", "observed_at": "2026-07-31T19:30:00+00:00"})
    call["shared_signals"].append(second)
    call["enrichment"]["profiles"]["MSFT"] = {"sector": "Technology"}
    call["annualized_volatility_evidence"] = {"AAPL": 0.31, "MSFT": 0.31}
    if aapl_px is not None:
        call["data"]["_execution_reference_bars"]["AAPL"] = _bar("AAPL", FRIDAY, open_=aapl_px, close=aapl_px)
    call["data"]["_execution_reference_bars"]["MSFT"] = _bar("MSFT", FRIDAY, open_=msft_px or "100", close=msft_px or "101")


def test_rounded_zero_policy_allocation_does_not_abort_other_staging(tmp_path):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["size_profile"] = replace(call["size_profile"], max_strategy_exposure_pct=0.100000003)
    _add_msft_to_call(call)
    try:
        before = ledger.account_state()
        res = engine.screen_and_stage(**call)
        intents = ledger.pending_intents(MONDAY)
        assert len(res["intents_staged"]) == 1 and len(intents) == 1 and intents[0].requested_qty == 4 and ledger.signals_for_intent(intents[0].intent_id)[0].ticker == "AAPL"
        decs = {r["ticker"]: r for r in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]}
        assert (decs["AAPL"]["decision"], decs["AAPL"]["approved_weight"]) == ("trimmed", 0.1)
        assert (decs["MSFT"]["decision"], decs["MSFT"]["reason"], decs["MSFT"]["approved_weight"]) == ("rejected", "strategy:strategy", 0.0)
        assert ledger.account_state() == before and ledger.read_fills() == [] and ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
        assert engine.screen_and_stage(**call)["replayed"] is True and ledger.pending_intents(MONDAY) == intents
        assert {r["ticker"]: r for r in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]} == decs
    finally:
        ledger.close()


@pytest.mark.parametrize("zero_first", [True, False])
@pytest.mark.parametrize("all_zero", [False, True])
def test_zero_share_candidate_is_audited_without_aborting_other_staging(tmp_path, zero_first, all_zero):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    _add_msft_to_call(call, aapl_px="600", msft_px="600" if all_zero else "100")
    order = ("AAPL", "MSFT") if zero_first else ("MSFT", "AAPL")
    synth = lambda _c, **_kw: [TradeRecommendation(t, "long", 0.10, 0.8, "test", ["strategy"], event_key=f"event-{t.lower()}", source_event_keys=(f"native-{t.lower()}",), strategy_tags=("strategy",), risk_tags=(f"event:{t.lower()}",)) for t in order]
    try:
        before = ledger.account_state()
        with patch(_SYNTH_PATCH, new=synth):
            res = engine.screen_and_stage(**call)
        intents = ledger.pending_intents(MONDAY)
        assert len(res["intents_staged"]) == len(intents) == (0 if all_zero else 1)
        if not all_zero:
            assert intents[0].requested_qty == 4 and ledger.signals_for_intent(intents[0].intent_id)[0].ticker == "MSFT"
        decs = {r["ticker"]: r for r in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]}
        assert decs["AAPL"]["decision"] == "rejected" and decs["MSFT"]["decision"] == ("rejected" if all_zero else "accepted")
        assert ledger.account_state() == before and ledger.read_fills() == [] and ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
        assert engine.screen_and_stage(**call)["replayed"] is True and ledger.pending_intents(MONDAY) == intents
    finally:
        ledger.close()


@pytest.mark.parametrize("mode", ["omitted", "none", "short_cache", "missing_candidate", "missing_current", "missing_pending"])
def test_fresh_policy_staging_volatility_evidence_enforcement(tmp_path, mode):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    held = {"ticker": "HELD", "direction": "long", "marked_value": Decimal("500"), "sector": "Technology", "strategy_tags": ("strategy",), "risk_tags": ("event:held",)}
    cur_rows = (held,) if mode == "missing_current" else ()
    pend_rows = ({**held, "ticker": "PENDING", "eligible_session": MONDAY},) if mode == "missing_pending" else ()
    if mode == "none":
        call["annualized_volatility_evidence"] = None
    elif mode == "short_cache":
        engine.data_acquisition.price_cache["AAPL"] = pd.DataFrame({"Close": [100.0] * 12})
    elif mode.startswith("missing_"):
        ev = {"AAPL": 0.31, "HELD": 0.32, "PENDING": 0.33}
        ev.pop({"missing_current": "HELD", "missing_pending": "PENDING", "missing_candidate": "AAPL"}[mode])
        call["annualized_volatility_evidence"] = ev
    try:
        with patch.object(ledger, "policy_open_lot_projection", return_value=cur_rows), patch.object(ledger, "policy_pending_entry_projection", return_value=pend_rows):
            if mode in {"missing_current", "missing_pending"}:
                engine.screen_and_stage(**call)
                assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
            else:
                with pytest.raises(ValueError, match="annualized volatility evidence"):
                    engine.screen_and_stage(**call)
                assert not ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
    finally:
        ledger.close()


def test_profile_bound_policy_stages_with_provenance_and_revalidates_at_fill(tmp_path):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["data"]["_execution_reference_bars"]["AAPL"] = _sip_bar("AAPL", FRIDAY)
    call["annualized_volatility_evidence"] = {"AAPL": 0.31}
    rec_fn = lambda w: (lambda _c, **_kw: [TradeRecommendation("AAPL", "long", w, 0.8, "test", ["strategy"], event_key="event-aapl", source_event_keys=("native-aapl",), strategy_tags=("strategy",), risk_tags=("event:aapl",))])
    try:
        with patch(_SYNTH_PATCH, new=rec_fn(0.04)), patch.object(ledger, "stage_intent", side_effect=RuntimeError("staging crash")), pytest.raises(RuntimeError, match="staging crash"):
            engine.screen_and_stage(**call)
        assert ledger.pending_intents(MONDAY) == []
        with patch(_SYNTH_PATCH, new=rec_fn(0.03)):
            res = engine.screen_and_stage(**call)
        assert len(res["intents_staged"]) == 1 and len(ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]) == 1 and ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")

        replay_eng = _StageAdapter(config=deepcopy(engine.config), strategies=[_NeverExitStrategy()], ledger=ledger)
        assert replay_eng.data_acquisition.price_cache == {}
        assert replay_eng.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {}}, [], {}, {}, call["size_profile"], call["marked_account"])["replayed"] is True

        mon = SessionExecutor(ledger, engine.config, size_profile=call["size_profile"]).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _sip_bar("AAPL", MONDAY)}, adjusted=MON_ADJ), {}, PROCESSED)
        assert mon.valid and ledger.intent(res["intents_staged"][0]).status == "filled"
    finally:
        ledger.close()


@pytest.mark.parametrize(("borrow_rate", "expected_status", "expected_reason"), [
    (None, "rejected", "portfolio_policy:borrow_unavailable"),
    (Decimal("0.01"), "filled", ""),
])
def test_short_stages_without_borrow_but_fill_requires_bound_availability(tmp_path, borrow_rate, expected_status, expected_reason):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path, profile_key="50k", horizon="3m", long_only=False, subdir=expected_status)
    call["data"]["_execution_reference_bars"] = {"MSFT": _sip_bar("MSFT", FRIDAY)}
    call["shared_signals"] = [{"ticker": "MSFT", "direction": "short", "score": 2.0, "strategy": "strategy", "event_key": "event-msft-short", "source_event_keys": ("native-msft",), "strategy_tags": ("strategy",), "risk_tags": ("event:msft-short",), "metadata": {"event_key": "event-msft-short", "observed_at": "2026-07-31T19:30:00+00:00", "llm_analysis": {"conviction": 0.9}}}]
    call["enrichment"] = {"profiles": {"MSFT": {"sector": "Technology"}}}
    call["annualized_volatility_evidence"] = {"MSFT": 0.31}
    try:
        staged = engine.screen_and_stage(**call)
        assert len(staged["intents_staged"]) == 1
        iid = staged["intents_staged"][0]
        res = SessionExecutor(ledger, engine.config, size_profile=call["size_profile"]).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("MSFT", MONDAY): _sip_bar("MSFT", MONDAY)}, adjusted=MON_ADJ), {"MSFT": borrow_rate}, PROCESSED)
        assert res.valid and ledger.intent(iid).status == expected_status
        if expected_reason:
            assert ledger.connection.execute("SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (iid,)).fetchone()["terminal_reason"] == expected_reason
    finally:
        ledger.close()


def test_screen_and_stage_reuses_first_observation_context_across_retry_and_repeat(tmp_path):
    ledger, config, engine, snap = _friday_stage_setup(tmp_path)
    try:
        first = {"ticker": "AAPL", "direction": "long", "score": 2.0, "strategy": "strategy", "metadata": {"event_key": "immutable-catalyst", "observed_at": "2026-07-31T19:30:00+00:00", "llm_analysis": {"conviction": 0.7, "rationale": "first"}}}
        common = {"trading_date": FRIDAY.isoformat(), "data": {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}}, "shared_regime": {}, "enrichment": {}, "size_profile": None, "marked_account": snap}
        with patch.object(ledger, "record_committee_decision", side_effect=RuntimeError("committee crash")), pytest.raises(RuntimeError, match="committee crash"):
            engine.screen_and_stage(shared_signals=[first], **common)

        changed = deepcopy(first); changed["score"] = 9.0; changed["metadata"]["llm_analysis"] = {"conviction": 0.1, "rationale": "changed"}
        rec1 = TradeRecommendation("AAPL", "long", 0.20, 0.8, "first", ["strategy"])
        with patch(_SYNTH_PATCH, return_value=[rec1]), patch(_FINALIZE_PATCH, return_value=[rec1]) as comm:
            retry = engine.screen_and_stage(shared_signals=[changed], **common)
        assert comm.call_args.args[1][0]["score"] == 9.0 and comm.call_args.args[1][0]["metadata"]["llm_analysis"]["conviction"] == 0.1
        obs = ledger.signal_observation(retry["signals"][0]["signal_id"])
        assert obs is not None and (obs[2]["score"], obs[2]["llm_conviction"]) == (9.0, 0.1) and len(retry["intents_staged"]) == 1
        first_iid = retry["intents_staged"][0]

        mon = SessionExecutor(ledger, config).execute_open_and_mark(MONDAY, "epoch", FakePriceSource({("AAPL", MONDAY): _bar("AAPL", MONDAY)}, adjusted=MON_ADJ), {}, PROCESSED)
        assert mon.snapshot is not None
        repeat = deepcopy(changed); repeat["metadata"]["observed_at"] = "2026-08-03T19:30:00+00:00"
        distinct = deepcopy(repeat); distinct["ticker"] = "MSFT"; distinct["metadata"]["event_key"] = "distinct-catalyst"
        rec2 = TradeRecommendation("MSFT", "long", 0.20, 0.8, "distinct", ["strategy"])
        with patch(_SYNTH_PATCH, return_value=[rec2]), patch(_FINALIZE_PATCH, return_value=[rec2]) as later_comm:
            later = engine.screen_and_stage(MONDAY.isoformat(), {"_execution_reference_bars": {"AAPL": _bar("AAPL", MONDAY), "MSFT": _bar("MSFT", MONDAY)}}, [repeat, distinct], {}, {}, None, mon.snapshot)
        assert [i["ticker"] for i in later_comm.call_args.args[1]] == ["MSFT"]
        later_buys = [iid for iid in later["intents_staged"] if ledger.intent(iid).side == "buy"]
        assert len(later_buys) == 1 and later_buys[0] != first_iid and {s.ticker for s in ledger.signals_for_intent(later_buys[0])} == {"MSFT"}
        assert ledger.intent(first_iid).status == "filled" and len(ledger.read_signals()) == 2
        aapl_buys = [r["intent_id"] for r in ledger.connection.execute("SELECT i.intent_id FROM order_intents i JOIN intent_signals isg ON isg.intent_id = i.intent_id JOIN signals s ON s.signal_id = isg.signal_id WHERE i.side = 'buy' AND s.ticker = 'AAPL'")]
        assert aapl_buys == [first_iid] and ledger.signal_observation(retry["signals"][0]["signal_id"])[0].reference_session == FRIDAY
    finally:
        ledger.close()


def test_event_key_canonicalization_and_date_only_cutoff_late(tmp_path):
    l1, _, e1, snap1 = _friday_stage_setup(tmp_path / "canon")
    try:
        meta = {"year": 2026, "quarter": 2, "published_at": "2026-07-31T19:00:00+00:00", "event_key": "caller-controlled-bypass"}
        with patch(_SYNTH_PATCH, return_value=[]):
            res = e1.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}}, [{"ticker": "AAPL", "direction": "long", "score": 1.0, "strategy": "earnings_call", "metadata": meta}], {}, {}, None, snap1)
        assert res["signals"][0]["event_key"] == canonical_event_key("earnings_call", "AAPL", meta, FRIDAY) != "caller-controlled-bypass"
    finally:
        l1.close()

    l2, _, e2, snap2 = _friday_stage_setup(tmp_path / "dateonly")
    try:
        with patch(_SYNTH_PATCH, return_value=[]):
            res2 = e2.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}}, [{"ticker": "AAPL", "direction": "long", "score": 1.0, "strategy": "strategy", "metadata": {"event_key": "filing-date-event", "file_date": FRIDAY.isoformat()}}], {}, {}, None, snap2)
        rec = l2.read_signals(FRIDAY, FRIDAY)[0]
        assert res2["cutoff_late"] == [rec.signal_id] and rec.event_at == datetime(2026, 7, 31, 23, 59, 59, 999999, UTC) and l2.pending_intents(MONDAY) == []
    finally:
        l2.close()


@pytest.mark.parametrize("metadata", [
    {"event_key": "event", "observed_at": "2026-07-31T19:00:00"},
    {"event_key": "event", "observed_at": "not-a-time"},
    {"event_key": "event", "event_at": "2026-07-31T19:00:00"},
    {"event_key": "event", "published_at": "not-a-time"},
])
def test_supplied_invalid_or_naive_candidate_timestamp_fails_closed(tmp_path, metadata):
    ledger, _, engine, snap = _friday_stage_setup(tmp_path)
    try:
        with patch(_SYNTH_PATCH, return_value=[]), pytest.raises(ValueError, match="timestamp"):
            engine.screen_and_stage(FRIDAY.isoformat(), {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}}, [{"ticker": "AAPL", "direction": "long", "score": 1.0, "strategy": "strategy", "metadata": metadata}], {}, {}, None, snap)
        assert ledger.read_signals(FRIDAY, FRIDAY) == []
    finally:
        ledger.close()


@pytest.mark.parametrize("empty_signals", [False, True])
def test_timeout_held_policy_stage_persists_failed_committee_coverage_and_replay(tmp_path, monkeypatch, empty_signals):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    engine.config["autoresearch"]["paper_trade"]["portfolio_committee_enabled"] = True
    call["annualized_volatility_evidence"] = {"AAPL": 0.31}
    sig = call["shared_signals"][0]
    sig["journal_only"] = True
    sig["metadata"].update(analysis_status="failed", analysis_failure_reason="model_deadline_exhausted", non_actionable_reason="model_sample_incomplete")
    if empty_signals:
        call["shared_signals"] = []
        call["model_coverage"] = {"complete": False, "reason": "model_deadline_exhausted"}
    monkeypatch.setattr(PortfolioCommittee, "_get_client", lambda *a, **kw: pytest.fail("Timeout-held policy staging must not call a model"))
    try:
        res = engine.screen_and_stage(**call)
        st = res["committee_decision_status"]
        assert (st["status"], st["degraded"], st["reason"], st["eligible_count"]) == ("failed", True, "model_deadline_exhausted", 0)
        assert st["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"} and res["intents_staged"] == []
        accepted = ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")
        assert accepted["status"] == st
        replay = engine.screen_and_stage(**call)
        assert replay["replayed"] is True and replay["committee_decision_status"] == st and ledger.committee_decision(FRIDAY, "epoch", "foundation-30d") == accepted and ledger.pending_intents(MONDAY) == []
    finally:
        ledger.close()


def test_direct_execute_open_and_mark_advances_validation_clock_after_fetch(tmp_path, monkeypatch):
    """DC-M3: direct PriceSource fetch advances validation_at to post-fetch clock so fresh bars aren't future-rejected."""
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.orchestration import session_executor as se_mod

    s0 = MONDAY
    processed_at = session_close(s0) + timedelta(minutes=20)
    fetched_at = processed_at + timedelta(seconds=12)
    clock_now = [processed_at]

    class _SlowLiveSource:
        def get_daily_bars(self, tickers, start, end, *, adjusted=False):
            clock_now[0] = fetched_at
            return {
                (tk, s0): MarketBar(tk, s0, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "alpaca-sip-1d-raw", fetched_at, False)
                for tk in tickers
            }

        def get_corporate_actions(self, tickers, session):
            return []

        def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
            return {}

    monkeypatch.setattr(se_mod, "_utc_now", lambda: clock_now[0])
    cfg = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY",)))
    ledger = PortfolioLedger(tmp_path / "dc_m3.db", "horizon_30d_size_50k", Decimal("50000"))
    try:
        sig = SignalRecord("sig-m3", "ep-m3", "foundation-30d", "ek-m3", "earnings_call", "AAPL", "long", session_close(FRIDAY), session_close(FRIDAY), FRIDAY, Decimal("100"), session_close(FRIDAY), "ev-m3")
        ledger.record_signal(sig)
        ledger.stage_intent(OrderIntent("int-m3", ("sig-m3",), "horizon_30d_size_50k", "buy", 10, session_close(FRIDAY), s0, "next_session_open", "pending", None, None))
        res = SessionExecutor(ledger, cfg).execute_open_and_mark(s0, "ep-m3", _SlowLiveSource(), {}, processed_at)
        assert res.valid and res.snapshot is not None
        assert ledger.open_positions()[0]["ticker"] == "AAPL"
    finally:
        ledger.close()


def test_r3_b1_direct_execute_open_and_mark_uses_post_fetch_clock_for_actions_and_div_enrichment(tmp_path, monkeypatch):
    """R3-B1: direct execute_open_and_mark passes market_validated_at to _apply_inventory_actions so live actions & dividend payment refresh succeed."""
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.orchestration import session_executor as se_mod
    from tradingagents.strategies.trading_calendar import next_session

    s_prev, s_cur = FRIDAY, MONDAY
    pay_day = next_session(s_cur)
    prev_at = session_close(s_prev) + timedelta(minutes=20)
    processed_at = session_close(s_cur) + timedelta(minutes=20)
    fetched_at = processed_at + timedelta(seconds=12)
    clock_now = [processed_at]

    class _SlowLiveActionSource:
        def get_daily_bars(self, tickers, start, end, *, adjusted=False):
            clock_now[0] = fetched_at
            return {
                (tk, s_cur): MarketBar(tk, s_cur, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "alpaca-sip-1d-raw", fetched_at, False)
                for tk in tickers
            }

        def get_corporate_actions(self, tickers, session):
            clock_now[0] = fetched_at
            if session == s_cur and "AAPL" in tickers:
                return [CorporateAction("ca-r3b1-split", "AAPL", s_cur, "split", Decimal("2"), None, "alpaca", fetched_at, True)]
            return []

        def enrich_dividend_payment_terms(self, actions, *, session):
            clock_now[0] = fetched_at
            return [
                replace(
                    a,
                    payment_date=pay_day,
                    payment_source="alpaca-corporate-actions-v1",
                    payment_reference="r3-b1-refresh",
                    payment_observed_at=fetched_at,
                )
                for a in actions
            ]

        def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
            return {}

    monkeypatch.setattr(se_mod, "_utc_now", lambda: clock_now[0])
    cfg = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY",)))
    ledger = PortfolioLedger(tmp_path / "r3_b1.db", "horizon_30d_size_50k", Decimal("50000"))
    try:
        _open_long(ledger, "AAPL", 10, reference=date(2026, 7, 30), opened=s_prev)
        _open_long(ledger, "MSFT", 10, reference=date(2026, 7, 30), opened=s_prev)
        unpaid = CorporateAction("ca-r3b1-div", "MSFT", s_prev, "cash_dividend", None, Decimal("1.50"), "alpaca", prev_at, True)
        ledger.apply_corporate_actions(s_prev, [unpaid], prev_at)
        ledger.record_marks(
            s_prev,
            {
                "AAPL": MarketBar("AAPL", s_prev, *(Decimal("100"),) * 4, "alpaca-sip-1d-raw", prev_at, False),
                "MSFT": MarketBar("MSFT", s_prev, *(Decimal("100"),) * 4, "alpaca-sip-1d-raw", prev_at, False),
            },
            prev_at,
            persist_all=True,
        )
        ledger.snapshot_account(s_prev, "ep-r3b1", prev_at)
        ledger.record_session_complete(s_prev, prev_at)

        res = SessionExecutor(ledger, cfg).execute_open_and_mark(s_cur, "ep-r3b1", _SlowLiveActionSource(), {}, processed_at)
        assert res.valid and res.snapshot is not None
        aapl_qty = int(ledger.connection.execute("SELECT open_qty FROM lots WHERE ticker='AAPL'").fetchone()[0])
        assert aapl_qty == 20
        row = ledger.connection.execute("SELECT payment_date FROM corporate_actions WHERE action_id='ca-r3b1-div'").fetchone()
        assert row is not None and row[0] == pay_day.isoformat()
    finally:
        ledger.close()
