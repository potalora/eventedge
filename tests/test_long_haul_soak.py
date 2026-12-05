"""Tiered offline long-haul soak, fault-injection, and causality test suite.

- Unmarked tests: fast PR suite (< 8s target) exercising matrix & isolated layouts,
  multi-regime OHLCV, fault matrix, Gemini 4 HTTP stub, every-session Decimal
  oracle, counterfactual future-mutation causality proof, and CLI closure.
- ``@pytest.mark.soak``: full 1-year (252-session) matrix (16 books) and isolated
  (8 $100k books) runs with scaling, SQLite/WAL size, determinism, and closure gates.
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
    """24-session 16-book matrix run with full fault matrix, oracle, and CLI closure."""
    sessions = 24
    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=2026,
            sessions=sessions,
            layout="matrix",
            use_llm=False,
            start_date=DEFAULT_START_DATE,
            check_quick_check_every_session=True,
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 16
    assert report.quick_check == "ok"
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.late_signals_seen > 0
    assert report.faults_injected >= 5

    # Verify late post-close signal was carried forward and missing-bar ticker was quarantined
    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        quarantines = conn.execute(
            "SELECT COUNT(*) FROM candidate_input_issues WHERE ticker = 'QRTN'"
        ).fetchone()[0]
        assert int(quarantines) >= 1
    finally:
        conn.close()

    market_end = SyntheticMarket.generate(seed=2026, session_count=sessions).sessions[-1].isoformat()
    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=market_end,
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
            start_date=date(2026, 5, 1),  # growing season -> exercises weather_ag LLM path too
        ),
    )

    assert report.ok, f"violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 8
    assert report.llm_calls > 0
    assert report.llm_retries >= 1
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True

    market_end = SyntheticMarket.generate(
        seed=2027, session_count=sessions, start_date=date(2026, 5, 1)
    ).sessions[-1].isoformat()
    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=market_end,
        expected_sessions=sessions,
        horizon="3m",
        include_prediction_lab=False,
    )
    assert closure["ok"], f"closure failures={closure['failures']}"


def test_counterfactual_future_mutation_causality_proof(tmp_path: Path) -> None:
    """Point-in-time proof: mutating ALL bars/events/signals at t+1..T produces byte-identical DB at t."""
    total = 22
    cutoff = 11
    base_market = SyntheticMarket.generate(seed=31415, session_count=total)
    mutated_market = base_market.with_future_mutated(cutoff, mutation_seed=99999)

    # Trim ONLY the list of sessions to execute [0..cutoff], while keeping ALL future
    # bars, FRED observations, corporate actions, and strategy dicts live in both markets.
    base_prefix = SyntheticMarket(
        **{**base_market.__dict__, "sessions": base_market.sessions[: cutoff + 1]}
    )
    mutated_prefix = SyntheticMarket(
        **{**mutated_market.__dict__, "sessions": mutated_market.sessions[: cutoff + 1]}
    )

    no_faults = FaultSchedule()
    rep_base = run_soak(
        tmp_path / "base",
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="isolated", faults=no_faults),
        market=base_prefix,
    )
    rep_mut = run_soak(
        tmp_path / "mutated",
        SoakConfig(seed=31415, sessions=cutoff + 1, layout="isolated", faults=no_faults),
        market=mutated_prefix,
    )

    assert rep_base.ok, f"base violations={rep_base.violations[:5]}"
    assert rep_mut.ok, f"mutated violations={rep_mut.violations[:5]}"
    assert rep_base.total_fills > 0

    hash_base = normalized_db_state_hash(rep_base.db_path)
    hash_mut = normalized_db_state_hash(rep_mut.db_path)
    assert hash_base == hash_mut, "Future mutation leaked into state at cutoff session t!"


def test_tier2_outage_isolated_to_affected_strategy(tmp_path: Path) -> None:
    """A single Tier-2 CFTC outage fails only commodity_macro and recovers cleanly next session."""
    faults = FaultSchedule.from_events(
        [FaultEvent(session_index=4, kind="tier2_outage", target="cftc", duration_sessions=1)]
    )
    report = run_soak(
        tmp_path,
        SoakConfig(seed=404, sessions=8, layout="isolated", faults=faults),
    )
    assert report.ok, f"violations={report.violations[:5]}"

    sessions = SyntheticMarket.generate(seed=404, session_count=8).sessions
    outage_day = sessions[4].isoformat()
    recovery_day = sessions[5].isoformat()

    conn = sqlite3.connect(f"file:{report.db_path}?mode=ro", uri=True)
    try:
        outage_health = {
            str(r[0]): str(r[1])
            for r in conn.execute(
                "SELECT strategy, status FROM strategy_health WHERE session = ?", (outage_day,)
            )
        }
        recovery_health = {
            str(r[0]): str(r[1])
            for r in conn.execute(
                "SELECT strategy, status FROM strategy_health WHERE session = ?", (recovery_day,)
            )
        }
        valid_snaps = int(
            conn.execute(
                "SELECT COUNT(*) FROM account_snapshots WHERE session = ? AND valid = 1",
                (outage_day,),
            ).fetchone()[0]
        )
    finally:
        conn.close()

    assert outage_health["commodity_macro"] == "data_failure"
    assert outage_health["earnings_call"] in {"signals", "legitimate_no_event"}
    assert outage_health["govt_contracts"] in {"signals", "legitimate_no_event"}
    assert recovery_health["commodity_macro"] in {"signals", "legitimate_no_event"}
    assert valid_snaps == 8


def test_cli_entrypoint_json_contract(tmp_path: Path) -> None:
    """CLI entrypoint exits 0 and emits strict JSON matching dress_rehearsal ergonomics."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = soak_cli_main(
            [
                "--sessions",
                "10",
                "--seed",
                "77",
                "--layout",
                "isolated",
                "--tmp-dir",
                str(tmp_path),
                "--json",
            ]
        )
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["ok"] is True
    assert payload["sessions"] == 10
    assert payload["seed"] == 77
    assert payload["failures"] == []
    assert payload["runs"]["isolated"]["ok"] is True
    assert payload["closures"]["isolated"]["ok"] is True


