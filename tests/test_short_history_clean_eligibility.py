from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import json
import socket
import sqlite3

import pytest

from test_operational_report import (
    COHORTS as REPORT_COHORTS,
    COMMIT,
    EPOCH,
    GENERATION,
    SESSION as REPORT_SESSION,
    _insert,
    native_evidence,  # noqa: F401
)
from test_shared_policy_volatility_evidence import SESSION as STAGE_SESSION, _history, _run_staging_matrix
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.daily_pipeline import (
    _issue_reference,
    _short_history_only,
    summarize_cohort_results,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    render_operational_report,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME


@pytest.fixture(autouse=True)
def _block_network_sockets(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("network socket access is forbidden in offline containment tests")

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


@pytest.mark.parametrize(
    ("case", "expect_clean"),
    [
        ("single_short_history", True),
        ("two_short_history", True),
        ("missing_data", False),
        ("provider_error", False),
        ("stale_data", False),
        ("invalid_data", False),
        ("reference_bar", False),
        ("mixed_short_and_provider", False),
    ],
)
def test_short_history_only_distinguishes_clean_from_degraded(case, expect_clean):
    first = {
        "issue_id": "candidate_input_issue_" + "0" * 32,
        "epoch_id": EPOCH,
        "session": REPORT_SESSION,
        "dependency_kind": "volatility_history",
        "reason_code": "insufficient_history",
        "ticker": "T000",
        "affected_cohorts": list(REPORT_COHORTS),
    }
    issues = [first]
    if case == "two_short_history":
        issues.append({**first, "issue_id": "candidate_input_issue_" + "1" * 32, "ticker": "T001"})
    elif case in {"missing_data", "provider_error", "stale_data", "invalid_data"}:
        first["reason_code"] = case
    elif case == "reference_bar":
        first["dependency_kind"] = "reference_bar"
        first["reason_code"] = "missing_data"
    elif case == "mixed_short_and_provider":
        issues.append(
            {
                **first,
                "issue_id": "candidate_input_issue_" + "1" * 32,
                "ticker": "T001",
                "reason_code": "provider_error",
            }
        )
    assert _short_history_only(issues) is expect_clean


@pytest.mark.parametrize("short_tickers", [("UI",), ("UI", "ZKH")])
def test_short_history_candidates_stay_clean_across_16_books_and_replay(
    tmp_path, monkeypatch, short_tickers
):
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "NCL": _history(0.033),
    }
    for index, ticker in enumerate(short_tickers):
        histories[ticker] = _history(0.031 + index * 0.002).tail(12 + index * 5)

    staged = {}
    orchestrator, results, calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("NCL", *short_tickers),
        stage_observations=staged,
    )
    try:
        assert len(results) == len(staged) == 16
        assert orchestrator._epoch_id is not None
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, STAGE_SESSION
        )
        assert [(issue.ticker, issue.dependency_kind, issue.reason_code) for issue in issues] == [
            (ticker, "volatility_history", "insufficient_history")
            for ticker in sorted(short_tickers)
        ]
        expected_refs = [_issue_reference(issue, sorted(results)) for issue in issues]
        assert _short_history_only(expected_refs)
        assert all(
            not row["error"]
            and row["execution_valid"]
            and row["staging_valid"]
            and not row["degraded"]
            and row["candidate_input_issues"] == expected_refs
            for row in results.values()
        )
        summary = summarize_cohort_results(results, STAGE_SESSION.isoformat())
        assert summary.outcome == "clean"
        assert summary.degraded == ()
        assert summary.failed == ()
        assert summary.execution_valid is True
        assert summary.input_coverage_valid is True
        assert [row["ticker"] for row in summary.candidate_input_issues] == sorted(short_tickers)

        assert all(
            row == {"signals": ("NCL",), "reference_bars": ("NCL",)}
            for row in staged.values()
        )
        assert orchestrator.cohorts[0]["state"].load_latest_regime()["staging_valid"] is True

        excluded = set(short_tickers)
        for cohort in orchestrator.cohorts:
            ledger = cohort["ledger"]
            binding = ledger.read_policy_session_context(STAGE_SESSION)
            assert set(binding["context"]["annualized_volatility"]) == {"OPEN", "PENDING", "NCL"}
            assert not any(
                row["ticker"] in excluded
                for row in ledger.read_policy_candidate_decisions(
                    STAGE_SESSION, STAGE_SESSION, epoch_id=orchestrator._epoch_id
                )
            )
            assert not any(
                signal.ticker in excluded
                for signal in ledger.read_signals(
                    STAGE_SESSION, STAGE_SESSION, epoch_id=orchestrator._epoch_id
                )
            )
            for ticker in excluded:
                assert (
                    ledger._connection.execute(
                        "SELECT COUNT(*) FROM marks WHERE ticker = ?", (ticker,)
                    ).fetchone()[0]
                    == 0
                )
                assert (
                    ledger._connection.execute(
                        "SELECT COUNT(*) FROM order_intents i JOIN intent_signals link "
                        "ON link.intent_id=i.intent_id JOIN signals s ON s.signal_id=link.signal_id "
                        "WHERE s.ticker=?",
                        (ticker,),
                    ).fetchone()[0]
                    == 0
                )
            assert ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0

        # Replay remains clean without fresh provider calls even if cache later becomes full.
        for ticker in short_tickers:
            orchestrator.cohorts[0]["engine"].data_acquisition.price_cache[ticker] = _history(0.031)
        calls_before = list(calls)
        replay = orchestrator.run_daily(STAGE_SESSION.isoformat())
        assert calls == calls_before
        assert all(
            not row["error"]
            and row["staging_valid"]
            and not row["degraded"]
            and row["candidate_input_issues"] == expected_refs
            for row in replay.values()
        )
        assert summarize_cohort_results(replay, STAGE_SESSION.isoformat()).outcome == "clean"
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


