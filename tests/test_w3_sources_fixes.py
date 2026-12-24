"""Consolidated regression tests for data sources, budgets, acquisition, and LLM transport."""

from __future__ import annotations

from datetime import date, timedelta
import json
import socket
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import numpy as np
import pandas as pd
import pytest

from test_noaa_yearly_source import StreamedCSVResponse, _build_cornbelt_csv
from test_shared_policy_volatility_evidence import SESSION, _history
from tradingagents.strategies.data_sources import (
    cftc_source, drought_monitor_source, finnhub_source, fred_source, http_client,
    llm_utils, noaa_yearly_source, request_policy, usaspending_source, usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.llm_utils import GeminiClient, GeminiTransportError, call_analysis_model
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.request_policy import current_provider_deadline, provider_budget, read_bounded_response
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.learning.llm_analyzer import _DEFAULT_PROMPTS
from tradingagents.strategies.modules.commodity_macro import _latest_value
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, WeatherAgStrategy
from tradingagents.strategies.orchestration import data_acquisition as da
from tradingagents.strategies.orchestration.daily_pipeline import _has_yfinance_price_outage
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService, YAHOO_RESEARCH_CORE_TICKERS, _tier2_failure_rank, evaluate_strategy_circuit_breaker,
)
from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded, model_budget


class _Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
    def __call__(self) -> float: return self.now
    def sleep(self, delay: float) -> None: self.now += delay


