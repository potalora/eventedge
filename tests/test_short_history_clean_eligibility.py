"""Clean-eligibility and operational-report containment tests for short-history candidates."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from test_operational_report import COHORTS as REPORT_COHORTS, EPOCH, GENERATION, SESSION as REPORT_SESSION, _insert, native_evidence  # noqa: F401
from test_shared_policy_volatility_evidence import SESSION as STAGE_SESSION, _history, _invalid_pending_history, _observed_intent_volatility, _run_staging_matrix
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import CandidateBarAttempt, CandidateBarResolution
from tradingagents.strategies.metrics.models import CandidateInputIssue, has_blocking_candidate_issues
from tradingagents.strategies.orchestration.daily_pipeline import _issue_reference, count_degraded_cohorts, count_failed_cohorts
from tradingagents.strategies.orchestration.operational_report import build_operational_report, render_operational_report
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME


@pytest.fixture(autouse=True)
def _block_network_sockets(monkeypatch):
    def deny(*_a, **_kw):
        raise AssertionError("network socket access is forbidden in offline containment tests")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _issue_dict(idx: int = 0, **overrides: object) -> dict[str, object]:
    return {"issue_id": "candidate_input_issue_" + str(idx) * 32, "epoch_id": EPOCH, "session": REPORT_SESSION, "dependency_kind": "volatility_history", "reason_code": "insufficient_history", "ticker": f"T00{idx}", "affected_cohorts": list(REPORT_COHORTS), **overrides}


@pytest.mark.parametrize(("issues", "expect_clean"), [
    ([], True), ([_issue_dict()], True), ([_issue_dict(0), _issue_dict(1)], True),
    ([_issue_dict(reason_code="missing_data", severity="isolated")], True),
    ([_issue_dict(dependency_kind="reference_bar", reason_code="missing_data", severity="isolated")], True),
    ([_issue_dict(reason_code="missing_data")], False), ([_issue_dict(reason_code="provider_error")], False),
    ([_issue_dict(reason_code="stale_data")], False), ([_issue_dict(reason_code="invalid_data")], False),
    ([_issue_dict(dependency_kind="reference_bar", reason_code="missing_data")], False),
    ([_issue_dict(severity="provider_outage")], False),
    ([_issue_dict(0, severity="isolated"), _issue_dict(1, reason_code="provider_error", severity="provider_outage")], False),
    ([_issue_dict(severity="bogus")], False),
])
def test_has_blocking_candidate_issues_distinguishes_clean_from_degraded(issues, expect_clean):
    assert (not has_blocking_candidate_issues(issues)) is expect_clean


@pytest.mark.parametrize("short_specs", [(("UI", 1),), (("UI", 12),), (("UI", 60),), (("UI", 12), ("ZKH", 17))])
def test_short_history_candidates_stay_clean_across_16_books_and_replay(tmp_path, monkeypatch, short_specs):
    short_tickers = tuple(t for t, _ in short_specs)
    histories = {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), **{t: _history(0.031).tail(n) for t, n in short_specs}}
    staged = {}
    orch, results, calls = _run_staging_matrix(tmp_path, monkeypatch, histories, signal_tickers=("NCL", *short_tickers), stage_observations=staged)
    try:
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, STAGE_SESSION)
        assert [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in issues] == [(t, "volatility_history", "insufficient_history", "isolated") for t in sorted(short_tickers)]
        refs = [_issue_reference(i, sorted(results)) for i in issues]
        assert not has_blocking_candidate_issues(refs) and len(results) == len(staged) == 16
        assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] and not r["degraded"] and r["candidate_input_issues"] == refs for r in results.values())
        assert (count_failed_cohorts(results)[0], count_degraded_cohorts(results)[0]) == (0, 0)
        assert all(v == {"signals": ("NCL",), "reference_bars": ("NCL",)} for v in staged.values()) and orch.generation_db.load_latest_regime()["staging_valid"]
        for book in orch.cohorts:
            assert set(_observed_intent_volatility(book)) == {"NCL"}
            assert not any(s.ticker in short_tickers for s in book.ledger.read_signals(STAGE_SESSION, STAGE_SESSION, epoch_id=orch._epoch_id))
            assert book.ledger._connection.execute("SELECT COUNT(*) FROM marks WHERE ticker IN ('UI', 'ZKH')").fetchone()[0] == 0
            assert book.ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        for t in short_tickers:
            orch.data_acquisition.price_cache[t] = _history(0.031)
        before = list(calls)
        replay = orch.run_daily(STAGE_SESSION.isoformat())
        assert calls == before and all(not r["error"] and r["staging_valid"] and not r["degraded"] and r["candidate_input_issues"] == refs for r in replay.values())
    finally:
        orch.close()


@pytest.mark.parametrize("fault", ["missing_data", "mid_series_gap", "stale_data", "provider_error"])
def test_mixed_short_history_and_isolated_fault_stays_clean(tmp_path, monkeypatch, fault):
    base = _history(0.035)
    frame = {"missing_data": base.iloc[:0], "mid_series_gap": base.tail(15).drop(base.tail(15).index[6]), "stale_data": base.tail(15).iloc[:-1], "provider_error": base.iloc[:0]}[fault]
    ps = SimpleNamespace(fetch_close_history=lambda tks, *_a, **_kw: CloseHistoryResult(closes={t: _invalid_pending_history("duplicate") if t == "ZKH" else _history(0.031).tail(12) for t in tks if t in {"ZKH", "UI"}}, missing=tuple(t for t in tks if t not in {"ZKH", "UI"}), provider_outage=False)) if fault == "provider_error" else None
    staged = {}
    orch, results, _ = _run_staging_matrix(tmp_path, monkeypatch, {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": _history(0.031).tail(12), "ZKH": frame}, signal_tickers=("NCL", "UI", "ZKH"), stage_observations=staged, price_source=ps)
    try:
        by_tkr = {i.ticker: (i.reason_code, i.severity) for i in orch.generation_db.read_candidate_input_issues(orch._epoch_id, STAGE_SESSION)}
        assert by_tkr == {"UI": ("insufficient_history", "isolated"), "ZKH": ({"mid_series_gap": "missing_data", "provider_error": "invalid_data"}.get(fault, fault), "isolated")}
        assert all(not r["error"] and not r["degraded"] and r["staging_valid"] for r in results.values())
        assert all("UI" not in v["signals"] and "ZKH" not in v["signals"] for v in staged.values())
    finally:
        orch.close()


def test_mixed_short_history_and_blocking_provider_outage_fails_closed(tmp_path, monkeypatch):
    def resolve(tickers, session, processed_at, max_age):
        now, bars, attempts = datetime(2026, 7, 31, 20, tzinfo=timezone.utc), {}, []
        for t in tickers:
            px = (None,) * 4 if t == "ZKH" else tuple(map(Decimal, ("100", "101", "99", "100")))
            attempts.append(CandidateBarAttempt(t, session, 1, "alpaca_sip", now, *px, "provider_error upstream 500" if t == "ZKH" else None))
            if t != "ZKH":
                bars[(t, session)] = MarketBar(t, session, *px, "alpaca_sip", now, False)
        return CandidateBarResolution(bars, tuple(attempts), frozenset(), frozenset({"ZKH"}))

    orch, results, _ = _run_staging_matrix(tmp_path, monkeypatch, {"OPEN": _history(0.021), "PENDING": _history(0.027), "NCL": _history(0.033), "UI": _history(0.031).tail(12), "ZKH": _history(0.035)}, signal_tickers=("NCL", "UI", "ZKH"), price_source=SimpleNamespace(resolve_candidate_daily_bars=resolve))
    try:
        assert {(i.ticker, i.dependency_kind, i.severity) for i in orch.generation_db.read_candidate_input_issues(orch._epoch_id, STAGE_SESSION)} == {("UI", "volatility_history", "isolated"), ("ZKH", "reference_bar", "provider_outage")}
        assert all(not r["error"] and r["degraded"] and not r["staging_valid"] for r in results.values()) and (count_failed_cohorts(results)[0], count_degraded_cohorts(results)[0]) == (0, 16)
        assert orch.generation_db.load_latest_regime()["staging_valid"] is False
    finally:
        orch.close()


@pytest.mark.parametrize("mode", ["single_short", "two_short", "mixed_short_and_missing_legacy", "mixed_short_and_missing_isolated"])
def test_operational_report_handles_short_history_cleanly(native_evidence, mode):
    repo, state = native_evidence
    mk = lambda t, ch, rc="insufficient_history": CandidateInputIssue("candidate_input_issue_" + ch * 32, EPOCH, date.fromisoformat(REPORT_SESSION), "volatility_history", t, rc, "2026-10-06T20:00:00+00:00")
    issues = [mk("UI", "d")] if mode == "single_short" else ([mk("UI", "d"), mk("ZKH", "e")] if mode == "two_short" else [mk("UI", "d"), mk("ZKH", "e", "missing_data")])
    refs = [_issue_reference(i, list(REPORT_COHORTS)) for i in issues]
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as conn:
        for i in issues:
            payload = {"reason_code": i.reason_code, "detail": "", "affected_cohorts": list(REPORT_COHORTS), **({"severity": "isolated"} if mode == "mixed_short_and_missing_isolated" else {})}
            _insert(conn, "candidate_input_issues", issue_id=i.issue_id, epoch_id=EPOCH, session=REPORT_SESSION, dependency_kind=i.dependency_kind, ticker=i.ticker, payload_json=json.dumps(payload), created_at=i.created_at)
        conn.commit()
    report = build_operational_report(repo, GENERATION, REPORT_SESSION)
    md = render_operational_report(report)
    if mode != "mixed_short_and_missing_legacy":
        assert report["accounting_valid"] and report["staging_valid"] and report["outcome"] == "clean" and not report["performance_claims_withheld"]
        assert [(r["issue_id"], r["ticker"], r["reason_code"]) for r in report["candidate_input_issues"]] == [(r["issue_id"], r["ticker"], r["reason_code"]) for r in refs]
        assert "Outcome: **clean**" in md and all(i.ticker in md and i.reason_code in md for i in issues)
    else:
        assert report["outcome"] == "degraded" and report["staging_valid"] is False


def test_errored_cohort_with_short_history_skips_still_aggregates():
    ref = _issue_dict(0, ticker="UI", affected_cohorts=sorted(REPORT_COHORTS))
    results = {name: {"error": True, "invalid_reason": "decision_inputs_invalid", "degraded": False, "execution_valid": True, "staging_valid": False, "input_coverage_valid": True, "source_health_failures": [], "candidate_bar_quarantines": [], "candidate_input_issues": [deepcopy(ref)]} for name in REPORT_COHORTS}
    failed, total, names = count_failed_cohorts(results)
    assert (failed, count_degraded_cohorts(results)[0], total, len(names)) == (16, 0, 16, 16)
