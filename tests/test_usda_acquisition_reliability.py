"""Offline regressions for USDA acquisition failure diagnostics and seasonal scope."""
from __future__ import annotations

import socket
from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.usda_source import USDASource, WHEAT_CLASS_STATES
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, WeatherAgStrategy
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService


def _ok(payload) -> bool:
    if not isinstance(payload, dict) or payload.get("error") not in (None, ""):
        return False
    cov = payload.get("_coverage")
    return "_coverage" not in payload or (isinstance(cov, dict) and cov.get("status") in ("ok", "success", "success_empty", "complete"))


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def denied(*a, **kw): pytest.fail("offline regression must not open network sockets")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _: None)


def _service(source: USDASource) -> DataAcquisitionService:
    reg = DataSourceRegistry(); reg.register(source)
    return DataAcquisitionService(config={}, registry=reg)


def test_usda_nov27_timeout_invalid_response_and_mixed_failures(monkeypatch):
    assert not hasattr(USDASource(api_key="test-key"), "_unavailable")
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-11-27")

    queried: list[tuple[str, str]] = []
    def _timeout(method, url, **kw):
        queried.append((kw["params"]["commodity_desc"], kw["params"]["year"]))
        raise httpx.ReadTimeout("quickstats stalled")
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=_timeout):
        usda = _service(USDASource(api_key="test-key")).fetch_all_data("2026-10-01", "2026-11-27", needed_sources={"usda"})["usda"]
    assert queried == [("WHEAT", "2027")] * 3 and usda["coverage"]["complete"] is False
    assert usda["_coverage"] == {"status": "unavailable", "reason_code": "timeout", "http_status": None, "attempts": 3}
    assert usda["coverage"]["crops"]["CORN"]["off_season_skipped"] is True and usda["coverage"]["crops"]["SOYBEANS"]["off_season_skipped"] is True
    assert usda["coverage"]["crops"]["WHEAT"]["complete"] is False and usda["crop_progress"]["CORN"] == [] and usda["crop_progress"]["SOYBEANS"] == []
    assert usda["error"].startswith("WHEAT:") and "CORN" not in usda["error"] and "SOYBEANS" not in usda["error"]

    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: httpx.Response(200, json={"unexpected": "schema"})):
        inv = _service(USDASource(api_key="test-key")).fetch_all_data("2026-10-01", "2026-11-27", needed_sources={"usda"})["usda"]
    assert inv["_coverage"]["reason_code"] == "invalid_response" and inv["_coverage"]["status"] == "unavailable"

    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-07-15")
    class _MixedUSDA:
        name, requires_api_key = "usda", True
        def is_available(self): return True
        def fetch_crop_progress(self, commodity, year, **kw):
            if commodity == "SOYBEANS":
                raise SourceFetchError("USDA crop response invalid", reason_code="invalid_response", attempts=1)
            raise SourceFetchError("Provider acquisition failed", reason_code="timeout", attempts=3)
    mixed = _service(_MixedUSDA()).fetch_usda_data("2026-07-15")  # type: ignore[arg-type]
    assert mixed["_coverage"]["reason_code"] == "invalid_response" and mixed["_coverage"]["status"] == "unavailable" and mixed["_coverage"]["attempts"] == 3


def test_usda_active_winter_wheat_and_off_season_skip_and_guards(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2025-11-28")
    queried: list[str] = []
    def _wheat(method, url, **kw):
        queried.append(kw["params"]["commodity_desc"])
        assert kw["params"]["commodity_desc"] == "WHEAT" and kw["params"]["year"] == "2026"
        rows = [
            {"commodity_desc": "WHEAT", "year": "2026", "class_desc": "WINTER", "state_alpha": s, "week_ending": w, "unit_desc": u, "Value": v}
            for s in WHEAT_CLASS_STATES["WINTER"] for w, g in (("2025-11-16", "52"), ("2025-11-23", "48"))
            for u, v in (("PCT GOOD", g), ("PCT EXCELLENT", "10"))
        ]
        return httpx.Response(200, json={"data": rows})
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=_wheat):
        w_res = _service(USDASource(api_key="test-key")).fetch_all_data("2025-10-01", "2025-11-28", needed_sources={"usda"})["usda"]
    assert queried == ["WHEAT"] and "error" not in w_res and _ok(w_res) and w_res["coverage"]["complete"] is True
    assert len(w_res["crop_progress"]["WHEAT"]) == len(WHEAT_CLASS_STATES["WINTER"]) * 2 and w_res["crop_progress"]["CORN"] == []

    # Dec 1 all off-season skips network cleanly and WeatherAgStrategy sees usda_ok=True.
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2025-12-01")
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=AssertionError("off-season must not call QuickStats")):
        off = _service(USDASource(api_key="test-key")).fetch_all_data("2025-10-01", "2025-12-01", needed_sources={"usda"})["usda"]
    assert "error" not in off and off["off_season_skipped"] is True and off["_coverage"] == {"status": "ok", "reason": "outside_declared_comparison_season"} and _ok(off)
    assert off["crop_progress"] == {"CORN": [], "SOYBEANS": [], "WHEAT": []} and all(off["coverage"]["crops"][c]["off_season_skipped"] for c in ("CORN", "SOYBEANS", "WHEAT"))
    dates = pd.bdate_range("2025-10-01", periods=45)
    prices = {t: pd.DataFrame({"Close": [100 + i * 0.5 for i in range(45)]}, index=dates) for t in AG_TICKERS_FULL.values()}
    cands = WeatherAgStrategy().screen(
        {"yfinance": {"prices": prices}, "noaa": {"off_season_skipped": True, "_coverage": {"status": "ok", "reason": "outside_growing_season"}}, "drought_monitor": {"composite_score": 1.5, "states": {"IA": {"D2": 25}}}, "usda": off},
        "2025-12-01", WeatherAgStrategy().get_default_params("30d"),
    )
    assert cands and all(c.journal_only is False for c in cands)

    # Off-season still enforces historical vintage and API key.
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-12-02")
    hist = _service(USDASource(api_key="test-key")).fetch_usda_data("2026-12-01")
    assert "error" in hist and hist["coverage"]["complete"] is False and hist["_coverage"]["reason_code"] == "provider_error"
    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-12-01")
    with patch.dict("os.environ", {"USDA_NASS_API_KEY": ""}, clear=False):
        no_key = _service(USDASource(api_key="")).fetch_usda_data("2026-12-01")
    assert "error" in no_key and no_key["coverage"]["complete"] is False and no_key["_coverage"]["reason_code"] == "provider_error"
