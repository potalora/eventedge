"""Tiered offline long-haul soak, fault-injection, and causality test suite.

- Unmarked tests: fast PR suite (< 8s target) exercising matrix layout,
  multi-regime transitions, fault matrix (including HTTP 429, cold-start DB reopens,
  mid-P0 rollback hash check, idempotent replay), Gemini 4 HTTP stub, delayed dividend
  enrichment, reverse-split pending entry, strategy stop-loss exit, counterfactual
  future-mutation causality proof, and CLI closure.
- ``@pytest.mark.soak``: full 1-year (252-session) matrix (16 books) run +
  same-seed determinism + O(N^2) scaling regression.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics

import pytest

from tests.conftest import deny_live_sockets
from tests.long_haul import (
    DEFAULT_START_DATE,
    EXPECTED_MATRIX_SIZE_TIERS,
    FaultEvent,
    FaultSchedule,
    HIGH_VOL_TICKER,
    QUARANTINE_TICKER,
    REVERSE_SPLIT_TICKER,
    SessionOracle,
    SoakConfig,
    SoakReport,
    SyntheticMarket,
    VirtualBorrowSource,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualPriceSource,
    build_soak_generation_config,
    normalized_db_state_hash,
    run_pipeline_closure,
    run_soak,
    verify_matrix_size_tier_health,
)
from tests.long_haul.__main__ import main as soak_cli_main


@pytest.fixture(autouse=True)
def _block_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _soak_env_seed() -> int:
    return int(os.environ.get("EVENTEDGE_SOAK_SEED", "2026"))


def _soak_env_sessions() -> int:
    return int(os.environ.get("EVENTEDGE_SOAK_SESSIONS", "252"))


# ===========================================================================
# Fast PR suite (unmarked)
# ===========================================================================


def test_fast_matrix_multiregime_faults_and_closure(tmp_path: Path) -> None:
    """24-session 16-book matrix run with faults, cold-start reopens, regimes, and CLI closure."""
    sessions = 24
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=sessions,
            layout="matrix",
            use_llm=False,
            start_date=date(2026, 3, 25),  # crosses Mar->Apr growing-season boundary
            check_quick_check_every_session=True,
            reopen_every=10,
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 16
    assert report.quick_check == "ok"
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert report.reopens_count == 2
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.short_fills > 0
    assert report.borrow_accruals > 0
    assert report.flagged_borrow_accruals > 0
    assert report.late_signals_seen > 0
    assert report.faults_injected >= 6
    # Verify real multi-regime classification (zero "unknown")
    assert "unknown" not in report.regimes_seen
    assert {"benign", "stressed"}.issubset(set(report.regimes_seen)), f"regimes={report.regimes_seen}"
    # Verify cross-tier telemetry covers all 4 matrix size tiers with non-zero fills
    assert set(report.fills_by_size_tier.keys()) == set(EXPECTED_MATRIX_SIZE_TIERS)
    assert set(report.min_value_rejections_by_size_tier.keys()) == set(EXPECTED_MATRIX_SIZE_TIERS)
    assert set(report.entry_terminal_by_size_tier.keys()) == set(EXPECTED_MATRIX_SIZE_TIERS)
    assert report.short_fills_by_size_tier["5k"] == 0 and report.short_fills_by_size_tier["10k"] == 0
    assert report.short_fills_by_size_tier["50k"] > 0 and report.short_fills_by_size_tier["100k"] > 0
    for tier in EXPECTED_MATRIX_SIZE_TIERS:
        assert report.fills_by_size_tier[tier] > 0, f"matrix tier {tier} had 0 fills: {report.fills_by_size_tier}"
        assert report.entry_terminal_by_size_tier[tier] > 0

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        # High-volatility small/mid-cap ticker HVOL emitted signals and filled on small books
        hvol_signals = int(
            conn.execute("SELECT COUNT(*) FROM signals WHERE ticker = ?", (HIGH_VOL_TICKER,)).fetchone()[0]
        )
        assert hvol_signals >= 1, "expected HVOL earnings-call signals in matrix soak"
        hvol_small_fills = int(
            conn.execute(
                """SELECT COUNT(*) FROM fills f
                   JOIN intent_signals isig
                     ON isig.intent_id = f.intent_id
                    AND isig.cohort_id = f.cohort_id
                    AND isig.signal_order = 0
                   JOIN signals s ON s.signal_id = isig.signal_id
                   WHERE s.ticker = ?
                     AND (f.cohort_id LIKE '%_size_5k' OR f.cohort_id LIKE '%_size_10k')""",
                (HIGH_VOL_TICKER,),
            ).fetchone()[0]
        )
        assert hvol_small_fills >= 1, "expected HVOL fills on 5k/10k matrix books"
        # Candidate-only missing bar quarantined cleanly
        assert int(conn.execute("SELECT COUNT(*) FROM candidate_input_issues WHERE ticker = 'QRTN'").fetchone()[0]) >= 1
        # HTTP 429 rate-limit burst propagated cleanly into strategy_health (not swallowed by TypeError)
        rate_limit_hits = conn.execute(
            """SELECT COUNT(*) FROM strategy_health
               WHERE strategy = 'govt_contracts' AND status = 'data_failure'
                 AND payload_json LIKE '%429%'"""
        ).fetchone()[0]
        assert int(rate_limit_hits) >= 1, "expected HTTP 429 status recorded in strategy_health"
        # Unmuted Apr-Sep weather_ag actually screened candidates under use_llm=False
        ag_signals = conn.execute(
            "SELECT COUNT(*) FROM signals WHERE strategy = 'weather_ag'"
        ).fetchone()[0]
        assert int(ag_signals) >= 1, "expected Apr-Sep weather_ag candidates even with use_llm=False"
        # Reverse 1:2 split on unheld RVSP exercised on pending entry intent
        rvsp_actions = conn.execute(
            "SELECT COUNT(*) FROM corporate_actions WHERE ticker = ? AND action_type = 'split'",
            (REVERSE_SPLIT_TICKER,),
        ).fetchone()[0]
        assert int(rvsp_actions) >= 1
        # Strategy check_exit stop-loss superseded at least one resting stop
        superseded = conn.execute(
            """SELECT COUNT(*) FROM order_intents
               WHERE status = 'cancelled' AND terminal_reason = 'strategy exit superseded resting stop'"""
        ).fetchone()[0]
        assert int(superseded) >= 1, "expected strategy check_exit stop_loss to supersede resting stop"
    finally:
        conn.close()

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=report.last_session,
        expected_sessions=sessions,
        horizon="3m",
    )
    assert closure["ok"], f"closure failures={closure['failures']}"


def test_fast_matrix_llm_stub_thought_parts_and_retry(tmp_path: Path) -> None:
    """20-session 16-book matrix run exercising Gemini 4 thought parts, fenced JSON, and 503 retry."""
    sessions = 20
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2027,
            sessions=sessions,
            layout="matrix",
            use_llm=True,
            start_date=date(2026, 5, 1),
            reopen_every=10,
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 16
    assert report.reopens_count == 1
    assert report.llm_calls > 0
    assert report.llm_retries >= 1
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert "unknown" not in report.regimes_seen
    assert set(report.fills_by_size_tier.keys()) == set(EXPECTED_MATRIX_SIZE_TIERS)

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=report.last_session,
        expected_sessions=sessions,
        horizon="3m",
    )
    assert closure["ok"], f"closure failures={closure['failures']}"


def test_counterfactual_future_mutation_causality_proof(tmp_path: Path) -> None:
    """Point-in-time proof: mutating ALL bars/events/signals at t+1..T produces byte-identical DB at t."""
    total, cutoff = 22, 11
    base_market = SyntheticMarket.generate(seed=31415, session_count=total)
    mutated_market = base_market.with_future_mutated(cutoff, mutation_seed=99999)

    base_prefix = SyntheticMarket(**{**base_market.__dict__, "sessions": base_market.sessions[: cutoff + 1]})
    mutated_prefix = SyntheticMarket(**{**mutated_market.__dict__, "sessions": mutated_market.sessions[: cutoff + 1]})

    no_faults = FaultSchedule()
    rep_base = run_soak(
        tmp_path / "base",
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="matrix", faults=no_faults, reopen_every=0),
        market=base_prefix,
    )
    rep_mut = run_soak(
        tmp_path / "mutated",
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="matrix", faults=no_faults, reopen_every=0),
        market=mutated_prefix,
    )

    assert rep_base.ok and rep_mut.ok
    assert rep_base.total_fills > 0
    assert normalized_db_state_hash(rep_base.db_path) == normalized_db_state_hash(rep_mut.db_path)


def test_tier2_outage_isolated_to_affected_strategy(tmp_path: Path) -> None:
    """A single Tier-2 CFTC outage fails only commodity_macro and recovers cleanly next session."""
    faults = FaultSchedule.from_events([FaultEvent(session_index=4, kind="tier2_outage", target="cftc")])
    market = SyntheticMarket.generate(seed=404, session_count=8)
    report = run_soak(tmp_path, SoakConfig(seed=404, sessions=8, layout="matrix", faults=faults, reopen_every=0), market=market)
    assert report.ok, f"violations={report.violations[:5]}"

    outage_day, recovery_day = market.sessions[4].isoformat(), market.sessions[5].isoformat()
    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        outage_h = dict(conn.execute("SELECT strategy, status FROM strategy_health WHERE session = ?", (outage_day,)))
        recovery_h = dict(conn.execute("SELECT strategy, status FROM strategy_health WHERE session = ?", (recovery_day,)))
        valid_snaps = int(conn.execute("SELECT COUNT(*) FROM account_snapshots WHERE session = ? AND valid = 1", (outage_day,)).fetchone()[0])
    finally:
        conn.close()

    assert outage_h["commodity_macro"] == "data_failure"
    assert outage_h["earnings_call"] in {"signals", "legitimate_no_event"}
    assert outage_h["govt_contracts"] in {"signals", "legitimate_no_event"}
    assert recovery_h["commodity_macro"] in {"signals", "legitimate_no_event"}
    assert valid_snaps == 16


def test_cli_entrypoint_json_contract(tmp_path: Path) -> None:
    """CLI entrypoint exits 0 and emits strict JSON matching dress_rehearsal ergonomics."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = soak_cli_main(["--sessions", "10", "--seed", "77", "--layout", "matrix", "--tmp-dir", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["ok"] is True
    assert payload["sessions"] == 10 and payload["seed"] == 77
    assert payload["failures"] == []
    assert payload["runs"]["matrix"]["ok"] is True
    assert payload["closures"]["matrix"]["ok"] is True


