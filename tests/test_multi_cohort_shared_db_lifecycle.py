"""End-to-end multi-cohort unified generation.sqlite3 lifecycle, parity, and safety tests."""
from __future__ import annotations

import copy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import re
import sqlite3
from typing import Any
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tests.helpers.pipeline_harness import empty_data_acquisition
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import GenerationConfig, build_default_cohorts
from tradingagents.strategies.execution import CorporateAction, MarketBar, stable_id
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    BarValidationError,
    CandidateBarAttempt,
    CandidateBarResolution,
    GovernedMarketDataError,
)
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading_calendar import previous_session, session_close, session_open

S1, S2, S3, S4 = date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5), date(2026, 8, 6)
DELETED_TABLES = frozenset({
    "session_shared_seals", "session_phases", "session_execution_contexts",
    "critical_gap_markers", "policy_audit_records", "dividend_events",
})


def _session_history_df(end_session: date, close_price: float, sessions: int = 80) -> pd.DataFrame:
    days = [previous_session(end_session)]
    for _ in range(sessions - 1):
        days.append(previous_session(days[-1]))
    days.reverse()
    closes = close_price * (1.0 + 0.008 * np.sin(np.arange(len(days), dtype=float) * 0.45))
    return pd.DataFrame(
        {"Open": closes * 0.998, "High": closes * 1.006, "Low": closes * 0.994, "Close": closes, "Volume": np.full(len(days), 2_000_000.0)},
        index=pd.DatetimeIndex([pd.Timestamp(d) for d in days]),
    )


class _DeterministicPriceSource:
    def __init__(self) -> None:
        D = Decimal
        self._prices: dict[date, dict[str, tuple[Decimal, Decimal]]] = {
            S1: {"COPX": (D("50"), D("50")), "SLV": (D("30"), D("30")), "SHRT": (D("40"), D("40")), "BRKHI": (D("2500"), D("2500")), "XLE": (D("80"), D("80")), "SPY": (D("500"), D("500")), "BIL": (D("91"), D("91"))},
            S2: {"COPX": (D("50"), D("52")), "SLV": (D("30"), D("30")), "SHRT": (D("40"), D("40")), "BRKHI": (D("2500"), D("2510")), "XLE": (D("80"), D("81")), "SPY": (D("500"), D("502")), "BIL": (D("91"), D("91.01"))},
            S3: {"COPX": (D("54"), D("55")), "SLV": (D("29"), D("29.50")), "SHRT": (D("20"), D("20.50")), "BRKHI": (D("2520"), D("2530")), "XLE": (D("83"), D("84")), "SPY": (D("502"), D("505")), "BIL": (D("91.01"), D("91.02"))},
            S4: {"COPX": (D("55"), D("56")), "SLV": (D("29.50"), D("30.00")), "SHRT": (D("20.50"), D("21.00")), "BRKHI": (D("2530"), D("2540")), "XLE": (D("84"), D("85")), "SPY": (D("505"), D("507")), "BIL": (D("91.02"), D("91.03"))},
        }
        self._bench_prev = {
            S1: {"SPY": D("499"), "BIL": D("90.99")}, S2: {"SPY": D("500"), "BIL": D("91")},
            S3: {"SPY": D("502"), "BIL": D("91.01")}, S4: {"SPY": D("505"), "BIL": D("91.02")},
        }
        self.slv_div_id = stable_id("div", "SLV", S3.isoformat())
        self.shrt_split_id = stable_id("split", "SHRT", S3.isoformat())
        self.current_session: date = S1

    def _bar(self, ticker: str, session: date) -> MarketBar:
        op, cl = self._prices[session][ticker]
        return MarketBar(ticker, session, op, max(op, cl) + Decimal("0.50"), min(op, cl) - Decimal("0.50"), cl, "alpaca-sip-1d-raw", session_close(session) + timedelta(minutes=20), False)

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, *, adjusted=False):
        assert not adjusted and start_session == end_session_inclusive
        return {(t, start_session): self._bar(t, start_session) for t in tickers}

    def resolve_candidate_daily_bars(self, tickers, session, processed_at, max_age=timedelta(hours=24)):
        bars = {(t, session): self._bar(t, session) for t in tickers}
        attempts = tuple(CandidateBarAttempt(b.ticker, session, 1, b.source, b.fetched_at, b.open, b.high, b.low, b.close, None) for _, b in sorted(bars.items()))
        return CandidateBarResolution(bars, attempts, frozenset(), frozenset())

    def get_corporate_actions(self, tickers, session):
        if session != S3:
            return ()
        fetched = session_close(S3) + timedelta(minutes=10)
        actions = []
        if "SHRT" in tickers:
            actions.append(CorporateAction(self.shrt_split_id, "SHRT", S3, "split", Decimal("2"), None, "yfinance", fetched, True))
        if "SLV" in tickers:
            actions.append(CorporateAction(self.slv_div_id, "SLV", S3, "cash_dividend", None, Decimal("1.00"), "yfinance", fetched, True, payment_date=None))
        return tuple(actions)

    def enrich_dividend_payment_terms(self, pending):
        if self.current_session < S4:
            return ()
        return tuple(
            CorporateAction(a.action_id, a.ticker, a.session, a.action_type, None, a.cash_per_share, a.source, a.fetched_at, True,
                            payment_date=S4, payment_source="alpaca_corporate_actions", payment_reference="pay-slv-s4", payment_observed_at=session_open(S4) - timedelta(hours=2))
            for a in pending if a.action_id == self.slv_div_id
        )

    def fetch_close_history(self, tickers, start, end, *, adjustment="split", now=None):
        day_prices = self._prices.get(self.current_session) or self._prices[S1]
        return CloseHistoryResult(closes={tk: _session_history_df(self.current_session, float(day_prices[tk][1]) if tk in day_prices else 100.0) for tk in tickers}, missing=(), provider_outage=False)

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        fetched = session_close(end_session_inclusive) + timedelta(minutes=20)
        out: dict[tuple[str, date], AdjustedClose] = {}
        for sym in symbols:
            prev_c, curr_c = self._bench_prev[end_session_inclusive][sym], self._prices[end_session_inclusive][sym][1]
            out[(sym, start_session)] = AdjustedClose(sym, start_session, prev_c, "yfinance-adjusted", fetched)
            out[(sym, end_session_inclusive)] = AdjustedClose(sym, end_session_inclusive, curr_c, "yfinance-adjusted", fetched, previous_session=start_session, previous_close=prev_c)
        return out


