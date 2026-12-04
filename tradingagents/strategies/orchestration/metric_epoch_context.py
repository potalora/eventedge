"""Build the deterministic semantic identity for one generation's metric epoch."""

from __future__ import annotations

from tradingagents.strategies.config import GenerationConfig
from tradingagents.strategies.execution.contracts import (
    COST_MODEL_VERSION,
    EXECUTION_CLOCK_VERSION,
    PRICING_VERSION,
)
from tradingagents.strategies.execution.ids import stable_id
from tradingagents.strategies.metrics.epochs import EpochContext


def _required_text(label: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def build_epoch_context(
    *,
    generation_id: str,
    generation_commit: str,
    config: GenerationConfig,
    use_llm: bool = True,
    pricing_version: str | None = None,
    cost_model_version: str | None = None,
    execution_clock_version: str | None = None,
) -> EpochContext:
    """Return a deterministic ``EpochContext`` directly from typed ``GenerationConfig``."""
    gen_id = _required_text("generation_id", generation_id)
    gen_commit = _required_text("generation_commit", generation_commit)
    if not isinstance(config, GenerationConfig):
        raise TypeError("config must be a GenerationConfig")
    resolved_pricing = _required_text(
        "pricing_version",
        pricing_version or config.paper_ledger.pricing_version or PRICING_VERSION,
    )
    resolved_cost = _required_text(
        "cost_model_version",
        cost_model_version or config.paper_ledger.cost_model_version or COST_MODEL_VERSION,
    )
    resolved_clock = _required_text(
        "execution_clock_version",
        execution_clock_version
        or config.paper_ledger.execution_clock_version
        or EXECUTION_CLOCK_VERSION,
    )
    strategies = tuple(sorted(config.enabled_strategies))
    behavior_hash = stable_id(
        "metric_behavior",
        gen_commit,
        config.thesis_model,
        config.thesis_effort,
        config.portfolio_committee_model,
        config.portfolio_committee_effort,
        config.bounded_model,
        config.bounded_effort,
        strategies,
        bool(use_llm),
    )
    config_hash = stable_id(
        "metric_configuration",
        config.canonical_json(),
        strategies,
        resolved_pricing,
        resolved_cost,
        resolved_clock,
    )
    return EpochContext(
        generation_id=gen_id,
        generation_commit=gen_commit,
        behavior_hash=behavior_hash,
        config_hash=config_hash,
        execution_clock_version=resolved_clock,
        pricing_version=resolved_pricing,
        cost_model_version=resolved_cost,
    )
