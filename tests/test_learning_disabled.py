"""Production learning is fail-closed and cannot touch state."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_cli_rejects_learning_flag(tmp_path) -> None:
    from tradingagents import cli

    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "--repo-root", str(tmp_path), "--learning"])

    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_engine_does_not_expose_legacy_learning_controls() -> None:
    from tradingagents.strategies.orchestration import daily_pipeline
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    import inspect

    assert not hasattr(daily_pipeline, "MultiStrategyEngine")
    assert "adaptive_confidence" not in inspect.signature(DailyRunner.__init__).parameters
    assert not hasattr(DailyRunner, "run_learning_loop")


def test_cohort_orchestrator_has_no_production_learning_path() -> None:
    from tradingagents.strategies.orchestration import daily_pipeline
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner

    assert not hasattr(daily_pipeline, "CohortOrchestrator")
    assert not hasattr(DailyRunner, "run_learning")


def test_metrics_package_has_no_learning_import() -> None:
    for path in Path("tradingagents/strategies/metrics").glob("*.py"):
        assert "strategies.learning" not in path.read_text()
