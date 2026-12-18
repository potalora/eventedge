"""Regression tests: failed vs degraded cohort counting, invalid epoch exit, and disabled reset."""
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


def test_count_failed_and_degraded_cohorts_matrix():
    all_err = {f"c{i}": {"error": True} for i in range(16)}
    assert count_failed_cohorts(all_err) == (16, 16, sorted(all_err))
    assert count_failed_cohorts({"a": {"error": True}, "b": {"signals": []}, "c": {"error": True}}) == (2, 3, ["a", "c"])
    assert count_failed_cohorts({"a": {"signals": []}, "b": {"trades_opened": [1]}}) == (0, 2, [])
    assert count_failed_cohorts({"a": {"error": False}, "b": "weird", "c": {"error": None}}) == (0, 3, [])

    cohorts = tuple(c.name for c in build_default_cohorts(use_llm=True))
    clean = {n: {"error": False, "degraded": False, "execution_valid": True, "staging_valid": True, "input_coverage_valid": True, "source_health_failures": []} for n in cohorts}
    assert count_failed_cohorts(clean) == (0, 16, []) and count_degraded_cohorts(clean) == (0, 16, [])
    assert count_failed_cohorts({**clean, cohorts[0]: {"error": True}}) == (1, 16, [cohorts[0]])

    degraded = {**clean, cohorts[0]: {**clean[cohorts[0]], "degraded": True, "staging_valid": False, "candidate_bar_quarantines": ["ALX"]}}
    assert count_failed_cohorts(degraded) == (0, 16, []) and count_degraded_cohorts(degraded) == (1, 16, [cohorts[0]])

    mixed = {**degraded, cohorts[0]: {"error": True, "execution_valid": False, "invalid_reason": "missing mark"}, cohorts[1]: {**clean[cohorts[1]], "degraded": True, "staging_valid": False, "candidate_bar_quarantines": ["ALX"]}}
    assert count_failed_cohorts(mixed) == (1, 16, [cohorts[0]]) and count_degraded_cohorts(mixed) == (1, 16, [cohorts[1]])


@pytest.mark.parametrize(("policy_id", "expected_policy_id", "committee_status"), [
    (None, "foundation-30d", None),
    ("custom", "custom:30d", {"degraded": False}),
    ("custom:30d", "custom:30d", {"degraded": True}),
])
def test_invalid_metric_epoch_exit_hydrates_issue_and_reset_refuses(policy_id, expected_policy_id, committee_status):
    session = date(2026, 8, 10)
    issue = CandidateInputIssue(
        issue_id="candidate_input_issue_" + "a" * 32, epoch_id="gen_001-2026-08-10-" + "b" * 16,
        session=session, dependency_kind="reference_bar", ticker="UI", reason_code="provider_error", created_at="2026-08-10T21:00:00+00:00",
    )
    store = SimpleNamespace(
        pending_critical_gap=lambda: None,
        read_session_candidate_input_issues=lambda eid, s: [issue] if (eid, s) == (issue.epoch_id, session) else pytest.fail(),
        read_strategy_health=lambda eid, *, session, limit=1000: (),
    )
    executor = SimpleNamespace(
        outcome_dependency_plan=lambda s: {} if s == session else pytest.fail(),
        ensure_metric_epoch=lambda ctx, s: SimpleNamespace(epoch_id=issue.epoch_id, status="invalid", boundary_reason="metric epoch conflict"),
    )
    ledger = SimpleNamespace(
        committee_decision=lambda s, eid, pid: (None if committee_status is None else {"status": committee_status}) if (s, eid, pid) == (session, issue.epoch_id, expected_policy_id) else pytest.fail(),
        session_completed=lambda s: False,
        session_invalid_reason=lambda s: "metric epoch conflict",
        session_failed=lambda s: None,
    )
    orch = DailyRunner.__new__(DailyRunner)
    orch._price_source, orch._metric_epoch_context, orch._epoch_id = None, object(), None
    orch._active_strategy_names, orch._disabled_strategies = frozenset(), {}
    orch.config = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id=policy_id)) if policy_id is not None else DEFAULT_GENERATION_CONFIG
    orch.generation_db = store
    orch.cohorts = [SimpleNamespace(config=SimpleNamespace(name="cohort-a", horizon="30d"), policy_id=expected_policy_id, executor=executor, ledger=ledger)]

    res = orch.run_daily(session.isoformat())["cohort-a"]
    assert res["error"] is True and res["invalid_reason"] == "metric epoch conflict" and res["degraded"] is True
    assert res["execution_valid"] is False and res["staging_valid"] is False and res["candidate_bar_quarantines"] == ["UI"]
    assert res["candidate_input_issues"] == [_issue_reference(issue, ["cohort-a"])]
    assert ("committee_decision_status" not in res) if committee_status is None else (res["committee_decision_status"] == committee_status)

    orch.cohorts, orch.generation_db = [], None
    with pytest.raises(RuntimeError, match="reset is disabled for ledger-backed generation state"):
        orch.reset()
