"""Regression tests for dormant data-source bugs #7, #8, #9, and #13."""
from __future__ import annotations

from datetime import date, timedelta
import io
import zipfile

import httpx
import pandas as pd
import pytest

from tradingagents.strategies import http_client
from tradingagents.strategies.data_sources import (
    enrichment_source,
    fred_source,
    noaa_yearly_source,
    request_policy,
    usda_source,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.modules.commodity_macro import _latest_value
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, WeatherAgStrategy


@pytest.fixture(autouse=True)
def _offline_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _: None)


def _ff_zip(csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("F-F_Research_Data_Factors.csv", csv_text)
    return buf.getvalue()


def _fred_row(obs_date: str, value: str, vintage: str) -> dict[str, str]:
    return {
        "date": obs_date,
        "value": value,
        "realtime_start": vintage,
        "realtime_end": vintage,
    }


def _noaa_constant_csv(start: str, end: str, *, tmax_tenths_c: int, tmin_tenths_c: int, prcp_tenths_mm: int) -> bytes:
    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(end)
    lines = ['"STATION","DATE","PRCP","PRCP_ATTRIBUTES","TMAX","TMAX_ATTRIBUTES","TMIN","TMIN_ATTRIBUTES"']
    total_days = (d1 - d0).days + 1
    for station in sorted(noaa_yearly_source.CORN_BELT_STATIONS):
        for offset in range(total_days):
            day = (d0 + timedelta(days=offset)).isoformat()
            lines.append(
                f'"{station}","{day}","{prcp_tenths_mm}",",,1,2400","{tmax_tenths_c}",",,1","{tmin_tenths_c}",",,1"'
            )
    return ("\n".join(lines) + "\n").encode("utf-8")


class _CSVStreamResponse:
    status_code = 200

    def __init__(self, body: bytes) -> None:
        self._body = body
        self.headers = {"Content-Length": str(len(body))}

    def iter_content(self, chunk_size: int):
        yield self._body

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Bug #7: FRED unsorted observations & explicit '.' bond-holiday placeholders
# ---------------------------------------------------------------------------


def test_fred_out_of_order_observations_with_dot_are_sorted_ascending(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "count": 4,
        "offset": 0,
        "limit": 100000,
        "observations": [
            _fred_row("2026-11-25", "3.14", "2026-12-01"),
            _fred_row("2026-11-30", "3.21", "2026-12-01"),
            _fred_row("2026-11-27", "3.18", "2026-12-01"),
            _fred_row("2026-11-26", ".", "2026-12-01"),
        ],
    }
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=payload))

    series = fred_source.FREDSource("offline").fetch_series(
        "DCOILWTICO", "2026-11-24", "2026-12-01", as_of="2026-12-01"
    )
    assert series.index.is_monotonic_increasing
    assert [ts.date().isoformat() for ts in series.index] == [
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
        "2026-11-30",
    ]
    assert series.isna().tolist() == [False, True, False, False]
    assert series.iloc[-1] == pytest.approx(3.21)
    assert [r["observation_date"] for r in series.attrs["observation_records"]] == [
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
        "2026-11-30",
    ]
    assert series.attrs["observation_records"][1]["value"] is None


@pytest.mark.parametrize(
    ("series_id", "prior_day", "holiday"),
    [
        ("BAMLH0A0HYM2", "2027-10-08", "2027-10-11"),  # Columbus Day (XNYS open, bond market closed)
        ("T10Y2Y", "2027-11-10", "2027-11-11"),        # Veterans Day (XNYS open, bond market closed)
    ],
)
def test_fred_explicit_trailing_bond_holiday_dot_succeeds_and_preserves_missingness(
    monkeypatch: pytest.MonkeyPatch,
    series_id: str,
    prior_day: str,
    holiday: str,
) -> None:
    payload = {
        "count": 2,
        "offset": 0,
        "limit": 100000,
        "observations": [
            _fred_row(prior_day, "3.45", holiday),
            _fred_row(holiday, ".", holiday),
        ],
    }
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=payload))

    src = fred_source.FREDSource("offline")
    series = src.fetch_series(series_id, prior_day, holiday, as_of=holiday)
    assert len(series) == 2
    assert series.iloc[0] == pytest.approx(3.45)
    assert pd.isna(series.iloc[-1])
    assert series.attrs["observation_records"][-1]["value"] is None
    assert _latest_value(series) == pytest.approx(3.45)
    assert src._cache  # Healthy holiday placeholder series is cached


