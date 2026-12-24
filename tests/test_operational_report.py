"""Tests for single-pass read-only SQLite operational reporting."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date
import json
import sqlite3

import pytest

from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.modules import get_paper_trade_strategies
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
    connection.execute(f"INSERT INTO {table} ({keys}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


@pytest.fixture
def native_evidence(tmp_path):
    state = tmp_path / "data" / "generations" / GENERATION
    state.mkdir(parents=True)
    (state.parent / "manifest.json").write_text(json.dumps({"generations": [{
        "gen_id": GENERATION, "git_commit": COMMIT, "git_branch": "main", "worktree_path": "",
        "state_dir": str(state), "created_at": f"{SESSION}T00:00:00+00:00", "status": "active",
        "description": "test gen", "run_history": [],
    }]}), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    with sqlite3.connect(db_path) as conn:
        _insert(conn, "metric_epochs", epoch_id=EPOCH, generation_id=GENERATION, schema_version=2, status="active",
                start_session=SESSION, payload_json=json.dumps({"epoch_id": EPOCH, "generation_id": GENERATION, "generation_commit": COMMIT, "start_session": SESSION, "end_session": None, "status": "active"}))
        _insert(conn, "regime_snapshots", session=SESSION, regime_label="risk_on", vix_close=16.5, captured_at=f"{SESSION}T20:00:00+00:00")
        for name in COHORTS:
            _insert(conn, "session_runs", session_run_id=name, cohort_id=name, session=SESSION, valid=1, invalid_reason="", started_at=SESSION, completed_at=SESSION)
            _insert(conn, "account_snapshots", snapshot_id=name, cohort_id=name, epoch_id=EPOCH, session=SESSION, valid=1, invalid_reason="", net_equity="5000", cash="5000", realized_pnl="0", unrealized_pnl="0")
            _insert(conn, "staging_runs", staging_run_id=name, cohort_id=name, session=SESSION, epoch_id=EPOCH, policy_id=f"foundation-{name.split('_')[1]}", completed_at=SESSION)
        for horizon in ("30d", "3m", "6m", "1y"):
            for strat in get_paper_trade_strategies():
                rec = classify_strategy_run(epoch_id=EPOCH, session=date.fromisoformat(SESSION), policy_id=f"foundation-{horizon}", strategy=strat.name, data_sources=strat.data_sources, candidates=[], provider_errors={}, exception=None)
                p = {**asdict(rec), "session": SESSION}
                _insert(conn, "strategy_health", health_id=rec.health_id, epoch_id=EPOCH, session=SESSION, strategy=strat.name, status=rec.status, payload_json=json.dumps(p))
    return tmp_path, state


def test_clean_report_determinism_degraded_redaction_failed_incomplete_and_fill_counts(native_evidence, tmp_path) -> None:
    repo, state = native_evidence
    db_path = state / GENERATION_DB_FILENAME
    before = db_path.read_bytes()

    rep = build_operational_report(repo, GENERATION, SESSION)
    assert rep["outcome"] == "clean" and rep["accounting_valid"] is True and rep["staging_valid"] is True and len(rep["cohorts"]) == 16
    assert db_path.read_bytes() == before and build_operational_report(repo, GENERATION, SESSION) == rep
    md = render_operational_report(rep)
    assert "Outcome: **clean**" in md and md == render_operational_report(rep)
    paths = write_operational_report(rep, tmp_path / "reports")
    assert json.loads(paths["json"].read_text()) == rep and paths["markdown"].read_text() == md

    # Degraded source health keeps accounting valid and redacts secret provider error text.
    with sqlite3.connect(db_path) as conn:
        hid, raw = conn.execute("SELECT health_id, payload_json FROM strategy_health WHERE payload_json LIKE '%foundation-30d%' LIMIT 1").fetchone()
        p = json.loads(raw)
        p["status"] = "data_failure"
        p["evidence"]["provider_errors"] = {"finnhub": "secret-token-must-not-appear"}
        conn.execute("UPDATE strategy_health SET status = 'data_failure', payload_json = ? WHERE health_id = ?", (json.dumps(p), hid))
    deg = build_operational_report(repo, GENERATION, SESSION)
    assert deg["outcome"] == "degraded" and deg["accounting_valid"] is True and deg["input_coverage_valid"] is False
    assert "secret-token-must-not-appear" not in json.dumps(deg) and "secret-token-must-not-appear" not in render_operational_report(deg)

    # Failed book withholds performance claims.
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE session_runs SET valid = 0, invalid_reason = 'missing mark' WHERE cohort_id = ?", (COHORTS[-1],))
    failed = build_operational_report(repo, GENERATION, SESSION)
    assert failed["outcome"] == "failed" and failed["accounting_valid"] is False and failed["performance_claims_withheld"] is True

    # Incomplete session & invalid manifest.
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM session_runs")
        conn.execute("DELETE FROM staging_runs")
    assert {"code": "session_incomplete"} in build_operational_report(repo, GENERATION, SESSION)["diagnostics"]
    (state.parent / "manifest.json").write_text("{}", encoding="utf-8")
    assert {"code": "manifest_invalid"} in build_operational_report(repo, GENERATION, SESSION)["diagnostics"]


def test_distinct_fill_ids_count_entries_and_exits_separately(native_evidence) -> None:
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as conn:
        for i, side in enumerate(("buy", "short", "sell")):
            _insert(conn, "order_intents", intent_id=f"i{i}", cohort_id=COHORTS[0], side=side, requested_qty=10, eligible_session=SESSION, price_rule="next_session_open", status="filled")
            _insert(conn, "fills", fill_id=f"f{i}", cohort_id=COHORTS[0], intent_id=f"i{i}", side=side, session=SESSION, quantity=10)
        for i in range(2):
            _insert(conn, "lots", lot_id=f"l{i}", fill_id=f"f{i}", cohort_id=COHORTS[0], ticker="AAA", direction="long", opened_session=SESSION)
            _insert(conn, "lot_closures", closure_id=f"c{i}", cohort_id=COHORTS[0], lot_id=f"l{i}", fill_id="f2", quantity=5)
    assert build_operational_report(repo, GENERATION, SESSION)["cohorts"][COHORTS[0]]["fills"] == {"total": 3, "entries": 2, "exits": 1}


@pytest.mark.parametrize(("dep_kind", "tampered"), [
    ("volatility_history", {"reason_code": "insufficient_history", "extra": "tamper"}),
    ("reference_bar", {"reason_code": "missing_data", "severity": "isolated", "extra": "tamper"}),
    ("reference_bar", {"severity": "isolated"}),
    ("volatility_history", {"reason_code": "insufficient_history", "detail": 123}),
    ("reference_bar", {"reason_code": "bogus_code", "severity": "isolated"}),
    ("reference_bar", {"reason_code": "missing_data", "severity": "isolated", "affected_cohorts": 123}),
])
def test_operational_report_fails_closed_on_tampered_candidate_issues(native_evidence, dep_kind: str, tampered: dict) -> None:
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as conn:
        _insert(conn, "candidate_input_issues", issue_id="candidate_input_issue_" + "f" * 32, epoch_id=EPOCH, session=SESSION,
                dependency_kind=dep_kind, ticker="BAD", payload_json=json.dumps(tampered), created_at=f"{SESSION}T20:00:00+00:00")
    rep = build_operational_report(repo, GENERATION, SESSION)
    assert rep["outcome"] == "degraded" and rep["staging_valid"] is False and rep["candidate_input_issues"][0]["severity"] == "provider_outage"


@pytest.mark.parametrize(("dep_kind", "reason_code", "extra", "exp_sev", "exp_out", "exp_valid"), [
    ("reference_bar", "missing_data", {"severity": "isolated"}, "isolated", "clean", True),
    ("volatility_history", "invalid_data", {"severity": "isolated"}, "isolated", "clean", True),
    ("reference_bar", "missing_data", {"severity": "provider_outage"}, "provider_outage", "degraded", False),
    ("volatility_history", "insufficient_history", {"severity": "provider_outage"}, "provider_outage", "degraded", False),
    ("volatility_history", "insufficient_history", {}, "isolated", "clean", True),
    ("reference_bar", "missing_data", {}, "provider_outage", "degraded", False),
    ("volatility_history", "insufficient_history", {"severity": "bogus"}, "provider_outage", "degraded", False),
])
def test_candidate_issue_severity_governs_staging_valid(native_evidence, dep_kind, reason_code, extra, exp_sev, exp_out, exp_valid) -> None:
    repo, state = native_evidence
    with sqlite3.connect(state / GENERATION_DB_FILENAME) as conn:
        _insert(conn, "candidate_input_issues", issue_id="candidate_input_issue_" + "e" * 32, epoch_id=EPOCH, session=SESSION,
                dependency_kind=dep_kind, ticker="PFX", payload_json=json.dumps({"reason_code": reason_code, "detail": "f", "affected_cohorts": list(COHORTS), **extra}), created_at=f"{SESSION}T20:00:00+00:00")
    rep = build_operational_report(repo, GENERATION, SESSION)
    assert (rep["outcome"], rep["staging_valid"], rep["candidate_input_issues"][0]["severity"]) == (exp_out, exp_valid, exp_sev)
