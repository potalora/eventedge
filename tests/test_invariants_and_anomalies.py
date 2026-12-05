"""Tests for single-source-of-truth helpers, Tier-1 invariants, and quiet anomalies."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    RiskDisciplineConfig,
)
from tradingagents.strategies.execution import (
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.modules.admission import admit_candidates
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    DailyRunState,
    _classify_non_actionable_candidates,
    _deterministic_source_coverage,
    _has_optional_deterministic_analysis,
    _is_short_history_issue,
    _rebuild_deferred_govt_health,
    _resolve_signal_event_key,
    _short_history_only,
    _should_strip_llm_signal,
)
from tradingagents.strategies.orchestration.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    check_session_invariants,
    detect_quiet_anomalies,
    render_operational_report,
    write_operational_report,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)

GEN_ID = "gen_inv"
COMMIT = "f" * 40
EPOCH = f"{GEN_ID}-2026-10-01-" + "a" * 16
COHORTS = ("horizon_30d_size_5k", "horizon_30d_size_50k")
STRATEGIES = tuple(sorted(ACTIVE_STRATEGY_NAMES))


def _insert(conn: sqlite3.Connection, table: str, **values: Any) -> None:
    for col in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if col[3] and col[4] is None and col[1] not in values:
            values[col[1]] = 0 if "INT" in str(col[2]).upper() else "0"
    cols = ",".join(values)
    ph = ",".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})", tuple(values.values()))


def _weekdays(start: str, count: int) -> list[str]:
    out: list[str] = []
    cur = date.fromisoformat(start)
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _seed_db(
    tmp_path: Path,
    sessions: list[str],
    *,
    cohorts: tuple[str, ...] = COHORTS,
    strategies: tuple[str, ...] = STRATEGIES,
    health_overrides: dict[tuple[str, str], dict[str, Any]] | None = None,
    reentry_cooldown_days: int | None = None,
) -> tuple[Path, Path, Path]:
    state = tmp_path / "data" / "generations" / GEN_ID
    state.mkdir(parents=True, exist_ok=True)
    gen_entry: dict[str, Any] = {
        "gen_id": GEN_ID,
        "git_commit": COMMIT,
        "git_branch": "main",
        "worktree_path": "",
        "state_dir": str(state),
        "created_at": f"{sessions[0]}T00:00:00+00:00",
        "status": "active",
        "description": "invariant test",
        "run_history": [],
    }
    if reentry_cooldown_days is not None:
        cfg = GenerationConfig(
            enabled_strategies=strategies,
            risk_discipline=RiskDisciplineConfig(
                reentry_cooldown_days=reentry_cooldown_days
            ),
        )
        cfg_bytes = cfg.canonical_json().encode("utf-8")
        cfg_path = state / "generation-config.json"
        cfg_path.write_bytes(cfg_bytes)
        gen_entry["config_file"] = str(cfg_path)
        gen_entry["config_sha256"] = hashlib.sha256(cfg_bytes).hexdigest()
    (state.parent / "manifest.json").write_text(
        json.dumps({"generations": [gen_entry]}), encoding="utf-8"
    )
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    overrides = health_overrides or {}
    with sqlite3.connect(db_path) as conn:
        _insert(
            conn,
            "metric_epochs",
            epoch_id=EPOCH,
            generation_id=GEN_ID,
            schema_version=3,
            status="open",
            start_session=sessions[0],
            payload_json=json.dumps({"epoch_id": EPOCH, "status": "open"}),
        )
        for sess in sessions:
            for cohort in cohorts:
                _insert(
                    conn,
                    "session_runs",
                    session_run_id=f"sr:{cohort}:{sess}",
                    cohort_id=cohort,
                    session=sess,
                    valid=1,
                    invalid_reason="",
                    started_at=f"{sess}T20:00:00+00:00",
                    completed_at=f"{sess}T20:05:00+00:00",
                )
                _insert(
                    conn,
                    "account_snapshots",
                    snapshot_id=f"snap:{cohort}:{sess}",
                    cohort_id=cohort,
                    epoch_id=EPOCH,
                    session=sess,
                    valid=1,
                    invalid_reason="",
                    cash="10000",
                    long_market_value="0",
                    short_liability="0",
                    dividend_receivable="0",
                    net_equity="10000",
                    realized_pnl="0",
                    unrealized_pnl="0",
                )
                _insert(
                    conn,
                    "staging_runs",
                    staging_run_id=f"st:{cohort}:{sess}",
                    cohort_id=cohort,
                    session=sess,
                    epoch_id=EPOCH,
                    policy_id="foundation-30d",
                    completed_at=f"{sess}T20:10:00+00:00",
                )
            for strat in strategies:
                ov = overrides.get((sess, strat), {})
                status = str(ov.get("status", "legitimate_no_event"))
                sig_count = int(ov.get("signal_count", 1 if status == "signals" else 0))
                evidence = dict(ov.get("evidence", {"data_sources": ["yfinance"]}))
                payload = {
                    "health_id": f"h:{sess}:foundation-30d:{strat}",
                    "epoch_id": EPOCH,
                    "session": sess,
                    "policy_id": "foundation-30d",
                    "strategy": strat,
                    "status": status,
                    "signal_count": sig_count,
                    "evidence": evidence,
                }
                _insert(
                    conn,
                    "strategy_health",
                    health_id=payload["health_id"],
                    epoch_id=EPOCH,
                    session=sess,
                    strategy=strat,
                    status=status,
                    payload_json=json.dumps(payload),
                )
    return tmp_path, state, db_path


def _add_entry_lot(
    conn: sqlite3.Connection,
    *,
    cohort: str,
    session: str,
    idx: str,
    ticker: str = "AAPL",
    direction: str = "long",
    event_key: str = "ev-1",
    original_qty: int = 10,
    open_qty: int = 10,
    intent_id: str | None = None,
    signal_id: str | None = None,
    fill_id: str | None = None,
    create_signal: bool = True,
    create_intent_and_fill: bool = True,
) -> tuple[str, str, str, str]:
    sig_id = signal_id or f"sig:{idx}"
    int_id = intent_id or f"int:{idx}"
    f_id = fill_id or f"fill:{idx}"
    lot_id = f"lot:{idx}"
    side = "short" if direction == "short" else "buy"
    if create_signal:
        _insert(
            conn,
            "signals",
            signal_id=sig_id,
            epoch_id=EPOCH,
            policy_id="foundation-30d",
            event_key=event_key,
            strategy="earnings_call",
            ticker=ticker,
            direction=direction,
            observed_at=f"{session}T15:00:00+00:00",
            reference_session=session,
            reference_close="100",
            decision_at=f"{session}T20:00:00+00:00",
            evidence_hash=f"eh:{idx}",
        )
    if create_intent_and_fill:
        _insert(
            conn,
            "order_intents",
            intent_id=int_id,
            cohort_id=cohort,
            side=side,
            requested_qty=original_qty,
            created_at=f"{session}T20:00:00+00:00",
            eligible_session=session,
            price_rule="next_session_open",
            status="filled",
        )
        _insert(
            conn,
            "intent_signals",
            cohort_id=cohort,
            intent_id=int_id,
            signal_id=sig_id,
            signal_order=0,
        )
        _insert(
            conn,
            "fills",
            fill_id=f_id,
            cohort_id=cohort,
            intent_id=int_id,
            side=side,
            session=session,
            quantity=original_qty,
            reference_price="100",
            fill_price="100",
        )
    _insert(
        conn,
        "lots",
        lot_id=lot_id,
        fill_id=f_id,
        cohort_id=cohort,
        ticker=ticker,
        direction=direction,
        opened_session=session,
        entry_price="100",
        original_qty=original_qty,
        open_qty=open_qty,
        margin_reserved="0",
    )
    return sig_id, int_id, f_id, lot_id


def _link_exit_intent(
    conn: sqlite3.Connection,
    *,
    cohort: str,
    lot_id: str,
    intent_id: str,
    side: str = "sell",
    price_rule: str = "resting_stop",
    status: str = "pending",
    qty: int = 10,
    created_at: str = "2026-10-05T20:00:00+00:00",
    eligible_session: str = "2026-10-06",
    terminal_at: str | None = None,
) -> None:
    _insert(
        conn,
        "order_intents",
        intent_id=intent_id,
        cohort_id=cohort,
        side=side,
        requested_qty=qty,
        created_at=created_at,
        eligible_session=eligible_session,
        price_rule=price_rule,
        status=status,
        stop_price="90" if price_rule == "resting_stop" else None,
        terminal_at=terminal_at,
    )
    _insert(
        conn,
        "exit_intent_lots",
        intent_id=intent_id,
        lot_id=lot_id,
        quantity=qty,
    )


# ---------------------------------------------------------------------------
# 1. Single-source-of-truth helpers in daily_pipeline.py
# ---------------------------------------------------------------------------


def _verified_no_listed_candidate() -> Candidate:
    return Candidate(
        ticker="",
        date="2026-10-05",
        direction="long",
        score=0.0,
        journal_only=True,
        metadata={
            "source": "usaspending",
            "non_actionable_reason": "verified_no_listed_target",
            "issuer_attribution": {
                "status": "verified_no_listed_target",
                "resolved": True,
                "verified": False,
                "reason": "verified_no_listed_target",
                "crosswalk_version": "v1",
            },
        },
    )


def test_classify_non_actionable_candidates_matches_deferred_health_and_screening() -> None:
    verified = _verified_no_listed_candidate()
    missing_cap = Candidate(
        ticker="LMT",
        date="2026-10-05",
        direction="long",
        score=0.5,
        journal_only=True,
        metadata={"non_actionable_reason": "missing_market_cap"},
    )
    good_cov = {
        "complete": True,
        "issuer_attribution": {"complete": True, "lookup_failures": 0},
    }
    bad_cov = {
        "complete": True,
        "issuer_attribution": {"complete": True, "lookup_failures": 1},
    }

    assert _classify_non_actionable_candidates(
        [verified], "govt_contracts", usaspending_coverage=good_cov
    ) == (["verified_no_listed_target"], False)
    assert _classify_non_actionable_candidates(
        [verified], "govt_contracts", usaspending_coverage=bad_cov
    ) == (["verified_no_listed_target"], True)
    assert _classify_non_actionable_candidates(
        [verified, missing_cap],
        "govt_contracts",
        usaspending_coverage=good_cov,
        ignore_missing_market_cap=True,
    ) == (["verified_no_listed_target"], False)
    assert _classify_non_actionable_candidates(
        [verified, missing_cap],
        "govt_contracts",
        usaspending_coverage=good_cov,
        ignore_missing_market_cap=False,
    ) == (["missing_market_cap", "verified_no_listed_target"], True)

    prev = classify_strategy_run(
        epoch_id=EPOCH,
        session=date(2026, 10, 5),
        policy_id="foundation-30d",
        strategy="govt_contracts",
        data_sources=("usaspending",),
        candidates=[],
        provider_errors={},
        exception=None,
    )
    prev.evidence["source_coverage"] = {"usaspending": good_cov}
    rebuilt_ok = _rebuild_deferred_govt_health(
        prev, admit_candidates("govt_contracts", [verified], budget=3), {}
    )
    assert rebuilt_ok.status == "signals"
    assert rebuilt_ok.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
    assert "analysis" not in rebuilt_ok.evidence.get("provider_errors", {})

    rebuilt_blocked = _rebuild_deferred_govt_health(
        prev,
        admit_candidates("govt_contracts", [verified, missing_cap], budget=3),
        {"errors": {"yfinance_profile": {"LMT": {"reason_code": "timeout"}}}},
    )
    assert rebuilt_blocked.status == "data_failure"
    assert rebuilt_blocked.evidence["provider_errors"]["analysis"] == "required_evidence_unavailable"
    assert rebuilt_blocked.evidence["provider_errors"]["yfinance_profile"] == "unavailable"


def test_consolidated_policy_predicate_helpers() -> None:
    assert _should_strip_llm_signal(use_llm=False, committee_mode="formula", cohort_layout="matrix") is True
    assert _should_strip_llm_signal(use_llm=False, committee_mode="committee", cohort_layout="isolated") is True
    assert _should_strip_llm_signal(use_llm=False, committee_mode="committee", cohort_layout="matrix") is False
    assert _should_strip_llm_signal(use_llm=True, committee_mode="formula", cohort_layout="isolated") is False

    assert _has_optional_deterministic_analysis(
        {"analysis_type": "commodity_macro", "deterministic_evidence_complete": True}
    ) is True
    assert _has_optional_deterministic_analysis(
        {"analysis_type": "ag_weather", "deterministic_evidence_complete": True}
    ) is True
    assert _has_optional_deterministic_analysis(
        {"analysis_type": "commodity_macro", "deterministic_evidence_complete": False}
    ) is False
    assert _has_optional_deterministic_analysis(
        {"analysis_type": "earnings_call", "deterministic_evidence_complete": True}
    ) is False

    ipo_obj = CandidateInputIssue(
        issue_id="i1",
        epoch_id=EPOCH,
        session=date(2026, 10, 5),
        dependency_kind="volatility_history",
        ticker="UI",
        reason_code="insufficient_history",
        created_at="2026-10-05T20:00:00+00:00",
    )
    bar_obj = SimpleNamespace(dependency_kind="reference_bar", reason_code="missing_data")
    assert _is_short_history_issue(ipo_obj) is True
    assert _is_short_history_issue(bar_obj) is False
    assert _short_history_only([asdict(ipo_obj)]) is True
    assert _short_history_only([asdict(ipo_obj), {"dependency_kind": "reference_bar", "reason_code": "missing_data"}]) is False

    assert (
        _resolve_signal_event_key(
            "custom_test_strategy",
            "AAPL",
            {"event_key": "explicit-key"},
            date(2026, 10, 5),
        )
        == "explicit-key"
    )
    active_key = _resolve_signal_event_key(
        "earnings_call",
        "AAPL",
        {"event_key": "must-be-ignored", "year": 2026, "quarter": 3},
        date(2026, 10, 5),
    )
    assert active_key != "must-be-ignored"


# ---------------------------------------------------------------------------
# 2. Tier-1 end-of-session self-audit invariants
# ---------------------------------------------------------------------------


def test_valid_session_with_open_lots_dividends_and_shared_events_has_zero_violations(
    tmp_path: Path,
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        # Exact Decimal conservation including dividend_receivable, long_market_value, short_liability.
        conn.execute(
            """UPDATE account_snapshots
               SET cash = '7500.25', long_market_value = '3100.50',
                   short_liability = '1050.75', dividend_receivable = '12.50',
                   net_equity = '9562.50'
               WHERE cohort_id = ? AND session = ?""",
            (COHORTS[0], sess),
        )
        _insert(
            conn,
            "marks",
            mark_id="m-aapl",
            ticker="AAPL",
            session=sess,
            open=None,
            high="106.00",
            low="99.00",
            close="105.00",
            source="alpaca",
            observed_at=f"{sess}T20:00:00+00:00",
            adjusted=0,
        )
        # Open long lot with pending resting stop + shared event_key across second cohort.
        sig_id, _, _, lot_long = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="c0-long", ticker="AAPL",
            direction="long", event_key="ev-shared", original_qty=10, open_qty=10,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_long, intent_id="exit:c0-long",
            side="sell", price_rule="resting_stop", status="pending", qty=10,
            created_at=f"{sess}T20:00:00+00:00", eligible_session="2026-10-06",
        )
        _, _, _, lot_c1 = _add_entry_lot(
            conn, cohort=COHORTS[1], session=sess, idx="c1-long", ticker="AAPL",
            direction="long", event_key="ev-shared", original_qty=10, open_qty=10,
            signal_id=sig_id, create_signal=False,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[1], lot_id=lot_c1, intent_id="exit:c1-long",
            side="sell", price_rule="next_session_open", status="pending", qty=10,
            created_at=f"{sess}T20:00:00+00:00", eligible_session="2026-10-06",
        )
        # Open short lot with pending cover.
        _, _, _, lot_short = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="c0-short", ticker="MSFT",
            direction="short", event_key="ev-short", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_short, intent_id="exit:c0-short",
            side="cover", price_rule="resting_stop", status="pending", qty=5,
            created_at=f"{sess}T20:00:00+00:00", eligible_session="2026-10-06",
        )
        # Closed lot reusing entry signal_id on exit fill (must NOT trigger duplicate_consumed_event_key).
        closed_sig, _, _, lot_closed = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="c0-closed", ticker="NVDA",
            direction="long", event_key="ev-closed", original_qty=8, open_qty=0,
        )
        _insert(
            conn,
            "order_intents",
            intent_id="exit-fill-int",
            cohort_id=COHORTS[0],
            side="sell",
            requested_qty=8,
            created_at=f"{sess}T14:00:00+00:00",
            eligible_session=sess,
            price_rule="next_session_open",
            status="filled",
        )
        _insert(
            conn,
            "intent_signals",
            cohort_id=COHORTS[0],
            intent_id="exit-fill-int",
            signal_id=closed_sig,
            signal_order=0,
        )
        _insert(
            conn,
            "fills",
            fill_id="exit-fill-1",
            cohort_id=COHORTS[0],
            intent_id="exit-fill-int",
            side="sell",
            session=sess,
            quantity=8,
        )
        _insert(
            conn,
            "lot_closures",
            closure_id="cl-1",
            cohort_id=COHORTS[0],
            lot_id=lot_closed,
            fill_id="exit-fill-1",
            quantity=8,
            realized_pnl="40",
        )

    before_bytes = db_path.read_bytes()
    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "clean"
    assert rep["performance_claims_withheld"] is False
    assert rep["invariant_violations"] == []
    assert rep["quiet_anomalies"] == []
    assert rep["diagnostics"] == []
    md = render_operational_report(rep)
    assert "## Invariant violations" not in md
    assert "## Quiet anomalies" not in md
    assert db_path.read_bytes() == before_bytes


def test_invariant_equity_conservation_detects_exact_decimal_drift_and_non_finite(
    tmp_path: Path,
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """UPDATE account_snapshots
               SET cash = '10000.00', long_market_value = '500.00',
                   short_liability = '100.00', dividend_receivable = '5.00',
                   net_equity = '10405.0001'
               WHERE cohort_id = ? AND session = ?""",
            (COHORTS[0], sess),
        )
        conn.execute(
            """UPDATE account_snapshots SET net_equity = 'NaN'
               WHERE cohort_id = ? AND session = ?""",
            (COHORTS[1], sess),
        )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "clean"
    assert rep["performance_claims_withheld"] is True
    assert {"code": "tier1_invariant_violation", "scope": "equity_conservation"} in rep["diagnostics"]
    by_cohort = {v["cohort"]: v for v in rep["invariant_violations"]}
    assert by_cohort[COHORTS[0]]["reason"] == "net_equity_mismatch"
    assert by_cohort[COHORTS[0]]["diff"] == "0.0001"
    assert by_cohort[COHORTS[1]]["reason"] == "non_finite_or_invalid_decimal"
    assert by_cohort[COHORTS[1]]["invalid_fields"] == ["net_equity"]

    # Deterministic JSON with allow_nan=False and idempotent standalone check.
    encoded = json.dumps(rep, sort_keys=True, indent=2, allow_nan=False)
    assert encoded == json.dumps(
        build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS),
        sort_keys=True,
        indent=2,
        allow_nan=False,
    )
    with sqlite3.connect(db_path) as raw_conn:
        assert (
            check_session_invariants(
                raw_conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, report=rep
            )
            == rep["invariant_violations"]
        )
    md = render_operational_report(rep)
    assert "## Invariant violations" in md
    assert "equity_conservation" in md
    assert "tier1_invariant_violation (equity_conservation)" in md


def test_invariant_lot_quantities_catches_corruption_and_allows_split_lots(
    tmp_path: Path,
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="neg", ticker="AAA",
            event_key="ev-neg", original_qty=10, open_qty=-1,
        )
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="over", ticker="BBB",
            event_key="ev-over", original_qty=5, open_qty=7,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id="lot:over", intent_id="ex:over", qty=7,
            created_at=f"{sess}T20:00:00+00:00",
        )
        _, _, _, lot_closed_bad = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="closed-bad", ticker="CCC",
            event_key="ev-closed-bad", original_qty=10, open_qty=2,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_closed_bad, intent_id="ex:cb", qty=2,
            created_at=f"{sess}T20:00:00+00:00",
        )
        _insert(
            conn,
            "lot_closures",
            closure_id="cl-bad",
            cohort_id=COHORTS[0],
            lot_id=lot_closed_bad,
            fill_id="fill:closed-bad",
            quantity=10,
            realized_pnl="0",
        )
        _, _, _, lot_partial_bad = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="partial-bad", ticker="DDD",
            event_key="ev-partial-bad", original_qty=10, open_qty=8,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_partial_bad, intent_id="ex:pb", qty=8,
            created_at=f"{sess}T20:00:00+00:00",
        )
        _insert(
            conn,
            "lot_closures",
            closure_id="cl-partial",
            cohort_id=COHORTS[0],
            lot_id=lot_partial_bad,
            fill_id="fill:partial-bad",
            quantity=4,
            realized_pnl="0",
        )
        # Split-adjusted lot: pre-split closed 4 of 10, then 2:1 split -> original=20, open=12, closure stays 4.
        _, _, _, lot_split = _add_entry_lot(
            conn, cohort=COHORTS[0], session=sess, idx="split-ok", ticker="SPLT",
            event_key="ev-split", original_qty=20, open_qty=12,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_split, intent_id="ex:splt", qty=12,
            created_at=f"{sess}T20:00:00+00:00",
        )
        _insert(
            conn,
            "lot_closures",
            closure_id="cl-splt",
            cohort_id=COHORTS[0],
            lot_id=lot_split,
            fill_id="fill:split-ok",
            quantity=4,
            realized_pnl="0",
        )
        _insert(
            conn,
            "corporate_actions",
            action_id="ca-split",
            ticker="SPLT",
            session=sess,
            action_type="split",
            ratio="2",
            source="alpaca",
            fetched_at=f"{sess}T12:00:00+00:00",
            verified=1,
        )
        _insert(
            conn,
            "lot_action_applications",
            application_id="app-split",
            action_id="ca-split",
            lot_id=lot_split,
            applied_at=f"{sess}T13:00:00+00:00",
            detail="split ratio 2",
        )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    lot_violations = {
        (v["lot_id"], v["reason"])
        for v in rep["invariant_violations"]
        if v["code"] == "lot_quantity_invalid"
    }
    assert lot_violations == {
        ("lot:neg", "negative_open_qty"),
        ("lot:over", "open_qty_exceeds_original_qty"),
        ("lot:closed-bad", "closed_lot_nonzero_open_qty"),
        ("lot:partial-bad", "lot_closure_quantity_mismatch"),
    }


def test_invariant_unprotected_open_lots_checks_staging_direction_status_and_history(
    tmp_path: Path,
) -> None:
    s1, s2 = "2026-10-05", "2026-10-06"
    repo, _, db_path = _seed_db(tmp_path, [s1, s2])
    with sqlite3.connect(db_path) as conn:
        # 1) Completely unlinked open lot -> violation.
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=s1, idx="bare", ticker="AAA",
            event_key="ev-bare", original_qty=5, open_qty=5,
        )
        # 2) Linked only to cancelled exit on same session -> violation.
        _, _, _, lot_canc = _add_entry_lot(
            conn, cohort=COHORTS[0], session=s1, idx="canc", ticker="BBB",
            event_key="ev-canc", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_canc, intent_id="ex:canc",
            side="sell", status="cancelled", qty=5,
            created_at=f"{s1}T20:00:00+00:00", terminal_at=f"{s1}T20:05:00+00:00",
        )
        # 3) Linked to wrong side ('cover' for long) -> violation.
        _, _, _, lot_side = _add_entry_lot(
            conn, cohort=COHORTS[0], session=s1, idx="side", ticker="CCC",
            event_key="ev-side", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_side, intent_id="ex:side",
            side="cover", status="pending", qty=5,
            created_at=f"{s1}T20:00:00+00:00",
        )
        # 4) Linked to zero-quantity stub -> violation.
        _, _, _, lot_zero = _add_entry_lot(
            conn, cohort=COHORTS[0], session=s1, idx="zero", ticker="DDD",
            event_key="ev-zero", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_zero, intent_id="ex:zero",
            side="sell", status="pending", qty=0,
            created_at=f"{s1}T20:00:00+00:00",
        )
        # 5) Was pending at s1, cancelled on s2 -> valid for historical s1, violation on s2!
        _, _, _, lot_hist = _add_entry_lot(
            conn, cohort=COHORTS[0], session=s1, idx="hist", ticker="EEE",
            event_key="ev-hist", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=COHORTS[0], lot_id=lot_hist, intent_id="ex:hist",
            side="sell", status="cancelled", qty=5,
            created_at=f"{s1}T20:00:00+00:00", terminal_at=f"{s2}T14:30:00+00:00",
        )
        # 6) Unstaged cohort on s1 -> NOT flagged before staging_complete.
        conn.execute(
            "DELETE FROM staging_runs WHERE cohort_id = ? AND session = ?",
            (COHORTS[1], s1),
        )
        _add_entry_lot(
            conn, cohort=COHORTS[1], session=s1, idx="unstaged", ticker="FFF",
            event_key="ev-unstaged", original_qty=5, open_qty=5,
        )

    rep_s1 = build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS)
    flagged_s1 = {
        v["lot_id"]
        for v in rep_s1["invariant_violations"]
        if v["code"] == "unprotected_open_lot"
    }
    assert flagged_s1 == {"lot:bare", "lot:canc", "lot:side", "lot:zero"}

    rep_s2 = build_operational_report(repo, GEN_ID, s2, expected_cohorts=COHORTS)
    flagged_s2 = {
        v["lot_id"]
        for v in rep_s2["invariant_violations"]
        if v["code"] == "unprotected_open_lot"
    }
    assert "lot:hist" in flagged_s2
    assert "lot:unstaged" in flagged_s2


def test_invariant_invalid_mark_prices_detects_nan_inf_and_negative(
    tmp_path: Path,
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        for mid, tkr, op, cl, s in (
            ("m1", "NANX", "10", "NaN", sess),
            ("m2", "INFX", "Infinity", "10", sess),
            ("m3", "NEGX", "-0.01", "-5.00", sess),
            ("m4", "OTHER", "NaN", "-1", "2026-10-02"),
        ):
            _insert(
                conn,
                "marks",
                mark_id=mid,
                ticker=tkr,
                session=s,
                open=op,
                high=None,
                low=None,
                close=cl,
                source="alpaca",
                observed_at=f"{s}T20:00:00+00:00",
                adjusted=0,
            )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    bad_marks = {
        (v["ticker"], v["field"], v["reason"])
        for v in rep["invariant_violations"]
        if v["code"] == "invalid_mark_price"
    }
    assert bad_marks == {
        ("NANX", "close", "non_finite_or_invalid"),
        ("INFX", "open", "non_finite_or_invalid"),
        ("NEGX", "open", "negative_price"),
        ("NEGX", "close", "negative_price"),
    }
    json.dumps(rep, sort_keys=True, allow_nan=False)


def test_invariant_outcome_consistency_catches_tampered_report_and_health_drift(
    tmp_path: Path,
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    clean = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert clean["invariant_violations"] == []

    with sqlite3.connect(db_path) as conn:
        # Tampered outcome on clean session.
        tampered = {**clean, "outcome": "degraded"}
        v_deg = check_session_invariants(
            conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, report=tampered
        )
        assert any(
            v["code"] == "outcome_consistency"
            and v["reason"] == "outcome_mismatch"
            and v["expected_outcome"] == "clean"
            and v["actual_outcome"] == "degraded"
            for v in v_deg
        )

        # Tampered accounting_valid / staging_complete / staging_valid flags.
        bad_flags = {
            **clean,
            "accounting_valid": False,
            "staging_complete": False,
            "staging_valid": False,
        }
        v_flags = {
            v["reason"]
            for v in check_session_invariants(
                conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, report=bad_flags
            )
            if v["code"] == "outcome_consistency"
        }
        assert {
            "accounting_valid_mismatch",
            "staging_complete_mismatch",
            "staging_valid_mismatch",
        } <= v_flags

        # Mutate strategy_health in SQLite underneath stale clean report.
        conn.execute(
            "UPDATE strategy_health SET status = 'data_failure' WHERE strategy = 'earnings_call'"
        )
        v_health = {
            v["reason"]
            for v in check_session_invariants(
                conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, report=clean
            )
            if v["code"] == "outcome_consistency"
        }
        assert {"input_coverage_valid_mismatch", "outcome_mismatch"} <= v_health


def test_invariant_duplicate_consumed_event_key_cooldown_boundary_and_split_safety(
    tmp_path: Path,
) -> None:
    s_outside = "2026-09-27"  # 8 days before 2026-10-05 (outside 7d cooldown)
    s_edge = "2026-09-28"     # 7 days before 2026-10-05 (exact edge of 7d cooldown)
    s_cur = "2026-10-05"
    repo, _, db_path = _seed_db(
        tmp_path, [s_outside, s_edge, s_cur], reentry_cooldown_days=7
    )
    with sqlite3.connect(db_path) as conn:
        # 1) Outside cooldown (8d apart) -> allowed by 7d window check.
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=s_outside, idx="out-1", ticker="AAA",
            event_key="ev-outside", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-out1", cohort_id=COHORTS[0], lot_id="lot:out-1", fill_id="fill:out-1", quantity=5, realized_pnl="0")
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=s_cur, idx="out-2", ticker="AAA",
            event_key="ev-outside", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-out2", cohort_id=COHORTS[0], lot_id="lot:out-2", fill_id="fill:out-2", quantity=5, realized_pnl="0")

        # 2) Exact boundary (7d apart) -> VIOLATION.
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=s_edge, idx="edge-1", ticker="BBB",
            event_key="ev-edge", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-e1", cohort_id=COHORTS[0], lot_id="lot:edge-1", fill_id="fill:edge-1", quantity=5, realized_pnl="0")
        _add_entry_lot(
            conn, cohort=COHORTS[0], session=s_cur, idx="edge-2", ticker="BBB",
            event_key="ev-edge", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-e2", cohort_id=COHORTS[0], lot_id="lot:edge-2", fill_id="fill:edge-2", quantity=5, realized_pnl="0")

        # 3) Single filled entry intent producing two split lots -> NO violation.
        sig_split, int_split, fill_split, _ = _add_entry_lot(
            conn, cohort=COHORTS[1], session=s_cur, idx="ml-1", ticker="CCC",
            event_key="ev-multi-lot", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-ml1", cohort_id=COHORTS[1], lot_id="lot:ml-1", fill_id=fill_split, quantity=5, realized_pnl="0")
        _add_entry_lot(
            conn, cohort=COHORTS[1], session=s_cur, idx="ml-2", ticker="CCC",
            event_key="ev-multi-lot", original_qty=5, open_qty=0,
            signal_id=sig_split, intent_id=int_split, fill_id=fill_split,
            create_signal=False, create_intent_and_fill=False,
        )
        _insert(conn, "lot_closures", closure_id="cl-ml2", cohort_id=COHORTS[1], lot_id="lot:ml-2", fill_id=fill_split, quantity=5, realized_pnl="0")

        # 4) Rejected prior intent + filled intent -> NO violation.
        rej_sig, _, _, _ = _add_entry_lot(
            conn, cohort=COHORTS[1], session=s_cur, idx="rej-ok", ticker="DDD",
            event_key="ev-rej-ok", original_qty=5, open_qty=0,
        )
        _insert(conn, "lot_closures", closure_id="cl-ro", cohort_id=COHORTS[1], lot_id="lot:rej-ok", fill_id="fill:rej-ok", quantity=5, realized_pnl="0")
        _insert(
            conn,
            "order_intents",
            intent_id="int:rej-prior",
            cohort_id=COHORTS[1],
            side="buy",
            requested_qty=5,
            created_at=f"{s_edge}T20:00:00+00:00",
            eligible_session=s_edge,
            price_rule="next_session_open",
            status="rejected",
        )
        _insert(
            conn,
            "intent_signals",
            cohort_id=COHORTS[1],
            intent_id="int:rej-prior",
            signal_id=rej_sig,
            signal_order=0,
        )

    rep = build_operational_report(repo, GEN_ID, s_cur, expected_cohorts=COHORTS)
    dups = [
        v for v in rep["invariant_violations"] if v["code"] == "duplicate_consumed_event_key"
    ]
    assert dups == [
        {
            "code": "duplicate_consumed_event_key",
            "cohort": COHORTS[0],
            "event_key": "ev-edge",
            "sessions": [s_edge, s_cur],
            "intent_ids": ["int:edge-1", "int:edge-2"],
            "cooldown_days": 7,
        }
    ]

    # With tighter cooldown_days=6, 7d-apart pair is silent; with cooldown_days=8, both fire.
    with sqlite3.connect(db_path) as conn:
        assert [
            v for v in check_session_invariants(
                conn, session=s_cur, epoch_id=EPOCH, cohorts=COHORTS, report=rep, reentry_cooldown_days=6
            ) if v["code"] == "duplicate_consumed_event_key"
        ] == []
        dups_8 = [
            v["event_key"] for v in check_session_invariants(
                conn, session=s_cur, epoch_id=EPOCH, cohorts=COHORTS, report=rep, reentry_cooldown_days=8
            ) if v["code"] == "duplicate_consumed_event_key"
        ]
        assert dups_8 == ["ev-edge", "ev-outside"]


# ---------------------------------------------------------------------------
# 3. Quiet-anomaly detectors (exact n-1 vs n boundaries & off-season exclusion)
# ---------------------------------------------------------------------------


def test_quiet_anomaly_strategy_zero_signal_streak_boundary_and_off_season(
    tmp_path: Path,
) -> None:
    sessions = _weekdays("2026-01-05", 6)  # 6 sessions; session 6 is future when checking #4/#5
    strats = (
        "earnings_call",     # 0 signals all 6 sessions -> silent on day 4, fires on day 5
        "weather_ag",        # NOAA off_season_skipped=True -> excluded
        "supply_chain",      # USDA all-crops off_season_skipped=True -> excluded
        "commodity_macro",   # USDA partial-crop off_season_skipped (1 active crop) -> fires on day 5
        "govt_contracts",    # disabled_by_policy -> excluded
    )
    overrides: dict[tuple[str, str], dict[str, Any]] = {}
    for sess in sessions:
        overrides[(sess, "weather_ag")] = {
            "status": "legitimate_no_event",
            "signal_count": 0,
            "evidence": {
                "source_coverage": {
                    "noaa": {"complete": True, "off_season_skipped": True}
                }
            },
        }
        overrides[(sess, "supply_chain")] = {
            "status": "legitimate_no_event",
            "signal_count": 0,
            "evidence": {
                "source_coverage": {
                    "usda": {
                        "complete": True,
                        "crops": {
                            "CORN": {"complete": True, "off_season_skipped": True},
                            "SOYBEANS": {"complete": True, "off_season_skipped": True},
                        },
                    }
                }
            },
        }
        overrides[(sess, "commodity_macro")] = {
            "status": "legitimate_no_event",
            "signal_count": 0,
            "evidence": {
                "source_coverage": {
                    "usda": {
                        "complete": True,
                        "crops": {
                            "CORN": {"complete": True, "off_season_skipped": True},
                            "WINTER_WHEAT": {"complete": True, "off_season_skipped": False},
                        },
                    }
                }
            },
        }
        overrides[(sess, "govt_contracts")] = {
            "status": "disabled_by_policy",
            "signal_count": 0,
            "evidence": {"reason": "retired"},
        }
    repo, _, db_path = _seed_db(
        tmp_path, sessions, strategies=strats, health_overrides=overrides
    )

    # n - 1 = 4 sessions -> silent (future sessions #5/#6 ignored).
    rep_4 = build_operational_report(repo, GEN_ID, sessions[3], expected_cohorts=COHORTS)
    assert rep_4["outcome"] == "clean"
    assert rep_4["quiet_anomalies"] == []

    # n = 5 sessions -> fires ONLY for earnings_call and commodity_macro; outcome stays clean!
    rep_5 = build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)
    assert rep_5["outcome"] == "clean"
    assert rep_5["performance_claims_withheld"] is False
    assert rep_5["quiet_anomalies"] == [
        {
            "code": "strategy_zero_signal_streak",
            "strategy": "commodity_macro",
            "streak_sessions": 5,
            "threshold": 5,
            "start_session": sessions[0],
            "end_session": sessions[4],
        },
        {
            "code": "strategy_zero_signal_streak",
            "strategy": "earnings_call",
            "streak_sessions": 5,
            "threshold": 5,
            "start_session": sessions[0],
            "end_session": sessions[4],
        },
    ]
    md = render_operational_report(rep_5)
    assert "## Quiet anomalies" in md
    assert "strategy_zero_signal_streak (earnings_call)" in md

    # Adding a second-horizon signal on session[2] breaks earnings_call's streak at 2.
    with sqlite3.connect(db_path) as conn:
        _insert(
            conn,
            "strategy_health",
            health_id=f"h:{sessions[2]}:foundation-3m:earnings_call",
            epoch_id=EPOCH,
            session=sessions[2],
            strategy="earnings_call",
            status="signals",
            payload_json=json.dumps(
                {
                    "policy_id": "foundation-3m",
                    "strategy": "earnings_call",
                    "status": "signals",
                    "signal_count": 1,
                    "evidence": {},
                }
            ),
        )
    rep_5_after = build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)
    assert [a["strategy"] for a in rep_5_after["quiet_anomalies"]] == ["commodity_macro"]

    # An invalid session on session[2] breaks ALL zero-signal streaks ending at session[4].
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE session_runs SET valid = 0, invalid_reason = 'gap' WHERE session = ? AND cohort_id = ?",
            (sessions[2], COHORTS[0]),
        )
    rep_5_gap = build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)
    assert rep_5_gap["quiet_anomalies"] == []


def test_quiet_anomaly_portfolio_zero_fill_streak_boundary_and_stays_clean(
    tmp_path: Path,
) -> None:
    sessions = _weekdays("2026-09-01", 10)
    # Give strategies signals so only portfolio_zero_fill_streak is under test.
    overrides = {
        (sess, strat): {"status": "signals", "signal_count": 1}
        for sess in sessions
        for strat in STRATEGIES
    }
    repo, _, db_path = _seed_db(tmp_path, sessions, health_overrides=overrides)

    # n - 1 = 9 valid sessions -> silent.
    rep_9 = build_operational_report(repo, GEN_ID, sessions[8], expected_cohorts=COHORTS)
    assert rep_9["outcome"] == "clean"
    assert rep_9["quiet_anomalies"] == []

    # Fill in an UNEXPECTED cohort does NOT break expected-cohort streak.
    with sqlite3.connect(db_path) as conn:
        _insert(
            conn,
            "order_intents",
            intent_id="other-int",
            cohort_id="unrelated_cohort",
            side="buy",
            requested_qty=1,
            created_at=f"{sessions[5]}T20:00:00+00:00",
            eligible_session=sessions[5],
            price_rule="next_session_open",
            status="filled",
        )
        _insert(
            conn,
            "fills",
            fill_id="other-fill",
            cohort_id="unrelated_cohort",
            intent_id="other-int",
            side="buy",
            session=sessions[5],
            quantity=1,
        )

    # n = 10 valid sessions -> fires, while outcome stays CLEAN and claims are NOT withheld!
    rep_10 = build_operational_report(repo, GEN_ID, sessions[9], expected_cohorts=COHORTS)
    assert rep_10["outcome"] == "clean"
    assert rep_10["performance_claims_withheld"] is False
    assert rep_10["quiet_anomalies"] == [
        {
            "code": "portfolio_zero_fill_streak",
            "streak_sessions": 10,
            "threshold": 10,
            "start_session": sessions[0],
            "end_session": sessions[9],
        }
    ]
    assert "portfolio_zero_fill_streak: 10 consecutive valid sessions" in render_operational_report(rep_10)

    # One fill in an expected cohort on session[0] reduces streak to 9 -> silent.
    with sqlite3.connect(db_path) as conn:
        _insert(
            conn,
            "order_intents",
            intent_id="c1-int",
            cohort_id=COHORTS[1],
            side="buy",
            requested_qty=1,
            created_at=f"{sessions[0]}T20:00:00+00:00",
            eligible_session=sessions[0],
            price_rule="next_session_open",
            status="filled",
        )
        _insert(
            conn,
            "fills",
            fill_id="c1-fill",
            cohort_id=COHORTS[1],
            intent_id="c1-int",
            side="buy",
            session=sessions[0],
            quantity=1,
        )
    rep_10_reset = build_operational_report(repo, GEN_ID, sessions[9], expected_cohorts=COHORTS)
    assert rep_10_reset["quiet_anomalies"] == []


@pytest.mark.parametrize(
    ("statuses", "should_fire"),
    [
        (["rejected", "rejected", "rejected"], False),                        # 3/3 (below min 4)
        (["rejected", "rejected", "rejected", "pending", "pending"], False),  # pending excluded
        (["rejected", "rejected", "filled", "filled"], False),                # 2/4 = 0.50
        (["rejected", "rejected", "rejected", "filled"], True),               # 3/4 = 0.75 exact
        (["rejected", "rejected", "rejected", "cancelled"], True),            # 3/4 = 0.75 exact
        (["rejected", "rejected", "rejected", "filled", "expired"], False),   # 3/5 = 0.60
        (["rejected", "rejected", "rejected", "rejected", "filled"], True),   # 4/5 = 0.80
    ],
)
def test_quiet_anomaly_intent_rejection_spike_exact_boundaries(
    tmp_path: Path, statuses: list[str], should_fire: bool
) -> None:
    sess = "2026-10-05"
    repo, _, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        for i, st in enumerate(statuses):
            _insert(
                conn,
                "order_intents",
                intent_id=f"i-{i}",
                cohort_id=COHORTS[i % len(COHORTS)],
                side="buy",
                requested_qty=5,
                created_at=f"{sess}T14:00:00+00:00",
                eligible_session=sess,
                price_rule="next_session_open",
                status=st,
            )
    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "clean"
    spikes = [a for a in rep["quiet_anomalies"] if a["code"] == "intent_rejection_spike"]
    if should_fire:
        assert len(spikes) == 1
        assert spikes[0]["rejected"] == statuses.count("rejected")
        assert spikes[0]["total_terminal_due"] == sum(s != "pending" for s in statuses)
        assert spikes[0]["threshold_ratio"] == "0.75"
        assert "intent_rejection_spike" in render_operational_report(rep)
    else:
        assert spikes == []


def test_quiet_anomaly_intent_rejection_spike_handles_resting_stop_terminal_dates(
    tmp_path: Path,
) -> None:
    s1, s2, s3 = "2026-10-05", "2026-10-06", "2026-10-07"
    repo, _, db_path = _seed_db(tmp_path, [s1, s2, s3])
    with sqlite3.connect(db_path) as conn:
        # 3 next_session_open rejected on s2 + 1 resting_stop from s1 rejected on s2 -> 4/4 on s2.
        for i in range(3):
            _insert(
                conn,
                "order_intents",
                intent_id=f"nso-{i}",
                cohort_id=COHORTS[0],
                side="buy",
                requested_qty=5,
                created_at=f"{s1}T20:00:00+00:00",
                eligible_session=s2,
                price_rule="next_session_open",
                status="rejected",
            )
        _insert(
            conn,
            "order_intents",
            intent_id="stop-prev",
            cohort_id=COHORTS[0],
            side="sell",
            requested_qty=5,
            created_at=f"{s1}T20:00:00+00:00",
            eligible_session=s1,
            price_rule="resting_stop",
            status="rejected",
            terminal_at=f"{s2}T14:30:00+00:00",
        )
        # Resting stop eligible on s2 but filled on s3 -> must NOT count on s2.
        _insert(
            conn,
            "order_intents",
            intent_id="stop-future",
            cohort_id=COHORTS[0],
            side="sell",
            requested_qty=5,
            created_at=f"{s1}T20:00:00+00:00",
            eligible_session=s2,
            price_rule="resting_stop",
            status="filled",
            terminal_at=f"{s3}T14:30:00+00:00",
        )
    with sqlite3.connect(db_path) as conn:
        anoms_s2 = detect_quiet_anomalies(conn, session=s2, epoch_id=EPOCH, cohorts=COHORTS)
    assert anoms_s2 == [
        {
            "code": "intent_rejection_spike",
            "session": s2,
            "rejected": 4,
            "filled": 0,
            "cancelled": 0,
            "expired": 0,
            "total_terminal_due": 4,
            "min_terminal_due": 4,
            "threshold_ratio": "0.75",
        }
    ]


def test_quiet_anomaly_degraded_session_streak_boundary_and_reset(
    tmp_path: Path,
) -> None:
    sessions = _weekdays("2026-10-05", 5)
    overrides: dict[tuple[str, str], dict[str, Any]] = {
        (sessions[0], "earnings_call"): {"status": "data_failure", "signal_count": 0},
        (sessions[1], "supply_chain"): {"status": "strategy_defect", "signal_count": 0},
        (sessions[2], "earnings_call"): {"status": "data_failure", "signal_count": 0},
        # sessions[3] is completely healthy (with disabled_by_policy only on govt_contracts) -> resets streak!
        (sessions[3], "govt_contracts"): {"status": "disabled_by_policy", "signal_count": 0},
        (sessions[4], "weather_ag"): {"status": "data_failure", "signal_count": 0},
    }
    repo, _, _ = _seed_db(tmp_path, sessions, health_overrides=overrides)

    # n - 1 = 2 degraded sessions -> silent.
    rep_2 = build_operational_report(repo, GEN_ID, sessions[1], expected_cohorts=COHORTS)
    assert rep_2["quiet_anomalies"] == []

    # n = 3 degraded sessions -> fires with sorted affected strategies.
    rep_3 = build_operational_report(repo, GEN_ID, sessions[2], expected_cohorts=COHORTS)
    assert rep_3["quiet_anomalies"] == [
        {
            "code": "degraded_session_streak",
            "streak_sessions": 3,
            "threshold": 3,
            "start_session": sessions[0],
            "end_session": sessions[2],
            "strategies": ["earnings_call", "supply_chain"],
        }
    ]
    assert "degraded_session_streak: 3 consecutive sessions" in render_operational_report(rep_3)

    # Clean session[3] resets streak; session[4] has streak 1 -> no degraded_session_streak
    # (note: commodity_macro reaches 5 consecutive zero-signal sessions on session[4] independently).
    assert build_operational_report(repo, GEN_ID, sessions[3], expected_cohorts=COHORTS)["quiet_anomalies"] == []
    rep_4_anoms = build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)["quiet_anomalies"]
    assert [a for a in rep_4_anoms if a["code"] == "degraded_session_streak"] == []
    assert [a["strategy"] for a in rep_4_anoms if a["code"] == "strategy_zero_signal_streak"] == ["commodity_macro"]


# ---------------------------------------------------------------------------
# 4. Byte-for-byte determinism across repeated writes (zero volatile timestamps)
# ---------------------------------------------------------------------------


def test_operational_report_json_and_md_are_byte_identical_across_calls(
    tmp_path: Path,
) -> None:
    sessions = _weekdays("2026-09-01", 10)
    repo, _, db_path = _seed_db(tmp_path, sessions)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE account_snapshots SET net_equity = '9999' WHERE cohort_id = ? AND session = ?",
            (COHORTS[0], sessions[9]),
        )
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"
    rep_a = build_operational_report(repo, GEN_ID, sessions[9], expected_cohorts=COHORTS)
    rep_b = build_operational_report(repo, GEN_ID, sessions[9], expected_cohorts=COHORTS)
    paths_a = write_operational_report(rep_a, out_a)
    paths_b = write_operational_report(rep_b, out_b)

    assert paths_a["json"].read_bytes() == paths_b["json"].read_bytes()
    assert paths_a["markdown"].read_bytes() == paths_b["markdown"].read_bytes()
    assert rep_a["invariant_violations"]
    assert rep_a["quiet_anomalies"]
    for item in [*rep_a["invariant_violations"], *rep_a["quiet_anomalies"]]:
        assert not any(
            k.endswith("_at") or k == "timestamp" for k in item
        ), f"volatile timestamp key found in {item}"


# ---------------------------------------------------------------------------
# 5. Dormant-bug regressions from board #136 / #139 (P0 #1, P1 #6, P2 #10)
# ---------------------------------------------------------------------------


def test_deterministic_source_coverage_strips_nested_noaa_volatile_fields_for_replay(
    tmp_path: Path,
) -> None:
    base_file = {
        "kind": "station_daily_csv",
        "bytes": 16073,
        "sha256": "abc123",
        "integrity_complete": True,
        "official_url": "https://www.ncei.noaa.gov/example.csv",
        "rows": 420,
    }
    cov_miss = {
        "complete": True,
        "publication_assessed_at": "2027-04-02T22:00:01+00:00",
        "files": [
            {
                **base_file,
                "acquired_at": "2027-04-02T22:00:01+00:00",
                "acquisition_started_at": "2027-04-02T22:00:00+00:00",
                "acquisition_completed_at": "2027-04-02T22:00:01+00:00",
                "cache_hit": "miss",
            }
        ],
    }
    cov_daily = {
        "complete": True,
        "publication_assessed_at": "2027-04-03T00:00:05+00:00",
        "files": [
            {
                **base_file,
                "acquired_at": "2027-04-03T00:00:05+00:00",
                "cache_hit": "daily",
            }
        ],
    }
    cov_etag = {
        "complete": True,
        "files": (
            {
                **base_file,
                "acquired_at": "2027-04-03T00:05:00+00:00",
                "acquisition_started_at": "2027-04-03T00:04:59+00:00",
                "acquisition_completed_at": "2027-04-03T00:05:00+00:00",
                "cache_hit": "etag_304",
            },
        ),
    }

    s_miss = _deterministic_source_coverage(cov_miss)
    s_daily = _deterministic_source_coverage(cov_daily)
    s_etag = _deterministic_source_coverage(cov_etag)
    assert s_miss == s_daily == {"complete": True, "files": [base_file]}
    assert s_etag == {"complete": True, "files": (base_file,)}
    # Raw input dict must remain untouched for callers inspecting live cache_hit metadata.
    assert cov_miss["files"][0]["cache_hit"] == "miss"

    # Durable replay via MetricStore.save_strategy_health succeeds without immutable health_id conflict.
    db = GenerationDB(tmp_path / GENERATION_DB_FILENAME)
    try:
        store = MetricStore(db)
        rec1 = classify_strategy_run(
            epoch_id=EPOCH,
            session=date(2027, 4, 2),
            policy_id="foundation-30d",
            strategy="weather_ag",
            data_sources=("noaa",),
            candidates=[],
            provider_errors={},
            exception=None,
        )
        rec1.evidence["source_coverage"] = {"noaa": s_miss}
        rec2 = classify_strategy_run(
            epoch_id=EPOCH,
            session=date(2027, 4, 2),
            policy_id="foundation-30d",
            strategy="weather_ag",
            data_sources=("noaa",),
            candidates=[],
            provider_errors={},
            exception=None,
        )
        rec2.evidence["source_coverage"] = {"noaa": s_daily}
        store.save_strategy_health(rec1)
        store.save_strategy_health(rec2)
    finally:
        db.close()


def test_stage_cohort_persists_lowercase_exit_reason_in_order_intents_meta_json(
    tmp_path: Path,
) -> None:
    session = date(2026, 10, 5)
    cutoff = datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc)

    class _StubStrategy:
        data_sources: tuple[str, ...] = ()

        def __init__(self, name: str, reason: str | None) -> None:
            self.name = name
            self._reason = reason

        def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
            return {}

        def check_exit(self, **kwargs: Any) -> tuple[bool, str]:
            if self._reason is None:
                return False, ""
            return True, self._reason

    cfg = GenerationConfig(
        enabled_strategies=("earnings_call", "weather_ag", "supply_chain")
    )
    cohort_cfg = CohortConfig(
        "horizon_30d_size_50k",
        str(tmp_path / "c"),
        "30d",
        "50k",
        use_llm=False,
        committee_mode="formula",
    )
    runner = DailyRunner(
        [cohort_cfg],
        cfg,
        generation_id=GEN_ID,
        generation_commit=COMMIT,
        state_dir=tmp_path / "state",
        strategies=[
            _StubStrategy("earnings_call", " STOP_LOSS "),
            _StubStrategy("weather_ag", "hold_period"),
            _StubStrategy("supply_chain", None),
        ],
    )
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        for idx, (strat, ticker) in enumerate(
            (("earnings_call", "AAA"), ("weather_ag", "BBB"), ("supply_chain", "CCC"))
        ):
            sig = SignalRecord(
                f"sig-{idx}",
                epoch.epoch_id,
                book.policy_id,
                f"ev-{idx}",
                strat,
                ticker,
                "long",
                cutoff,
                cutoff,
                date(2026, 10, 2),
                Decimal("100"),
                cutoff,
                f"hash-{idx}",
            )
            book.ledger.record_signal(sig)
            buy = OrderIntent(
                f"buy-{idx}",
                (sig.signal_id,),
                book.ledger.cohort_id,
                "buy",
                5,
                cutoff,
                session,
                "next_session_open",
                "pending",
                None,
                None,
            )
            book.ledger.stage_intent(buy)
            book.ledger.apply_fill(
                buy,
                Fill(
                    f"fill-{idx}",
                    buy.intent_id,
                    "buy",
                    session,
                    cutoff,
                    cutoff,
                    Decimal("100"),
                    Decimal("100"),
                    5,
                    Decimal("0"),
                    Decimal("0"),
                    Decimal("0"),
                ),
            )
        bars = {
            tkr: MarketBar(
                tkr, session, Decimal("94"), Decimal("100"), Decimal("93"), Decimal("94"),
                "fixture", cutoff, False,
            )
            for tkr in ("AAA", "BBB", "CCC")
        }
        snap = book.ledger.mark(session, bars, epoch.epoch_id, cutoff)
        book.ledger.connection.execute(
            "INSERT INTO session_runs (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at) "
            "VALUES ('sr-1', ?, ?, 1, '', ?, ?)",
            (book.ledger.cohort_id, session.isoformat(), cutoff.isoformat(), cutoff.isoformat()),
        )
        book.marked_account = snap
        state = DailyRunState(
            owner=runner,
            trading_date=session.isoformat(),
            session=session,
            processed_at=cutoff,
            epoch_id=epoch.epoch_id,
            shared_volatility_evidence={"AAA": 0.2, "BBB": 0.2, "CCC": 0.2},
        )
        staged = runner._stage_cohort(
            book, state, [], {"overall_regime": "normal"}, {}, bars, [], {"status": "no_candidates"}
        )
        assert len(staged["intents_staged"]) == 3

        rows = {
            str(r[0]): (str(r[1]), str(r[2]), r[3])
            for r in book.ledger.connection.execute(
                """SELECT s.ticker, i.price_rule, i.meta_json,
                          json_extract(i.meta_json, '$.exit_reason')
                   FROM order_intents i
                   JOIN intent_signals isg ON isg.intent_id = i.intent_id
                   JOIN signals s ON s.signal_id = isg.signal_id
                   WHERE i.side = 'sell'"""
            ).fetchall()
        }
        assert rows["AAA"] == ("next_session_open", '{"exit_reason":"stop_loss"}', "stop_loss")
        assert rows["BBB"] == ("next_session_open", '{"exit_reason":"hold_period"}', "hold_period")
        assert rows["CCC"] == ("resting_stop", "{}", None)
    finally:
        runner.close()


def test_operational_report_includes_carried_resting_stops_and_et_evening_dates(
    tmp_path: Path,
) -> None:
    s1, s2, s3 = "2026-10-05", "2026-10-06", "2026-10-07"
    repo, _, db_path = _seed_db(tmp_path, [s1, s2, s3])
    c0 = COHORTS[0]
    with sqlite3.connect(db_path) as conn:
        # 1) Carried resting_stop opened/eligible on s1, filled on s2.
        _, _, _, lot_filled = _add_entry_lot(
            conn, cohort=c0, session=s1, idx="rs-fill", ticker="AAA",
            event_key="ev-rs-fill", original_qty=5, open_qty=0,
        )
        _link_exit_intent(
            conn, cohort=c0, lot_id=lot_filled, intent_id="stop-filled",
            side="sell", price_rule="resting_stop", status="filled", qty=5,
            created_at=f"{s1}T20:00:00+00:00", eligible_session=s1,
            terminal_at=f"{s2}T14:30:00+00:00",
        )
        _insert(
            conn, "fills", fill_id="f-stop-filled", cohort_id=c0,
            intent_id="stop-filled", side="sell", session=s2, quantity=5,
        )
        _insert(
            conn, "lot_closures", closure_id="cl-rs-fill", cohort_id=c0,
            lot_id=lot_filled, fill_id="f-stop-filled", quantity=5, realized_pnl="-25",
        )
        # 2) Carried resting_stop eligible on s1, cancelled at 20:30 EDT on s2 (00:30 UTC on s3!).
        _, _, _, lot_canc = _add_entry_lot(
            conn, cohort=c0, session=s1, idx="rs-canc", ticker="BBB",
            event_key="ev-rs-canc", original_qty=5, open_qty=5,
        )
        _link_exit_intent(
            conn, cohort=c0, lot_id=lot_canc, intent_id="stop-canc-edt",
            side="sell", price_rule="resting_stop", status="cancelled", qty=5,
            created_at=f"{s1}T20:00:00+00:00", eligible_session=s1,
            terminal_at="2026-10-07T00:30:00+00:00",  # 2026-10-06 20:30 EDT == s2!
        )

    # Re-rendering historical s1 keeps BOTH carried resting stops as pending (no retroactive shrink).
    rep_s1 = build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS)
    assert rep_s1["cohorts"][c0]["order_intents"]["pending"] == 2
    assert rep_s1["cohorts"][c0]["order_intents"]["filled"] == 2  # the 2 buy entries
    assert rep_s1["invariant_violations"] == []

    # On s2, carried filled stop counts in order_intents.filled (matching fills.exits == 1),
    # and the 20:30 EDT cancelled stop counts on s2 (NOT s3) & flags unprotected_open_lot on s2!
    rep_s2 = build_operational_report(repo, GEN_ID, s2, expected_cohorts=COHORTS)
    assert rep_s2["cohorts"][c0]["fills"]["exits"] == 1
    assert rep_s2["cohorts"][c0]["order_intents"]["filled"] == 1
    assert rep_s2["cohorts"][c0]["order_intents"]["cancelled"] == 1
    assert rep_s2["cohorts"][c0]["order_intents"]["pending"] == 0
    assert any(
        v["code"] == "unprotected_open_lot" and v["lot_id"] == lot_canc
        for v in rep_s2["invariant_violations"]
    )

    # On s3, neither s2-terminalized resting stop is double-counted.
    rep_s3 = build_operational_report(repo, GEN_ID, s3, expected_cohorts=COHORTS)
    assert rep_s3["cohorts"][c0]["order_intents"]["cancelled"] == 0
    assert rep_s3["cohorts"][c0]["order_intents"]["filled"] == 0