def test_fred_credit_spreads_batch_survives_columbus_day_trailing_dot(monkeypatch: pytest.MonkeyPatch) -> None:
    def _handle(_method: str, _url: str, **kwargs):
        sid = kwargs["params"]["series_id"]
        val = "3.40" if sid == "BAMLH0A0HYM2" else "1.15"
        payload = {
            "count": 2,
            "offset": 0,
            "limit": 100000,
            "observations": [
                _fred_row("2027-10-11", ".", "2027-10-11"),
                _fred_row("2027-10-08", val, "2027-10-11"),
            ],
        }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(http_client, "httpx_request", _handle)
    spreads = fred_source.FREDSource("offline").fetch_credit_spreads(
        "2027-10-01", "2027-10-11", as_of="2027-10-11"
    )
    assert set(spreads) == {"BAMLH0A0HYM2", "BAMLC0A4CBBB"}
    assert _latest_value(spreads["BAMLH0A0HYM2"]) == pytest.approx(3.40)
    assert _latest_value(spreads["BAMLC0A4CBBB"]) == pytest.approx(1.15)


@pytest.mark.parametrize("bad_values", [["."], [".", "."], ["3.45", "NaN"], ["3.45", "inf"], ["3.45", "bad"]])
def test_fred_all_dots_or_malformed_values_still_fail_closed(
    monkeypatch: pytest.MonkeyPatch, bad_values: list[str]
) -> None:
    dates = ["2027-10-08", "2027-10-11"][: len(bad_values)]
    payload = {
        "count": len(bad_values),
        "offset": 0,
        "limit": 100000,
        "observations": [_fred_row(d, v, "2027-10-11") for d, v in zip(dates, bad_values)],
    }
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=payload))

    src = fred_source.FREDSource("offline")
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-11", as_of="2027-10-11")
    assert exc.value.reason_code == "invalid_response"
    assert not src._cache


def test_fred_unverified_trailing_nan_without_dot_record_still_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    series = pd.Series([4.0, float("nan")], index=pd.to_datetime(["2026-10-02", "2026-10-05"]))
    monkeypatch.setattr(fred_source.FREDSource, "_get_series", lambda *_a, **_kw: series.copy())

    src = fred_source.FREDSource("offline")
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_series("UNRATE", "2026-10-01", "2026-10-06")
    assert exc.value.reason_code == "invalid_response"
    assert exc.value.partial_data["UNRATE"].tolist() == [4.0]
    assert not src._cache


def test_fred_trailing_dot_cap_allows_three_and_rejects_four(monkeypatch: pytest.MonkeyPatch) -> None:
    def _payload(dot_count: int) -> dict[str, object]:
        rows = [_fred_row("2027-10-08", "3.45", "2027-10-15")]
        for i in range(dot_count):
            day = (date(2027, 10, 11) + timedelta(days=i)).isoformat()
            rows.append(_fred_row(day, ".", "2027-10-15"))
        return {"count": len(rows), "offset": 0, "limit": 100000, "observations": rows}

    # 3 consecutive trailing '.' rows still pass (<= cap)
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=_payload(3)))
    src = fred_source.FREDSource("offline")
    ok = src.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-15", as_of="2027-10-15")
    assert len(ok) == 4
    assert _latest_value(ok) == pytest.approx(3.45)

    # 4 consecutive trailing '.' rows fail closed (stale / discontinued series)
    src.clear_cache()
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: httpx.Response(200, json=_payload(4)))
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_series("BAMLH0A0HYM2", "2027-10-08", "2027-10-15", as_of="2027-10-15")
    assert exc.value.reason_code == "invalid_response"
    assert exc.value.partial_data["BAMLH0A0HYM2"].tolist() == [3.45]
    assert not src._cache


