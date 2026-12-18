"""Tests for USASpending date normalization, staging regression, and detail timeout budget."""
from __future__ import annotations

from datetime import date, datetime
import time
from unittest.mock import patch

import httpx
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import current_provider_deadline
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource, _normalize_award_date
from tradingagents.strategies.event_identity import canonical_event_key, canonical_observation_time
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy

API_ROW = {
    "Award ID": "AWARD-1", "generated_internal_id": "CONT_AWD_AWARD-1_9700_PARENT_9700", "internal_id": 123,
    "Base Obligation Date": "2026-07-07", "Recipient Name": "LOCKHEED MARTIN CORP", "Recipient UEI": "H7PNSVNN5827",
    "Award Amount": 250_000_000, "Awarding Agency": "DEFENSE, DEPARTMENT OF",
    "Start Date": "2026-07-01 00:00:00", "Last Modified Date": "2026-07-07 17:57:06", "Description": "test award",
}


def _api_response(rows):
    return httpx.Response(200, json={"results": rows, "page_metadata": {"page": 1, "hasNext": False}})


@pytest.fixture(autouse=True)
def offline_request_policy(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _: None)


def test_award_date_normalization_search_and_staging_regression():
    for raw, exp in (
        ("2026-08-05 10:11:25", "2026-08-05"), ("2026-08-05T10:11:25", "2026-08-05"), ("2026-08-05", "2026-08-05"),
        (datetime(2026, 8, 5, 10, 11, 25), "2026-08-05"), (date(2026, 8, 5), "2026-08-05"),
        ("  2026-08-05 10:11:25  ", "2026-08-05"), ("", ""), ("08/05/2026", ""), (None, ""),
    ):
        assert _normalize_award_date(raw) == exp

    src = USASpendingSource()
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _api_response([API_ROW])):
        res = src.search_contracts(min_amount=10_000_000, date_from="2026-07-01", date_to="2026-08-06")
        recent = src.get_recent_large_contracts(min_amount=50_000_000, days_back=30, as_of="2026-08-06")
    assert len(res) == 1 and res[0]["last_modified_date"] == "2026-07-07" and res[0]["start_date"] == "2026-07-01" and res[0]["award_id"] == "AWARD-1" and res[0]["recipient_name"] == "LOCKHEED MARTIN CORP"
    assert recent[0]["last_modified_date"] == "2026-07-07" and not hasattr(src, "_cache")

    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=lambda *a, **kw: _api_response([{"Award ID": "AWARD-2", "Recipient Name": "BOEING CO"}])), pytest.raises(SourceFetchError, match="invalid_response"):
        src.search_contracts()

    strat = GovtContractsStrategy()
    cands = strat.screen({"usaspending": {"data": {"contracts": recent}}}, "2026-08-06", strat.get_default_params())
    assert cands
    for c in cands:
        assert canonical_observation_time("govt_contracts", c.metadata).tzinfo is not None
        assert canonical_event_key("govt_contracts", c.ticker, c.metadata, date(2026, 8, 6))

    with pytest.raises(ValueError, match="timezone awareness"):
        canonical_observation_time("govt_contracts", {"source": "usaspending", "award_id": "AWARD-1", "last_modified_date": "2026-07-07 17:57:06"})


def test_standalone_budget_and_detail_timeout_skip_resolved_ueis():
    unresolved = {**API_ROW, "Award ID": "AWARD-UNRESOLVED", "generated_internal_id": "CONT_AWD_AWARD-UNRESOLVED_9700_NONE_NONE", "internal_id": 456, "Recipient Name": "PRIVATE CONTRACTOR INC", "Recipient UEI": "ZZZZ9999ZZZZ"}
    rem, timeouts, urls = [], [], []
    def _req(method, url, **kw):
        if method.upper() == "POST":
            dl = current_provider_deadline("usaspending"); assert dl is not None
            rem.append(dl - time.monotonic()); return _api_response([API_ROW, unresolved])
        urls.append(url); timeouts.append(kw.get("timeout"))
        return httpx.Response(200, content=b'{"generated_unique_award_id":"CONT_AWD_AWARD-UNRESOLVED_9700_NONE_NONE","id":456,"recipient":{"recipient_uei":"ZZZZ9999ZZZZ","parent_recipient_uei":"ZZZZ9999ZZZZ"}}')
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=_req):
        results = USASpendingSource().search_contracts(date_from="2026-07-01", date_to="2026-08-06")
    assert len(results) == 2 and rem and rem[0] >= 90.0 and len(urls) == 1 and "AWARD-UNRESOLVED" in urls[0] and timeouts[0] is not None and 15.0 < timeouts[0] <= 30.0
