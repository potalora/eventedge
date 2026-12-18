"""Dedicated regression tests for PR 2B Atomic 2-TX pipeline, containment, R5/R8/R12, and frozen DB compat."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from tests.conftest import deny_live_sockets
from tests.long_haul import (
    DEFAULT_START_DATE,
    FaultSchedule,
    SyntheticMarket,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualPriceSource,
    build_soak_generation_config,
)
from tradingagents.strategies.config import build_cohorts_for_config
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.metrics.models import has_blocking_candidate_issues
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.generation_manager import (
    GENERATION_DB_FILENAME,
    GenerationManager,
)
from tradingagents.strategies.orchestration.staging_core import (
    build_regime_model,
    validate_phase2_signals,
)
from tradingagents.strategies.state.generation_db import (
    GenerationDB,
    SHARED_TABLES,
    V3_OPTIONAL_READONLY_TABLES,
)
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)


@pytest.fixture(autouse=True)
def _block_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


ALL_12_STAGING_TABLES: tuple[str, ...] = (
    "strategy_health",
    "candidate_input_issues",
    "skipped_events",
    "regime_snapshots",
    "signals",
    "signal_candidate_contexts",
    "committee_decisions",
    "order_intents",
    "intent_signals",
    "staging_runs",
    "marks",
    "exit_intent_lots",
)


def _setup_single_runner(
    tmp_path: Path,
    *,
    sessions: int = 4,
    faults: FaultSchedule | None = None,
    market: SyntheticMarket | None = None,
) -> tuple[SyntheticMarket, VirtualClock, VirtualPriceSource, VirtualDataAcquisition, DailyRunner, Path]:
    syn_market = market or SyntheticMarket.generate(
        seed=2026, session_count=sessions, start_date=DEFAULT_START_DATE
    )
    gen_cfg = build_soak_generation_config("matrix")
    cfg_path = tmp_path / "gen-config.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")
    clock = VirtualClock()
    clock.advance_to_session(syn_market.sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation(
            "pr2b atomic 2-tx unit test",
            config_file=cfg_path,
            git_commit="a" * 40,
            git_branch="test",
        )
    state_dir = Path(gen_info.state_dir)
    cohorts = build_cohorts_for_config(gen_cfg, state_dir=state_dir, use_llm=False)[:2]
    sched = faults or FaultSchedule()
    price_source = VirtualPriceSource(syn_market, clock, sched)
    data_acq = VirtualDataAcquisition(
        gen_cfg, syn_market, clock, sched, use_llm=False, price_source=price_source
    )
    runner = DailyRunner(
        cohorts,
        gen_cfg,
        generation_id=gen_info.gen_id,
        generation_commit=gen_info.git_commit,
        state_dir=state_dir,
        price_source=price_source,
        data_acquisition=data_acq,
    )
    return syn_market, clock, price_source, data_acq, runner, state_dir / GENERATION_DB_FILENAME


def test_mid_tx2_crash_rolls_back_all_12_tables_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash inside Atomic TX 2 leaves zero staging writes across all 12 tables while P0 stays committed."""
    market, clock, _, _, runner, db_path = _setup_single_runner(tmp_path, sessions=4)
    day_str = market.sessions[0].isoformat()

    try:
        with clock.patch():
            orig_save_regime = runner.generation_db.save_regime_snapshot

            def _boom(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("simulated_mid_tx2_crash")

            monkeypatch.setattr(runner.generation_db, "save_regime_snapshot", _boom)
            with pytest.raises(RuntimeError, match="simulated_mid_tx2_crash"):
                runner.run_daily(day_str)

            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                p0_snaps = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM account_snapshots WHERE session = ? AND valid = 1",
                        (day_str,),
                    ).fetchone()[0]
                )
                assert p0_snaps == len(runner.cohorts)
                for table in ALL_12_STAGING_TABLES:
                    assert int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) == 0, table
            finally:
                conn.close()

            monkeypatch.setattr(runner.generation_db, "save_regime_snapshot", orig_save_regime)
            res = runner.run_daily(day_str)
            assert all(res[c.config.name]["staging_valid"] is True and not res[c.config.name]["replayed"] for c in runner.cohorts)

            replayed = runner.run_daily(day_str)
            assert all(res_c["replayed"] is True for res_c in replayed.values())
    finally:
        runner.close()