@pytest.fixture(autouse=True)
def _offline_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _denied(*_a, **_kw): pytest.fail("offline source regression must not open network sockets")
    for obj, attr in ((socket, "create_connection"), (socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex")):
        monkeypatch.setattr(obj, attr, _denied)


def _fred_row(obs_date: str, value: str, vintage: str) -> dict[str, str]:
    return {"date": obs_date, "value": value, "realtime_start": vintage, "realtime_end": vintage}


def _multiindex_prices(tickers: list[str], *, frame: pd.DataFrame | None = None) -> pd.DataFrame:
    base = _history(0.025) if frame is None else frame
    return pd.DataFrame({(col, tk): base[col].copy() for tk in tickers for col in base.columns}, index=base.index)


@pytest.mark.parametrize("provider_arg", ["usda", None])
def test_read_bounded_response_and_http_deadline_clamping(monkeypatch, provider_arg) -> None:
    now = [1000.0]
    monkeypatch.setattr(request_policy.time, "monotonic", lambda: now[0])
    def _trickle():
        yield b"a"; now[0] += 10.0; yield b"b"; now[0] += 10.0; yield b"c"
    with pytest.raises(SourceFetchError) as exc:
        read_bounded_response(SimpleNamespace(headers={}, iter_bytes=lambda chunk_size=None: _trickle()), provider=provider_arg, max_bytes=1024)
    assert exc.value.reason_code == "timeout"

    if provider_arg is None:
        monkeypatch.setattr(http_client.time, "monotonic", lambda: 100.0)
        captured: list[dict] = []
        def _h(req: httpx.Request) -> httpx.Response:
            captured.append(dict(req.extensions.get("timeout", {})))
            return httpx.Response(200, content=b"ok", request=req)
        with httpx.Client(transport=httpx.MockTransport(_h), follow_redirects=False) as client:
            status, _, body = http_client.stream_bounded_bytes("https://example.test/clamped", timeout=30.0, deadline=101.25, client=client)
        assert status == 200 and body == b"ok" and all(captured[0][k] == pytest.approx(1.25) for k in ("connect", "read", "write", "pool"))


@pytest.mark.parametrize("provider", ["usda", "drought_monitor"])
def test_usda_and_drought_sources_wrap_request_and_stream_in_provider_budget(monkeypatch, provider: str) -> None:
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    clock, seen, closed = _Clock(50.0), [], []
    def _chunks():
        seen.append(current_provider_deadline(provider))
        yield b'{"data": [' if provider == "usda" else b"["
        clock.now = 55.0
        yield b"]}" if provider == "usda" else b"]"
    class _Resp:
        status_code, headers = 200, {}
        def iter_bytes(self, chunk_size=None): return _chunks()
        def close(self): closed.append(True)
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_k: (seen.append(current_provider_deadline(provider)) or _Resp()))
    with provider_budget(provider, 55.0, clock=clock, sleep=clock.sleep, limits=()), pytest.raises(SourceFetchError) as exc:
        if provider == "usda":
            monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-06-18")
            usda_source.USDASource(api_key="test-key").fetch_crop_progress("CORN", 2026, "IA", as_of="2026-06-18")
        else:
            monkeypatch.setattr(drought_monitor_source, "current_session_date", lambda: "2025-06-10")
            drought_monitor_source.DroughtMonitorSource().fetch_drought_severity(["IA"], "2025-06-03", "2025-06-10")
    assert exc.value.reason_code == "timeout" and seen == [55.0, 55.0] and closed == [True]


def test_cftc_january_boundary_and_usaspending_parent_legal_name_contracts(monkeypatch) -> None:
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    gold = cftc_source.COMMODITY_CODES["gold"]
    body = json.dumps([
        {"market_and_exchange_names": gold, "report_date_as_yyyy_mm_dd": f"{d.date().isoformat()}T00:00:00.000", "m_money_positions_long_all": str(100 + i), "m_money_positions_short_all": "40"}
        for i, d in enumerate(pd.date_range("2025-12-01", "2026-12-29", freq="W-TUE"))
    ]).encode("utf-8")

    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2027-01-03")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2027-01-03T16:00:00+00:00")
    requested: list[str] = []
    monkeypatch.setattr(http_client, "httpx_request", lambda _m, url, **_kw: (requested.append(url) or httpx.Response(200, content=body)))
    res = cftc_source.CFTCSource().fetch({"method": "cot_positioning", "commodities": ["gold"], "lookback_weeks": 52, "as_of": "2027-01-03"})
    assert "error" not in res and res["gold"]["observation_date"] == "2026-12-29" and requested == ["https://publicreporting.cftc.gov/resource/72hh-3qpy.json"]

    for status in (403, 404):
        monkeypatch.setattr(http_client, "httpx_request", lambda _m, _u, _s=status, **_kw: httpx.Response(_s))
        with pytest.raises(SourceFetchError) as exc:
            cftc_source.CFTCSource()._fetch_raw_report(lookback_weeks=4, as_of="2027-01-03")
        assert (exc.value.reason_code, exc.value.http_status) == ("http_error", status)

    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2027-01-15")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2027-01-15T21:00:00+00:00")
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, content=body))
    stale = cftc_source.CFTCSource().fetch({"method": "cot_positioning", "commodities": ["gold"], "lookback_weeks": 52, "as_of": "2027-01-15"})
    assert stale.get("error") and stale["coverage"]["complete"] is False and stale["coverage"]["expected_observation_date"] == "2027-01-12"

    # USASpending: empty/whitespace/None parent_uei resolves parent legal name; direct vs parent conflict; invalid parent_uei mismatch
    def _row(name: str) -> dict:
        return {"Award ID": "AWD-P1", "generated_internal_id": "CONT_AWD_P1_9700_NONE_NONE", "internal_id": 700, "Base Obligation Date": "2026-10-05", "Recipient Name": name, "Recipient UEI": "ZZZZ1111ZZZZ", "recipient_id": "hash-p1-C", "Award Amount": 150_000_000, "Awarding Agency": "DEFENSE, DEPARTMENT OF", "Start Date": "2026-10-01", "Last Modified Date": "2026-10-05", "Description": "cloud"}
    def _det(p_uei, p_name, r_name="UNLISTED CLOUD SUB LLC") -> dict:
        return {"id": 700, "generated_unique_award_id": "CONT_AWD_P1_9700_NONE_NONE", "recipient": {"recipient_hash": "hash-p1-C", "recipient_name": r_name, "recipient_uei": "ZZZZ1111ZZZZ", "parent_recipient_uei": p_uei, "parent_recipient_name": p_name}}

    for empty_uei in ("", "   ", None):
        with patch.object(usaspending_source, "provider_request", side_effect=[httpx.Response(200, json={"results": [_row("UNLISTED CLOUD SUB LLC")], "page_metadata": {"page": 1, "hasNext": False}}), httpx.Response(200, json=_det(empty_uei, "AMAZON.COM, INC."))]):
            recs = usaspending_source.USASpendingSource().search_contracts(date_from="2026-09-15", date_to="2026-10-15")
        assert recs[0]["recipient_identity_status"] == "native_award_verified" and recs[0]["parent_recipient_uei"] == "" and recs.coverage["issuer_attribution"]["lookup_failures"] == 0
        cands = GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": recs}}}, "2026-10-15", {})
        assert len(cands) == 1 and cands[0].ticker == "AMZN" and not cands[0].journal_only
        assert (cands[0].metadata["issuer_attribution"]["relationship"], cands[0].metadata["issuer_attribution"]["match_method"], cands[0].metadata["issuer_attribution"]["cik"]) == ("parent", "verified_legal_name_exact", "0001018724")

    with patch.object(usaspending_source, "provider_request", side_effect=[httpx.Response(200, json={"results": [_row("BOOZ ALLEN HAMILTON INC.")], "page_metadata": {"page": 1, "hasNext": False}}), httpx.Response(200, json=_det("", "AMAZON.COM, INC.", r_name="BOOZ ALLEN HAMILTON INC."))]):
        recs_c = usaspending_source.USASpendingSource().search_contracts(date_from="2026-09-15", date_to="2026-10-15")
    cc = GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": recs_c}}}, "2026-10-15", {})
    assert len(cc) == 1 and cc[0].ticker == "" and cc[0].journal_only and cc[0].metadata["non_actionable_reason"] == "conflicting_recipient_issuer"

    with patch.object(usaspending_source, "provider_request", side_effect=[httpx.Response(200, json={"results": [_row("AMAZON.COM, INC.")], "page_metadata": {"page": 1, "hasNext": False}}), httpx.Response(200, json=_det("NOT-A-VALID-UEI", "AMAZON.COM, INC."))]):
        recs_b = usaspending_source.USASpendingSource().search_contracts(date_from="2026-09-15", date_to="2026-10-15")
    assert recs_b[0]["recipient_identity_status"] == "identity_mismatch" and recs_b.coverage["issuer_attribution"]["identity_mismatches"] == 1