class _HeterogeneousStrategy:
    name = "earnings_call"
    track = "paper_trade"
    data_sources = ["yfinance"]

    def __init__(self, schedule: dict[tuple[date, str], list[Candidate]]) -> None:
        self._schedule = schedule

    def get_param_space(self, horizon: str = "30d") -> dict[str, Any]:
        return {"hold_days": (1, 30)}

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        return {"horizon": horizon, "hold_days": 30}

    def screen(self, data, trading_date, params):
        return copy.deepcopy(self._schedule.get((date.fromisoformat(str(trading_date)), str(params.get("horizon", "30d"))), []))

    def check_exit(self, ticker, entry_price, current_price, holding_days, params, data, direction="long"):
        return (True, "thesis_complete") if params.get("horizon") == "3m" and ticker == "COPX" else (False, "")

    def build_propose_prompt(self, context):
        return "test"


def _sig(ticker: str, direction: str, session: date, suffix: str) -> Candidate:
    obs = (session_close(session) - timedelta(hours=1)).isoformat()
    return Candidate(
        ticker=ticker, date=session.isoformat(), direction=direction, score=8.5,
        metadata={"source": "test", "event_key": f"evt:{ticker}:{direction}:{session.isoformat()}:{suffix}", "year": session.year,
                  "quarter": f"{session.isoformat()}-{direction}-{suffix}", "observed_at": obs, "published_at": obs,
                  "commodity": ticker, "report_date": session.isoformat(), "borrow_cost": "0.01"},
    )


def _default_schedule() -> dict[tuple[date, str], list[Candidate]]:
    return {
        (S1, "3m"): [_sig("COPX", "long", S1, "s1"), _sig("SLV", "long", S1, "s1")],
        (S1, "6m"): [_sig("COPX", "long", S1, "s1"), _sig("SHRT", "short", S1, "s1"), _sig("BRKHI", "long", S1, "s1")],
        (S1, "1y"): [_sig("XLE", "long", S1, "s1"), _sig("SHRT", "short", S1, "s1")],
        (S2, "30d"): [_sig("SLV", "long", S2, "s2")],
    }


def _build_orchestrator(state_dir: Path, price_source: _DeterministicPriceSource, schedule, *, cohort_names: set[str] | None = None) -> DailyRunner:
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("earnings_call",),
        paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id="gen008-reset-policy", benchmark_symbols=("SPY", "BIL"), bar_max_age_hours=24),
        portfolio_policy=replace(DEFAULT_GENERATION_CONFIG.portfolio_policy, version="portfolio_policy_v2", volatility_lookback_sessions=60, annualized_volatility_floor=0.15, max_open_chase_pct=0.05),
    )
    cohorts = [c for c in build_default_cohorts(state_dir, use_llm=False) if cohort_names is None or c.name in cohort_names]
    owner = DailyRunner(cohorts, cfg, generation_id="gen_008", generation_commit="abc123def456", state_dir=state_dir,
                        data_acquisition=empty_data_acquisition(cfg, price_source=price_source), price_source=price_source, strategies=[_HeterogeneousStrategy(schedule)])
    owner._fetch_enrichment = lambda *_a, **_kw: {}
    return owner