def test_apr_sep_noaa_volatile_same_day_retry_bug(tmp_path: Path) -> None:
    """Apr-Sep same-day Phase-3/4 retry with mutated NOAA acquired_at/cache_hit should succeed cleanly."""
    faults = FaultSchedule.from_events([FaultEvent(session_index=3, kind="noaa_volatile_retry", target="noaa")])
    report = run_soak(
        tmp_path,
        SoakConfig(seed=501, sessions=6, layout="matrix", start_date=date(2026, 5, 1), faults=faults, reopen_every=0),
    )
    assert report.ok, f"violations={report.violations[:3]}"


def test_post_midnight_catchup_unsettled_dividend_bug(tmp_path: Path) -> None:
    """Running a catch-up session past midnight ET with an unsettled dividend should not invalidate the epoch."""
    # Delayed dividend accrues on session 3 (AAPL held from session 1) and enriches on session 5
    faults = FaultSchedule.from_events([FaultEvent(session_index=5, kind="post_midnight_catchup", target="clock")])
    report = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=12, layout="matrix", start_date=DEFAULT_START_DATE, faults=faults, reopen_every=0),
    )
    assert report.ok, f"violations={report.violations[:3]}"


def test_usaspending_mixed_partial_crosswalk_soak_clean(tmp_path: Path) -> None:
    """Short no-fault soak with mixed USASpending partial-crosswalk awards stays clean end-to-end."""
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=7,
            layout="matrix",
            use_llm=True,
            start_date=date(2026, 5, 1),
            faults=FaultSchedule(),
            reopen_every=0,
        ),
    )
    assert report.ok, f"violations={report.violations[:5]}"

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """SELECT session, status, payload_json
               FROM strategy_health
               WHERE strategy = 'govt_contracts'
               ORDER BY session"""
        ).fetchall()
        govt_signals = int(
            conn.execute("SELECT COUNT(*) FROM signals WHERE strategy = 'govt_contracts'").fetchone()[0]
        )
    finally:
        conn.close()

    mixed_sessions: list[str] = []
    for sess, status, raw_payload in rows:
        payload = json.loads(raw_payload)
        ev = payload.get("evidence", {})
        usa_cov = (ev.get("source_coverage") or {}).get("usaspending") or {}
        attr = usa_cov.get("issuer_attribution") or {}
        if attr.get("complete") is False:
            mixed_sessions.append(str(sess))
            assert status == "signals", f"unexpected status={status!r} on mixed session {sess}: {ev}"
            assert attr.get("verified", 0) >= 1
            assert attr.get("verified_no_listed_target", 0) >= 1
            assert attr.get("unresolved", 0) >= 1
            assert attr.get("lookup_failures") == 0
            assert "verified_no_listed_target" in (ev.get("non_actionable_reasons") or [])
            assert int(ev.get("excluded_count", 0)) >= 1
            assert not ev.get("provider_errors")

    assert len(mixed_sessions) >= 2, f"expected >=2 mixed USASpending sessions, saw {mixed_sessions}"
    assert govt_signals >= 2, f"expected actionable govt_contracts signals, saw {govt_signals}"