# ---------------------------------------------------------------------------
# Bug #8: Ken French missing-data sentinels (-99.99 / -999 / -999.0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sentinel", ["-99.99", "-99.990", "-999", "-999.0", "-999.99"])
def test_ken_french_latest_month_sentinel_rejected_never_emits_return(
    monkeypatch: pytest.MonkeyPatch, sentinel: str
) -> None:
    csv_body = (
        "This file was created by CMPT\n"
        ",Mkt-RF,SMB,HML,RF\n"
        "202608,  2.00, -0.10,  0.30,  0.42\n"
        f"202609, {sentinel},  0.15,  0.10,  0.41\n"
        "\n"
        " Annual Factors: January-December \n"
        "2025, 12.40,  0.85, -0.95,  4.50\n"
    )
    zip_bytes = _ff_zip(csv_body)

    with pytest.raises(SourceFetchError) as exc:
        enrichment_source._parse_ken_french_zip(
            zip_bytes, model="3", acquired_at="2026-12-01T00:00:00+00:00"
        )
    assert exc.value.reason_code == "invalid_response"

    monkeypatch.setattr(enrichment_source, "acquisition_time", lambda: "2026-12-01T00:00:00+00:00")
    monkeypatch.setattr(
        http_client,
        "httpx_request",
        lambda *_a, **_kw: httpx.Response(200, content=zip_bytes, headers={"Content-Length": str(len(zip_bytes))}),
    )
    src = enrichment_source.EnrichmentSource()
    res = src.fetch_fama_french("3")
    assert res["status"] == "unavailable"
    assert res["reason_code"] == "invalid_response"
    assert "factors" not in res
    assert not src._cache


def test_ken_french_historical_sentinel_row_masked_without_polluting_history() -> None:
    csv_body = (
        ",Mkt-RF,SMB,HML,RF\n"
        "202607,  1.20,  0.10, -0.20,  0.40\n"
        "202608, -99.99, 0.15, -999,   0.41\n"
        "202609,  1.80, -0.05,  0.25,  0.42\n"
    )
    parsed = enrichment_source._parse_ken_french_zip(
        _ff_zip(csv_body), model="3", acquired_at="2026-12-01T00:00:00+00:00"
    )
    assert parsed["factors"]["observation_date"] == "2026-09-30"
    assert parsed["factors"]["Mkt-RF"] == pytest.approx(0.018)
    assert list(parsed["history"]) == ["2026-07-31", "2026-09-30"]
    assert "2026-08-31" not in parsed["history"]


def test_ken_french_only_sentinel_monthly_rows_stops_before_annual_and_fails() -> None:
    csv_body = (
        ",Mkt-RF,SMB,HML,RF\n"
        "202609, -99.99, -999.0, 0.10, 0.41\n"
        "\n"
        "202501, 1.00, 0.10, 0.20, 0.30\n"
    )
    with pytest.raises(SourceFetchError) as exc:
        enrichment_source._parse_ken_french_zip(
            _ff_zip(csv_body), model="3", acquired_at="2026-12-01T00:00:00+00:00"
        )
    assert exc.value.reason_code == "invalid_response"


def test_ken_french_malformed_value_in_sentinel_row_still_fails_as_invalid() -> None:
    csv_body = (
        ",Mkt-RF,SMB,HML,RF\n"
        "202608, -99.99, badnum, 0.10, 0.41\n"
        "202609,  1.80, -0.05,  0.25, 0.42\n"
    )
    with pytest.raises(SourceFetchError) as exc:
        enrichment_source._parse_ken_french_zip(
            _ff_zip(csv_body), model="3", acquired_at="2026-12-01T00:00:00+00:00"
        )
    assert exc.value.reason_code == "invalid_response"


