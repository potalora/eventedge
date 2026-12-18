"""Direct Corn Belt ASOS station GHCNd daily acquisition tests."""
from __future__ import annotations

from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import subprocess
import threading
import time

import pytest

from tradingagents.strategies.data_sources import noaa_yearly_source as module
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import provider_budget, provider_request


class StreamedCSVResponse:
    def __init__(self, body: bytes, *, status_code: int = 200, headers: dict[str, str] | None = None):
        self.body, self.status_code = body, status_code
        self.headers = {"Content-Length": str(len(body))} | (headers or {})
        self.closed, self.consumed = False, 0

    def iter_content(self, chunk_size: int):
        for offset in range(0, len(self.body), chunk_size):
            chunk = self.body[offset : offset + chunk_size]
            self.consumed += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


def _build_cornbelt_csv(start: str, end: str, *, heat_days: int = 2, frost_days: int = 0) -> bytes:
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    lines = ['"STATION","DATE","PRCP","PRCP_ATTRIBUTES","TMAX","TMAX_ATTRIBUTES","TMIN","TMIN_ATTRIBUTES"']
    for station in sorted(module.CORN_BELT_STATIONS):
        for offset in range((d1 - d0).days + 1):
            day = (d0 + timedelta(days=offset)).isoformat()
            tmax = 356 if offset < heat_days else 250
            tmin = -10 if offset < frost_days else 150
            lines.append(f'"{station}","{day}","25",",,1,2400","{tmax}",",,1","{tmin}",",,1"')
    return ("\n".join(lines) + "\n").encode("utf-8")


def test_noaa_station_contract_vintages_off_season_metrics_and_caching(monkeypatch, tmp_path):
    assert find_spec("tradingagents.strategies.data_sources.noaa_yearly_source") is not None
    monkeypatch.delenv("NOAA_CDO_TOKEN", raising=False)
    src = module.NOAAYearlySource()
    assert src.name == "noaa" and src.requires_api_key is False and src.is_available() is True
    assert 20 <= len(module.CORN_BELT_STATIONS) <= 25 and set(module.AG_STATES) == set(module.CORN_BELT_STATIONS.values())

    # Invalid/historical vintage and expired budget fail closed before network.
    monkeypatch.setattr(module, "current_vintage_date", lambda: "2026-07-19")
    for ref, lb, vin in (("2026-07-18", 30, "2026-07-18"), ("bad", 30, "2026-07-19"), ("2026-07-20", 30, "2026-07-19"), ("2026-07-19", 0, None), ("2026-07-19", True, None), ("2026-07-19", 61, None)):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_ag_weather_summary(ref, lb, vintage_as_of=vin)
        assert exc.value.partial_data["coverage"]["complete"] is False and exc.value.partial_data["heat_stress_days"] is None
    with provider_budget("noaa", 10, clock=lambda: 11, limits=()), pytest.raises(SourceFetchError) as exc_b:
        src.fetch_ag_weather_summary("2026-07-19")
    assert exc_b.value.reason_code == "timeout" and exc_b.value.partial_data["avg_daily_prcp"] is None

    # Off-season skips cleanly with 0 network calls.
    with monkeypatch.context() as mp:
        mp.setattr(module, "_yearly_http_get", lambda *a, **kw: pytest.fail("No fetch outside Apr-Sep"))
        for off_day in ("2026-10-18", "2026-11-21", "2026-01-15", "2026-03-31"):
            mp.setattr(module, "current_vintage_date", lambda d=off_day: d)
            res = src.fetch_ag_weather_summary(off_day)
            assert res["off_season_skipped"] is True and res["in_growing_season"] is False and res["_coverage"] == {"status": "ok", "reason": "outside_growing_season"} and res["coverage"]["complete"] is True

    # Growing season computes exact metrics in KB and closes stream.
    csv_bytes = _build_cornbelt_csv("2026-06-12", "2026-07-18", heat_days=10)
    assert len(csv_bytes) < 100_000
    resps: list[StreamedCSVResponse] = []
    monkeypatch.setattr(module, "_yearly_http_get", lambda url, **kw: (assert_in := ("access/services/data/v1" in url), r := StreamedCSVResponse(csv_bytes), resps.append(r), r)[-1] if "access/services/data/v1" in url else pytest.fail(url))
    out = src.fetch_ag_weather_summary("2026-07-18", lookback_days=30)
    assert out["coverage"]["complete"] is True and out["states_reporting"] == 10 and out["in_growing_season"] is True
    assert out["observation_lag_days"] == 0 and out["heat_stress_days"] == 3 and out["frost_events"] == 0 and out["avg_tmax"] > 77.0
    assert out["avg_daily_prcp"] == pytest.approx(0.098, abs=0.002) and out["coverage"]["catalog_station_count"] == len(module.CORN_BELT_STATIONS)
    assert all(r.closed and r.consumed == len(csv_bytes) for r in resps)

    # Daily local file cache + next-day ETag 304 revalidation.
    calls: list[dict] = []
    def _etag_get(url, **kw):
        calls.append(kw.get("headers", {}))
        return StreamedCSVResponse(b"", status_code=304, headers={"ETag": '"etag-v1"'}) if kw.get("headers", {}).get("If-None-Match") == '"etag-v1"' else StreamedCSVResponse(csv_bytes, headers={"ETag": '"etag-v1"'})
    monkeypatch.setattr(module, "_yearly_http_get", _etag_get)
    monkeypatch.setattr(module, "current_vintage_date", lambda: "2026-07-18")
    cached = module.NOAAYearlySource(cache_dir=tmp_path)
    assert cached.fetch_ag_weather_summary("2026-07-18")["coverage"]["complete"] is True and len(calls) == 1
    assert cached.fetch_ag_weather_summary("2026-07-18")["coverage"]["files"][0]["cache_hit"] == "daily" and len(calls) == 1
    monkeypatch.setattr(module, "current_vintage_date", lambda: "2026-07-19")
    assert cached.fetch_ag_weather_summary("2026-07-18")["coverage"]["files"][0]["cache_hit"] == "etag_304" and len(calls) == 2 and calls[1].get("If-None-Match") == '"etag-v1"'


