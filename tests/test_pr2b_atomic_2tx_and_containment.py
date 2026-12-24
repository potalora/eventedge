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
    VirtualBorrowSource,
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
    borrow_source = VirtualBorrowSource(syn_market, clock)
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
        borrow_source=borrow_source,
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
            # while AAPL has a -13% strategy_stop close dip (relative to entry price) so _build_exit_specs queues protective exit.
            day2 = market.sessions[2]
            clock.advance_to_session(day2)
            aapl_entry = Decimal(str(runner.cohorts[0].ledger.open_positions()[0]["avg_price"]))
            aapl_bar = market.bars[("AAPL", day2)]
            stop_close = (aapl_entry * Decimal("0.87")).quantize(Decimal("0.01"))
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


def test_phase3b_empty_sip_no_peer_spoof_and_partial_profile_timeout_never_persists_signal(tmp_path: Path) -> None:
    """ST-B1 (no governed_bars peer spoof) & ST-B2 (partial Finnhub timeout -> provider_outage, NOT signals/skipped)."""
    from datetime import timedelta
    from types import SimpleNamespace
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.config import CohortConfig
    from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
    from tradingagents.strategies.modules.govt_contracts import load_govt_contracts_crosswalk
    from tradingagents.strategies.orchestration import staging_core as _sc
    from tradingagents.strategies.orchestration.daily_pipeline import _StagingOutageAbort
    from tradingagents.strategies.trading_calendar import session_close

    session = date(2026, 8, 10)
    # 1) Empty HTTP 200 SIP without a real 61-session peer in price_cache -> _StagingOutageAbort, 0 skipped_events.
    runner = DailyRunner(
        [CohortConfig("horizon_3m_size_50k", str(tmp_path / "sip"), "3m", "50k", use_llm=False)],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_stb1",
        generation_commit="a" * 40,
        state_dir=tmp_path / "sip",
        price_source=SimpleNamespace(
            fetch_close_history=lambda tks, *_a, **_kw: CloseHistoryResult(closes={}, missing=tuple(tks), provider_outage=False)
        ),
        strategies=[],
    )
    try:
        assert not hasattr(runner, "_active_governed_bars")
        skipped: list[Any] = []
        with pytest.raises(_StagingOutageAbort):
            runner._run_phase3b_candidate_volatility(
                session,
                session_close(session) + timedelta(minutes=20),
                {"yfinance": {"prices": {}}},
                {"3m": ([{"ticker": "UI", "strategy": "earnings_call", "metadata": {"year": 2026, "quarter": 2}}], {}, ())},
                lambda *_a, **_kw: None,
                lambda tk: skipped.append(tk),
            )
        assert skipped == []
    finally:
        runner.close()

    # 2) ST-B2: partial Finnhub timeout -> severity="provider_outage", NOT in non_actionable (signals) & NOT isolated;
    #    HTTP 200 {} ("not_found") -> isolates cleanly via true_missing!
    cw = load_govt_contracts_crosswalk()["verified_uei_issuers"]
    pairs, seen_tk = [], set()
    for uei, meta in cw.items():
        if meta["ticker"] not in seen_tk:
            seen_tk.add(meta["ticker"])
            pairs.append((uei, meta))
        if len(pairs) == 3:
            break
    (u1, m1), (u2, m2), (u3, m3) = pairs
    tk1, tk2, tk3 = m1["ticker"], m2["ticker"], m3["ticker"]
    contracts = [
        {
            "award_id": f"AWD-TO-{i}", "award_key": f"k-to-{i}", "amount": 60_000_000.0,
            "base_obligation_date": session.isoformat(), "observed_at": f"{session.isoformat()}T14:00:00Z",
            "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
            "recipient_name": m["issuer_name"], "recipient_uei": u, "recipient_identity_status": "native_award_verified",
        }
        for i, (u, m) in enumerate(((u1, m1), (u2, m2), (u3, m3)))
    ]
    pop = GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {tk1: {"market_cap": 1_000_000_000.0, "as_of_date": session.isoformat()}}},
        session.isoformat(),
        {"scoring_mode": "cap_normalized", "analysis_budget": 3},
    )
    cont = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=pop,
        session=session,
        base_provider_errors={},
        admission_manifest=pop.admission_manifest,
        govt_profile_errors={
            tk2: {"status": "unavailable", "reason_code": "timeout"},
            tk3: {"status": "not_found", "reason_code": "not_found"},
        },
    )
    assert any(f.ticker == tk2 and f.severity == "provider_outage" and f.reason_code == "provider_error" for f in cont.isolated_faults)
    assert not any(f.ticker == tk2 and f.severity == "isolated" for f in cont.isolated_faults)
    assert all(getattr(c, "ticker", "") != tk2 for c in cont.non_actionable), "Transient timeout must NEVER persist into signals"
    assert any(f.ticker == tk3 and f.severity == "isolated" and f.reason_code == "missing_data" for f in cont.isolated_faults)