@pytest.mark.parametrize("fault", ["missing_data", "mid_series_gap", "stale_data", "provider_error"])
def test_mixed_short_history_and_genuine_fault_fails_closed(tmp_path, monkeypatch, fault):
    base_zkh = _history(0.035)
    if fault == "missing_data":
        fault_frame = base_zkh.iloc[:0]
    elif fault == "mid_series_gap":
        fault_frame = base_zkh.tail(15).drop(base_zkh.tail(15).index[6])
    elif fault == "stale_data":
        fault_frame = base_zkh.tail(15).iloc[:-1]
    else:
        fault_frame = base_zkh.iloc[:0]

    if fault == "provider_error":
        original_validate = daily_pipeline.run_candidate_volatility_validation

        def validate_with_zkh_error(state):
            service = state.first_engine.data_acquisition
            original_fetch = service.fetch_missing_prices

            def fetch_with_error(tickers, start, end, *, strict=False):
                if tuple(tickers) == ("ZKH",):
                    raise SourceFetchError(
                        "fixture isolated provider error",
                        reason_code="invalid_response",
                        failed_operations={"ZKH": "invalid_response"},
                    )
                return original_fetch(tickers, start, end, strict=strict)

            monkeypatch.setattr(service, "fetch_missing_prices", fetch_with_error)
            return original_validate(state)

        monkeypatch.setattr(
            daily_pipeline, "run_candidate_volatility_validation", validate_with_zkh_error
        )

    staged = {}
    orchestrator, results, _ = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {
            "OPEN": _history(0.021),
            "PENDING": _history(0.027),
            "NCL": _history(0.033),
            "UI": _history(0.031).tail(12),
            "ZKH": fault_frame,
        },
        signal_tickers=("NCL", "UI", "ZKH"),
        stage_observations=staged,
    )
    try:
        assert orchestrator._epoch_id is not None
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, STAGE_SESSION
        )
        by_ticker = {issue.ticker: issue.reason_code for issue in issues}
        expected_fault_reason = (
            "missing_data"
            if fault == "mid_series_gap"
            else "invalid_data"
            if fault == "provider_error"
            else fault
        )
        assert by_ticker == {"UI": "insufficient_history", "ZKH": expected_fault_reason}
        assert len(results) == 16
        assert all(
            not row["error"] and row["degraded"] is True and row["staging_valid"] is False
            for row in results.values()
        )
        summary = summarize_cohort_results(results, STAGE_SESSION.isoformat())
        assert summary.outcome == "degraded"
        assert len(summary.degraded) == 16
        assert orchestrator.cohorts[0]["state"].load_latest_regime()["staging_valid"] is False
        assert all(
            "UI" not in row["signals"] and "ZKH" not in row["signals"]
            for row in staged.values()
        )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


