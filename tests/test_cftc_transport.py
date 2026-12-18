"""CFTC Open Data API status/retry/deadline acceptance with only the HTTP boundary replaced."""
import json
import socket
import sys
from types import SimpleNamespace

import httpx
import pytest

from test_request_policy import Clock
from tradingagents.strategies.data_sources import cftc_source, http_client, request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


def socrata_payload(rows=None) -> bytes:
    if rows is None:
        rows = [{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06T00:00:00.000", "m_money_positions_long_all": "100", "m_money_positions_short_all": "40"}]
    return json.dumps(rows).encode("utf-8")


def response(status=200, body=None, retry_after=""):
    return (status, {"Retry-After": retry_after} if retry_after else {}, b"" if status >= 400 else (socrata_payload() if body is None else body))


@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def forbidden(*a, **kw): pytest.fail("CFTC transport regression attempted live network")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setitem(sys.modules, "cot_reports", SimpleNamespace(cot_year=forbidden))
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2026-10-12")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2026-10-12T22:00:00+00:00")


def install_transport(monkeypatch, replies):
    it, calls = iter(replies), []
    def send(method, url, *, timeout=30.0, **kw):
        calls.append((url, timeout, kw.get("params"), "cftc"))
        item = next(it)
        if isinstance(item, BaseException): raise item
        if callable(item): item = item()
        return httpx.Response(item[0], headers=item[1], content=item[2])
    monkeypatch.setattr(http_client, "httpx_request", send)
    return calls


def fetch(source=None, *, lookback_weeks=4, as_of="2026-10-12"):
    return (source or cftc_source.CFTCSource())._fetch_raw_report(lookback_weeks=lookback_weeks, as_of=as_of)


@pytest.mark.parametrize("failure", [
    response(429, retry_after="2"), response(503),
    SourceFetchError("read timeout", reason_code="timeout"),
    SourceFetchError("disconnect", reason_code="transport_error"),
    TimeoutError("transport_deadline_exhausted"),
], ids=["429", "503", "read_timeout", "disconnect", "hard_deadline"])
def test_transient_cftc_recovers_within_original_budget(monkeypatch, tmp_path, failure):
    monkeypatch.chdir(tmp_path)
    clock, diags = Clock(), []
    calls = install_transport(monkeypatch, [failure, response()])
    with request_policy.provider_budget("cftc", 10, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=(), diagnostics=diags):
        frame = fetch()
    assert frame.iloc[0]["M_Money_Positions_Long_All"] == 100 and frame.iloc[0]["Report_Date_as_YYYY-MM-DD"] == "2026-10-06"
    assert len(calls) == 2 and all(0 < t <= 10 and u == "https://publicreporting.cftc.gov/resource/72hh-3qpy.json" for u, t, _, _ in calls)
    params = calls[0][2]
    assert {"$select", "$where", "$order", "$limit"} <= set(params) and all(c in params["$where"] for c in cftc_source.COMMODITY_CODES.values())
    assert clock.waits == ([2] if isinstance(failure, tuple) and failure[0] == 429 else [0.5]) and diags[-1]["attempts"] == 2 and diags[-1]["recovered"] and not list(tmp_path.iterdir())


def test_cftc_cross_year_retries_403_deadline_and_report_type(monkeypatch):
    # Cross-year window uses one request.
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2026-01-05")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2026-01-05T22:00:00+00:00")
    calls = install_transport(monkeypatch, [response(body=socrata_payload([{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2025-12-30T00:00:00.000", "m_money_positions_long_all": "120", "m_money_positions_short_all": "45"}]))])
    frame = fetch(lookback_weeks=52, as_of="2026-01-05")
    assert len(calls) == 1 and "2024-12-23" in calls[0][2]["$where"] and "2026-01-05" in calls[0][2]["$where"] and frame.iloc[0]["Report_Date_as_YYYY-MM-DD"] == "2025-12-30"

    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2026-10-12")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2026-10-12T22:00:00+00:00")

    # Exhausted transient failures recover on next call without sticky state.
    for err, reason in ((SourceFetchError("timeout", reason_code="timeout"), "timeout"), (SourceFetchError("transport", reason_code="transport_error"), "transport_error"), (response(503), "http_error")):
        clock, src = Clock(), cftc_source.CFTCSource()
        c = install_transport(monkeypatch, [err, err, err, response()])
        with request_policy.provider_budget("cftc", 10, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=()), pytest.raises(SourceFetchError) as exc:
            fetch(src)
        assert exc.value.reason_code == reason and exc.value.attempts == 3 and len(c) == 3 and clock.waits == [0.5, 1.0]
        assert fetch(src).iloc[0]["M_Money_Positions_Short_All"] == 40 and len(c) == 4

    # Permanent 403 attempted once; later attempt recovers; deadline prevents follow-on retry; unknown report type raises.
    src403 = cftc_source.CFTCSource()
    c403 = install_transport(monkeypatch, [response(403, b"forbidden"), response()])
    with pytest.raises(SourceFetchError) as exc403:
        fetch(src403)
    assert exc403.value.reason_code == "http_error" and exc403.value.http_status == 403 and exc403.value.attempts == 1 and len(c403) == 1
    assert len(fetch(src403)) == 1 and len(c403) == 2

    clk_dl = Clock()
    c_dl = install_transport(monkeypatch, [lambda: (setattr(clk_dl, "now", 2), (_ for _ in ()).throw(SourceFetchError("timeout", reason_code="timeout")))])
    with request_policy.provider_budget("cftc", 2, clock=clk_dl, sleep=clk_dl.sleep, limits=()), pytest.raises(SourceFetchError) as exc_dl:
        fetch()
    assert exc_dl.value.reason_code == "timeout" and len(c_dl) == 1 and c_dl[0][1] <= 2

    with pytest.raises(ValueError, match="Unknown report type"):
        cftc_source.CFTCSource()._fetch_raw_report("legacy_futures", lookback_weeks=4, as_of="2026-10-12")


@pytest.mark.parametrize("body", [
    b"not json", b"{}", b"[]", b'["not-an-object"]', socrata_payload([{"wrong": "schema"}]),
    b'[{"market_and_exchange_names":"GOLD - COMMODITY EXCHANGE INC.","report_date_as_yyyy_mm_dd":"2026-10-06","m_money_positions_long_all":NaN,"m_money_positions_short_all":0}]',
    socrata_payload([{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": True, "m_money_positions_short_all": "10"}]),
    socrata_payload([{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06T12:34:56.000", "m_money_positions_long_all": "10", "m_money_positions_short_all": "5"}]),
    socrata_payload([{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-02-30", "m_money_positions_long_all": "10", "m_money_positions_short_all": "5"}]),
    socrata_payload([{"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "-1", "m_money_positions_short_all": "5"}]),
    socrata_payload([
        {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "100", "m_money_positions_short_all": "40"},
        {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "101", "m_money_positions_short_all": "40"},
    ]),
], ids=["not_json", "not_list", "empty_list", "not_object", "wrong_schema", "nan_constant", "bool_position", "nonzero_time", "invalid_calendar_date", "negative_position", "conflicting_duplicate"])
def test_malformed_payload_is_nonretryable_and_never_cached(monkeypatch, body):
    src = cftc_source.CFTCSource()
    calls = install_transport(monkeypatch, [response(body=body), response()])
    with pytest.raises(SourceFetchError) as exc:
        fetch(src)
    assert exc.value.reason_code == "invalid_response" and len(calls) == 1
    assert len(fetch(src)) == 1 and len(calls) == 2


def test_cftc_row_limit_dedup_partial_and_stream_bounds(monkeypatch):
    # Truncated at MAX_ROWS fails closed; exact duplicate rows deduplicate; mixed valid/invalid keeps partial.
    with monkeypatch.context() as mp:
        mp.setattr(cftc_source, "MAX_ROWS", 2)
        install_transport(mp, [response(body=socrata_payload([
            {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-09-29", "m_money_positions_long_all": "90", "m_money_positions_short_all": "30"},
            {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "100", "m_money_positions_short_all": "40"},
        ]))])
        with pytest.raises(SourceFetchError) as exc_lim:
            fetch()
        assert exc_lim.value.reason_code == "invalid_response"

    with monkeypatch.context() as mp:
        install_transport(mp, [response(body=socrata_payload([
            {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06T00:00:00.000", "m_money_positions_long_all": "100", "m_money_positions_short_all": "40"},
            {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": 100, "m_money_positions_short_all": 40.0},
        ]))])
        dedup = fetch()
        assert len(dedup) == 1 and dedup.iloc[0]["M_Money_Positions_Long_All"] == 100

    with monkeypatch.context() as mp:
        install_transport(mp, [response(body=socrata_payload([
            {"market_and_exchange_names": "GOLD - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "100", "m_money_positions_short_all": "40"},
            {"market_and_exchange_names": "SILVER - COMMODITY EXCHANGE INC.", "report_date_as_yyyy_mm_dd": "2026-10-06", "m_money_positions_long_all": "-5", "m_money_positions_short_all": "10"},
        ]))])
        with pytest.raises(SourceFetchError) as exc_p:
            fetch()
        assert exc_p.value.reason_code == "invalid_response" and len(exc_p.value.partial_data["raw_report"]) == 1
        assert exc_p.value.partial_data["raw_report"].iloc[0]["Market_and_Exchange_Names"] == "GOLD - COMMODITY EXCHANGE INC."

    # Streaming preserves bytes, ignores HTTP error bodies, and rejects oversized bodies.
    class RawStream(httpx.SyncByteStream):
        def __init__(self, payload: bytes, fail: bool = False): self.payload, self.fail = payload, fail
        def __iter__(self):
            if self.fail: pytest.fail("HTTP error body should not be read")
            yield self.payload

    mode = {"status": 200, "headers": {}, "fail": False, "payload": socrata_payload()}
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(mode["status"], headers=mode["headers"], stream=RawStream(mode["payload"], mode["fail"]), request=req)), follow_redirects=False) as client:
        monkeypatch.setattr(http_client, "get_http_client", lambda: client)
        assert fetch().iloc[0]["M_Money_Positions_Long_All"] == 100
        mode.update(status=403, headers={"Retry-After": "2"}, fail=True)
        with pytest.raises(SourceFetchError) as e403:
            fetch()
        assert e403.value.reason_code == "http_error" and e403.value.http_status == 403

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"x" * (cftc_source.MAX_RESPONSE_BYTES + 1), request=req)), follow_redirects=False) as c_big:
        monkeypatch.setattr(http_client, "get_http_client", lambda: c_big)
        with pytest.raises(SourceFetchError) as e_big:
            fetch()
        assert e_big.value.reason_code == "invalid_response"


def test_r3_m1_cftc_total_outage_maps_unavailable_not_partial(monkeypatch):
    """R3-M1: 100% CFTC outage with diagnostic keys maps to _coverage.status=='unavailable' (not 'partial')."""
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _s: None)

    reg = DataSourceRegistry()
    reg.register(cftc_source.CFTCSource())
    acq = DataAcquisitionService(config={}, registry=reg)
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, content=b"down", request=req)),
        follow_redirects=False,
    ) as client:
        monkeypatch.setattr(http_client, "get_http_client", lambda: client)
        out = acq.fetch_cftc_data("2026-10-12")

    assert "error" in out
    cov = out["_coverage"]
    assert cov["status"] == "unavailable"
    assert cov["reason_code"] == "http_error"
    assert cov["http_status"] == 503
    assert cov["attempts"] >= 1
