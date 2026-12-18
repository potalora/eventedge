"""Consolidated regression tests for orchestration, CLI, operational reports, and Phase-3B volatility containment."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from test_shared_policy_volatility_evidence import SESSION, _history, _invalid_pending_history, _run_staging_matrix
from tests.helpers.pipeline_harness import make_market_bar
from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies import trading_calendar
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.config import CohortConfig
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import current_provider_deadline
from tradingagents.strategies.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration import daily_pipeline, data_acquisition, staging_core as _sc
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, _enrichment_failures
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import (
    EXPECTED_COHORTS, build_operational_report, read_generation_session_status, render_operational_report,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.trading import portfolio_policy as pp_mod
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading_calendar import next_session, session_close

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


def _insert(conn: sqlite3.Connection, table: str, **values) -> None:
    for col in conn.execute(f"PRAGMA table_info({table})"):
        if col[3] and col[4] is None and col[1] not in values:
            values[col[1]] = 0 if "INT" in col[2] else "0"
    conn.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


def _seed_v3_db(tmp_path: Path, *, session: str = "2026-10-14", epoch_id: str = "epoch_open", health_horizons: tuple[str, ...] = ("30d", "3m", "6m", "1y")) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    state = repo / "data" / "generations" / "gen_001"
    state.mkdir(parents=True)
    (state.parent / "manifest.json").write_text(json.dumps({"generations": [{"gen_id": "gen_001", "git_commit": "a" * 40, "git_branch": "main", "worktree_path": "", "state_dir": str(state), "created_at": f"{session}T00:00:00+00:00", "status": "active", "description": "orch", "run_history": []}]}), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    with sqlite3.connect(db_path) as conn:
        _insert(conn, "metric_epochs", epoch_id=epoch_id, generation_id="gen_001", schema_version=2, status="open", start_session=session, payload_json=json.dumps({"epoch_id": epoch_id, "status": "open"}))
        for cid in CANONICAL_COHORTS:
            _insert(conn, "session_runs", session_run_id=f"sr:{cid}", cohort_id=cid, session=session, valid=1, invalid_reason="", started_at=f"{session}T21:00:00+00:00", completed_at=f"{session}T21:05:00+00:00")
            _insert(conn, "account_snapshots", snapshot_id=f"snap:{cid}", cohort_id=cid, epoch_id=epoch_id, session=session, valid=1, invalid_reason="", net_equity="10000", cash="10000", realized_pnl="0", unrealized_pnl="0")
            _insert(conn, "staging_runs", staging_run_id=f"st:{cid}", cohort_id=cid, session=session, epoch_id=epoch_id, policy_id=f"foundation-{cid.split('_')[1]}", completed_at=f"{session}T21:10:00+00:00")
        for horizon in health_horizons:
            pid = f"foundation-{horizon}"
            for strat in sorted(ACTIVE_STRATEGY_NAMES):
                _insert(conn, "strategy_health", health_id=f"h:{pid}:{strat}", epoch_id=epoch_id, session=session, strategy=strat, status="legitimate_no_event", payload_json=json.dumps({"policy_id": pid, "strategy": strat, "status": "legitimate_no_event", "evidence": {}}))
    return repo, state


def test_cli_run_fails_closed_exit_1_on_incomplete_outcome(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "incomplete test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    state_dir = Path(GenerationManager(repo).get_generation("gen_001").state_dir)

    class _PartialStageRunner:
        def __init__(self, *_a, **_kw): pass
        def __enter__(self): return self
        def __exit__(self, *_a): pass
        def run_daily(self, trading_date: str):
            with GenerationDB(state_dir / GENERATION_DB_FILENAME).transaction(immediate=True) as conn:
                _insert(conn, "metric_epochs", epoch_id="ep1", generation_id="gen_001", schema_version=2, status="open", start_session=trading_date, payload_json="{}")
                for idx, cid in enumerate(CANONICAL_COHORTS):
                    _insert(conn, "session_runs", session_run_id=f"sr:{cid}", cohort_id=cid, session=trading_date, valid=1, invalid_reason="", started_at=trading_date, completed_at=trading_date)
                    _insert(conn, "account_snapshots", snapshot_id=f"snap:{cid}", cohort_id=cid, epoch_id="ep1", session=trading_date, valuation_at=trading_date, cash="10000", net_equity="10000", high_water_mark="10000", valid=1, invalid_reason="")
                    if idx < 12:
                        _insert(conn, "staging_runs", staging_run_id=f"st:{cid}", cohort_id=cid, session=trading_date, epoch_id="ep1", policy_id=f"foundation-{cid.split('_')[1]}", completed_at=trading_date, post_state_digest="")
            return {}

    monkeypatch.setattr(cli, "DailyRunner", _PartialStageRunner)
    rc = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14", "--incomplete-retry-delay-s", "0"])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and "incomplete" in cap.err and "4/16 cohorts unstaged" in cap.err


def test_post_cutoff_late_signals_and_enrichment_budget_and_horizon_sharing(tmp_path: Path, monkeypatch) -> None:
    assert _enrichment_failures({"errors": {"yfinance_profile": {"AAPL": {"reason_code": "timeout"}}, "openbb": {"status": "unavailable", "reason_code": "transport_error"}}}) == [
        {"operation": "openbb", "symbol": None, "reason_code": "transport_error"},
        {"operation": "yfinance_profile", "symbol": "AAPL", "reason_code": "timeout"},
    ]

    session = date(2026, 8, 3)
    cutoff = session_close(session)
    timely_ts, late_ts, bar_time = (cutoff - timedelta(minutes=30)).isoformat(), (cutoff + timedelta(minutes=30)).isoformat(), cutoff + timedelta(minutes=20)
    cfg = replace(DEFAULT_GENERATION_CONFIG, total_capital=50_000.0, enabled_strategies=("earnings_call", "supply_chain"))
    seen_committee: list[list[dict]] = []
    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", lambda self, *, horizon, signals, regime, enrichment, model_coverage: (seen_committee.append(list(signals)) or []))

    runner = DailyRunner([CohortConfig("horizon_30d_size_50k", str(tmp_path / "p1"), "30d", "50k", use_llm=False)], cfg, generation_id="gen_test", generation_commit="a" * 40, state_dir=tmp_path / "p1")
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        bars = {"AAPL": make_market_bar("AAPL", session, fetched_at=bar_time), "MSFT": make_market_bar("MSFT", session, fetched_at=bar_time)}
        book.ledger.record_marks(session, bars, bar_time, persist_all=True)
        book.marked_account = book.ledger.snapshot_account(session, epoch.epoch_id, bar_time)
        book.ledger.record_session_complete(session, bar_time)

        act, non_act = _sc.partition_signals_by_cutoff([
            {"ticker": "AAPL", "direction": "long", "score": 1.5, "strategy": "earnings_call", "metadata": {"year": 2026, "quarter": 3, "report_date": session.isoformat(), "published_at": timely_ts, "observed_at": timely_ts, "eps_surprise_pct": 10.0, "llm_analysis": {"conviction": 0.75}}},
            {"ticker": "AAPL", "direction": "long", "score": 2.0, "strategy": "supply_chain", "metadata": {"article_id": "sc-a", "published_at": late_ts, "observed_at": late_ts, "llm_analysis": {"conviction": 0.95}}},
            {"ticker": "MSFT", "direction": "long", "score": 1.8, "strategy": "supply_chain", "metadata": {"article_id": "sc-m", "published_at": late_ts, "observed_at": late_ts, "llm_analysis": {"conviction": 0.90}}},
        ], cutoff, [(book.config.allowed_strategies, False, False, book.size_profile)])
        h_sigs = {"30d": (act, {"overall_regime": "normal"}, [])}
        observed_dl: dict[str, float | None] = {}
        monkeypatch.setattr(runner, "_fetch_enrichment", lambda _s, **_k: (observed_dl.update({"enrichment": current_provider_deadline("enrichment"), "openbb": current_provider_deadline("openbb")}) or {}))
        enrichment, by_book = runner._run_phase4a_enrichment_and_committee(session, epoch.epoch_id, h_sigs, time.monotonic() + 30.0, {"complete": True}, {}, {})
        assert observed_dl["enrichment"] is not None and observed_dl["openbb"] is None
        runner._commit_staging_tx2(session=session, epoch_id=epoch.epoch_id, governed_bars=bars, candidate_bars={}, bar_quarantines=[], shared_data={}, horizon_signals=h_sigs, horizon_non_actionable={"30d": non_act}, vol_evidence={"AAPL": 0.25, "MSFT": 0.25}, enrichment=enrichment, committee_by_book=by_book, model_coverage={"complete": True}, prior_any={}, prior_timely={}, pending_issues=(), pending_cohorts={}, pending_skips={})
        assert len(seen_committee) == 1 and [(s["ticker"], s["strategy"]) for s in seen_committee[0]] == [("AAPL", "earnings_call")]
        pending = {(rec.ticker, rec.strategy) for rec, _, _ in book.ledger.read_pending_cutoff_late_signals(epoch.epoch_id, book.policy_id, next_session(session))}
        assert {("AAPL", "supply_chain"), ("MSFT", "supply_chain")} <= pending
    finally:
        runner.close()

    # One committee call per horizon across 4 size tiers + single shared DataAcquisitionService & GenerationDB
    calls: list[str] = []
    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", lambda self, *, horizon, signals, regime, enrichment=None, model_coverage=None: (calls.append(horizon) or [TradeRecommendation("MSFT", "long", 0.0, 0.80, "beat", ["earnings_call"])]), raising=False)
    cohorts = [CohortConfig(f"horizon_{h}_size_{s}", str(tmp_path / "p2" / f"horizon_{h}_size_{s}"), h, s, use_llm=(s != "5k")) for h in ("30d", "3m") for s in ("5k", "10k", "50k", "100k")]
    r2 = DailyRunner(cohorts, DEFAULT_GENERATION_CONFIG, generation_id="gen_003", generation_commit="a" * 40, state_dir=tmp_path / "p2", price_source=MagicMock(), strategies=[])
    try:
        assert isinstance(r2.data_acquisition, DataAcquisitionService) and len({id(c.ledger.db) for c in r2.cohorts}) == 1
        monkeypatch.setattr(r2, "_fetch_enrichment", lambda _s: {})
        _, bb = r2._run_phase4a_enrichment_and_committee(date(2026, 8, 10), "ep1", {h: ([{"ticker": "MSFT", "strategy": "earnings_call", "direction": "long", "score": 0.8}], {}, []) for h in ("30d", "3m")}, time.monotonic() + 60.0, {"complete": True}, {}, {})
        # ST-M3: 5k (use_llm=False) is grouped separately from 10k/50k/100k (use_llm=True) per horizon.
        assert calls == ["30d", "30d", "3m", "3m"] and len(bb) == 8 and all(len(recs) == 1 and recs[0].ticker == "MSFT" for recs, _ in bb.values())
    finally:
        r2.close()


def test_operational_report_and_tier2_circuit_breaker(tmp_path: Path) -> None:
    session = "2026-10-14"
    repo, state = _seed_v3_db(tmp_path / "full", session=session, epoch_id="ep_open")
    db_path = state / GENERATION_DB_FILENAME
    c0, c1 = EXPECTED_COHORTS[0], EXPECTED_COHORTS[1]
    with sqlite3.connect(db_path) as conn:
        _insert(conn, "metric_epochs", epoch_id="ep_zzz_closed", generation_id="gen_001", schema_version=2, status="closed", start_session=session, payload_json=json.dumps({"epoch_id": "ep_zzz_closed", "status": "closed"}))
        _insert(conn, "candidate_input_issues", issue_id="candidate_input_issue_" + "a" * 32, epoch_id="ep_open", session=session, dependency_kind="volatility_history", ticker="UI", payload_json=json.dumps({"reason_code": "insufficient_history", "detail": "20 < 60"}), created_at=f"{session}T21:00:00+00:00")
        _insert(conn, "order_intents", intent_id="t1-p", cohort_id=c0, side="buy", requested_qty=5, created_at=f"{session}T21:10:00+00:00", eligible_session="2026-10-15", price_rule="next_session_open", status="pending")
        _insert(conn, "order_intents", intent_id="old-st", cohort_id=c0, side="sell", requested_qty=5, created_at="2026-10-12T21:10:00+00:00", eligible_session="2026-10-13", price_rule="resting_stop", status="pending")
        _insert(conn, "order_intents", intent_id="fut-p", cohort_id=c0, side="buy", requested_qty=5, created_at="2026-10-15T21:10:00+00:00", eligible_session="2026-10-16", price_rule="next_session_open", status="pending")
        for idx, st in enumerate(("filled", "cancelled", "rejected", "expired")):
            _insert(conn, "order_intents", intent_id=f"b-{idx}", cohort_id=c0, side="buy", requested_qty=5, created_at=f"{session}T15:00:00+00:00", eligible_session=session, price_rule="next_session_open", status=st)

    rep = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep["epoch_id"] == "ep_open" and rep["outcome"] == "clean" and rep["input_coverage_valid"] is True
    assert len(rep["candidate_input_issues"][0]["affected_cohorts"]) == 16 and "16 affected books" in render_operational_report(rep)
    assert rep["cohorts"][c0]["order_intents"] == {"pending": 2, "filled": 1, "cancelled": 1, "rejected": 1, "expired": 1, "total": 6}
    assert rep["cohorts"][c1]["order_intents"] == {"pending": 0, "filled": 0, "cancelled": 0, "rejected": 0, "expired": 0, "total": 0}
    assert read_generation_session_status(db_path, "gen_001")["epoch_id"] == "ep_open"

    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM strategy_health WHERE health_id = 'h:foundation-30d:weather_ag'")
    rep_m = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep_m["input_coverage_valid"] is False and rep_m["outcome"] == "degraded"
    assert any(f["policy_id"] == "foundation-30d" and f["strategy"] == "weather_ag" and f["status"] == "missing_health" for f in rep_m["source_health_failures"])

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE account_snapshots SET valid = 0, invalid_reason = 'stale mark' WHERE cohort_id = ?", (c0,))
    rep_s = build_operational_report(repo, "gen_001", session, state_dir=state)
    assert rep_s["outcome"] == "failed" and rep_s["cohorts"][c0]["invalid_reason"] == "stale mark"

    repo0, state0 = _seed_v3_db(tmp_path / "zero_h", health_horizons=())
    rep0 = build_operational_report(repo0, "gen_001", session, state_dir=state0)
    assert rep0["input_coverage_valid"] is False and rep0["outcome"] == "degraded" and len(rep0["source_health_failures"]) == 20

    # Tier-2 circuit breaker isolates failed source to dependent strategy only
    class _Good:
        name, data_sources = "govt_contracts", ["usaspending"]
        def get_default_params(self, horizon="30d"): return {}
        def screen(self, data, trading_date, params): return [Candidate("LMT", trading_date, "long", 0.82, metadata={"thesis": "DoD"}, event_key="award-1")]
    class _Affected:
        name, data_sources = "weather_ag", ["noaa", "usda", "drought_monitor", "yfinance"]
        def get_default_params(self, horizon="30d"): return {}
        def screen(self, data, trading_date, params): raise AssertionError("must be circuit-broken")

    reg = SimpleNamespace(available_sources=lambda: ["usaspending", "noaa", "usda", "drought_monitor", "yfinance"], get=lambda _n: None)
    runner = DailyRunner([], DEFAULT_GENERATION_CONFIG, generation_id="gen_003", generation_commit="a" * 40, state_dir=tmp_path / "cb", data_acquisition=DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=reg), strategies=[])
    try:
        runner.strategies, runner._active_strategy_names, runner._epoch_id = [_Good(), _Affected()], frozenset({"govt_contracts", "weather_ag"}), "ep1"
        sigs, regime, health = runner._screen_for_horizon({"usaspending": {"data": {"contracts": [{"award_id": "A1"}]}}, "noaa": {"error": "503", "_coverage": {"status": "unavailable"}}, "usda": {"crop_progress": {}}, "drought_monitor": {"composite_score": 1.0, "states": {}}, "yfinance": {"prices": {}, "vix": pd.DataFrame()}, "yfinance_profile": {"error": "timeout"}}, "2026-08-10", "30d")
        by_s = {r.strategy: r for r in health}
        assert by_s["weather_ag"].status == "data_failure" and by_s["weather_ag"].evidence["failed_sources"] == ["noaa"]
        assert by_s["govt_contracts"].status == "signals" and [s["ticker"] for s in sigs] == ["LMT"]
        assert regime["strategy_circuit_breaker"]["govt_contracts"]["available"] and not regime["strategy_circuit_breaker"]["weather_ag"]["available"]
    finally:
        runner.close()


def test_phase3b_candidate_volatility_containment_and_outage_fail_closed(tmp_path: Path, monkeypatch) -> None:
    ipo_short = _history(0.031).tail(15)
    fmc_payload = DataAcquisitionService({}, price_source=SimpleNamespace(fetch_close_history=lambda tks, s, e, *, adjustment="split": CloseHistoryResult(closes={t: _history(0.025) for t in tks if t != "FMC"}, missing=["FMC"], provider_outage=False))).fetch_yfinance_data("2026-01-01", SESSION.isoformat())

    def _run_case(name: str, *, yf_override=None, cache_update=None, clear_cache: bool = False, **kw):
        orig = DailyRunner._run_phase3b_candidate_volatility
        if yf_override is not None or cache_update is not None or clear_cache:
            def _wrap(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips):
                if yf_override is not None:
                    shared_data = {**shared_data, "yfinance": {**shared_data.get("yfinance", {}), **yf_override}}
                if clear_cache: self.data_acquisition.price_cache.clear()
                if cache_update: self.data_acquisition.price_cache.update(cache_update)
                return orig(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips)
            monkeypatch.setattr(DailyRunner, "_run_phase3b_candidate_volatility", _wrap)
        staged: dict = {}
        try:
            owner, results, _ = _run_staging_matrix(tmp_path / name, monkeypatch, stage_observations=staged, **kw)
            issues = owner.generation_db.read_candidate_input_issues(owner._epoch_id, SESSION)
            owner.close()
            return results, staged, issues
        finally:
            monkeypatch.setattr(DailyRunner, "_run_phase3b_candidate_volatility", orig)

    # Clean / isolated-quarantine passing cases
    r1, s1, i1 = _run_case("vix_ok", yf_override={"error": "Yahoo VIX history failed: provider_error"}, histories={"NCL": _history(0.033), "UI": _history(0.031)}, signal_tickers=("UI", "NCL"), open_tickers=(), pending_tickers=())
    assert len(s1) == 16 and all(not r["error"] and r["staging_valid"] for r in r1.values()) and not i1

    r2, s2, i2 = _run_case("ipo_ok", yf_override=dict(fmc_payload), histories={"NEWIPO": ipo_short, "NCL": _history(0.033)}, refetch_histories={"NEWIPO": ipo_short}, signal_tickers=("NEWIPO", "NCL"), open_tickers=(), pending_tickers=())
    assert len(s2) == 16 and all(not r["error"] and r["staging_valid"] and not r["degraded"] for r in r2.values()) and [(i.ticker, i.reason_code) for i in i2] == [("NEWIPO", "insufficient_history")]

    r3, s3, i3 = _run_case("fmc_q", yf_override=dict(fmc_payload), cache_update=fmc_payload["prices"], histories={"NCL": _history(0.033)}, signal_tickers=("FMC", "NCL"), open_tickers=(), pending_tickers=(), price_source=SimpleNamespace(fetch_close_history=lambda tks, *_a, **_k: CloseHistoryResult(closes={"FMC": _invalid_pending_history("duplicate")}, missing=(), provider_outage=False)))
    assert len(s3) == 16 and all(obs["signals"] == ("NCL",) for obs in s3.values()) and [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in i3] == [("FMC", "volatility_history", "invalid_data", "isolated")]

    full_ncl, fetched = _history(0.033), []
    r4, s4, i4 = _run_case("evict", histories={"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": full_ncl.tail(10)}, signal_tickers=("NCL",), open_tickers=("OPEN",), pending_tickers=("PENDING",), price_source=SimpleNamespace(fetch_close_history=lambda tks, *_a, **_k: (fetched.append(list(tks)) or CloseHistoryResult(closes={t: full_ncl for t in tks}, missing=(), provider_outage=False))))
    assert fetched == [["NCL"]] and len(s4) == 16 and all(not r["error"] and r["staging_valid"] and not r["degraded"] for r in r4.values()) and not i4

    r5, s5, i5 = _run_case("inv_data", histories={"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": _history(0.031).iloc[:0]}, signal_tickers=("NCL", "UI"), open_tickers=("OPEN",), pending_tickers=("PENDING",), price_source=SimpleNamespace(fetch_close_history=lambda tks, *_a, **_k: CloseHistoryResult(closes={"UI": _invalid_pending_history("duplicate")}, missing=(), provider_outage=False)))
    assert len(s5) == 16 and [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in i5] == [("UI", "volatility_history", "invalid_data", "isolated")]

    # Fail-closed outage / non-isolated cases
    sip_empty_no_peer = SimpleNamespace(
        fetch_close_history=lambda tks, *_a, **_k: CloseHistoryResult(closes={}, missing=tuple(tks), provider_outage=False)
    )
    for name, kw in (
        ("vix_bad", dict(yf_override={"error": "Yahoo VIX history failed: provider_error"}, histories={"NCL": _history(0.033), "UI": _history(0.031).iloc[:0]}, signal_tickers=("UI", "NCL"), open_tickers=(), pending_tickers=(), price_source=object())),
        ("outage", dict(yf_override={"prices": {}, "prices_outage": True, "error": "Yahoo 503"}, histories={"NEWIPO": ipo_short, "NCL": _history(0.033)}, refetch_histories={"NEWIPO": ipo_short}, signal_tickers=("NEWIPO", "NCL"), open_tickers=(), pending_tickers=(), price_source=object())),
        ("sip_empty_no_peer", dict(histories={"UI": _history(0.031).iloc[:0]}, signal_tickers=("UI",), open_tickers=(), pending_tickers=(), price_source=sip_empty_no_peer)),
        ("fmc_to", dict(yf_override=dict(fmc_payload), cache_update=fmc_payload["prices"], histories={"NCL": _history(0.033)}, signal_tickers=("FMC", "NCL"), open_tickers=(), pending_tickers=(), fetch_error=SourceFetchError("to", reason_code="timeout"))),
        ("fmc_tr", dict(yf_override=dict(fmc_payload), cache_update=fmc_payload["prices"], histories={"NCL": _history(0.033)}, signal_tickers=("FMC", "NCL"), open_tickers=(), pending_tickers=(), fetch_error=SourceFetchError("tr", reason_code="transport_error"))),
        ("noncore", dict(yf_override=dict(fmc_payload), cache_update=fmc_payload["prices"], histories={"NCL": _history(0.033)}, signal_tickers=("ZZZ", "NCL"), open_tickers=(), pending_tickers=(), fetch_error=SourceFetchError("inv", reason_code="invalid_response"))),
        ("partial_peer", dict(yf_override={"prices": {"FMC": _history(0.025)}, "prices_outage": False, "prices_failed_tickers": ["FMC"]}, clear_cache=True, cache_update={"FMC": _history(0.025).tail(10), "NEWIPO": ipo_short}, histories={"NEWIPO": ipo_short}, signal_tickers=("NEWIPO",), open_tickers=(), pending_tickers=(), price_source=object())),
    ):
        rf, sf, _ = _run_case(name, **kw)
        assert not sf and all(r["error"] and not r["staging_valid"] for r in rf.values()), name


def test_dead_symbols_removed_and_zero_broken_orchestration_imports() -> None:
    for mod, attr in (
        (pp_mod, "portfolio_policy_config_document"), (pp_mod, "portfolio_risk_context_document"), (pp_mod, "portfolio_risk_context_from_document"),
        (data_acquisition, "DEFAULT_SUPPLY_CHAIN_TICKERS"), (data_acquisition, "SessionDataStore"), (trading_calendar, "resolve_trading_date"),
        (SessionExecutor, "portfolio_policy_document"), (SessionExecutor, "outcome_tickers"), (daily_pipeline, "MultiStrategyEngine"),
        (DailyRunner, "run_learning_loop"), (DailyRunner, "_compute_strategy_confidence"), (DailyRunner, "_read_strategy_outcomes"),
        (DailyRunner, "_should_trigger_learning_loop"), (DailyRunner, "set_cycle_tracker"),
    ):
        assert not hasattr(mod, attr), f"{mod}.{attr}"
    parser = cli._build_parser()
    for sub in ("run", "start", "retire", "status", "report", "check-sources"):
        for flag in ("--learning", "--reset"):
            with pytest.raises(SystemExit):
                parser.parse_args([sub, flag])
    for dead_script in ("run_generations.py", "run_cohorts.py", "recover_runtime.py"):
        assert not (REPO_ROOT / "scripts" / dead_script).exists()

    broken: list[str] = []
    for py_file in sorted((REPO_ROOT / "tradingagents" / "strategies" / "orchestration").rglob("*.py")):
        rel, pkg_parts = py_file.relative_to(REPO_ROOT), list(py_file.relative_to(REPO_ROOT).with_suffix("").parts)[:-1]
        for node in ast.walk(ast.parse(py_file.read_text(encoding="utf-8"), filename=str(rel))):
            if isinstance(node, ast.Import):
                broken.extend(f"{rel}:{node.lineno} -> {a.name}" for a in node.names if a.name.startswith("tradingagents") and importlib.util.find_spec(a.name) is None)
            elif isinstance(node, ast.ImportFrom):
                target = ".".join(pkg_parts[: len(pkg_parts) - (node.level - 1)] + ([node.module] if node.module else [])) if node.level > 0 else (node.module or "")
                if target.startswith("tradingagents") and importlib.util.find_spec(target) is None:
                    broken.append(f"{rel}:{node.lineno} -> {target}")
    assert broken == [], "\n".join(broken)
