"""Tiered offline long-haul soak, fault-injection, and causality test suite.

- Unmarked tests: fast PR suite (< 8s target) exercising matrix & isolated layouts,
  multi-regime transitions, fault matrix (including HTTP 429, cold-start DB reopens,
  mid-P0 rollback hash check, idempotent replay), Gemini 4 HTTP stub, delayed dividend
  enrichment, reverse-split pending entry, strategy stop-loss exit, counterfactual
  future-mutation causality proof, and CLI closure.
- ``@pytest.mark.soak``: parametrized full 1-year (252-session) matrix (16 books) and
  isolated (8 $100k books) runs + same-seed determinism + O(N^2) scaling regression.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import sqlite3

import pytest

from tests.conftest import deny_live_sockets
from tests.long_haul import (
    DEFAULT_START_DATE,
    FaultEvent,
    FaultSchedule,
    REVERSE_SPLIT_TICKER,
    SoakConfig,
    SyntheticMarket,
    normalized_db_state_hash,
    run_pipeline_closure,
    run_soak,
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
    assert report.late_signals_seen > 0
    assert report.faults_injected >= 5
    # Verify real multi-regime classification (zero "unknown")
    assert "unknown" not in report.regimes_seen
    assert {"benign", "stressed"}.issubset(set(report.regimes_seen)), f"regimes={report.regimes_seen}"

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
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


def test_fast_isolated_llm_stub_thought_parts_and_retry(tmp_path: Path) -> None:
    """20-session 8-book isolated run exercising Gemini 4 thought parts, fenced JSON, and 503 retry."""
    sessions = 20
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2027,
            sessions=sessions,
            layout="isolated",
            use_llm=True,
            start_date=date(2026, 5, 1),
            reopen_every=10,
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 8
    assert report.reopens_count == 1
    assert report.llm_calls > 0
    assert report.llm_retries >= 1
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert "unknown" not in report.regimes_seen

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
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="isolated", faults=no_faults, reopen_every=0),
        market=base_prefix,
    )
    rep_mut = run_soak(
        tmp_path / "mutated",
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="isolated", faults=no_faults, reopen_every=0),
        market=mutated_prefix,
    )

    assert rep_base.ok and rep_mut.ok
    assert rep_base.total_fills > 0
    assert normalized_db_state_hash(rep_base.db_path) == normalized_db_state_hash(rep_mut.db_path)


def test_tier2_outage_isolated_to_affected_strategy(tmp_path: Path) -> None:
    """A single Tier-2 CFTC outage fails only commodity_macro and recovers cleanly next session."""
    faults = FaultSchedule.from_events([FaultEvent(session_index=4, kind="tier2_outage", target="cftc")])
    market = SyntheticMarket.generate(seed=404, session_count=8)
    report = run_soak(tmp_path, SoakConfig(seed=404, sessions=8, layout="isolated", faults=faults, reopen_every=0), market=market)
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
    assert valid_snaps == 8


def test_cli_entrypoint_json_contract(tmp_path: Path) -> None:
    """CLI entrypoint exits 0 and emits strict JSON matching dress_rehearsal ergonomics."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = soak_cli_main(["--sessions", "10", "--seed", "77", "--layout", "isolated", "--tmp-dir", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["ok"] is True
    assert payload["sessions"] == 10 and payload["seed"] == 77
    assert payload["failures"] == []
    assert payload["runs"]["isolated"]["ok"] is True
    assert payload["closures"]["isolated"]["ok"] is True


def test_apr_sep_noaa_volatile_same_day_retry_bug(tmp_path: Path) -> None:
    """Apr-Sep same-day Phase-3/4 retry with mutated NOAA acquired_at/cache_hit should succeed cleanly."""
    faults = FaultSchedule.from_events([FaultEvent(session_index=3, kind="noaa_volatile_retry", target="noaa")])
    report = run_soak(
        tmp_path,
        SoakConfig(seed=501, sessions=6, layout="isolated", start_date=date(2026, 5, 1), faults=faults, reopen_every=0),
    )
    assert report.ok, f"violations={report.violations[:3]}"


def test_post_midnight_catchup_unsettled_dividend_bug(tmp_path: Path) -> None:
    """Running a catch-up session past midnight ET with an unsettled dividend should not invalidate the epoch."""
    # Delayed dividend accrues on session 3 (AAPL held from session 1) and enriches on session 5
    faults = FaultSchedule.from_events([FaultEvent(session_index=5, kind="post_midnight_catchup", target="clock")])
    report = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=12, layout="isolated", start_date=DEFAULT_START_DATE, faults=faults, reopen_every=0),
    )
    assert report.ok, f"violations={report.violations[:3]}"


def test_usaspending_mixed_partial_crosswalk_soak_clean(tmp_path: Path) -> None:
    """Short no-fault soak with mixed USASpending partial-crosswalk awards stays clean end-to-end."""
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=7,
            layout="isolated",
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


# ===========================================================================
# Full 1-year (252-session) soak suite (@pytest.mark.soak)
# ===========================================================================


@pytest.mark.soak
@pytest.mark.parametrize("layout,expected_cohorts", [("matrix", 16), ("isolated", 8)])
def test_soak_full_year_layout(tmp_path: Path, layout: str, expected_cohorts: int) -> None:
    """Full 252-session (1-year) soak across matrix (16 books) and isolated (8 $100k books)."""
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
    assert report.stop_fills > 0 and report.open_chase_rejections > 0
    assert report.dividends_paid > 0 and report.splits_applied > 0 and report.outcomes_scored > 0
    max_scaling_ratio = 6.5 if layout == "matrix" else 4.5
    assert report.scaling_ratio < max_scaling_ratio, (
        f"latency degradation ratio={report.scaling_ratio} >= {max_scaling_ratio} ({layout})"
    )
    assert report.sqlite_bytes < 100 * 1024 * 1024 and report.wal_bytes < 100 * 1024 * 1024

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
    rep_a = run_soak(tmp_path / "run_a", SoakConfig(seed=seed, sessions=sessions, layout="isolated", reopen_every=15))
    rep_b = run_soak(tmp_path / "run_b", SoakConfig(seed=seed, sessions=sessions, layout="isolated", reopen_every=15))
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