def test_noaa_real_http_503_diagnostics_and_timeout(monkeypatch):
    spawned = []
    orig_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: (spawned.append(1), orig_popen(cmd, **kw))[1])
    monkeypatch.setattr(module, "current_vintage_date", lambda: "2026-07-19")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path == "/slow":
                time.sleep(1.5)
                return
            self.send_response(503); self.send_header("Content-Length", "0"); self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    try:
        monkeypatch.setattr(module, "NCEI_ACCESS_URL", f"http://127.0.0.1:{srv.server_port}/v1")
        with provider_budget("noaa", time.monotonic() + 10, max_attempts=1, limits=()):
            res = module.NOAAYearlySource().fetch({"date": "2026-07-18"})
        assert res["_coverage"]["reason_code"] == "http_error" and res["_coverage"]["http_status"] == 503 and not spawned

        with provider_budget("noaa", time.monotonic() + 0.5, max_attempts=1, limits=()), pytest.raises(SourceFetchError) as exc:
            provider_request("noaa", "GET", f"http://127.0.0.1:{srv.server_port}/slow", transport=module._yearly_http_get, operation="station_daily_csv", stream=True, allow_redirects=False, headers={"Accept-Encoding": "identity"}, timeout=(0.2, 0.2))
        diag = exc.value.partial_data.get("_diagnostics", {})
        assert exc.value.reason_code == "timeout" and diag.get("error_class") and diag.get("error_message")
    finally:
        srv.shutdown(); srv.server_close(); t.join(timeout=2)


def test_r3_m2_noaa_mid_body_read_error_retries_and_recovers(monkeypatch):
    """R3-M2: mid-body httpx.ReadError inside provider_request response_validator closes stream, retries, and recovers."""
    import httpx

    csv_bytes = _build_cornbelt_csv("2026-06-12", "2026-07-18", heat_days=4)

    class _BrokenCSVResponse:
        def __init__(self) -> None:
            self.status_code = 200
            self.headers = {"Content-Length": str(len(csv_bytes))}
            self.closed = False

        def iter_content(self, chunk_size: int):
            yield csv_bytes[: min(32, chunk_size)]
            raise httpx.ReadError("reset mid-csv")

        def close(self) -> None:
            self.closed = True

    first_resp = _BrokenCSVResponse()
    good_resp = StreamedCSVResponse(csv_bytes)
    calls = 0

    def _flaky_get(_url: str, **_kw):
        nonlocal calls
        calls += 1
        return first_resp if calls == 1 else good_resp

    monkeypatch.setattr(module, "current_vintage_date", lambda: "2026-07-19")
    monkeypatch.setattr(module, "_yearly_http_get", _flaky_get)
    with provider_budget("noaa", time.monotonic() + 10, max_attempts=2, base_backoff=0.0, jitter=0.0, limits=()):
        out = module.NOAAYearlySource().fetch_ag_weather_summary("2026-07-18", lookback_days=30)
    assert out["coverage"]["complete"] is True and calls == 2 and first_resp.closed and good_resp.closed