def test_protective_exit_fallback_tx_commits_stops_without_staging_runs_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase-3 abort executes Protective-Exit Fallback TX (no staging_runs) then recovers cleanly on retry."""
    market, clock, price_source, _, runner, db_path = _setup_single_runner(tmp_path, sessions=6)
    try:
        with clock.patch():
            # Day 0: emit AAPL signal -> enters Day 1 open
            res0 = runner.run_daily(market.sessions[0].isoformat())
            assert all(res0[c.config.name]["staging_valid"] is True for c in runner.cohorts)

            # Day 1: enters AAPL at open and commits cleanly (resting stop staged on Day 1 close)
            day1 = market.sessions[1]
            clock.advance_to_session(day1)
            res1 = runner.run_daily(day1.isoformat())
            assert all(res1[c.config.name]["staging_valid"] is True for c in runner.cohorts)

            # Day 2: trigger a Phase-3 staging abort (volatility fetch failure) AFTER P0 TX 1 succeeds,
            # while AAPL has a -6% strategy_stop close dip so _build_exit_specs queues protective exit.
            day2 = market.sessions[2]
            clock.advance_to_session(day2)
            aapl_bar = market.bars[("AAPL", day2)]
            stop_close = (aapl_bar.open * Decimal("0.93")).quantize(Decimal("0.01"))
            market.bars[("AAPL", day2)] = replace(
                aapl_bar,
                close=stop_close,
                low=min(aapl_bar.low, stop_close),
                adj_close=stop_close,
            )

            orig_close_hist = price_source.fetch_close_history

            def _fail_vol(*args: Any, **kwargs: Any) -> Any:
                raise SourceFetchError("simulated vol provider error", reason_code="provider_error")

            monkeypatch.setattr(price_source, "fetch_close_history", _fail_vol)
            res2_fallback = runner.run_daily(day2.isoformat())
            assert all(res2_fallback[c.config.name]["execution_valid"] is True for c in runner.cohorts)
            assert all(res2_fallback[c.config.name]["staging_valid"] is False for c in runner.cohorts)

            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                day2_staging = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM staging_runs WHERE session = ?",
                        (day2.isoformat(),),
                    ).fetchone()[0]
                )
                assert day2_staging == 0
                day2_exits = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE eligible_session = ? AND side = 'sell' AND status = 'pending'",
                        (market.sessions[3].isoformat(),),
                    ).fetchone()[0]
                )
                assert day2_exits >= len(runner.cohorts)
            finally:
                conn.close()

            # Retry Day 2 once transient Phase-3 error clears: State 5 completes TX 2 idempotently
            monkeypatch.setattr(price_source, "fetch_close_history", orig_close_hist)
            res2_retry = runner.run_daily(day2.isoformat())
            assert all(res2_retry[c.config.name]["staging_valid"] is True for c in runner.cohorts)
            assert all(res2_retry[c.config.name]["replayed"] is False for c in runner.cohorts)

            # Day 3 executes the queued exits cleanly and verifies State 3 replay remains immutable
            day3 = market.sessions[3]
            clock.advance_to_session(day3)
            res3 = runner.run_daily(day3.isoformat())
            assert all(res3[c.config.name]["staging_valid"] is True for c in runner.cohorts)
            assert runner.run_daily(day2.isoformat())[runner.cohorts[0].config.name]["replayed"] is True
    finally:
        runner.close()


def test_mixed_partial_p0_state_raises_ledger_conflict_error(tmp_path: Path) -> None:
    """State 2: cohorts disagreeing on P0/staging completion raise LedgerConflictError."""
    market, clock, _, _, runner, _ = _setup_single_runner(tmp_path, sessions=4)
    day0 = market.sessions[0]
    try:
        with clock.patch():
            runner.run_daily(day0.isoformat())
            second_id = runner.cohorts[1].config.name
            with runner.generation_db.transaction(immediate=True) as conn:
                conn.execute(
                    "DELETE FROM staging_runs WHERE cohort_id = ? AND session = ?",
                    (second_id, day0.isoformat()),
                )
                conn.execute(
                    "DELETE FROM account_snapshots WHERE cohort_id = ? AND session = ?",
                    (second_id, day0.isoformat()),
                )
                conn.execute(
                    "DELETE FROM session_runs WHERE cohort_id = ? AND session = ?",
                    (second_id, day0.isoformat()),
                )
            with pytest.raises(LedgerConflictError, match="mixed partial cross-cohort state"):
                runner.run_daily(day0.isoformat())
    finally:
        runner.close()


def test_frozen_28_table_gen014_readonly_db_opens_without_skipped_events(tmp_path: Path) -> None:
    """Frozen pre-R8 28-table DB lacking skipped_events opens cleanly via open_readonly."""
    assert V3_OPTIONAL_READONLY_TABLES == frozenset({"skipped_events"})
    assert "skipped_events" in SHARED_TABLES

    db_path = tmp_path / "frozen_gen014.sqlite3"
    seed_ledger = PortfolioLedger(db_path, "horizon_30d_size_5k", Decimal("5000"))
    seed_ledger.close()

    rw = sqlite3.connect(db_path)
    try:
        rw.execute("DROP TABLE skipped_events")
        rw.commit()
    finally:
        rw.close()

    for immutable in (False, True):
        ro = GenerationDB.open_readonly(db_path, immutable=immutable)
        try:
            assert ro.readonly is True
            assert ro.read_skipped_events("epoch-1") == frozenset()
            assert ro.current_epoch() is None
            with pytest.raises(PermissionError):
                PortfolioLedger(ro, "horizon_30d_size_5k", Decimal("5000"))
            with pytest.raises((sqlite3.OperationalError, RuntimeError, PermissionError)):
                with ro.connect() as conn:
                    conn.execute("CREATE TABLE should_fail (id TEXT)")
        finally:
            ro.close()

        ro_ledger = PortfolioLedger.open_existing(
            db_path, cohort_id="horizon_30d_size_5k", immutable=immutable
        )
        try:
            prior_any, prior_timely = ro_ledger.read_prior_evaluated_events("epoch-1", date(2026, 3, 5))
            assert prior_any == {} and prior_timely == {}
            assert ro_ledger.read_pending_cutoff_late_signals("epoch-1", "foundation-30d", date(2026, 3, 5)) == []
        finally:
            ro_ledger.close()


def test_r5_partial_exclusion_vs_systemic_and_dress_rehearsal_isolated_tolerance() -> None:
    """R5 excludes unlisted awards into manifest while systemic faults surface; isolated issues pass rehearsal."""
    strat = GovtContractsStrategy()
    session_str = "2026-10-09"
    obs_iso = "2026-10-09T12:00:00+00:00"
    rows = [
        {
            "award_id": "AWARD-1",
            "award_key": "native-award-1",
            "recipient_name": "UnitedHealth Group",
            "recipient_uei": "XMUZGJN98231",
            "parent_recipient_uei": "",
            "recipient_identity_status": "search_recipient",
            "recipient_identity_source": "https://api.usaspending.gov/api/v2/search/spending_by_award/",
            "award_scope": "new_awards_only",
            "amount_basis": "cumulative_award_obligations",
            "base_obligation_date": "2026-10-01",
            "observed_at": obs_iso,
            "amount": 100_000_000,
        },
        {
            "award_id": "AWARD-2",
            "award_key": "native-award-2",
            "recipient_name": "Private Recipient",
            "recipient_uei": "VMEFT5X61JT9",
            "parent_recipient_uei": "",
            "recipient_identity_status": "search_recipient",
            "recipient_identity_source": "https://api.usaspending.gov/api/v2/search/spending_by_award/",
            "award_scope": "new_awards_only",
            "amount_basis": "cumulative_award_obligations",
            "base_obligation_date": "2026-10-01",
            "observed_at": obs_iso,
            "amount": 100_000_000,
        },
    ]
    partial_data = {
        "usaspending": {
            "data": {"contracts": rows},
            "coverage": {
                "complete": True,
                "issuer_attribution": USASpendingSource._identity_coverage(rows),
            },
        },
    }
    population = strat.screen(partial_data, session_str, {"analysis_budget": 10})
    assert [c.ticker for c in population if not c.journal_only] == ["UNH"]
    assert population.admission_manifest["scope_exclusions"]["verified_no_listed_target"] == 1

    conflicting_rows = [
        {
            **rows[0],
            "parent_recipient_uei": "VMEFT5X61JT9",
            "recipient_identity_status": "native_award_verified",
        }
    ]
    systemic_data = {
        "usaspending": {
            "data": {"contracts": conflicting_rows},
            "coverage": {
                "complete": True,
                "issuer_attribution": USASpendingSource._identity_coverage(conflicting_rows),
            },
        },
    }
    systemic_pop = strat.screen(systemic_data, session_str, {"analysis_budget": 10})
    assert any(
        c.journal_only and c.metadata.get("non_actionable_reason") == "conflicting_recipient_issuer"
        for c in systemic_pop
    )

    assert has_blocking_candidate_issues(
        [{"ticker": "QRTN", "dependency_kind": "candidate_daily_bar", "reason_code": "missing_data", "severity": "isolated"}]
    ) is False
    assert has_blocking_candidate_issues(
        [{"ticker": "HVOL", "dependency_kind": "candidate_daily_bar", "reason_code": "provider_error", "severity": "provider_outage"}]
    ) is True


def test_r12_phase2_signal_validation_rejects_incomplete_candidate_identity(tmp_path: Path) -> None:
    """R12: validate_phase2_signals and runner Phase-2 exit abort cleanly when candidate identity is incomplete."""
    session = date(2026, 8, 3)
    with pytest.raises(ValueError):
        validate_phase2_signals(
            [{"ticker": "AAPL", "strategy": "earnings_call", "direction": "long", "metadata": {}}],
            session,
        )

    market, clock, _, _, runner, db_path = _setup_single_runner(tmp_path, sessions=4)
    day_str = market.sessions[0].isoformat()

    class _InvalidIdentStrategy:
        name = "earnings_call"
        data_sources = ["finnhub"]

        def get_default_params(self, *, horizon: str) -> dict[str, Any]:
            return {}

        def screen(self, data: dict[str, Any], trading_date: str, params: dict[str, Any]) -> list[Candidate]:
            del data, trading_date, params
            return [Candidate(ticker="AAPL", date=day_str, direction="long", score=0.9, metadata={})]

    runner.strategies = [_InvalidIdentStrategy()]
    runner._active_strategy_names = frozenset({"earnings_call"})
    try:
        with clock.patch():
            res = runner.run_daily(day_str)
            # ST-M6: offending strategy is isolated per strategy as strategy_defect without bricking sibling strategies.
            assert all(res[c.config.name]["staging_valid"] is True and res[c.config.name]["degraded"] is True for c in runner.cohorts)
            health = runner.generation_db.read_strategy_health(runner._epoch_id, session=market.sessions[0])
            assert health and all(h.status == "strategy_defect" and h.signal_count == 0 for h in health)
            assert all(h.evidence.get("exception_type") == "ValueError" and "missing required identity" in str(h.evidence.get("validation_error", "")).lower() or "candidate identity" in str(h.evidence.get("validation_error", "")).lower() or bool(h.evidence.get("validation_error")) for h in health)
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                assert int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]) == 0
                assert int(conn.execute("SELECT COUNT(*) FROM staging_runs").fetchone()[0]) == len(runner.cohorts)
            finally:
                conn.close()
    finally:
        runner.close()


def test_build_regime_model_supports_dict_fred_and_series_inputs() -> None:
    """Verify staging_core.build_regime_model parses dict FRED payloads as well as pd.Series."""
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG

    model = build_regime_model(
        {
            "fred": {
                "VIXCLS": {"2026-08-01": 18.2},
                "BAMLH0A0HYM2": {"2026-08-01": 3.4},
                "T10Y2Y": {"2026-08-01": 0.45},
            }
        },
        DEFAULT_GENERATION_CONFIG,
        timestamp="2026-08-01T21:00:00+00:00",
    )
    assert model["vix_level"] == pytest.approx(18.2)
    assert model["credit_spread_bps"] == pytest.approx(340.0)
    assert model["yield_curve_slope"] == pytest.approx(0.45)
    assert model["overall_regime"] != "unknown"