def _run_session_at(owner: DailyRunner, price_source: _DeterministicPriceSource, session: date) -> dict[str, Any]:
    price_source.current_session = session
    fixed_now = session_close(session) + timedelta(minutes=20)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    with (
        patch("tradingagents.strategies.orchestration.daily_pipeline.datetime", _FixedDateTime),
        patch("tradingagents.strategies.orchestration.session_executor._utc_now", return_value=fixed_now),
        patch("tradingagents.strategies.execution.price_source._utc_now", return_value=fixed_now),
    ):
        return owner.run_daily(session.isoformat())


def _cohort_fp(ledger: PortfolioLedger, epoch_id: str, final_session: date, book: Any) -> dict[str, Any]:
    conn, cid = ledger.connection, ledger.cohort_id
    return {
        "account_state": ledger.account_state(max_mark_session=final_session),
        "fills": [(f.session, f.side, f.reference_price, f.fill_price, f.quantity, f.slippage, f.commission, f.other_fees) for f in ledger.read_fills()],
        "lots": [tuple(r) for r in conn.execute("SELECT ticker, direction, opened_session, entry_price, original_qty, open_qty, margin_reserved FROM lots WHERE cohort_id = ? ORDER BY opened_session, ticker, direction, entry_price", (cid,)).fetchall()],
        "borrows": [tuple(r) for r in conn.execute("SELECT session, amount, annual_rate, flagged FROM borrow_accruals WHERE cohort_id = ? ORDER BY session, accrual_id", (cid,)).fetchall()],
        "receivables": [tuple(r) for r in conn.execute("SELECT session, direction, amount, payment_date, settled_session FROM dividend_receivables WHERE cohort_id = ? ORDER BY session, receivable_id", (cid,)).fetchall()],
        "snapshots": [(s.session, s.cash, s.long_market_value, s.short_liability, s.margin_used, s.buying_power, s.realized_pnl, s.unrealized_pnl, s.borrow_cost, s.financing_cost, s.dividend_cash, s.dividend_receivable, s.net_equity, s.high_water_mark, s.valid) for s in ledger.read_snapshots()],
        "pending_late_signals": [(rec.signal_id, rec.ticker, rec.strategy, ctx) for rec, ctx, _ in book.ledger.read_pending_cutoff_late_signals(epoch_id, book.policy_id, final_session)],
        "cohort_signal_ids": ledger.cohort_signal_ids(),
    }


def _count(conn: sqlite3.Connection, table: str, session: date, extra: str = "") -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session = ?{extra}", (session.isoformat(),)).fetchone()[0])


