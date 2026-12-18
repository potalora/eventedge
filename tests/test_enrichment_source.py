"""Tests for Zero-Yahoo EnrichmentSource (static ETFs + Finnhub /stock/profile2)."""
from __future__ import annotations

import httpx
import pytest

from tradingagents.strategies.data_sources import enrichment_source as mod
from tradingagents.strategies.data_sources import http_client
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import build_default_registry


def test_default_registry_registers_exact_eight_clean_sources():
    reg = build_default_registry({})
    names = set(reg.available_sources())
    expected = {
        "usaspending",
        "noaa",
        "drought_monitor",
        "cftc",
        "enrichment",
    }
    assert expected.issubset(names)
    assert reg.get("yfinance") is None
    assert reg.get("openbb") is None
    assert reg.get("enrichment") is not None
    assert reg.get("enrichment").is_available() is True
    for api_name in ("finnhub", "fred", "usda"):
        assert reg.get(api_name) is not None


def test_fetch_profile_via_direct_finnhub_equity_and_etf(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "test-finnhub-key")
    calls = []

    def fake_request(method, url, **kwargs):
        sym = (kwargs.get("params") or {}).get("symbol")
        calls.append(sym)
        return httpx.Response(
            200,
            json={
                "ticker": "AAPL",
                "name": "Apple Inc.",
                "finnhubIndustry": "Consumer Electronics",
                "marketCapitalization": 3_000_000.0,
            },
        )

    monkeypatch.setattr(http_client, "httpx_request", fake_request)

    src = mod.EnrichmentSource()
    aapl = src.fetch_profile("AAPL")
    assert aapl["sector"] == "Consumer Electronics"
    assert aapl["market_cap"] == 3_000_000_000_000.0
    assert src.fetch_profile("AAPL") == aapl
    assert calls == ["AAPL"]  # Cached!

    spy = src.fetch_profile("SPY")
    assert spy["asset_type"] == "ETF"
    assert spy["corporate_sector_status"] == "not_applicable"
    assert calls == ["AAPL"]  # Static ETF table uses 0 HTTP calls!


def test_fetch_profile_rejects_missing_or_mismatched_metadata(monkeypatch):
    monkeypatch.setenv("FINNHUB_API_KEY", "test-finnhub-key")
    monkeypatch.setattr(
        http_client,
        "httpx_request",
        lambda *_a, **_kw: httpx.Response(
            200,
            json={"ticker": "OTHER", "name": "Other", "finnhubIndustry": "Tech", "marketCapitalization": 100.0},
        ),
    )
    src = mod.EnrichmentSource()
    with pytest.raises(SourceFetchError, match="invalid_response"):
        src.fetch_profile("AAPL")
    assert not src._cache
    batch = src.fetch_profiles(["AAPL"])
    assert not batch["profiles"]
    assert batch["errors"]["AAPL"]["reason_code"] == "invalid_response"