def test_post_open_and_partial_non_causal_market_cap_fail_closed(tmp_path: Path) -> None:
    """DC-M8 & ST-M1: post-open & partial non_causal_market_cap fail closed unconditionally."""
    from datetime import timedelta
    import time
    from tradingagents.strategies.config import CohortConfig, GenerationConfig, USASpendingConfig
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.modules.govt_contracts import load_govt_contracts_crosswalk
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.trading_calendar import next_session, session_open

    session = date(2026, 8, 10)
    late_now = session_open(next_session(session)) + timedelta(minutes=10)
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized", min_award_amount=10_000_000.0),
    )
    uei, meta = next(iter(load_govt_contracts_crosswalk()["verified_uei_issuers"].items()))
    tk = meta["ticker"]
    contracts = [
        {
            "award_id": "AWD-M8", "award_key": "k-m8", "amount": 50_000_000.0,
            "base_obligation_date": session.isoformat(), "observed_at": f"{session.isoformat()}T18:00:00Z",
            "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
            "recipient_name": meta["issuer_name"], "recipient_uei": uei, "recipient_identity_status": "native_award_verified",
        }
    ]

    class _StubEnr:
        name = "enrichment"
        def is_available(self) -> bool:
            return True
        def fetch_profiles(self, tickers):
            return {"profiles": {t: {"market_cap": 500_000_000.0, "sector": "Industrials"} for t in tickers}}

    reg = DataSourceRegistry()
    reg.register(_StubEnr())
    runner = DailyRunner(
        [CohortConfig("horizon_3m_size_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False)],
        cfg,
        generation_id="gen_m8",
        generation_commit="a" * 40,
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(cfg, registry=reg),
        strategies=[GovtContractsStrategy()],
    )
    try:
        runner._epoch_id = "ep-m8"
        shared = {"usaspending": {"data": {"contracts": contracts}}}
        _, errs = runner._prefetch_govt_market_caps(
            session.isoformat(), session, late_now, shared, (), time.monotonic() + 60.0
        )
        assert errs == {tk: {"status": "non_causal", "reason_code": "non_causal_market_cap"}}
        iso: list[Any] = []
        sigs, _, health = runner._screen_for_horizon(
            shared, session.isoformat(), "3m", govt_profile_errors=errs, isolated_faults_out=iso
        )
        assert all(s["journal_only"] is True for s in sigs) and iso == []
        assert health[0].status == "data_failure"
        assert health[0].evidence["provider_errors"] == {"market_cap": "non_causal_market_cap"}
    finally:
        runner.close()


def test_unclassified_strategy_silence_stops_failed_report_and_prior_epoch_invalid(tmp_path: Path) -> None:
    """ST-B2 (R1): missing active strategy triggers unclassified_strategy_silence -> stops, outcome=failed, prior_epoch_invalid."""
    from tradingagents.strategies.metrics.epochs import EpochManager
    from tradingagents.strategies.orchestration.operational_report import build_operational_report

    market, clock, _, _, runner, db_path = _setup_single_runner(tmp_path, sessions=4)
    cohorts = [b.config for b in runner.cohorts]
    try:
        with clock.patch():
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[0].isoformat()).values())
            clock.advance_to_session(market.sessions[1])
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[1].isoformat()).values())

            day2 = market.sessions[2]
            clock.advance_to_session(day2)
            entry_by_tk = {
                str(pos["ticker"]): Decimal(str(pos["avg_price"]))
                for book in runner.cohorts
                for pos in book.ledger.open_positions()
            }
            assert entry_by_tk, "Expected at least one open position by Day 2"
            for tk, entry_px in entry_by_tk.items():
                bar = market.bars[(tk, day2)]
                dip = (entry_px * Decimal("0.87")).quantize(Decimal("0.01"))
                market.bars[(tk, day2)] = replace(bar, close=dip, low=min(bar.low, dip), adj_close=dip)

            # Drop one active strategy from runner.strategies so real Phase 2 emits unclassified_silence=True.
            runner.strategies = runner.strategies[:-1]
            res2 = runner.run_daily(day2.isoformat())
            assert all(r["execution_valid"] is True and r["staging_valid"] is False for r in res2.values())

            epoch = runner.generation_db.load_epoch(runner._epoch_id)
            assert epoch is not None and epoch.status == "invalid" and epoch.end_session == day2
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                exits = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE eligible_session = ? AND side = 'sell' AND status = 'pending'",
                        (market.sessions[3].isoformat(),),
                    ).fetchone()[0]
                )
                assert exits >= len(cohorts)
            finally:
                conn.close()

            rep = build_operational_report(
                tmp_path, "gen_001", day2.isoformat(), expected_cohorts=tuple(c.name for c in cohorts)
            )
            assert rep["outcome"] == "failed"

            next_ep = EpochManager(runner.generation_db).ensure_epoch(runner._metric_epoch_context, market.sessions[3])
            assert next_ep.epoch_id != epoch.epoch_id and next_ep.status == "open" and next_ep.boundary_reason == "prior_epoch_invalid"
    finally:
        runner.close()