# ---------------------------------------------------------------------------
# Bug #9: NOAA date-weighted monthly Corn Belt normals across Mar -> Apr
# ---------------------------------------------------------------------------


def test_noaa_window_climate_normals_date_weighting() -> None:
    # Pure March window
    mar_t, mar_p = noaa_yearly_source.window_climate_normals(date(2027, 3, 2), date(2027, 3, 31))
    assert (mar_t, mar_p) == pytest.approx(noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[3])

    # 29 days March + 1 day April (Apr 2 with 1-day GHCNd lag)
    t_apr1, p_apr1 = noaa_yearly_source.window_climate_normals(date(2027, 3, 3), date(2027, 4, 1))
    m3_t, m3_p = noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[3]
    m4_t, m4_p = noaa_yearly_source.CORN_BELT_MONTHLY_NORMALS[4]
    assert t_apr1 == pytest.approx((29 * m3_t + 1 * m4_t) / 30)
    assert p_apr1 == pytest.approx((29 * m3_p + 1 * m4_p) / 30)


def test_noaa_apr1_to_apr2_normal_spring_weather_no_cliff_or_false_precip_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Constant normal early-spring weather: 89 tenths C = 48.02F; 20 tenths mm = 0.0787 in/day
    # 1-day GHCNd lag: data ends on reference - 1 day.
    csv_apr1 = _noaa_constant_csv("2027-02-24", "2027-03-31", tmax_tenths_c=89, tmin_tenths_c=10, prcp_tenths_mm=20)
    csv_apr2 = _noaa_constant_csv("2027-02-25", "2027-04-01", tmax_tenths_c=89, tmin_tenths_c=10, prcp_tenths_mm=20)

    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2027-04-01")
    monkeypatch.setattr(noaa_yearly_source, "_yearly_http_get", lambda *_a, **_kw: _CSVStreamResponse(csv_apr1))
    summary_apr1 = noaa_yearly_source.NOAAYearlySource().fetch_ag_weather_summary("2027-04-01", lookback_days=30)

    monkeypatch.setattr(noaa_yearly_source, "current_vintage_date", lambda: "2027-04-02")
    monkeypatch.setattr(noaa_yearly_source, "_yearly_http_get", lambda *_a, **_kw: _CSVStreamResponse(csv_apr2))
    summary_apr2 = noaa_yearly_source.NOAAYearlySource().fetch_ag_weather_summary("2027-04-02", lookback_days=30)

    assert summary_apr1["observation_lag_days"] == 1
    assert summary_apr1["end_date"] == "2027-03-31"
    assert summary_apr2["observation_lag_days"] == 1
    assert summary_apr2["end_date"] == "2027-04-01"
    assert summary_apr2["in_growing_season"] is True

    # Smooth 1-day shift instead of binary -37.0F / -33.3% cliff.
    assert abs(summary_apr2["avg_temp_anomaly_f"] - summary_apr1["avg_temp_anomaly_f"]) < 1.0
    assert abs(summary_apr2["precip_deficit_pct"] - summary_apr1["precip_deficit_pct"]) < 3.0
    assert abs(summary_apr2["avg_temp_anomaly_f"]) < 2.0
    assert summary_apr2["precip_deficit_pct"] > -10.0

    # End-to-end WeatherAgStrategy must NOT fire a false precip deficit signal on normal weather.
    dates = pd.bdate_range("2027-01-15", periods=55)
    prices = {tk: pd.DataFrame({"Close": [100.0 + i * 0.5 for i in range(55)]}, index=dates) for tk in AG_TICKERS_FULL.values()}
    strat = WeatherAgStrategy()
    candidates = strat.screen(
        {
            "yfinance": {"prices": prices},
            "noaa": summary_apr2,
            "drought_monitor": {"composite_score": 0.1, "states": {}},
        },
        "2027-04-02",
        strat.get_default_params(),
    )
    assert candidates == []


