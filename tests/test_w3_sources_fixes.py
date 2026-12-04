"""Wave 3 regression tests for data_sources, modules, learning, and dashboard fixes."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import httpx
import pandas as pd
import pytest

from tradingagents.dashboard import data_loaders, email_export
from tradingagents.strategies import http_client
from tradingagents.strategies.data_sources import (
    award_identity,
    cftc_source,
    drought_monitor_source,
    enrichment_source,
    finnhub_source,
    finra_query,
    noaa_yearly_source,
    request_policy,
    usaspending_source,
    usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
    read_bounded_response,
)
from tradingagents.strategies.learning.llm_analyzer import _DEFAULT_PROMPTS
from tradingagents.strategies.modules.earnings_call import (
    EarningsCallStrategy,
    prioritize_earnings_candidates,
)
from tradingagents.strategies.modules.govt_contracts import (
    CROSSWALK_SHA256,
    GovtContractsStrategy,
    load_govt_contracts_crosswalk,
)
from tradingagents.strategies.modules.weather_ag import WeatherAgStrategy


class _Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.waits.append(delay)
        self.now += delay


def _ff_zip(csv_text: str, filename: str = "F-F_Research_Data_Factors.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, csv_text)
    return buf.getvalue()


def _cftc_zip(rows: list[tuple[str, str, int, int]]) -> bytes:
    lines = [
        "Market_and_Exchange_Names,Report_Date_as_YYYY-MM-DD,"
        "M_Money_Positions_Long_All,M_Money_Positions_Short_All"
    ]
    for market, day, mm_long, mm_short in rows:
        lines.append(f"{market},{day},{mm_long},{mm_short}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("f_year.txt", "\n".join(lines) + "\n")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Bug #1 & #4: EnrichmentSource deadline inheritance, ZIP bomb, error classes
# ---------------------------------------------------------------------------


def test_enrichment_fama_french_inherits_outer_deadline_across_streaming_chunks(monkeypatch):
    clock = _Clock(100.0)
    observed_deadlines: list[float | None] = []
    closed = []

    def slow_chunks():
        observed_deadlines.append(current_provider_deadline("enrichment"))
        yield b"PK"
        clock.now = 105.0  # Exhaust outer 5s deadline mid-stream
        yield b"\x03\x04"

    class _FakeResp:
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self, chunk_size=None):
            return slow_chunks()

        def close(self):
            closed.append(True)

    def fake_httpx(method, url, **kwargs):
        observed_deadlines.append(current_provider_deadline("enrichment"))
        return _FakeResp()

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = enrichment_source.EnrichmentSource()
    with provider_budget("enrichment", 105.0, clock=clock, sleep=clock.sleep, limits=()):
        result = src.fetch_fama_french("3")

    assert result["status"] == "unavailable"
    assert result["reason_code"] == "timeout"
    assert observed_deadlines == [105.0, 105.0]
    assert closed == [True]


def test_enrichment_fama_french_standalone_wraps_request_and_stream_in_budget(monkeypatch):
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-10-22T00:00:00+00:00")
    csv_body = ",Mkt-RF,SMB,HML,RF\n202608, 1.25, 0.10, -0.20, 0.40\n"
    zip_bytes = _ff_zip(csv_body)
    seen_deadlines: list[float | None] = []

    class _FakeResp:
        status_code = 200
        headers = {"Content-Length": str(len(zip_bytes))}

        def iter_bytes(self, chunk_size=None):
            seen_deadlines.append(current_provider_deadline("enrichment"))
            yield zip_bytes

        def close(self):
            pass

    def fake_httpx(method, url, **kwargs):
        seen_deadlines.append(current_provider_deadline("enrichment"))
        return _FakeResp()

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = enrichment_source.EnrichmentSource()
    res = src.fetch_fama_french("3")

    assert "factors" in res
    assert len(seen_deadlines) == 2
    assert seen_deadlines[0] is not None
    assert seen_deadlines[0] == seen_deadlines[1]


def test_ken_french_zip_bomb_spoofing_header_file_size_rejected(monkeypatch):
    monkeypatch.setattr(enrichment_source, "_MAX_FF_CSV_BYTES", 64)
    payload = ",Mkt-RF,SMB,HML,RF\n" + ("202608,1.0,0.2,0.3,0.4\n" * 10)
    assert len(payload.encode()) > 64
    raw_zip = _ff_zip(payload)

    real_zipfile = zipfile.ZipFile

    class _SpoofedZipFile(real_zipfile):
        def infolist(self):
            infos = super().infolist()
            for info in infos:
                info.file_size = 10  # Spoof tiny uncompressed size in ZIP header
            return infos

    monkeypatch.setattr(enrichment_source.zipfile, "ZipFile", _SpoofedZipFile)
    with pytest.raises(SourceFetchError) as exc:
        enrichment_source._parse_ken_french_zip(
            raw_zip, model="3", acquired_at="2026-10-22T00:00:00+00:00"
        )
    assert exc.value.reason_code == "invalid_response"


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"not-a-zip-at-all",
        _ff_zip(",Mkt-RF,SMB,HML,RF\n202608,badnum,0.1,0.2,0.3\n"),
    ],
    ids=["bad_zip", "non_numeric_factor"],
)
def test_ken_french_parse_errors_classify_as_invalid_response(monkeypatch, raw_bytes):
    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-10-22T00:00:00+00:00")
    resp = SimpleNamespace(
        status_code=200,
        headers={},
        iter_content=lambda chunk_size=65536: iter([raw_bytes]),
        close=lambda: None,
    )
    monkeypatch.setattr(enrichment_source, "provider_request", lambda *a, **kw: resp)
    res = enrichment_source.EnrichmentSource().fetch_fama_french("3")
    assert res["status"] == "unavailable"
    assert res["reason_code"] == "invalid_response"


def test_ken_french_bad_utf8_classifies_as_invalid_response():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("F-F_Research_Data_Factors.csv", b"\xff\xfe\xfd")
    with pytest.raises(SourceFetchError) as exc:
        enrichment_source._parse_ken_french_zip(
            buf.getvalue(), model="3", acquired_at="2026-10-22T00:00:00+00:00"
        )
    assert exc.value.reason_code == "invalid_response"


# ---------------------------------------------------------------------------
# Bug #2: read_bounded_response standalone deadline + USDA/Drought budgets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_arg", ["usda", None])
def test_read_bounded_response_enforces_wall_clock_without_active_budget(monkeypatch, provider_arg):
    now = [1000.0]
    monkeypatch.setattr(request_policy.time, "monotonic", lambda: now[0])

    def trickle():
        yield b"a"
        now[0] += 10.0
        yield b"b"
        now[0] += 10.0  # Past default 15s timeout captured at entry
        yield b"c"

    resp = SimpleNamespace(headers={}, iter_bytes=lambda chunk_size=None: trickle())
    with pytest.raises(SourceFetchError) as exc:
        read_bounded_response(resp, provider=provider_arg, max_bytes=1024)
    assert exc.value.reason_code == "timeout"


def test_usda_source_wraps_request_and_stream_in_provider_budget(monkeypatch):
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-06-18")
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    clock = _Clock(50.0)
    seen_deadlines: list[float | None] = []
    closed = []

    def slow_chunks():
        seen_deadlines.append(current_provider_deadline("usda"))
        yield b'{"data": ['
        clock.now = 55.0
        yield b"]}"

    class _FakeResp:
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self, chunk_size=None):
            return slow_chunks()

        def close(self):
            closed.append(True)

    def fake_httpx(method, url, **kwargs):
        seen_deadlines.append(current_provider_deadline("usda"))
        return _FakeResp()

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = usda_source.USDASource(api_key="test-key")
    with provider_budget("usda", 55.0, clock=clock, sleep=clock.sleep, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_crop_progress("CORN", 2026, "IA", as_of="2026-06-18")
    assert exc.value.reason_code == "timeout"
    assert seen_deadlines == [55.0, 55.0]
    assert closed == [True]


def test_drought_monitor_wraps_request_and_stream_in_provider_budget(monkeypatch):
    monkeypatch.setattr(drought_monitor_source, "current_session_date", lambda: "2025-06-10")
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    clock = _Clock(20.0)
    seen_deadlines: list[float | None] = []
    closed = []

    def slow_chunks():
        seen_deadlines.append(current_provider_deadline("drought_monitor"))
        yield b"["
        clock.now = 25.0
        yield b"]"

    class _FakeResp:
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self, chunk_size=None):
            return slow_chunks()

        def close(self):
            closed.append(True)

    def fake_httpx(method, url, **kwargs):
        seen_deadlines.append(current_provider_deadline("drought_monitor"))
        return _FakeResp()

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = drought_monitor_source.DroughtMonitorSource()
    with provider_budget("drought_monitor", 25.0, clock=clock, sleep=clock.sleep, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_drought_severity(["IA"], "2025-06-03", "2025-06-10")
    assert exc.value.reason_code == "timeout"
    assert seen_deadlines == [25.0, 25.0]
    assert closed == [True]


# ---------------------------------------------------------------------------
# Bug #3: CFTC early-January 404 vs late-January 404
# ---------------------------------------------------------------------------


def _cftc_rows_for_year(year: int, end_date: str) -> bytes:
    dates = pd.date_range(start=f"{year}-01-01", end=end_date, freq="W-TUE")
    gold = cftc_source.COMMODITY_CODES["gold"]
    rows = [(gold, d.date().isoformat(), 100 + i, 40) for i, d in enumerate(dates)]
    return _cftc_zip(rows)


def test_cftc_early_january_tolerates_unpublished_new_year_404(monkeypatch):
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2027-01-03")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2027-01-03T16:00:00+00:00")
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    zip_2025 = _cftc_rows_for_year(2025, "2025-12-30")
    zip_2026 = _cftc_rows_for_year(2026, "2026-12-29")

    requested: list[str] = []

    def fake_httpx(method, url, **kwargs):
        requested.append(url)
        if url.endswith("2025.zip"):
            return httpx.Response(200, content=zip_2025)
        if url.endswith("2026.zip"):
            return httpx.Response(200, content=zip_2026)
        if url.endswith("2027.zip"):
            return httpx.Response(404)
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = cftc_source.CFTCSource()
    result = src.fetch(
        {"method": "cot_positioning", "commodities": ["gold"], "lookback_weeks": 52, "as_of": "2027-01-03"}
    )
    assert "error" not in result
    assert result["gold"]["observation_date"] == "2026-12-29"
    assert any(u.endswith("2027.zip") for u in requested)


def test_cftc_early_january_non_404_still_fails_closed(monkeypatch):
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2027-01-03")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2027-01-03T16:00:00+00:00")
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    zip_2026 = _cftc_rows_for_year(2026, "2026-12-29")

    def fake_httpx(method, url, **kwargs):
        if url.endswith("2026.zip"):
            return httpx.Response(200, content=zip_2026)
        return httpx.Response(403)

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = cftc_source.CFTCSource()
    with pytest.raises(SourceFetchError) as exc:
        src._fetch_raw_report(lookback_weeks=4, as_of="2027-01-03")
    assert exc.value.reason_code == "http_error"
    assert exc.value.http_status == 403


def test_cftc_late_january_404_fails_closed_once_release_is_due(monkeypatch):
    monkeypatch.setattr(cftc_source, "current_session_date", lambda: "2027-01-15")
    monkeypatch.setattr(cftc_source, "acquisition_time", lambda: "2027-01-15T21:00:00+00:00")
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    zip_2026 = _cftc_rows_for_year(2026, "2026-12-29")

    def fake_httpx(method, url, **kwargs):
        if url.endswith("2026.zip"):
            return httpx.Response(200, content=zip_2026)
        if url.endswith("2027.zip"):
            return httpx.Response(404)
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(http_client, "httpx_request", fake_httpx)
    src = cftc_source.CFTCSource()
    with pytest.raises(SourceFetchError) as exc:
        src._fetch_raw_report(lookback_weeks=4, as_of="2027-01-15")
    assert exc.value.reason_code == "http_error"
    assert exc.value.http_status == 404


# ---------------------------------------------------------------------------
# Bug #5: USASpending parent_recipient_name + empty parent_recipient_uei
# ---------------------------------------------------------------------------


def _usa_award_row(recipient_name: str, uei: str = "ZZZZ1111ZZZZ") -> dict:
    return {
        "Award ID": "AWD-PARENT-1",
        "generated_internal_id": "CONT_AWD_PARENT-1_9700_NONE_NONE",
        "internal_id": 700,
        "Base Obligation Date": "2026-10-05",
        "Recipient Name": recipient_name,
        "Recipient UEI": uei,
        "recipient_id": "hash-parent-1-C",
        "Award Amount": 150_000_000,
        "Awarding Agency": "DEFENSE, DEPARTMENT OF",
        "Start Date": "2026-10-01",
        "Last Modified Date": "2026-10-05",
        "Description": "cloud infrastructure",
    }


def _usa_detail(parent_uei, parent_name, recipient_name="UNLISTED SUBSIDIARY LLC", uei="ZZZZ1111ZZZZ") -> dict:
    return {
        "id": 700,
        "generated_unique_award_id": "CONT_AWD_PARENT-1_9700_NONE_NONE",
        "recipient": {
            "recipient_hash": "hash-parent-1-C",
            "recipient_name": recipient_name,
            "recipient_uei": uei,
            "parent_recipient_uei": parent_uei,
            "parent_recipient_name": parent_name,
        },
    }


@pytest.mark.parametrize("empty_parent_uei", ["", "   ", None])
def test_usaspending_empty_parent_uei_not_lookup_failed_and_parent_legal_name_resolves(empty_parent_uei):
    search_resp = httpx.Response(
        200,
        json={"results": [_usa_award_row("UNLISTED CLOUD SUB LLC")], "page_metadata": {"page": 1, "hasNext": False}},
    )
    detail_resp = httpx.Response(
        200,
        json=_usa_detail(empty_parent_uei, "AMAZON.COM, INC.", recipient_name="UNLISTED CLOUD SUB LLC"),
    )
    with patch.object(usaspending_source, "provider_request", side_effect=[search_resp, detail_resp]):
        records = usaspending_source.USASpendingSource().search_contracts(
            date_from="2026-09-15", date_to="2026-10-15"
        )

    assert len(records) == 1
    assert records[0]["recipient_identity_status"] == "native_award_verified"
    assert records[0]["parent_recipient_uei"] == ""
    assert records[0]["parent_recipient_name"] == "AMAZON.COM, INC."
    assert records.coverage["issuer_attribution"]["lookup_failures"] == 0

    candidates = GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": records}}}, "2026-10-15", {}
    )
    assert len(candidates) == 1
    assert candidates[0].ticker == "AMZN"
    assert candidates[0].journal_only is False
    attr = candidates[0].metadata["issuer_attribution"]
    assert attr["relationship"] == "parent"
    assert attr["match_method"] == "verified_legal_name_exact"
    assert attr["cik"] == "0001018724"


def test_usaspending_direct_vs_parent_legal_name_cik_conflict_runs_live():
    search_resp = httpx.Response(
        200,
        json={"results": [_usa_award_row("BOOZ ALLEN HAMILTON INC.")], "page_metadata": {"page": 1, "hasNext": False}},
    )
    detail_resp = httpx.Response(
        200,
        json=_usa_detail("", "AMAZON.COM, INC.", recipient_name="BOOZ ALLEN HAMILTON INC."),
    )
    with patch.object(usaspending_source, "provider_request", side_effect=[search_resp, detail_resp]):
        records = usaspending_source.USASpendingSource().search_contracts(
            date_from="2026-09-15", date_to="2026-10-15"
        )

    assert records[0]["recipient_identity_status"] == "native_award_verified"
    candidates = GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": records}}}, "2026-10-15", {}
    )
    assert len(candidates) == 1
    assert candidates[0].ticker == ""
    assert candidates[0].journal_only is True
    assert candidates[0].metadata["non_actionable_reason"] == "conflicting_recipient_issuer"


def test_usaspending_nonempty_invalid_parent_uei_still_fails_closed():
    search_resp = httpx.Response(
        200,
        json={"results": [_usa_award_row("AMAZON.COM, INC.")], "page_metadata": {"page": 1, "hasNext": False}},
    )
    detail_resp = httpx.Response(
        200,
        json=_usa_detail("NOT-A-VALID-UEI", "AMAZON.COM, INC."),
    )
    with patch.object(usaspending_source, "provider_request", side_effect=[search_resp, detail_resp]):
        records = usaspending_source.USASpendingSource().search_contracts(
            date_from="2026-09-15", date_to="2026-10-15"
        )

    assert records[0]["recipient_identity_status"] == "lookup_failed"
    assert records.coverage["issuer_attribution"]["lookup_failures"] == 1


# ---------------------------------------------------------------------------
# Bug #6: weather_ag interior NaN / zero Close guard
# ---------------------------------------------------------------------------


def test_weather_ag_skips_interior_nan_and_zero_close_without_leaking_nonfinite():
    dates = pd.bdate_range("2025-04-01", periods=30)
    closes_nan = [100.0 + i for i in range(30)]
    closes_nan[-21] = float("nan")  # Interior NaN exactly at -lookback
    closes_zero = [100.0 + i for i in range(30)]
    closes_zero[-21] = 0.0  # Division by zero
    closes_valid = [100.0 + i * 0.5 for i in range(30)]

    data = {
        "yfinance": {
            "prices": {
                "DBA": pd.DataFrame({"Close": closes_nan}, index=dates),
                "WEAT": pd.DataFrame({"Close": closes_zero}, index=dates),
                "CORN": pd.DataFrame({"Close": closes_valid}, index=dates),
            }
        },
        "drought_monitor": {"composite_score": 2.0, "states": {"IA": {"D2": 30}}},
    }
    strat = WeatherAgStrategy()
    candidates = strat.screen(data, dates[-1].date().isoformat(), strat.get_default_params())
    assert [c.ticker for c in candidates] == ["CORN"]
    assert math.isfinite(candidates[0].metadata["trailing_return"])


# ---------------------------------------------------------------------------
# Minor cleanups: dashboard, email_export, award_identity, finnhub, noaa,
# earnings_call, finra_query, llm_analyzer
# ---------------------------------------------------------------------------


def test_dashboard_reads_uncheckpointed_wal_and_resolves_relative_state_dir(tmp_path, monkeypatch):
    from tradingagents.strategies.state.generation_db import GenerationDB
    from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger

    rel_dir = Path("rel_state")
    abs_dir = tmp_path / rel_dir
    abs_dir.mkdir()
    db = GenerationDB.for_state_dir(abs_dir)
    # Keep a live writer connection open so WAL frames are not checkpointed away
    ledger = PortfolioLedger(db, cohort_id="horizon_30d_size_100k", initial_cash=Decimal("100000"))
    try:
        monkeypatch.setattr(data_loaders, "_REPO_ROOT", tmp_path)
        other_cwd = tmp_path / "elsewhere"
        other_cwd.mkdir()
        monkeypatch.chdir(other_cwd)

        service, ledgers = data_loaders._open_metrics_service(str(rel_dir))
        assert service is not None
        try:
            report = service.generation_report()
            assert report["metric_schema_version"] == 2
        finally:
            for item in ledgers:
                item.close()
    finally:
        ledger.close()

    assert not hasattr(data_loaders, "get_active_generations")
    empty = data_loaders.load_generation_metrics("gen_empty", str(tmp_path / "missing"))
    assert "candidate_bar_recoveries" not in empty


def test_email_export_guards_nonfinite_and_invalid_numeric_values():
    for bad in (None, float("nan"), float("inf"), float("-inf"), "bad", True):
        assert email_export._pct(bad) == "—"
        assert email_export._metric(bad) == "—"
        assert email_export._metric(bad, insufficient=True) == email_export.INSUFFICIENT_HISTORY
    assert email_export._pct(0.1234) == "+12.34%"
    assert email_export._metric(1.5) == "1.50"


def test_award_identity_shares_sha256_and_rejects_tampered_crosswalk(tmp_path):
    assert award_identity.CROSSWALK_SHA256 == CROSSWALK_SHA256
    tampered = tmp_path / "crosswalk.json"
    tampered.write_text(
        json.dumps(
            {
                "version": "tampered",
                "verified_uei_issuers": {},
                "verified_uei_no_listed_target": {},
                "verified_legal_name_issuers": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        award_identity.load_verified_crosswalk(tampered)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        load_govt_contracts_crosswalk(tampered)


def test_finnhub_source_aligns_clock_with_outer_provider_budget():
    clock = _Clock(0.0)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=["MSFT", "GOOG"], request=req)
    )
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        src = finnhub_source.FinnhubSource(api_key="k", http_client=client)
        with provider_budget("finnhub", 10.0, clock=clock, sleep=clock.sleep, limits=()):
            peers = src.fetch_supply_chain("AAPL")
    assert [p["ticker"] for p in peers] == ["MSFT", "GOOG"]
    assert not hasattr(finnhub_source, "_RATE_DELAY")
    assert "rate_delay_s" not in finnhub_source._DEFAULT_RELIABILITY


def test_noaa_budget_uses_provider_clock_and_strips_query_on_error(monkeypatch):
    clock = _Clock(0.0)
    src = noaa_yearly_source.NOAAYearlySource()
    with provider_budget("noaa", 10.0, clock=clock, sleep=clock.sleep, limits=()):
        with src._budget():
            assert current_provider_deadline("noaa") == 10.0

    class _ExplodingResp:
        status_code = 200
        headers = {"Content-Type": "text/csv"}

        def iter_bytes(self, chunk_size=None):
            raise RuntimeError("failed at https://example.test/api?token=SECRET_KEY")

        def close(self):
            pass

    monkeypatch.setattr(noaa_yearly_source, "provider_request", lambda *a, **kw: _ExplodingResp())
    monkeypatch.setattr(
        noaa_yearly_source,
        "read_bounded_response",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("err https://host/p?api_key=SECRET123")),
    )
    with provider_budget("noaa", 10.0, clock=clock, sleep=clock.sleep, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            src._download_station_csv("2026-06-01", "2026-06-10", "2026-06-10")
    diag = exc.value.partial_data.get("_diagnostics", {})
    assert "SECRET123" not in diag.get("error_message", "")


def test_earnings_call_camelcase_fallback_and_consistent_surprise_scale():
    items = [
        # Transcript row as emitted by data_acquisition (decimal eps_surprise_pct)
        {
            "symbol": "TRANS",
            "year": 2026,
            "quarter": 3,
            "eps_actual": 1.40,
            "eps_estimate": 1.00,
            "eps_surprise_pct": 0.40,
            "transcript_text": "",
        },
        # Fallback calendar row with camelCase keys (+20% surprise)
        {
            "symbol": "FALLB",
            "year": 2026,
            "quarter": 3,
            "epsActual": 1.20,
            "epsEstimate": 1.00,
        },
    ]
    ranked = prioritize_earnings_candidates(items)
    assert [r["symbol"] for r in ranked] == ["TRANS", "FALLB"]

    strat = EarningsCallStrategy()
    admitted = strat.screen(
        {"finnhub": {"transcripts": [items[0]], "earnings_calendar": [items[1]]}},
        "2026-10-15",
        {"analysis_budget": 4},
    )
    assert [c.ticker for c in admitted] == ["TRANS", "FALLB"]
    assert admitted[1].metadata["eps_actual"] == 1.20
    assert admitted[1].metadata["eps_estimate"] == 1.00
    assert admitted[1].metadata["eps_surprise_pct"] == 20.0


def test_finra_query_multibatch_dynamic_mode_uses_global_latest_settlement(monkeypatch):
    assert not hasattr(finra_query, "_symbols")
    jan20_2027 = datetime(2027, 1, 20, 12, tzinfo=timezone.utc)
    symbols = [f"S{i:03}" for i in range(101)]

    def _row(sym: str, settlement: str) -> dict:
        return {
            "symbolCode": sym,
            "settlementDate": settlement,
            "accountingYearMonthNumber": int(settlement.replace("-", "")),
            "currentShortPositionQuantity": 1000,
            "averageDailyVolumeQuantity": 500,
            "daysToCoverQuantity": 2.0,
        }

    # Batch 1 only has older 2026-12-31; Batch 2 has newer 2027-01-15
    batch1_rows = [_row(s, "2026-12-31") for s in symbols[:100]]
    batch2_rows = [_row(symbols[100], "2027-01-15")]

    responses = [batch1_rows, batch2_rows]

    def fake_httpx(method, url, **kwargs):
        rows = responses.pop(0)
        body = json.dumps(rows).encode()
        return SimpleNamespace(
            status_code=200,
            headers={
                "Content-Type": "application/json",
                "record-total": str(len(rows)),
                "record-offset": "0",
                "record-limit": str(kwargs["json"]["limit"]),
            },
            iter_content=lambda chunk_size=65536: iter([body]),
            close=lambda: None,
        )

    monkeypatch.setattr(finra_query, "httpx_request", fake_httpx)
    attempt = finra_query.new_attempt()
    with provider_budget("enrichment", 100.0, clock=lambda: 1.0, limits=()):
        values, errors = finra_query.acquire(symbols, attempt, acquired_at=jan20_2027)

    assert attempt["query_coverage"]["required_settlement_date"] == "2027-01-15"
    assert list(values) == [symbols[100]]
    assert values[symbols[100]]["date"] == "2027-01-15"
    assert len(errors) == 100


def test_llm_analyzer_removed_unused_commodity_macro_default_prompt():
    assert "commodity_macro" not in _DEFAULT_PROMPTS
