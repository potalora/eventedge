"""Regression tests for v3/v2 read-only compat, Decimal exactness, T+1 trim, runner lifecycle, and thread-safe LLMAnalyzer."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib, json, re, sqlite3, time
from threading import Barrier
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import ConfigValidationError, LEGACY_READONLY_CONFIG_KEYS, SIZE_PROFILES, build_default_cohorts, read_generation_config_bytes
from tradingagents.strategies.execution import CorporateAction, Fill, MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult, LLMAnalyzer
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.runtime_deadline import model_budget
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig, PortfolioRiskContext
from tradingagents.strategies.trading_calendar import next_session, session_close, session_open

UTC = timezone.utc


def test_frozen_v3_retired_keys_load_readonly_and_v2_db_rejected(tmp_path):
    base = DEFAULT_GENERATION_CONFIG.to_dict()
    legacy = {
        **base, "prediction_market_enrichment": False, "search_mode": "push", "pull_max_calls": 6,
        "cohort_layout": "matrix", "isolated_horizon": "3m",
        "finnhub_reliability": {**base["finnhub_reliability"], "rate_delay_s": 0.25},
    }
    cfg_path = tmp_path / "frozen-v3-legacy.json"
    cfg_bytes = json.dumps(legacy, indent=2).encode("utf-8")
    cfg_path.write_bytes(cfg_bytes)
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    assert set(LEGACY_READONLY_CONFIG_KEYS) >= {"prediction_market_enrichment", "search_mode", "pull_max_calls", "cohort_layout", "isolated_horizon", "rate_delay_s"}
    _, cfg, actual_sha = read_generation_config_bytes(cfg_path, expected_file_sha256=cfg_sha, allow_legacy_keys=True)
    assert cfg.bounded_model == DEFAULT_GENERATION_CONFIG.bounded_model and actual_sha == cfg_sha
    with pytest.raises(ConfigValidationError):
        read_generation_config_bytes(cfg_path, allow_legacy_keys=False)

    db_path = tmp_path / GENERATION_DB_FILENAME
    GenerationDB(db_path, shared_connection=True).close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE schema_metadata SET metadata_value = '2' WHERE metadata_key = 'schema_version'")
        conn.commit()
    for call, msg in ((lambda: GenerationDB.open_readonly(db_path), "schema_version: 2"), (lambda: GenerationDB(db_path), "v3"), (lambda: PortfolioLedger(db_path, "horizon_30d_size_100k", Decimal("100000")), "v3")):
        with pytest.raises(ValueError, match=msg):
            call()


def test_decimal_accounting_summary_zero_float_drift_with_fractional_costs_and_dividends(tmp_path):
    ledger = PortfolioLedger(tmp_path / "decimal_exact.db", "decimal_cohort", Decimal("10000"))
    try:
        mon = date(2026, 3, 30)
        tue, wed = next_session(mon), next_session(next_session(mon))
        cutoff, tue_c, wed_c = session_close(mon), session_close(tue), session_close(wed)

        ledger.record_signal(SignalRecord("sig-dec", "ep1", "pol1", "ev-dec", "earnings_call", "AAPL", "long", cutoff, cutoff, mon, Decimal("100"), cutoff, "hash-dec"))
        buy = OrderIntent("int-buy", ("sig-dec",), "decimal_cohort", "buy", 10, cutoff, tue, "next_session_open", "pending", None, None)
        ledger.stage_intent(buy)
        ledger.apply_fill(buy, Fill("fill-buy", "int-buy", "buy", tue, session_open(tue), cutoff, Decimal("100.10"), Decimal("100.10"), 10, Decimal("0.10"), Decimal("0.20"), Decimal("0.05")))

        div = CorporateAction("div-dec", "AAPL", tue, "cash_dividend", None, Decimal("1.234"), "alpaca-corporate-actions-v1", tue_c, True, payment_date=wed, payment_source="alpaca-corporate-actions-v1", payment_reference="pay-ref", payment_observed_at=tue_c)
        ledger.apply_corporate_actions(tue, [div], tue_c)
        ledger.settle_dividends(wed, wed_c)

        sell = OrderIntent("int-sell", ("sig-dec",), "decimal_cohort", "sell", 10, tue_c, wed, "next_session_open", "pending", None, None)
        ledger.stage_exit_intent(sell, ((str(ledger.open_exit_positions()[0]["lot_id"]), 10),))
        ledger.apply_fill(sell, Fill("fill-sell", "int-sell", "sell", wed, session_open(wed), wed_c, Decimal("100.40"), Decimal("100.40"), 10, Decimal("0.20"), Decimal("0.10"), Decimal("0.05")))

        ledger.record_signal(SignalRecord("sig-short-dec", "ep1", "pol1", "ev-short-dec", "earnings_call", "MSFT", "short", cutoff, cutoff, mon, Decimal("100"), cutoff, "hash-short-dec"))
        short = OrderIntent("int-short", ("sig-short-dec",), "decimal_cohort", "short", 10, cutoff, tue, "next_session_open", "pending", None, None)
        ledger.stage_intent(short)
        ledger.apply_fill(short, Fill("fill-short", "int-short", "short", tue, session_open(tue), cutoff, Decimal("100.00"), Decimal("100.00"), 10, Decimal("0"), Decimal("0"), Decimal("0")), borrow_rate=Decimal("0.0365"))
        for day, ts, rate in ((tue, tue_c, "0.0365"), (wed, wed_c, "0.0730")):
            ledger.accrue_borrow(day, {"MSFT": MarketBar("MSFT", day, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), "alpaca-sip-1d-raw", ts, False)}, {"MSFT": Decimal(rate)}, ts)

        s = ledger._accounting_summary()
        assert all(isinstance(v, Decimal) for v in s.values())
        assert (s["slippage_cost"], s["commission_cost"], s["other_fees"], s["borrow_cost"], s["financing_cost"], s["dividend_cash"], s["realized_pnl"]) == (
            Decimal("0.30"), Decimal("0.30"), Decimal("0.10"), Decimal("0.30"), Decimal("0"), Decimal("12.34"), Decimal("3.00"),
        )
        expected_cash = Decimal("10000") - Decimal("1001.00") - Decimal("0.25") + Decimal("12.34") + Decimal("1004.00") - Decimal("0.15") + Decimal("1000.00") - Decimal("0.30")
        assert s["cash"] == expected_cash and ledger.account_state().cash == expected_cash
    finally:
        ledger.close()


def test_t1_open_gap_trim_and_excessive_gap_reject_parity(tmp_path):
    cfg = replace(DEFAULT_GENERATION_CONFIG, total_capital=5000.0, portfolio_policy=replace(DEFAULT_GENERATION_CONFIG.portfolio_policy, max_open_chase_pct=0.05))
    pol_cfg = PortfolioPolicyConfig.from_size_profile(replace(SIZE_PROFILES["5k"], max_position_pct=0.20), cfg.portfolio_policy)
    fri, mon = date(2026, 7, 31), next_session(date(2026, 7, 31))
    dec_at, exec_at = datetime(2026, 7, 31, 19, 30, tzinfo=UTC), datetime(2026, 8, 3, 22, tzinfo=UTC)

    def _run(name: str, tk: str, op: str, hi: str, lo: str, cl: str):
        l = PortfolioLedger(tmp_path / f"{name}.db", f"{name}_book", Decimal("5000"))
        try:
            bridge = ExecutionBridge(cfg, ledger=l)
            sig = SignalRecord(f"sig-{tk}", "ep1", "pol1", f"ev-{tk}", "earnings_call", tk, "long", datetime(2026, 7, 31, 19, tzinfo=UTC), dec_at, fri, Decimal("100"), dec_at, f"h-{tk}")
            l.record_signal(sig)
            rec = TradeRecommendation(tk, "long", 0.20, 0.85, "beat", ["earnings_call"])
            ctx = PortfolioRiskContext(5000.0, 5000.0, (), (), {tk: "Technology"}, {tk: 0.15}, {}, {}, {}, 0.0, frozenset(), pol_cfg)
            intent = bridge.stage_intent(rec, (sig,), l.account_state(), dec_at, mon)
            assert intent.requested_qty == 10
            res = bridge.execute_due_intent(intent, MarketBar(tk, mon, Decimal(op), Decimal(hi), Decimal(lo), Decimal(cl), "fixture", exec_at, False), l.account_state(), {"processing_at": exec_at, "opening_prices": {tk: Decimal(op)}, "portfolio_context": ctx, "recommendation": rec}, PaperCostModel())
            return res, l.account_state(), l.read_fills()
        finally:
            l.close()

    res, acct, _ = _run("trim", "AAPL", "103", "105", "102", "104")
    assert res.status == "filled" and res.fill is not None and res.fill.quantity == 9 and "trimmed_at_open:requested=10,filled=9" in res.reason
    assert acct.cash == Decimal("5000") - (res.fill.fill_price * 9 + res.fill.commission + res.fill.other_fees)

    res2, _, fills2 = _run("reject", "MSFT", "107", "108", "106", "107.5")
    assert res2.status == "rejected" and "max_open_chase_pct" in res2.reason and fills2 == []


def test_daily_runner_context_manager_closes_shared_db_and_all_16_ledgers(tmp_path):
    for label, commit, boom in (("state", "b" * 40, False), ("state_exc", "c" * 40, True)):
        cohorts = build_default_cohorts(tmp_path / label, use_llm=False)
        assert len(cohorts) == 16
        ledgers, ref = [], []

        def _enter():
            with DailyRunner(cohorts, DEFAULT_GENERATION_CONFIG, generation_id=f"gen_{label}", generation_commit=commit, state_dir=tmp_path / label, strategies=[]) as r:
                ref.append(r)
                assert len(r.cohorts) == 16 and r.generation_db.shared_connection is not None
                ledgers.extend(b.ledger for b in r.cohorts)
                assert all(l._connection.execute("SELECT 1").fetchone()[0] == 1 for l in ledgers)
                if boom:
                    raise RuntimeError("boom")

        if boom:
            with pytest.raises(RuntimeError, match="boom"):
                _enter()
        else:
            _enter()
        assert ref[0].generation_db.shared_connection is None
        for l in ledgers:
            with pytest.raises(sqlite3.ProgrammingError):
                l._connection.execute("SELECT 1")


def test_llm_analyzer_multithread_analysis_result_concurrency(monkeypatch):
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient

    workers = 16
    analyzer = LLMAnalyzer(DEFAULT_GENERATION_CONFIG)
    client = GeminiClient(api_key="offline-key", base_url="https://offline.invalid/v1beta")
    analyzer._client = client
    assert all(not hasattr(analyzer, attr) for attr in ("last_call_provenance", "last_call_failure", "fork_for_parallel"))
    barrier = Barrier(workers)

    def concurrent_direct(c, *, model, system, prompt, max_tokens, temperature, effort, provenance=None, timeout=120.0, http_client=None):
        assert c is client
        barrier.wait(5)
        m = re.search(r"\bTK(\d+)\b", prompt)
        assert m is not None
        idx_num, tk = int(m.group(1)), f"TK{m.group(1)}"
        if provenance is not None:
            provenance["response_id"] = f"{tk}:{model}:T{hashlib.sha256(prompt.encode()).hexdigest()[:8]}"
        return json.dumps({"direction": "long" if idx_num % 2 == 0 else "short", "conviction": 0.75, "rationale": f"Verified {tk} on {model}"})

    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", concurrent_direct)

    def run_one(idx: int) -> tuple[int, AnalysisResult]:
        with model_budget(time.monotonic() + 30):
            if idx % 2 == 0:
                return idx, analyzer.analyze_supply_chain(f"Headline TK{idx}", f"Summary TK{idx}", f"TK{idx}", [])
            return idx, analyzer.analyze_commodity_macro(ticker=f"TK{idx}", commodity_name="Gold", cot_context={}, macro_context={})

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, res in pool.map(run_one, range(workers)):
                exp_model = "gemini-4-neon" if idx % 2 == 0 else "gemini-4-hydrogen"
                assert isinstance(res, AnalysisResult) and res.failure == ""
                assert res.payload["direction"] == ("long" if idx % 2 == 0 else "short")
                assert res.payload["rationale"] == f"Verified TK{idx} on {exp_model}"
                assert res.provenance["configured_model"] == exp_model and res.provenance["response_id"].startswith(f"TK{idx}:{exp_model}:")
    finally:
        client.close()