# ---------------------------------------------------------------------------
# Bug #13: USDASource._dispatch_crop_progress winter-wheat Nov reporting year
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("session_date", "week_ending"),
    [
        ("2026-11-15", "2026-11-15"),
        ("2026-11-27", "2026-11-22"),
        ("2026-11-30", "2026-11-29"),
    ],
)
@pytest.mark.parametrize("pass_as_of", [True, False])
def test_usda_dispatch_defaults_november_wheat_to_next_reporting_year(
    monkeypatch: pytest.MonkeyPatch, session_date: str, week_ending: str, pass_as_of: bool
) -> None:
    monkeypatch.setattr(usda_source, "current_session_date", lambda: session_date)
    monkeypatch.setattr(usda_source, "acquisition_time", lambda: f"{session_date}T18:00:00+00:00")
    queried_years: list[str] = []

    def _handle(_method: str, _url: str, **kwargs):
        params = kwargs["params"]
        queried_years.append(params["year"])
        rows = []
        for state in usda_source.WHEAT_CLASS_STATES["WINTER"]:
            rows.extend(
                [
                    {
                        "commodity_desc": "WHEAT",
                        "year": params["year"],
                        "class_desc": "WINTER",
                        "state_alpha": state,
                        "week_ending": week_ending,
                        "unit_desc": "PCT GOOD",
                        "Value": "50",
                    },
                    {
                        "commodity_desc": "WHEAT",
                        "year": params["year"],
                        "class_desc": "WINTER",
                        "state_alpha": state,
                        "week_ending": week_ending,
                        "unit_desc": "PCT EXCELLENT",
                        "Value": "10",
                    },
                ]
            )
        return httpx.Response(200, json={"data": rows})

    monkeypatch.setattr(http_client, "httpx_request", _handle)

    req: dict[str, object] = {"method": "crop_progress", "commodity": "WHEAT"}
    if pass_as_of:
        req["as_of"] = session_date
    result = usda_source.USDASource(api_key="test-key").fetch(req)

    assert "error" not in result
    assert queried_years == ["2027"]
    assert result["coverage"]["requested_reporting_year"] == 2027
    assert result["coverage"]["reporting_year"] == 2027
    assert result["coverage"]["complete"] is True
    assert result["count"] == len(usda_source.WHEAT_CLASS_STATES["WINTER"])


def test_usda_dispatch_defaults_other_crops_and_respects_explicit_year(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usda_source, "current_session_date", lambda: "2026-11-20")
    monkeypatch.setattr(usda_source, "acquisition_time", lambda: "2026-11-20T18:00:00+00:00")
    seen: list[tuple[str, str]] = []

    def _handle(_method: str, _url: str, **kwargs):
        params = kwargs["params"]
        seen.append((params["commodity_desc"], params["year"]))
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(http_client, "httpx_request", _handle)
    src = usda_source.USDASource(api_key="test-key")

    # CORN in Nov stays in calendar year 2026 (off-season, empty list valid)
    corn_res = src.fetch({"method": "crop_progress", "commodity": "CORN", "as_of": "2026-11-20"})
    assert "error" not in corn_res
    assert seen[-1] == ("CORN", "2026")

    # Explicit year override is honored verbatim
    explicit_res = src.fetch({"method": "crop_progress", "commodity": "WHEAT", "year": 2026, "as_of": "2026-11-20"})
    assert "error" not in explicit_res
    assert seen[-1] == ("WHEAT", "2026")

    # Empty-string year falls back to condition_scope reporting_year (2027 for Nov WHEAT)
    src.clear_cache()
    empty_year_res = src.fetch({"method": "crop_progress", "commodity": "CORN", "year": "", "as_of": "2026-11-20"})
    assert "error" not in empty_year_res
    assert seen[-1] == ("CORN", "2026")
    wheat_empty_year = src.fetch({"method": "crop_progress", "commodity": "WHEAT", "year": "", "as_of": "2026-11-20"})
    assert seen[-1] == ("WHEAT", "2027")
    assert wheat_empty_year["coverage"]["requested_reporting_year"] == 2027
