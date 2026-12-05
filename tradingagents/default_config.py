"""Clean default configuration backed by typed GenerationConfig."""

from __future__ import annotations

from tradingagents.strategies.config import GenerationConfig

DEFAULT_GENERATION_CONFIG: GenerationConfig = GenerationConfig()

__all__ = ["DEFAULT_GENERATION_CONFIG"]
