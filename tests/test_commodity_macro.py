"""Tests for CommodityMacroStrategy, CFTCSource, FRED commodity series, and regime alignment."""
from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pandas as pd

from tradingagents.strategies.config import HORIZON_PARAMS, SIZE_PROFILES
from tradingagents.strategies.data_sources.cftc_source import (
    COL_DATE,
    COL_MARKET,
    COL_MM_LONG,
    COL_MM_SHORT,
    COMMODITY_CODES,
    CFTCSource,
)
from tradingagents.strategies.data_sources.fred_source import SERIES_MAP
from tradingagents.strategies.modules.commodity_macro import (
    COMMODITY_ETFS,
    CommodityMacroStrategy,
    _latest_value,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee


def _cot(gold_pctl=0.5, crude_pctl=0.5, gold_dir="neutral", crude_dir="neutral") -> dict:
    base = {
        "gold": {"net_position": 100_000, "percentile": gold_pctl, "wow_change": 0, "direction_signal": gold_dir},
        "crude_oil": {"net_position": -50_000, "percentile": crude_pctl, "wow_change": 0, "direction_signal": crude_dir},
        "silver": {"net_position": 50_000, "percentile": 0.5, "wow_change": 0, "direction_signal": "neutral"},
        "nat_gas": {"net_position": 20_000, "percentile": 0.5, "wow_change": 0, "direction_signal": "neutral"},
        "copper": {"net_position": 30_000, "percentile": 0.5, "wow_change": 0, "direction_signal": "neutral"},
    }
    for k, v in base.items():
        v.update(report_id=f"CFTC:{k}:2026-03-27", window_end="2026-03-27")
    return base


def _fred(fed_funds=5.0, cpi_latest=3.0, cpi_3m=3.0, vix=20.0, yc=0.5) -> dict:
    return {
        "FEDFUNDS": {pd.Timestamp("2026-01-01"): fed_funds},
        "CPIAUCSL": {pd.Timestamp("2025-10-01"): cpi_3m, pd.Timestamp("2026-01-01"): cpi_latest},
        "VIXCLS": {pd.Timestamp("2026-01-01"): vix},
        "T10Y2Y": {pd.Timestamp("2026-01-01"): yc},
    }


def test_cftc_source_positioning_and_availability(monkeypatch) -> None:
    source = CFTCSource()
    with patch.dict("sys.modules", {"cot_reports": None}):
        assert source.is_available() is True

    dates = pd.date_range(end="2026-03-24", periods=52, freq="W-TUE")
    mock_df = pd.DataFrame([
        {COL_MARKET: COMMODITY_CODES["gold"], COL_DATE: dates[i].strftime("%Y-%m-%d"), COL_MM_LONG: 100_000 + i * 2000, COL_MM_SHORT: 50_000}
        for i in range(52)
    ])
    monkeypatch.setattr("tradingagents.strategies.data_sources.cftc_source.current_session_date", lambda: "2026-04-01")
    with patch.object(source, "_fetch_raw_report", return_value=mock_df):
        res = source.fetch({"method": "cot_positioning", "commodities": ["gold"], "lookback_weeks": 52, "as_of": "2026-04-01", "vintage_as_of": "2026-04-01"})
    assert res["gold"]["percentile"] > 0.8 and res["gold"]["direction_signal"] == "short" and res["gold"]["net_position"] > 0


def test_commodity_macro_gates_veto_short_only_horizons_and_exits() -> None:
    strat = CommodityMacroStrategy()
    assert strat.get_default_params("30d")["eligible_instruments"] == []
    assert set(strat.get_default_params("3m")["eligible_instruments"]) == COMMODITY_ETFS
    assert set(strat.get_default_params("1y")["eligible_instruments"]) == {"GLD", "SLV"}

    base = {"cftc": _cot(gold_pctl=0.90, gold_dir="short"), "fred": _fred(), "regulations": {}, "finnhub": {}}
    assert strat.screen(base, "2026-04-01", strat.get_default_params("30d")) == []
    cands = strat.screen(base, "2026-04-01", strat.get_default_params("3m"))
    assert cands and cands[0].ticker == "GLD" and cands[0].direction == "short" and cands[0].metadata["analysis_type"] == "commodity_macro"
    assert all(c.ticker in ("GLD", "SLV") for c in strat.screen(base, "2026-04-01", strat.get_default_params("1y")))

    # Neutral positioning -> no trigger; contradicting macro -> vetoed; catalyst >= base score.
    assert strat.screen({**base, "cftc": _cot()}, "2026-04-01", strat.get_default_params("3m")) == []
    vetoed = strat.screen({"cftc": _cot(gold_pctl=0.10, gold_dir="long"), "fred": _fred(fed_funds=5.5, cpi_latest=2.5, cpi_3m=3.0), "regulations": {}, "finnhub": {}}, "2026-04-01", strat.get_default_params("3m"))
    assert not any(c.ticker == "GLD" for c in vetoed)
    boosted = strat.screen({**base, "regulations": {"results": [{"title": "New gold mining regulation"}]}}, "2026-04-01", strat.get_default_params("3m"))
    if boosted:
        assert boosted[0].score >= cands[0].score

    # Short-only crude ETF enforcement (USO never emitted long).
    crude = strat.screen({"cftc": _cot(crude_pctl=0.10, crude_dir="long"), "fred": _fred(), "regulations": {}, "finnhub": {}}, "2026-04-01", strat.get_default_params("3m"))
    assert not any(c.ticker == "USO" and c.direction == "long" for c in crude)

    # Exits: hold_period and cot_normalized; request diagnostics ignored.
    p3m = strat.get_default_params("3m")
    assert strat.check_exit("GLD", 200.0, 210.0, p3m["hold_days"], p3m, {}) == (True, "hold_period")
    assert strat.check_exit("GLD", 200.0, 210.0, 5, p3m, {})[0] is False
    assert strat.check_exit("GLD", 200.0, 210.0, 10, p3m, {"cftc": {"gold": {"net_position": 80_000, "report_id": "g", "window_end": "2026-10-06", "percentile": 0.50, "wow_change": 0, "direction_signal": "neutral"}}}) == (True, "cot_normalized")
    assert strat.screen({"cftc": {"_request_diagnostics": [{"provider": "cftc", "attempts": 1}]}}, "2026-10-06", {"eligible_instruments": ["GLD"]}) == []


def test_fred_map_cohort_config_regime_alignment_and_series_latest_value() -> None:
    assert SERIES_MAP["wti_spot"] == "DCOILWTICO" and SERIES_MAP["gold_spot"] == "NASDAQQGLDI" and SERIES_MAP["copper_spot"] == "PCOPPUSDM"
    assert HORIZON_PARAMS["30d"].get("commodity_eligible") is False
    assert HORIZON_PARAMS["1y"].get("commodity_instruments_override") == ["GLD", "SLV"]
    for tier, cap in (("5k", 0.15), ("10k", 0.10)):
        prof = SIZE_PROFILES[tier]
        assert prof.commodity_eligible is True and prof.max_commodity_allocation_pct == cap
        assert prof.commodity_instruments == ("GLD", "SLV", "PDBC", "COPX", "XLE")

    committee = PortfolioCommittee()
    assert committee._assess_regime_alignment("long", {"overall_regime": "crisis"}, ticker="GLD") == "aligned"
    assert committee._assess_regime_alignment("long", {"overall_regime": "crisis"}, ticker="XLE") == "misaligned"
    assert committee._assess_regime_alignment("long", {"overall_regime": "stressed"}, ticker="SLV") == "aligned"
    assert committee._assess_regime_alignment("short", {"overall_regime": "crisis"}) == "aligned"

    assert _latest_value(pd.Series([1.0, 2.0, 3.5], index=pd.date_range("2026-01-01", periods=3))) == 3.5
    assert _latest_value(pd.Series(dtype=float)) is None
    assert _latest_value({"2026-01-01": 1.0, "2026-02-01": 2.0}) == 2.0
    assert _latest_value({}) is None and _latest_value(None) is None
    assert isinstance(CommodityMacroStrategy()._macro_vetoes("gold", "long", {
        "FEDFUNDS": pd.Series([5.25, 4.75], index=pd.date_range("2026-01-01", periods=2, freq="MS")),
        "DTWEXBGS": pd.Series([120.0, 122.5], index=pd.date_range("2026-01-01", periods=2, freq="MS")),
    }), bool)
