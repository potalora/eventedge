"""Tests for USDA NASS QuickStats data source (offline HTTP mocks only)."""
from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import DataSource
from tradingagents.strategies.data_sources.usda_source import USDASource
from tradingagents.strategies.modules.weather_ag import WeatherAgStrategy


def _resp(status: int = 200, payload=None):
    return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)


MOCK_NASS_RESPONSE = {
    "data": [
        {"commodity_desc": "CORN", "state_alpha": "IA", "week_ending": "2025-06-15", "unit_desc": u, "Value": v}
        for u, v in (("PCT EXCELLENT", "21"), ("PCT GOOD", "44"), ("PCT FAIR", "22"), ("PCT POOR", "9"), ("PCT VERY POOR", "4"))
    ]
}


@pytest.fixture(autouse=True)
def offline_request_policy(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.AG_STATES", "IA")


def test_usda_protocol_parsing_dispatch_and_errors(monkeypatch):
    src = USDASource(api_key="test-key-123")
    assert src.name == "usda" and src.requires_api_key is True and src.is_available() is True and isinstance(src, DataSource)
    assert "error" in src.fetch({"method": "nonexistent"}) and not hasattr(src, "_cache")

    with patch.dict("os.environ", {"USDA_NASS_API_KEY": ""}, clear=False):
        no_key = USDASource(api_key="")
        assert no_key.is_available() is False
        with pytest.raises(SourceFetchError):
            no_key.fetch_crop_progress("CORN", 2025)

    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, MOCK_NASS_RESPONSE)) as m:
        r1 = src.fetch_crop_progress("CORN", 2025)
        r2 = src.fetch_crop_progress("CORN", 2025)
        src.fetch_crop_progress("SOYBEANS", 2025)
        dispatched = src.fetch({"method": "crop_progress", "commodity": "CORN", "year": 2025})
    assert len(r1) == 1 and r1[0]["commodity"] == "CORN" and r1[0]["state"] == "IA" and r1[0]["week_ending"] == "2025-06-15"
    assert (r1[0]["excellent_pct"], r1[0]["good_pct"], r1[0]["fair_pct"], r1[0]["poor_pct"], r1[0]["very_poor_pct"]) == (21, 44, 22, 9, 4)
    assert m.call_args_list[0][1]["params"]["commodity_desc"] == "CORN" and m.call_args_list[0][1]["params"]["key"] == "test-key-123"
    strip = lambda rows: [{k: v for k, v in r.items() if k not in {"acquired_at", "available_at"}} for r in rows]
    assert strip(r1) == strip(r2) and m.call_count == 4 and len(dispatched["weeks"]) == 1

    for side_eff in (lambda *a, **kw: _resp(500), httpx.ReadTimeout("timeout")):
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=side_eff), pytest.raises(SourceFetchError):
            src.fetch_crop_progress("CORN", 2025)

    non_num = {"data": [{**MOCK_NASS_RESPONSE["data"][0], "Value": " (D)"}]}
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, non_num)):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_crop_progress("CORN", 2025)
        assert isinstance(exc.value.partial_data["crop_progress"]["CORN"], list)


