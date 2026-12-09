"""Live read-only schema-drift and source-health contract tests.

Skipped in normal offline pytest runs. Invoke explicitly with: ``pytest -m live``.
Loads allowlisted secrets from ``.env`` when present (never prints values).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
import httpx
import pandas as pd
import pytest

from tests.conftest import REPO_ROOT
from tradingagents.cli import _load_secret_dotenv
from tradingagents.strategies.config import read_generation_config_bytes
from tradingagents.strategies.data_sources import (
    cftc_source,
    drought_monitor_source,
    enrichment_source,
    finnhub_source,
    finra_query,
    fred_source,
    prediction_markets,
    sec_issuer_crosswalk,
    usaspending_source,
)
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    probe_live_sources,
)
from tradingagents.strategies.orchestration.trading_calendar import latest_completed_session

pytestmark = pytest.mark.live

FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "real_payloads"
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


def _load_fixture_json(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module", autouse=True)
def _load_dotenv_secrets() -> None:
    """Safely load allowlisted secrets from repo ``.env`` without logging values."""
    _load_secret_dotenv(REPO_ROOT)
    env_path = REPO_ROOT / ".env"
    if env_path.is_file():
        sec_ua = dotenv_values(env_path).get("EVENTEDGE_SEC_USER_AGENT")
        if sec_ua and str(sec_ua).strip() and "EVENTEDGE_SEC_USER_AGENT" not in os.environ:
            os.environ["EVENTEDGE_SEC_USER_AGENT"] = str(sec_ua).strip()


def test_probe_live_sources_tier1_and_tier2_ok() -> None:
    """Verify ``probe_live_sources()`` succeeds across Tier-1 and Tier-2 sources."""
    _, cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE)
    result = probe_live_sources(cfg, include_gemini=False, timeout_s=30.0)
    assert isinstance(result, dict)
    assert result["probe_live"] is True
    assert result["ok"] is True, f"probe_live_sources failed: {result.get('failed')} ({result})"
    assert result["failed"] == []
    assert set(result["tier1"]) == {"alpaca_sip", "yfinance_actions_benchmarks"}
    for bucket in (result["tier1"], result["tier2"]):
        for name, entry in bucket.items():
            assert entry.get("ok") is True, f"{name}: {entry}"
            assert isinstance(entry.get("elapsed_s"), (int, float))


def test_live_cftc_72hh_3qpy_schema_contract() -> None:
    """Verify live CFTC Socrata ``72hh-3qpy.json`` keys, types, and COT parser."""
    fixture_rows = _load_fixture_json("cftc_72hh_3qpy_all5.json")
    expected_keys = set(fixture_rows[0].keys())
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            "https://publicreporting.cftc.gov/resource/72hh-3qpy.json",
            params={"$limit": "5", "$order": "report_date_as_yyyy_mm_dd DESC"},
        )
    assert resp.status_code == 200
    rows = resp.json()
    assert isinstance(rows, list) and rows
    for row in rows:
        assert isinstance(row, dict)
        assert expected_keys <= set(row.keys())
        assert isinstance(row["market_and_exchange_names"], str)
        assert isinstance(row["report_date_as_yyyy_mm_dd"], str)
        assert float(row["m_money_positions_long_all"]) >= 0.0
        assert float(row["m_money_positions_short_all"]) >= 0.0

    cot = cftc_source.CFTCSource().fetch(
        {"method": "cot_positioning", "commodities": ["gold", "crude_oil"], "lookback_weeks": 52}
    )
    assert "error" not in cot, cot
    for key in ("gold", "crude_oil"):
        assert 0.0 <= cot[key]["percentile"] <= 1.0
        assert isinstance(cot[key]["net_position"], float) and math.isfinite(cot[key]["net_position"])


def test_live_usdm_camelcase_schema_contract() -> None:
    """Verify live USDM returns camelCase categorical keys matching fixture contract."""
    fixture_row = _load_fixture_json("drought_monitor_categorical.json")["categorical"][0]
    expected_keys = {"stateAbbreviation", "mapDate", "statisticFormatID", "none", "d0", "d1", "d2", "d3", "d4"}
    assert expected_keys <= set(fixture_row.keys())

    today = date.today()
    start = (today - timedelta(days=21)).strftime("%-m/%-d/%Y")
    end = today.strftime("%-m/%-d/%Y")
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            drought_monitor_source.BASE_URL,
            params={"aoi": drought_monitor_source.STATE_FIPS["IA"], "startdate": start, "enddate": end, "statisticsType": "2"},
            headers={"Accept": "application/json"},
        )
    assert resp.status_code == 200
    payload = resp.json()
    assert isinstance(payload, list) and payload
    sample = payload[-1]
    assert isinstance(sample, dict)
    assert expected_keys <= set(sample.keys())
    assert sample["stateAbbreviation"] == "IA"
    assert int(sample["statisticFormatID"]) == 2
    for col in ("none", "d0", "d1", "d2", "d3", "d4"):
        assert isinstance(sample[col], (int, float))

    parsed = drought_monitor_source.DroughtMonitorSource().fetch_drought_severity(["IA"])
    assert "IA" in parsed and parsed["IA"]["statistics_type"] == "categorical"


def test_live_usaspending_search_schema_contract() -> None:
    """Verify live USASpending award search pagination and contract row schema."""
    fixture_row = _load_fixture_json("usaspending_search_mixed.json")["results"][0]
    required_wire_keys = {
        "Award ID",
        "Recipient Name",
        "Recipient UEI",
        "Award Amount",
        "Awarding Agency",
        "Base Obligation Date",
        "Start Date",
        "Last Modified Date",
        "generated_internal_id",
    }
    assert required_wire_keys <= set(fixture_row.keys())

    end = date.today()
    start = end - timedelta(days=30)
    body = {
        "fields": list(required_wire_keys),
        "filters": {
            "award_type_codes": ["A", "B", "C", "D"],
            "time_period": [{"start_date": start.isoformat(), "end_date": end.isoformat()}],
            "award_amounts": [{"lower_bound": 50_000_000}],
        },
        "limit": 5,
        "page": 1,
        "sort": "Award Amount",
        "order": "desc",
    }
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(f"{usaspending_source.BASE_URL}search/spending_by_award/", json=body)
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, dict)
    assert isinstance(data.get("results"), list)
    assert isinstance(data.get("page_metadata"), dict)
    assert isinstance(data["page_metadata"].get("hasNext"), bool)
    if data["results"]:
        row = data["results"][0]
        assert isinstance(row, dict)
        assert required_wire_keys <= set(row.keys())
        assert isinstance(row["Award ID"], str)
        assert isinstance(row["Award Amount"], (int, float))

    contracts = usaspending_source.USASpendingSource().get_recent_large_contracts(
        min_amount=50_000_000, days_back=14, max_pages=1, max_detail_lookups=0, budget_seconds=20.0
    )
    assert isinstance(contracts, list)


def test_live_finra_short_interest_schema_contract() -> None:
    """Verify live FINRA consolidated short-interest headers, row schema, and adapter."""
    fixture = _load_fixture_json("finra_short_interest_post.json")
    expected_headers = {k.lower() for k in ("Record-Total", "Record-Offset", "Record-Limit")}
    expected_row_keys = {
        "symbolCode",
        "settlementDate",
        "accountingYearMonthNumber",
        "currentShortPositionQuantity",
        "averageDailyVolumeQuantity",
    }
    assert expected_row_keys <= set(fixture["rows"][0].keys())

    cutoff = (date.today() - timedelta(days=60)).isoformat()
    req_body = {
        "limit": 5,
        "compareFilters": [{"fieldName": "settlementDate", "fieldValue": cutoff, "compareType": "GTE"}],
        "domainFilters": [{"fieldName": "symbolCode", "values": ["AAPL"]}],
    }
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            finra_query.ENDPOINT,
            json=req_body,
            headers={"Accept": "application/json", "User-Agent": "EventEdge-FINRA-query/1"},
        )
    assert resp.status_code == 200
    lower_headers = {k.lower(): v for k, v in resp.headers.items()}
    assert expected_headers <= set(lower_headers.keys())
    rows = resp.json()
    assert isinstance(rows, list) and rows
    assert expected_row_keys <= set(rows[0].keys())
    assert isinstance(rows[0]["accountingYearMonthNumber"], int)

    batch = enrichment_source.EnrichmentSource().fetch_short_interest(["AAPL", "MSFT"])
    assert batch["errors"] == {}, batch
    for sym in ("AAPL", "MSFT"):
        entry = batch["short_interest"][sym]
        assert isinstance(entry["short_interest"], float) and entry["short_interest"] >= 0.0
        assert isinstance(entry["date"], str)


def test_live_ken_french_factors_schema_contract() -> None:
    """Verify live Dartmouth Ken French 3-factor ZIP parses cleanly without sentinels."""
    res = enrichment_source.EnrichmentSource().fetch_fama_french("3")
    assert "error" not in res and res.get("status") != "unavailable", res
    factors = res["factors"]
    for col in ("Mkt-RF", "SMB", "HML", "RF"):
        assert isinstance(factors[col], float) and math.isfinite(factors[col])
    assert factors["frequency"] == "monthly"
    assert isinstance(factors["observation_date"], str)
    assert isinstance(res["history"], dict) and len(res["history"]) >= 1


def test_live_sec_company_tickers_schema_contract() -> None:
    """Verify live SEC ``company_tickers.json`` returns expected cik_str/ticker/title records."""
    ua = os.environ.get("EVENTEDGE_SEC_USER_AGENT") or "EventEdge-LiveSchemaCheck/1.0 (schema-check@eventedge.invalid)"
    payload = sec_issuer_crosswalk.fetch_sec_company_tickers(user_agent=ua, timeout=20.0)
    assert isinstance(payload, dict) and len(payload) > 1000
    sample = next(iter(payload.values()))
    assert {"cik_str", "ticker", "title"} <= set(sample.keys())
    assert isinstance(sample["cik_str"], (int, str)) and not isinstance(sample["cik_str"], bool)
    assert isinstance(sample["ticker"], str) and isinstance(sample["title"], str)
    tickers = {str(row.get("ticker", "")).upper() for row in payload.values() if isinstance(row, dict)}
    assert {"AAPL", "NVDA"} <= tickers


def test_live_kalshi_markets_schema_contract() -> None:
    """Verify live Kalshi public market endpoint keys and parser contract."""
    fixture_market = _load_fixture_json("kalshi_markets_unfiltered.json")["markets"][2]
    required_wire_keys = {"ticker", "status", "market_type", "title"}
    assert required_wire_keys <= set(fixture_market.keys())

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(prediction_markets.KALSHI_MARKETS_URL, params={"limit": "20", "status": "open"})
    assert resp.status_code == 200
    raw = resp.json()
    assert isinstance(raw, dict) and isinstance(raw.get("markets"), list)
    assert "cursor" in raw
    if raw["markets"]:
        assert required_wire_keys <= set(raw["markets"][0].keys())

    batch = prediction_markets.fetch_kalshi_markets(max_pages=1)
    assert batch.errors == (), batch.errors


def test_live_polymarket_gamma_and_clob_schema_contract() -> None:
    """Verify live Polymarket Gamma + CLOB public schemas and parser contract."""
    fixture_pm = _load_fixture_json("polymarket_gamma_and_clob.json")
    required_gamma_keys = {"id", "question", "outcomes", "outcomePrices", "clobTokenIds"}
    assert required_gamma_keys <= set(fixture_pm["gamma_markets"][0].keys())

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            prediction_markets.POLYMARKET_GAMMA_MARKETS_URL,
            params={"active": "true", "closed": "false", "limit": "10"},
        )
    assert resp.status_code == 200
    markets = resp.json()
    assert isinstance(markets, list) and markets
    assert required_gamma_keys <= set(markets[0].keys())

    batch = prediction_markets.fetch_polymarket_markets(max_pages=1, enrich_clob=True, filter_mapped_only=False)
    assert batch.errors == (), batch.errors
    assert len(batch.quotes) > 0
    for quote in batch.quotes[:10]:
        assert quote.venue == "polymarket"
        assert 0.0 <= quote.yes_mid <= 1.0


def test_live_alpaca_sip_bar_optional_contract() -> None:
    """Verify live Alpaca SIP SPY daily bar when Alpaca credentials exist."""
    if not (os.environ.get("ALPACA_API_KEY") and os.environ.get("ALPACA_SECRET_KEY")):
        pytest.skip("ALPACA_API_KEY / ALPACA_SECRET_KEY not configured")
    session = latest_completed_session(datetime.now(timezone.utc) - timedelta(minutes=15))
    res = AlpacaHistoricalSIPSource().fetch_daily_bar("SPY", session)
    assert res.failure is None and res.bar is not None, res
    assert res.bar.close > 0


def test_live_finnhub_optional_contract() -> None:
    """Verify live Finnhub earnings schema when ``FINNHUB_API_KEY`` exists."""
    if not os.environ.get("FINNHUB_API_KEY"):
        pytest.skip("FINNHUB_API_KEY not configured")
    fixture_cal = _load_fixture_json("finnhub_earnings_news_peers.json")["earnings_calendar"]["earningsCalendar"][0]
    assert {"symbol", "date", "epsActual", "epsEstimate"} <= set(fixture_cal.keys())

    end = date.today()
    start = end - timedelta(days=7)
    rows = finnhub_source.FinnhubSource().fetch_recent_earnings(start.isoformat(), end.isoformat())
    assert isinstance(rows, list)
    for row in rows[:5]:
        assert {"symbol", "date", "epsActual"} <= set(row.keys())


def test_live_fred_optional_contract() -> None:
    """Verify live FRED series schema when ``FRED_API_KEY`` exists."""
    if not os.environ.get("FRED_API_KEY"):
        pytest.skip("FRED_API_KEY not configured")
    end = date.today()
    start = end - timedelta(days=30)
    series = fred_source.FREDSource().fetch_series("BAMLH0A0HYM2", start.isoformat(), end.isoformat())
    assert isinstance(series, pd.Series) and not series.empty
    assert isinstance(series.attrs.get("observation_records"), list)


def test_live_usda_optional_contract() -> None:
    """Verify live USDA NASS acquisition (active or off-season) when ``USDA_NASS_API_KEY`` exists."""
    if not os.environ.get("USDA_NASS_API_KEY"):
        pytest.skip("USDA_NASS_API_KEY not configured")
    today_str = date.today().isoformat()
    payload = DataAcquisitionService({}).fetch_usda_data(today_str, vintage_as_of=today_str)
    assert isinstance(payload, dict) and "error" not in payload, payload
    assert payload.get("off_season_skipped") is True or "crop_progress" in payload