def test_finnhub_and_fred_source_regressions(monkeypatch) -> None:
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _: None)
    clock = _Clock(0.0)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=["MSFT", "GOOG"], request=req)), follow_redirects=False) as client:
        with provider_budget("finnhub", 10.0, clock=clock, sleep=clock.sleep, limits=()):
            assert [p["ticker"] for p in finnhub_source.FinnhubSource(api_key="k", http_client=client).fetch_supply_chain("AAPL")] == ["MSFT", "GOOG"]
    assert not hasattr(finnhub_source, "_RATE_DELAY") and "rate_delay_s" not in finnhub_source._DEFAULT_RELIABILITY

    src_n = finnhub_source.FinnhubSource(api_key="test-key")
    monkeypatch.setattr(src_n, "_request_json", lambda *a, **k: [{"headline": "Factory fire causes major supply chain disruption", "summary": None, "source": None, "url": "https://example.com/d1", "category": None, "datetime": 1760000000}])
    arts = src_n.fetch_company_news("AAPL", "2026-10-01", "2026-10-09")
    assert (arts[0]["summary"], arts[0]["source"], arts[0]["category"]) == ("", "", "")
    cands = SupplyChainStrategy().screen({"finnhub": {"disruption_news": [dict(a, symbol="AAPL") for a in arts], "supply_chains": {"AAPL": ["TSM"]}}}, "2026-10-09", {"analysis_budget": 4})
    assert [c.ticker for c in cands] == ["AAPL"] and cands[0].metadata["summary"] == "" and cands[0].metadata["source"] == ""

    class _FakeFH:
        def new_workflow_deadline(self, max_budget_s=None): return 9999999999.0
        def fetch_recent_earnings(self, df, dt, deadline=None):
            return [
                {"symbol": "A", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 1.01, "epsEstimate": 1.00, "revenueActual": 1e9},
                {"symbol": "ZTS", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 1.80, "epsEstimate": 1.00, "revenueActual": 5e9},
                {"symbol": "MSFT", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 3.50, "epsEstimate": 3.00, "revenueActual": 60e9},
            ]
        def fetch_earnings_news(self, sym, edate, deadline=None):
            return [] if sym == "ZTS" else [{"source": "WireA", "headline": "Missing ts", "summary": "Last", "published_at": None}, {"source": "WireB", "headline": "Newest dated", "summary": "First", "published_at": "2026-08-10T21:00:00+00:00"}]
        def fetch_company_news(self, *a, **k): return []
        def fetch_supply_chains(self, *a, **k): return {}

    res = DataAcquisitionService({"autoresearch": {"finnhub_acquisition": {"earnings_news_budget": 2, "earnings_article_budget": 1}, "supply_chain_universe": ["AAPL"]}}, registry=SimpleNamespace(available_sources=lambda: ["finnhub"], get=lambda n: _FakeFH() if n == "finnhub" else None)).fetch_finnhub_data("2026-08-10")
    ts = res["transcripts"]
    assert [t["symbol"] for t in ts[:2]] == ["ZTS", "MSFT"] and "pqc_news" not in res
    assert ts[0]["text_source"] == "numeric_eps_surprise" and (ts[0]["eps_actual"], ts[0]["eps_estimate"]) == (1.80, 1.00)
    assert "Newest dated" in ts[1]["transcript_text"] and "Missing ts" not in ts[1]["transcript_text"]

    # FRED: Columbus/Veterans trailing '.' + credit_spreads batch + malformed/unverified fail-closed
    fsrc = fred_source.FREDSource("offline")
    for sid, prior, hol in (("BAMLH0A0HYM2", "2027-10-08", "2027-10-11"), ("T10Y2Y", "2027-11-10", "2027-11-11")):
        p = {"count": 2, "offset": 0, "limit": 100000, "observations": [_fred_row(prior, "3.45", hol), _fred_row(hol, ".", hol)]}
        monkeypatch.setattr(http_client, "httpx_request", lambda *_a, _p=p, **_kw: httpx.Response(200, json=_p))
        ser = fsrc.fetch_series(sid, prior, hol, as_of=hol)
        assert pd.isna(ser.iloc[-1]) and ser.attrs["observation_records"][-1]["value"] is None and _latest_value(ser) == pytest.approx(3.45) and not hasattr(fsrc, "_cache")
    monkeypatch.setattr(http_client, "httpx_request", lambda _m, _u, **kw: httpx.Response(200, json={"count": 2, "offset": 0, "limit": 100000, "observations": [_fred_row("2027-10-11", ".", "2027-10-11"), _fred_row("2027-10-08", "3.40" if kw["params"]["series_id"] == "BAMLH0A0HYM2" else "1.15", "2027-10-11")]}))
    spreads = fsrc.fetch_credit_spreads("2027-10-01", "2027-10-11", as_of="2027-10-11")
    assert _latest_value(spreads["BAMLH0A0HYM2"]) == pytest.approx(3.40) and _latest_value(spreads["BAMLC0A4CBBB"]) == pytest.approx(1.15)
    for bad_vals in (["."], [".", "."], ["3.45", "NaN"], ["3.45", "inf"], ["3.45", "bad"]):
        rows = [_fred_row(d, v, "2027-10-11") for d, v in zip(["2027-10-08", "2027-10-11"], bad_vals)]
        monkeypatch.setattr(http_client, "httpx_request", lambda *_a, _r=rows, **_kw: httpx.Response(200, json={"count": len(_r), "offset": 0, "limit": 100000, "observations": _r}))
        with pytest.raises(SourceFetchError) as exc:
            fsrc.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-11", as_of="2027-10-11")
        assert exc.value.reason_code == "invalid_response"
    monkeypatch.setattr(fred_source.FREDSource, "_get_series", lambda *_a, **_kw: pd.Series([4.0, float("nan")], index=pd.to_datetime(["2026-10-02", "2026-10-05"])))
    with pytest.raises(SourceFetchError) as exc_u:
        fsrc.fetch_series("UNRATE", "2026-10-01", "2026-10-06")
    assert exc_u.value.reason_code == "invalid_response" and exc_u.value.partial_data["UNRATE"].tolist() == [4.0]


