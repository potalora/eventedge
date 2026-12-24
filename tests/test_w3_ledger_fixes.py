"""Consolidated regression tests for PortfolioLedger, GenerationDB, corporate actions, and SessionExecutor."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
import json
from pathlib import Path
import sqlite3
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.helpers.pipeline_harness import make_market_bar
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies import trading_calendar as tc
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution import (
    BenchmarkObservation, CorporateAction, Fill, MarketBar, OrderIntent, SignalRecord, stable_id,
)
from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaBarFailure, AlpacaDailyBarResult, AlpacaHistoricalSIPSource, SOURCE as SIP_SOURCE,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import (
    AdjustedClose, AlpacaCorporateActionsSource, AlpacaSIPPriceSource, BarValidationError,
    CorporateActionValidationError, GovernedMarketDataError, SIPPriceError, resolve_governed_bars,
)
from tradingagents.strategies.metrics.epochs import EpochContext, EpochManager
from tradingagents.strategies.metrics.models import CandidateInputIssue, MetricEpoch, StrategyHealthRecord
from tradingagents.strategies.orchestration.session_executor import (
    SessionExecutor, SessionInputAcquisitionError, SessionInputBundle, ensure_reference_bars,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.state.ledger.book import IntentMeta, _decode_intent_meta, resolve_split_adjusted_reference_close
from tradingagents.strategies.state.ledger.corporate_actions import validate_corporate_actions_structural
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_policy import PortfolioRiskContext
from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close, session_open

UTC, ET = timezone.utc, ZoneInfo("America/New_York")
THU, FRI, MON, TUE, WED = date(2026, 7, 30), date(2026, 7, 31), date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5)
DEC_24, DEC_28 = date(2026, 12, 24), date(2026, 12, 28)
COHORT, COHORT_2 = "horizon_30d_size_5k", "horizon_30d_size_10k"


def _at(session: date, hours: float = 2.0) -> datetime:
    return session_close(session) + timedelta(hours=hours)


def _bar(ticker: str, session: date, price: str = "100", *, fetched_at: datetime | None = None, source: str = SIP_SOURCE) -> MarketBar:
    px = Decimal(price)
    return make_market_bar(ticker, session, px, open_price=px, source=source, fetched_at=fetched_at or _at(session))


def _benchmarks(session: date, *, fetched_at: datetime | None = None) -> dict[tuple[str, date], AdjustedClose]:
    prior, stamp = previous_session(session), fetched_at or _at(session)
    return {(s, session): AdjustedClose(s, session, Decimal("100"), "fixture-adjusted", stamp, prior, Decimal("100")) for s in ("SPY", "BIL")}


def _cfg(*, bar_max_age_hours: int | None = None, max_open_chase_pct: float = 0.05, max_position_pct: float = 1.0, min_position_value: float = 1.0) -> dict:
    pol = {**DEFAULT_GENERATION_CONFIG.portfolio_policy.to_dict(), "max_open_chase_pct": max_open_chase_pct}
    pl: dict[str, object] = {"pricing_version": "raw-alpaca-sip-v1", "slippage_bps": "0", "margin_financing_rate": "0", "benchmark_symbols": ["SPY", "BIL"], **({"bar_max_age_hours": bar_max_age_hours} if bar_max_age_hours is not None else {})}
    return {"execution": {"mode": "paper"}, "autoresearch": {"total_capital": 10000.0, "portfolio_policy": pol, "risk_discipline": {"reentry_cooldown_days": 0}, "risk_gate": {"long_only": False, "min_position_value": min_position_value, "max_position_pct": max_position_pct, "max_positions": 8, "per_strategy_max": 8}, "short_selling": {"borrow_cost_reject_above": "0.05"}, "paper_ledger": pl}}


def _sig(signal_id: str, ticker: str = "AAPL", direction: str = "long", session: date = FRI, ref_close: str = "100") -> SignalRecord:
    at = session_close(session)
    return SignalRecord(signal_id, "epoch-1", "policy-1", f"ev-{signal_id}", "earnings_call", ticker, direction, at, at, session, Decimal(ref_close), at, f"hash-{signal_id}")


def _stage_entry(ledger: PortfolioLedger, key: str, ticker: str, side: str, qty: int, ref_session: date, due_session: date, *, ref_close: str = "100", meta: dict | None = None) -> OrderIntent:
    sig = _sig(f"sig-{key}", ticker, "short" if side == "short" else "long", ref_session, ref_close=ref_close)
    ledger.record_signal(sig)
    intent = OrderIntent(f"int-{key}", (sig.signal_id,), ledger.cohort_id, side, qty, sig.decision_at, due_session, "next_session_open", "pending", None, None)
    ledger.stage_intent(intent, meta=meta)
    return intent


def _open_lot(ledger: PortfolioLedger, *, tag: str, ticker: str = "AAPL", side: str = "buy", qty: int = 100, price: Decimal = Decimal("100"), ref_session: date | None = None, opened_session: date = FRI, borrow_rate: Decimal | None = None, meta: dict | None = None, mark: bool = False) -> tuple[OrderIntent, str]:
    intent = _stage_entry(ledger, tag, ticker, side, qty, ref_session or opened_session, opened_session, ref_close=str(price), meta=meta)
    ledger.apply_fill(intent, Fill(f"fill-{tag}", intent.intent_id, side, opened_session, session_open(opened_session), _at(opened_session), price, price, qty, Decimal("0"), Decimal("0"), Decimal("0")), borrow_rate=borrow_rate if borrow_rate is not None else (Decimal("0.01") if side == "short" else None))
    if mark:
        ledger.record_marks(opened_session, {ticker: _bar(ticker, opened_session, str(price))}, _at(opened_session), persist_all=True)
    return intent, str(ledger.connection.execute("SELECT lot_id FROM lots WHERE fill_id = ?", (f"fill-{tag}",)).fetchone()["lot_id"])


def _stage_exit(ledger: PortfolioLedger, *, tag: str, sig_id: str, lot_quantities: tuple[tuple[str, int], ...], side: str = "sell", eligible_session: date = MON, stop_price: Decimal | None = None, meta: dict | None = None) -> OrderIntent:
    intent = OrderIntent(f"exit-{tag}", (sig_id,), ledger.cohort_id, side, sum(q for _, q in lot_quantities), session_close(FRI), eligible_session, "resting_stop" if stop_price is not None else "next_session_open", "pending", stop_price, None)
    ledger.stage_exit_intent(intent, lot_quantities, meta=meta)
    return intent


def _epoch(epoch_id: str = "epoch-1") -> MetricEpoch:
    return MetricEpoch(epoch_id, "gen-w3", "a" * 40, "bh", "ch", 2, "1", "raw-alpaca-sip-v1", "1", FRI, None, "open", "")


def _bundle(session: date, bars: dict[str, MarketBar], actions: tuple[CorporateAction, ...] = (), *, fetched_at: datetime | None = None) -> SessionInputBundle:
    return SessionInputBundle(session=session, tickers=tuple(sorted(bars)), bars={(t, session): b for t, b in bars.items()}, actions=actions, benchmarks=_benchmarks(session, fetched_at=fetched_at))


class _SimpleSource:
    def __init__(self, bars=None, actions=None, benchmarks=None, *, enrich_fn=None) -> None:
        self.bars, self.actions, self.benchmarks, self._enrich_fn = dict(bars or {}), list(actions or []), dict(benchmarks or {}), enrich_fn
    def get_daily_bars(self, tickers, start, end, adjusted=False):
        assert not adjusted
        return {k: v for k, v in self.bars.items() if k[0] in tickers and start <= k[1] <= end}
    def get_corporate_actions(self, tickers, session):
        return [a for a in self.actions if a.ticker in tickers and a.session == session]
    def get_total_return_closes(self, symbols, start, end):
        out = {}
        for sym in symbols:
            cur = self.benchmarks.get((sym, end))
            if cur is not None:
                out[(sym, end)], out[(sym, start)] = cur, replace(cur, session=start, close=cur.previous_close or cur.close)
        return out
    def enrich_dividend_payment_terms(self, actions):
        return self._enrich_fn(actions) if self._enrich_fn is not None else list(actions)


def _json_getter(payload: dict | bytes):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return lambda *_a, **_kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(raw))}, content=raw)


# ---------------------------------------------------------------------------
# 1. Split Decimal scaling, prior splits, exit replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("ratio_str", "expected_qty"), [("1.15", 115), ("0.29", 29), ("0.57", 57), ("1.14", 114)])
def test_split_scales_exit_intent_lots_with_exact_decimal(tmp_path: Path, ratio_str: str, expected_qty: int) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        _, lid = _open_lot(ledger, tag="l1", qty=100, opened_session=FRI)
        ex = _stage_exit(ledger, tag="e1", sig_id="sig-l1", lot_quantities=((lid, 100),), eligible_session=MON)
        assert not ledger.apply_corporate_actions(MON, [CorporateAction(f"sp-{ratio_str}", "AAPL", MON, "split", Decimal(ratio_str), None, "fixture", session_close(MON), True)], session_close(MON))[0].flagged
        assert tuple(ledger.connection.execute("SELECT original_qty, open_qty FROM lots WHERE lot_id = ?", (lid,)).fetchone()) == (expected_qty, expected_qty)
        assert int(ledger.connection.execute("SELECT requested_qty FROM order_intents WHERE intent_id = ?", (ex.intent_id,)).fetchone()[0]) == expected_qty
        assert int(ledger.connection.execute("SELECT quantity FROM exit_intent_lots WHERE intent_id = ? AND lot_id = ?", (ex.intent_id, lid)).fetchone()[0]) == expected_qty
        ledger.apply_fill(ledger.intent(ex.intent_id), Fill(f"fx-{ratio_str}", ex.intent_id, "sell", MON, session_open(MON), session_close(MON), Decimal("90"), Decimal("90"), expected_qty, Decimal("0"), Decimal("0"), Decimal("0")))
        assert ledger.open_positions() == []
    finally:
        ledger.close()


def test_prior_split_isolation_integrality_and_exit_replay(tmp_path: Path) -> None:
    l1 = PortfolioLedger(tmp_path / "l1.db", COHORT, Decimal("50000"))
    try:
        _, lot1 = _open_lot(l1, tag="pre", qty=10, price=Decimal("100"), opened_session=FRI)
        _, lot2 = _open_lot(l1, tag="post", qty=20, price=Decimal("50"), opened_session=MON)
        ex1 = _stage_exit(l1, tag="pre", sig_id="sig-pre", lot_quantities=((lot1, 10),), eligible_session=MON, stop_price=Decimal("95"))
        ex2 = _stage_exit(l1, tag="post", sig_id="sig-post", lot_quantities=((lot2, 20),), eligible_session=TUE, stop_price=Decimal("45"))
        assert not l1.apply_corporate_actions(TUE, [CorporateAction("p2x", "AAPL", MON, "split", Decimal("2"), None, "fixture", session_close(TUE), True)], session_close(TUE), allow_prior=True)[0].flagged
        assert (l1.intent(ex1.intent_id).requested_qty, l1.intent(ex1.intent_id).stop_price) == (20, Decimal("47.5"))
        assert (l1.intent(ex2.intent_id).requested_qty, l1.intent(ex2.intent_id).stop_price) == (20, Decimal("45"))
        assert l1.connection.execute("SELECT COUNT(*) FROM intent_action_adjustments WHERE intent_id = ?", (ex2.intent_id,)).fetchone()[0] == 0
        l1.apply_fill(l1.intent(ex2.intent_id), Fill("f-post", ex2.intent_id, "sell", TUE, session_open(TUE), session_close(TUE), Decimal("45"), Decimal("45"), 20, Decimal("0"), Decimal("0"), Decimal("0")))
        assert [p["lot_id"] for p in l1.open_exit_positions()] == [lot1]
    finally:
        l1.close()

    l2 = PortfolioLedger(tmp_path / "l2.db", COHORT, Decimal("50000"))
    try:
        _, pre = _open_lot(l2, tag="pre", qty=10, opened_session=FRI)
        _, post = _open_lot(l2, tag="post", qty=15, opened_session=MON)
        _stage_exit(l2, tag="pre", sig_id="sig-pre", lot_quantities=((pre, 10),), eligible_session=MON)
        _stage_exit(l2, tag="post", sig_id="sig-post", lot_quantities=((post, 15),), eligible_session=TUE)
        assert l2.corporate_action_batch_state_errors(TUE, (CorporateAction("prev", "AAPL", MON, "split", Decimal("0.5"), None, "fixture", session_close(TUE), True),), allow_prior=True) == ()
    finally:
        l2.close()

    l3 = PortfolioLedger(tmp_path / "l3.db", COHORT, Decimal("50000"))
    try:
        _, lid = _open_lot(l3, tag="part", qty=15, opened_session=FRI)
        pex = _stage_exit(l3, tag="pc", sig_id="sig-part", lot_quantities=((lid, 5),), eligible_session=MON)
        l3.apply_fill(pex, Fill("fp", pex.intent_id, "sell", MON, session_open(MON), session_close(MON), Decimal("100"), Decimal("100"), 5, Decimal("0"), Decimal("0"), Decimal("0")))
        rev1 = CorporateAction("rp1", "AAPL", TUE, "split", Decimal("0.5"), None, "fixture", session_close(TUE), True)
        assert l3.corporate_action_batch_state_errors(TUE, (rev1,)) == ()
        l3.apply_corporate_actions(TUE, [rev1], session_close(TUE))
        assert tuple(l3.connection.execute("SELECT original_qty, open_qty FROM lots WHERE lot_id = ?", (lid,)).fetchone()) == (7, 5)
        assert any("missing cash-in-lieu reference price" in e for e in l3.corporate_action_batch_state_errors(TUE, (CorporateAction("rp2", "AAPL", TUE, "split", Decimal("0.5"), None, "fixture", session_close(TUE), True),)))
    finally:
        l3.close()

    for init_q, ratio, exp_q in ((10, Decimal("2"), 20), (20, Decimal("0.5"), 10)):
        lr = PortfolioLedger(tmp_path / f"rep_{ratio}.db", COHORT, Decimal("50000"))
        try:
            _, lid = _open_lot(lr, tag="l1", qty=init_q, opened_session=FRI)
            ex = _stage_exit(lr, tag="e1", sig_id="sig-l1", lot_quantities=((lid, init_q),), eligible_session=MON, stop_price=Decimal("90"))
            lr.apply_corporate_actions(MON, [CorporateAction(f"sp-{ratio}", "AAPL", MON, "split", ratio, None, "fixture", session_close(MON), True)], session_close(MON))
            lr.stage_exit_intent(ex, ((lid, init_q),))
            assert lr.intent(ex.intent_id).requested_qty == exp_q
            assert int(lr.connection.execute("SELECT quantity FROM exit_intent_lots WHERE intent_id = ? AND lot_id = ?", (ex.intent_id, lid)).fetchone()[0]) == exp_q
            _, lid2 = _open_lot(lr, tag="l2", qty=init_q, opened_session=FRI)
            with pytest.raises(LedgerConflictError, match="conflicting exit lot ownership"):
                lr.stage_exit_intent(ex, ((lid, init_q - 2), (lid2, 2)))
        finally:
            lr.close()


# ---------------------------------------------------------------------------
# 2. WAL readonly, schema guards, P0 mark lookahead, shared tables, SAVEPOINT, Epoch
# ---------------------------------------------------------------------------


def test_readonly_wal_schema_guards_and_metric_store_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "generation.sqlite3"
    db = GenerationDB(db_path, shared_connection=True)
    try:
        db.shared_connection.execute("PRAGMA wal_autocheckpoint = 0")
        la = PortfolioLedger(db, COHORT, Decimal("5000"))
        db.save_epoch(_epoch())
        lb = PortfolioLedger(db, COHORT_2, Decimal("10000"))
        assert (tmp_path / "generation.sqlite3-wal").stat().st_size > 0
        main_before = db_path.read_bytes()

        ro_b = PortfolioLedger.open_existing(db_path, cohort_id=COHORT_2, immutable=True)
        try:
            assert ro_b.opening_cash() == Decimal("10000") and ro_b.account_state().cash == Decimal("10000")
        finally:
            ro_b.close()

        ro_db = GenerationDB.open_readonly(db_path, immutable=True)
        try:
            ro_b2 = PortfolioLedger.open_existing(ro_db, cohort_id=COHORT_2, immutable=True)
            try:
                assert ro_b2.opening_cash() == Decimal("10000")
            finally:
                ro_b2.close()
            assert ro_db.load_epoch("epoch-1") == _epoch()
            for fn in (
                lambda: ro_db.save_epoch(_epoch("epoch-2")), lambda: ro_db.close_epoch("epoch-1", MON, "done"),
                lambda: ro_db.invalidate_epoch("epoch-1", MON, "bad"),
                lambda: ro_db.save_strategy_health(StrategyHealthRecord("h1", "epoch-1", FRI, "pol-1", "earnings_call", "legitimate_no_event", 0, {})),
                lambda: ro_db.save_candidate_input_issue(CandidateInputIssue("i1", "epoch-1", FRI, "reference_bar", "AAPL", "missing_data", session_close(FRI).isoformat(), "")),
                lambda: ro_db.record_candidate_input_issue(epoch_id="epoch-1", session=FRI, dependency_kind="reference_bar", ticker="AAPL", reason_code="missing_data"),
            ):
                with pytest.raises(PermissionError, match="readonly"):
                    fn()
        finally:
            ro_db.close()

        with db.connect(readonly=True) as ro_conn:
            assert ro_conn is not db.shared_connection and ro_conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                ro_conn.execute("INSERT INTO schema_metadata VALUES ('bad', 'val')")
        assert db_path.read_bytes() == main_before and db.read_candidate_input_issues("epoch-1") == ()
        la.close(); lb.close()
    finally:
        db.close()

    bad_db = tmp_path / "incomplete.sqlite3"
    with sqlite3.connect(bad_db) as c:
        c.execute("CREATE TABLE schema_metadata (metadata_key TEXT PRIMARY KEY, metadata_value TEXT NOT NULL)")
        c.execute("INSERT INTO schema_metadata VALUES ('schema_version', '3')")
    with pytest.raises(ValueError, match="incomplete"):
        PortfolioLedger.open_existing(bad_db, cohort_id=COHORT)


def test_p0_mark_lookahead_shared_retries_savepoint_and_epoch_guards(tmp_path: Path) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3", shared_connection=True)
    c1, c2 = PortfolioLedger(db, COHORT, Decimal("50000")), PortfolioLedger(db, COHORT_2, Decimal("50000"))
    try:
        _open_lot(c1, tag="c1", qty=10, opened_session=FRI)
        _open_lot(c2, tag="c2", qty=10, opened_session=FRI)
        fri_bar = make_market_bar("AAPL", FRI, Decimal("102"), open_price=Decimal("100"), source=SIP_SOURCE, fetched_at=session_close(FRI))
        c1.mark(FRI, {"AAPL": fri_bar}, "epoch-1", session_close(FRI))
        c2.mark(FRI, {"AAPL": fri_bar}, "epoch-1", session_close(FRI))

        t1, t2 = session_close(MON) + timedelta(minutes=20), session_close(MON) + timedelta(minutes=35)
        mon_bar = make_market_bar("AAPL", MON, Decimal("130"), open_price=Decimal("103"), source=SIP_SOURCE, fetched_at=t1)
        c1.mark(MON, {"AAPL": mon_bar}, "epoch-1", t1)
        c1.record_session_complete(MON, t1)

        c2._active_p0_session = MON
        assert c2.account_state().long_market_value == Decimal("1020")
        msft_int = _stage_entry(c2, "msft", "MSFT", "buy", 5, FRI, MON)
        assert c2.apply_fill(msft_int, Fill("f-msft", msft_int.intent_id, "buy", MON, session_open(MON), session_open(MON), Decimal("200"), Decimal("200"), 5, Decimal("0"), Decimal("0"), Decimal("0"))).long_market_value == Decimal("2020")
        c2._active_p0_session = None
        assert c2.account_state().long_market_value == Decimal("2300")

        c2.connection.execute("INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES ('adj-tue', 'AAPL', ?, '999', '999', '999', '999', 'bad', ?, 1)", (TUE.isoformat(), session_close(TUE).isoformat()))
        assert c2.account_state().long_market_value == Decimal("2300")
        with pytest.raises(ValueError, match="missing persisted mark"):
            c2.snapshot_account(TUE, "epoch-1", session_close(TUE))

        # Shared marks/benchmarks/corporate_actions allow later timestamp, reject economic conflicts
        msft_bar = make_market_bar("MSFT", MON, Decimal("200"), source=SIP_SOURCE, fetched_at=t2)
        c2.record_marks(MON, {"AAPL": replace(mon_bar, fetched_at=t2), "MSFT": msft_bar}, t2, persist_all=True)
        assert c1.read_marks(MON)["AAPL"].fetched_at == t1
        for field, bad_val in (("open", Decimal("104")), ("high", Decimal("140")), ("low", Decimal("95")), ("close", Decimal("129"))):
            with pytest.raises(LedgerConflictError, match="conflicting marks"):
                c2.record_marks(MON, {"AAPL": replace(mon_bar, fetched_at=t2, **{field: bad_val}), "MSFT": msft_bar}, t2, persist_all=True)

        obs1 = BenchmarkObservation(stable_id("bench", COHORT, "epoch-1", "SPY", MON), COHORT, "epoch-1", MON, "SPY", Decimal("500"), "paired_total_return_index_v2", "yfinance-adjusted", t1, True, "")
        obs2 = replace(obs1, observation_id=stable_id("bench", COHORT_2, "epoch-1", "SPY", MON), cohort_id=COHORT_2, observed_at=t2)
        c1.record_benchmark_observation(obs1); c2.record_benchmark_observation(obs2)
        with pytest.raises(LedgerConflictError, match="conflicting benchmark"):
            c2.record_benchmark_observation(replace(obs2, close=Decimal("501")))

        act1 = CorporateAction("sp-sh", "AAPL", MON, "split", Decimal("2"), None, "fixture", t1, True)
        assert not c1.apply_corporate_actions(MON, [act1], t1)[0].flagged and not c2.apply_corporate_actions(MON, [replace(act1, fetched_at=t2)], t2)[0].flagged
        assert c2.session_is_valid(MON, "AAPL")

        # SAVEPOINT rollback on PortfolioLedger & GenerationDB
        with c1.transaction():
            c1._record_signal(_sig("sig-outer"))
            with pytest.raises(RuntimeError, match="inner_fail"):
                with c1.transaction():
                    c1._record_signal(_sig("sig-inner", ticker="NVDA"))
                    raise RuntimeError("inner_fail")
        assert "sig-outer" in {r[0] for r in c1.connection.execute("SELECT signal_id FROM signals")} and "sig-inner" not in {r[0] for r in c1.connection.execute("SELECT signal_id FROM signals")}
        with db.transaction() as oc:
            oc.execute("INSERT INTO schema_metadata VALUES ('outer_key', 'ok')")
            with pytest.raises(RuntimeError, match="inner_db"):
                with db.transaction() as ic:
                    ic.execute("INSERT INTO schema_metadata VALUES ('inner_key', 'leaked')")
                    raise RuntimeError("inner_db")
        keys = {r[0] for r in db.shared_connection.execute("SELECT metadata_key FROM schema_metadata")}
        assert "outer_key" in keys and "inner_key" not in keys

        # Full short lot close with 100/3 margin_reserved leaves exact 0, then invalidate_session fail-closed
        _, lid = _open_lot(c2, tag="short3", ticker="GOOG", side="short", qty=3, price=Decimal("33.33"), opened_session=FRI, borrow_rate=Decimal("0.01"))
        with c2.transaction():
            c2.connection.execute("UPDATE lots SET margin_reserved = '100' WHERE lot_id = ?", (lid,))
        cov = _stage_exit(c2, tag="cov3", sig_id="sig-short3", lot_quantities=((lid, 3),), side="cover", eligible_session=MON)
        c2.apply_fill(cov, Fill("fc3", cov.intent_id, "cover", MON, session_open(MON), session_close(MON), Decimal("30"), Decimal("30"), 3, Decimal("0"), Decimal("0"), Decimal("0")))
        row = c2.connection.execute("SELECT open_qty, margin_reserved FROM lots WHERE lot_id = ?", (lid,)).fetchone()
        assert int(row["open_qty"]) == 0 and Decimal(row["margin_reserved"]) == Decimal("0")

        with pytest.raises(LedgerConflictError, match="conflicting invalid session run"):
            c1.invalidate_session(MON, "late")
        c1.invalidate_session(TUE, "reason-a"); c1.invalidate_session(TUE, "reason-a")
        with pytest.raises(LedgerConflictError, match="conflicting invalid session run"):
            c1.invalidate_session(TUE, "reason-b")

        # EpochManager.invalidate_current uncommitted + readonly + regime_snapshot replay + immutable health_id
        mgr = EpochManager(db)
        ctx = EpochContext("gen_w4", "a" * 40, "beh", "cfg", "next_open_v1", "alpaca_sip_raw_v1", "paper_cost_v1")
        with db.transaction(immediate=True) as conn:
            created = mgr.ensure_epoch(ctx, MON)
            inv = mgr.invalidate_current(MON, "missing_mark", conn=conn)
            assert (inv.epoch_id, inv.status, inv.boundary_reason) == (created.epoch_id, "invalid", "missing_mark")
        ro = GenerationDB.open_readonly(db.path)
        assert ro.current_epoch().status == "invalid"
        open_ep = mgr.ensure_epoch(ctx, TUE)
        assert ro.current_epoch() == open_ep
        with pytest.raises(PermissionError):
            EpochManager(ro).invalidate_current(TUE, "other")

        snap = {"overall_regime": "risk_on", "vix_close": Decimal("16.25"), "observed_date": MON, "tags": ("calm", "low_vol"), "timestamp": "2026-08-03T20:00:00+00:00"}
        gov = dict(session=MON, epoch_id=open_ep.epoch_id, horizon="3m", execution_valid=True)
        db.save_regime_snapshot(snap, staging_valid=False, **gov)
        db.save_regime_snapshot({**snap, "timestamp": "2026-08-03T20:05:00+00:00"}, staging_valid=False, **gov)
        with pytest.raises(ValueError, match="cannot be promoted"):
            db.save_regime_snapshot(snap, staging_valid=True, **gov)
        with pytest.raises(ValueError, match="unequal payload"):
            db.save_regime_snapshot({**snap, "overall_regime": "crisis"}, staging_valid=False, **gov)

        h1 = StrategyHealthRecord("h_fixed", open_ep.epoch_id, MON, "foundation-30d", "earnings_call", "legitimate_no_event", 0, {"attempt": 1})
        db.save_strategy_health(h1)
        with pytest.raises(ValueError, match="immutable health_id"):
            db.save_strategy_health(replace(h1, status="signals", signal_count=1, evidence={"attempt": 2}))
    finally:
        c1.close(); c2.close(); db.close()


# ---------------------------------------------------------------------------
# 3. Price source, SIP transport, corporate-action validation & bundle errors
# ---------------------------------------------------------------------------


def test_price_source_sip_transport_and_corporate_action_validation(monkeypatch) -> None:
    hs, hn = date(2025, 1, 6), datetime(2025, 1, 6, 22, 0, tzinfo=UTC)
    hb = _bar("AAPL", hs, "104", fetched_at=hn)
    assert resolve_governed_bars(Mock(get_daily_bars=Mock(return_value={("AAPL", hs): hb})), ["AAPL"], hs, now=hn) == {"AAPL": hb}
    with pytest.raises(GovernedMarketDataError) as e1:
        resolve_governed_bars(Mock(get_daily_bars=Mock(return_value={("AAPL", hs): replace(hb, fetched_at=hn - timedelta(hours=25))})), ["AAPL"], hs, now=hn)
    assert "stale AAPL" in e1.value.failure_map["AAPL"]
    with pytest.raises(GovernedMarketDataError) as e2:
        resolve_governed_bars(Mock(get_daily_bars=Mock(return_value={("AAPL", hs): replace(hb, fetched_at=hn + timedelta(minutes=5))})), ["AAPL"], hs, now=hn)
    assert "future AAPL" in e2.value.failure_map["AAPL"]
    live_src = Mock(get_daily_bars=lambda tks, s, e, adjusted=False: {(tks[0], s): _bar(tks[0], s, "104", fetched_at=datetime.now(UTC))})
    assert "AAPL" in resolve_governed_bars(live_src, ["AAPL"], hs, now=datetime.now(UTC) - timedelta(seconds=2)) and "AAPL" in resolve_governed_bars(live_src, ["AAPL"], hs)

    now_val = datetime(2026, 8, 3, 22, 0, tzinfo=UTC)
    for exc_cls in (TimeoutError, ConnectionError):
        calls = [0]
        src = AlpacaSIPPriceSource(sip_source=Mock(fetch_daily_bar=Mock(side_effect=exc_cls("glitch")), fetch_daily_bars=Mock(side_effect=AssertionError("no batch"))), now=lambda: (calls.__setitem__(0, calls[0] + 1) or now_val))
        res = src.resolve_candidate_daily_bars(["AAPL"], MON, now_val, timedelta(hours=24))
        assert res.quarantined_tickers == frozenset({"AAPL"}) and "transport_error" in (res.attempts[0].validation_error or "") and calls[0] == 1
        calls[0] = 0
        with pytest.raises(SIPPriceError) as se:
            src.get_daily_bars(["AAPL"], MON, MON)
        assert se.value.failure_map == {"AAPL": AlpacaBarFailure.TRANSPORT_ERROR} and calls[0] == 1

    calls_ok, ok_bar = [0], _bar("AAPL", MON, "104", fetched_at=now_val)
    ok_res = AlpacaDailyBarResult(ok_bar, None, request_start=datetime(2026, 8, 3, 4, 0, tzinfo=UTC), request_end=now_val - timedelta(minutes=15), bar_timestamp=datetime(2026, 8, 3, 4, 0, tzinfo=UTC), response_symbol="AAPL", row_count=1, pagination_complete=True)
    src_ok = AlpacaSIPPriceSource(sip_source=Mock(fetch_daily_bar=Mock(return_value=ok_res)), now=lambda: (calls_ok.__setitem__(0, calls_ok[0] + 1) or now_val))
    assert src_ok.get_daily_bars(["AAPL"], MON, MON)[("AAPL", MON)] == ok_bar and calls_ok[0] == 1
    calls_ok[0] = 0
    assert src_ok.resolve_candidate_daily_bars(["AAPL"], MON, now_val, timedelta(hours=24)).bars[("AAPL", MON)] == ok_bar and calls_ok[0] == 1

    monkeypatch.setenv("ALPACA_API_KEY", "k"); monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    seen_t, clk, pages = [], [100.0], [{"corporate_actions": {"cash_dividends": []}, "next_page_token": "p2"}, {"corporate_actions": {"cash_dividends": []}, "next_page_token": None}]
    def _pg(url, **kw): seen_t.append(kw["timeout"]); clk[0] = 114.5; return _json_getter(pages.pop(0))()
    with request_policy.provider_budget("alpaca", 115.0, clock=lambda: clk[0]):
        AlpacaCorporateActionsSource(now=lambda: now_val, get=_pg).enrich_dividend_payment_terms([CorporateAction("d1", "AAPL", MON, "cash_dividend", None, Decimal("1"), "alpaca-corporate-actions-v1", session_close(MON), True)])
    assert seen_t[0] == (3.0, 12.0) and isinstance(seen_t[1], tuple) and 0 < seen_t[1][0] <= 0.6 and 0 < seen_t[1][1] <= 0.6

    r403 = AlpacaHistoricalSIPSource(get=lambda u, **k: httpx.Response(403, json={"message": "forbidden"})).fetch_daily_bar("AAPL", MON, now=now_val)
    assert (r403.failure, r403.http_status, r403.attempts) == (AlpacaBarFailure.HTTP_ERROR, 403, 1)

    # Corporate action payload validation & bundle error propagation
    as_of = datetime(2026, 7, 31, 22, 0, tzinfo=UTC)
    class _Hybrid(_SimpleSource):
        def __init__(self, act): super().__init__(bars={("AAPL", FRI): _bar("AAPL", FRI, "101", fetched_at=as_of)}, benchmarks=_benchmarks(FRI, fetched_at=as_of)); self._act = act
        def get_corporate_actions(self, t, s): return self._act.get_corporate_actions(t, s)
    for bad in ({}, {"corporate_actions": None, "next_page_token": None}, {"corporate_actions": {"cash_dividends": ["x"]}, "next_page_token": None}, {"corporate_actions": {"cash_dividends": [{"symbol": "AAPL", "ex_date": "2026-07-31", "rate": None}]}, "next_page_token": None}, {"corporate_actions": {"forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": 0, "old_rate": 1}]}, "next_page_token": None}, b'{"corporate_actions": {"cash_dividends": []}, "corporate_actions": {"cash_dividends": []}, "next_page_token": null}'):
        g = _json_getter(bad)
        with pytest.raises(CorporateActionValidationError):
            AlpacaCorporateActionsSource(now=lambda: as_of, get=g).get_corporate_actions(["AAPL"], FRI)
        with pytest.raises(SessionInputAcquisitionError) as exc:
            SessionExecutor.fetch_input_bundle(FRI, ("AAPL",), _Hybrid(AlpacaCorporateActionsSource(now=lambda: as_of, get=g)))
        assert isinstance(exc.value.__cause__, CorporateActionValidationError) and exc.value.action_failures == {"AAPL": "CorporateActionValidationError"}
    ok_b = SessionExecutor.fetch_input_bundle(FRI, ("AAPL",), _Hybrid(AlpacaCorporateActionsSource(now=lambda: as_of, get=_json_getter({"corporate_actions": {"cash_dividends": [{"symbol": "AAPL", "ex_date": "2026-07-31", "rate": 0.25}], "forward_splits": [{"symbol": "AAPL", "ex_date": "2026-07-31", "new_rate": 2, "old_rate": 1}], "reverse_splits": []}, "next_page_token": None}))))
    assert [(a.action_type, a.ratio, a.cash_per_share) for a in ok_b.actions] == [("cash_dividend", None, Decimal("0.25")), ("split", Decimal("2"), None)]

    bm = _bar("AAPL", MON, "100", fetched_at=now_val)
    with pytest.raises(RuntimeError, match="act bug"):
        SessionExecutor.fetch_input_bundle(MON, ("AAPL",), type("_BA", (_SimpleSource,), {"get_corporate_actions": lambda s, t, d: (_ for _ in ()).throw(RuntimeError("act bug"))})(bars={("AAPL", MON): bm}))
    with pytest.raises(KeyError, match="bm key"):
        SessionExecutor.fetch_input_bundle(MON, ("AAPL",), type("_BB", (_SimpleSource,), {"get_total_return_closes": lambda s, sy, a, b: (_ for _ in ()).throw(KeyError("bm key"))})(bars={("AAPL", MON): bm}))
    with pytest.raises(SessionInputAcquisitionError):
        SessionExecutor.fetch_input_bundle(MON, ("AAPL",), type("_BO", (_SimpleSource,), {"get_corporate_actions": lambda s, t, d: (_ for _ in ()).throw(SourceFetchError("to", reason_code="timeout"))})(bars={("AAPL", MON): bm}))


# ---------------------------------------------------------------------------
# 4. Dormant execution/ledger regressions (Bugs #2, #3, #5, #6, #11, #12, #14, #15)
# ---------------------------------------------------------------------------


def test_catchup_dividend_enrichment_and_t1_sector_preservation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "k"); monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    div_p = {"corporate_actions": {"cash_dividends": [{"id": "d1", "symbol": "AAPL", "ex_date": DEC_24.isoformat(), "payable_date": DEC_28.isoformat(), "rate": 1.0, "currency": "USD"}]}, "next_page_token": None}
    ok_get = _json_getter(div_p)
    catchup_now = datetime(2026, 12, 28, 17, 0, tzinfo=ET).astimezone(UTC)
    acts = AlpacaCorporateActionsSource(now=lambda: catchup_now, get=ok_get).get_corporate_actions(["AAPL"], DEC_24)
    assert len(acts) == 1 and acts[0].payment_date is None and acts[0].payment_observed_at is None
    assert AlpacaCorporateActionsSource(now=lambda: datetime(2026, 12, 25, 0, 1, tzinfo=ET).astimezone(UTC), get=ok_get).get_corporate_actions(["AAPL"], DEC_24)[0].payment_date is None
    same_et = datetime(2026, 12, 24, 20, 0, tzinfo=ET).astimezone(UTC)
    assert same_et.date() == date(2026, 12, 25)
    act_ok = AlpacaCorporateActionsSource(now=lambda: same_et, get=ok_get).get_corporate_actions(["AAPL"], DEC_24)[0]
    assert act_ok.payment_date == DEC_28 and act_ok.payment_observed_at == same_et
    cur_now = [datetime(2026, 12, 24, 23, 59, 59, tzinfo=ET).astimezone(UTC)]
    assert AlpacaCorporateActionsSource(now=lambda: cur_now[0], get=lambda *_a, **_k: (cur_now.__setitem__(0, datetime(2026, 12, 25, 0, 0, 1, tzinfo=ET).astimezone(UTC)) or ok_get())).get_corporate_actions(["AAPL"], DEC_24)[0].payment_date is None

    l1 = PortfolioLedger(tmp_path / "cu.db", COHORT, Decimal("10000"))
    try:
        d23 = previous_session(DEC_24)
        _open_lot(l1, tag="a", ticker="AAPL", side="buy", qty=10, ref_session=previous_session(d23), opened_session=d23, mark=True)
        r = SessionExecutor(l1, _cfg()).execute_open_and_mark(DEC_24, "epoch", _bundle(DEC_24, {"AAPL": _bar("AAPL", DEC_24, "99", fetched_at=catchup_now)}, tuple(acts), fetched_at=catchup_now), {}, catchup_now)
        assert r.valid and r.snapshot.dividend_receivable == Decimal("10") and l1.connection.execute("SELECT COUNT(*) FROM ticker_quarantines").fetchone()[0] == 0
    finally:
        l1.close()

    l2 = PortfolioLedger(tmp_path / "ref.db", COHORT, Decimal("10000"))
    try:
        _open_lot(l2, tag="a", ticker="AAPL", side="buy", qty=10, ref_session=THU, opened_session=FRI, mark=True)
        ex_div = CorporateAction("div-mon", "AAPL", MON, "cash_dividend", None, Decimal("1"), "yfinance", _at(MON), True)
        ex = SessionExecutor(l2, _cfg())
        assert ex.execute_open_and_mark(MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "99")}, (ex_div,)), {}, _at(MON)).valid
        pending, called = l2.pending_dividend_actions(), [0]
        assert AlpacaSIPPriceSource(actions_source=AlpacaCorporateActionsSource(now=lambda: _at(WED), payment_terms_fetcher=lambda *a, **k: (called.__setitem__(0, called[0] + 1) or div_p)), now=lambda: _at(WED)).enrich_dividend_payment_terms(pending, session=TUE) == list(pending) and called[0] == 0
        efn = lambda ai: [replace(a, payment_date=TUE, payment_source="alpaca-corporate-actions-v1", payment_reference="ref-1", payment_observed_at=_at(WED)) for a in ai]
        assert ex.execute_open_and_mark(TUE, "epoch", _SimpleSource(bars={("AAPL", TUE): _bar("AAPL", TUE, "99", fetched_at=_at(WED))}, benchmarks=_benchmarks(TUE, fetched_at=_at(WED)), enrich_fn=efn), {}, _at(WED)).valid and len(l2.pending_dividend_actions()) == 1
        assert ex.execute_open_and_mark(WED, "epoch", _SimpleSource(bars={("AAPL", WED): _bar("AAPL", WED, "99", fetched_at=_at(WED))}, benchmarks=_benchmarks(WED, fetched_at=_at(WED)), enrich_fn=efn), {}, _at(WED)).valid and l2.pending_dividend_actions() == ()
        thu_n = next_session(WED)
        r4 = ex.execute_open_and_mark(thu_n, "epoch", _bundle(thu_n, {"AAPL": _bar("AAPL", thu_n, "99")}), {}, _at(thu_n))
        assert r4.valid and r4.snapshot.dividend_cash == Decimal("10") and r4.snapshot.dividend_receivable == Decimal("0")
        assert any("invalid dividend payment observation" in e for e in l2.corporate_action_batch_errors(TUE, (replace(ex_div, action_id="bd", payment_date=TUE, payment_source="alpaca-corporate-actions-v1", payment_reference="r", payment_observed_at=_at(WED)),), _at(WED), allow_prior=True))
    finally:
        l2.close()

    # Bug #3: Candidate sector preserved at T+1 open; Unknown ETF separated from Tech equity; same-sector & correlated short caps
    prof = replace(SIZE_PROFILES["50k"], total_capital=10000, max_positions=8, max_position_pct=0.25, sector_concentration_cap=0.25, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0, max_short_exposure_pct=0.50, max_single_short_pct=0.25, max_correlated_shorts=1, cash_reserve_pct=0.0, margin_cash_buffer_pct=0.0)
    l0 = PortfolioLedger(tmp_path / "sec.db", COHORT, Decimal("10000"))
    try:
        ex0 = SessionExecutor(l0, _cfg(), size_profile=prof)
        ti, ei = _stage_entry(l0, "t", "AAPL", "buy", 10, FRI, MON, meta={"sector": "Technology"}), _stage_entry(l0, "e", "GLD", "buy", 10, FRI, MON, meta={})
        px = {"AAPL": Decimal("100"), "GLD": Decimal("100")}
        assert ex0._current_intent_policy_context(MON, ti.intent_id, px, {}, candidate_ticker="AAPL").sectors["AAPL"] == "Technology"
        assert ex0._current_intent_policy_context(MON, ti.intent_id, px, {}).sectors["AAPL"] == "Technology"
        assert ex0._current_intent_policy_context(MON, ei.intent_id, px, {}, candidate_ticker="GLD").sectors["GLD"] == "Unknown"
        base = PortfolioRiskContext(10000.0, 10000.0, (), (), {"GLD": "Commodities"}, {}, {}, {}, {}, 0.0, frozenset(), ex0.portfolio_policy_config)
        assert ex0._current_intent_policy_context(MON, ei.intent_id, px, {}, base, candidate_ticker="GLD").sectors["GLD"] == "Commodities"
    finally:
        l0.close()

    for name, held, staged, borrow, expect_st, reason_sub in (
        ("etf_vs_tech", ("GLD", "buy", 24, {}), ("AAPL", "buy", 20, {"sector": "Technology", "annualized_volatility": {"GLD": 0.15, "AAPL": 0.15}}), {}, "filled", ""),
        ("same_sector", ("MSFT", "buy", 20, {"sector": "Technology"}), ("AAPL", "buy", 10, {"sector": "Technology", "annualized_volatility": {"MSFT": 0.15, "AAPL": 0.15}}), {}, "rejected", "sector"),
        ("corr_short", ("MSFT", "short", 10, {"sector": "Technology"}), ("AAPL", "short", 5, {"sector": "Technology", "annualized_volatility": {"MSFT": 0.15, "AAPL": 0.15}}), {"MSFT": Decimal("0.01"), "AAPL": Decimal("0.01")}, "rejected", "correlated_short"),
    ):
        l = PortfolioLedger(tmp_path / f"{name}.db", COHORT, Decimal("10000"))
        try:
            _open_lot(l, tag="h", ticker=held[0], side=held[1], qty=held[2], ref_session=THU, opened_session=FRI, meta=held[3], mark=True)
            si = _stage_entry(l, "s", staged[0], staged[1], staged[2], FRI, MON, meta=staged[3])
            assert SessionExecutor(l, _cfg(), size_profile=prof).execute_open_and_mark(MON, "epoch", _bundle(MON, {held[0]: _bar(held[0], MON, "100"), staged[0]: _bar(staged[0], MON, "100")}), borrow, _at(MON)).valid
            assert l.intent(si.intent_id).status == expect_st
            if reason_sub:
                assert reason_sub in l.connection.execute("SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (si.intent_id,)).fetchone()[0]
        finally:
            l.close()


def test_overnight_splits_on_pending_entries_and_dormant_ledger_guards(tmp_path: Path) -> None:
    # Bug #5: Forward 2:1, 10:1, 2:1+gap, reverse 1:2 buy/short/short-gap
    for name, side, ratio, open_px, min_val, borrow, expect_qty, expect_rej in (
        ("fwd2", "buy", "2", "50", 500.0, {}, 20, False), ("fwd2_gap", "buy", "2", "55", 1.0, {}, 0, True),
        ("fwd10", "buy", "10", "10", 500.0, {}, 100, False), ("rev_buy", "buy", "0.5", "200", 1.0, {}, 5, False),
        ("rev_short", "short", "0.5", "200", 1.0, {"AAPL": Decimal("0.01")}, 5, False), ("rev_sg", "short", "0.5", "180", 1.0, {"AAPL": Decimal("0.01")}, 0, True),
    ):
        l = PortfolioLedger(tmp_path / f"{name}.db", COHORT, Decimal("10000"))
        try:
            ent = _stage_entry(l, "e", "AAPL", side, 10, FRI, MON, ref_close="100")
            sp = CorporateAction(f"sp-{name}", "AAPL", MON, "split", Decimal(ratio), None, "yfinance", _at(MON), True)
            assert SessionExecutor(l, _cfg(min_position_value=min_val, max_open_chase_pct=0.05)).execute_open_and_mark(MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, open_px)}, (sp,)), borrow, _at(MON)).valid
            if expect_rej:
                assert l.intent(ent.intent_id).status == "rejected" and "max_open_chase_pct" in l.connection.execute("SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (ent.intent_id,)).fetchone()[0]
            else:
                fills = l.read_fills(MON, MON)
                assert len(fills) == 1 and fills[0].quantity == expect_qty and fills[0].fill_price == Decimal(open_px)
                if name == "fwd2":
                    assert l.intent_meta(ent.intent_id)["split_adjustment_ratio"] == "2" and Decimal(str(l.intent_meta(ent.intent_id)["signal_ref_close"])) == Decimal("50")
        finally:
            l.close()

    # Exact rounding, floor-to-0 rejection, post-split untouched, idempotent replay, chained 2:1*3:1 projection, T+1 open trim
    lr = PortfolioLedger(tmp_path / "round.db", COHORT, Decimal("50000"))
    try:
        odd, one, exa, chn, post = _stage_entry(lr, "odd", "ODD", "buy", 5, FRI, MON), _stage_entry(lr, "one", "ONE", "buy", 1, FRI, MON), _stage_entry(lr, "exa", "EXA", "buy", 100, FRI, MON), _stage_entry(lr, "chn", "CHN", "buy", 10, FRI, TUE), _stage_entry(lr, "post", "ODD", "buy", 5, MON, TUE, ref_close="200")
        acts = [CorporateAction("s1", "ODD", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True), CorporateAction("s2", "ONE", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True), CorporateAction("s3", "EXA", MON, "split", Decimal("1.15"), None, "yfinance", _at(MON), True), CorporateAction("s4", "CHN", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True), CorporateAction("s5", "CHN", MON, "split", Decimal("3"), None, "yfinance", _at(MON), True)]
        assert all(not e.flagged for e in lr.apply_corporate_actions(MON, acts, _at(MON)))
        assert (lr.intent(odd.intent_id).requested_qty, lr.intent(post.intent_id).requested_qty, lr.intent(exa.intent_id).requested_qty) == (2, 5, 115)
        assert (lr.intent(one.intent_id).status, lr.intent(one.intent_id).requested_qty) == ("rejected", 1)
        assert tuple(lr.connection.execute("SELECT original_qty, adjusted_qty FROM intent_action_adjustments WHERE intent_id = ?", (one.intent_id,)).fetchone()) == (1, 0)
        lr.stage_intent(odd); lr.stage_intent(one); assert lr.apply_corporate_actions(MON, acts, _at(MON)) == []
        proj = {r["intent_id"]: r for r in lr.policy_pending_entry_projection()}[chn.intent_id]
        assert proj["quantity"] == 60 and proj["reference_close"] == Decimal("100") / Decimal("6") and abs(proj["marked_value"] - Decimal("1000")) < Decimal("1e-20")
    finally:
        lr.close()

    prof = replace(SIZE_PROFILES["5k"], total_capital=10000, max_position_pct=0.20, sector_concentration_cap=1.0, max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0, cash_reserve_pct=0.0)
    lt = PortfolioLedger(tmp_path / "trim.db", COHORT, Decimal("10000"))
    try:
        buy = _stage_entry(lt, "trim", "AAPL", "buy", 20, FRI, MON, meta={"sector": "Technology", "annualized_volatility": {"AAPL": 0.15}})
        assert SessionExecutor(lt, _cfg(max_position_pct=0.20, max_open_chase_pct=0.05), size_profile=prof).execute_open_and_mark(MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "51")}, (CorporateAction("sp2", "AAPL", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True),)), {}, _at(MON)).valid
        assert lt.intent(buy.intent_id).status == "filled" and lt.read_fills(MON, MON)[0].quantity == 39
    finally:
        lt.close()

    # Bug #6: cooling_tickers stop_loss/resting_stop/SQL/entry-noise/corrupt-json
    lc = PortfolioLedger(tmp_path / "cool.db", COHORT, Decimal("50000"))
    try:
        for tag, tk, side, sp, meta, raw_sql in (("s1", "SLONG", "sell", None, {"exit_reason": "stop_loss"}, None), ("s2", "SSHRT", "cover", None, {"exit_reason": "stop_loss"}, None), ("s3", "SLSQL", "sell", None, None, '{"exit_reason":"stop_loss"}'), ("s4", "RSTOP", "sell", Decimal("95"), None, None), ("s5", "TIMEX", "sell", None, {"exit_reason": "time_exit"}, None), ("s6", "PLAIN", "sell", None, None, None)):
            ent, lid = _open_lot(lc, tag=f"o-{tag}", ticker=tk, side="buy" if side == "sell" else "short", qty=10, ref_session=THU, opened_session=FRI, mark=True)
            exi = _stage_exit(lc, tag=tag, sig_id=ent.signal_ids[0], lot_quantities=((lid, 10),), side=side, eligible_session=MON, stop_price=sp, meta=meta)
            if raw_sql:
                with lc.transaction(): lc.connection.execute("UPDATE order_intents SET meta_json = ? WHERE intent_id = ?", (raw_sql, exi.intent_id))
            lc.apply_fill(exi, Fill(f"fx-{tag}", exi.intent_id, side, MON, session_open(MON), _at(MON), Decimal("90"), Decimal("90"), 10, Decimal("0"), Decimal("0"), Decimal("0")))
        _open_lot(lc, tag="noise", ticker="NOISE", side="buy", qty=5, ref_session=FRI, opened_session=MON, meta={"exit_reason": "stop_loss"})
        cur = MON
        for _ in range(7):
            assert lc.cooling_tickers(cur, 7) == {"SLONG", "SSHRT", "SLSQL", "RSTOP"}
            cur = next_session(cur)
        assert lc.cooling_tickers(cur, 7) == set() and lc.cooling_tickers(MON, 0) == set()
        with lc.transaction(): lc.connection.execute("UPDATE order_intents SET meta_json = '{bad' WHERE intent_id = 'exit-s6'")
        with pytest.raises(LedgerConflictError, match="corrupt order_intents.meta_json"):
            lc.cooling_tickers(MON, 7)
    finally:
        lc.close()

    # Bug #11, #12, #14, #15 & IntentMeta contract
    f48, p48 = _at(MON), _at(MON) + timedelta(hours=48)
    src48 = _SimpleSource(bars={("SHRT", MON): _bar("SHRT", MON, "100", fetched_at=f48), ("AAPL", MON): _bar("AAPL", MON, "100", fetched_at=f48)}, benchmarks=_benchmarks(MON, fetched_at=f48))
    with patch("tradingagents.strategies.orchestration.session_executor._utc_now", return_value=p48), patch("tradingagents.strategies.execution.price_source._utc_now", return_value=p48):
        b_def = SessionExecutor.fetch_input_bundle(MON, ("AAPL",), src48, governed=True, processed_at=p48)
        assert "AAPL" in b_def.governed_failure_map and "SPY" not in b_def.governed_failure_map and b_def.benchmarks == {}
        b_72 = SessionExecutor.fetch_input_bundle(MON, ("AAPL", "SHRT"), src48, governed=True, processed_at=p48, max_fetch_age=timedelta(hours=72))
        assert b_72.governed_failure_map == {} and ("SPY", MON) in b_72.benchmarks
    la = PortfolioLedger(tmp_path / "age.db", COHORT, Decimal("10000"))
    try:
        _open_lot(la, tag="sh", ticker="SHRT", side="short", qty=5, ref_session=THU, opened_session=FRI, mark=True)
        buy_a = _stage_entry(la, "aa", "AAPL", "buy", 5, FRI, MON)
        assert SessionExecutor(la, _cfg(bar_max_age_hours=72)).execute_open_and_mark(MON, "epoch", src48, {"SHRT": Decimal("0.01")}, p48).valid and la.intent(buy_a.intent_id).status == "filled"
        tight = _stage_entry(la, "tg", "MSFT", "buy", 2, FRI, MON)
        with pytest.raises(BarValidationError, match="stale MSFT"):
            ExecutionBridge(_cfg(bar_max_age_hours=6), ledger=la).execute_due_intent(tight, _bar("MSFT", MON, "100", fetched_at=f48), la.account_state(), {"processing_at": f48 + timedelta(hours=12), "opening_prices": {"MSFT": Decimal("100")}}, PaperCostModel({"slippage_bps": "0"}))
    finally:
        la.close()
    for ns in (date(2026, 12, 25), date(2026, 8, 2)):
        rd = next_session(ns)
        ba = CorporateAction(f"a-{ns}", "AAPL", ns, "cash_dividend", None, Decimal("1"), "yfinance", _at(rd), True)
        ln = PortfolioLedger(tmp_path / f"nx_{ns}.db", COHORT, Decimal("10000"))
        try:
            assert any("non-session corporate action" in e for e in ln.corporate_action_batch_errors(rd, (ba,), _at(rd), allow_prior=True))
            ev = ln.apply_corporate_actions(rd, [ba], _at(rd), allow_prior=True)
            assert ev[0].flagged and "non-session corporate action" in ev[0].detail
        finally:
            ln.close()
        assert any("non-session corporate action" in e for e in validate_corporate_actions_structural(ns, (ba,), _at(rd), allowed_tickers=("AAPL",), max_age=timedelta(hours=24), check_dividend_terms=True))

    hs, hn, wn = date(2025, 1, 6), session_close(date(2025, 1, 6)) + timedelta(hours=2), datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
    hb = _bar("AAPL", hs, "100", fetched_at=hn)
    with patch("tradingagents.strategies.orchestration.session_executor._utc_now", return_value=wn), patch("tradingagents.strategies.execution.price_source._utc_now", return_value=wn):
        assert ("SPY", hs) in SessionExecutor.fetch_input_bundle(hs, ("AAPL",), _SimpleSource(bars={("AAPL", hs): hb}, benchmarks=_benchmarks(hs, fetched_at=hn)), governed=True, processed_at=hn).benchmarks
        assert SessionExecutor.fetch_input_bundle(hs, ("AAPL",), _SimpleSource(bars={("AAPL", hs): hb}, benchmarks=_benchmarks(hs, fetched_at=hn - timedelta(hours=25))), governed=True, processed_at=hn).benchmarks == {}
        assert ensure_reference_bars(_SimpleSource(bars={("AAPL", hs): hb}), {"AAPL"}, hs, hn) == {"AAPL": hb}
        with pytest.raises(BarValidationError, match="stale AAPL"):
            ensure_reference_bars(_SimpleSource(bars={("AAPL", hs): replace(hb, fetched_at=hn - timedelta(hours=25))}), {"AAPL"}, hs, hn)
        with pytest.raises(BarValidationError, match="future AAPL"):
            ensure_reference_bars(_SimpleSource(bars={("AAPL", hs): replace(hb, fetched_at=hn + timedelta(minutes=5))}), {"AAPL"}, hs, hn)
    p_mon = _at(MON)
    with patch("tradingagents.strategies.orchestration.session_executor._utc_now", return_value=p_mon + timedelta(seconds=5)):
        cb = _bar("AAPL", MON, "100", fetched_at=p_mon + timedelta(seconds=1))
        assert ensure_reference_bars(_SimpleSource(bars={("AAPL", MON): cb}), {"AAPL"}, MON, p_mon) == {"AAPL": cb}
        with pytest.raises(BarValidationError, match="future AAPL"):
            ensure_reference_bars(_SimpleSource(bars={("AAPL", MON): _bar("AAPL", MON, "100", fetched_at=p_mon + timedelta(seconds=6))}), {"AAPL"}, MON, p_mon)

    for fn in (tc.is_session, tc.next_session, tc.previous_session, tc.held_session, tc.session_open, tc.session_close):
        assert fn.cache_info().maxsize == 4096
    tc.is_session.cache_clear()
    assert tc.is_session(MON) and tc.is_session(MON) and tc.is_session.cache_info().hits >= 1

    assert set(IntentMeta.__annotations__) == {"sector", "event_key", "source_event_keys", "strategy_tags", "risk_tags", "annualized_volatility", "candidate_annualized_volatility", "staged_cap_notional", "exit_reason", "signal_ref_close", "split_adjustment_ratio", "pre_split_exit_lots"}
    assert _decode_intent_meta(None) == {} and _decode_intent_meta("") == {}
    for bad in ("{not-json", "[1, 2]", "123", 42):
        with pytest.raises(LedgerConflictError, match="corrupt order_intents.meta_json"): _decode_intent_meta(bad)
    assert resolve_split_adjusted_reference_close(Decimal("100"), {"split_adjustment_ratio": "2", "signal_ref_close": "999"}) == Decimal("50")
    assert resolve_split_adjusted_reference_close(Decimal("100"), {"signal_ref_close": "50"}) == Decimal("50")
    with pytest.raises(ValueError, match="split_adjustment_ratio"): resolve_split_adjusted_reference_close(Decimal("100"), {"split_adjustment_ratio": "0"})
    lm = PortfolioLedger(tmp_path / "meta.db", COHORT, Decimal("10000"))
    try:
        b = _stage_entry(lm, "norm", "AAPL", "buy", 10, FRI, MON)
        lm.apply_corporate_actions(MON, [CorporateAction("a", "AAPL", MON, "split", Decimal("2.00"), None, "yfinance", _at(MON), True), CorporateAction("b", "AAPL", MON, "split", Decimal("0.50"), None, "yfinance", _at(MON), True)], _at(MON))
        assert lm.intent_meta(b.intent_id)["split_adjustment_ratio"] == "1" and lm.intent_meta(b.intent_id)["signal_ref_close"] == "100"
        leg = _stage_entry(lm, "leg", "MSFT", "buy", 20, FRI, TUE, meta={"signal_ref_close": "50"})
        lp = {r["intent_id"]: r for r in lm.policy_pending_entry_projection()}[leg.intent_id]
        assert lp["reference_close"] == Decimal("50") and lp["marked_value"] == Decimal("1000")
        assert inspect.signature(lm.consumed_event_keys).parameters["limit"].default == 65_536
        for i in range(3): _open_lot(lm, tag=f"ev-{i}", ticker=f"T{i}", side="buy", qty=1, ref_session=THU, opened_session=FRI)
        assert len(lm.consumed_event_keys()) == 3
        with pytest.raises(LedgerConflictError, match="consumed-event projection limit 2"): lm.consumed_event_keys(limit=2)
    finally:
        lm.close()
