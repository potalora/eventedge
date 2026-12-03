"""Regression tests: a daily run where cohorts errored must never be recorded
as a clean success.

2026-06-01 incident: FD exhaustion errored all 16 cohorts, but run_cohorts.py
exited 0 (per-cohort errors are caught and returned as {"error": true}), so the
manifest logged success:true and the failure was invisible until the missing
report was noticed.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.orchestration.cohort_orchestrator import (
    CohortOrchestrator,
    aggregate_candidate_input_issues,
    build_default_cohorts,
    count_degraded_cohorts,
    count_failed_cohorts,
)
from tradingagents.strategies.orchestration.daily_pipeline import (
    _issue_reference,
    summarize_cohort_results,
)


# --- count_failed_cohorts (pure) ---


def test_count_failed_cohorts_all_errored():
    results = {f"c{i}": {"error": True} for i in range(16)}
    n_failed, n_total, failed = count_failed_cohorts(results)
    assert n_failed == 16
    assert n_total == 16
    assert failed == sorted(results)


def test_count_failed_cohorts_partial():
    results = {
        "a": {"error": True},
        "b": {"signals": [], "trades_opened": []},
        "c": {"error": True},
    }
    assert count_failed_cohorts(results) == (2, 3, ["a", "c"])


def test_count_failed_cohorts_none():
    results = {"a": {"signals": []}, "b": {"trades_opened": [1]}}
    assert count_failed_cohorts(results) == (0, 2, [])


def test_count_failed_cohorts_ignores_non_dicts_and_falsey_error():
    results = {"a": {"error": False}, "b": "weird", "c": {"error": None}}
    assert count_failed_cohorts(results) == (0, 3, [])


def test_candidate_quarantine_is_reportable_degradation_not_execution_failure():
    results = {
        f"c{i}": {
            "error": False,
            "degraded": True,
            "execution_valid": True,
            "staging_valid": False,
            "candidate_bar_quarantines": ["ALX"],
            "signals": [{"ticker": "MSFT", "strategy": "earnings_call"}],
        }
        for i in range(16)
    }

    assert count_failed_cohorts(results) == (0, 16, [])
    assert all(result["degraded"] for result in results.values())
    assert all(
        result["candidate_bar_quarantines"] == ["ALX"] for result in results.values()
    )


def test_count_degraded_cohorts_is_distinct_from_execution_failures():
    results = {
        "candidate_quarantined": {
            "error": False,
            "degraded": True,
            "execution_valid": True,
            "candidate_bar_quarantines": ["ALX"],
        },
        "clean": {"error": False, "degraded": False, "execution_valid": True},
    }

    assert count_failed_cohorts(results) == (0, 2, [])
    assert count_degraded_cohorts(results) == (1, 2, ["candidate_quarantined"])


def _candidate_issue_reference(
    *,
    affected_cohorts,
    epoch_start_session="2026-08-10",
    session="2026-08-10",
):
    return {
        "issue_id": "candidate_input_issue_" + "a" * 32,
        "epoch_id": f"gen_001-{epoch_start_session}-" + "b" * 16,
        "session": session,
        "dependency_kind": "reference_bar",
        "reason_code": "provider_error",
        "ticker": "UI",
        "affected_cohorts": affected_cohorts,
    }


def _candidate_issue_carrier(*references):
    return {
        "degraded": True,
        "staging_valid": False,
        "candidate_input_issues": list(references),
    }


def test_candidate_issue_reporting_deduplicates_sixteen_identical_references():
    cohorts = [f"cohort-{index:02d}" for index in range(16)]
    reference = _candidate_issue_reference(affected_cohorts=cohorts)
    results = {
        cohort: _candidate_issue_carrier(dict(reference)) for cohort in cohorts
    }

    assert aggregate_candidate_input_issues(results) == [reference]


def test_candidate_issue_reporting_accepts_later_session_in_same_epoch():
    reference = _candidate_issue_reference(
        affected_cohorts=["cohort-a"],
        epoch_start_session="2026-08-24",
        session="2026-08-26",
    )

    assert aggregate_candidate_input_issues(
        {"cohort-a": _candidate_issue_carrier(reference)},
        trading_date="2026-08-26",
    ) == [reference]


@pytest.mark.parametrize(
    "mutate",
    (
        lambda reference: {**reference, "dependency_kind": "secret_provider"},
        lambda reference: {**reference, "reason_code": "retry_exhausted"},
        lambda reference: {k: v for k, v in reference.items() if k != "ticker"},
    ),
)
def test_candidate_issue_reporting_rejects_malformed_dependency_reason_or_shape(mutate):
    reference = _candidate_issue_reference(affected_cohorts=["cohort-a"])
    malformed = mutate(reference)
    with pytest.raises(ValueError, match="candidate input issue"):
        aggregate_candidate_input_issues({"cohort-a": _candidate_issue_carrier(malformed)})


@pytest.mark.parametrize("session", ("2026-08-09", "2026-08-11"))
def test_candidate_issue_reporting_rejects_wrong_run_session(session):
    reference = {
        **_candidate_issue_reference(affected_cohorts=["cohort-a"]),
        "session": session,
    }
    with pytest.raises(ValueError, match="candidate input issue session mismatch"):
        aggregate_candidate_input_issues(
            {"cohort-a": _candidate_issue_carrier(reference)},
            trading_date="2026-08-10",
        )


def test_candidate_issue_reporting_uses_canonical_store_order():
    zkh = {
        **_candidate_issue_reference(affected_cohorts=["cohort-a"]),
        "issue_id": "candidate_input_issue_" + "1" * 32,
        "ticker": "ZKH",
    }
    ui = {
        **_candidate_issue_reference(affected_cohorts=["cohort-a"]),
        "issue_id": "candidate_input_issue_" + "f" * 32,
        "ticker": "UI",
    }
    assert aggregate_candidate_input_issues(
        {"cohort-a": _candidate_issue_carrier(zkh, ui)}
    ) == [ui, zkh]


def test_candidate_issue_reporting_rejects_oversized_global_collection():
    results = {
        f"cohort-{index:03d}": {
            "degraded": True,
            "staging_valid": False,
            "candidate_input_issues": [
                {
                    **_candidate_issue_reference(
                        affected_cohorts=[f"cohort-{index:03d}"]
                    ),
                    "issue_id": f"candidate_input_issue_{index:032x}",
                }
            ]
        }
        for index in range(257)
    }

    with pytest.raises(ValueError, match="candidate input issue reference"):
        aggregate_candidate_input_issues(results)


def test_candidate_issue_reporting_omits_clean_and_governed_only_runs():
    assert aggregate_candidate_input_issues(
        {
            "clean": {"degraded": False},
            "governed": {"governed_bar_recoveries": []},
        }
    ) == []


@pytest.mark.parametrize(
    ("ar_config", "expected_policy_id", "committee_status"),
    (
        ({}, "foundation-30d", None),
        ({"paper_ledger": {}}, "foundation-30d", {"degraded": False}),
        (
            {"paper_ledger": {"policy_id": "custom-30d"}},
            "custom-30d",
            {"degraded": True},
        ),
    ),
)
def test_invalid_metric_epoch_exit_lazily_hydrates_persisted_candidate_issue(
    ar_config, expected_policy_id, committee_status
):
    session = date(2026, 8, 10)
    issue = CandidateInputIssue(
        issue_id="candidate_input_issue_" + "a" * 32,
        epoch_id="gen_001-2026-08-10-" + "b" * 16,
        session=session,
        dependency_kind="reference_bar",
        ticker="UI",
        reason_code="provider_error",
        created_at="2026-08-10T21:00:00+00:00",
    )

    class Store:
        def pending_critical_gap(self):
            return None

        def read_session_candidate_bar_recoveries(self, epoch_id, exact_session):
            assert (epoch_id, exact_session) == (issue.epoch_id, session)
            return []

        def read_session_candidate_input_issues(self, epoch_id, exact_session):
            assert (epoch_id, exact_session) == (issue.epoch_id, session)
            return [issue]

    class Executor:
        def outcome_dependency_plan(self, exact_session):
            assert exact_session == session
            return {}

        def ensure_metric_epoch(self, context, exact_session):
            assert exact_session == session
            return SimpleNamespace(
                epoch_id=issue.epoch_id,
                status="invalid",
                boundary_reason="metric epoch conflict",
            )

    class Ledger:
        def committee_decision(self, exact_session, epoch_id, policy_id):
            assert (exact_session, epoch_id, policy_id) == (
                session, issue.epoch_id, expected_policy_id
            )
            return None if committee_status is None else {"status": committee_status}

        def session_invalid_reason(self, exact_session):
            assert exact_session == session
            return "metric epoch conflict"

    orchestrator = CohortOrchestrator.__new__(CohortOrchestrator)
    orchestrator._base_config = {}
    orchestrator._metric_store = Store()
    orchestrator._metric_epoch_context = object()
    orchestrator._epoch_id = None
    orchestrator.cohorts = [
        {
            "config": SimpleNamespace(name="cohort-a", horizon="30d"),
            "engine": SimpleNamespace(ar_config=ar_config),
            "executor": Executor(),
            "ledger": Ledger(),
        }
    ]

    result = orchestrator.run_daily(session.isoformat())["cohort-a"]

    assert result["error"] is True
    assert result["invalid_reason"] == "metric epoch conflict"
    assert result["degraded"] is True
    assert result["execution_valid"] is False
    assert result["staging_valid"] is False
    assert result["candidate_bar_quarantines"] == ["UI"]
    assert result["candidate_input_issues"] == [_issue_reference(issue, ["cohort-a"])]
    assert result["outcome_coverage_valid"] is True
    assert result["outcome_evidence_failures"] == {}
    if committee_status is None:
        assert "committee_decision_status" not in result
    else:
        assert result["committee_decision_status"] == committee_status


def test_orchestrator_reset_refuses_before_deleting_ledger_state():
    orchestrator = CohortOrchestrator.__new__(CohortOrchestrator)
    state = Mock()
    orchestrator.cohorts = [{"state": state}]

    with pytest.raises(
        RuntimeError, match="reset is disabled for ledger-backed generation state"
    ):
        orchestrator.reset()

    state.reset.assert_not_called()


def test_summarize_cohort_results_marks_failed_and_degraded_accurately():
    cohorts = tuple(c.name for c in build_default_cohorts({}))
    clean = {
        name: {
            "error": False,
            "degraded": False,
            "execution_valid": True,
            "staging_valid": True,
            "input_coverage_valid": True,
            "source_health_failures": [],
        }
        for name in cohorts
    }
    assert summarize_cohort_results(clean, "2026-08-10").outcome == "clean"

    all_failed = {name: {"error": True} for name in cohorts}
    s_all = summarize_cohort_results(all_failed, "2026-08-10")
    assert s_all.outcome == "failed"
    assert len(s_all.failed) == 16

    partial_failed = {**clean, cohorts[0]: {"error": True}}
    s_part = summarize_cohort_results(partial_failed, "2026-08-10")
    assert s_part.outcome == "failed"
    assert s_part.failed == (cohorts[0],)

    degraded = {
        **clean,
        cohorts[0]: {
            **clean[cohorts[0]],
            "degraded": True,
            "staging_valid": False,
            "candidate_bar_quarantines": ["ALX"],
        },
    }
    s_deg = summarize_cohort_results(degraded, "2026-08-10")
    assert s_deg.outcome == "degraded"
    assert s_deg.execution_valid is True
    assert s_deg.candidate_bar_quarantines == ("ALX",)

    mixed = {
        **clean,
        cohorts[0]: {"error": True, "execution_valid": False, "invalid_reason": "missing mark"},
        cohorts[1]: {
            **clean[cohorts[1]],
            "degraded": True,
            "staging_valid": False,
            "candidate_bar_quarantines": ["ALX"],
        },
    }
    s_mix = summarize_cohort_results(mixed, "2026-08-10")
    assert s_mix.outcome == "failed"
    assert s_mix.execution_valid is False
    assert s_mix.candidate_bar_quarantines == ("ALX",)

