"""Tests for WeatherAgStrategy: seasonal universe, gates, LLM bundling, and dated regional crop decline."""
from __future__ import annotations

from unittest.mock import patch

import pandas as pd
import pytest

from tradingagents.strategies.learning.llm_analyzer import _DEFAULT_PROMPTS, AnalysisResult, LLMAnalyzer
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, AG_TICKERS_WINTER, WeatherAgStrategy


def _prices(slope: float = 0.5, periods: int = 60) -> dict[str, pd.DataFrame]:
    dates = pd.bdate_range("2025-03-01", periods=periods)
    return {tk: pd.DataFrame({"Close": [100.0 + i * slope for i in range(periods)]}, index=dates) for tk in AG_TICKERS_FULL.values()}


def _data(prices: dict, **extra) -> dict:
    return {"yfinance": {"prices": prices}, **extra}


def test_protocol_universe_winter_subset_and_gen004_defaults() -> None:
    s = WeatherAgStrategy()
    assert s.name == "weather_ag" and s.track == "paper_trade"
    assert {"yfinance", "noaa", "usda", "drought_monitor"} <= set(s.data_sources) and "openbb" not in s.data_sources
    d = s.get_default_params()
    assert 20 <= d["hold_days"] <= 30 and d["drought_min_score"] == 0.3 and d["heat_stress_threshold"] == 2 and d["precip_deficit_threshold"] == -10
    assert "season_start_month" not in d and s.screen({}, "2025-06-15", d) == []
    assert isinstance(s.check_exit("DBA", 100, 105, 5, d, {})[0], bool)

    full = set(AG_TICKERS_FULL.values())
    assert len(full) >= 16 and {"DBA", "ADM", "DE", "SOYB", "PEP", "KO", "GIS", "MDLZ", "MOS", "NTR"} <= full
    assert "corn" not in AG_TICKERS_WINTER and "soyb" not in AG_TICKERS_WINTER and {"weat", "dba", "pep", "ko"} <= set(AG_TICKERS_WINTER)

    # Winter screening excludes summer-only tickers cleanly.
    px = _prices()
    winter_res = s.screen(_data(px, drought_monitor={"composite_score": 2.0, "states": {}}), "2025-12-15", d)
    winter_tks = {AG_TICKERS_FULL[k] for k in AG_TICKERS_WINTER}
    assert winter_res and all(c.ticker in winter_tks and c.ticker not in {"CORN", "SOYB", "CTVA", "FMC", "DE"} for c in winter_res)


def test_gates_llm_metadata_bundling_and_graceful_degradation() -> None:
    s = WeatherAgStrategy()
    d = s.get_default_params()
    px, flat = _prices(), _prices(slope=0.0)

    # Nothing interesting / momentum alone / empty prices -> empty list.
    assert s.screen(_data(flat, noaa={"heat_stress_days": 0, "precip_deficit_pct": 0, "frost_events": 0}, drought_monitor={"composite_score": 0.1, "states": {}}, usda={"crop_progress": {"CORN": []}}), "2025-05-20", d) == []
    assert s.screen(_data(_prices(slope=1.0, periods=30)), "2025-07-10", d) == []
    assert s.screen(_data({}, drought_monitor={"composite_score": 2.0, "states": {}}), "2025-06-15", d) == []

    # Drought, NOAA heat/precip/frost, and USDA crop decline each trigger (capped <= 3).
    for dt, extra in (
        ("2025-06-15", {"drought_monitor": {"composite_score": 1.5, "states": {"IA": {"D2": 30}}}}),
        ("2025-07-15", {"noaa": {"heat_stress_days": 10, "precip_deficit_pct": 0, "frost_events": 0}}),
        ("2025-07-15", {"noaa": {"heat_stress_days": 0, "precip_deficit_pct": -35, "frost_events": 0}}),
        ("2025-04-20", {"noaa": {"heat_stress_days": 0, "precip_deficit_pct": 0, "frost_events": 2}}),
        ("2025-06-15", {"usda": {"crop_progress": {"CORN": [{"week_ending": "2025-06-08", "state": "IA", "good_pct": 50, "excellent_pct": 20}, {"week_ending": "2025-06-15", "state": "IA", "good_pct": 45, "excellent_pct": 17}]}}}),
    ):
        res = s.screen(_data(px, **extra), dt, d)
        assert 1 <= len(res) <= 3

    # LLM metadata bundling & analyzer prompt integration.
    bundled = s.screen(_data(px, drought_monitor={"composite_score": 1.5, "states": {"IA": {"D2": 30}}}, noaa={"heat_stress_days": 8, "precip_deficit_pct": -30, "frost_events": 0}), "2025-06-15", d)
    assert bundled and all(c.direction == "long" and c.score == 0.5 and c.metadata["needs_llm_analysis"] is True and c.metadata["analysis_type"] == "ag_weather" and isinstance(c.metadata["trailing_return"], float) for c in bundled)
    assert bundled[0].metadata["drought_score"] == 1.5 and bundled[0].metadata["noaa_data"]["heat_stress_days"] == 8

    assert "ag_weather" in _DEFAULT_PROMPTS
    az = LLMAnalyzer()
    with patch.object(az, "_call_llm", return_value=AnalysisResult(payload={"direction": "long", "score": 0.7, "reasoning": "Drought"})):
        out = az.analyze_ag_weather(ticker="DBA", commodity_name="DBA", ag_context={"drought_score": 1.5, "noaa_data": {}, "usda_data": {}}, trailing_return=0.03, hold_days=21)
    assert out.payload["direction"] == "long" and out.payload["score"] == 0.7


