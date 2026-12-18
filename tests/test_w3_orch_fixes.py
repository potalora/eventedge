"""Wave 3 regression tests for orchestration, trading, CLI, and transport fixes."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from tradingagents import cli
from tradingagents.strategies.data_sources import http_client, llm_utils
from tradingagents.strategies.config import CohortConfig, GenerationConfig, SIZE_PROFILES

DEFAULT_GENERATION_CONFIG = GenerationConfig()
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import current_provider_deadline
from tradingagents.strategies.execution import (
    AccountState,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.data_sources.llm_utils import GeminiClient, GeminiTransportError, call_analysis_model
from tradingagents.strategies.metrics.models import CandidateInputIssue, StrategyHealthRecord
from tradingagents.strategies import trading_calendar
from tradingagents.strategies.orchestration import (
    daily_pipeline,
    data_acquisition,
)
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _enrichment_failures,
)
from tradingagents.strategies.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    read_generation_session_status,
    render_operational_report,
)
from tradingagents.strategies.orchestration.session_executor import (
    SessionExecutor,
    SessionInputAcquisitionError,
)
from tradingagents.strategies.trading_calendar import (
    next_session,
    session_close,
    session_open,
)
from tradingagents.strategies.runtime_deadline import (
    ModelDeadlineExceeded,
    model_budget,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading import portfolio_policy as pp_mod
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)
from tradingagents.strategies.trading.portfolio_policy import (
    PolicyPosition,
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
    build_portfolio_risk_context,
)

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
FRIDAY = date(2026, 7, 31)
MONDAY = date(2026, 8, 3)


def _insert(conn: sqlite3.Connection, table: str, **values) -> None:
    for col in conn.execute(f"PRAGMA table_info({table})"):
        if col[3] and col[4] is None and col[1] not in values:
            values[col[1]] = 0 if "INT" in col[2] else "0"
    cols = ",".join(values)
    placeholders = ",".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({placeholders})", tuple(values.values()))


def _seed_v3_db(
    tmp_path: Path,
    *,
    gen_id: str = "gen_001",
    session: str = "2026-10-14",
    epoch_id: str = "epoch_open",
    epoch_status: str = "open",
    staged_count: int = 16,
    health_horizons: tuple[str, ...] = ("30d", "3m", "6m", "1y"),
    health_strategies: tuple[str, ...] | None = None,
) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    state = repo / "data" / "generations" / gen_id
    state.mkdir(parents=True)
    manifest = {
        "generations": [
            {
                "gen_id": gen_id,
                "git_commit": "a" * 40,
                "git_branch": "main",
                "worktree_path": "",
                "state_dir": str(state),
                "created_at": f"{session}T00:00:00+00:00",
                "status": "active",
                "description": "w3 test",
                "run_history": [],
            }
        ]
    }
    (state.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    strategies = health_strategies if health_strategies is not None else tuple(sorted(ACTIVE_STRATEGY_NAMES))
    with sqlite3.connect(db_path) as conn:
        _insert(
            conn,
            "metric_epochs",
            epoch_id=epoch_id,
            generation_id=gen_id,
            schema_version=2,
            status=epoch_status,
            start_session=session,
            payload_json=json.dumps({"epoch_id": epoch_id, "status": epoch_status}),
        )
        for idx, cid in enumerate(CANONICAL_COHORTS):
            _insert(
                conn,
                "session_runs",
                session_run_id=f"sr:{cid}",
                cohort_id=cid,
                session=session,
                valid=1,
                invalid_reason="",
                started_at=f"{session}T21:00:00+00:00",
                completed_at=f"{session}T21:05:00+00:00",
            )
            _insert(
                conn,
                "account_snapshots",
                snapshot_id=f"snap:{cid}",
                cohort_id=cid,
                epoch_id=epoch_id,
                session=session,
                valid=1,
                invalid_reason="",
                net_equity="10000",
                cash="10000",
                realized_pnl="0",
                unrealized_pnl="0",
            )
            if idx < staged_count:
                horizon = cid.split("_")[1]
                _insert(
                    conn,
                    "staging_runs",
                    staging_run_id=f"st:{cid}",
                    cohort_id=cid,
                    session=session,
                    epoch_id=epoch_id,
                    policy_id=f"foundation-{horizon}",
                    completed_at=f"{session}T21:10:00+00:00",
                )
        for horizon in health_horizons:
            policy_id = f"foundation-{horizon}"
            for strategy in strategies:
                payload = {
                    "policy_id": policy_id,
                    "strategy": strategy,
                    "status": "legitimate_no_event",
                    "evidence": {},
                }
                _insert(
                    conn,
                    "strategy_health",
                    health_id=f"h:{policy_id}:{strategy}",
                    epoch_id=epoch_id,
                    session=session,
                    strategy=strategy,
                    status="legitimate_no_event",
                    payload_json=json.dumps(payload),
                )
    return repo, state


# ---------------------------------------------------------------------------
# 1. [BUG-CRITICAL] cli.py: "incomplete" outcome must fail closed with exit 1
# ---------------------------------------------------------------------------


def test_cli_run_fails_closed_exit_1_on_incomplete_outcome(tmp_path: Path, monkeypatch, capsys) -> None:
    import subprocess
    import os

    repo = tmp_path / "repo"
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "incomplete test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    session = "2026-10-14"

    class PartialStageRunner:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def run_daily(self, trading_date: str):
            # 16/16 valid P0 session_runs + snapshots, but only 12/16 staging_runs -> outcome == "incomplete".
            db = GenerationDB(state_dir / GENERATION_DB_FILENAME)
            with db.transaction(immediate=True) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO metric_epochs
                       (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json)
                       VALUES ('ep1', 'gen_001', 2, 'open', ?, NULL, '{}')""",
                    (trading_date,),
                )
                for idx, cid in enumerate(CANONICAL_COHORTS):
                    conn.execute(
                        """INSERT OR REPLACE INTO session_runs
                           (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at)
                           VALUES (?, ?, ?, 1, '', ?, ?)""",
                        (f"sr:{cid}", cid, trading_date, trading_date, trading_date),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO account_snapshots
                           (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash,
                            long_market_value, short_liability, gross_exposure, net_exposure,
                            margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                            slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost,
                            dividend_cash, net_equity, high_water_mark, valid, invalid_reason)
                           VALUES (?, ?, 'ep1', ?, ?, '10000', '0', '0', '0', '0',
                                   '0', '10000', '0', '0', '10000', '0', '0', '0', '0', '0',
                                   '0', '10000', '10000', 1, '')""",
                        (f"snap:{cid}", cid, trading_date, trading_date),
                    )
                    if idx < 12:
                        horizon = cid.split("_")[1]
                        conn.execute(
                            """INSERT OR REPLACE INTO staging_runs
                               (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest)
                               VALUES (?, ?, ?, 'ep1', ?, ?, '')""",
                            (f"st:{cid}", cid, trading_date, f"foundation-{horizon}", trading_date),
                        )
            return {}

    monkeypatch.setattr(cli, "DailyRunner", PartialStageRunner)
    rc = cli.main(["run", "--repo-root", str(repo), "--date", session, "--incomplete-retry-delay-s", "0"])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "incomplete" in captured.err
    assert "4/16 cohorts unstaged" in captured.err


# ---------------------------------------------------------------------------
# 2. [BUG-CRITICAL] daily_pipeline: post-cutoff late signals excluded from
#    synthesize_horizon() but still persisted as cutoff-late for T+1
# ---------------------------------------------------------------------------


def test_post_cutoff_late_signal_excluded_from_synthesize_horizon_but_persisted_for_next_session(
    tmp_path: Path, monkeypatch
) -> None:
    session = date(2026, 8, 3)  # Monday; close is 20:00 UTC (16:00 EDT)
    cutoff = session_close(session)
    timely_ts = (cutoff - timedelta(minutes=30)).isoformat()
    late_ts = (cutoff + timedelta(minutes=30)).isoformat()

    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=50_000.0,
        enabled_strategies=("earnings_call", "supply_chain"),
    )
    cohort_cfg = CohortConfig(
        name="horizon_30d_size_50k",
        horizon="30d",
        size_profile="50k",
        use_llm=False,
        state_dir=str(tmp_path),
    )

    timely_sig = {
        "ticker": "AAPL",
        "direction": "long",
        "score": 1.5,
        "strategy": "earnings_call",
        "metadata": {
            "year": 2026,
            "quarter": 3,
            "report_date": session.isoformat(),
            "published_at": timely_ts,
            "observed_at": timely_ts,
            "eps_surprise_pct": 10.0,
            "llm_analysis": {"conviction": 0.75},
        },
    }
    late_sig_same_ticker = {
        "ticker": "AAPL",
        "direction": "long",
        "score": 2.0,
        "strategy": "supply_chain",
        "metadata": {
            "article_id": "sc-late-aapl",
            "published_at": late_ts,
            "observed_at": late_ts,
            "llm_analysis": {"conviction": 0.95},
        },
    }
    late_sig_other_ticker = {
        "ticker": "MSFT",
        "direction": "long",
        "score": 1.8,
        "strategy": "supply_chain",
        "metadata": {
            "article_id": "sc-late-msft",
            "published_at": late_ts,
            "observed_at": late_ts,
            "llm_analysis": {"conviction": 0.90},
        },
    }

    bar_time = cutoff + timedelta(minutes=20)
    aapl_bar = MarketBar("AAPL", session, Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"), "alpaca_sip", bar_time, False)
    msft_bar = MarketBar("MSFT", session, Decimal("200"), Decimal("202"), Decimal("199"), Decimal("201"), "alpaca_sip", bar_time, False)

    seen_committee_signals: list[list[dict]] = []

    def spy_synthesize(self, *, horizon, signals, regime, enrichment, model_coverage):
        seen_committee_signals.append(list(signals))
        return []

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", spy_synthesize)

    runner = DailyRunner(
        [cohort_cfg],
        cfg,
        generation_id="gen_test",
        generation_commit="a" * 40,
        state_dir=tmp_path,
    )
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        # Seed P0 snapshot so book.marked_account is valid
        book.ledger.record_marks(session, {"AAPL": aapl_bar, "MSFT": msft_bar}, bar_time, persist_all=True)
        snap = book.ledger.snapshot_account(session, epoch.epoch_id, bar_time)
        book.ledger.record_session_complete(session, bar_time)
        book.marked_account = snap

        from tradingagents.strategies.orchestration import staging_core as _sc
        cutoff = session_close(session)
        act, non_act = _sc.partition_signals_by_cutoff(
            [timely_sig, late_sig_same_ticker, late_sig_other_ticker],
            cutoff,
            [(book.config.allowed_strategies, False, False, book.size_profile)],
        )
        h_sigs = {"30d": (act, {"overall_regime": "normal"}, [])}
        monkeypatch.setattr(runner, "_fetch_enrichment", lambda _sigs, **_kw: {})
        enrichment, committee_by_book = runner._run_phase4a_enrichment_and_committee(
            session, epoch.epoch_id, h_sigs, time.monotonic() + 30.0, {"complete": True}, {}, {},
        )
        runner._commit_staging_tx2(
            session=session,
            epoch_id=epoch.epoch_id,
            governed_bars={"AAPL": aapl_bar, "MSFT": msft_bar},
            candidate_bars={},
            bar_quarantines=[],
            shared_data={},
            horizon_signals=h_sigs,
            horizon_non_actionable={"30d": non_act},
            vol_evidence={"AAPL": 0.25, "MSFT": 0.25},
            enrichment=enrichment,
            committee_by_book=committee_by_book,
            model_coverage={"complete": True},
            prior_any={},
            prior_timely={},
            pending_issues=(),
            pending_cohorts={},
            pending_skips={},
        )

        # Committee MUST have seen ONLY the timely signal — zero post-close leakage!
        assert len(seen_committee_signals) == 1
        assert len(seen_committee_signals[0]) == 1
        assert seen_committee_signals[0][0]["strategy"] == "earnings_call"
        assert seen_committee_signals[0][0]["ticker"] == "AAPL"

        # Late signals MUST still be persisted as cutoff-late and retrievable for T+1!
        pending_next = [
            (ctx or {}).get("signal", {"ticker": rec.ticker, "strategy": rec.strategy})
            for rec, ctx, _ in book.ledger.read_pending_cutoff_late_signals(
                epoch.epoch_id, book.policy_id, next_session(session)
            )
        ]
        late_pairs = {(s["ticker"], s["strategy"]) for s in pending_next}
        assert ("AAPL", "supply_chain") in late_pairs
        assert ("MSFT", "supply_chain") in late_pairs
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# 4. [BUG-MEDIUM] Short-margin math in PortfolioPolicy & RiskGate
# ---------------------------------------------------------------------------


def test_long_cash_reserve_subtracts_margin_used_and_pending_short_margin() -> None:
    cfg = PortfolioPolicyConfig.from_size_profile(
        SIZE_PROFILES["100k"], DEFAULT_GENERATION_CONFIG.portfolio_policy
    )
    # cash=100_000, cash_reserve_pct=0.15 -> reserve=15_000.
    # margin_used=82_000 -> unencumbered cash = 18_000 -> headroom above 15_000 reserve = 3_000 (0.03)!
    ctx = build_portfolio_risk_context(
        portfolio_value=100_000.0,
        cash=100_000.0,
        current_positions=[],
        pending_positions=[],
        price_cache=None,
        annualized_volatility_evidence={"AAPL": 0.20},
        earnings_dates={},
        short_interest={},
        borrow_available={},
        margin_used=82_000.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        sectors={"AAPL": "Technology"},
    )
    rec = TradeRecommendation("AAPL", "long", 0.05, 0.85, "long", ["earnings_call"])
    passed, reason = PortfolioPolicy().validate(rec, ctx)
    assert (passed, reason) == (False, "cash_reserve")
    accepted = PortfolioPolicy().apply([rec], ctx)
    assert accepted[0].position_size_pct == pytest.approx(0.03)


def test_short_margin_cash_buffer_accounts_for_pending_longs_and_net_reg_t_deposit() -> None:
    cfg = PortfolioPolicyConfig.from_size_profile(
        SIZE_PROFILES["100k"],
        DEFAULT_GENERATION_CONFIG.portfolio_policy,
        margin_requirement=1.5,
    )
    # portfolio_value=100_000, margin_cash_buffer_pct=0.15 -> buffer=15_000.
    # cash=30_000, pending_long=13_000 -> free_cash = 17_000 -> headroom above buffer = 2_000.
    # Reg-T net deposit = (1.5 - 1.0) = 0.5 -> max short notional = 2_000 / 0.5 = 4_000 (0.04)!
    pending_long = PolicyPosition(
        ticker="NVDA",
        direction="long",
        weight=0.13,
        sector="Technology",
        strategy_tags=("earnings_call",),
        risk_tags=(),
    )
    ctx = PortfolioRiskContext(
        portfolio_value=100_000.0,
        cash=30_000.0,
        positions=(),
        pending_positions=(pending_long,),
        sectors={"NVDA": "Technology", "XOM": "Energy"},
        annualized_volatility={"NVDA": 0.25, "XOM": 0.20},
        earnings_dates={},
        short_interest={},
        borrow_available={"XOM": True},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
    )
    rec = TradeRecommendation("XOM", "short", 0.05, 0.85, "short", ["commodity_macro"])
    passed, reason = PortfolioPolicy().validate(rec, ctx)
    assert (passed, reason) == (False, "margin_cash_buffer")
    accepted = PortfolioPolicy().apply([rec], ctx)
    assert accepted[0].position_size_pct == pytest.approx(0.04)


def test_risk_gate_uses_proposed_margin_and_pending_margin_required() -> None:
    cfg = replace(
        PortfolioPolicyConfig.from_size_profile(
            SIZE_PROFILES["10k"], DEFAULT_GENERATION_CONFIG.portfolio_policy
        ),
        short_eligible=True,
    )
    rec = TradeRecommendation("MSFT", "short", 0.30, 0.8, "beat", ["earnings_call"])
    ctx = PortfolioRiskContext(
        portfolio_value=10_000.0,
        cash=2_000.0,
        positions=(),
        pending_positions=(),
        sectors={"MSFT": "Technology"},
        annualized_volatility={"MSFT": 0.20},
        earnings_dates={},
        short_interest={},
        borrow_available={"MSFT": True},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        policy_enabled=False,
        net_equity=Decimal("10000"),
        buying_power=Decimal("2000"),
        cash_decimal=Decimal("2000"),
        margin_used_decimal=Decimal("0"),
        high_water_mark=Decimal("10000"),
        min_position_value=Decimal("100"),
    )
    # Short of $3,000 notional (30 @ $100) only requires $1,500 net Reg-T margin deposit -> fits in $2,000 BP!
    res = PortfolioPolicy().size_order(rec, ctx, Decimal("100"), max_qty=30)
    assert res.approved_qty == 30 and res.hard_rejected is False

    # Adding pending BP used of $800 leaves $1,200 BP < $1,500 required deposit -> rejected!
    res2 = PortfolioPolicy().size_order(
        rec, replace(ctx, pending_bp_used=Decimal("800")), Decimal("100"), max_qty=30
    )
    assert res2.approved_qty == 0
    assert "buying_power" in res2.reason
    assert "$1500" in res2.reason and "$1200" in res2.reason


# ---------------------------------------------------------------------------
# 5. [BUG-MEDIUM] execution_bridge: T+1 open-gap trim on overnight equity dip
# ---------------------------------------------------------------------------


def test_t1_open_trim_succeeds_when_existing_holding_dips_overnight(tmp_path: Path) -> None:
    config = replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=5000.0,
        risk_gate=replace(
            DEFAULT_GENERATION_CONFIG.risk_gate,
            long_only=False,
            min_position_value=100.0,
            max_position_pct=0.20,
        ),
        portfolio_policy=replace(
            DEFAULT_GENERATION_CONFIG.portfolio_policy,
            annualized_volatility_floor=0.15,
            volatility_lookback_sessions=60,
            max_open_chase_pct=0.05,
        ),
    )
    ledger = PortfolioLedger(tmp_path / "dip.db", "cohort", Decimal("5000"))
    try:
        bridge = ExecutionBridge(config, ledger=ledger)
        fri_close_ts = datetime(2026, 7, 31, 22, tzinfo=UTC)
        mon_ts = datetime(2026, 8, 3, 22, tzinfo=UTC)

        # Open AAPL 10 @ $100 on Thursday/Friday so account holds AAPL ($1,000) + $4,000 cash = $5,000 equity.
        aapl_sig = SignalRecord(
            "sig-aapl", "ep", "pol", "ev-aapl", "earnings_call", "AAPL", "long",
            datetime(2026, 7, 30, 19, tzinfo=UTC), datetime(2026, 7, 30, 19, 30, tzinfo=UTC),
            date(2026, 7, 30), Decimal("100"), datetime(2026, 7, 30, 20, tzinfo=UTC), "h-aapl",
        )
        ledger.record_signal(aapl_sig)
        aapl_intent = OrderIntent(
            "intent-aapl", (aapl_sig.signal_id,), "cohort", "buy", 10,
            aapl_sig.decision_at, FRIDAY, "next_session_open", "pending", None, None,
        )
        ledger.stage_intent(aapl_intent)
        ledger.apply_fill(
            aapl_intent,
            Fill("fill-aapl", aapl_intent.intent_id, "buy", FRIDAY, session_open(FRIDAY), fri_close_ts,
                 Decimal("100"), Decimal("100"), 10, Decimal("0"), Decimal("0"), Decimal("0")),
        )
        aapl_fri_bar = MarketBar("AAPL", FRIDAY, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "fixture", fri_close_ts, False)
        ledger.record_marks(FRIDAY, {"AAPL": aapl_fri_bar}, fri_close_ts, persist_all=True)
        fri_snap = ledger.snapshot_account(FRIDAY, "ep", fri_close_ts)
        assert fri_snap.net_equity == Decimal("5000")

        # Stage MSFT 10 shares @ $100 (exact 20% = $1,000 of $5,000 Friday equity).
        msft_sig = SignalRecord(
            "sig-msft", "ep", "pol", "ev-msft", "supply_chain", "MSFT", "long",
            datetime(2026, 7, 31, 19, tzinfo=UTC), datetime(2026, 7, 31, 19, 30, tzinfo=UTC),
            FRIDAY, Decimal("100"), datetime(2026, 7, 31, 20, tzinfo=UTC), "h-msft",
        )
        ledger.record_signal(msft_sig)
        msft_rec = TradeRecommendation("MSFT", "long", 0.20, 0.85, "sc", ["supply_chain"])
        msft_intent = bridge.stage_intent(
            msft_rec,
            (msft_sig,),
            ledger.account_state(),
            msft_sig.decision_at,
            MONDAY,
            meta={"staged_cap_notional": "1000"},
        )
        assert msft_intent.requested_qty == 10

        # Monday open: AAPL dips 1% overnight to $99 -> net_equity drops $5,000 -> $4,990 (cap $998).
        # MSFT opens flat at $100 (0% gap <= 5% max_open_chase_pct).
        # Previously rejected outright; MUST now trim cleanly from 10 -> 9 shares!
        opening_prices = {"AAPL": Decimal("99"), "MSFT": Decimal("100")}
        ledger._active_p0_session = MONDAY
        try:
            marked = ledger.account_state(opening_prices, max_mark_session=MONDAY, include_max_mark_session=False)
            assert marked.net_equity == Decimal("4990")
            pol_cfg = PortfolioPolicyConfig.from_size_profile(
                replace(SIZE_PROFILES["5k"], max_position_pct=0.20),
                config.portfolio_policy,
            )
            pol_ctx = build_portfolio_risk_context(
                portfolio_value=float(marked.net_equity),
                cash=float(marked.cash),
                current_positions=[{"ticker": "AAPL", "direction": "long", "marked_value": 990.0, "sector": "Consumer"}],
                pending_positions=[],
                price_cache=None,
                annualized_volatility_evidence={"AAPL": 0.15, "MSFT": 0.15},
                earnings_dates={},
                short_interest={},
                borrow_available={},
                margin_used=0.0,
                consumed_event_keys=frozenset(),
                config=pol_cfg,
                sectors={"AAPL": "Consumer", "MSFT": "Technology"},
            )
            msft_bar = MarketBar("MSFT", MONDAY, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "fixture", mon_ts, False)
            res = bridge.execute_due_intent(
                msft_intent,
                msft_bar,
                marked,
                {
                    "processing_at": mon_ts,
                    "opening_prices": opening_prices,
                    "portfolio_context": pol_ctx,
                    "recommendation": TradeRecommendation("MSFT", "long", float(Decimal("1000") / marked.net_equity), 0.85, "sc", ["supply_chain"]),
                },
                PaperCostModel(),
            )
        finally:
            ledger._active_p0_session = None

        assert res.status == "filled"
        assert res.trimmed_at_open is True
        assert res.fill is not None and res.fill.quantity == 9
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 6. [BUG-MEDIUM] + [MINOR] operational_report.py fixes
# ---------------------------------------------------------------------------


def test_operational_report_fixes_open_epoch_coverage_affected_intents_and_snap_reason(tmp_path: Path) -> None:
    session = "2026-10-14"
    repo, state = _seed_v3_db(tmp_path, session=session, epoch_id="ep_open", epoch_status="open")
    db_path = state / GENERATION_DB_FILENAME

    with sqlite3.connect(db_path) as conn:
        # 1) Add a newer-ID closed epoch on same start_session -> 'open' MUST still win!
        _insert(
            conn,
            "metric_epochs",
            epoch_id="ep_zzz_closed",
            generation_id="gen_001",
            schema_version=2,
            status="closed",
            start_session=session,
            payload_json=json.dumps({"epoch_id": "ep_zzz_closed", "status": "closed"}),
        )
        # 2) Add a live-style candidate_input_issues row WITHOUT affected_cohorts in payload_json.
        _insert(
            conn,
            "candidate_input_issues",
            issue_id="candidate_input_issue_" + "a" * 32,
            epoch_id="ep_open",
            session=session,
            dependency_kind="volatility_history",
            ticker="UI",
            payload_json=json.dumps({"reason_code": "insufficient_history", "detail": "20 < 60"}),
            created_at=f"{session}T21:00:00+00:00",
        )
        # 3) Add newly staged T+1 pending intent + earlier resting stop + future-created intent.
        c0 = CANONICAL_COHORTS[0]
        _insert(
            conn,
            "order_intents",
            intent_id="t1-pending",
            cohort_id=c0,
            side="buy",
            requested_qty=5,
            created_at=f"{session}T21:10:00+00:00",
            eligible_session="2026-10-15",
            price_rule="next_session_open",
            status="pending",
        )
        _insert(
            conn,
            "order_intents",
            intent_id="earlier-stop",
            cohort_id=c0,
            side="sell",
            requested_qty=5,
            created_at="2026-10-12T21:10:00+00:00",
            eligible_session="2026-10-13",
            price_rule="resting_stop",
            status="pending",
        )
        _insert(
            conn,
            "order_intents",
            intent_id="future-staged",
            cohort_id=c0,
            side="buy",
            requested_qty=5,
            created_at="2026-10-15T21:10:00+00:00",
            eligible_session="2026-10-16",
            price_rule="next_session_open",
            status="pending",
        )

    rep = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep["epoch_id"] == "ep_open"
    assert rep["outcome"] == "clean"
    assert rep["input_coverage_valid"] is True
    assert len(rep["candidate_input_issues"]) == 1
    assert len(rep["candidate_input_issues"][0]["affected_cohorts"]) == 16
    assert "16 affected books" in render_operational_report(rep)
    assert rep["cohorts"][c0]["order_intents"]["pending"] == 2

    status = read_generation_session_status(db_path, "gen_001")
    assert status["epoch_id"] == "ep_open"
    assert status["epoch_status"] == "open"

    # 4) Delete 1 strategy_health row -> input_coverage_valid MUST turn False & outcome == "degraded"!
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM strategy_health WHERE health_id = 'h:foundation-30d:weather_ag'")
    rep_missing = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep_missing["input_coverage_valid"] is False
    assert rep_missing["outcome"] == "degraded"
    assert any(
        f["policy_id"] == "foundation-30d"
        and f["strategy"] == "weather_ag"
        and f["status"] == "missing_health"
        for f in rep_missing["source_health_failures"]
    )

    # 5) srun valid=1, invalid_reason="" + snap valid=0, invalid_reason="stale mark" -> fallback works!
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE account_snapshots SET valid = 0, invalid_reason = 'stale mark' WHERE cohort_id = ?",
            (c0,),
        )
    rep_snap = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep_snap["outcome"] == "failed"
    assert rep_snap["cohorts"][c0]["invalid_reason"] == "stale mark"


def test_operational_report_fails_coverage_when_zero_health_rows(tmp_path: Path) -> None:
    repo, state = _seed_v3_db(tmp_path, health_horizons=())
    rep = build_operational_report(repo, "gen_001", "2026-10-14", state_dir=state)
    assert rep["input_coverage_valid"] is False
    assert rep["outcome"] == "degraded"
    assert len(rep["source_health_failures"]) == 20


# ---------------------------------------------------------------------------
# 7. [BUG-MEDIUM] session_executor.fetch_input_bundle: narrow except blocks
# ---------------------------------------------------------------------------


def test_fetch_input_bundle_does_not_wrap_internal_runtime_or_key_errors() -> None:
    bar = MarketBar("AAPL", MONDAY, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "fixture", datetime(2026, 8, 3, 22, tzinfo=UTC), False)

    class BuggyActionsSource:
        def get_daily_bars(self, tickers, start, end, *, adjusted=False):
            return {("AAPL", MONDAY): bar}

        def get_corporate_actions(self, tickers, session):
            raise RuntimeError("internal code bug in corporate actions")

        def get_total_return_closes(self, symbols, start, end):
            return {}

    with pytest.raises(RuntimeError, match="internal code bug in corporate actions"):
        SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), BuggyActionsSource())

    class BuggyBenchmarksSource:
        def get_daily_bars(self, tickers, start, end, *, adjusted=False):
            return {("AAPL", MONDAY): bar}

        def get_corporate_actions(self, tickers, session):
            return []

        def get_total_return_closes(self, symbols, start, end):
            raise KeyError("unexpected_internal_key")

    with pytest.raises(KeyError, match="unexpected_internal_key"):
        SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), BuggyBenchmarksSource())

    class TypedActionOutageSource(BuggyActionsSource):
        def get_corporate_actions(self, tickers, session):
            raise SourceFetchError("provider timeout", reason_code="timeout")

    with pytest.raises(SessionInputAcquisitionError):
        SessionExecutor.fetch_input_bundle(MONDAY, ("AAPL",), TypedActionOutageSource())


# ---------------------------------------------------------------------------
# 8. [BUG-MEDIUM] daily_pipeline crash-resume immutable health_id with completed=[]
# ---------------------------------------------------------------------------


def test_immutable_health_id_conflict_handled_cleanly_even_when_completed_empty(
    tmp_path: Path, monkeypatch
) -> None:
    session = date(2026, 8, 3)
    cfg = replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=("earnings_call",))
    cohort_cfg = CohortConfig(
        name="horizon_30d_size_50k",
        horizon="30d",
        size_profile="50k",
        use_llm=False,
        state_dir=str(tmp_path),
    )
    runner = DailyRunner(
        [cohort_cfg],
        cfg,
        generation_id="gen_resume",
        generation_commit="a" * 40,
        state_dir=tmp_path,
    )
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        policy_id = runner._policy_id_for_horizon("30d")

        # First run persisted health, then crashed BEFORE cohort #1 completed staging (completed == []).
        first_rec = StrategyHealthRecord(
            health_id="h_fixed_id",
            epoch_id=epoch.epoch_id,
            session=session,
            policy_id=policy_id,
            strategy="earnings_call",
            status="legitimate_no_event",
            signal_count=0,
            evidence={"attempt": 1},
        )
        runner.generation_db.save_strategy_health(first_rec)

        shifted_rec = StrategyHealthRecord(
            health_id="h_fixed_id",
            epoch_id=epoch.epoch_id,
            session=session,
            policy_id=policy_id,
            strategy="earnings_call",
            status="signals",
            signal_count=1,
            evidence={"attempt": 2},
        )
        # Immutability prevents overwriting an already-persisted strategy_health record with different payload.
        with pytest.raises(ValueError, match="immutable health_id"):
            runner.generation_db.save_strategy_health(shifted_rec)
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# 9. [BUG-MEDIUM] llm_utils retries on 500/502/504, TransportError, single-call timeout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_call_analysis_model_retries_transient_5xx(monkeypatch, status_code: int) -> None:
    calls: list[int] = []

    def flaky(_client, **_kw):
        calls.append(1)
        if len(calls) == 1:
            raise GeminiTransportError("provider_error", status_code=status_code)
        return '{"ok": true}'

    monkeypatch.setattr(llm_utils, "_call_gemini_direct", flaky)
    monkeypatch.setattr(llm_utils, "model_backoff", lambda _d: None)
    client = GeminiClient(api_key="AIzaSyRetry5xxKey12345")
    with model_budget(time.monotonic() + 60):
        out = call_analysis_model(
            client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high"
        )
    assert out == '{"ok": true}'
    assert len(calls) == 2


def test_call_analysis_model_retries_httpx_transport_error_and_single_call_timeout(monkeypatch) -> None:
    client = GeminiClient(api_key="AIzaSyRetryNetKey12345")
    monkeypatch.setattr(llm_utils, "model_backoff", lambda _d: None)

    # 1) TransportError (socket/protocol drop) retries and succeeds
    calls_net: list[int] = []

    def flaky_net(_client, **_kw):
        calls_net.append(1)
        if len(calls_net) == 1:
            raise httpx.RemoteProtocolError("server disconnected")
        return "recovered_net"

    monkeypatch.setattr(llm_utils, "_call_gemini_direct", flaky_net)
    with model_budget(time.monotonic() + 60):
        assert call_analysis_model(
            client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high"
        ) == "recovered_net"
    assert len(calls_net) == 2

    # 2) Single-call TimeoutException retries while overall budget remains
    calls_to: list[int] = []

    def flaky_timeout(_client, **_kw):
        calls_to.append(1)
        if len(calls_to) == 1:
            raise httpx.ReadTimeout("single call timed out")
        return "recovered_timeout"

    monkeypatch.setattr(llm_utils, "_call_gemini_direct", flaky_timeout)
    with model_budget(time.monotonic() + 600):
        assert call_analysis_model(
            client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high"
        ) == "recovered_timeout"
    assert len(calls_to) == 2

    # 3) Overall model_budget exhausted -> fails closed IMMEDIATELY with ModelDeadlineExceeded (no retry!)
    calls_exhausted: list[int] = []
    clock = [100.0]
    import tradingagents.strategies.runtime_deadline as rd

    monkeypatch.setattr(rd.time, "monotonic", lambda: clock[0])

    def always_timeout(_client, **_kw):
        calls_exhausted.append(1)
        clock[0] = 200.0  # past budget deadline 150.0
        raise httpx.ReadTimeout("budget expired")

    monkeypatch.setattr(llm_utils, "_call_gemini_direct", always_timeout)
    with model_budget(150.0), pytest.raises(ModelDeadlineExceeded):
        call_analysis_model(
            client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high"
        )
    assert len(calls_exhausted) == 1


# ---------------------------------------------------------------------------
# 10. [BUG-MEDIUM] _enrichment_failures key alignment & provider_budget("enrichment")
# ---------------------------------------------------------------------------


def test_enrichment_failures_aligns_with_fetch_enrichment_keys() -> None:
    enrichment = {
        "errors": {
            "yfinance_profile": {"AAPL": {"reason_code": "timeout"}},
            "openbb": {"status": "unavailable", "reason_code": "transport_error"},
        }
    }
    failures = _enrichment_failures(enrichment)
    assert failures == [
        {"operation": "openbb", "symbol": None, "reason_code": "transport_error"},
        {"operation": "yfinance_profile", "symbol": "AAPL", "reason_code": "timeout"},
    ]


def test_decision_enrichment_uses_enrichment_provider_budget(tmp_path: Path, monkeypatch) -> None:
    session = date(2026, 8, 3)
    cutoff = session_close(session)
    bar_time = cutoff + timedelta(minutes=20)
    cfg = replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=("earnings_call",))
    cohort_cfg = CohortConfig(
        name="horizon_30d_size_50k", horizon="30d", size_profile="50k", use_llm=False, state_dir=str(tmp_path)
    )
    runner = DailyRunner([cohort_cfg], cfg, generation_id="gen_b", generation_commit="a" * 40, state_dir=tmp_path)
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        snap = book.ledger.snapshot_account(session, epoch.epoch_id, bar_time)
        book.ledger.record_session_complete(session, bar_time)
        book.marked_account = snap

        observed_deadlines: dict[str, float | None] = {}

        def capture_enrichment(_sigs, **_kw):
            observed_deadlines["enrichment"] = current_provider_deadline("enrichment")
            observed_deadlines["openbb"] = current_provider_deadline("openbb")
            return {}

        monkeypatch.setattr(runner, "_fetch_enrichment", capture_enrichment)
        import time

        runner._run_phase4a_enrichment_and_committee(
            session,
            epoch.epoch_id,
            {"30d": ([], {"overall_regime": "normal"}, [])},
            time.monotonic() + 30.0,
            {"complete": True},
            {},
            {},
        )
        assert observed_deadlines["enrichment"] is not None
        assert observed_deadlines["openbb"] is None
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# 11. [MINOR] http_client: clamp httpx_timeout to remaining deadline
# ---------------------------------------------------------------------------


def test_stream_bounded_bytes_clamps_request_timeout_to_shorter_deadline(monkeypatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(http_client.time, "monotonic", lambda: clock[0])
    captured_timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_timeouts.append(dict(request.extensions.get("timeout", {})))
        return httpx.Response(200, content=b"ok", request=request)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        status, _, body = http_client.stream_bounded_bytes(
            "https://example.test/clamped",
            timeout=30.0,
            deadline=101.25,
            client=client,
        )
    assert status == 200 and body == b"ok"
    assert len(captured_timeouts) == 1
    t = captured_timeouts[0]
    assert t["connect"] == pytest.approx(1.25)
    assert t["read"] == pytest.approx(1.25)
    assert t["write"] == pytest.approx(1.25)
    assert t["pool"] == pytest.approx(1.25)


# ---------------------------------------------------------------------------
# 12. [MAJOR-SIMPLIFY] Verify dead zero-caller symbols were removed
# ---------------------------------------------------------------------------


def test_dead_zero_caller_symbols_removed() -> None:
    assert not hasattr(pp_mod, "portfolio_policy_config_document")
    assert not hasattr(pp_mod, "portfolio_risk_context_document")
    assert not hasattr(pp_mod, "portfolio_risk_context_from_document")
    assert not hasattr(data_acquisition, "DEFAULT_SUPPLY_CHAIN_TICKERS")
    assert not hasattr(data_acquisition, "SessionDataStore")
    assert not hasattr(trading_calendar, "resolve_trading_date")
    assert not hasattr(SessionExecutor, "portfolio_policy_document")
    assert not hasattr(SessionExecutor, "outcome_tickers")