def test_usda_incident_regressions_states_classes_and_decline_guards(monkeypatch):
    src = USDASource(api_key="test-key-123")
    payload = {"data": MOCK_NASS_RESPONSE["data"] + [dict(r, state_alpha="IL") for r in MOCK_NASS_RESPONSE["data"]]}
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, payload)) as m:
        src.fetch_crop_progress("CORN", 2025, "IA,IL")
    params = m.call_args.kwargs["params"]
    assert params["state_alpha"] == ["IA", "IL"] and "unit_desc" not in params and params["agg_level_desc"] == "STATE"

    with monkeypatch.context() as mp:
        mp.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-06-18")
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda m, u, **kw: _resp(200, {"data": [dict(r, state_alpha=kw["params"]["state_alpha"][0], week_ending="2026-06-15") for r in MOCK_NASS_RESPONSE["data"]]})) as g:
            src.fetch_crop_progress("CORN", 2026, "IA"); src.fetch_crop_progress("CORN", 2026, "IL")
        assert g.call_count == 2

    wheat = {"data": [
        dict(MOCK_NASS_RESPONSE["data"][0], class_desc="WINTER", Value="10"),
        dict(MOCK_NASS_RESPONSE["data"][0], class_desc="SPRING", Value="30"),
        dict(MOCK_NASS_RESPONSE["data"][1], class_desc="WINTER", Value="40"),
        dict(MOCK_NASS_RESPONSE["data"][1], class_desc="SPRING", Value="40"),
    ]}
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _resp(200, wheat)):
        assert {(r["crop_class"], r["excellent_pct"]) for r in src.fetch_crop_progress("WHEAT", 2025, "IA")} == {("WINTER", 10), ("SPRING", 30)}

    row = lambda w, u, v: dict(MOCK_NASS_RESPONSE["data"][0], week_ending=w, unit_desc=u, Value=v)
    for bad_good in (None, "(D)", "not-a-number", "-1", "101"):
        rows = [row("2026-09-13", "PCT GOOD", "60"), row("2026-09-13", "PCT EXCELLENT", "20"), row("2026-09-20", "PCT EXCELLENT", "20")]
        if bad_good is not None:
            rows.append(row("2026-09-20", "PCT GOOD", bad_good))
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, _r=rows, **kw: _resp(200, {"data": _r})), pytest.raises(SourceFetchError) as exc:
            src.fetch_crop_progress("CORN", 2026, "IA")
        obs = exc.value.partial_data["crop_progress"]["CORN"]
        assert len(obs) == 2 and obs[-1]["condition_valid"] is False and "good_pct" not in obs[-1]
        assert WeatherAgStrategy._check_crop_decline({"crop_progress": {"CORN": obs}}) == 0

    for v1, v2 in (("60", "10"), ("10", "60")):
        rows = [row("2026-09-13", "PCT GOOD", "60"), row("2026-09-13", "PCT EXCELLENT", "20"), row("2026-09-20", "PCT EXCELLENT", "20"), row("2026-09-20", "PCT GOOD", v1), row("2026-09-20", "PCT GOOD", v2)]
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, _r=rows, **kw: _resp(200, {"data": _r})), pytest.raises(SourceFetchError) as exc:
            src.fetch_crop_progress("CORN", 2026, "IA")
        obs = exc.value.partial_data["crop_progress"]["CORN"]
        assert len(obs) == 2 and obs[-1]["condition_valid"] is False and "good_pct" not in obs[-1]
        assert WeatherAgStrategy._check_crop_decline({"crop_progress": {"CORN": obs}}) == 0

    for inv in ("missing", "conflict", "invalid_only"):
        obs_in = [("2026-09-06", "PCT GOOD", "80"), ("2026-09-06", "PCT EXCELLENT", "10"), ("2026-09-13", "PCT GOOD", "60"), ("2026-09-13", "PCT EXCELLENT", "10")]
        obs_in.append(("2026-09-20", "PCT GOOD", "(D)") if inv == "invalid_only" else ("2026-09-20", "PCT EXCELLENT", "10"))
        if inv == "conflict":
            obs_in.extend([("2026-09-20", "PCT GOOD", "20"), ("2026-09-20", "PCT GOOD", "30")])
        with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, _o=obs_in, **kw: _resp(200, {"data": [row(*x) for x in _o]})), pytest.raises(SourceFetchError) as exc:
            src.fetch_crop_progress("CORN", 2026, "IA")
        rows = exc.value.partial_data["crop_progress"]["CORN"]
        assert WeatherAgStrategy._check_crop_decline({"crop_progress": {"CORN": rows}}) == 0
        assert rows[-1]["week_ending"] == "2026-09-20" and rows[-1]["condition_valid"] is False and "good_pct" not in rows[-1] and "excellent_pct" not in rows[-1]


def test_r3_m2_usda_mid_body_read_error_retries_and_recovers(monkeypatch):
    """R3-M2: mid-body httpx.ReadError inside provider_request response_validator retries and recovers."""
    import json
    from tradingagents.strategies.data_sources import http_client

    class _BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"data":['
            raise httpx.ReadError("reset mid-body")

    calls = 0
    ok_bytes = json.dumps(MOCK_NASS_RESPONSE).encode("utf-8")

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=_BrokenStream(), request=req)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_bytes, request=req)

    src = USDASource(api_key="test-key-123")
    with httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=False) as client:
        monkeypatch.setattr(http_client, "get_http_client", lambda: client)
        rows = src.fetch_crop_progress("CORN", 2025, "IA")
    assert len(rows) == 1 and rows[0]["good_pct"] == 44 and calls == 2
