"""Offline end-to-end containment at the shared DAILY staging boundary."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import CandidateBarAttempt, CandidateBarResolution
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _issue_reference,
    count_degraded_cohorts,
    count_failed_cohorts,
)

import pytest

from test_shared_policy_volatility_evidence import (
    SESSION,
    _history,
    _invalid_pending_history,
    _observed_intent_volatility,
    _run_staging_matrix,
)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    import socket
    def blocked(*_args, **_kwargs):
        raise AssertionError("containment tests must remain offline")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.mark.parametrize("miss", ["missing", "stale", "gap", "bad_close", "sip_absent"])
def test_isolated_disposable_history_miss_does_not_hold_16_books(tmp_path, monkeypatch, miss):
    bad = _history(.031)
    ps = None
    calls = []
    if miss in {"missing", "sip_absent"}:
        bad = bad.iloc[:0]
    elif miss == "stale":
        bad = _invalid_pending_history("stale")
    elif miss == "gap":
        bad = _invalid_pending_history("missing_middle")
    else:
        bad.iloc[-5, 0] = 0
    if miss == "sip_absent":
        def _fetch_close_history(tickers, start, end, *, adjustment="split", now=None):
            calls.append((tuple(tickers), start.isoformat(), end.isoformat()))
            return CloseHistoryResult(closes={}, missing=tuple(tickers), provider_outage=False)
        ps = SimpleNamespace(fetch_close_history=_fetch_close_history)
    staged = {}
    orchestrator, results, default_calls = _run_staging_matrix(
        tmp_path, monkeypatch,
        {"OPEN": _history(.021), "PENDING": _history(.027), "NCL": _history(.033), "UI": bad},
        signal_tickers=("NCL", "UI"), stage_observations=staged,
        price_source=ps,
    )
    if miss != "sip_absent":
        calls = default_calls
    try:
        issues = orchestrator.generation_db.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
        assert len(issues) == 1 and issues[0].ticker == "UI"
        assert issues[0].dependency_kind == "volatility_history"
        assert issues[0].reason_code != "insufficient_history"
        assert issues[0].severity == "isolated"
        assert [call[0] for call in calls] == [("UI",)]
        assert len(results) == len(staged) == 16
        assert all(not row["error"] and row["execution_valid"] and row["staging_valid"]
                   and not row["degraded"] and row["candidate_input_issues"] == [_issue_reference(issues[0], sorted(results))]
                   for row in results.values())
        assert all(row == {"signals": ("NCL",), "reference_bars": ("NCL",)} for row in staged.values())
        for cohort in orchestrator.cohorts:
            ledger = cohort.ledger
            assert set(_observed_intent_volatility(cohort)) == {"NCL"}
            assert not any(signal.ticker == "UI" for signal in ledger.read_signals(SESSION, SESSION, epoch_id=orchestrator._epoch_id))
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM order_intents i JOIN intent_signals l ON l.intent_id=i.intent_id "
                "JOIN signals s ON s.signal_id=l.signal_id WHERE s.ticker='UI'"
            ).fetchone()[0] == 0
            assert ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        before = list(calls)
        replay = orchestrator.run_daily(SESSION.isoformat())
        assert calls == before
        assert all(not row["error"] and not row["degraded"] and row["staging_valid"] for row in replay.values())
    finally:
        orchestrator.close()


@pytest.mark.parametrize("leak", ["signal", "provider_wide"])
def test_unproven_exclusion_fails_before_any_book_is_staged(tmp_path, monkeypatch, leak):
    original = DailyRunner._run_phase3b_candidate_volatility
    def damage_exclusion(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips):
        if leak == "provider_wide":
            shared_data = {**shared_data, "yfinance": {**shared_data.get("yfinance", {}), "error": "provider-wide outage"}}
            return original(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips)
        vol, q = original(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips)
        # Simulate a regression where an unproven ticker reaches TX 2 unquarantined.
        horizon_signals["3m"][0].append(
            {
                "ticker": "UNPROVEN_UI",
                "direction": "long",
                "score": 2.0,
                "strategy": "fixture_strategy",
                "metadata": {"event_key": "event-unproven-ui", "observed_at": "2026-07-31T19:30:00+00:00"},
            }
        )
        return vol, q
    monkeypatch.setattr(DailyRunner, "_run_phase3b_candidate_volatility", damage_exclusion)
    staged = {}
    if leak == "signal":
        # Atomic TX 2 rolls back and fails closed on missing volatility evidence.
        with pytest.raises(ValueError, match="missing exact raw reference bar|missing annualized volatility"):
            _run_staging_matrix(
                tmp_path, monkeypatch,
                {"OPEN": _history(.021), "PENDING": _history(.027), "NCL": _history(.033), "UI": _history(.031).iloc[:0]},
                signal_tickers=("NCL", "UI"), stage_observations=staged,
            )
    else:
        orchestrator, results, _ = _run_staging_matrix(
            tmp_path, monkeypatch,
            {"OPEN": _history(.021), "PENDING": _history(.027), "NCL": _history(.033), "UI": _history(.031).iloc[:0]},
            signal_tickers=("NCL", "UI"), stage_observations=staged,
        )
        try:
            assert not staged
            assert all(row["error"] and not row["staging_valid"] for row in results.values())
        finally:
            orchestrator.close()


@pytest.mark.parametrize("error", ["missing daily bar", "stale daily bar"])
@pytest.mark.parametrize("peer_scope", ["batch", "governed"])
def test_isolated_reference_miss_is_recorded_excluded_and_staging_valid(tmp_path, monkeypatch, error, peer_scope):
    if peer_scope == "governed":
        original = DailyRunner._run_phase3a_candidate_bars
        def fixed_clock(self, session, processed_at, governed_bars, horizon_signals, stage_issue, record_skips):
            return original(
                self,
                session,
                datetime(2026, 7, 31, 21, tzinfo=timezone.utc),
                governed_bars,
                horizon_signals,
                stage_issue,
                record_skips,
            )
        monkeypatch.setattr(DailyRunner, "_run_phase3a_candidate_bars", fixed_clock)
    calls = []
    def resolve(tickers, session, processed_at, max_age):
        calls.append(tuple(tickers))
        now = processed_at
        bars, attempts = {}, []
        for ticker in tickers:
            prices = (None,) * 4 if ticker == "UI" else tuple(map(Decimal, ("100", "101", "99", "100")))
            attempts.append(CandidateBarAttempt(ticker, session, 1, "fixture", now, *prices,
                                                error if ticker == "UI" else None))
            if ticker != "UI":
                bars[(ticker, session)] = MarketBar(ticker, session, *prices, "fixture", now, False)
        return CandidateBarResolution(bars, tuple(attempts), frozenset(), frozenset({"UI"}),
                                      local_failures={"UI": "missing_data" if error.startswith("missing") else "stale_data"})
    staged = {}
    orchestrator, results, _ = _run_staging_matrix(
        tmp_path, monkeypatch,
        {"OPEN": _history(.021), "PENDING": _history(.027), "NCL": _history(.033), "UI": _history(.031)},
        signal_tickers=("NCL", "UI"), stage_observations=staged,
        price_source=SimpleNamespace(resolve_candidate_daily_bars=resolve),
        governed_reference_tickers=("NCL",) if peer_scope == "governed" else (),
    )
    try:
        issues = orchestrator.generation_db.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
        assert len(issues) == 1 and issues[0].dependency_kind == "reference_bar"
        assert issues[0].severity == "isolated"
        assert len(results) == len(staged) == 16
        assert all(not row["error"] and row["execution_valid"] and row["staging_valid"]
                   and not row["degraded"] and row["candidate_bar_quarantines"] == ["UI"]
                   and row["candidate_input_issues"] == [_issue_reference(issues[0], sorted(results))] for row in results.values())
        assert all(row == {"signals": ("NCL",), "reference_bars": ("NCL",)} for row in staged.values())
        failed_count, total_cohorts, _ = count_failed_cohorts(results)
        degraded_count, _, _ = count_degraded_cohorts(results)
        assert (failed_count, degraded_count, total_cohorts) == (0, 0, 16)
        if peer_scope == "governed":
            assert calls == [("UI",)]  # No extra request for the healthy governed peer.
        for cohort in orchestrator.cohorts:
            ledger = cohort.ledger
            assert not any(s.ticker == "UI" for s in ledger.read_signals(SESSION, SESSION, epoch_id=orchestrator._epoch_id))
            assert ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM order_intents i JOIN intent_signals l ON l.intent_id=i.intent_id "
                "JOIN signals s ON s.signal_id=l.signal_id WHERE s.ticker='UI'"
            ).fetchone()[0] == 0
        before = list(calls)
        replay = orchestrator.run_daily(SESSION.isoformat())
        assert calls == before
        assert all(not row["error"] and not row["degraded"] and row["staging_valid"] for row in replay.values())
    finally:
        orchestrator.close()
