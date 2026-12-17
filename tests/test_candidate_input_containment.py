"""Offline end-to-end containment at the shared DAILY staging boundary."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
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


@pytest.mark.parametrize("miss", ["missing", "stale", "gap", "bad_close", "provider_error"])
def test_isolated_disposable_history_miss_does_not_hold_16_books(tmp_path, monkeypatch, miss):
    bad = _history(.031)
    if miss in {"missing", "provider_error"}:
        bad = bad.iloc[:0]
    elif miss == "stale":
        bad = _invalid_pending_history("stale")
    elif miss == "gap":
        bad = _invalid_pending_history("missing_middle")
    else:
        bad.iloc[-5, 0] = 0
    staged = {}
    orchestrator, results, calls = _run_staging_matrix(
        tmp_path, monkeypatch,
        {"OPEN": _history(.021), "PENDING": _history(.027), "NCL": _history(.033), "UI": bad},
        signal_tickers=("NCL", "UI"), stage_observations=staged,
        fetch_error=SourceFetchError("fixture symbol failure", reason_code="invalid_response",
                                     failed_operations={"UI": "invalid_response"})
        if miss == "provider_error" else None,
    )
    try:
        issues = orchestrator._metric_store.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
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
            assert set(_observed_intent_volatility(cohort)) == {"OPEN", "PENDING", "NCL"}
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


@pytest.mark.parametrize("leak", ["signal", "governed_scope", "provider_wide"])
def test_unproven_exclusion_fails_before_any_book_is_staged(tmp_path, monkeypatch, leak):
    original = DailyRunner._run_candidate_volatility_validation
    def damage_exclusion(self, state):
        early = original(self, state)
        if early is not None:
            return early
        if leak == "signal":
            # Simulate a regression in filtering, not a provider miss.
            state.horizon_signals["3m"][0].append(
                {
                    "ticker": "UI",
                    "direction": "long",
                    "score": 2.0,
                    "strategy": "fixture_strategy",
                    "metadata": {"event_key": "event-ui", "observed_at": "2026-07-31T19:30:00+00:00"},
                }
            )
        elif leak == "provider_wide":
            state.shared_data["yfinance"]["error"] = "provider-wide outage"
        else:
            state.cohort_scopes["protected"] = ("UI",)
        return None
    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", damage_exclusion)
    staged = {}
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
        original = DailyRunner._run_candidate_reference_validation
        def fixed_clock(self, state):
            state.processed_at = datetime(2026, 7, 31, 21, tzinfo=timezone.utc)
            return original(self, state)
        monkeypatch.setattr(DailyRunner, "_run_candidate_reference_validation", fixed_clock)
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
        issues = orchestrator._metric_store.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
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
