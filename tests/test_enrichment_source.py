"""Tests for lean EnrichmentSource (yfinance profile)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tradingagents.strategies.data_sources import enrichment_source as mod
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import build_default_registry


def test_default_registry_registers_exact_nine_clean_sources():
    reg = build_default_registry({})
    names = set(reg.available_sources())
    expected = {
        "yfinance",
        "usaspending",
        "noaa",
        "drought_monitor",
        "cftc",
        "enrichment",
    }
    assert expected.issubset(names)
    assert reg.get("openbb") is None
    assert reg.get("enrichment") is not None
    assert reg.get("enrichment").is_available() is True
    for api_name in ("finnhub", "fred", "usda"):
        assert reg.get(api_name) is not None


def test_fetch_profile_via_direct_yfinance_equity_and_etf(monkeypatch, tmp_path):
    monkeypatch.setenv("EVENTEDGE_YFINANCE_CACHE_DIR", str(tmp_path))
    infos = {
        "AAPL": {
            "symbol": "AAPL",
            "shortName": "Apple Inc.",
            "quoteType": "EQUITY",
            "sector": "Technology",
            "industry": "Consumer Electronics",
            "marketCap": 3_000_000_000_000,
            "longBusinessSummary": "Designs consumer electronics.",
        },
        "SPY": {
            "symbol": "SPY",
            "shortName": "SPDR S&P 500 ETF Trust",
            "quoteType": "ETF",
            "totalAssets": 500_000_000_000,
        },
    }
    calls = []

    class FakeTicker:
        def __init__(self, symbol):
            calls.append(symbol)
            self._symbol = symbol

        def get_info(self):
            return infos[self._symbol]

    import yfinance as yf
    monkeypatch.setattr(yf, "Ticker", FakeTicker)

    src = mod.EnrichmentSource()
    aapl = src.fetch_profile("AAPL")
    assert aapl["sector"] == "Technology"
    assert aapl["market_cap"] == 3_000_000_000_000.0
    assert src.fetch_profile("AAPL") == aapl
    assert calls == ["AAPL"]  # Cached!

    spy = src.fetch_profile("SPY")
    assert spy["asset_type"] == "ETF"
    assert spy["corporate_sector_status"] == "not_applicable"


def test_fetch_profile_rejects_missing_or_mismatched_metadata(monkeypatch, tmp_path):
    monkeypatch.setenv("EVENTEDGE_YFINANCE_CACHE_DIR", str(tmp_path))
    import yfinance as yf
    monkeypatch.setattr(
        yf,
        "Ticker",
        lambda symbol: SimpleNamespace(get_info=lambda: {"symbol": "OTHER", "shortName": "Other", "sector": "Tech"}),
    )
    src = mod.EnrichmentSource()
    with pytest.raises(SourceFetchError, match="invalid_response"):
        src.fetch_profile("AAPL")
    assert not src._cache
    batch = src.fetch_profiles(["AAPL"])
    assert not batch["profiles"]
    assert batch["errors"]["AAPL"]["reason_code"] == "invalid_response"
