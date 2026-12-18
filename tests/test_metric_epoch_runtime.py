from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, GenerationConfig
from tradingagents.strategies.execution.contracts import (
    COST_MODEL_VERSION,
    EXECUTION_CLOCK_VERSION,
    POLICY_DOCUMENT_VERSION,
    PRICING_VERSION,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.metric_epoch_context import (
    build_epoch_context,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger


def _context(config: GenerationConfig | None = None, **changes: object):
    values: dict[str, object] = {
        "generation_id": "gen_004",
        "generation_commit": "abc123",
        "config": config or DEFAULT_GENERATION_CONFIG,
        "use_llm": True,
    }
    values.update(changes)
    return build_epoch_context(**values)  # type: ignore[arg-type]


def _executor(tmp_path: Path, name: str, config: GenerationConfig | None = None):
    state_dir = tmp_path / name
    ledger = PortfolioLedger(state_dir / "portfolio.db", name, Decimal("5000"))
    return SessionExecutor(ledger, config or DEFAULT_GENERATION_CONFIG), ledger


@pytest.mark.parametrize(
    "field",
    (
        "thesis_model",
        "thesis_effort",
        "portfolio_committee_model",
        "portfolio_committee_effort",
        "bounded_model",
        "bounded_effort",
    ),
)
def test_model_and_effort_fields_rotate_behavior_hash(field: str) -> None:
    if field.endswith("_effort"):
        low = replace(DEFAULT_GENERATION_CONFIG, **{field: "low"})
        high = replace(DEFAULT_GENERATION_CONFIG, **{field: "high"})
    else:
        low = replace(DEFAULT_GENERATION_CONFIG, **{field: "gemini-4-hydrogen"})
        high = replace(DEFAULT_GENERATION_CONFIG, **{field: "gemini-4-neon"})
    assert _context(low).behavior_hash != _context(high).behavior_hash


def test_contract_versions_are_centralized_exact_values() -> None:
    assert POLICY_DOCUMENT_VERSION == "execution-policy-v4"
    assert EXECUTION_CLOCK_VERSION == "causal-xnys-open-stops-v2"
    assert PRICING_VERSION == "raw-unadjusted-daily-ohlc-v1"
    assert COST_MODEL_VERSION == "equity-10bps-act365-v2"


def test_epoch_context_is_deterministic_and_excludes_state_paths(tmp_path) -> None:
    first_executor, first_ledger = _executor(tmp_path, "one")
    second_executor, second_ledger = _executor(tmp_path, "two")
    try:
        first = _context(first_executor.config)
        second = _context(second_executor.config)
        assert first == second
        serialized = json.dumps(first.__dict__, sort_keys=True)
        assert str(tmp_path) not in serialized
    finally:
        first_ledger.close()
        second_ledger.close()


@pytest.mark.parametrize(
    "change",
    (
        "generation_commit",
        "use_llm",
        "enabled_strategies",
        "risk_gate",
        "cost_parameter",
        "portfolio_policy",
        "risk_discipline",
        "pricing_version",
        "cost_model_version",
        "execution_clock_version",
    ),
)
def test_every_semantic_change_rotates_epoch_context(change: str) -> None:
    baseline = _context()
    if change == "generation_commit":
        changed = _context(generation_commit="def456")
    elif change == "use_llm":
        changed = _context(use_llm=False)
    elif change == "enabled_strategies":
        changed = _context(
            replace(
                DEFAULT_GENERATION_CONFIG,
                enabled_strategies=("earnings_call", "supply_chain"),
            )
        )
    elif change == "risk_gate":
        changed = _context(
            replace(
                DEFAULT_GENERATION_CONFIG,
                risk_gate=replace(DEFAULT_GENERATION_CONFIG.risk_gate, max_positions=6),
            )
        )
    elif change == "cost_parameter":
        changed = _context(
            replace(
                DEFAULT_GENERATION_CONFIG,
                paper_ledger=replace(
                    DEFAULT_GENERATION_CONFIG.paper_ledger, commission_per_fill="0.006"
                ),
            )
        )
    elif change == "portfolio_policy":
        changed = _context(
            replace(
                DEFAULT_GENERATION_CONFIG,
                portfolio_policy=replace(
                    DEFAULT_GENERATION_CONFIG.portfolio_policy,
                    annualized_volatility_floor=0.20,
                ),
            )
        )
    elif change == "risk_discipline":
        changed = _context(
            replace(
                DEFAULT_GENERATION_CONFIG,
                risk_discipline=replace(
                    DEFAULT_GENERATION_CONFIG.risk_discipline, reentry_cooldown_days=14
                ),
            )
        )
    else:
        changed = _context(**{change: f"{change}-override"})
    assert changed != baseline


@pytest.mark.parametrize("field", ("generation_id", "generation_commit"))
@pytest.mark.parametrize("value", ("", "   ", None, 7))
def test_generation_identity_must_be_nonempty_text(field: str, value: object) -> None:
    with pytest.raises(ValueError, match=field):
        _context(**{field: value})


def test_build_epoch_context_requires_typed_generation_config() -> None:
    with pytest.raises(TypeError, match="GenerationConfig"):
        build_epoch_context(
            generation_id="gen_004",
            generation_commit="abc123",
            config={"autoresearch": {}},  # type: ignore[arg-type]
        )


def test_session_executor_registers_and_reuses_metric_epoch(tmp_path) -> None:
    executor, ledger = _executor(tmp_path, "cohort")
    try:
        context = _context()
        first = executor.ensure_metric_epoch(context, date(2026, 8, 3))
        repeated = executor.ensure_metric_epoch(context, date(2026, 8, 4))
        assert first == repeated == executor.generation_db.current_epoch()
    finally:
        ledger.close()


def test_invalidated_session_replay_does_not_open_replacement_epoch(tmp_path) -> None:
    executor, ledger = _executor(tmp_path, "cohort")
    try:
        context = _context()
        opened = executor.ensure_metric_epoch(context, date(2026, 8, 3))
        invalid = executor.invalidate_metric_epoch(
            date(2026, 8, 4), "critical_market_data_gap"
        )
        repeated = executor.ensure_metric_epoch(context, date(2026, 8, 4))
        assert repeated == invalid
        assert executor.generation_db.current_epoch() == invalid
        assert executor.generation_db.load_epoch(opened.epoch_id) == invalid
        with pytest.raises(ValueError, match="invalidated session context conflict"):
            executor.ensure_metric_epoch(
                replace(context, config_hash="changed"), date(2026, 8, 4)
            )
    finally:
        ledger.close()


def test_metric_store_is_shared_for_executor_epoch_manager(tmp_path) -> None:
    path = tmp_path / "metrics_v2.sqlite3"
    store = GenerationDB(path)
    store.initialize()
    ledger = PortfolioLedger(tmp_path / "portfolio.db", "cohort", Decimal("5000"))
    try:
        executor = SessionExecutor(
            ledger,
            DEFAULT_GENERATION_CONFIG,
            generation_db=store,
        )
        epoch = executor.ensure_metric_epoch(_context(), date(2026, 8, 3))
        assert executor.generation_db is store
        assert store.current_epoch() == epoch
    finally:
        ledger.close()


def test_malformed_strategy_context_fails_before_any_state_creation(tmp_path) -> None:
    state = tmp_path / "state"
    cohorts = [CohortConfig("cohort", str(state / "cohort"), "30d", "5k", False)]
    duplicate = SimpleNamespace(name="earnings_call")
    with pytest.raises(ValueError, match="duplicate strategy"):
        DailyRunner(
            cohorts,
            DEFAULT_GENERATION_CONFIG,
            generation_id="gen_test",
            generation_commit="test-commit",
            state_dir=state,
            strategies=[duplicate, duplicate],
        )
    assert not state.exists()


def test_runner_requires_typed_generation_config_before_any_state_creation(tmp_path) -> None:
    state = tmp_path / "state"
    cohorts = [CohortConfig("cohort", str(state / "cohort"), "30d", "5k", False)]
    with pytest.raises(TypeError, match="GenerationConfig"):
        DailyRunner(
            cohorts,
            {"execution": {"mode": "paper"}},  # type: ignore[arg-type]
            generation_id="gen_test",
            generation_commit="test-commit",
            state_dir=state,
        )
    assert not state.exists()