def test_fast_llm_five_strategy_activity_fills_and_clean_outcome(tmp_path: Path) -> None:
    """Fast --use-llm Apr-Sep matrix run with long_only=False: all 5 strategies signal, fill, and stay clean."""
    sessions = 16
    expected_strategies = {
        "earnings_call",
        "supply_chain",
        "govt_contracts",
        "weather_ag",
        "commodity_macro",
    }
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=sessions,
            layout="matrix",
            use_llm=True,
            long_only=False,
            start_date=date(2026, 5, 1),
            faults=FaultSchedule(),
            write_operational_reports=True,
            reopen_every=0,
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.violations == ()
    assert report.sessions_run == sessions
    assert report.cohorts_count == 16
    assert report.llm_calls > 0
    assert "unknown" not in report.regimes_seen

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        signal_counts = dict(
            conn.execute("SELECT strategy, COUNT(*) FROM signals GROUP BY strategy").fetchall()
        )
        fill_counts = dict(
            conn.execute(
                """SELECT s.strategy, COUNT(*)
                   FROM fills f
                   JOIN intent_signals isig
                     ON isig.intent_id = f.intent_id
                    AND isig.cohort_id = f.cohort_id
                    AND isig.signal_order = 0
                   JOIN signals s ON s.signal_id = isig.signal_id
                   GROUP BY s.strategy"""
            ).fetchall()
        )
        short_staged = int(
            conn.execute("SELECT COUNT(*) FROM order_intents WHERE side = 'short'").fetchone()[0]
        )
        health_rows = conn.execute(
            "SELECT session, strategy, status FROM strategy_health"
        ).fetchall()
        committee_rows = conn.execute(
            "SELECT cohort_id, session, payload_json FROM committee_decisions"
        ).fetchall()
    finally:
        conn.close()

    assert expected_strategies.issubset(signal_counts.keys()), f"missing signals: {signal_counts}"
    assert expected_strategies.issubset(fill_counts.keys()), f"missing fills: {fill_counts}"
    for strat in expected_strategies:
        assert int(signal_counts[strat]) >= 1, f"{strat} emitted 0 signals"
        assert int(fill_counts[strat]) >= 1, f"{strat} produced 0 fills"
    assert short_staged >= 1, "expected long_only=False to stage at least one short order intent"

    assert len(health_rows) == sessions * len(expected_strategies) * 4
    unhealthy = [r for r in health_rows if r[2] not in {"signals", "legitimate_no_event", "disabled_by_policy"}]
    assert unhealthy == [], f"unexpected unhealthy strategy_health rows: {unhealthy[:5]}"

    assert len(committee_rows) == sessions * report.cohorts_count
    for cid, sess, raw_payload in committee_rows:
        payload = json.loads(raw_payload)
        status = payload.get("status")
        assert isinstance(status, dict)
        assert not status.get("degraded"), f"degraded committee decision for {cid} on {sess}: {status}"
        assert status.get("status") not in {"degraded", "failed"}, f"failed committee for {cid} on {sess}: {status}"

    report_files = sorted((tmp_path / "docs" / "reports").glob(f"*-{report.gen_id}-operational-report.json"))
    assert len(report_files) == sessions
    for rep_file in report_files:
        op_rep = json.loads(rep_file.read_text(encoding="utf-8"))
        assert op_rep["outcome"] == "clean", f"{rep_file.name}: outcome={op_rep['outcome']!r}"
        assert op_rep["input_coverage_valid"] is True
        assert op_rep["staging_valid"] is True
        assert op_rep["source_health_failures"] == []
        assert op_rep["candidate_input_issues"] == []
        assert op_rep["diagnostics"] == []

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=report.last_session,
        expected_sessions=sessions,
        horizon="3m",
    )
    assert closure["ok"], f"closure failures={closure['failures']}"


