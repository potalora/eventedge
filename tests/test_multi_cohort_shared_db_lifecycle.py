"""End-to-end multi-cohort unified generation.sqlite3 lifecycle, parity, and safety tests.

Covers:
1. Session 1 -> Session 2 -> Session 3 -> Session 4 16-cohort heterogeneous-fill
   unified-DB vs isolated single-cohort DB bit-for-bit parity (exact gen_007
   repro, Session 3 price move, 2:1 short split borrow accrual + opening_equity
   parity, late dividend payment refresh on post-ex-date buyer, cross-horizon
   MetricsService policy audit, staging crash-resume with bundle=None,
   idempotent replay, and runtime sqlite3.Connection.set_trace_callback SQL
   isolation audit over dynamically introspected non-cohort_id tables).
2. Negative Epoch-Safety Matrix verifying LedgerConflictError,
   sqlite3.OperationalError, and RuntimeError across all narrowed error
   boundaries never invalidate metric_epochs, while genuine
   GovernedMarketDataError atomically invalidates cohorts and metric_epochs in
   one SQLite transaction with zero self-deadlock.
3. Atomic Cross-Cohort P0 Rollback verifying mid-P0 failure on Cohort #5 leaves
   0 of 16 cohorts committed.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
import sqlite3
from typing import Any
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.execution import (
    CorporateAction,
    MarketBar,
    stable_id,
)
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    BarValidationError,
    CandidateBarAttempt,
    CandidateBarResolution,
    GovernedDailyBarAttempt,
    GovernedDailyBarResolution,
)
from tradingagents.strategies.metrics.service import MetricsService
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.orchestration.cohort_orchestrator import (
    CohortOrchestrator,
    build_default_cohorts,
)
from tradingagents.strategies.orchestration.governed_market_data import (
    GovernedMarketDataError,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)


S1 = date(2026, 8, 3)  # Monday
S2 = date(2026, 8, 4)  # Tuesday (exact gen_007 repro)
S3 = date(2026, 8, 5)  # Wednesday (2:1 short split on SHRT, ex-div on SLV, COPX exit, price moves)
S4 = date(2026, 8, 6)  # Thursday (late dividend payment refresh for S3's SLV dividend)

DELETED_TABLES = frozenset(
    {
        "session_shared_seals",
        "session_phases",
        "session_execution_contexts",
        "critical_gap_markers",
    }
)


def _session_history_df(end_session: date, close_price: float, sessions: int = 80) -> pd.DataFrame:
    """Build deterministic valid 60+ session OHLCV history ending on prior session."""
    days = [previous_session(end_session)]
    for _ in range(sessions - 1):
        days.append(previous_session(days[-1]))
    days.reverse()
    rng = np.arange(len(days), dtype=float)
    closes = close_price * (1.0 + 0.008 * np.sin(rng * 0.45))
    index = pd.DatetimeIndex([pd.Timestamp(day) for day in days])
    return pd.DataFrame(
        {
            "Open": closes * 0.998,
            "High": closes * 1.006,
            "Low": closes * 0.994,
            "Close": closes,
            "Volume": np.full(len(days), 2_000_000.0),
        },
        index=index,
    )


class _DeterministicPriceSource:
    """Offline deterministic raw-bar, corporate-action, and paired-benchmark source."""

    def __init__(self) -> None:
        # Per-session raw (open, close) for every ticker + benchmarks.
        self._prices: dict[date, dict[str, tuple[Decimal, Decimal]]] = {
            S1: {
                "COPX": (Decimal("50"), Decimal("50")),
                "SLV": (Decimal("30"), Decimal("30")),
                "SHRT": (Decimal("40"), Decimal("40")),
                "BRKHI": (Decimal("2500"), Decimal("2500")),
                "XLE": (Decimal("80"), Decimal("80")),
                "SPY": (Decimal("500"), Decimal("500")),
                "BIL": (Decimal("91"), Decimal("91")),
            },
            S2: {
                "COPX": (Decimal("50"), Decimal("52")),
                "SLV": (Decimal("30"), Decimal("30")),
                "SHRT": (Decimal("40"), Decimal("40")),
                "BRKHI": (Decimal("2500"), Decimal("2510")),
                "XLE": (Decimal("80"), Decimal("81")),
                "SPY": (Decimal("500"), Decimal("502")),
                "BIL": (Decimal("91"), Decimal("91.01")),
            },
            S3: {
                "COPX": (Decimal("54"), Decimal("55")),
                # Ex-date $1.00 cash dividend on SLV -> opens $29
                "SLV": (Decimal("29"), Decimal("29.50")),
                # 2:1 split on SHRT -> opens $20 (exact economic continuity from $40)
                "SHRT": (Decimal("20"), Decimal("20.50")),
                "BRKHI": (Decimal("2520"), Decimal("2530")),
                "XLE": (Decimal("83"), Decimal("84")),
                "SPY": (Decimal("502"), Decimal("505")),
                "BIL": (Decimal("91.01"), Decimal("91.02")),
            },
            S4: {
                "COPX": (Decimal("55"), Decimal("56")),
                "SLV": (Decimal("29.50"), Decimal("30.00")),
                "SHRT": (Decimal("20.50"), Decimal("21.00")),
                "BRKHI": (Decimal("2530"), Decimal("2540")),
                "XLE": (Decimal("84"), Decimal("85")),
                "SPY": (Decimal("505"), Decimal("507")),
                "BIL": (Decimal("91.02"), Decimal("91.03")),
            },
        }
        self._bench_prev: dict[date, dict[str, Decimal]] = {
            S1: {"SPY": Decimal("499"), "BIL": Decimal("90.99")},
            S2: {"SPY": Decimal("500"), "BIL": Decimal("91")},
            S3: {"SPY": Decimal("502"), "BIL": Decimal("91.01")},
            S4: {"SPY": Decimal("505"), "BIL": Decimal("91.02")},
        }
        self.slv_div_id = stable_id("div", "SLV", S3.isoformat())
        self.shrt_split_id = stable_id("split", "SHRT", S3.isoformat())
        self.current_session: date = S1

    def _bar(self, ticker: str, session: date) -> MarketBar:
        open_p, close_p = self._prices[session][ticker]
        high_p = max(open_p, close_p) + Decimal("0.50")
        low_p = min(open_p, close_p) - Decimal("0.50")
        return MarketBar(
            ticker=ticker,
            session=session,
            open=open_p,
            high=high_p,
            low=low_p,
            close=close_p,
            source="yfinance",
            fetched_at=session_close(session) + timedelta(minutes=10),
            adjusted=False,
        )

    def get_daily_bars(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        *,
        adjusted: bool = False,
    ) -> dict[tuple[str, date], MarketBar]:
        assert not adjusted
        assert start_session == end_session_inclusive
        return {
            (ticker, start_session): self._bar(ticker, start_session)
            for ticker in tickers
        }

    def resolve_governed_daily_bars(
        self, tickers: list[str], session: date, *, processed_at: datetime
    ) -> GovernedDailyBarResolution:
        bars = {ticker: self._bar(ticker, session) for ticker in tickers}
        attempts = {
            ticker: GovernedDailyBarAttempt(
                ticker=ticker,
                session=session,
                source=bar.source,
                fetched_at=bar.fetched_at,
                raw_ohlc={
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                },
                validation_error=None,
            )
            for ticker, bar in bars.items()
        }
        return GovernedDailyBarResolution(
            bars=bars, attempts=attempts, recoveries={}, failure_map={}
        )

    def resolve_candidate_daily_bars(
        self,
        tickers: list[str],
        session: date,
        processed_at: datetime,
        max_age: timedelta = timedelta(hours=24),
    ) -> CandidateBarResolution:
        bars = {(ticker, session): self._bar(ticker, session) for ticker in tickers}
        attempts = tuple(
            CandidateBarAttempt(
                ticker=ticker,
                session=session,
                attempt=1,
                source=bar.source,
                fetched_at=bar.fetched_at,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                validation_error=None,
            )
            for (_, _), bar in sorted(bars.items())
            for ticker in (bar.ticker,)
        )
        return CandidateBarResolution(
            bars=bars,
            attempts=attempts,
            recovered_tickers=frozenset(),
            quarantined_tickers=frozenset(),
        )

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> tuple[CorporateAction, ...]:
        if session != S3:
            return ()
        actions: list[CorporateAction] = []
        fetched = session_close(S3) + timedelta(minutes=10)
        if "SHRT" in tickers:
            actions.append(
                CorporateAction(
                    action_id=self.shrt_split_id,
                    ticker="SHRT",
                    session=S3,
                    action_type="split",
                    ratio=Decimal("2"),
                    cash_per_share=None,
                    source="yfinance",
                    fetched_at=fetched,
                    verified=True,
                )
            )
        if "SLV" in tickers:
            actions.append(
                CorporateAction(
                    action_id=self.slv_div_id,
                    ticker="SLV",
                    session=S3,
                    action_type="cash_dividend",
                    ratio=None,
                    cash_per_share=Decimal("1.00"),
                    source="yfinance",
                    fetched_at=fetched,
                    verified=True,
                    payment_date=None,
                )
            )
        return tuple(actions)

    def enrich_dividend_payment_terms(
        self, pending: tuple[CorporateAction, ...]
    ) -> tuple[CorporateAction, ...]:
        if self.current_session < S4:
            return ()
        enriched: list[CorporateAction] = []
        for action in pending:
            if action.action_id == self.slv_div_id:
                enriched.append(
                    CorporateAction(
                        action_id=action.action_id,
                        ticker=action.ticker,
                        session=action.session,
                        action_type=action.action_type,
                        ratio=None,
                        cash_per_share=action.cash_per_share,
                        source=action.source,
                        fetched_at=action.fetched_at,
                        verified=True,
                        payment_date=S4,
                        payment_source="alpaca_corporate_actions",
                        payment_reference="pay-slv-s4",
                        payment_observed_at=session_open(S4) - timedelta(hours=2),
                    )
                )
        return tuple(enriched)

    def get_total_return_closes(
        self, symbols: list[str], start_session: date, end_session_inclusive: date
    ) -> dict[tuple[str, date], AdjustedClose]:
        fetched = session_close(end_session_inclusive) + timedelta(minutes=10)
        out: dict[tuple[str, date], AdjustedClose] = {}
        for symbol in symbols:
            prev_close = self._bench_prev[end_session_inclusive][symbol]
            curr_close = self._prices[end_session_inclusive][symbol][1]
            out[(symbol, start_session)] = AdjustedClose(
                symbol=symbol,
                session=start_session,
                close=prev_close,
                source="yfinance",
                fetched_at=fetched,
            )
            out[(symbol, end_session_inclusive)] = AdjustedClose(
                symbol=symbol,
                session=end_session_inclusive,
                close=curr_close,
                source="yfinance",
                fetched_at=fetched,
                previous_session=start_session,
                previous_close=prev_close,
            )
        return out


class _HeterogeneousStrategy:
    """Single deterministic offline strategy emitting horizon-disjoint signals."""

    name = "fake_strat"
    track = "paper_trade"
    data_sources = ["yfinance"]

    def __init__(self, schedule: dict[tuple[date, str], list[Candidate]]) -> None:
        self._schedule = schedule

    def get_param_space(self, horizon: str = "30d") -> dict[str, Any]:
        return {"hold_days": (1, 30)}

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        return {"horizon": horizon, "hold_days": 30}

    def screen(
        self, data: dict, trading_date: str, params: dict
    ) -> list[Candidate]:
        session = date.fromisoformat(str(trading_date))
        horizon = str(params.get("horizon", "30d"))
        return copy.deepcopy(self._schedule.get((session, horizon), []))

    def check_exit(
        self,
        ticker: str,
        entry_price: float,
        current_price: float,
        holding_days: int,
        params: dict,
        data: dict,
        direction: str = "long",
    ) -> tuple[bool, str]:
        # Exit COPX on S2 in 3m cohorts (so it fills on S3 open)
        if params.get("horizon") == "3m" and ticker == "COPX":
            return True, "thesis_complete"
        return False, ""

    def build_propose_prompt(self, context: dict) -> str:
        return "test"


def _make_signal(
    ticker: str,
    direction: str,
    session: date,
    *,
    event_suffix: str,
    score: float = 8.5,
) -> Candidate:
    obs_ts = (session_close(session) - timedelta(hours=1)).isoformat()
    return Candidate(
        ticker=ticker,
        date=session.isoformat(),
        direction=direction,
        score=score,
        metadata={
            "source": "test",
            "event_key": f"evt:{ticker}:{direction}:{session.isoformat()}:{event_suffix}",
            "observed_at": obs_ts,
            "published_at": obs_ts,
            "commodity": ticker,
            "report_date": session.isoformat(),
            "borrow_cost": "0.01",
        },
    )


def _default_schedule() -> dict[tuple[date, str], list[dict[str, Any]]]:
    return {
        # Session 1 (T0): 30d gets 0 signals; 3m stages COPX + SLV;
        # 6m stages COPX + SHRT (50k/100k) + BRKHI (0 shares in 5k, >0 in 100k);
        # 1y stages XLE + SHRT (50k/100k).
        (S1, "30d"): [],
        (S1, "3m"): [
            _make_signal("COPX", "long", S1, event_suffix="s1"),
            _make_signal("SLV", "long", S1, event_suffix="s1"),
        ],
        (S1, "6m"): [
            _make_signal("COPX", "long", S1, event_suffix="s1"),
            _make_signal("SHRT", "short", S1, event_suffix="s1"),
            _make_signal("BRKHI", "long", S1, event_suffix="s1"),
        ],
        (S1, "1y"): [
            _make_signal("XLE", "long", S1, event_suffix="s1"),
            _make_signal("SHRT", "short", S1, event_suffix="s1"),
        ],
        # Session 2 (T1): 30d stages SLV (fills on S3 open, AFTER ex-div apply);
        # 3m exits COPX (handled by check_exits).
        (S2, "30d"): [_make_signal("SLV", "long", S2, event_suffix="s2")],
        (S2, "3m"): [],
        (S2, "6m"): [],
        (S2, "1y"): [],
        # Session 3 & 4: no new entries required; focus on split, ex-div, exit fill, late pay.
        (S3, "30d"): [],
        (S3, "3m"): [],
        (S3, "6m"): [],
        (S3, "1y"): [],
        (S4, "30d"): [],
        (S4, "3m"): [],
        (S4, "6m"): [],
        (S4, "1y"): [],
    }


def _base_config(state_dir: Path) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    ar = cfg["autoresearch"]
    ar["state_dir"] = str(state_dir)
    ar["enabled_strategies"] = ["fake_strat"]
    ar["disabled_strategies"] = {}
    ar["paper_ledger"] = {
        **ar.get("paper_ledger", {}),
        "policy_id": "gen008-reset-policy",
        "pricing_version": None,
        "benchmark_symbols": ["SPY", "BIL"],
        "bar_max_age_hours": 24,
    }
    ar["portfolio_policy"] = {
        "version": "portfolio_policy_v1",
        "volatility_lookback_sessions": 60,
        "annualized_volatility_floor": 0.15,
        "max_open_chase_pct": 0.05,
    }
    ar["short_selling"] = {
        "borrow_cost_reject_above": "0.05",
    }
    ar["paper_trade"] = {
        **ar.get("paper_trade", {}),
        "portfolio_committee_enabled": False,
    }
    return cfg


def _build_orchestrator(
    state_dir: Path,
    price_source: _DeterministicPriceSource,
    schedule: dict[tuple[date, str], list[dict[str, Any]]],
    *,
    cohort_names: set[str] | None = None,
) -> CohortOrchestrator:
    cfg = _base_config(state_dir)
    cohorts = build_default_cohorts(cfg)
    if cohort_names is not None:
        cohorts = [c for c in cohorts if c.name in cohort_names]
    for c in cohorts:
        c.use_llm = False
    strategy = _HeterogeneousStrategy(schedule)
    with patch(
        "tradingagents.strategies.modules.get_paper_trade_strategies",
        return_value=[strategy],
    ):
        owner = CohortOrchestrator(
            cohorts,
            cfg,
            generation_id="gen_008",
            generation_commit="abc123def456",
            price_source=price_source,
        )

    def _fake_fetch_all_data(start: str, end: str, **kwargs: Any) -> dict[str, Any]:
        session = date.fromisoformat(end)
        prices = {
            ticker: _session_history_df(session, float(price_source._prices[session][ticker][1]))
            for ticker in price_source._prices[session]
        }
        return {
            "yfinance": {"prices": prices},
            "regime": {"label": "normal", "vix": 16.0},
            "_source_coverage": {
                "sources": {"yfinance": {"status": "ok"}},
                "unresolved": [],
            },
        }

    owner._enrichment_source = None
    owner._fetch_enrichment = lambda *_args, **_kwargs: ({}, {})
    for cohort in owner.cohorts:
        cohort["engine"]._fetch_all_data = _fake_fetch_all_data
        cohort["engine"]._fetch_missing_prices = lambda tickers, s, e: None

    return owner


def _run_session_at(
    owner: CohortOrchestrator,
    price_source: _DeterministicPriceSource,
    session: date,
) -> dict[str, Any]:
    price_source.current_session = session
    fixed_now = session_close(session) + timedelta(minutes=20)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    with (
        patch(
            "tradingagents.strategies.orchestration.cohort_orchestrator.datetime",
            _FixedDateTime,
        ),
        patch(
            "tradingagents.strategies.orchestration.daily_pipeline.datetime",
            _FixedDateTime,
        ),
        patch(
            "tradingagents.strategies.orchestration.session_executor._utc_now",
            return_value=fixed_now,
        ),
        patch(
            "tradingagents.strategies.orchestration.governed_market_data._utc_now",
            return_value=fixed_now,
        ),
    ):
        return owner.run_daily(session.isoformat())


def _introspect_shared_tables(conn: sqlite3.Connection) -> frozenset[str]:
    """Dynamically return every table in generation.sqlite3 lacking a cohort_id column."""
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    shared: set[str] = set()
    for table in tables:
        cols = {
            str(col[1])
            for col in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if "cohort_id" not in cols:
            shared.add(table)
    return frozenset(shared)


def _cohort_state_fingerprint(
    ledger: PortfolioLedger,
    metric_store: MetricStore,
    epoch_id: str,
    final_session: date,
    engine: Any,
) -> dict[str, Any]:
    """Collect exact financial, ledger, and policy-audit state for parity comparison."""
    conn = ledger.connection
    cid = ledger.cohort_id
    lots = [
        (
            r["ticker"],
            r["direction"],
            r["opened_session"],
            r["entry_price"],
            r["original_qty"],
            r["open_qty"],
            r["margin_reserved"],
        )
        for r in conn.execute(
            """SELECT ticker, direction, opened_session, entry_price,
                      original_qty, open_qty, margin_reserved
               FROM lots WHERE cohort_id = ?
               ORDER BY opened_session, ticker, direction, entry_price""",
            (cid,),
        ).fetchall()
    ]
    borrows = [
        (r["session"], r["amount"], r["annual_rate"], r["flagged"])
        for r in conn.execute(
            """SELECT session, amount, annual_rate, flagged
               FROM borrow_accruals WHERE cohort_id = ?
               ORDER BY session, accrual_id""",
            (cid,),
        ).fetchall()
    ]
    receivables = [
        (
            r["session"],
            r["direction"],
            r["amount"],
            r["payment_date"],
            r["settled_session"],
        )
        for r in conn.execute(
            """SELECT session, direction, amount, payment_date, settled_session
               FROM dividend_receivables WHERE cohort_id = ?
               ORDER BY session, receivable_id""",
            (cid,),
        ).fetchall()
    ]
    fills = [
        (
            f.session,
            f.side,
            f.reference_price,
            f.fill_price,
            f.quantity,
            f.slippage,
            f.commission,
            f.other_fees,
        )
        for f in ledger.read_fills()
    ]
    snapshots = [
        (
            s.session,
            s.cash,
            s.long_market_value,
            s.short_liability,
            s.margin_used,
            s.buying_power,
            s.realized_pnl,
            s.unrealized_pnl,
            s.borrow_cost,
            s.financing_cost,
            s.dividend_cash,
            s.dividend_receivable,
            s.net_equity,
            s.high_water_mark,
            s.valid,
        )
        for s in ledger.read_snapshots()
    ]
    service = MetricsService(
        ledger.path.parent,
        {cid: ledger},
        read_only=False,
        store=metric_store,
    )
    policy_audit = service._policy_audit_for_cohort(cid, epoch_id)
    # Remove volatile epoch_id string when comparing across separate DB epochs.
    normalized_audit = {k: v for k, v in policy_audit.items() if k != "metric_epoch_id"}
    return {
        "account_state": ledger.account_state(max_mark_session=final_session),
        "fills": fills,
        "lots": lots,
        "borrows": borrows,
        "receivables": receivables,
        "snapshots": snapshots,
        "pending_late_signals": engine.pending_late_signals(final_session, epoch_id),
        "policy_audit": normalized_audit,
    }


def test_16_cohort_three_session_heterogeneous_unified_vs_isolated_parity(
    tmp_path: Path,
) -> None:
    """Full 16-cohort S1->S2->S3->S4 unified DB vs isolated DB bit-for-bit parity + SQL trace audit."""
    schedule = _default_schedule()
    unified_source = _DeterministicPriceSource()
    unified_dir = tmp_path / "unified"
    owner = _build_orchestrator(unified_dir, unified_source, schedule)
    try:
        conn = owner.generation_db.shared_connection
        assert conn is not None
        # Confirm every cohort shares the exact same SQLite connection (zero self-deadlock).
        assert all(c["ledger"].connection is conn for c in owner.cohorts)

        # Dynamically introspect non-cohort_id tables and verify deleted tables are absent.
        shared_tables = _introspect_shared_tables(conn)
        assert not (DELETED_TABLES & shared_tables)
        all_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert not (DELETED_TABLES & all_tables)
        assert {"marks", "signals", "corporate_actions", "dividend_events", "benchmark_observations"} <= shared_tables

        # Attach runtime sqlite3.Connection.set_trace_callback SQL isolation audit.
        traced_sql: list[str] = []
        conn.set_trace_callback(traced_sql.append)
        try:
            # --- Session 1 (T0): 30d has 0 signals; 3m/6m/1y stage disjoint tickers ---
            res1 = _run_session_at(owner, unified_source, S1)
            assert len(res1) == 16
            for name, r in res1.items():
                assert not r["error"], f"{name} failed on S1: {r}"
                assert r["execution_valid"] is True
                assert r["staging_valid"] is True
            epoch_id = owner._epoch_id
            assert epoch_id is not None
            assert owner._metric_store.load_epoch(epoch_id).status == "open"
            # Verify Session 1 (0 open lots!) persisted governed benchmark bars in marks
            # so staging crash-resume with bundle=None still resolves execution reference bars.
            s1_ref_bars = owner.cohorts[0]["executor"].validated_execution_reference_bars(
                S1, epoch_id, bundle=None
            )
            assert {"SPY", "BIL"} <= set(s1_ref_bars)

            # --- Session 2 (T1 — exact gen_007 repro) ---
            # Early cohorts (horizon_30d_*) fill nothing; 3m/6m/1y fill disjoint tickers.
            res2 = _run_session_at(owner, unified_source, S2)
            assert len(res2) == 16
            for name, r in res2.items():
                assert not r["error"], f"{name} failed on S2: {r}"
                assert r["execution_valid"] is True
                assert r["staging_valid"] is True
            assert owner._metric_store.load_epoch(epoch_id).status == "open"

            # Verify 6m_5k sized BRKHI ($2,500) to 0 shares while 6m_100k filled BRKHI.
            by_name = {c["config"].name: c for c in owner.cohorts}
            tickers_6m_5k = {p["ticker"] for p in by_name["horizon_6m_size_5k"]["ledger"].open_positions()}
            tickers_6m_100k = {p["ticker"] for p in by_name["horizon_6m_size_100k"]["ledger"].open_positions()}
            assert "BRKHI" not in tickers_6m_5k
            assert "BRKHI" in tickers_6m_100k
            assert by_name["horizon_30d_size_5k"]["ledger"].open_positions() == []

            # Idempotent replay on Session 2 must succeed cleanly with zero conflicts.
            replay2 = _run_session_at(owner, unified_source, S2)
            assert all(
                not r["error"] and r.get("replayed") is True and r["execution_valid"]
                for r in replay2.values()
            )

            # --- Session 3 (T2): 2:1 short split on SHRT + SLV ex-div + COPX exit + price moves ---
            res3 = _run_session_at(owner, unified_source, S3)
            for name, r in res3.items():
                assert not r["error"], f"{name} failed on S3: {r}"
                assert r["execution_valid"] is True
                assert r["staging_valid"] is True
            # Verify exited ticker COPX is STILL present in marks for crash-resume (bundle=None).
            s3_ref_bars = by_name["horizon_3m_size_5k"]["executor"].validated_execution_reference_bars(
                S3, epoch_id, bundle=None
            )
            assert "COPX" in s3_ref_bars
            # Verify 30d opened SLV on S3 with 0 dividend receivables (ex-div ran before entry).
            assert by_name["horizon_30d_size_5k"]["ledger"].dividend_receivable() == Decimal("0")
            # Verify 3m (held SLV since S2) accrued SLV dividend receivable.
            assert by_name["horizon_3m_size_5k"]["ledger"].dividend_receivable() > Decimal("0")
            # Verify writer-order-independent benchmark_observations PK.
            bench_rows = conn.execute(
                "SELECT observation_id, symbol FROM benchmark_observations WHERE epoch_id = ? AND session = ?",
                (epoch_id, S3.isoformat()),
            ).fetchall()
            for row in bench_rows:
                assert row["observation_id"] == stable_id(
                    "benchmark", epoch_id, S3, row["symbol"]
                )

            # --- Session 4 (T3): late dividend payment refresh for S3's SLV dividend ---
            res4 = _run_session_at(owner, unified_source, S4)
            for name, r in res4.items():
                assert not r["error"], f"{name} failed on S4: {r}"
                assert r["execution_valid"] is True
                assert r["staging_valid"] is True
            # 3m settled SLV dividend into cash; 30d (post-ex-date buyer) got ZERO phantom dividend!
            snap_3m_s4 = by_name["horizon_3m_size_5k"]["ledger"].read_snapshots(S4, S4)[0]
            snap_30d_s4 = by_name["horizon_30d_size_5k"]["ledger"].read_snapshots(S4, S4)[0]
            assert snap_3m_s4.dividend_cash > Decimal("0")
            assert snap_3m_s4.dividend_receivable == Decimal("0")
            assert snap_30d_s4.dividend_cash == Decimal("0")
            assert snap_30d_s4.dividend_receivable == Decimal("0")

            # --- Cross-Horizon MetricsService Policy Audit (Bug #8) ---
            ro_ledgers = {
                c["config"].name: PortfolioLedger.open_existing(
                    unified_dir / GENERATION_DB_FILENAME,
                    cohort_id=c["config"].name,
                )
                for c in owner.cohorts
            }
            try:
                service = MetricsService(unified_dir, ro_ledgers, read_only=True)
                for cid in sorted(ro_ledgers):
                    audit = service._policy_audit_for_cohort(cid, epoch_id)
                    assert audit["available"] is True, f"{cid} policy audit failed: {audit}"
                    assert audit["status"] == "available"
            finally:
                for ro in ro_ledgers.values():
                    ro.close()
        finally:
            conn.set_trace_callback(None)

        # --- Runtime SQL Trace Audit over Dynamically Introspected Shared Tables ---
        assert len(traced_sql) > 50
        normalized_sql = [" ".join(stmt.split()) for stmt in traced_sql]
        for stmt in normalized_sql:
            low = stmt.lower()
            for dead_table in DELETED_TABLES:
                assert dead_table not in low, f"Deleted table {dead_table} referenced in SQL: {stmt}"
            # Bug #6 guard: never query corporate_actions splits without lot_action_applications.
            assert not (
                "from corporate_actions" in low
                and "action_type = 'split'" in low
                and "lot_action_applications" not in low
            ), f"Unscoped split borrow query detected: {stmt}"
            # Bug #7 guard: never read unscoped corporate_actions action_ids without dividend_receivables
            # and never mutate shared dividend_events.payment_date in place.
            assert not re.fullmatch(
                r"select action_id from corporate_actions", low.strip()
            ), f"Unscoped payment_ids query detected: {stmt}"
            assert "update dividend_events" not in low, (
                f"In-place shared dividend_events mutation detected: {stmt}"
            )
            # Bug #8 guard: never scan signals by epoch_id alone inside policy audit.
            assert not re.search(
                r"select signal_id, reference_session, policy_id from signals where epoch_id = \?",
                low,
            ), f"Unscoped cross-horizon signals policy audit query detected: {stmt}"

        # --- Bit-for-Bit Oracle Parity: Unified 16-Cohort DB vs Isolated Single-Cohort DB ---
        oracle_cohorts = (
            "horizon_30d_size_5k",
            "horizon_3m_size_5k",
            "horizon_6m_size_50k",
            "horizon_1y_size_100k",
        )
        for cohort_name in oracle_cohorts:
            iso_source = _DeterministicPriceSource()
            iso_dir = tmp_path / f"isolated_{cohort_name}"
            iso_owner = _build_orchestrator(
                iso_dir, iso_source, schedule, cohort_names={cohort_name}
            )
            try:
                for sess in (S1, S2, S3, S4):
                    iso_res = _run_session_at(iso_owner, iso_source, sess)
                    assert not iso_res[cohort_name]["error"], (
                        f"isolated {cohort_name} failed on {sess}: {iso_res[cohort_name]}"
                    )
                unified_cohort = by_name[cohort_name]
                iso_cohort = iso_owner.cohorts[0]
                unified_fp = _cohort_state_fingerprint(
                    unified_cohort["ledger"],
                    owner._metric_store,
                    epoch_id,
                    S4,
                    unified_cohort["engine"],
                )
                iso_fp = _cohort_state_fingerprint(
                    iso_cohort["ledger"],
                    iso_owner._metric_store,
                    iso_owner._epoch_id,
                    S4,
                    iso_cohort["engine"],
                )
                assert unified_fp == iso_fp, (
                    f"Unified vs isolated mismatch for {cohort_name}:\n"
                    f"unified={unified_fp}\nisolated={iso_fp}"
                )
            finally:
                iso_owner.close()
    finally:
        owner.close()


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: LedgerConflictError("injected ledger conflict"),
        lambda: sqlite3.OperationalError("injected sqlite fault"),
        lambda: RuntimeError("injected runtime bug"),
    ],
    ids=["LedgerConflictError", "sqlite3.OperationalError", "RuntimeError"],
)
@pytest.mark.parametrize(
    "site",
    [
        "validated_execution_reference_bars",
        "read_policy_staging_signals",
        "record_due_outcomes",
        "fetch_input_bundle",
        "validate_execution_input_bundle",
        "execute_open_and_mark_validate_bundle",
        "direct_invalidate_guard",
    ],
)
def test_negative_epoch_safety_matrix(
    tmp_path: Path,
    exc_factory: Any,
    site: str,
) -> None:
    """Internal/ledger/SQLite/runtime errors at narrowed sites NEVER invalidate metric_epochs."""
    schedule = _default_schedule()
    price_source = _DeterministicPriceSource()
    owner = _build_orchestrator(
        tmp_path / f"neg_{site}",
        price_source,
        schedule,
        cohort_names={"horizon_30d_size_5k", "horizon_3m_size_5k"},
    )
    try:
        # Complete S1 cleanly so an open epoch exists (and for replay/S2 tests).
        res1 = _run_session_at(owner, price_source, S1)
        assert all(not r["error"] for r in res1.values())
        epoch_id = owner._epoch_id
        assert epoch_id is not None
        assert owner._metric_store.load_epoch(epoch_id).status == "open"

        injected = exc_factory()
        expected_type = type(injected)

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise injected

        if site == "direct_invalidate_guard":
            with pytest.raises(expected_type):
                owner._invalidate_epoch_for_market_data_gap(
                    S2,
                    session_close(S2) + timedelta(minutes=20),
                    {},
                    injected,
                )
        elif site == "read_policy_staging_signals":
            # Replay S1 where both cohorts completed P0 + staging.
            with patch.object(
                PortfolioLedger, "read_policy_staging_signals", side_effect=_boom
            ):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S1)
        elif site == "validated_execution_reference_bars":
            # Exact gen_007 amplifier site on S2.
            with patch.object(
                SessionExecutor, "validated_execution_reference_bars", side_effect=_boom
            ):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S2)
        elif site == "record_due_outcomes":
            # Force due_outcome_signals non-empty and inject fault in record_due_outcomes.
            with (
                patch.object(
                    SessionExecutor, "due_outcome_signals", return_value=((object(), 5),)
                ),
                patch.object(SessionExecutor, "record_due_outcomes", side_effect=_boom),
            ):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S2)
        elif site == "fetch_input_bundle":
            with patch.object(SessionExecutor, "fetch_input_bundle", side_effect=_boom):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S2)
        elif site == "validate_execution_input_bundle":
            with patch.object(
                SessionExecutor, "validate_execution_input_bundle", side_effect=_boom
            ):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S2)
        elif site == "execute_open_and_mark_validate_bundle":
            # Pass preflight cleanly, then inject fault inside _validate_bundle during P0.
            original_validate = SessionExecutor._validate_bundle
            calls = {"n": 0}

            def _fail_on_p0(self: SessionExecutor, *args: Any, **kwargs: Any) -> Any:
                calls["n"] += 1
                if calls["n"] > len(owner.cohorts):
                    raise injected
                return original_validate(self, *args, **kwargs)

            with patch.object(SessionExecutor, "_validate_bundle", _fail_on_p0):
                with pytest.raises(expected_type):
                    _run_session_at(owner, price_source, S2)
        else:
            raise AssertionError(f"unknown site {site}")

        # Mechanical invariant: metric_epochs MUST remain open!
        epoch = owner._metric_store.load_epoch(epoch_id)
        assert epoch.status == "open", (
            f"Site {site} with {expected_type.__name__} wrongly invalidated epoch: {epoch}"
        )
        assert epoch.boundary_reason != "critical_market_data_gap"
    finally:
        owner.close()


def test_genuine_governed_market_data_error_invalidates_epoch_atomically(
    tmp_path: Path,
) -> None:
    """Genuine GovernedMarketDataError invalidates all uncommitted cohorts + epoch in 1 TX."""
    schedule = _default_schedule()
    price_source = _DeterministicPriceSource()
    owner = _build_orchestrator(tmp_path / "genuine_gap", price_source, schedule)
    try:
        res1 = _run_session_at(owner, price_source, S1)
        assert all(not r["error"] for r in res1.values())
        epoch_id = owner._epoch_id
        assert epoch_id is not None

        gap_error = GovernedMarketDataError({"COPX": f"missing COPX/{S2.isoformat()}"})
        with patch.object(
            SessionExecutor, "fetch_input_bundle", side_effect=gap_error
        ):
            res2 = _run_session_at(owner, price_source, S2)

        assert len(res2) == 16
        assert all(r["error"] is True for r in res2.values())
        epoch = owner._metric_store.load_epoch(epoch_id)
        assert epoch.status == "invalid"
        assert epoch.end_session == S2
        assert epoch.boundary_reason == "critical_market_data_gap"
        # All 16 cohorts have valid=0 in session_runs for S2 (no deadlock, no partial valid=1).
        conn = owner.generation_db.shared_connection
        assert conn is not None
        rows = conn.execute(
            "SELECT cohort_id, valid FROM session_runs WHERE session = ?",
            (S2.isoformat(),),
        ).fetchall()
        assert len(rows) == 16
        assert all(int(r["valid"]) == 0 for r in rows)
    finally:
        owner.close()


def test_atomic_cross_cohort_p0_rollback_on_unexpected_error(tmp_path: Path) -> None:
    """Mid-P0 RuntimeError on Cohort #5 rolls back Cohorts #1-#4 leaving 0 cohorts committed."""
    schedule = _default_schedule()
    price_source = _DeterministicPriceSource()
    owner = _build_orchestrator(tmp_path / "atomic_rollback_err", price_source, schedule)
    try:
        res1 = _run_session_at(owner, price_source, S1)
        assert all(not r["error"] for r in res1.values())
        epoch_id = owner._epoch_id
        assert epoch_id is not None

        # Inject a crash inside Cohort #5's snapshot_account step (after Cohorts #1-#4
        # already executed all their P0 writes inside the shared cross-cohort transaction).
        target = owner.cohorts[4]
        target["executor"]._after_phase_mutation = lambda phase: (
            (_ for _ in ()).throw(RuntimeError("mid-P0 crash on cohort 5"))
            if phase == "execute_entries"
            else None
        )

        with pytest.raises(RuntimeError, match="mid-P0 crash on cohort 5"):
            _run_session_at(owner, price_source, S2)

        conn = owner.generation_db.shared_connection
        assert conn is not None
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM session_runs WHERE session = ?", (S2.isoformat(),)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM account_snapshots WHERE session = ?",
                (S2.isoformat(),),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM fills WHERE session = ?", (S2.isoformat(),)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM marks WHERE session = ?", (S2.isoformat(),)
            ).fetchone()[0]
            == 0
        )
        # Epoch stays open because this was an internal runtime error, not a market-data gap.
        assert owner._metric_store.load_epoch(epoch_id).status == "open"
    finally:
        owner.close()


