"""Completed DAILY replay uses horizon-unique policy_id signal scoping."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from test_portfolio_policy_ledger import _signal
from test_session_executor import FRIDAY, MONDAY, _policy_enabled_staging_fixture
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, SIZE_PROFILES
from tradingagents.strategies.orchestration.metric_epoch_context import build_epoch_context
from tradingagents.strategies.orchestration.daily_pipeline import (
    CohortBook,
    DailyRunner,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)


def _completed_runner(tmp_path):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["annualized_volatility_evidence"] = {"AAPL": 0.31}
    rejected = deepcopy(call["shared_signals"][0])
    rejected["direction"] = "neutral"
    rejected["metadata"]["event_key"] = "local-rejected"
    call["shared_signals"].append(rejected)
    original = engine.screen_and_stage(**call)

    profile = SIZE_PROFILES["5k"]
    typed_cfg = DEFAULT_GENERATION_CONFIG.for_size_profile(profile).with_policy_id(
        "foundation-30d"
    )
    gen_db = ledger.db
    book = CohortBook(
        config=CohortConfig(
            name=ledger.cohort_id,
            state_dir=str(ledger.path.parent),
            horizon="30d",
            size_profile="5k",
            use_llm=False,
        ),
        size_profile=profile,
        cohort_config=typed_cfg,
        ledger=ledger,
        executor=SessionExecutor(ledger, typed_cfg, size_profile=profile, generation_db=gen_db),
        policy_id="foundation-30d",
        marked_account=call["marked_account"],
    )
    runner = object.__new__(DailyRunner)
    runner.config = DEFAULT_GENERATION_CONFIG
    runner.cohorts = [book]
    runner.generation_db = gen_db
    runner._epoch_id = "epoch"
    runner._active_strategy_names = frozenset({"earnings_call"})
    runner._disabled_strategies = {}
    runner._price_source = None
    runner._metric_epoch_context = build_epoch_context(
        generation_id="gen_test", generation_commit="commit", config=DEFAULT_GENERATION_CONFIG, use_llm=False
    )
    return ledger, runner, original


def test_daily_completed_policy_replay_excludes_foreign_horizon_signals(tmp_path):
    ledger, runner, original = _completed_runner(tmp_path)
    foreign = PortfolioLedger(ledger.db, "horizon_1y_size_5k", Decimal("5000"))
    try:
        committee = ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")
        assert ledger.session_completed(FRIDAY)
        intents = ledger.pending_intents(MONDAY)
        foreign.record_signal(
            replace(_signal("foreign-1y"), epoch_id="epoch", policy_id="foundation-1y")
        )
        replayed = runner._project_complete_replay(
            FRIDAY, "epoch", {"cohort": runner.cohorts[0].marked_account}
        )
        assert replayed["cohort"]["signals"] == sorted(
            original["signals"], key=lambda row: row["signal_id"]
        )
        assert len(replayed["cohort"]["signals"]) == 2
        assert replayed["cohort"]["replayed"] is True
        assert ledger.committee_decision(FRIDAY, "epoch", "foundation-30d") == committee
        assert ledger.session_completed(FRIDAY)
        assert ledger.pending_intents(MONDAY) == intents
    finally:
        foreign.close()
        ledger.close()


def test_daily_partition_replay_propagates_session_conflict_without_swallowing(
    tmp_path, monkeypatch
):
    ledger, runner, _ = _completed_runner(tmp_path)
    try:
        monkeypatch.setattr(
            ledger,
            "staging_completed",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                LedgerConflictError("corrupt staging state")
            ),
        )
        with pytest.raises(LedgerConflictError, match="corrupt staging state"):
            runner.run_daily(FRIDAY.isoformat())
    finally:
        ledger.close()