def _make_short_history_issue(
    ticker: str,
    suffix_char: str,
    *,
    reason_code: str = "insufficient_history",
):
    return CandidateInputIssue(
        issue_id="candidate_input_issue_" + suffix_char * 32,
        epoch_id=EPOCH,
        session=date.fromisoformat(REPORT_SESSION),
        dependency_kind="volatility_history",
        ticker=ticker,
        reason_code=reason_code,
        created_at="2026-10-06T20:00:00+00:00",
    )


@pytest.mark.parametrize(
    "mode",
    ["single_short", "two_short", "mixed_short_and_missing"],
)
def test_operational_report_handles_short_history_cleanly(native_evidence, mode):
    repo, state = native_evidence
    if mode == "single_short":
        issues = [_make_short_history_issue("UI", "d")]
    elif mode == "two_short":
        issues = [_make_short_history_issue("UI", "d"), _make_short_history_issue("ZKH", "e")]
    else:
        issues = [
            _make_short_history_issue("UI", "d"),
            _make_short_history_issue("ZKH", "e", reason_code="missing_data"),
        ]

    refs = [_issue_reference(issue, list(REPORT_COHORTS)) for issue in issues]

    db_path = state / GENERATION_DB_FILENAME
    with sqlite3.connect(db_path) as connection:
        for issue in issues:
            _insert(
                connection,
                "candidate_input_issues",
                issue_id=issue.issue_id,
                epoch_id=EPOCH,
                session=REPORT_SESSION,
                dependency_kind=issue.dependency_kind,
                ticker=issue.ticker,
                payload_json=json.dumps(
                    {"reason_code": issue.reason_code, "detail": "", "affected_cohorts": list(REPORT_COHORTS)}
                ),
                created_at=issue.created_at,
            )
        connection.commit()

    report = build_operational_report(repo, GENERATION, REPORT_SESSION)
    markdown = render_operational_report(report)

    if mode in {"single_short", "two_short"}:
        assert report["accounting_valid"] is True
        assert report["staging_valid"] is True
        assert report["outcome"] == "clean"
        assert report["performance_claims_withheld"] is False
        assert [(row["issue_id"], row["ticker"], row["reason_code"]) for row in report["candidate_input_issues"]] == [
            (ref["issue_id"], ref["ticker"], ref["reason_code"]) for ref in refs
        ]
        assert "Outcome: **clean**" in markdown
        for issue in issues:
            assert issue.ticker in markdown
            assert "insufficient_history" in markdown
    else:
        assert report["outcome"] == "degraded"
        assert report["staging_valid"] is False


def test_errored_cohort_with_short_history_skips_still_aggregates():
    ref = {
        "issue_id": "candidate_input_issue_" + "0" * 32,
        "epoch_id": EPOCH,
        "session": REPORT_SESSION,
        "dependency_kind": "volatility_history",
        "reason_code": "insufficient_history",
        "ticker": "UI",
        "affected_cohorts": sorted(REPORT_COHORTS),
    }
    results = {
        name: {
            "error": True,
            "invalid_reason": "decision_inputs_invalid",
            "degraded": False,
            "execution_valid": True,
            "staging_valid": False,
            "input_coverage_valid": True,
            "source_health_failures": [],
            "candidate_bar_quarantines": [],
            "candidate_input_issues": [deepcopy(ref)],
        }
        for name in REPORT_COHORTS
    }
    summary = summarize_cohort_results(results, REPORT_SESSION)
    assert summary.outcome == "failed"
    assert len(summary.failed) == 16
    assert summary.degraded == ()
    assert list(summary.candidate_input_issues) == [ref]