def test_atomic_cross_cohort_p0_rollback_on_mid_p0_market_gap(tmp_path: Path) -> None:
    """Mid-P0 typed market-data gap on Cohort #5 rolls back Cohorts #1-#4 then invalidates all 16."""
    schedule = _default_schedule()
    price_source = _DeterministicPriceSource()
    owner = _build_orchestrator(tmp_path / "atomic_rollback_gap", price_source, schedule)
    try:
        res1 = _run_session_at(owner, price_source, S1)
        assert all(not r["error"] for r in res1.values())
        epoch_id = owner._epoch_id
        assert epoch_id is not None

        original_validate = SessionExecutor._validate_bundle
        target_cohort_id = owner.cohorts[4]["config"].name
        p0_seen = {"count": 0}

        def _gap_on_cohort_5(self: SessionExecutor, *args: Any, **kwargs: Any) -> Any:
            # First 16 calls are validate_execution_input_bundle; call 21 is Cohort #5 inside P0 TX.
            p0_seen["count"] += 1
            if p0_seen["count"] > 16 and self.ledger.cohort_id == target_cohort_id:
                raise BarValidationError("mid-P0 missing bar on cohort 5")
            return original_validate(self, *args, **kwargs)

        with patch.object(SessionExecutor, "_validate_bundle", _gap_on_cohort_5):
            res2 = _run_session_at(owner, price_source, S2)

        assert all(r["error"] is True for r in res2.values())
        conn = owner.generation_db.shared_connection
        assert conn is not None
        # Zero split-brain commits: 0 valid=1 session_runs, 0 snapshots, 0 fills, 0 marks for S2.
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM session_runs WHERE session = ? AND valid = 1",
                (S2.isoformat(),),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM session_runs WHERE session = ? AND valid = 0",
                (S2.isoformat(),),
            ).fetchone()[0]
            == 16
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM account_snapshots WHERE session = ?",
                (S2.isoformat(),),
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM fills WHERE session = ?", (S2.isoformat(),)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM marks WHERE session = ?", (S2.isoformat(),)
            ).fetchone()[0]
            == 0
        )
        epoch = owner._metric_store.load_epoch(epoch_id)
        assert epoch.status == "invalid"
        assert epoch.boundary_reason == "critical_market_data_gap"
    finally:
        owner.close()