# ===========================================================================
# Full 1-year (252-session) soak suite (@pytest.mark.soak)
# ===========================================================================


@pytest.mark.soak
def test_soak_full_year_matrix_16_books(tmp_path: Path) -> None:
    """Full 252-session (1-year) 16-book matrix soak spanning holidays, half-days, DST, year rollover."""
    seed = _soak_env_seed()
    sessions = _soak_env_sessions()
    market = SyntheticMarket.generate(seed=seed, session_count=sessions, start_date=DEFAULT_START_DATE)

    # Confirm calendar genuinely spans year rollover & growing-season boundary when sessions >= 252
    if sessions >= 252:
        years = {d.year for d in market.sessions}
        months = {d.month for d in market.sessions}
        assert len(years) >= 2, f"expected year rollover in 252 sessions, got {years}"
        assert {3, 4, 9, 10}.issubset(months), f"expected growing-season boundaries, got {months}"

    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=seed,
            sessions=sessions,
            layout="matrix",
            use_llm=False,
            start_date=DEFAULT_START_DATE,
        ),
        market=market,
    )

    assert report.ok, f"matrix soak violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 16
    assert report.quick_check == "ok"
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.stop_fills > 0, "expected flash dips to trigger resting stop fills"
    assert report.open_chase_rejections > 0, "expected >5% overnight gaps to trigger max_open_chase_pct rejections"
    assert report.dividends_paid > 0, "expected ex->pay cash dividends to settle"
    assert report.splits_applied > 0, "expected forward 2:1 splits to apply to open lots"
    assert report.outcomes_scored > 0, "expected exact-session diagnostic outcomes to be scored"
    assert report.late_signals_seen > 0

    # Catastrophic latency-scaling guardrail (strict <1.8x O(N^2) check is tracked via xfail below)
    assert report.scaling_ratio < 12.0, (
        f"catastrophic latency degradation: first50_p50={report.first50_p50_ms}ms "
        f"last50_p50={report.last50_p50_ms}ms ratio={report.scaling_ratio}"
    )
    assert report.sqlite_bytes < 100 * 1024 * 1024, f"sqlite_bytes={report.sqlite_bytes} exceeded 100 MiB"
    assert report.wal_bytes < 100 * 1024 * 1024, f"wal_bytes={report.wal_bytes} exceeded 100 MiB"

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=market.sessions[-1].isoformat(),
        expected_sessions=sessions,
        horizon="3m",
    )
    assert closure["ok"], f"matrix closure failures={closure['failures']}"
    if sessions > 100:
        assert closure["run_history_len"] == 100