def test_16_cohort_three_session_heterogeneous_unified_vs_isolated_parity(tmp_path: Path) -> None:
    schedule = _default_schedule()
    src = _DeterministicPriceSource()
    with _build_orchestrator(tmp_path / "unified", src, schedule) as owner:
        conn = owner.generation_db.shared_connection
        assert conn is not None and all(c.ledger.connection is conn for c in owner.cohorts)
        all_tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()}
        shared_tables = {t for t in all_tables if "cohort_id" not in {str(c[1]) for c in conn.execute(f"PRAGMA table_info({t})").fetchall()}}
        assert not (DELETED_TABLES & all_tables) and {"marks", "signals", "corporate_actions", "benchmark_observations"} <= shared_tables

        traced_sql: list[str] = []
        conn.set_trace_callback(traced_sql.append)
        try:
            # S1: decoupled benchmarks persisted with 0 open lots.
            res1 = _run_session_at(owner, src, S1)
            assert len(res1) == 16 and all(not r["error"] and r["execution_valid"] and r["staging_valid"] for r in res1.values())
            epoch_id = owner._epoch_id
            assert epoch_id is not None and owner.generation_db.load_epoch(epoch_id).status == "open"
            assert {"SPY", "BIL"} <= {str(r[0]) for r in conn.execute("SELECT symbol FROM benchmark_observations WHERE session = ? AND valid = 1", (S1.isoformat(),)).fetchall()}

            # S2: heterogeneous fills (BRKHI 0 in 5k, >0 in 100k; 30d empty) + idempotent replay.
            res2 = _run_session_at(owner, src, S2)
            assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] for r in res2.values())
            by_name = {c.config.name: c for c in owner.cohorts}
            assert "BRKHI" not in {p["ticker"] for p in by_name["horizon_6m_size_5k"].ledger.open_positions()}
            assert "BRKHI" in {p["ticker"] for p in by_name["horizon_6m_size_100k"].ledger.open_positions()}
            assert by_name["horizon_30d_size_5k"].ledger.open_positions() == []
            replay2 = _run_session_at(owner, src, S2)
            assert all(not r["error"] and r.get("replayed") is True and r["execution_valid"] for r in replay2.values())

            # S3: 2:1 short split on SHRT, SLV ex-div, COPX exit kept in marks for bundle=None, writer-order-independent benchmark PK.
            res3 = _run_session_at(owner, src, S3)
            assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] for r in res3.values())
            assert "COPX" in by_name["horizon_3m_size_5k"].executor.validated_execution_reference_bars(S3, epoch_id, bundle=None)
            assert by_name["horizon_30d_size_5k"].ledger.dividend_receivable() == Decimal("0")
            assert by_name["horizon_3m_size_5k"].ledger.dividend_receivable() > Decimal("0")
            for row in conn.execute("SELECT observation_id, symbol FROM benchmark_observations WHERE epoch_id = ? AND session = ?", (epoch_id, S3.isoformat())).fetchall():
                assert row["observation_id"] == stable_id("benchmark", epoch_id, S3, row["symbol"])

            # S4: late dividend payment refresh settles 3m cash, 0 phantom dividend for post-ex-date buyer 30d.
            res4 = _run_session_at(owner, src, S4)
            assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] for r in res4.values())
            s3m, s30d = by_name["horizon_3m_size_5k"].ledger.read_snapshots(S4, S4)[0], by_name["horizon_30d_size_5k"].ledger.read_snapshots(S4, S4)[0]
            assert s3m.dividend_cash > Decimal("0") and s3m.dividend_receivable == Decimal("0")
            assert s30d.dividend_cash == Decimal("0") and s30d.dividend_receivable == Decimal("0")
        finally:
            conn.set_trace_callback(None)

        # Runtime SQL trace audit (deleted tables + Bugs #6/#7/#8).
        assert len(traced_sql) > 50
        for stmt in (" ".join(s.split()).lower() for s in traced_sql):
            assert not any(dt in stmt for dt in DELETED_TABLES), stmt
            assert not ("from corporate_actions" in stmt and "action_type = 'split'" in stmt and "lot_action_applications" not in stmt), stmt
            assert not re.fullmatch(r"select action_id from corporate_actions", stmt.strip()), stmt
            assert "update dividend_events" not in stmt, stmt
            assert not re.search(r"select signal_id, reference_session, policy_id from signals where epoch_id = \?", stmt), stmt

        # Bit-for-bit oracle parity: unified 16-cohort DB vs isolated single-cohort DBs.
        for name in ("horizon_30d_size_5k", "horizon_3m_size_5k", "horizon_6m_size_50k", "horizon_1y_size_100k"):
            iso_src = _DeterministicPriceSource()
            with _build_orchestrator(tmp_path / f"iso_{name}", iso_src, schedule, cohort_names={name}) as iso:
                for sess in (S1, S2, S3, S4):
                    assert not _run_session_at(iso, iso_src, sess)[name]["error"]
                assert _cohort_fp(by_name[name].ledger, epoch_id, S4, by_name[name]) == _cohort_fp(iso.cohorts[0].ledger, iso._epoch_id, S4, iso.cohorts[0])


