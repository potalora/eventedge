"""Regression tests: a daily run where cohorts errored must never be recorded
as a clean success.

2026-06-01 incident: FD exhaustion errored all 16 cohorts, but run_cohorts.py
exited 0 (per-cohort errors are caught and returned as {"error": true}), so the
manifest logged success:true and the failure was invisible until the missing
report was noticed.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _issue_reference,
    count_degraded_cohorts,
    count_failed_cohorts,
)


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


@pytest.mark.parametrize(
    ("policy_id", "expected_policy_id", "committee_status"),
    (
        (None, "foundation-30d", None),
        ("custom", "custom:30d", {"degraded": False}),
        ("custom:30d", "custom:30d", {"degraded": True}),
    ),
)
def test_invalid_metric_epoch_exit_lazily_hydrates_persisted_candidate_issue(
    policy_id, expected_policy_id, committee_status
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

        def read_session_candidate_input_issues(self, epoch_id, exact_session):
            assert (epoch_id, exact_session) == (issue.epoch_id, session)
            return [issue]

        def read_strategy_health(self, epoch_id, *, session, limit=1000):
            return ()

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
        def committee_decision(self, exact_session, epoch_id, pid):
            assert (exact_session, epoch_id, pid) == (
                session, issue.epoch_id, expected_policy_id
            )
            return None if committee_status is None else {"status": committee_status}

        def session_invalid_reason(self, exact_session):
            assert exact_session == session
            return "metric epoch conflict"

        def session_failed(self, exact_session):
            return None

    orchestrator = DailyRunner.__new__(DailyRunner)
    orchestrator._price_source = None
    orchestrator.config = (
        replace(
            DEFAULT_GENERATION_CONFIG,
            paper_ledger=replace(
                DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id=policy_id
            ),
        )
        if policy_id is not None
        else DEFAULT_GENERATION_CONFIG
    )
    orchestrator.generation_db = Store()
    orchestrator._metric_epoch_context = object()
    orchestrator._epoch_id = None
    orchestrator._active_strategy_names = frozenset()
    orchestrator._disabled_strategies = {}
    orchestrator.cohorts = [
        SimpleNamespace(
            config=SimpleNamespace(name="cohort-a", horizon="30d"),
            policy_id=expected_policy_id,
            executor=Executor(),
            ledger=Ledger(),
        )
    ]

    result = orchestrator.run_daily(session.isoformat())["cohort-a"]

    assert result["error"] is True
    assert result["invalid_reason"] == "metric epoch conflict"
    assert result["degraded"] is True
    assert result["execution_valid"] is False
    assert result["staging_valid"] is False
    assert result["candidate_bar_quarantines"] == ["UI"]
    assert result["candidate_input_issues"] == [_issue_reference(issue, ["cohort-a"])]
    if committee_status is None:
        assert "committee_decision_status" not in result
    else:
        assert result["committee_decision_status"] == committee_status


def test_orchestrator_reset_refuses_before_deleting_ledger_state():
    orchestrator = DailyRunner.__new__(DailyRunner)
    orchestrator._price_source = None
    orchestrator.cohorts = []
    orchestrator.generation_db = None

    with pytest.raises(
        RuntimeError, match="reset is disabled for ledger-backed generation state"
    ):
        orchestrator.reset()


def test_count_failed_and_degraded_distinguish_clean_failed_degraded():
    cohorts = tuple(c.name for c in build_default_cohorts(use_llm=True))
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
    assert count_failed_cohorts(clean) == (0, 16, [])
    assert count_degraded_cohorts(clean) == (0, 16, [])

    all_failed = {name: {"error": True} for name in cohorts}
    assert count_failed_cohorts(all_failed)[0] == 16

    partial_failed = {**clean, cohorts[0]: {"error": True}}
    assert count_failed_cohorts(partial_failed) == (1, 16, [cohorts[0]])

    degraded = {
        **clean,
        cohorts[0]: {
            **clean[cohorts[0]],
            "degraded": True,
            "staging_valid": False,
            "candidate_bar_quarantines": ["ALX"],
        },
    }
    assert count_failed_cohorts(degraded) == (0, 16, [])
    assert count_degraded_cohorts(degraded) == (1, 16, [cohorts[0]])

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
    assert count_failed_cohorts(mixed) == (1, 16, [cohorts[0]])
    assert count_degraded_cohorts(mixed) == (1, 16, [cohorts[1]])
