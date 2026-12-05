"""Regression tests for v3/v2 read-only compat, Decimal exactness, T+1 trim, runner lifecycle, and thread-safe LLMAnalyzer."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from threading import Barrier
import time

import pytest

from tradingagents.dashboard import email_export
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    CohortConfig,
    ConfigValidationError,
    build_default_cohorts,
    read_generation_config_bytes,
)
from tradingagents.strategies.execution import (
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult, LLMAnalyzer
from tradingagents.strategies.metrics.models import MetricEpoch, StrategyHealthRecord
from tradingagents.strategies.metrics.service import MetricsService
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.orchestration.trading_calendar import (
    next_session,
    session_close,
    session_open,
)
from tradingagents.strategies.runtime_deadline import model_budget
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
    V2_TABLES,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)

UTC = timezone.utc


def _legacy_frozen_config_dict() -> dict:
    base = asdict(DEFAULT_GENERATION_CONFIG)
    base["chatgpt_plan_auth_path"] = "/tmp/retired-chatgpt-auth.json"
    base["llm_billing_mode"] = "chatgpt_plan"
    base["proposals_per_strategy"] = 3
    base["disabled_strategies"] = ["litigation"]
    base["portfolio_policy"]["options_overlays_enabled"] = False
    base["short_selling"]["borrow_cost_tiers"] = {"easy": 0.005, "hard": 0.03}
    base["short_selling"]["hard_to_borrow_si_pct"] = 0.15
    # Convert tuples back to JSON-serializable lists
    base["enabled_strategies"] = list(base["enabled_strategies"])
    base["blocked_tickers"] = list(base["blocked_tickers"])
    base["paper_ledger"]["benchmark_symbols"] = list(base["paper_ledger"]["benchmark_symbols"])
    return base


def _build_legacy_v2_db_and_config(tmp_path: Path) -> tuple[Path, Path, Path, str, date]:
    repo = tmp_path / "repo"
    state_dir = repo / "data" / "generations" / "gen_v2_test" / "state"
    state_dir.mkdir(parents=True)
    session = date(2026, 3, 30)
    prev = date(2026, 3, 27)
    gen_id = "gen_v2_test"
    cohort_id = "horizon_30d_size_100k"

    cfg_payload = _legacy_frozen_config_dict()
    cfg_path = repo / "config" / "profiles" / "legacy-v2.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_bytes = json.dumps(cfg_payload, indent=2).encode("utf-8")
    cfg_path.write_bytes(cfg_bytes)
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    manifest_path = repo / "data" / "generations" / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": gen_id,
                        "git_commit": "a" * 40,
                        "state_dir": str(state_dir),
                        "config_file": str(cfg_path),
                        "config_sha256": cfg_sha,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    db_path = state_dir / GENERATION_DB_FILENAME
    db = GenerationDB(db_path, shared_connection=True)
    store = MetricStore(db)
    epoch = MetricEpoch(
        epoch_id="epoch_v2_compat",
        generation_id=gen_id,
        generation_commit="a" * 40,
        behavior_hash="strat_v2_hash",
        config_hash="cfg_v2_hash",
        metric_schema_version=2,
        execution_clock_version="1",
        pricing_version="1",
        cost_model_version="1",
        start_session=session,
        end_session=None,
        status="open",
        boundary_reason="",
    )
    store.save_epoch(epoch)
    cutoff = session_close(session)
    processed_at = cutoff + timedelta(minutes=20)
    from test_30day_simulation import AuthoritativePriceSource
    from tradingagents.strategies.orchestration._io import CANONICAL_COHORTS
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor

    source = AuthoritativePriceSource()
    source._raw_fetched_at[session] = processed_at
    source._benchmark_fetched_at[session] = processed_at
    benchmarks = DEFAULT_GENERATION_CONFIG.paper_ledger.benchmark_symbols
    bundle = SessionExecutor.fetch_input_bundle(
        session, benchmarks, source, benchmarks
    )
    ledgers: list[PortfolioLedger] = []
    for cid in CANONICAL_COHORTS:
        ledger = PortfolioLedger(db, cid, Decimal("100000"))
        executor = SessionExecutor(ledger, DEFAULT_GENERATION_CONFIG, metric_store=store)
        lifecycle = executor.execute_open_and_mark(session, epoch.epoch_id, bundle, {}, processed_at)
        assert lifecycle.valid
        ledger.complete_staging(session, epoch.epoch_id, "policy_v2", processed_at, lambda: None)
        ledgers.append(ledger)
    store.save_strategy_health(
        StrategyHealthRecord(
            health_id="health_v2_1",
            epoch_id=epoch.epoch_id,
            session=session,
            policy_id="policy_v2",
            strategy="earnings_call",
            status="legitimate_no_event",
            signal_count=0,
            evidence={"source": "v2"},
        )
    )
    db.save_regime_snapshot(
        {"overall_regime": "normal", "vix_level": 16.0},
        session=session,
        epoch_id=epoch.epoch_id,
        horizon="30d",
        execution_valid=True,
        staging_valid=True,
    )
    for ledger in ledgers:
        ledger.close()
    db.close()

    # Downgrade SQLite file in-place into an authentic legacy v2 layout (table accounting_state,
    # policy_audit_records, dividend_events, schema_version=2) and close cleanly.
    from contextlib import closing

    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute("DROP VIEW IF EXISTS accounting_state")
            conn.execute(
                """CREATE TABLE accounting_state (
                    cohort_id TEXT PRIMARY KEY,
                    cash TEXT NOT NULL,
                    realized_pnl TEXT NOT NULL,
                    slippage_cost TEXT NOT NULL,
                    commission_cost TEXT NOT NULL,
                    other_fees TEXT NOT NULL,
                    borrow_cost TEXT NOT NULL,
                    financing_cost TEXT NOT NULL,
                    dividend_cash TEXT NOT NULL,
                    high_water_mark TEXT NOT NULL
                )"""
            )
            for cid in CANONICAL_COHORTS:
                conn.execute(
                    """INSERT INTO accounting_state VALUES (
                        ?, '100000', '0', '0', '0', '0', '0', '0', '0', '100000'
                    )""",
                    (cid,),
                )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS policy_audit_records (audit_id TEXT PRIMARY KEY, payload_json TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dividend_events (event_id TEXT PRIMARY KEY, ticker TEXT)"
            )
            conn.execute(
                "UPDATE schema_metadata SET metadata_value = '2' WHERE metadata_key = 'schema_version'"
            )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return repo, state_dir, db_path, cfg_sha, session


def test_legacy_v2_db_and_retired_config_open_readonly_without_mutation_and_reject_writes(tmp_path):
    repo, state_dir, db_path, cfg_sha, session = _build_legacy_v2_db_and_config(tmp_path)
    cfg_path = repo / "config" / "profiles" / "legacy-v2.json"

    # Legacy frozen config passes only when allow_legacy_keys=True; strict validation rejects all 6 groups.
    _, cfg, actual_sha = read_generation_config_bytes(
        cfg_path, expected_file_sha256=cfg_sha, allow_legacy_keys=True
    )
    assert cfg.bounded_model == DEFAULT_GENERATION_CONFIG.bounded_model
    assert actual_sha == cfg_sha

    with pytest.raises(ConfigValidationError):
        read_generation_config_bytes(cfg_path, allow_legacy_keys=False)

    base_payload = _legacy_frozen_config_dict()
    for strip_key in (
        "chatgpt_plan_auth_path",
        "llm_billing_mode",
        "proposals_per_strategy",
        "disabled_strategies",
    ):
        subset = json.loads(json.dumps(base_payload))
        for k in ("chatgpt_plan_auth_path", "llm_billing_mode", "proposals_per_strategy", "disabled_strategies"):
            if k != strip_key:
                subset.pop(k)
        subset["portfolio_policy"].pop("options_overlays_enabled")
        subset["short_selling"].pop("borrow_cost_tiers")
        subset["short_selling"].pop("hard_to_borrow_si_pct")
        p = tmp_path / f"strict_{strip_key}.json"
        p.write_text(json.dumps(subset), encoding="utf-8")
        with pytest.raises(ConfigValidationError):
            read_generation_config_bytes(p, allow_legacy_keys=False)

    # Byte-for-byte snapshot BEFORE read-only openings across all v2 read surfaces.
    before_bytes = db_path.read_bytes()

    ro_db = GenerationDB.open_readonly(db_path)
    try:
        assert ro_db.schema_version() == 2
        assert (V2_TABLES - {"accounting_state"}).issubset(ro_db.table_names())
        assert "accounting_state" in ro_db.table_names()

        ledger = PortfolioLedger.open_existing(
            db_path, cohort_id="horizon_30d_size_100k", immutable=True
        )
        try:
            acct = ledger.account_state()
            assert acct.net_equity == Decimal("100000")
            service = MetricsService(ro_db, {ledger.cohort_id: ledger}, read_only=True)
            report = service.generation_report()
            assert report["epoch"]["generation_id"] == "gen_v2_test"
        finally:
            ledger.close()
    finally:
        ro_db.close()

    html = email_export.render_dashboard_html(
        [{"gen_id": "gen_v2_test", "state_dir": str(state_dir), "description": "Legacy v2"}],
        session.isoformat(),
    )
    assert "gen_v2_test" in html
    assert "horizon_30d_size_100k" in html

    op_report = build_operational_report(
        repo_root=repo,
        generation="gen_v2_test",
        session=session.isoformat(),
        state_dir=state_dir,
    )
    assert op_report["outcome"] == "clean"
    assert op_report["profile_sha256"] == cfg_sha
    assert op_report["epoch_id"] == "epoch_v2_compat"
    assert "horizon_30d_size_100k" in op_report["cohorts"]

    # Confirm zero mutation on disk after all read-only reads.
    assert db_path.read_bytes() == before_bytes

    # Writable GenerationDB and writable PortfolioLedger must reject legacy v2 cleanly.
    with pytest.raises(ValueError, match="v3"):
        GenerationDB(db_path)
    with pytest.raises(ValueError, match="v3"):
        PortfolioLedger(db_path, "horizon_30d_size_100k", Decimal("100000"))

    # Read-only bytes still completely untouched.
    assert db_path.read_bytes() == before_bytes


def test_decimal_accounting_summary_zero_float_drift_with_fractional_costs_and_dividends(tmp_path):
    db_path = tmp_path / "decimal_exact.db"
    ledger = PortfolioLedger(db_path, "decimal_cohort", Decimal("10000"))
    try:
        mon = date(2026, 3, 30)
        tue = next_session(mon)
        wed = next_session(tue)
        cutoff = session_close(mon)
        sig = SignalRecord(
            "sig-dec", "ep1", "pol1", "ev-dec", "earnings_call", "AAPL", "long",
            cutoff, cutoff, mon, Decimal("100"), cutoff, "hash-dec",
        )
        ledger.record_signal(sig)
        buy_intent = OrderIntent(
            "int-buy", ("sig-dec",), "decimal_cohort", "buy", 10, cutoff, tue, "next_session_open", "pending", None, None,
        )
        ledger.stage_intent(buy_intent)
        # Deliberate 0.1 / 0.2 / 0.3 values where IEEE-754 float fails (0.1 + 0.2 != 0.3).
        ledger.apply_fill(
            buy_intent,
            Fill(
                "fill-buy", "int-buy", "buy", tue, session_open(tue), cutoff,
                Decimal("100.10"), Decimal("100.10"), 10,
                Decimal("0.10"), Decimal("0.20"), Decimal("0.05"),
            ),
        )
        # Apply dividend receivable + settlement (Decimal("12.34")).
        tue_close = session_close(tue)
        wed_close = session_close(wed)
        div_action = CorporateAction(
            "div-dec", "AAPL", tue, "cash_dividend", None, Decimal("1.234"),
            "alpaca-corporate-actions-v1", tue_close, True,
            payment_date=wed, payment_source="alpaca-corporate-actions-v1", payment_reference="pay-ref",
            payment_observed_at=tue_close,
        )
        ledger.apply_corporate_actions(tue, [div_action], tue_close)
        ledger.settle_dividends(wed, wed_close)

        # Sell at $100.40 with slippage=0.20, commission=0.10, other_fees=0.05 -> gross PnL = 3.00.
        lot_id = ledger.open_exit_positions()[0]["lot_id"]
        sell_intent = OrderIntent(
            "int-sell", ("sig-dec",), "decimal_cohort", "sell", 10, session_close(tue), wed, "next_session_open", "pending", None, None,
        )
        ledger.stage_exit_intent(sell_intent, ((str(lot_id), 10),))
        ledger.apply_fill(
            sell_intent,
            Fill(
                "fill-sell", "int-sell", "sell", wed, session_open(wed), session_close(wed),
                Decimal("100.40"), Decimal("100.40"), 10,
                Decimal("0.20"), Decimal("0.10"), Decimal("0.05"),
            ),
        )
        # Open a 10-share short lot on MSFT @ $100 to test exact Decimal borrow accruals (0.10 + 0.20 == 0.30).
        sig_short = SignalRecord(
            "sig-short-dec", "ep1", "pol1", "ev-short-dec", "earnings_call", "MSFT", "short",
            cutoff, cutoff, mon, Decimal("100"), cutoff, "hash-short-dec",
        )
        ledger.record_signal(sig_short)
        short_intent = OrderIntent(
            "int-short", ("sig-short-dec",), "decimal_cohort", "short", 10, cutoff, tue, "next_session_open", "pending", None, None,
        )
        ledger.stage_intent(short_intent)
        ledger.apply_fill(
            short_intent,
            Fill(
                "fill-short", "int-short", "short", tue, session_open(tue), cutoff,
                Decimal("100.00"), Decimal("100.00"), 10,
                Decimal("0.00"), Decimal("0.00"), Decimal("0.00"),
            ),
            borrow_rate=Decimal("0.0365"),
        )
        msft_tue_bar = MarketBar("MSFT", tue, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "alpaca-sip-1d-raw", tue_close, False)
        msft_wed_bar = MarketBar("MSFT", wed, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "alpaca-sip-1d-raw", wed_close, False)
        # Borrow on $1,000 notional: 0.0365/365 = 0.10 on tue; 0.0730/365 = 0.20 on wed -> exact 0.30!
        ledger.accrue_borrow(tue, {"MSFT": msft_tue_bar}, {"MSFT": Decimal("0.0365")}, tue_close)
        ledger.accrue_borrow(wed, {"MSFT": msft_wed_bar}, {"MSFT": Decimal("0.0730")}, wed_close)

        summary = ledger._accounting_summary()
        assert all(isinstance(v, Decimal) for v in summary.values())
        assert summary["slippage_cost"] == Decimal("0.30")
        assert summary["commission_cost"] == Decimal("0.30")
        assert summary["other_fees"] == Decimal("0.10")
        assert summary["borrow_cost"] == Decimal("0.30")
        assert summary["financing_cost"] == Decimal("0")
        assert summary["dividend_cash"] == Decimal("12.34")
        assert summary["realized_pnl"] == Decimal("3.00")
        # Slippage is already reflected in fill_price; commission + other_fees are separate cash fees.
        expected_cash = (
            Decimal("10000")
            - Decimal("1001.00") - Decimal("0.25")
            + Decimal("12.34")
            + Decimal("1004.00") - Decimal("0.15")
            + Decimal("1000.00")
            - Decimal("0.30")
        )
        assert summary["cash"] == expected_cash
        assert ledger.account_state().cash == expected_cash
    finally:
        ledger.close()


def test_t1_open_gap_trim_and_excessive_gap_reject_parity(tmp_path):
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=5000.0,
        portfolio_policy=replace(
            DEFAULT_GENERATION_CONFIG.portfolio_policy,
            max_open_chase_pct=0.05,
        ),
    )
    pol_cfg = PortfolioPolicyConfig.from_size_profile(
        replace(DEFAULT_GENERATION_CONFIG, total_capital=5000.0)
        and replace(
            __import__("tradingagents.strategies.config", fromlist=["SIZE_PROFILES"]).SIZE_PROFILES["5k"],
            max_position_pct=0.20,
        ),
        cfg.portfolio_policy,
    )
    fri = date(2026, 7, 31)
    mon = next_session(fri)
    decision_at = datetime(2026, 7, 31, 19, 30, tzinfo=UTC)
    exec_at = datetime(2026, 8, 3, 22, tzinfo=UTC)

    ledger = PortfolioLedger(tmp_path / "trim_parity.db", "trim_book", Decimal("5000"))
    try:
        bridge = ExecutionBridge(cfg, ledger=ledger)
        sig = SignalRecord(
            "sig-trim-parity", "ep1", "pol1", "ev-trim", "earnings_call", "AAPL", "long",
            datetime(2026, 7, 31, 19, tzinfo=UTC), decision_at, fri, Decimal("100"), decision_at, "h1",
        )
        ledger.record_signal(sig)
        rec = TradeRecommendation("AAPL", "long", 0.20, 0.85, "beat", ["earnings_call"])
        pol_ctx = PortfolioRiskContext(
            portfolio_value=5000.0, cash=5000.0, positions=(), pending_positions=(),
            sectors={"AAPL": "Technology"}, annualized_volatility={"AAPL": 0.15},
            earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0,
            consumed_event_keys=frozenset(), config=pol_cfg,
        )
        intent = bridge.stage_intent(rec, (sig,), ledger.account_state(), decision_at, mon)
        assert intent.requested_qty == 10

        bar_3pct = MarketBar("AAPL", mon, Decimal("103"), Decimal("105"), Decimal("102"), Decimal("104"), "fixture", exec_at, False)
        res = bridge.execute_due_intent(
            intent, bar_3pct, ledger.account_state(),
            {"processing_at": exec_at, "opening_prices": {"AAPL": Decimal("103")}, "portfolio_context": pol_ctx, "recommendation": rec},
            PaperCostModel(),
        )
        assert res.status == "filled" and res.fill is not None
        assert res.fill.quantity == 9
        assert "trimmed_at_open:requested=10,filled=9" in res.reason
        acct = ledger.account_state()
        assert acct.cash == Decimal("5000") - (res.fill.fill_price * 9 + res.fill.commission + res.fill.other_fees)
    finally:
        ledger.close()

    # Excessive gap (+7% > 5% max_open_chase_pct) must fail closed as rejected with 0 fills.
    ledger2 = PortfolioLedger(tmp_path / "reject_parity.db", "reject_book", Decimal("5000"))
    try:
        bridge2 = ExecutionBridge(cfg, ledger=ledger2)
        sig2 = SignalRecord(
            "sig-rej-parity", "ep1", "pol1", "ev-rej", "earnings_call", "MSFT", "long",
            datetime(2026, 7, 31, 19, tzinfo=UTC), decision_at, fri, Decimal("100"), decision_at, "h2",
        )
        ledger2.record_signal(sig2)
        rec2 = TradeRecommendation("MSFT", "long", 0.20, 0.85, "beat", ["earnings_call"])
        pol_ctx2 = replace(pol_ctx, sectors={"MSFT": "Technology"}, annualized_volatility={"MSFT": 0.15})
        intent2 = bridge2.stage_intent(rec2, (sig2,), ledger2.account_state(), decision_at, mon)
        bar_7pct = MarketBar("MSFT", mon, Decimal("107"), Decimal("108"), Decimal("106"), Decimal("107.5"), "fixture", exec_at, False)
        res2 = bridge2.execute_due_intent(
            intent2, bar_7pct, ledger2.account_state(),
            {"processing_at": exec_at, "opening_prices": {"MSFT": Decimal("107")}, "portfolio_context": pol_ctx2, "recommendation": rec2},
            PaperCostModel(),
        )
        assert res2.status == "rejected" and "max_open_chase_pct" in res2.reason
        assert ledger2.read_fills() == []
    finally:
        ledger2.close()


def test_daily_runner_context_manager_closes_shared_db_and_all_16_ledgers(tmp_path):
    cohorts = build_default_cohorts(tmp_path / "state", use_llm=False)
    assert len(cohorts) == 16

    with DailyRunner(
        cohorts,
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_cm_test",
        generation_commit="b" * 40,
        state_dir=tmp_path / "state",
        strategies=[],
    ) as runner:
        assert len(runner.cohorts) == 16
        assert runner.generation_db.shared_connection is not None
        ledgers = [book.ledger for book in runner.cohorts]
        assert all(ledger._connection.execute("SELECT 1").fetchone()[0] == 1 for ledger in ledgers)

    assert runner.generation_db.shared_connection is None
    for ledger in ledgers:
        with pytest.raises(sqlite3.ProgrammingError):
            ledger._connection.execute("SELECT 1")

    # Exception exit also closes shared DB and all 16 ledgers.
    cohorts2 = build_default_cohorts(tmp_path / "state_exc", use_llm=False)
    ledgers2: list[PortfolioLedger] = []
    with pytest.raises(RuntimeError, match="boom"):
        with DailyRunner(
            cohorts2,
            DEFAULT_GENERATION_CONFIG,
            generation_id="gen_cm_exc",
            generation_commit="c" * 40,
            state_dir=tmp_path / "state_exc",
            strategies=[],
        ) as runner2:
            ledgers2 = [book.ledger for book in runner2.cohorts]
            raise RuntimeError("boom")

    assert runner2.generation_db.shared_connection is None
    for ledger in ledgers2:
        with pytest.raises(sqlite3.ProgrammingError):
            ledger._connection.execute("SELECT 1")


def test_llm_analyzer_multithread_analysis_result_concurrency(monkeypatch):
    from tradingagents.strategies.llm_utils import GeminiClient

    workers = 16
    analyzer = LLMAnalyzer(DEFAULT_GENERATION_CONFIG)
    client = GeminiClient(api_key="offline-key", base_url="https://offline.invalid/v1beta")
    analyzer._client = client
    assert not hasattr(analyzer, "last_call_provenance")
    assert not hasattr(analyzer, "last_call_failure")
    assert not hasattr(analyzer, "fork_for_parallel")

    barrier = Barrier(workers)

    def concurrent_direct(c, *, model, system, prompt, max_tokens, temperature, effort, provenance=None, timeout=120.0, http_client=None):
        assert c is client
        barrier.wait(5)
        marker = "T" + str(hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:8])
        m = re.search(r"\bTK(\d+)\b", prompt)
        assert m is not None
        idx_num = int(m.group(1))
        ticker = f"TK{idx_num}"
        if provenance is not None:
            provenance["response_id"] = f"{ticker}:{model}:{marker}"
        return json.dumps(
            {
                "direction": "long" if idx_num % 2 == 0 else "short",
                "conviction": 0.75,
                "rationale": f"Verified {ticker} on {model}",
            }
        )

    monkeypatch.setattr("tradingagents.strategies.llm_utils._call_gemini_direct", concurrent_direct)

    def run_one(idx: int) -> tuple[int, AnalysisResult]:
        ticker = f"TK{idx}"
        with model_budget(time.monotonic() + 30):
            if idx % 2 == 0:
                res = analyzer.analyze_supply_chain(f"Headline {ticker}", f"Summary {ticker}", ticker, [])
            else:
                res = analyzer.analyze_commodity_macro(ticker=ticker, commodity_name="Gold", cot_context={}, macro_context={})
        return idx, res

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_one, range(workers)))
        for idx, res in results:
            ticker = f"TK{idx}"
            expected_model = "gemini-4-neon" if idx % 2 == 0 else "gemini-4-hydrogen"
            expected_dir = "long" if idx % 2 == 0 else "short"
            assert isinstance(res, AnalysisResult)
            assert res.failure == ""
            assert res.payload["direction"] == expected_dir
            assert f"Verified {ticker} on {expected_model}" == res.payload["rationale"]
            assert res.provenance["configured_model"] == expected_model
            assert res.provenance["response_id"].startswith(f"{ticker}:{expected_model}:")
    finally:
        client.close()