def test_session_oracle_fails_closed_on_hardened_defects(tmp_path: Path) -> None:
    """Verify SessionOracle fails closed on snapshot gaps, orphan fills, health defects, and degraded committees."""
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=4,
            layout="matrix",
            use_llm=True,
            start_date=date(2026, 5, 1),
            faults=FaultSchedule(),
            write_operational_reports=True,
            reopen_every=0,
        ),
    )
    assert report.ok
    last_day = date.fromisoformat(report.last_session)
    op_rep = json.loads(
        (tmp_path / "docs" / "reports" / f"{report.last_session}-{report.gen_id}-operational-report.json").read_text(
            encoding="utf-8"
        )
    )
    epoch_id = str(op_rep["epoch_id"])
    oracle = SessionOracle(check_quick_check=False)
    expected_strategies = ("commodity_macro", "earnings_call", "govt_contracts", "supply_chain", "weather_ag")
    expected_policies = ("foundation-30d", "foundation-3m", "foundation-6m", "foundation-1y")

    def _copy_conn(label: str) -> sqlite3.Connection:
        dst = tmp_path / f"{label}.sqlite3"
        src = sqlite3.connect(report.db_path)
        out = sqlite3.connect(dst)
        src.backup(out)
        src.close()
        return out

    # 1. Invalid account_snapshot (valid=0) must fail closed (never silently continue)
    c1 = _copy_conn("invalid_snap")
    try:
        c1.execute(
            "UPDATE account_snapshots SET valid = 0, invalid_reason = 'injected' WHERE session = ? AND cohort_id = 'horizon_3m_size_100k'",
            (report.last_session,),
        )
        c1.commit()
        rules = {v.rule for v in oracle.verify_session(c1, last_day, epoch_id=epoch_id, operational_report=op_rep)}
        assert "account_snapshot_invalid" in rules
    finally:
        c1.close()

    # 2. Missing account_snapshot must fail closed
    c2 = _copy_conn("missing_snap")
    try:
        c2.execute(
            "DELETE FROM account_snapshots WHERE session = ? AND cohort_id = 'horizon_3m_size_100k'",
            (report.last_session,),
        )
        c2.commit()
        rules = {v.rule for v in oracle.verify_session(c2, last_day, epoch_id=epoch_id, operational_report=op_rep)}
        assert "account_snapshot_missing" in rules
    finally:
        c2.close()

    # 3. Orphan fill missing cohort-scoped intent_signals link must fail closed
    c3 = _copy_conn("orphan_fill")
    try:
        fill_row = c3.execute("SELECT session, cohort_id, intent_id FROM fills LIMIT 1").fetchone()
        assert fill_row is not None
        fill_sess, fill_cid, fill_iid = str(fill_row[0]), str(fill_row[1]), str(fill_row[2])
        c3.execute("DELETE FROM intent_signals WHERE intent_id = ? AND cohort_id = ?", (fill_iid, fill_cid))
        c3.commit()
        rules = {v.rule for v in oracle.verify_session(c3, date.fromisoformat(fill_sess), epoch_id=epoch_id)}
        assert "orphan_fill_signal_link" in rules
    finally:
        c3.close()

    # 4. Missing strategy_health row & unscheduled strategy_defect / data_failure must fail closed;
    #    use_llm=False allows ONLY provider_errors == {"analysis": "required_evidence_unavailable"} on LLM-mandatory strategies.
    c4 = _copy_conn("health_defects")
    try:
        c4.execute(
            "DELETE FROM strategy_health WHERE session = ? AND strategy = 'govt_contracts' AND json_extract(payload_json, '$.policy_id') = 'foundation-3m'",
            (report.last_session,),
        )
        c4.execute(
            """UPDATE strategy_health
               SET status = 'strategy_defect'
               WHERE session = ? AND strategy = 'earnings_call' AND json_extract(payload_json, '$.policy_id') = 'foundation-3m'""",
            (report.last_session,),
        )
        c4.execute(
            """UPDATE strategy_health
               SET status = 'data_failure',
                   payload_json = ?
               WHERE session = ? AND strategy = 'weather_ag' AND json_extract(payload_json, '$.policy_id') = 'foundation-3m'""",
            (
                json.dumps(
                    {
                        "policy_id": "foundation-3m",
                        "evidence": {"provider_errors": {"analysis": "required_evidence_unavailable"}},
                    }
                ),
                report.last_session,
            ),
        )
        c4.commit()
        v_llm_on = oracle.verify_session(
            c4,
            last_day,
            epoch_id=epoch_id,
            expected_strategies=expected_strategies,
            expected_policy_ids=expected_policies,
            allow_llm_unavailable_data_failure=False,
        )
        rules_on = {v.rule for v in v_llm_on}
        assert {"missing_strategy_health", "unexpected_strategy_defect", "unexpected_strategy_data_failure"}.issubset(
            rules_on
        )
        v_llm_off = oracle.verify_session(
            c4,
            last_day,
            epoch_id=epoch_id,
            expected_strategies=expected_strategies,
            expected_policy_ids=expected_policies,
            allow_llm_unavailable_data_failure=True,
        )
        rules_off = {v.rule for v in v_llm_off}
        assert "unexpected_strategy_data_failure" not in rules_off
        assert {"missing_strategy_health", "unexpected_strategy_defect"}.issubset(rules_off)
    finally:
        c4.close()

    # 5. Degraded committee_decisions row + non-clean operational_report fail closed
    c5 = _copy_conn("degraded_committee")
    try:
        c5.execute(
            """UPDATE committee_decisions
               SET payload_json = ?
               WHERE session = ? AND cohort_id = 'horizon_3m_size_100k'""",
            (
                json.dumps({"status": {"status": "degraded", "degraded": True, "reason": "injected"}}),
                report.last_session,
            ),
        )
        c5.commit()
        v5 = oracle.verify_session(
            c5,
            last_day,
            epoch_id=epoch_id,
            operational_report={**op_rep, "diagnostics": ["injected_diag"]},
            require_clean_outcome=True,
        )
        rules5 = {v.rule for v in v5}
        assert {"committee_decision_degraded", "outcome_consistency", "unexpected_degraded_session"}.issubset(rules5)
    finally:
        c5.close()

    # 6. Isolated candidate_input_issues pass require_clean_outcome=True; provider_outage fails closed
    ro_conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        v_isolated = oracle.verify_session(
            ro_conn,
            last_day,
            epoch_id=epoch_id,
            operational_report={
                **op_rep,
                "candidate_input_issues": [
                    {
                        "ticker": QUARANTINE_TICKER,
                        "dependency_kind": "candidate_daily_bar",
                        "reason_code": "missing_data",
                        "severity": "isolated",
                    }
                ],
            },
            require_clean_outcome=True,
        )
        assert v_isolated == [], f"isolated issue should pass require_clean_outcome: {v_isolated}"

        v_outage = oracle.verify_session(
            ro_conn,
            last_day,
            epoch_id=epoch_id,
            operational_report={
                **op_rep,
                "candidate_input_issues": [
                    {
                        "ticker": QUARANTINE_TICKER,
                        "dependency_kind": "candidate_daily_bar",
                        "reason_code": "provider_error",
                        "severity": "provider_outage",
                    }
                ],
            },
            require_clean_outcome=True,
        )
        assert "unexpected_degraded_session" in {v.rule for v in v_outage}
    finally:
        ro_conn.close()