def test_fred_trailing_dot_cap_allows_five_and_rejects_six(monkeypatch: pytest.MonkeyPatch) -> None:
    def _payload(dot_count: int) -> dict[str, object]:
        rows = [_fred_row("2027-10-08", "3.45", "2027-10-16")]
        for i in range(dot_count):
            day = (date(2027, 10, 11) + timedelta(days=i)).isoformat()
            rows.append(_fred_row(day, ".", "2027-10-16"))
        return {"count": len(rows), "offset": 0, "limit": 100000, "observations": rows}

    # 5 consecutive trailing '.' rows still pass (<= R15 cap)
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=_payload(5)))
    src = fred_source.FREDSource("offline")
    ok = src.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-16", as_of="2027-10-16")
    assert len(ok) == 6
    assert _latest_value(ok) == pytest.approx(3.45)

    # 6 consecutive trailing '.' rows fail closed (stale / discontinued series)
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=_payload(6)))
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-16", as_of="2027-10-16")
    assert exc.value.reason_code == "invalid_response"
    assert exc.value.partial_data["BAMLH0A0HYM2"].tolist() == [3.45]
    assert not hasattr(src, "_cache")


def test_noaa_budget_normals_cache_and_usda_november_wheat(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    clock = _Clock(0.0)
    src = noaa_yearly_source.NOAAYearlySource()
    with provider_budget("noaa", 10.0, clock=clock, sleep=clock.sleep, limits=()):
        with src._budget():
            assert current_provider_deadline("noaa") == 10.0
    with (
        patch.object(noaa_yearly_source, "provider_request", return_value=SimpleNamespace(status_code=200, headers={"Content-Type": "text/csv"}, close=lambda: None)),
        patch.object(noaa_yearly_source, "read_bounded_response", side_effect=RuntimeError("err https://host/p?api_key=SECRET123")),
        provider_budget("noaa", 10.0, clock=clock, sleep=clock.sleep, limits=()),
        pytest.raises(SourceFetchError) as exc,
    ):
        src._download_station_csv("2026-06-01", "2026-06-10", "2026-06-10")
    assert "SECRET123" not in exc.value.partial_data.get("_diagnostics", {}).get("error_message", "")

    # Date-weighted monthly Corn Belt normals across Mar -> Apr eliminate false precip cliff
    assert noaa_yearly_source.window_climate_normals(date(2027, 3, 2), date(2027, 3, 31)) == pytest.approx(noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[3])
    t_a1, p_a1 = noaa_yearly_source.window_climate_normals(date(2027, 3, 3), date(2027, 4, 1))
    m3, m4 = noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[3], noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[4]
    assert t_a1 == pytest.approx((29 * m3[0] + m4[0]) / 30) and p_a1 == pytest.approx((29 * m3[1] + m4[1]) / 30)

    def _const_csv(start: str, end: str) -> bytes:
        d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        lines = ['"STATION","DATE","PRCP","PRCP_ATTRIBUTES","TMAX","TMAX_ATTRIBUTES","TMIN","TMIN_ATTRIBUTES"']
        for st in sorted(noaa_yearly_source.CORN_BELT_STATIONS):
            for off in range((d1 - d0).days + 1):
                lines.append(f'"{st}","{(d0 + timedelta(days=off)).isoformat()}","20",",,1,2400","89",",,1","10",",,1"')
        return ("\n".join(lines) + "\n").encode("utf-8")

    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2027-04-01")
    monkeypatch.setattr(noaa_yearly_source, "_yearly_http_get", lambda *_a, **_kw: StreamedCSVResponse(_const_csv("2027-02-24", "2027-03-31")))
    s_apr1 = noaa_yearly_source.NOAAYearlySource().fetch_ag_weather_summary("2027-04-01", lookback_days=30)
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2027-04-02")
    monkeypatch.setattr(noaa_yearly_source, "_yearly_http_get", lambda *_a, **_kw: StreamedCSVResponse(_const_csv("2027-02-25", "2027-04-01")))
    s_apr2 = noaa_yearly_source.NOAAYearlySource().fetch_ag_weather_summary("2027-04-02", lookback_days=30)
    assert s_apr1["end_date"] == "2027-03-31" and s_apr2["end_date"] == "2027-04-01" and s_apr2["in_growing_season"]
    assert abs(s_apr2["avg_temp_anomaly_f"] - s_apr1["avg_temp_anomaly_f"]) < 1.0 and abs(s_apr2["precip_deficit_pct"] - s_apr1["precip_deficit_pct"]) < 3.0
    dates = pd.bdate_range("2027-01-15", periods=55)
    prices = {tk: pd.DataFrame({"Close": [100.0 + i * 0.5 for i in range(55)]}, index=dates) for tk in AG_TICKERS_FULL.values()}
    assert WeatherAgStrategy().screen({"yfinance": {"prices": prices}, "noaa": s_apr2, "drought_monitor": {"composite_score": 0.1, "states": {}}}, "2027-04-02", WeatherAgStrategy().get_default_params()) == []

    # Disk cache not poisoned by HTTP 200 HTML or incomplete state coverage; supports 304 ETag
    complete_csv = _build_cornbelt_csv("2026-06-12", "2026-07-18")
    ia_st = {st for st, state in noaa_yearly_source.CORN_BELT_STATIONS.items() if state == "IA"}
    inc_csv = ("\n".join(ln for ln in complete_csv.decode("utf-8").splitlines() if not any(ln.startswith(f'"{st}",') for st in ia_st)) + "\n").encode("utf-8")
    resps = [StreamedCSVResponse(b"<html>Unavailable</html>", status_code=200, headers={"ETag": '"b"'}), StreamedCSVResponse(inc_csv, status_code=200, headers={"ETag": '"p"'}), StreamedCSVResponse(complete_csv, status_code=200, headers={"ETag": '"g2"'}), StreamedCSVResponse(b"", status_code=304, headers={"ETag": '"g2"'})]
    calls: list[dict] = []
    monkeypatch.setattr(noaa_yearly_source, "_yearly_http_get", lambda _u, **kw: (calls.append(kw.get("headers", {})) or resps.pop(0)))
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-07-18")
    csrc = noaa_yearly_source.NOAAYearlySource(cache_dir=tmp_path)
    with pytest.raises(SourceFetchError, match="header invalid"):
        csrc.fetch_ag_weather_summary("2026-07-18")
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(SourceFetchError) as exc_inc:
        csrc.fetch_ag_weather_summary("2026-07-18")
    assert exc_inc.value.reason_code == "batch_failure" and list(tmp_path.iterdir()) == []
    assert csrc.fetch_ag_weather_summary("2026-07-18")["coverage"]["complete"] is True and len(calls) == 3
    assert csrc.fetch_ag_weather_summary("2026-07-18")["coverage"]["files"][0]["cache_hit"] == "daily" and len(calls) == 3
    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2026-07-19")
    assert csrc.fetch_ag_weather_summary("2026-07-18")["coverage"]["files"][0]["cache_hit"] == "etag_304" and calls[3].get("If-None-Match") == '"g2"'
    assert csrc.fetch_ag_weather_summary("2026-07-18")["coverage"]["files"][0]["cache_hit"] == "daily" and len(calls) == 4

    # USDA November winter wheat defaults to next reporting year (2027); CORN stays 2026; explicit year honored
    for sess, we in (("2026-11-15", "2026-11-15"), ("2026-11-27", "2026-11-22"), ("2026-11-30", "2026-11-29")):
        monkeypatch.setattr(usda_source, "current_session_date", lambda _s=sess: _s)
        monkeypatch.setattr(usda_source, "acquisition_time", lambda _s=sess: f"{_s}T18:00:00+00:00")
        for pass_as_of in (True, False):
            years: list[str] = []
            def _uh(_m, _u, _we=we, **kw):
                y = kw["params"]["year"]; years.append(y)
                return httpx.Response(200, json={"data": [{"commodity_desc": "WHEAT", "year": y, "class_desc": "WINTER", "state_alpha": st, "week_ending": _we, "unit_desc": u, "Value": v} for st in usda_source.WHEAT_CLASS_STATES["WINTER"] for u, v in (("PCT GOOD", "50"), ("PCT EXCELLENT", "10"))]})
            monkeypatch.setattr(http_client, "httpx_request", _uh)
            r = usda_source.USDASource(api_key="k").fetch({"method": "crop_progress", "commodity": "WHEAT", **({"as_of": sess} if pass_as_of else {})})
            assert "error" not in r and years == ["2027"] and r["coverage"]["requested_reporting_year"] == 2027 and r["coverage"]["complete"]
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-11-20")
    monkeypatch.setattr(usda_source, "acquisition_time", lambda: "2026-11-20T18:00:00+00:00")
    seen_y: list[tuple[str, str]] = []
    monkeypatch.setattr(http_client, "httpx_request", lambda _m, _u, **kw: (seen_y.append((kw["params"]["commodity_desc"], kw["params"]["year"])) or httpx.Response(200, json={"data": []})))
    us = usda_source.USDASource(api_key="k")
    assert "error" not in us.fetch({"method": "crop_progress", "commodity": "CORN", "as_of": "2026-11-20"}) and seen_y[-1] == ("CORN", "2026")
    assert "error" not in us.fetch({"method": "crop_progress", "commodity": "WHEAT", "year": 2026, "as_of": "2026-11-20"}) and seen_y[-1] == ("WHEAT", "2026")
    assert "error" not in us.fetch({"method": "crop_progress", "commodity": "CORN", "year": "", "as_of": "2026-11-20"}) and seen_y[-1] == ("CORN", "2026")
    assert us.fetch({"method": "crop_progress", "commodity": "WHEAT", "year": "", "as_of": "2026-11-20"})["coverage"]["requested_reporting_year"] == 2027 and seen_y[-1] == ("WHEAT", "2027")


def test_tier2_coverage_yfinance_outages_and_llm_retries(monkeypatch) -> None:
    ranks = [_tier2_failure_rank(r, s) for r, s in [("provider_error", None), ("transport_error", None), ("timeout", None), ("http_error", 503), ("http_error", 404), ("invalid_response", None)]]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)

    monkeypatch.setattr("tradingagents.strategies.data_sources.usda_source.current_session_date", lambda: "2026-07-15")
    err = SourceFetchError("upstream 503", reason_code="http_error", http_status=503, attempts=2)
    def _raise(*_a, **_kw): raise err
    def _stub(name: str, **methods): return SimpleNamespace(name=name, requires_api_key=False, is_available=lambda: True, **methods)

    reg_mix = DataSourceRegistry()
    reg_mix.register(_stub("usda", fetch_crop_progress=lambda c, y, **k: (_ for _ in ()).throw(SourceFetchError("t", reason_code="timeout", attempts=3) if c == "CORN" else SourceFetchError("bg", reason_code="http_error", http_status=503, attempts=2) if c == "SOYBEANS" else SourceFetchError("g", reason_code="provider_error", attempts=1))))  # type: ignore[arg-type]
    assert DataAcquisitionService({}, registry=reg_mix).fetch_usda_data("2026-07-15")["_coverage"] == {"status": "unavailable", "reason_code": "http_error", "http_status": 503, "attempts": 3}

    reg = DataSourceRegistry()
    for st in (_stub("finnhub", new_workflow_deadline=lambda max_budget_s=None: None, fetch_recent_earnings=_raise, fetch_company_news=_raise, fetch_supply_chains=_raise), _stub("fred", fetch_credit_spreads=_raise, fetch_economic_indicators=_raise), _stub("usaspending", get_recent_large_contracts=_raise), _stub("noaa", fetch_ag_weather_summary=_raise), _stub("usda", fetch_crop_progress=_raise), _stub("drought_monitor", fetch_drought_severity=_raise, fetch_composite_score=_raise), _stub("cftc", fetch=_raise)):
        reg.register(st)  # type: ignore[arg-type]
    svc = DataAcquisitionService({"autoresearch": {"supply_chain_universe": ["AAPL"]}}, registry=reg, price_source=SimpleNamespace(fetch_close_history=_raise))
    expected_cov = {"status": "unavailable", "reason_code": "http_error", "http_status": 503, "attempts": 2}
    payloads = {"yfinance": svc.fetch_yfinance_data("2026-06-01", "2026-07-15"), "finnhub": svc.fetch_finnhub_data("2026-07-15"), "fred": svc.fetch_fred_data("2026-06-01", "2026-07-15"), "usaspending": svc.fetch_usaspending_data("2026-07-15"), "noaa": svc.fetch_noaa_data("2026-07-15"), "usda": svc.fetch_usda_data("2026-07-15"), "drought_monitor": svc.fetch_drought_data("2026-07-15"), "cftc": svc.fetch_cftc_data("2026-07-15")}
    for name, p in payloads.items():
        assert p.get("error") and p.get("_coverage") == expected_cov, name
    assert "prices" in payloads["yfinance"] and "coverage" in payloads["finnhub"] and "vintage" in payloads["fred"] and "crop_progress" in payloads["usda"]

    breaker = evaluate_strategy_circuit_breaker({"yfinance_profile": {"error": "down"}}, [SimpleNamespace(name="earnings_call", data_sources=["finnhub", "yfinance_profile"])])
    assert breaker["earnings_call"]["available"] is True and breaker["earnings_call"]["optional_enrichment_failures"] == ["yfinance_profile"]
    with pytest.raises(ValueError, match="Tier-1"):
        svc.fetch_all_data("2026-07-10", "2026-08-10", needed_sources={"alpaca_sip"}, fetcher_overrides={"alpaca_sip": lambda *a: {}})
    assert (da.source_tier("alpaca_sip"), da.source_tier("yfinance_actions_benchmarks"), da.source_tier("finnhub"), da.source_tier("yfinance_profile")) == ("tier1_accounting", "tier1_accounting", "tier2_strategy", "tier2_optional_enrichment")
    assert len(YAHOO_RESEARCH_CORE_TICKERS) == 19 and not ({"KRE", "IWN", "XRT", "LMT", "RTX", "NOC", "PLTR", "TDG"} & set(YAHOO_RESEARCH_CORE_TICKERS))

    # Yahoo/SIP outage vs VIX-only vs isolated core ticker
    sip_ok = SimpleNamespace(fetch_close_history=lambda tks, s, e, *, adjustment="split": CloseHistoryResult(closes={t: _history(0.025) for t in tks}, missing=[], provider_outage=False))
    fred_no_vix = _stub("fred", fetch_credit_spreads=lambda *a, **k: {}, fetch_economic_indicators=lambda *a, **k: {"UNRATE": pd.Series([4.0], index=pd.DatetimeIndex([pd.Timestamp("2026-01-15")]))})
    yf_vix = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: fred_no_vix if n == "fred" else None, available_sources=lambda: {"fred"}), price_source=sip_ok).fetch_all_data("2026-01-01", SESSION.isoformat(), needed_sources={"yfinance", "fred"})["yfinance"]
    assert yf_vix.get("vix_error") == "FRED VIXCLS unavailable" and "error" not in yf_vix and yf_vix["prices_outage"] is False and not _has_yfinance_price_outage(yf_vix)

    sip_fmc = SimpleNamespace(fetch_close_history=lambda tks, s, e, *, adjustment="split": CloseHistoryResult(closes={t: _history(0.025) for t in tks if t != "FMC"}, missing=["FMC"], provider_outage=False))
    yf_iso = DataAcquisitionService({}, price_source=sip_fmc).fetch_yfinance_data("2026-01-01", SESSION.isoformat())
    assert yf_iso["prices_outage"] is False and yf_iso["prices_failed_tickers"] == ["FMC"] and "FMC" not in yf_iso["prices"] and "SPY" in yf_iso["prices"]

    stale = _history(0.025).copy()
    stale.iloc[-1, stale.columns.get_loc("Close")] = np.nan
    yf_stale = DataAcquisitionService({}, price_source=SimpleNamespace(fetch_close_history=lambda tks, s, e, *, adjustment="split": CloseHistoryResult(closes={t: stale.copy() for t in tks}, missing=[], provider_outage=False))).fetch_yfinance_data("2026-01-01", SESSION.isoformat())
    assert yf_stale["prices"] == {} and yf_stale["prices_outage"] is True and _has_yfinance_price_outage(yf_stale)
    import yfinance as yf
    monkeypatch.setattr(yf, "download", lambda *a, **k: _multiindex_prices(list(YAHOO_RESEARCH_CORE_TICKERS), frame=stale))
    with pytest.raises(SourceFetchError):
        YFinanceSource().fetch_prices(list(YAHOO_RESEARCH_CORE_TICKERS), "2026-01-01", SESSION.isoformat())

    yfs = YFinanceSource()
    monkeypatch.setattr(yfs, "fetch_vix", lambda *a, **k: pd.DataFrame({"Close": [18.5]}))
    svc_yf = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: yfs if n == "yfinance" else None))
    for fn in (
        lambda *a, **k: pd.DataFrame(),
        lambda *a, **k: (_ for _ in ()).throw(SourceFetchError("503", reason_code="http_error", http_status=503)),
        lambda *a, **k: (_ for _ in ()).throw(SourceFetchError("inc", reason_code="invalid_response", failed_operations={t: "invalid_response" for t in YAHOO_RESEARCH_CORE_TICKERS}, partial_data={"prices": pd.DataFrame()})),
        lambda *a, **k: (_ for _ in ()).throw(SourceFetchError("inc", reason_code="invalid_response", failed_operations={"NOT_A_CORE": "invalid_response"}, partial_data={"prices": _multiindex_prices(list(YAHOO_RESEARCH_CORE_TICKERS))})),
        lambda *a, **k: (_ for _ in ()).throw(SourceFetchError("inc", reason_code="invalid_response", failed_operations={"FMC": "invalid_response"}, partial_data={"prices": _multiindex_prices(["FMC"])})),
    ):
        monkeypatch.setattr(yfs, "fetch_prices", fn)
        r = svc_yf.fetch_yfinance_data("2026-01-01", SESSION.isoformat())
        assert r["prices_outage"] is True and _has_yfinance_price_outage(r)

    # LLM retries on 500/502/504, RemoteProtocolError, ReadTimeout; exhausted budget fails immediately; prompt hygiene
    assert "commodity_macro" not in _DEFAULT_PROMPTS
    client = GeminiClient(api_key="AIzaSyRetryTestKey12345")
    monkeypatch.setattr(llm_utils, "model_backoff", lambda _d: None)
    for err_f in (lambda: GeminiTransportError("e", status_code=500), lambda: GeminiTransportError("e", status_code=502), lambda: GeminiTransportError("e", status_code=504), lambda: httpx.RemoteProtocolError("drop"), lambda: httpx.ReadTimeout("to")):
        calls: list[int] = []
        def _flaky(_c, _ef=err_f, _cl=calls, **_k):
            _cl.append(1)
            if len(_cl) == 1: raise _ef()
            return '{"ok": true}'
        monkeypatch.setattr(llm_utils, "_call_gemini_direct", _flaky)
        with model_budget(time.monotonic() + 600):
            assert call_analysis_model(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high") == '{"ok": true}'
        assert len(calls) == 2

    import tradingagents.strategies.runtime_deadline as rd
    clk, exp_calls = [100.0], []
    monkeypatch.setattr(rd.time, "monotonic", lambda: clk[0])
    def _exp(_c, **_k): exp_calls.append(1); clk[0] = 200.0; raise httpx.ReadTimeout("expired")
    monkeypatch.setattr(llm_utils, "_call_gemini_direct", _exp)
    with model_budget(150.0), pytest.raises(ModelDeadlineExceeded):
        call_analysis_model(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high")
    assert len(exp_calls) == 1