def test_tx2_rollback_commits_protective_exits_fallback_and_keeps_session_retryable(tmp_path: Path) -> None:
    """ST-M2: TX 2 failure rolls back staging cleanly and runs protective-exit fallback before re-raising."""
    market, clock, _, _, runner, db_path = _setup_single_runner(tmp_path, sessions=4)
    try:
        with clock.patch():
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[0].isoformat()).values())
            clock.advance_to_session(market.sessions[1])
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[1].isoformat()).values())

            day2 = market.sessions[2]
            clock.advance_to_session(day2)
            assert any(book.ledger.open_positions() for book in runner.cohorts)

            # Force a real SQLite TX 2 failure via BEFORE INSERT trigger on staging_runs (zero method monkeypatch).
            with runner.generation_db.transaction(immediate=True) as conn:
                conn.execute(
                    "CREATE TEMP TRIGGER fail_tx2_staging_runs BEFORE INSERT ON staging_runs "
                    "BEGIN SELECT RAISE(ABORT, 'simulated_tx2_failure'); END"
                )
            with pytest.raises(sqlite3.IntegrityError, match="simulated_tx2_failure"):
                runner.run_daily(day2.isoformat())

            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                assert int(conn.execute("SELECT COUNT(*) FROM staging_runs WHERE session = ?", (day2.isoformat(),)).fetchone()[0]) == 0
                open_lots = int(conn.execute("SELECT COUNT(*) FROM lots WHERE open_qty > 0").fetchone()[0])
                stops = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE status = 'pending' AND (stop_price IS NOT NULL OR side IN ('sell', 'cover'))"
                    ).fetchone()[0]
                )
                assert open_lots > 0 and stops >= open_lots
            finally:
                conn.close()
    finally:
        runner.close()


