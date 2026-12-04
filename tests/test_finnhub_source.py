"""Deterministic tests for FinnhubSource reliability.

The free tier (60/min) can return 429 mid-burst during the full multi-source
fetch, which the source previously swallowed as [] — silencing supply_chain.
The earnings calendar and company-peers endpoints can also be slow. All tests
here use a fake requests session; no network or credentials are used.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import MagicMock

import httpx
import pytest
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError

from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class _FakeClient(httpx.Client):
    """Deterministic httpx.Client seam recording request start times."""

    def __init__(self, effects: list[object], clock: _FakeClock | None = None) -> None:
        self.effects = list(effects)
        self.clock = clock
        self.calls: list[dict] = []

        def handle(request: httpx.Request) -> httpx.Response:
            timeout_ext = request.extensions.get("timeout", {})
            timeout = (timeout_ext.get("connect"), timeout_ext.get("read"))
            params = dict(request.url.params)
            url = str(request.url).split("?", 1)[0]
            self.calls.append({
                "url": url,
                "params": params,
                "timeout": timeout,
                "started_at": self.clock.now if self.clock is not None else None,
            })
            effect = self.effects.pop(0)
            if callable(effect):
                effect = effect(url, {"params": params, "timeout": timeout})
            if isinstance(effect, BaseException):
                raise effect
            if isinstance(effect, httpx.Response):
                return effect
            return httpx.Response(
                200,
                content=json.dumps(effect).encode("utf-8"),
                headers={"content-type": "application/json"},
                request=request,
            )

        super().__init__(transport=httpx.MockTransport(handle), follow_redirects=False)


def _reliability_config(**overrides) -> dict:
    config = {
        "rate_delay_s": 0.0,
        "workflow_budget_s": 20.0,
        "earnings_calendar": {
            "connect_timeout_s": 2.0,
            "read_timeout_s": 12.0,
            "max_attempts": 3,
            "base_backoff_s": 1.0,
            "max_backoff_s": 4.0,
            "jitter_s": 0.0,
        },
        "company_peers": {
            "connect_timeout_s": 2.0,
            "read_timeout_s": 8.0,
            "max_attempts": 2,
            "base_backoff_s": 1.0,
            "max_backoff_s": 4.0,
            "jitter_s": 0.0,
        },
        "company_news": {
            "connect_timeout_s": 2.0,
            "read_timeout_s": 8.0,
            "max_attempts": 3,
            "base_backoff_s": 1.0,
            "max_backoff_s": 4.0,
            "jitter_s": 0.0,
        },
    }
    config.update(overrides)
    return config


def test_provider_request_retries_on_429_then_succeeds():
    clock = _FakeClock()
    client = _FakeClient([
        httpx.Response(429, json={}),
        httpx.Response(429, json={}),
        [{"headline": "ok", "summary": "S", "source": "x",
          "datetime": 1, "url": "u", "category": "c"}],
    ])
    src = FinnhubSource(
        api_key="k",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _: 0.0,
        http_client=client,
    )
    res = src.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    assert len(res) == 1
    assert len(client.calls) == 3


def test_provider_request_does_not_retry_non_rate_limit():
    clock = _FakeClock()
    client = _FakeClient([httpx.Response(400, json={})])
    src = FinnhubSource(
        api_key="k",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _: 0.0,
        http_client=client,
    )
    with pytest.raises(SourceFetchError) as exc:
        src.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    assert exc.value.http_status == 400
    assert len(client.calls) == 1


def test_fetch_company_news_recovers_after_transient_429():
    clock = _FakeClock()
    client = _FakeClient([
        httpx.Response(429, json={}),
        [{"headline": "Memory shortage", "summary": "S", "source": "x",
          "datetime": 1, "url": "u", "category": "c"}],
    ])
    src = FinnhubSource(
        api_key="k",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _: 0.0,
        http_client=client,
    )

    res = src.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    assert len(res) == 1
    assert res[0]["headline"] == "Memory shortage"
    assert len(client.calls) == 2


def test_news_observation_clock_is_real_acquisition_and_survives_cache():
    from datetime import datetime, timezone
    client = _FakeClient([[{'headline': 'Observed news', 'summary': 'Complete summary',
                            'datetime': 1, 'url': 'https://example.test/story'}]])
    src = FinnhubSource(api_key='k', reliability_config=_reliability_config(), http_client=client)
    before = datetime.now(timezone.utc)
    first = src.fetch_company_news('AAPL', '2026-05-01', '2026-05-08')
    after = datetime.now(timezone.utc)
    observed = datetime.fromisoformat(first[0]['observed_at'])
    assert before <= observed <= after
    assert first[0]['observed_at'] != first[0]['published_at']
    assert src.fetch_company_news('AAPL', '2026-05-01', '2026-05-08') == first
    assert len(client.calls) == 1


def test_malformed_earnings_date_degrades_without_starting_request(caplog):
    client = _FakeClient([])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        http_client=client,
    )

    with caplog.at_level("INFO"):
        with pytest.raises(SourceFetchError):
            src.fetch_earnings_news("AAPL", "not-a-date")

    assert client.calls == []
    assert "error_type=ValueError" in caplog.text
    assert "error_message=" in caplog.text


def test_documented_adapter_paths_token_and_timeouts_without_private_client():
    client = _FakeClient([
        {"earningsCalendar": [
            {"symbol": "AAPL", "date": "2026-07-30", "epsActual": 1.5},
        ]},
        ["MSFT", "GOOG"],
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        http_client=client,
        http_base_url="https://example.test/api/v1",
    )

    assert src.fetch_recent_earnings("2026-07-23", "2026-07-30")
    assert src.fetch_supply_chain("AAPL")

    assert [call["url"] for call in client.calls] == [
        "https://example.test/api/v1/calendar/earnings",
        "https://example.test/api/v1/stock/peers",
    ]
    assert client.calls[0]["params"] == {
        "from": "2026-07-23",
        "to": "2026-07-30",
        "symbol": "",
        "international": "false",
        "token": "not-real",
    }
    assert client.calls[1]["params"] == {
        "symbol": "AAPL",
        "token": "not-real",
    }
    assert client.calls[0]["timeout"] == (2.0, 12.0)
    assert client.calls[1]["timeout"] == (2.0, 8.0)


def test_earnings_calendar_timeout_then_success_uses_inactivity_timeouts(caplog):
    clock = _FakeClock()
    client = _FakeClient([
        httpx.ReadTimeout("slow earnings calendar"),
        {
            "earningsCalendar": [
                {"symbol": "AAPL", "date": "2026-07-30", "epsActual": 1.5},
                {"symbol": "FUTR", "date": "2026-07-31", "epsActual": None},
            ],
        },
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _maximum: 0.0,
        http_client=client,
    )

    with caplog.at_level("INFO"):
        result = src.fetch_recent_earnings("2026-07-23", "2026-07-30")

    assert [event["symbol"] for event in result] == ["AAPL"]
    assert len(client.calls) == 2
    assert all(call["url"].endswith("/calendar/earnings") for call in client.calls)
    assert client.calls[0]["timeout"] == (2.0, 12.0)
    assert "strategy=earnings_call endpoint=earnings_calendar" in caplog.text
    assert "candidate_count=2 qualifying_count=1" in caplog.text


@pytest.mark.parametrize("status_code", [429, 503])
def test_company_peers_retryable_http_then_success(status_code, caplog):
    clock = _FakeClock()
    client = _FakeClient([
        httpx.Response(status_code, json={}),
        ["MSFT", "GOOG"],
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _maximum: 0.0,
        http_client=client,
    )

    with caplog.at_level("INFO"):
        result = src.fetch_supply_chain("AAPL")

    assert result == [
        {"ticker": "MSFT", "relationship": "peer"},
        {"ticker": "GOOG", "relationship": "peer"},
    ]
    assert len(client.calls) == 2
    assert client.calls[0]["timeout"] == (2.0, 8.0)


def test_earnings_retry_exhaustion_returns_empty_and_logs_final_state(caplog):
    clock = _FakeClock()
    client = _FakeClient([
        httpx.ReadTimeout("one"),
        httpx.ReadTimeout("two"),
        httpx.ReadTimeout("three token=not-real"),
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _maximum: 0.0,
        http_client=client,
    )

    with caplog.at_level("INFO"):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_recent_earnings("2026-07-23", "2026-07-30")

    assert exc.value.reason_code == "timeout"
    assert exc.value.attempts == 3
    assert len(client.calls) == 3
    assert sum(clock.sleeps) == 3.0
    assert "strategy=earnings_call endpoint=earnings_calendar" in caplog.text
    assert "degraded" in caplog.text
    assert "error_type=SourceFetchError" in caplog.text
    assert "token=not-real" not in caplog.text


def test_permanent_4xx_is_not_retried_and_degrades_gracefully(caplog):
    clock = _FakeClock()
    client = _FakeClient([httpx.Response(400, json={})])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _maximum: 0.0,
        http_client=client,
    )

    with caplog.at_level("INFO"):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_supply_chain("AAPL")

    assert exc.value.http_status == 400
    assert len(client.calls) == 1
    assert clock.sleeps == []
    assert "strategy=supply_chain endpoint=company_peers" in caplog.text
    assert "http_error; http_status=400" in caplog.text


def test_attempts_and_backoff_are_bounded_by_policy():
    clock = _FakeClock()
    client = _FakeClient([httpx.ConnectError("down")] * 10)
    config = _reliability_config()
    config["earnings_calendar"].update({
        "max_attempts": 999,
        "base_backoff_s": 2.0,
        "max_backoff_s": 3.0,
        "jitter_s": 1.0,
    })
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=config,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda maximum: maximum,
        http_client=client,
    )

    with pytest.raises(SourceFetchError):
        src.fetch_recent_earnings("2026-07-23", "2026-07-30")
    assert src._settings["earnings_calendar"]["max_attempts"] == 4
    assert len(client.calls) == 4
    assert clock.sleeps == [3.0, 3.0, 3.0]


def test_supply_chain_batch_success_deduplicates_in_stable_order():
    client = _FakeClient([
        ["MSFT"],
        ["WMT"],
        ["DE"],
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        http_client=client,
    )

    result = src.fetch_supply_chains(
        ["AAPL", "", "AAPL", "AMZN", "BA", "AMZN"],
    )

    assert list(result) == ["AAPL", "AMZN", "BA"]
    assert result["AAPL"] == [{"ticker": "MSFT", "relationship": "peer"}]
    assert [call["params"]["symbol"] for call in client.calls] == [
        "AAPL",
        "AMZN",
        "BA",
    ]


def test_supply_chain_batch_continues_after_symbol_failure():
    clock = _FakeClock()
    client = _FakeClient([
        ["MSFT"],
        httpx.Response(400, json={}),
        ["DE"],
    ])
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _: 0.0,
        http_client=client,
    )

    with pytest.raises(SourceFetchError) as exc:
        src.fetch_supply_chains(["AAPL", "AMZN", "BA"])
    result = exc.value.partial_data

    assert list(result) == ["AAPL", "BA"]
    assert [call["params"]["symbol"] for call in client.calls] == [
        "AAPL",
        "AMZN",
        "BA",
    ]


def test_batch_retains_success_and_starts_no_retry_or_request_after_deadline(caplog):
    clock = _FakeClock()

    def first_success(_url, _kwargs):
        clock.now = 0.5
        return ["MSFT"]

    def timeout_at_deadline(_url, _kwargs):
        clock.now = 2.0
        raise httpx.ReadTimeout("slow peers")

    client = _FakeClient(
        [first_success, timeout_at_deadline, ["SHOULD_NOT_BE_REQUESTED"]],
        clock=clock,
    )
    config = _reliability_config(workflow_budget_s=2.0)
    config["company_peers"].update({
        "connect_timeout_s": 1.0,
        "read_timeout_s": 1.0,
        "max_attempts": 3,
        "base_backoff_s": 0.5,
    })
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=config,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        jitter_fn=lambda _maximum: 0.0,
        http_client=client,
    )

    with caplog.at_level("INFO"):
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_supply_chains(["AAPL", "AMZN", "BA", "CAT"])
        result = exc.value.partial_data

    assert result == {
        "AAPL": [{"ticker": "MSFT", "relationship": "peer"}],
    }
    assert [call["params"]["symbol"] for call in client.calls] == ["AAPL", "AMZN"]
    assert [call["started_at"] for call in client.calls] == [0.0, 0.5]
    assert all(call["started_at"] < 2.0 for call in client.calls)
    assert clock.sleeps == []
    assert "deadline_exhausted=true" in caplog.text
    assert "candidate_count=4" in caplog.text
    assert "qualifying_count=1" in caplog.text


def test_expired_shared_deadline_starts_no_request():
    clock = _FakeClock()
    client = _FakeClient([{"earningsCalendar": []}], clock=clock)
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        http_client=client,
    )

    with pytest.raises(SourceFetchError):
        src.fetch_recent_earnings("2026-07-23", "2026-07-30", deadline=clock.now)
    with pytest.raises(SourceFetchError):
        src.fetch_supply_chains(["AAPL"], deadline=clock.now)
    assert client.calls == []
    assert clock.sleeps == []


def test_aggregate_finnhub_fetch_uses_one_deadline_and_preserves_results():
    from tradingagents.strategies.orchestration.data_acquisition import (
        DataAcquisitionService,
    )

    clock = _FakeClock()

    def calendar_result(_url, _kwargs):
        clock.now = 0.25
        return {
            "earningsCalendar": [
                {
                    "symbol": "AAPL",
                    "date": "2026-07-30",
                    "epsActual": 1.5,
                },
                {
                    "symbol": "MSFT",
                    "date": "2026-07-30",
                    "epsActual": 2.0,
                },
            ],
        }

    def news_finishes_at_deadline(_url, _kwargs):
        clock.now = 1.96
        return [{
            "headline": "Guidance raised",
            "summary": "Demand remains strong",
            "source": "wire",
            "datetime": 1785412800,
        }]

    client = _FakeClient(
        [calendar_result, news_finishes_at_deadline],
        clock=clock,
    )
    src = FinnhubSource(
        api_key="not-real",
        reliability_config=_reliability_config(workflow_budget_s=2.0),
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        http_client=client,
    )
    registry = MagicMock()
    registry.get.return_value = src
    service = DataAcquisitionService(registry=registry, config={})

    result = service.fetch_finnhub_data("2026-07-30")

    assert [item["symbol"] for item in result["transcripts"]] == ["AAPL"]
    assert [call["url"].rsplit("/", 1)[-1] for call in client.calls] == [
        "earnings",
        "company-news",
    ]
    assert [call["started_at"] for call in client.calls] == [0.0, 0.25]
    assert all(call["started_at"] < 2.0 for call in client.calls)
    assert "disruption_news" not in result
    assert "supply_chains" not in result
    assert "pqc_news" not in result



def _real_derived_earnings_calendar():
    """Public numeric fields from the retained October 15, 2026 source events.

    Calendar wire keys and dates are reconstructed from normalized records and
    their publication dates; this compact fixture is not an archived HTTP body.
    GLGI's ordinary null estimate must remain distinct from malformed numbers.
    """
    return [
        {"symbol": "AA", "date": "2026-10-15", "year": 2026, "quarter": 3,
         "epsActual": 1.82, "epsEstimate": 1.5163,
         "revenueActual": 3704000000, "revenueEstimate": 3898734812},
        {"symbol": "GLGI", "date": "2026-10-14", "year": 2027, "quarter": 1,
         "epsActual": -0.09, "epsEstimate": None,
         "revenueActual": 5320000, "revenueEstimate": None},
        {"symbol": "CMC", "date": "2026-10-15", "year": 2026, "quarter": 4,
         "epsActual": 2.09, "epsEstimate": 1.9933,
         "revenueActual": 2658330000, "revenueEstimate": 2598088942},
    ]


@pytest.mark.parametrize(("present", "estimate"), [
    pytest.param(False, None, id="missing"),
    pytest.param(True, None, id="actual-null"),
    pytest.param(True, -0.1, id="finite-negative"),
    pytest.param(True, 0.0, id="zero"),
    pytest.param(True, 0.25, id="finite-positive"),
])
def test_earnings_optional_estimate_keeps_valid_real_events_and_cache(present, estimate):
    rows = _real_derived_earnings_calendar()
    if present:
        rows[1]["epsEstimate"] = estimate
    else:
        del rows[1]["epsEstimate"]
    client = _FakeClient([{"earningsCalendar": rows}])
    source = FinnhubSource(api_key="not-real", http_client=client,
                           reliability_config=_reliability_config())

    result = source.fetch_recent_earnings("2026-10-08", "2026-10-15")

    assert result == rows
    assert result[1]["epsActual"] == -0.09
    # The fake has no second response: re-reading must use the success cache.
    assert source.fetch_recent_earnings("2026-10-08", "2026-10-15") == rows


@pytest.mark.parametrize("estimate", [
    pytest.param("invalid", id="text"),
    pytest.param("1.5163", id="numeric-text"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="positive-infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param(10 ** 400, id="oversized-positive-integer"),
    pytest.param(-(10 ** 400), id="oversized-negative-integer"),
])
def test_earnings_invalid_estimate_rejects_uncached_and_retains_real_siblings(estimate):
    rows = _real_derived_earnings_calendar()
    rows[1]["epsEstimate"] = estimate
    client = _FakeClient([{"earningsCalendar": rows}])
    source = FinnhubSource(api_key="not-real", http_client=client,
                           reliability_config=_reliability_config())

    with pytest.raises(SourceFetchError) as caught:
        source.fetch_recent_earnings("2026-10-08", "2026-10-15")

    assert caught.value.reason_code == "invalid_response"
    assert caught.value.partial_data["earnings"] == [rows[0], rows[2]]
    assert not source._cache
