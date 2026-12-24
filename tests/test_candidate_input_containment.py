"""Offline end-to-end containment at the shared DAILY staging boundary."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import socket
from types import SimpleNamespace

import pytest

from test_shared_policy_volatility_evidence import (
    SESSION,
    _history,
    _invalid_pending_history,
    _observed_intent_volatility,
    _run_staging_matrix,
)
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import CandidateBarAttempt, CandidateBarResolution
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _issue_reference,
    count_degraded_cohorts,
    count_failed_cohorts,
)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def blocked(*_a, **_kw):
        raise AssertionError("containment tests must remain offline")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.mark.parametrize(("miss", "expected_reason"), [
    ("missing", "missing_data"), ("stale", "stale_data"), ("gap", "missing_data"),
    ("duplicate", "invalid_data"), ("out_of_order", "invalid_data"),
    ("bad_close", "invalid_data"), ("sip_absent", "missing_data"),
])
def test_isolated_disposable_history_miss_does_not_hold_16_books(tmp_path, monkeypatch, miss, expected_reason):
    bad = _history(0.031)
    if miss in {"missing", "sip_absent"}:
        bad = bad.iloc[:0]
    elif miss in {"stale", "duplicate", "out_of_order"}:
        bad = _invalid_pending_history(miss)
    elif miss == "gap":
        bad = _invalid_pending_history("missing_middle")
    else:
        bad.iloc[-5, 0] = 0
    calls: list = []
    ps = SimpleNamespace(fetch_close_history=lambda tks, s, e, *, adjustment="split", now=None: (calls.append((tuple(tks), s.isoformat(), e.isoformat())), CloseHistoryResult(closes={}, missing=tuple(tks), provider_outage=False))[1]) if miss == "sip_absent" else None
    staged = {}
    orch, results, default_calls = _run_staging_matrix(tmp_path, monkeypatch, {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": bad}, signal_tickers=("NCL", "UI"), stage_observations=staged, price_source=ps)
    calls = calls if miss == "sip_absent" else default_calls
    try:
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, SESSION)
        assert len(issues) == 1 and (issues[0].ticker, issues[0].dependency_kind, issues[0].reason_code, issues[0].severity) == ("UI", "volatility_history", expected_reason, "isolated")
        assert [c[0] for c in calls] == [("UI",)] and len(results) == len(staged) == 16
        expected_ref = [_issue_reference(issues[0], sorted(results))]
        assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] and not r["degraded"] and r["candidate_input_issues"] == expected_ref for r in results.values())
        assert all(v == {"signals": ("NCL",), "reference_bars": ("NCL",)} for v in staged.values())
        for book in orch.cohorts:
            assert set(_observed_intent_volatility(book)) == {"NCL"}
            assert not any(s.ticker == "UI" for s in book.ledger.read_signals(SESSION, SESSION, epoch_id=orch._epoch_id))
            assert book.ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        before = list(calls)
        replay = orch.run_daily(SESSION.isoformat())
        assert calls == before and all(not r["error"] and not r["degraded"] and r["staging_valid"] for r in replay.values())
    finally:
        orch.close()


@pytest.mark.parametrize("leak", ["signal", "provider_wide"])
def test_unproven_exclusion_fails_before_any_book_is_staged(tmp_path, monkeypatch, leak):
    orig = DailyRunner._run_phase3b_candidate_volatility

    def _damage(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips):
        if leak == "provider_wide":
            return orig(self, session, processed_at, {**shared_data, "yfinance": {**shared_data.get("yfinance", {}), "error": "provider-wide outage"}}, horizon_signals, stage_issue, record_skips)
        vol, q = orig(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips)
        horizon_signals["3m"][0].append({"ticker": "UNPROVEN_UI", "direction": "long", "score": 2.0, "strategy": "fixture_strategy", "metadata": {"event_key": "event-unproven-ui", "observed_at": "2026-07-31T19:30:00+00:00"}})
        return vol, q

    monkeypatch.setattr(DailyRunner, "_run_phase3b_candidate_volatility", _damage)
    histories, staged = {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": _history(0.031).iloc[:0]}, {}
    if leak == "signal":
        with pytest.raises(ValueError, match="missing exact raw reference bar|missing annualized volatility"):
            _run_staging_matrix(tmp_path, monkeypatch, histories, signal_tickers=("NCL", "UI"), stage_observations=staged)
    else:
        ps_outage = SimpleNamespace(
            fetch_close_history=lambda tks, *_a, **_kw: CloseHistoryResult(
                closes={}, missing=tuple(tks), provider_outage=True
            )
        )
        orch, results, _ = _run_staging_matrix(
            tmp_path, monkeypatch, histories, signal_tickers=("NCL", "UI"), stage_observations=staged, price_source=ps_outage
        )
        try:
            assert not staged and all(r["error"] and not r["staging_valid"] for r in results.values())
        finally:
            orch.close()


@pytest.mark.parametrize("error", ["missing daily bar", "stale daily bar"])
@pytest.mark.parametrize("peer_scope", ["batch", "governed"])
def test_isolated_reference_miss_is_recorded_excluded_and_staging_valid(tmp_path, monkeypatch, error, peer_scope):
    if peer_scope == "governed":
        orig = DailyRunner._run_phase3a_candidate_bars
        monkeypatch.setattr(DailyRunner, "_run_phase3a_candidate_bars", lambda self, s, _p, *a: orig(self, s, datetime(2026, 7, 31, 21, tzinfo=timezone.utc), *a))
    calls: list = []

    def resolve(tickers, session, processed_at, max_age):
        calls.append(tuple(tickers))
        bars, attempts = {}, []
        for t in tickers:
            px = (None,) * 4 if t == "UI" else tuple(map(Decimal, ("100", "101", "99", "100")))
            attempts.append(CandidateBarAttempt(t, session, 1, "fixture", processed_at, *px, error if t == "UI" else None))
            if t != "UI":
                bars[(t, session)] = MarketBar(t, session, *px, "fixture", processed_at, False)
        return CandidateBarResolution(bars, tuple(attempts), frozenset(), frozenset({"UI"}), local_failures={"UI": "missing_data" if error.startswith("missing") else "stale_data"})

    staged = {}
    orch, results, _ = _run_staging_matrix(tmp_path, monkeypatch, {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": _history(0.031)}, signal_tickers=("NCL", "UI"), stage_observations=staged, price_source=SimpleNamespace(resolve_candidate_daily_bars=resolve), governed_reference_tickers=("NCL",) if peer_scope == "governed" else ())
    try:
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, SESSION)
        assert len(issues) == 1 and (issues[0].dependency_kind, issues[0].severity) == ("reference_bar", "isolated")
        expected_ref = [_issue_reference(issues[0], sorted(results))]
        assert len(results) == len(staged) == 16
        assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] and not r["degraded"] and r["candidate_bar_quarantines"] == ["UI"] and r["candidate_input_issues"] == expected_ref for r in results.values())
        assert all(v == {"signals": ("NCL",), "reference_bars": ("NCL",)} for v in staged.values())
        assert (count_failed_cohorts(results)[0], count_degraded_cohorts(results)[0]) == (0, 0)
        if peer_scope == "governed":
            assert calls == [("UI",)]
        for book in orch.cohorts:
            assert not any(s.ticker == "UI" for s in book.ledger.read_signals(SESSION, SESSION, epoch_id=orch._epoch_id))
            assert book.ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        before = list(calls)
        replay = orch.run_daily(SESSION.isoformat())
        assert calls == before and all(not r["error"] and not r["degraded"] and r["staging_valid"] for r in replay.values())
    finally:
        orch.close()