def test_dated_regional_crop_decline_edge_cases() -> None:
    dec = lambda rows: WeatherAgStrategy._check_crop_decline({"crop_progress": {"CORN": rows}})
    assert WeatherAgStrategy._check_crop_decline({}) == 0.0 and WeatherAgStrategy._check_crop_decline({"crop_progress": {}}) == 0.0
    assert dec([{"week_ending": "2025-06-08", "state": "IA", "good_pct": 50, "excellent_pct": 20}]) == 0.0
    assert dec([{"week_ending": "2025-06-08", "state": "IA", "good_pct": 50, "excellent_pct": 20}, {"week_ending": "2025-06-15", "state": "IA", "good_pct": 45, "excellent_pct": 17}]) == 8

    # Max across commodities & order-independent state matching.
    assert WeatherAgStrategy._check_crop_decline({"crop_progress": {
        "CORN": [{"week_ending": "2025-06-08", "state": "IA", "good_pct": 50, "excellent_pct": 20}, {"week_ending": "2025-06-15", "state": "IA", "good_pct": 48, "excellent_pct": 19}],
        "WHEAT": [{"week_ending": "2025-06-08", "state": "IA", "good_pct": 40, "excellent_pct": 15}, {"week_ending": "2025-06-15", "state": "IA", "good_pct": 35, "excellent_pct": 10}],
    }}) == 10
    rows = [
        {"week_ending": "2026-09-20", "state": "IA", "good_pct": 50, "excellent_pct": 10},
        {"week_ending": "2026-09-13", "state": "IL", "good_pct": 20, "excellent_pct": 10},
        {"week_ending": "2026-09-13", "state": "IA", "good_pct": 60, "excellent_pct": 10},
        {"week_ending": "2026-09-20", "state": "IL", "good_pct": 20, "excellent_pct": 10},
    ]
    assert dec(rows) == 10 and dec(list(reversed(rows))) == 10

    # Same-week different states, disjoint states, 2-week gap, distinct wheat classes, duplicates, undated/nonfinite, non-scalar identity -> 0.
    for bad_rows in (
        [{"week_ending": "2026-09-13", "state": "IA", "good_pct": 70, "excellent_pct": 10}, {"week_ending": "2026-09-13", "state": "IL", "good_pct": 30, "excellent_pct": 10}],
        [{"week_ending": "2026-09-13", "state": "IA", "good_pct": 70, "excellent_pct": 10}, {"week_ending": "2026-09-20", "state": "IL", "good_pct": 20, "excellent_pct": 10}],
        [{"week_ending": "2026-09-06", "state": "IA", "good_pct": 70, "excellent_pct": 10}, {"week_ending": "2026-09-20", "state": "IA", "good_pct": 20, "excellent_pct": 10}],
        [{"week_ending": "2026-09-13", "state": "IA", "crop_class": "WINTER", "good_pct": 80, "excellent_pct": 0}, {"week_ending": "2026-09-20", "state": "IA", "crop_class": "SPRING", "good_pct": 20, "excellent_pct": 0}],
        [{"week_ending": "2026-09-13", "state": "IA", "crop_class": "WINTER", "good_pct": 80, "excellent_pct": 0}, {"week_ending": "2026-09-13", "state": "IA", "crop_class": "WINTER", "good_pct": 70, "excellent_pct": 0}, {"week_ending": "2026-09-20", "state": "IA", "crop_class": "WINTER", "good_pct": 20, "excellent_pct": 0}],
        [{"state": "IA", "good_pct": 80, "excellent_pct": 0}, {"state": "IA", "good_pct": 20, "excellent_pct": 0}],
        [{"week_ending": "2026-09-13", "state": "IA", "good_pct": float("inf"), "excellent_pct": 0}, {"week_ending": "2026-09-20", "state": "IA", "good_pct": 20, "excellent_pct": 0}],
    ):
        assert dec(bad_rows) == 0
    for field in ("state", "crop_class"):
        for ident in ([], {}, 4, None, ""):
            assert dec([{"week_ending": "2026-09-13", "state": "IA", "crop_class": "ALL", "good_pct": 70, "excellent_pct": 10, field: ident}, {"week_ending": "2026-09-20", "state": "IA", "crop_class": "ALL", "good_pct": 20, "excellent_pct": 10, field: ident}]) == 0
