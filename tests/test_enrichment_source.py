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
    assert calls == ["AAPL"]
    assert not hasattr(src, "_cache")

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
    assert not hasattr(src, "_cache")
    batch = src.fetch_profiles(["AAPL"])
    assert not batch["profiles"]
    assert batch["errors"]["AAPL"]["reason_code"] == "invalid_response"


def test_finnhub_deadline_budget_profile_normalization_and_empty_dict_not_found(monkeypatch):
    """DC-B4 (>=75s Finnhub budget), DC-M7 (non-USD & blank industry), DC-B3 (HTTP 200 {} -> not_found)."""
    import time
    from tradingagents.strategies.data_sources.request_policy import (
        current_provider_deadline,
        provider_budget,
    )

    monkeypatch.setenv("FINNHUB_API_KEY", "fh-test-key")
    seen_remaining: list[float] = []

    def _ok_request(method, url, **kwargs):
        dl = current_provider_deadline("finnhub")
        assert dl is not None
        seen_remaining.append(dl - time.monotonic())
        return httpx.Response(
            200,
            json={"ticker": "AAPL", "name": "Apple Inc.", "finnhubIndustry": "Technology", "marketCapitalization": 3000000, "currency": "USD"},
        )

    monkeypatch.setattr(http_client, "httpx_request", _ok_request)
    src = mod.EnrichmentSource(api_key="fh-test-key")
    # DC-B4: default >=75s, wide outer capped at 75s, tighter outer respected.
    assert src.fetch_profile("AAPL")["market_cap"] == pytest.approx(3.0e12)
    assert seen_remaining[-1] >= 70.0
    with provider_budget("finnhub", time.monotonic() + 180.0):
        src.fetch_profile("AAPL")
    assert 70.0 <= seen_remaining[-1] <= 76.0
    with provider_budget("enrichment", time.monotonic() + 12.0):
        src.fetch_profile("AAPL")
    assert seen_remaining[-1] <= 12.5

    # DC-M7: non-USD marketCap -> None (keeps sector); blank industry keeps USD marketCap (sector=Unknown).
    fx = mod._normalize_profile(
        "TSM", {"ticker": "TSM", "name": "TSMC", "finnhubIndustry": "Semiconductors", "marketCapitalization": 25000000, "currency": "TWD"},
    )
    assert fx["market_cap"] is None and fx["sector"] == "Semiconductors"
    blank = mod._normalize_profile(
        "KTOS", {"ticker": "KTOS", "name": "Kratos Defense", "finnhubIndustry": "", "marketCapitalization": 5000, "currency": "USD"},
    )
    assert blank["market_cap"] == pytest.approx(5.0e9) and blank["sector"] == "Unknown" and blank["industry"] == ""

    # DC-B3 (R2): HTTP 200 {} -> not_found in fetch_profiles; malformed JSON -> invalid_response.
    def _empty_or_bad(method, url, **kwargs):
        sym = (kwargs.get("params") or {}).get("symbol")
        if sym == "MISS":
            return httpx.Response(200, json={})
        return httpx.Response(200, content=b"{not-json")

    monkeypatch.setattr(http_client, "httpx_request", _empty_or_bad)
    batch = src.fetch_profiles(["MISS", "BADJ"])
    assert batch["profiles"] == {}
    assert batch["errors"]["MISS"]["status"] == "not_found" and batch["errors"]["MISS"]["reason_code"] == "not_found"
    assert batch["errors"]["BADJ"]["reason_code"] == "invalid_response" and "status" not in batch["errors"]["BADJ"]