def test_st_m3_phase2_signal_validation_guards_unknown_strategy_and_records_type_error(tmp_path: Path) -> None:
    """ST-M3: unknown/disabled strategy defect aborts fail-closed; active TypeError records exception_type='TypeError'."""
    from tradingagents.strategies.orchestration.daily_pipeline import _StagingOutageAbort

    d1 = tmp_path / "type_err"
    d1.mkdir()
    market, clock, _, _, runner, _ = _setup_single_runner(d1, sessions=2)
    day_str = market.sessions[0].isoformat()

    class _TypeErrStrategy:
        name = "earnings_call"
        data_sources = ["finnhub"]
        def get_default_params(self, *, horizon: str) -> dict[str, Any]:
            return {}
        def screen(self, data: dict[str, Any], trading_date: str, params: dict[str, Any]):
            from tradingagents.strategies.modules.admission import admit_candidates
            class _Pop(list):
                admission_manifest = admit_candidates("earnings_call", [], budget=None).admission_manifest
            return _Pop([Candidate(ticker="AAPL", date=day_str, direction="long", score=0.9, metadata={"year": object(), "quarter": 2, "observed_at": f"{day_str}T15:00:00+00:00"})])  # type: ignore[dict-item]

    runner.strategies = [_TypeErrStrategy()]
    runner._active_strategy_names = frozenset({"earnings_call"})
    try:
        with clock.patch():
            res = runner.run_daily(day_str)
            assert all(res[b.config.name]["staging_valid"] is True for b in runner.cohorts)
            health = runner.generation_db.read_strategy_health(runner._epoch_id, session=market.sessions[0])
            assert health and all(h.status == "strategy_defect" and h.evidence.get("exception_type") == "TypeError" for h in health)
    finally:
        runner.close()

    # Disabled strategy emitting invalid signal raises _StagingOutageAbort (not swallowed into strategy_health).
    d2 = tmp_path / "unknown_strat"
    d2.mkdir()
    market2, clock2, _, _, runner2, _ = _setup_single_runner(d2, sessions=2)
    day_str2 = market2.sessions[0].isoformat()

    class _DisabledLeakStrategy:
        name = "earnings_call"
        data_sources = ["finnhub"]
        def get_default_params(self, *, horizon: str) -> dict[str, Any]:
            return {}
        def screen(self, data: dict[str, Any], trading_date: str, params: dict[str, Any]) -> list[Candidate]:
            runner2._disabled_strategies["earnings_call"] = "disabled_for_test"
            return [Candidate(ticker="AAPL", date=day_str2, direction="long", score=0.9, metadata={})]

    runner2.strategies = [_DisabledLeakStrategy()]
    runner2._active_strategy_names = frozenset({"earnings_call"})
    try:
        with clock2.patch():
            runner2._epoch_id = "ep-rogue"
            with pytest.raises(_StagingOutageAbort, match="candidate identity is incomplete"):
                runner2._run_phase2_screening(day_str2, market2.sessions[0], "ep-rogue", clock2.now(), {})
    finally:
        runner2.close()


def test_st_b4_tx1_ticker_quarantine_abort_invalidates_cancels_due_and_fails_report(tmp_path: Path) -> None:
    """ST-B4: real TX 1 ticker_quarantines abort invalidates session, cancels due intents, and fails report."""
    from tradingagents.strategies.orchestration.operational_report import build_operational_report

    market, clock, _, _, runner, db_path = _setup_single_runner(tmp_path, sessions=3)
    cohorts = [b.config for b in runner.cohorts]
    try:
        with clock.patch():
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[0].isoformat()).values())
            day1 = market.sessions[1]
            clock.advance_to_session(day1)

            # Inject a real persisted ticker_quarantines row on second cohort for a due ticker -> TX 1 aborts naturally!
            target_book = runner.cohorts[1]
            due_intents = target_book.ledger.pending_intents(day1)
            assert due_intents, "Expected at least one due intent for Day 1"
            due_tk = str(
                target_book.ledger.connection.execute(
                    "SELECT s.ticker FROM intent_signals isig JOIN signals s ON s.signal_id = isig.signal_id "
                    "WHERE isig.intent_id = ? LIMIT 1",
                    (due_intents[0].intent_id,),
                ).fetchone()[0]
            )
            with runner.generation_db.transaction(immediate=True) as conn:
                conn.execute(
                    "INSERT INTO ticker_quarantines (quarantine_id, cohort_id, ticker, reason, quarantined_at) "
                    "VALUES ('q-stb4', ?, ?, 'non-recoverable P0 quarantine', ?)",
                    (target_book.config.name, due_tk, clock.now().isoformat()),
                )

            res1 = runner.run_daily(day1.isoformat())
            assert all(r["execution_valid"] is False and r["staging_valid"] is False for r in res1.values())

            epoch = runner.generation_db.load_epoch(runner._epoch_id)
            assert epoch is not None and epoch.status == "invalid"
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                assert int(conn.execute("SELECT COUNT(*) FROM order_intents WHERE eligible_session = ? AND status = 'pending'", (day1.isoformat(),)).fetchone()[0]) == 0
                assert int(conn.execute("SELECT COUNT(*) FROM session_runs WHERE session = ? AND valid = 0", (day1.isoformat(),)).fetchone()[0]) == len(cohorts)
            finally:
                conn.close()

            rep = build_operational_report(
                tmp_path, "gen_001", day1.isoformat(), expected_cohorts=tuple(c.name for c in cohorts)
            )
            assert rep["outcome"] == "failed"
    finally:
        runner.close()