@pytest.mark.parametrize("exc_factory", [lambda: LedgerConflictError("conflict"), lambda: sqlite3.OperationalError("sqlite"), lambda: RuntimeError("bug")], ids=["LedgerConflictError", "sqlite3.OperationalError", "RuntimeError"])
@pytest.mark.parametrize("site", ["validated_execution_reference_bars", "read_signals", "fetch_input_bundle", "validate_execution_input_bundle", "execute_open_and_mark_validate_bundle", "direct_invalidate_guard"])
def test_negative_epoch_safety_matrix(tmp_path: Path, exc_factory: Any, site: str) -> None:
    src = _DeterministicPriceSource()
    with _build_orchestrator(tmp_path / f"neg_{site}", src, _default_schedule(), cohort_names={"horizon_30d_size_5k", "horizon_3m_size_5k"}) as owner:
        assert all(not r["error"] for r in _run_session_at(owner, src, S1).values())
        epoch_id = owner._epoch_id
        injected = exc_factory()
        boom = lambda *_a, **_kw: (_ for _ in ()).throw(injected)

        if site == "direct_invalidate_guard":
            with pytest.raises(type(injected)):
                owner._invalidate_epoch_for_market_data_gap(S2, session_close(S2) + timedelta(minutes=20), {}, injected)
        elif site == "read_signals":
            with patch.object(PortfolioLedger, "read_signals", side_effect=boom), pytest.raises(type(injected)):
                _run_session_at(owner, src, S1)
        elif site == "execute_open_and_mark_validate_bundle":
            orig = SessionExecutor._validate_bundle
            calls = [0]
            def _fail_p0(self, *a, **kw):
                calls[0] += 1
                if calls[0] > len(owner.cohorts):
                    raise injected
                return orig(self, *a, **kw)
            with patch.object(SessionExecutor, "_validate_bundle", _fail_p0), pytest.raises(type(injected)):
                _run_session_at(owner, src, S2)
        else:
            with patch.object(SessionExecutor, site, side_effect=boom), pytest.raises(type(injected)):
                _run_session_at(owner, src, S2)

        epoch = owner.generation_db.load_epoch(epoch_id)
        assert epoch.status == "open" and epoch.boundary_reason != "critical_market_data_gap"


def test_genuine_governed_market_data_error_invalidates_epoch_atomically(tmp_path: Path) -> None:
    src = _DeterministicPriceSource()
    with _build_orchestrator(tmp_path / "gap", src, _default_schedule()) as owner:
        assert all(not r["error"] for r in _run_session_at(owner, src, S1).values())
        with patch.object(SessionExecutor, "fetch_input_bundle", side_effect=GovernedMarketDataError({"COPX": f"missing COPX/{S2}"})):
            res2 = _run_session_at(owner, src, S2)
        assert len(res2) == 16 and all(r["error"] is True for r in res2.values())
        epoch = owner.generation_db.load_epoch(owner._epoch_id)
        assert (epoch.status, epoch.end_session, epoch.boundary_reason) == ("invalid", S2, "critical_market_data_gap")
        assert _count(owner.generation_db.shared_connection, "session_runs", S2, " AND valid = 0") == 16


def test_atomic_cross_cohort_p0_rollback_on_unexpected_error_and_mid_p0_gap(tmp_path: Path) -> None:
    # 1. Mid-P0 RuntimeError on Cohort #5 rolls back Cohorts #1-#4; epoch stays open.
    src1 = _DeterministicPriceSource()
    with _build_orchestrator(tmp_path / "rb_err", src1, _default_schedule()) as owner:
        assert all(not r["error"] for r in _run_session_at(owner, src1, S1).values())
        owner.cohorts[4].executor._after_phase_mutation = lambda phase: (_ for _ in ()).throw(RuntimeError("mid-P0 crash on cohort 5")) if phase == "execute_entries" else None
        with pytest.raises(RuntimeError, match="mid-P0 crash on cohort 5"):
            _run_session_at(owner, src1, S2)
        conn = owner.generation_db.shared_connection
        assert all(_count(conn, tbl, S2) == 0 for tbl in ("session_runs", "account_snapshots", "fills", "marks"))
        assert owner.generation_db.load_epoch(owner._epoch_id).status == "open"

    # 2. Mid-P0 BarValidationError on Cohort #5 rolls back #1-#4, then invalidates all 16 cleanly.
    src2 = _DeterministicPriceSource()
    with _build_orchestrator(tmp_path / "rb_gap", src2, _default_schedule()) as owner:
        assert all(not r["error"] for r in _run_session_at(owner, src2, S1).values())
        orig, target_id, seen = SessionExecutor._validate_bundle, owner.cohorts[4].config.name, [0]
        def _gap_on_5(self, *a, **kw):
            seen[0] += 1
            if seen[0] > 16 and self.ledger.cohort_id == target_id:
                raise BarValidationError("mid-P0 missing bar on cohort 5")
            return orig(self, *a, **kw)
        with patch.object(SessionExecutor, "_validate_bundle", _gap_on_5):
            res2 = _run_session_at(owner, src2, S2)
        assert all(r["error"] is True for r in res2.values())
        conn = owner.generation_db.shared_connection
        assert _count(conn, "session_runs", S2, " AND valid = 1") == 0 and _count(conn, "session_runs", S2, " AND valid = 0") == 16
        assert all(_count(conn, tbl, S2) == 0 for tbl in ("account_snapshots", "fills", "marks"))
        epoch = owner.generation_db.load_epoch(owner._epoch_id)
        assert epoch.status == "invalid" and epoch.boundary_reason == "critical_market_data_gap"