def test_virtual_price_source_liquidity_metrics_and_finnhub_dedup_arg() -> None:
    """Verify VirtualPriceSource.fetch_liquidity_metrics (19/20 QRTN on fault) and Finnhub prior-key kwarg."""
    market = SyntheticMarket.generate(seed=2026, session_count=10, start_date=DEFAULT_START_DATE)
    faults = FaultSchedule.from_events(
        [FaultEvent(session_index=4, kind="missing_candidate_bar", target=QUARANTINE_TICKER)]
    )
    clock = VirtualClock()
    fault_day = market.sessions[4]
    clock.advance_to_session(fault_day)

    vps = VirtualPriceSource(market, clock, faults)
    res = vps.fetch_liquidity_metrics(
        [HIGH_VOL_TICKER, REVERSE_SPLIT_TICKER, "AAPL", QUARANTINE_TICKER, "NOPE", " aapl "],
        fault_day,
        lookback_sessions=20,
        now=clock.utc_now(),
    )
    assert res.provider_outage is False
    assert set(res.metrics.keys()) == {HIGH_VOL_TICKER, REVERSE_SPLIT_TICKER, "AAPL", QUARANTINE_TICKER, "NOPE"}

    for healthy_tk in (HIGH_VOL_TICKER, REVERSE_SPLIT_TICKER, "AAPL"):
        m = res.metrics[healthy_tk]
        assert m.active_bars == 20
        assert m.window_sessions == 20
        assert isinstance(m.latest_close, Decimal)
        assert isinstance(m.median_dollar_volume, Decimal)
        assert m.passes_liquidity_gate() is True

    qrtn = res.metrics[QUARANTINE_TICKER]
    assert qrtn.active_bars == 19
    assert qrtn.window_sessions == 20
    assert qrtn.latest_close == market.bars[(QUARANTINE_TICKER, market.sessions[3])].close
    assert isinstance(qrtn.median_dollar_volume, Decimal)
    assert qrtn.passes_liquidity_gate() is True

    nope = res.metrics["NOPE"]
    assert nope.active_bars == 0
    assert nope.latest_close is None
    assert nope.median_dollar_volume is None
    assert nope.passes_liquidity_gate() is False

    gen_cfg = build_soak_generation_config("matrix")
    vda = VirtualDataAcquisition(gen_cfg, market, clock, faults, use_llm=False)
    fh = vda.fetch_finnhub_data(
        fault_day.isoformat(),
        prior_earnings_event_keys={"earnings_call:AAPL:2026:1"},
    )
    assert any(row.get("symbol") == QUARANTINE_TICKER for row in fh["earnings_calendar"])


def test_hvol_ticker_isolation_and_matrix_size_tier_health_gate() -> None:
    """Verify HVOL exhibits ~65% annualized vol without shifting earnings_pool, and tier gate enforces bounds."""
    market = SyntheticMarket.generate(seed=2026, session_count=60, start_date=DEFAULT_START_DATE)
    closes = [float(market.bars[(HIGH_VOL_TICKER, d)].close) for d in market.all_sessions]
    log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    ann_vol = statistics.stdev(log_rets) * math.sqrt(252)
    assert 0.50 <= ann_vol <= 0.90, f"unexpected HVOL annualized volatility={ann_vol:.3f}"

    # Existing earnings_pool indices 0, 2, 4, 6 remain AAPL, MSFT, AMZN, NVDA (split windows intact)
    expected_early = {0: "AAPL", 2: "MSFT", 4: "AMZN", 6: "NVDA"}
    for idx, expected_sym in expected_early.items():
        day = market.sessions[idx]
        syms = [row["symbol"] for row in market.finnhub_by_session[day]["earnings_calendar"]]
        assert expected_sym in syms, f"session idx={idx} missing {expected_sym}: {syms}"
        assert HIGH_VOL_TICKER not in syms, f"HVOL collided with earnings_pool at idx={idx}"

    hvol_days = [
        idx
        for idx, day in enumerate(market.sessions)
        if any(row["symbol"] == HIGH_VOL_TICKER for row in market.finnhub_by_session[day]["earnings_calendar"])
    ]
    assert len(hvol_days) >= 5, f"expected periodic HVOL earnings signals, saw indices={hvol_days}"

    def _stub_report(
        *,
        layout: str,
        fills: dict[str, int],
        min_val_rej: dict[str, int],
        entry_term: dict[str, int],
    ) -> SoakReport:
        return SoakReport(
            seed=2026, layout=layout, use_llm=False, sessions_run=60, last_session="2026-05-26",
            cohorts_count=16 if layout == "matrix" else 8, elapsed_s=1.0,
            p50_session_ms=10.0, p95_session_ms=20.0, max_session_ms=30.0,
            first50_p50_ms=10.0, last50_p50_ms=10.0, scaling_ratio=1.0,
            sqlite_bytes=1024, wal_bytes=0, total_signals=10, total_fills=sum(fills.values()),
            stop_fills=0, open_chase_rejections=0, dividends_accrued=0, dividends_paid=0,
            splits_applied=0, outcomes_scored=0, late_signals_seen=0, faults_injected=0,
            reopens_count=0, regimes_seen=("benign",), replay_db_unchanged=True,
            p0_rollback_verified=True, quick_check="ok",
            fills_by_size_tier=fills,
            min_value_rejections_by_size_tier=min_val_rej,
            entry_terminal_by_size_tier=entry_term,
        )

    # Healthy matrix report (exact 10% boundary on 50k and <4 terminal exemption on 5k)
    healthy = _stub_report(
        layout="matrix",
        fills={"5k": 3, "10k": 20, "50k": 20, "100k": 20},
        min_val_rej={"5k": 2, "10k": 0, "50k": 2, "100k": 1},
        entry_term={"5k": 3, "10k": 20, "50k": 20, "100k": 20},
    )
    assert verify_matrix_size_tier_health(healthy) == []

    # Starved small tier + high-rejection large tiers fail closed
    unhealthy = _stub_report(
        layout="matrix",
        fills={"5k": 0, "10k": 20, "50k": 20, "100k": 20},
        min_val_rej={"5k": 0, "10k": 0, "50k": 5, "100k": 1},
        entry_term={"5k": 0, "10k": 20, "50k": 40, "100k": 4},
    )
    errs = verify_matrix_size_tier_health(unhealthy)
    assert any("'5k'" in e and "starved" in e for e in errs), errs
    assert any("'50k'" in e and "min_position_value" in e for e in errs), errs
    assert any("'100k'" in e and "min_position_value" in e for e in errs), errs
    assert len(errs) == 3