def test_r3_m5_and_r3_m6_full_transient_outage_no_signals_and_future_dated_profile_fails_closed(tmp_path: Path) -> None:
    """R3-M5: full transient enrichment outage emits 0 signals (stays retryable D+1); R3-M6: future-dated profile on-time fails closed."""
    from datetime import timedelta
    import time
    from tradingagents.strategies.config import CohortConfig, GenerationConfig, USASpendingConfig
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.modules.govt_contracts import load_govt_contracts_crosswalk
    from tradingagents.strategies.orchestration import staging_core as _sc
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.trading_calendar import next_session, session_close

    session = date(2026, 8, 10)
    next_s = next_session(session)
    uei, meta = next(iter(load_govt_contracts_crosswalk()["verified_uei_issuers"].items()))
    tk = meta["ticker"]
    contracts = [
        {
            "award_id": "AWD-R3M56", "award_key": "k-r3m56", "amount": 60_000_000.0,
            "base_obligation_date": session.isoformat(), "observed_at": f"{session.isoformat()}T14:00:00Z",
            "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
            "recipient_name": meta["issuer_name"], "recipient_uei": uei, "recipient_identity_status": "native_award_verified",
        }
    ]

    # R3-M5: 100% transient enrichment outage -> strategy_health data_failure, ZERO signals emitted to non_actionable!
    pop = GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {}},
        session.isoformat(),
        {"scoring_mode": "cap_normalized", "analysis_budget": 3},
    )
    cont = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=pop,
        session=session,
        base_provider_errors={},
        admission_manifest=pop.admission_manifest,
        govt_profile_errors={tk: {"status": "unavailable", "reason_code": "timeout"}},
    )
    assert cont.actionable == () and cont.non_actionable == ()
    assert cont.blocking_provider_errors == {"yfinance_profile": "unavailable"}
    assert "missing_market_cap" in cont.non_actionable_reasons
    assert cont.isolated_faults == ()

    # R3-M6: explicit future-dated profile fetched ON-TIME (obs_date == session) still fails closed as non_causal_market_cap!
    on_time_now = session_close(session) + timedelta(minutes=20)
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized", min_award_amount=10_000_000.0),
    )

    class _FutureDatedProfileEnr:
        name = "enrichment"
        def is_available(self) -> bool:
            return True
        def fetch_profiles(self, tickers):
            return {
                "profiles": {
                    t: {"market_cap": 500_000_000.0, "sector": "Industrials", "as_of_date": next_s.isoformat()}
                    for t in tickers
                }
            }

    reg = DataSourceRegistry()
    reg.register(_FutureDatedProfileEnr())
    runner = DailyRunner(
        [CohortConfig("horizon_3m_size_100k", str(tmp_path / "r3m6"), "3m", "100k", use_llm=False)],
        cfg,
        generation_id="gen_r3m6",
        generation_commit="b" * 40,
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(cfg, registry=reg),
        strategies=[GovtContractsStrategy()],
    )
    try:
        runner._epoch_id = "ep-r3m6"
        shared = {"usaspending": {"data": {"contracts": contracts}}}
        _, errs = runner._prefetch_govt_market_caps(
            session.isoformat(), session, on_time_now, shared, (), time.monotonic() + 60.0
        )
        assert errs == {tk: {"status": "non_causal", "reason_code": "non_causal_market_cap"}}
        iso: list[Any] = []
        sigs, _, health = runner._screen_for_horizon(
            shared, session.isoformat(), "3m", govt_profile_errors=errs, isolated_faults_out=iso
        )
        assert all(s["journal_only"] is True for s in sigs) and iso == []
        assert health[0].status == "data_failure"
        assert health[0].evidence["provider_errors"] == {"market_cap": "non_causal_market_cap"}
    finally:
        runner.close()