@pytest.mark.soak
def test_soak_full_year_isolated_8_books(tmp_path: Path) -> None:
    """Full 252-session (1-year) 8-book $100k isolated soak with faults, corporate actions, and closure."""
    seed = _soak_env_seed()
    sessions = _soak_env_sessions()
    market = SyntheticMarket.generate(seed=seed, session_count=sessions, start_date=DEFAULT_START_DATE)

    report = run_soak(
        tmp_path,
        SoakConfig(
            seed=seed,
            sessions=sessions,
            layout="isolated",
            use_llm=False,
            start_date=DEFAULT_START_DATE,
        ),
        market=market,
    )

    assert report.ok, f"isolated soak violations={report.violations[:5]}"
    assert report.sessions_run == sessions
    assert report.cohorts_count == 8
    assert report.quick_check == "ok"
    assert report.replay_db_unchanged is True
    assert report.p0_rollback_verified is True
    assert report.total_signals > 0
    assert report.total_fills > 0
    assert report.stop_fills > 0
    assert report.open_chase_rejections > 0
    assert report.dividends_paid > 0
    assert report.splits_applied > 0
    assert report.outcomes_scored > 0
    assert report.scaling_ratio < 12.0, (
        f"catastrophic latency degradation: first50_p50={report.first50_p50_ms}ms "
        f"last50_p50={report.last50_p50_ms}ms ratio={report.scaling_ratio}"
    )
    assert report.sqlite_bytes < 100 * 1024 * 1024
    assert report.wal_bytes < 100 * 1024 * 1024

    closure = run_pipeline_closure(
        tmp_path,
        Path(report.db_path),
        report.gen_id,
        last_session=market.sessions[-1].isoformat(),
        expected_sessions=sessions,
        horizon="3m",
    )
    assert closure["ok"], f"isolated closure failures={closure['failures']}"
    if sessions > 100:
        assert closure["run_history_len"] == 100


@pytest.mark.soak
def test_soak_same_seed_determinism(tmp_path: Path) -> None:
    """Running the same seed twice independently produces byte-identical logical DB state."""
    seed = _soak_env_seed()
    sessions = min(30, _soak_env_sessions())
    rep_a = run_soak(
        tmp_path / "run_a",
        SoakConfig(seed=seed, sessions=sessions, layout="isolated", use_llm=False),
    )
    rep_b = run_soak(
        tmp_path / "run_b",
        SoakConfig(seed=seed, sessions=sessions, layout="isolated", use_llm=False),
    )
    assert rep_a.ok and rep_b.ok
    assert normalized_db_state_hash(rep_a.db_path) == normalized_db_state_hash(rep_b.db_path)


@pytest.mark.soak
@pytest.mark.xfail(
    strict=True,
    reason=(
        "BUG: O(N^2) per-session scaling in session_executor.py:343 due_outcome_signals "
        "(unbounded read_signals + uncached trading_calendar.held_session, called 2x/cohort "
        "by daily_pipeline.py:1301,1304) and daily_pipeline.py:2047 _pending_late_signals"
    ),
)
def test_soak_session_latency_no_quadratic_growth_bug(tmp_path: Path) -> None:
    """Per-session p50 latency should stay bounded (<1.8x) over 60 sessions without O(N^2) scans."""
    report = run_soak(
        tmp_path,
        SoakConfig(seed=2026, sessions=60, layout="matrix", use_llm=False),
    )
    assert report.ok, f"violations={report.violations[:5]}"
    assert report.scaling_ratio < 1.8, (
        f"O(N^2) scaling detected: first30_p50={report.first50_p50_ms}ms "
        f"last30_p50={report.last50_p50_ms}ms ratio={report.scaling_ratio}"
    )
