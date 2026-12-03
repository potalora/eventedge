"""Production learning is fail-closed and cannot touch state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tradingagents.strategies.orchestration.learning_policy import LearningPolicy


def test_learning_policy_rejects_enabled_mode() -> None:
    with pytest.raises(ValueError, match="production learning is disabled"):
        LearningPolicy(mode="enabled")  # type: ignore[arg-type]


def test_cohort_config_defaults_to_disabled_learning_policy() -> None:
    from tradingagents.strategies.orchestration.cohort_orchestrator import CohortConfig

    config = CohortConfig("cohort", "state", "30d", "5k")

    assert config.learning_policy == LearningPolicy()


def test_cli_rejects_learning_flag(tmp_path) -> None:
    from tradingagents import cli

    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "--repo-root", str(tmp_path), "--learning"])

    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_engine_does_not_expose_legacy_learning_controls() -> None:
    from tradingagents.strategies.orchestration.multi_strategy_engine import (
        MultiStrategyEngine,
    )
    import inspect

    assert "adaptive_confidence" not in inspect.signature(MultiStrategyEngine.__init__).parameters
    assert not hasattr(MultiStrategyEngine, "run_learning_loop")


def test_subclassed_learning_policy_is_rejected_before_state_creation(tmp_path) -> None:
    from tradingagents.strategies.orchestration.cohort_orchestrator import (
        CohortConfig,
        CohortOrchestrator,
    )

    class BypassPolicy(LearningPolicy):
        pass

    config = CohortConfig(
        "cohort",
        str(tmp_path / "cohort"),
        "30d",
        "5k",
        use_llm=False,
        learning_policy=BypassPolicy(),
    )
    with pytest.raises(ValueError, match="exactly LearningPolicy"):
        CohortOrchestrator(
            [config],
            {
                "execution": {"mode": "paper"},
                "autoresearch": {"state_dir": str(tmp_path)},
            },
            generation_id="gen_test",
            generation_commit="commit",
        )

    assert list(tmp_path.iterdir()) == []


def test_cohort_orchestrator_has_no_production_learning_path() -> None:
    from tradingagents.strategies.orchestration.cohort_orchestrator import (
        CohortOrchestrator,
    )

    assert not hasattr(CohortOrchestrator, "run_learning")


def test_metrics_package_has_no_learning_import() -> None:
    for path in Path("tradingagents/strategies/metrics").glob("*.py"):
        assert "strategies.learning" not in path.read_text()