def test_held_delisting_fault_fails_closed_across_all_cohorts(tmp_path: Path) -> None:
    """Delisting/missing bar on held AAPL at P0 fails closed across all cohorts and invalidates epoch."""
    from tradingagents.strategies.config import build_cohorts_for_config
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    from tradingagents.strategies.orchestration.generation_manager import (
        GENERATION_DB_FILENAME,
        GenerationManager,
    )

    market = SyntheticMarket.generate(seed=2026, session_count=8, start_date=DEFAULT_START_DATE)
    prefix = SyntheticMarket(**{**market.__dict__, "sessions": market.sessions[:4]})
    warm = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=4, layout="matrix", use_llm=False, faults=FaultSchedule(), reopen_every=0),
        market=prefix,
    )
    assert warm.ok, f"warmup violations={warm.violations}"

    delist_day = market.sessions[4]
    faults = FaultSchedule.from_events([FaultEvent(session_index=4, kind="held_delisting", target="AAPL")])
    clock = VirtualClock()
    clock.advance_to_session(delist_day)
    price_source = VirtualPriceSource(market, clock, faults)
    gen_cfg = build_soak_generation_config("matrix")
    data_acq = VirtualDataAcquisition(gen_cfg, market, clock, faults, use_llm=False, price_source=price_source)

    mgr = GenerationManager(tmp_path)
    gen_info = next(g for g in mgr.list_generations() if g.gen_id == warm.gen_id)
    state_dir = Path(gen_info.state_dir)
    cohorts = build_cohorts_for_config(gen_cfg, state_dir=state_dir, use_llm=False)

    with clock.patch():
        runner = DailyRunner(
            cohorts,
            gen_cfg,
            generation_id=gen_info.gen_id,
            generation_commit=gen_info.git_commit,
            state_dir=state_dir,
            price_source=price_source,
            data_acquisition=data_acq,
            borrow_source=VirtualBorrowSource(market, clock),
        )
        try:
            res = runner.run_daily(delist_day.isoformat())
        finally:
            runner.close()

    assert set(res.keys()) == {c.name for c in cohorts}
    for cname, cres in res.items():
        assert cres["execution_valid"] is False, (cname, cres)
        assert cres["staging_valid"] is False, (cname, cres)
        assert "critical_market_data_gap" in str(cres.get("invalid_reason") or cres.get("error")), (cname, cres)

    db_path = state_dir / GENERATION_DB_FILENAME
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        epoch_row = conn.execute(
            "SELECT status, payload_json FROM metric_epochs WHERE epoch_id = ?",
            (f"{warm.gen_id}-epoch-1",),
        ).fetchone()
        if epoch_row is None:
            epoch_row = conn.execute("SELECT status, payload_json FROM metric_epochs LIMIT 1").fetchone()
        assert epoch_row is not None and epoch_row[0] == "invalid", epoch_row
        assert "critical_market_data_gap" in str(epoch_row[1])
        valid_snaps = int(
            conn.execute(
                "SELECT COUNT(*) FROM account_snapshots WHERE session = ? AND valid = 1",
                (delist_day.isoformat(),),
            ).fetchone()[0]
        )
        delist_fills = int(
            conn.execute("SELECT COUNT(*) FROM fills WHERE session = ?", (delist_day.isoformat(),)).fetchone()[0]
        )
        assert valid_snaps == 0 and delist_fills == 0
    finally:
        conn.close()


def test_small_book_5k_10k_30d_soak(tmp_path: Path) -> None:
    """30-session matrix soak proves $5k and $10k 30d books fill, size safely, and pass closure."""
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=30,
            layout="matrix",
            use_llm=False,
            start_date=date(2026, 3, 25),
            reopen_every=10,
        ),
    )
    assert report.ok, f"violations={report.violations[:5]}"
    assert verify_matrix_size_tier_health(report) == []
    assert report.fills_by_size_tier["5k"] > 0
    assert report.fills_by_size_tier["10k"] > 0

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        for cid in ("horizon_30d_size_5k", "horizon_30d_size_10k"):
            snaps = int(
                conn.execute(
                    "SELECT COUNT(*) FROM account_snapshots WHERE cohort_id = ? AND valid = 1",
                    (cid,),
                ).fetchone()[0]
            )
            fills = int(
                conn.execute("SELECT COUNT(*) FROM fills WHERE cohort_id = ?", (cid,)).fetchone()[0]
            )
            min_cash = conn.execute(
                "SELECT MIN(CAST(cash AS REAL)) FROM account_snapshots WHERE cohort_id = ?",
                (cid,),
            ).fetchone()[0]
            assert snaps == 30, (cid, snaps)
            assert fills >= 1, (cid, fills)
            assert float(min_cash) >= 0.0, (cid, min_cash)
    finally:
        conn.close()

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=report.last_session,
        expected_sessions=30,
        horizon="30d",
    )
    assert closure["ok"], f"closure failures={closure['failures']}"


