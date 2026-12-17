"""Tests for US Drought Monitor data source.

All API calls are mocked — no real requests.
"""
from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


def _resp(status: int = 200, payload=None):
    return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)


@pytest.fixture()
def source():
    from tradingagents.strategies.data_sources.drought_monitor_source import DroughtMonitorSource
    return DroughtMonitorSource()


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------

class TestProtocol:
    def test_name(self, source):
        assert source.name == "drought_monitor"

    def test_requires_api_key(self, source):
        assert source.requires_api_key is False

    def test_is_available(self, source):
        assert source.is_available() is True

    def test_unknown_method_returns_error(self, source):
        result = source.fetch({"method": "nonexistent"})
        assert "error" in result

    def test_datasource_protocol(self, source):
        from tradingagents.strategies.data_sources.registry import DataSource
        assert isinstance(source, DataSource)


# ---------------------------------------------------------------------------
# fetch_drought_severity
# ---------------------------------------------------------------------------

# Live USDM GetDroughtSeverityStatisticsByAreaPercent JSON uses camelCase keys & ISO mapDate.
MOCK_DROUGHT_RESPONSE = [
    {
        "mapDate": "2025-06-10T00:00:00",
        "statisticFormatID": 2,
        "stateAbbreviation": "IA",
        "none": 45.2,
        "d0": 20.1,
        "d1": 15.3,
        "d2": 10.5,
        "d3": 6.2,
        "d4": 2.7,
        "validStart": "2025-06-10T00:00:00",
        "validEnd": "2025-06-16T00:00:00",
    },
    {
        "mapDate": "2025-06-10T00:00:00",
        "statisticFormatID": 2,
        "stateAbbreviation": "IL",
        "none": 60.0,
        "d0": 18.0,
        "d1": 12.0,
        "d2": 7.0,
        "d3": 2.5,
        "d4": 0.5,
        "validStart": "2025-06-10T00:00:00",
        "validEnd": "2025-06-16T00:00:00",
    },
]

LEGACY_PASCAL_DROUGHT_RESPONSE = [
    {
        "MapDate": "20250610",
        "StatisticFormatID": 2,
        "StateAbbreviation": "IA",
        "None": 45.2,
        "D0": 20.1,
        "D1": 15.3,
        "D2": 10.5,
        "D3": 6.2,
        "D4": 2.7,
    },
]


class TestFetchDroughtSeverity:
    def test_parses_state_drought_data(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_DROUGHT_RESPONSE)):
            result = source.fetch_drought_severity(["IA", "IL"], "2025-06-03", "2025-06-10")

        assert "IA" in result
        assert result["IA"]["observation_date"] == "2025-06-10"
        assert result["IA"]["D0"] == 20.1
        assert result["IA"]["D2"] == 10.5
        assert result["IA"]["D4"] == 2.7
        assert "IL" in result

    def test_parses_legacy_pascal_case_drought_payload(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, LEGACY_PASCAL_DROUGHT_RESPONSE)):
            result = source.fetch_drought_severity(["IA"], "2025-06-03", "2025-06-10")

        assert result["IA"]["observation_date"] == "2025-06-10"
        assert result["IA"]["D0"] == 20.1
        assert result["IA"]["D4"] == 2.7

    def test_graceful_degradation_on_failure(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(500)):
            with pytest.raises(SourceFetchError):
                source.fetch_drought_severity(["IA"], "2025-06-03", "2025-06-10")

    def test_graceful_degradation_on_network_error(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=httpx.ReadTimeout("timeout")):
            with pytest.raises(SourceFetchError):
                source.fetch_drought_severity(["IA"], "2025-06-03", "2025-06-10")


# ---------------------------------------------------------------------------
# fetch_composite_score
# ---------------------------------------------------------------------------

class TestFetchCompositeScore:
    def test_computes_weighted_score(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_DROUGHT_RESPONSE)):
            score = source.fetch_composite_score(["IA", "IL"], "2025-06-10")

        # IA: (20.1*0 + 15.3*1 + 10.5*2 + 6.2*3 + 2.7*4) / 100 = 0.653
        # IL: (18.0*0 + 12.0*1 + 7.0*2 + 2.5*3 + 0.5*4) / 100 = 0.355
        # Average: (0.653 + 0.355) / 2 = 0.504
        assert 0.4 < score < 0.6

    def test_missing_requested_drought_is_unavailable(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, [])):
            with pytest.raises(SourceFetchError):
                source.fetch_composite_score(["IA"], "2025-06-10")

    def test_returns_zero_on_failure(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=httpx.ConnectError("fail")):
            with pytest.raises(SourceFetchError):
                source.fetch_composite_score(["IA"], "2025-06-10")


# ---------------------------------------------------------------------------
# fetch dispatch
# ---------------------------------------------------------------------------

class TestFetchDispatch:
    def test_dispatch_drought_severity(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_DROUGHT_RESPONSE)):
            result = source.fetch({
                "method": "drought_severity",
                "states": ["IA", "IL"],
                "start": "2025-06-03",
                "end": "2025-06-10",
            })

        assert "states" in result
        assert "IA" in result["states"]

    def test_dispatch_composite_score(self, source):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_DROUGHT_RESPONSE)):
            result = source.fetch({
                "method": "composite_score",
                "states": ["IA", "IL"],
                "date": "2025-06-10",
            })

        assert "composite_score" in result
        assert isinstance(result["composite_score"], float)


def test_severity_and_composite_score_share_normalized_cache_one_http_call(source):
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_DROUGHT_RESPONSE)) as mock_get:
        first = source.fetch_drought_severity(
            states=["IA", "IL"],
            start="2025-06-03",
            end="2025-06-10",
        )
        # Mutating returned payload must not corrupt cached data
        first["IA"]["D4"] = 99.9
        score = source.fetch_composite_score(["IA", "IL"], "2025-06-10")
        second = source.fetch_drought_severity(
            states=["IA", "IL"],
            start="2025-06-03",
            end="2025-06-10",
        )

    assert mock_get.call_count == 1
    assert 0.4 < score < 0.6
    assert second["IA"]["D4"] == 2.7


@pytest.fixture(autouse=True)
def offline_request_policy(monkeypatch):
    monkeypatch.setattr('tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS', {})
    monkeypatch.setattr('time.sleep', lambda _: None)
    monkeypatch.setattr('tradingagents.strategies.data_sources.drought_monitor_source.current_session_date', lambda: '2025-06-10')
