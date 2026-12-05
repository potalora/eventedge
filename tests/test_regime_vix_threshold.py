# tests/test_regime_vix_threshold.py
"""VIX-stressed cutoff is config-driven; default 25 reproduces gen_001."""
from dataclasses import replace

import pandas as pd

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import RiskDisciplineConfig
from tradingagents.strategies.orchestration.daily_pipeline import (
    _build_regime_model,
    _classify_regime,
)


def _config(stressed=None):
    if stressed is None:
        return DEFAULT_GENERATION_CONFIG
    return replace(
        DEFAULT_GENERATION_CONFIG,
        risk_discipline=RiskDisciplineConfig(regime_vix_stressed=stressed),
    )


class TestRegimeVixThreshold:
    def test_default_vix_21_is_normal(self):
        cfg = _config()  # default 25
        assert _classify_regime(21.5, 272.0, 0.0, cfg.risk_discipline.regime_vix_stressed) == "normal"

    def test_lowered_threshold_makes_vix_21_stressed(self):
        cfg = _config(stressed=20.0)
        assert _classify_regime(21.5, 272.0, 0.0, cfg.risk_discipline.regime_vix_stressed) == "stressed"

    def test_build_regime_model_reflects_threshold(self):
        cfg = _config(stressed=20.0)
        data = {"yfinance": {"vix": pd.DataFrame({"Close": [21.5]})},
                "fred": {"BAMLH0A0HYM2": pd.Series([2.72]), "T10Y2Y": pd.Series([0.0])}}
        regime = _build_regime_model(data, cfg)
        assert regime["overall_regime"] == "stressed"
        assert regime["vix_regime"] == "elevated"
        assert regime["thresholds"]["vix"]["elevated"] == 20.0