def test_multiday_event_dedup_and_provider_outage_retry(tmp_path: Path) -> None:
    """R8: skipped_events stops fresh & retained cutoff-late re-admission; provider_outage retries cleanly."""
    dedup_faults = FaultSchedule.from_events(
        [FaultEvent(session_index=2, kind="multiday_event_dedup", target=QUARANTINE_TICKER, duration_sessions=2)]
    )
    market_dedup = SyntheticMarket.generate(seed=911, session_count=7, start_date=DEFAULT_START_DATE)
    rep_dedup = run_soak(
        tmp_path / "dedup",
        SoakConfig(seed=911, sessions=7, layout="matrix", faults=dedup_faults, reopen_every=0),
        market=market_dedup,
    )
    assert rep_dedup.ok, f"dedup violations={rep_dedup.violations[:5]}"

    conn = sqlite3.connect(f"file:{rep_dedup.db_path}?mode=ro", uri=True)
    try:
        skipped_rows = conn.execute("SELECT DISTINCT session, event_key FROM skipped_events").fetchall()
        skipped_sessions = {str(r[0]) for r in skipped_rows}
        skipped_keys = {str(r[1]) for r in skipped_rows}
        assert market_dedup.sessions[2].isoformat() in skipped_sessions
        assert market_dedup.sessions[3].isoformat() in skipped_sessions
        assert len(skipped_keys) == 2, skipped_rows
        non_late_qrtn = int(
            conn.execute(
                """SELECT COUNT(*) FROM signals s
                   LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                   WHERE s.ticker = ?
                     AND (s.reference_session != ? OR COALESCE(c.payload_json, '') NOT LIKE '%"status":"cutoff-late"%')""",
                (QUARANTINE_TICKER, market_dedup.sessions[2].isoformat()),
            ).fetchone()[0]
        )
        assert non_late_qrtn == 0, f"expected 0 admitted/timely QRTN signals, got {non_late_qrtn}"
        qrtn_intents = int(
            conn.execute(
                """SELECT COUNT(*) FROM intent_signals isig
                   JOIN signals s ON s.signal_id = isig.signal_id
                   WHERE s.ticker = ?""",
                (QUARANTINE_TICKER,),
            ).fetchone()[0]
        )
        assert qrtn_intents == 0
    finally:
        conn.close()

    outage_faults = FaultSchedule.from_events(
        [FaultEvent(session_index=2, kind="candidate_provider_outage", target=HIGH_VOL_TICKER, duration_sessions=1)]
    )
    market_outage = SyntheticMarket.generate(seed=912, session_count=6, start_date=DEFAULT_START_DATE)
    rep_outage = run_soak(
        tmp_path / "outage",
        SoakConfig(seed=912, sessions=6, layout="matrix", faults=outage_faults, reopen_every=0),
        market=market_outage,
    )
    assert rep_outage.ok, f"outage violations={rep_outage.violations[:5]}"

    conn2 = sqlite3.connect(f"file:{rep_outage.db_path}?mode=ro", uri=True)
    try:
        outage_day = market_outage.sessions[2].isoformat()
        retry_day = market_outage.sessions[3].isoformat()
        issue_row = conn2.execute(
            """SELECT payload_json FROM candidate_input_issues
               WHERE session = ? AND ticker = ? LIMIT 1""",
            (outage_day, HIGH_VOL_TICKER),
        ).fetchone()
        assert issue_row is not None and json.loads(issue_row[0])["severity"] == "provider_outage", issue_row
        skipped_hvol = int(
            conn2.execute("SELECT COUNT(*) FROM skipped_events").fetchone()[0]
        )
        assert skipped_hvol == 0
        admitted_retry = int(
            conn2.execute(
                "SELECT COUNT(*) FROM signals WHERE reference_session = ? AND ticker = ?",
                (retry_day, HIGH_VOL_TICKER),
            ).fetchone()[0]
        )
        assert admitted_retry >= 1, "expected provider_outage event to retry and admit cleanly on recovery"
    finally:
        conn2.close()


def test_http200_malformed_quarantined_without_cohort_corruption(tmp_path: Path) -> None:
    """Malformed HTTP 200 HTML bodies isolate to the affected Tier-2 strategy with zero cohort corruption."""
    faults = FaultSchedule.from_events(
        [
            FaultEvent(session_index=2, kind="http200_malformed", target="cftc"),
            FaultEvent(session_index=4, kind="http200_malformed", target="usaspending"),
        ]
    )
    market = SyntheticMarket.generate(seed=808, session_count=7, start_date=date(2026, 5, 1))
    report = run_soak(
        tmp_path,
        SoakConfig(seed=808, sessions=7, layout="matrix", use_llm=False, faults=faults, reopen_every=0),
        market=market,
    )
    assert report.ok, f"violations={report.violations[:5]}"

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        cftc_day = market.sessions[2].isoformat()
        usa_day = market.sessions[4].isoformat()
        cftc_row = conn.execute(
            """SELECT status, payload_json FROM strategy_health
               WHERE session = ? AND strategy = 'commodity_macro' LIMIT 1""",
            (cftc_day,),
        ).fetchone()
        assert cftc_row is not None and cftc_row[0] == "data_failure"
        assert "JSON invalid" in str(cftc_row[1]) or "invalid_response" in str(cftc_row[1])

        usa_row = conn.execute(
            """SELECT status, payload_json FROM strategy_health
               WHERE session = ? AND strategy = 'govt_contracts' LIMIT 1""",
            (usa_day,),
        ).fetchone()
        assert usa_row is not None and usa_row[0] == "data_failure"
        assert "JSON invalid" in str(usa_row[1]) or "invalid_response" in str(usa_row[1])

        for day_str in (cftc_day, usa_day):
            ec_status = conn.execute(
                "SELECT status FROM strategy_health WHERE session = ? AND strategy = 'earnings_call' LIMIT 1",
                (day_str,),
            ).fetchone()
            assert ec_status is not None and ec_status[0] in {"signals", "legitimate_no_event"}
            snaps = int(
                conn.execute(
                    "SELECT COUNT(*) FROM account_snapshots WHERE session = ? AND valid = 1",
                    (day_str,),
                ).fetchone()[0]
            )
            assert snaps == 16
    finally:
        conn.close()


def test_ex_date_reverse_split_post_midnight_catchup_overlap(tmp_path: Path) -> None:
    """Simultaneous dividend ex-date + 1:2 reverse split + post-midnight catchup reconciles cleanly."""
    faults = FaultSchedule.from_events(
        [FaultEvent(session_index=3, kind="ex_date_reverse_split_catchup", target="AAPL")]
    )
    market = SyntheticMarket.generate(seed=2026, session_count=14, start_date=DEFAULT_START_DATE)
    report = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=14, layout="matrix", use_llm=False, faults=faults, reopen_every=0),
        market=market,
    )
    assert report.ok, f"violations={report.violations[:5]}"

    overlap_day = market.sessions[3].isoformat()
    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        action_types = {
            str(r[0])
            for r in conn.execute(
                "SELECT action_type FROM corporate_actions WHERE session = ? AND ticker = 'AAPL'",
                (overlap_day,),
            )
        }
        assert {"split", "cash_dividend"}.issubset(action_types), action_types
        splits = int(
            conn.execute(
                """SELECT COUNT(*) FROM lot_action_applications a
                   JOIN corporate_actions c ON c.action_id = a.action_id
                   WHERE c.session = ? AND c.ticker = 'AAPL' AND c.action_type = 'split'""",
                (overlap_day,),
            ).fetchone()[0]
        )
        assert splits >= 1
        divs_paid = int(
            conn.execute(
                """SELECT COUNT(*) FROM dividend_receivables d
                   JOIN corporate_actions c ON c.action_id = d.action_id
                   WHERE d.session = ? AND c.ticker = 'AAPL' AND d.settled_session IS NOT NULL""",
                (overlap_day,),
            ).fetchone()[0]
        )
        assert divs_paid >= 1
    finally:
        conn.close()


