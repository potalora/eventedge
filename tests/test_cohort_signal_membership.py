"""Horizon-unique policy_id membership & isolation proofs on unified generation.sqlite3."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from test_portfolio_policy_ledger import CAPTURED_AT, _signal
from test_session_executor import FRIDAY, MONDAY, _policy_enabled_staging_fixture
import test_session_executor as fixtures
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.execution import OrderIntent
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee


def test_runner_enforces_horizon_unique_policy_ids_across_all_16_cohorts(tmp_path) -> None:
    cohorts = build_default_cohorts(tmp_path, use_llm=False)
    configured = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id="shared-base"))
    with DailyRunner(cohorts, configured, generation_id="gen-policy-ids", generation_commit="c1", state_dir=tmp_path) as runner:
        by_horizon = {b.config.horizon: b.policy_id for b in runner.cohorts}
        assert by_horizon == {"30d": "shared-base:30d", "3m": "shared-base:3m", "6m": "shared-base:6m", "1y": "shared-base:1y"}
        assert all(b.cohort_config.paper_ledger.policy_id == b.policy_id for b in runner.cohorts)
    with DailyRunner(cohorts, DEFAULT_GENERATION_CONFIG, generation_id="gen-policy-default", generation_commit="c1", state_dir=tmp_path / "default") as default_runner:
        assert {b.policy_id for b in default_runner.cohorts} == {"foundation-30d", "foundation-3m", "foundation-6m", "foundation-1y"}


def test_later_horizon_cohort_isolates_signals_via_horizon_unique_policy_id(tmp_path) -> None:
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["annualized_volatility_evidence"] = {"AAPL": 0.31}
    with ledger, PortfolioLedger(tmp_path / "state" / "generation.sqlite3", "horizon_1y_size_5k", Decimal("5000")) as foreign:
        foreign.record_signal(replace(_signal("foreign-1y"), epoch_id="epoch", policy_id="foundation-1y"))
        rejected = deepcopy(call["shared_signals"][0])
        rejected["direction"] = "neutral"
        rejected["metadata"]["event_key"] = "event-rejected"
        call["shared_signals"].append(rejected)

        result = engine.screen_and_stage(**call)
        own_ids = ledger.cohort_signal_ids(epoch_id="epoch", policy_id="foundation-30d")
        assert own_ids == {r["signal_id"] for r in result["signals"]} and len(own_ids) == 2 and "foreign-1y" not in own_ids
        assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
        assert foreign.cohort_signal_ids(epoch_id="epoch", policy_id="foundation-1y") == {"foreign-1y"}


@pytest.mark.parametrize("overlap", [False, True])
def test_completed_policy_replay_ignores_later_horizon_inputs(tmp_path, monkeypatch, overlap) -> None:
    first, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["annualized_volatility_evidence"] = {"AAPL": 0.31}
    rejected = deepcopy(call["shared_signals"][0])
    rejected["direction"] = "neutral"
    rejected["metadata"]["event_key"] = "a-rejected"
    call["shared_signals"].append(rejected)
    second = None
    try:
        original = engine.screen_and_stage(**call)
        original_intents = first.pending_intents(MONDAY)
        assert original_intents and first.session_completed(FRIDAY)
        original_committee = first.committee_decision(FRIDAY, "epoch", "foundation-30d")

        with monkeypatch.context() as mp:
            mp.setattr(fixtures, "PortfolioLedger", lambda db, _c, cap: PortfolioLedger(db, "horizon_1y_size_5k", cap))
            second, later_engine, later_call = fixtures._policy_enabled_staging_fixture(tmp_path)
        later_engine.ar_config["horizon"] = "1y"
        later_call["annualized_volatility_evidence"] = {"AAPL": 0.31}
        foreign = deepcopy(later_call["shared_signals"][0])
        foreign["metadata"]["event_key"] = "b-only"
        later_call["shared_signals"] = ([later_call["shared_signals"][0]] if overlap else []) + [foreign]
        later = later_engine.screen_and_stage(**later_call)

        a_ids, b_ids = {r["signal_id"] for r in original["signals"]}, {r["signal_id"] for r in later["signals"]}
        assert b_ids and not (a_ids & b_ids)

        monkeypatch.setattr(PortfolioCommittee, "__init__", lambda *_a, **_kw: pytest.fail("completed staging replay ran committee"))
        replay = engine.screen_and_stage(**{**call, "data": {}, "shared_signals": [], "annualized_volatility_evidence": None})
        assert replay["replayed"] is True and replay["signals"] == sorted(original["signals"], key=lambda r: r["signal_id"])
        assert first.pending_intents(MONDAY) == original_intents and first.committee_decision(FRIDAY, "epoch", "foundation-30d") == original_committee
    finally:
        if second is not None:
            second.close()
        first.close()


def test_cohort_signal_ids_fallback_scopes_without_policy_id_via_intent_and_staging_tables(tmp_path) -> None:
    with GenerationDB.for_state_dir(tmp_path, shared_connection=True) as db, PortfolioLedger(db, "horizon_30d_size_5k", Decimal("5000")) as first, PortfolioLedger(db, "horizon_1y_size_5k", Decimal("5000")) as second:
        s1 = replace(_signal("sig-30d-staged", event_key="e1"), policy_id="foundation-30d")
        s2 = replace(_signal("sig-30d-untraded", event_key="e2"), policy_id="foundation-30d")
        s3 = replace(_signal("sig-1y", event_key="e3"), policy_id="foundation-1y")
        first.record_signal(s1)
        first.record_signal(s2)
        second.record_signal(s3)
        first.stage_intent(OrderIntent("intent-30d", (s1.signal_id,), "horizon_30d_size_5k", "buy", 5, CAPTURED_AT, MONDAY, "next_session_open", "pending", None, None), meta={"sector": "Technology"})
        first.complete_staging(FRIDAY, "epoch-1", "foundation-30d", CAPTURED_AT, lambda: None)
        second.record_committee_decision(FRIDAY, "epoch-1", "foundation-1y", {"status": {"status": "abstained"}, "recommendations": [], "policy_decisions": []})
        assert first.cohort_signal_ids(epoch_id="epoch-1") == {"sig-30d-staged", "sig-30d-untraded"}
        assert second.cohort_signal_ids(epoch_id="epoch-1") == {"sig-1y"}
