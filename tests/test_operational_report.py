"""Tests for single-pass read-only SQLite operational reporting."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timezone
import json
import sqlite3

import pytest

from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.orchestration.daily_pipeline import _issue_reference
from tradingagents.strategies.orchestration.operational_report import (
    EXPECTED_COHORTS,
    build_operational_report,
    render_operational_report,
    write_operational_report,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB

SESSION = "2026-10-06"
GENERATION = "gen_020"
COMMIT = "a" * 40
EPOCH = f"{GENERATION}-{SESSION}-" + "b" * 16
COHORTS = EXPECTED_COHORTS


def _insert(connection: sqlite3.Connection, table: str, **values) -> None:
    for field in connection.execute(f"PRAGMA table_info({table})"):
        if field[3] and field[4] is None and field[1] not in values:
            values[field[1]] = 0 if "INT" in field[2] else "0"
    keys = ",".join(values)
    markers = ",".join("?" for _ in values)
    connection.execute(f"INSERT INTO {table} ({keys}) VALUES ({markers})", tuple(values.values()))


@pytest.fixture
def native_evidence(tmp_path):
    state = tmp_path / "data" / "generations" / GENERATION
    state.mkdir(parents=True)
    manifest = {
        "generations": [
            {
                "gen_id": GENERATION,
                "git_commit": COMMIT,
                "git_branch": "main",
                "worktree_path": "",
                "state_dir": str(state),
                "created_at": f"{SESSION}T00:00:00+00:00",
                "status": "active",
                "description": "test gen",
                "run_history": [],
            }
        ]
    }
    (state.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    with sqlite3.connect(db_path) as connection:
        epoch = {
            "epoch_id": EPOCH,
            "generation_id": GENERATION,
            "generation_commit": COMMIT,
            "start_session": SESSION,
            "end_session": None,
            "status": "active",
        }
        _insert(
            connection,
            "metric_epochs",
            epoch_id=EPOCH,
            generation_id=GENERATION,
            schema_version=2,
            status="active",
            start_session=SESSION,
            payload_json=json.dumps(epoch),
        )
        _insert(
            connection,
            "regime_snapshots",
            session=SESSION,
            regime_label="risk_on",
            vix_close=16.5,
            captured_at=f"{SESSION}T20:00:00+00:00",
        )
        for name in COHORTS:
            _insert(
                connection,
                "session_runs",
                session_run_id=name,
                cohort_id=name,
                session=SESSION,
                valid=1,
                invalid_reason="",
                started_at=SESSION,
                completed_at=SESSION,
            )
            _insert(
                connection,
                "account_snapshots",
                snapshot_id=name,
                cohort_id=name,
                epoch_id=EPOCH,
                session=SESSION,
                valid=1,
                invalid_reason="",
                net_equity="5000",
                cash="5000",
                realized_pnl="0",
                unrealized_pnl="0",
            )
            horizon = name.split("_")[1]
            _insert(
                connection,
                "staging_runs",
                staging_run_id=name,
                cohort_id=name,
                session=SESSION,
                epoch_id=EPOCH,
                policy_id=f"foundation-{horizon}",
                completed_at=SESSION,
            )
        for horizon in ("30d", "3m", "6m", "1y"):
            for strategy in get_paper_trade_strategies():
                record = classify_strategy_run(
                    epoch_id=EPOCH,
                    session=date.fromisoformat(SESSION),
                    policy_id=f"foundation-{horizon}",
                    strategy=strategy.name,
                    data_sources=strategy.data_sources,
                    candidates=[],
                    provider_errors={},
                    exception=None,
                )
                payload = asdict(record)
                payload["session"] = SESSION
                _insert(
                    connection,
                    "strategy_health",
                    health_id=record.health_id,
                    epoch_id=EPOCH,
                    session=SESSION,
                    strategy=strategy.name,
                    status=record.status,
                    payload_json=json.dumps(payload),
                )
    return tmp_path, state


def test_clean_session_builds_deterministic_report_without_mutating_sqlite(native_evidence, tmp_path):
    repo, state = native_evidence
    db_path = state / GENERATION_DB_FILENAME
    before = db_path.read_bytes()

    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["schema_version"] == 2
    assert report["generation_id"] == GENERATION
    assert report["generation_commit"] == COMMIT
    assert report["session"] == SESSION
    assert report["epoch_id"] == EPOCH
    assert report["outcome"] == "clean"
    assert report["accounting_valid"] is True
    assert report["input_coverage_valid"] is True
    assert report["staging_complete"] is True
    assert report["staging_valid"] is True
    assert report["performance_claims_withheld"] is False
    assert report["regime"]["regime_label"] == "risk_on"
    assert len(report["cohorts"]) == 16
    assert db_path.read_bytes() == before

    assert build_operational_report(repo, GENERATION, SESSION) == report
    md = render_operational_report(report)
    assert md == render_operational_report(report)
    assert "Outcome: **clean**" in md

    out = tmp_path / "reports"
    paths = write_operational_report(report, out)
    assert paths["json"].name == f"{SESSION}-{GENERATION}-operational-report.json"
    assert paths["markdown"].name == f"{SESSION}-{GENERATION}-operational-report.md"
    assert json.loads(paths["json"].read_text(encoding="utf-8")) == report
    assert paths["markdown"].read_text(encoding="utf-8") == md


def test_degraded_source_health_keeps_valid_accounting_and_redacts_secrets(native_evidence):
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        row = connection.execute(
            "SELECT health_id, payload_json FROM strategy_health WHERE payload_json LIKE '%foundation-30d%' LIMIT 1"
        ).fetchone()
        payload = json.loads(row[1])
        payload["status"] = "data_failure"
        payload["evidence"]["provider_errors"] = {"finnhub": "secret-token-must-not-appear"}
        connection.execute(
            "UPDATE strategy_health SET status = 'data_failure', payload_json = ? WHERE health_id = ?",
            (json.dumps(payload), row[0]),
        )

    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["outcome"] == "degraded"
    assert report["accounting_valid"] is True
    assert report["staging_complete"] is True
    assert report["input_coverage_valid"] is False
    assert report["performance_claims_withheld"] is False
    assert len(report["source_health_failures"]) == 1
    assert report["source_health_failures"][0]["sources"] == ["finnhub"]
    assert "secret-token-must-not-appear" not in json.dumps(report)
    assert "secret-token-must-not-appear" not in render_operational_report(report)


def test_missing_or_failed_book_marks_failed_and_withholds_claims(native_evidence):
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        connection.execute(
            "UPDATE session_runs SET valid = 0, invalid_reason = 'missing mark' WHERE cohort_id = ?",
            (COHORTS[-1],),
        )
    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["outcome"] == "failed"
    assert report["accounting_valid"] is False
    assert report["performance_claims_withheld"] is True
    assert report["cohorts"][COHORTS[-1]]["invalid_reason"] == "missing mark"


def test_incomplete_session_or_missing_manifest_reports_incomplete(native_evidence, tmp_path):
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        connection.execute("DELETE FROM session_runs")
        connection.execute("DELETE FROM staging_runs")
    incomplete = build_operational_report(repo, GENERATION, SESSION)
    assert incomplete["outcome"] == "incomplete"
    assert incomplete["performance_claims_withheld"] is True
    assert {"code": "session_incomplete"} in incomplete["diagnostics"]

    (state.parent / "manifest.json").write_text("{}", encoding="utf-8")
    bad_manifest = build_operational_report(repo, GENERATION, SESSION)
    assert bad_manifest["outcome"] == "incomplete"
    assert {"code": "manifest_invalid"} in bad_manifest["diagnostics"]


def test_candidate_issues_distinguish_short_history_from_real_degradation(native_evidence):
    repo, state = native_evidence
    short_issue = CandidateInputIssue(
        issue_id="candidate_input_issue_" + "d" * 32,
        epoch_id=EPOCH,
        session=date.fromisoformat(SESSION),
        dependency_kind="volatility_history",
        ticker="UI",
        reason_code="insufficient_history",
        created_at=f"{SESSION}T20:00:00+00:00",
    )
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        _insert(
            connection,
            "candidate_input_issues",
            issue_id=short_issue.issue_id,
            epoch_id=EPOCH,
            session=SESSION,
            dependency_kind=short_issue.dependency_kind,
            ticker=short_issue.ticker,
            payload_json=json.dumps({"reason_code": short_issue.reason_code, "detail": "", "affected_cohorts": list(COHORTS)}),
            created_at=short_issue.created_at,
        )

    clean_report = build_operational_report(repo, GENERATION, SESSION)
    assert clean_report["outcome"] == "clean"
    assert clean_report["staging_valid"] is True
    assert len(clean_report["candidate_input_issues"]) == 1

    bar_issue = CandidateInputIssue(
        issue_id="candidate_input_issue_" + "c" * 32,
        epoch_id=EPOCH,
        session=date.fromisoformat(SESSION),
        dependency_kind="reference_bar",
        ticker="NVDA",
        reason_code="invalid_data",
        created_at=f"{SESSION}T20:00:00+00:00",
    )
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        _insert(
            connection,
            "candidate_input_issues",
            issue_id=bar_issue.issue_id,
            epoch_id=EPOCH,
            session=SESSION,
            dependency_kind=bar_issue.dependency_kind,
            ticker=bar_issue.ticker,
            payload_json=json.dumps({"reason_code": bar_issue.reason_code, "detail": "", "affected_cohorts": list(COHORTS)}),
            created_at=bar_issue.created_at,
        )

    degraded_report = build_operational_report(repo, GENERATION, SESSION)
    assert degraded_report["outcome"] == "degraded"
    assert degraded_report["staging_valid"] is False
    assert "NVDA" in render_operational_report(degraded_report)


@pytest.mark.parametrize(
    ("dep_kind", "tampered_payload"),
    [
        ("volatility_history", {"reason_code": "insufficient_history", "extra": "tamper"}),
        ("reference_bar", {"reason_code": "missing_data", "severity": "isolated", "extra": "tamper"}),
        ("reference_bar", {"severity": "isolated"}),
        ("volatility_history", {"reason_code": "insufficient_history", "detail": 123}),
        ("reference_bar", {"reason_code": "bogus_code", "severity": "isolated"}),
        ("reference_bar", {"reason_code": "missing_data", "severity": "isolated", "affected_cohorts": 123}),
    ],
)
def test_operational_report_fails_closed_on_tampered_candidate_issue_payloads(
    native_evidence, dep_kind: str, tampered_payload: dict
):
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        _insert(
            connection,
            "candidate_input_issues",
            issue_id="candidate_input_issue_" + "f" * 32,
            epoch_id=EPOCH,
            session=SESSION,
            dependency_kind=dep_kind,
            ticker="BAD",
            payload_json=json.dumps(tampered_payload),
            created_at=f"{SESSION}T20:00:00+00:00",
        )
    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["outcome"] == "degraded"
    assert report["staging_valid"] is False
    assert len(report["candidate_input_issues"]) == 1
    issue = report["candidate_input_issues"][0]
    assert issue["ticker"] == "BAD"
    assert issue["severity"] == "provider_outage"
    assert issue["affected_cohorts"] == sorted(COHORTS)
    assert not any(a["code"] == "candidate_exclusion_spike" for a in report["quiet_anomalies"])


def test_distinct_fill_ids_count_entries_and_exits_separately(native_evidence):
    repo, state = native_evidence
    db_path = state / GENERATION_DB_FILENAME
    with sqlite3.connect(db_path) as connection:
        for index, side in enumerate(("buy", "short", "sell")):
            _insert(
                connection,
                "order_intents",
                intent_id=f"i{index}",
                cohort_id=COHORTS[0],
                side=side,
                requested_qty=10,
                eligible_session=SESSION,
                price_rule="next_session_open",
                status="filled",
            )
            _insert(
                connection,
                "fills",
                fill_id=f"f{index}",
                cohort_id=COHORTS[0],
                intent_id=f"i{index}",
                side=side,
                session=SESSION,
                quantity=10,
            )
        for index in range(2):
            _insert(
                connection,
                "lots",
                lot_id=f"l{index}",
                fill_id=f"f{index}",
                cohort_id=COHORTS[0],
                ticker="AAA",
                direction="long",
                opened_session=SESSION,
            )
            _insert(
                connection,
                "lot_closures",
                closure_id=f"c{index}",
                cohort_id=COHORTS[0],
                lot_id=f"l{index}",
                fill_id="f2",
                quantity=5,
            )
    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["cohorts"][COHORTS[0]]["fills"] == {"total": 3, "entries": 2, "exits": 1}


@pytest.mark.parametrize(
    ("dep_kind", "reason_code", "payload_extra", "expected_severity", "expected_outcome", "expected_staging_valid"),
    [
        ("reference_bar", "missing_data", {"severity": "isolated"}, "isolated", "clean", True),
        ("volatility_history", "invalid_data", {"severity": "isolated"}, "isolated", "clean", True),
        ("reference_bar", "missing_data", {"severity": "provider_outage"}, "provider_outage", "degraded", False),
        ("volatility_history", "insufficient_history", {"severity": "provider_outage"}, "provider_outage", "degraded", False),
        ("volatility_history", "insufficient_history", {}, "isolated", "clean", True),
        ("reference_bar", "missing_data", {}, "provider_outage", "degraded", False),
        ("volatility_history", "insufficient_history", {"severity": "bogus"}, "provider_outage", "degraded", False),
    ],
)
def test_candidate_issue_severity_governs_staging_valid_and_legacy_backcompat(
    native_evidence,
    dep_kind: str,
    reason_code: str,
    payload_extra: dict[str, object],
    expected_severity: str,
    expected_outcome: str,
    expected_staging_valid: bool,
):
    repo, state = native_evidence
    payload = {
        "reason_code": reason_code,
        "detail": "fixture",
        "affected_cohorts": list(COHORTS),
        **payload_extra,
    }
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as connection:
        _insert(
            connection,
            "candidate_input_issues",
            issue_id="candidate_input_issue_" + "e" * 32,
            epoch_id=EPOCH,
            session=SESSION,
            dependency_kind=dep_kind,
            ticker="PFX",
            payload_json=json.dumps(payload),
            created_at=f"{SESSION}T20:00:00+00:00",
        )

    report = build_operational_report(repo, GENERATION, SESSION)
    assert report["outcome"] == expected_outcome
    assert report["staging_valid"] is expected_staging_valid
    assert len(report["candidate_input_issues"]) == 1
    assert report["candidate_input_issues"][0]["severity"] == expected_severity