# ===========================================================================
# Full 1-year (252-session) soak suite (@pytest.mark.soak)
# ===========================================================================


@pytest.mark.soak
@pytest.mark.parametrize("layout,expected_cohorts", [("matrix", 16)])
def test_soak_full_year_layout(tmp_path: Path, layout: str, expected_cohorts: int) -> None:
    """Full 252-session (1-year) soak across matrix (16 books)."""
    seed, sessions = _soak_env_seed(), _soak_env_sessions()
    market = SyntheticMarket.generate(seed=seed, session_count=sessions, start_date=DEFAULT_START_DATE)
    if sessions >= 252:
        assert len({d.year for d in market.sessions}) >= 2
        assert {3, 4, 9, 10}.issubset({d.month for d in market.sessions})

    report = run_soak(
        tmp_path,
        SoakConfig(seed=seed, sessions=sessions, layout=layout, use_llm=False, start_date=DEFAULT_START_DATE, reopen_every=50),
        market=market,
    )

    assert report.ok, f"{layout} soak violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == expected_cohorts
    assert report.quick_check == "ok"
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert report.reopens_count == (sessions - 1) // 50
    assert "unknown" not in report.regimes_seen
    assert {"benign", "stressed", "normal"}.issubset(set(report.regimes_seen))
    assert report.total_signals > 0 and report.total_fills > 0
    assert report.short_fills > 0 and report.borrow_accruals > 0
    assert report.short_fills_by_size_tier["5k"] == 0 and report.short_fills_by_size_tier["10k"] == 0
    assert report.short_fills_by_size_tier["50k"] > 0 and report.short_fills_by_size_tier["100k"] > 0
    assert report.stop_fills > 0 and report.open_chase_rejections > 0
    assert report.dividends_paid > 0 and report.splits_applied > 0 and report.outcomes_scored == 0
    max_scaling_ratio = 6.5
    assert report.scaling_ratio < max_scaling_ratio, (
        f"latency degradation ratio={report.scaling_ratio} >= {max_scaling_ratio} ({layout})"
    )
    assert report.sqlite_bytes < 100 * 1024 * 1024 and report.wal_bytes < 100 * 1024 * 1024
    tier_failures = verify_matrix_size_tier_health(report)
    assert not tier_failures, f"matrix size-tier health failures={tier_failures}"

    closure = run_pipeline_closure(
        tmp_path, Path(report.db_path), report.gen_id,
        last_session=report.last_session, expected_sessions=sessions, horizon="3m",
    )
    assert closure["ok"], f"{layout} closure failures={closure['failures']}"
    if sessions > 100:
        assert closure["run_history_len"] == 100


@pytest.mark.soak
def test_soak_same_seed_determinism(tmp_path: Path) -> None:
    """Running the same seed twice independently produces byte-identical logical DB state."""
    seed, sessions = _soak_env_seed(), min(30, _soak_env_sessions())
    rep_a = run_soak(tmp_path / "run_a", SoakConfig(seed=seed, sessions=sessions, layout="matrix", reopen_every=15))
    rep_b = run_soak(tmp_path / "run_b", SoakConfig(seed=seed, sessions=sessions, layout="matrix", reopen_every=15))
    assert rep_a.ok and rep_b.ok
    assert normalized_db_state_hash(rep_a.db_path) == normalized_db_state_hash(rep_b.db_path)


@pytest.mark.soak
def test_soak_session_latency_no_quadratic_growth_bug(tmp_path: Path) -> None:
    """Per-session p50 latency should stay bounded (<3.0x) over 60 sessions without O(N^2) scans."""
    report = run_soak(tmp_path, SoakConfig(seed=2026, sessions=60, layout="matrix", use_llm=False))
    assert report.ok, f"violations={report.violations[:5]}"
    assert report.scaling_ratio < 3.0, (
        f"O(N^2) scaling detected: first30_p50={report.first50_p50_ms}ms "
        f"last30_p50={report.last50_p50_ms}ms ratio={report.scaling_ratio}"
    )


def test_ibkr_borrow_outage_fault_isolated_with_fallback_and_quiet_anomaly(tmp_path: Path) -> None:
    """M5: ibkr_borrow_outage applies 0.30 fallback accrual + quiet anomaly with zero violations and clean recovery."""
    from tradingagents.strategies.orchestration.operational_report import build_operational_report

    faults = FaultSchedule.from_events(
        [FaultEvent(session_index=9, kind="ibkr_borrow_outage", target="ibkr_borrow")]
    )
    market = SyntheticMarket.generate(seed=2026, session_count=14, start_date=date(2026, 3, 25))
    report = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=14, layout="matrix", use_llm=False, faults=faults, reopen_every=0),
        market=market,
    )
    assert report.ok, f"violations={report.violations[:5]}"
    assert report.short_fills > 0 and report.borrow_accruals > 0 and report.flagged_borrow_accruals > 0
    assert report.short_fills_by_size_tier["5k"] == 0 and report.short_fills_by_size_tier["10k"] == 0
    assert report.short_fills_by_size_tier["50k"] > 0 and report.short_fills_by_size_tier["100k"] > 0

    outage_day = market.sessions[9].isoformat()
    recovery_day = market.sessions[10].isoformat()
    state_dir = Path(report.db_path).parent
    rep_outage = build_operational_report(tmp_path, report.gen_id, outage_day, state_dir=state_dir)
    assert rep_outage["invariant_violations"] == []
    assert any(a["code"] == "borrow_fallback_rate_applied" for a in rep_outage["quiet_anomalies"])

    rep_recovery = build_operational_report(tmp_path, report.gen_id, recovery_day, state_dir=state_dir)
    assert rep_recovery["invariant_violations"] == []
    assert not any(a["code"] == "borrow_fallback_rate_applied" for a in rep_recovery["quiet_anomalies"])
