"""Deterministic tests for FinnhubSource reliability, deadlines, and estimate validation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from unittest.mock import MagicMock

import httpx
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService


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
    def __init__(self, effects: list[object], clock: _FakeClock | None = None) -> None:
        self.effects = list(effects)
        self.clock = clock
        self.calls: list[dict] = []

        def handle(req: httpx.Request) -> httpx.Response:
            t = req.extensions.get("timeout", {})
            timeout = (t.get("connect"), t.get("read"))
            params = dict(req.url.params)
            url = str(req.url).split("?", 1)[0]
            self.calls.append({"url": url, "params": params, "timeout": timeout, "started_at": self.clock.now if self.clock else None})
            eff = self.effects.pop(0)
            if callable(eff):
                eff = eff(url, {"params": params, "timeout": timeout})
            if isinstance(eff, BaseException):
                raise eff
            if isinstance(eff, httpx.Response):
                return eff
            return httpx.Response(200, content=json.dumps(eff).encode(), headers={"content-type": "application/json"}, request=req)

        super().__init__(transport=httpx.MockTransport(handle), follow_redirects=False)


def _cfg(**overrides) -> dict:
    base = {
        "workflow_budget_s": 20.0,
        "earnings_calendar": {"connect_timeout_s": 2.0, "read_timeout_s": 12.0, "max_attempts": 3, "base_backoff_s": 1.0, "max_backoff_s": 4.0, "jitter_s": 0.0},
        "company_peers": {"connect_timeout_s": 2.0, "read_timeout_s": 8.0, "max_attempts": 2, "base_backoff_s": 1.0, "max_backoff_s": 4.0, "jitter_s": 0.0},
        "company_news": {"connect_timeout_s": 2.0, "read_timeout_s": 8.0, "max_attempts": 3, "base_backoff_s": 1.0, "max_backoff_s": 4.0, "jitter_s": 0.0},
    }
    base.update(overrides)
    return base


def _src(effects: list[object], *, clock: _FakeClock | None = None, cfg: dict | None = None, jitter=lambda _: 0.0, **kw):
    clk = clock or _FakeClock()
    cli = _FakeClient(effects, clock=clk)
    return FinnhubSource(api_key="not-real", reliability_config=cfg or _cfg(), sleep_fn=clk.sleep, monotonic_fn=clk.monotonic, jitter_fn=jitter, http_client=cli, **kw), cli, clk


def test_retry_429_503_timeout_permanent_4xx_and_backoff_bounds(caplog) -> None:
    # 429 retry recovery on company_news
    s, cli, _ = _src([httpx.Response(429, json={}), httpx.Response(429, json={}), [{"headline": "Memory shortage", "summary": "S", "source": "x", "datetime": 1, "url": "u", "category": "c"}]])
    res = s.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    assert len(res) == 1 and res[0]["headline"] == "Memory shortage" and len(cli.calls) == 3

    # Permanent 400 not retried
    s2, cli2, clk2 = _src([httpx.Response(400, json={})])
    with caplog.at_level("INFO"), pytest.raises(SourceFetchError) as exc:
        s2.fetch_supply_chain("AAPL")
    assert exc.value.http_status == 400 and len(cli2.calls) == 1 and clk2.sleeps == [] and "http_status=400" in caplog.text

    # 429/503 peer recovery & earnings ReadTimeout recovery with inactivity timeouts
    for code in (429, 503):
        sp, cp, _ = _src([httpx.Response(code, json={}), ["MSFT", "GOOG"]])
        assert sp.fetch_supply_chain("AAPL") == [{"ticker": "MSFT", "relationship": "peer"}, {"ticker": "GOOG", "relationship": "peer"}]
        assert len(cp.calls) == 2 and cp.calls[0]["timeout"] == (2.0, 8.0)

    se, ce, _ = _src([httpx.ReadTimeout("slow"), {"earningsCalendar": [{"symbol": "AAPL", "date": "2026-07-30", "epsActual": 1.5}, {"symbol": "FUTR", "date": "2026-07-31", "epsActual": None}]}])
    assert [e["symbol"] for e in se.fetch_recent_earnings("2026-07-23", "2026-07-30")] == ["AAPL"] and ce.calls[0]["timeout"] == (2.0, 12.0)

    # Retry exhaustion logs safely without leaking token; attempts & backoff clamped
    st, ct, clkt = _src([httpx.ReadTimeout("one"), httpx.ReadTimeout("two"), httpx.ReadTimeout("three token=not-real")])
    caplog.clear()
    with caplog.at_level("INFO"), pytest.raises(SourceFetchError) as ex_t:
        st.fetch_recent_earnings("2026-07-23", "2026-07-30")
    assert ex_t.value.reason_code == "timeout" and ex_t.value.attempts == 3 and sum(clkt.sleeps) == 3.0 and "token=not-real" not in caplog.text

    cfg_b = _cfg()
    cfg_b["earnings_calendar"].update({"max_attempts": 999, "base_backoff_s": 2.0, "max_backoff_s": 3.0, "jitter_s": 1.0})
    sb, cb, clkb = _src([httpx.ConnectError("down")] * 10, cfg=cfg_b, jitter=lambda m: m)
    with pytest.raises(SourceFetchError):
        sb.fetch_recent_earnings("2026-07-23", "2026-07-30")
    assert sb._settings["earnings_calendar"]["max_attempts"] == 4 and len(cb.calls) == 4 and clkb.sleeps == [3.0, 3.0, 3.0]


def test_observation_clock_malformed_date_and_adapter_paths() -> None:
    s, cli, _ = _src([[{"headline": "News", "summary": "S", "datetime": 1, "url": "https://x.test/1"}]])
    before = datetime.now(timezone.utc)
    first = s.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    after = datetime.now(timezone.utc)
    assert before <= datetime.fromisoformat(first[0]["observed_at"]) <= after and not hasattr(s, "_cache")

    s_bad, cli_bad, _ = _src([])
    with pytest.raises(SourceFetchError):
        s_bad.fetch_earnings_news("AAPL", "not-a-date")
    assert cli_bad.calls == []

    sp, cp, _ = _src([{"earningsCalendar": [{"symbol": "AAPL", "date": "2026-07-30", "epsActual": 1.5}]}, ["MSFT"]], http_base_url="https://example.test/api/v1")
    assert sp.fetch_recent_earnings("2026-07-23", "2026-07-30") and sp.fetch_supply_chain("AAPL")
    assert [c["url"] for c in cp.calls] == ["https://example.test/api/v1/calendar/earnings", "https://example.test/api/v1/stock/peers"]


def test_supply_chain_batch_dedup_partial_failure_and_deadlines() -> None:
    # Dedup in stable order
    s, cli, _ = _src([["MSFT"], ["WMT"], ["DE"]])
    assert list(s.fetch_supply_chains(["AAPL", "", "AAPL", "AMZN", "BA", "AMZN"])) == ["AAPL", "AMZN", "BA"]
    assert [c["params"]["symbol"] for c in cli.calls] == ["AAPL", "AMZN", "BA"]

    # Partial failure retains healthy siblings
    sf, _, _ = _src([["MSFT"], httpx.Response(400, json={}), ["DE"]])
    with pytest.raises(SourceFetchError) as ex_p:
        sf.fetch_supply_chains(["AAPL", "AMZN", "BA"])
    assert list(ex_p.value.partial_data) == ["AAPL", "BA"]

    # Batch stops at workflow deadline; expired shared deadline starts 0 requests
    clk = _FakeClock()

    def _ok(_u, _kw):
        clk.now = 0.5
        return ["MSFT"]

    def _tmo(_u, _kw):
        clk.now = 2.0
        raise httpx.ReadTimeout("slow")

    cfg_d = _cfg(workflow_budget_s=2.0)
    cfg_d["company_peers"].update({"connect_timeout_s": 1.0, "read_timeout_s": 1.0, "max_attempts": 3, "base_backoff_s": 0.5})
    sd, cd, _ = _src([_ok, _tmo, ["SKIP"]], clock=clk, cfg=cfg_d)
    with pytest.raises(SourceFetchError) as ex_d:
        sd.fetch_supply_chains(["AAPL", "AMZN", "BA", "CAT"])
    assert list(ex_d.value.partial_data) == ["AAPL"] and [c["params"]["symbol"] for c in cd.calls] == ["AAPL", "AMZN"] and clk.sleeps == []

    se, ce, clke = _src([{"earningsCalendar": []}])
    with pytest.raises(SourceFetchError):
        se.fetch_recent_earnings("2026-07-23", "2026-07-30", deadline=clke.now)
    assert ce.calls == []

    # Aggregate fetch_finnhub_data shares one deadline and keeps completed earnings
    clk2 = _FakeClock()

    def _cal(_u, _kw):
        clk2.now = 0.25
        return {"earningsCalendar": [{"symbol": "AAPL", "date": "2026-07-30", "epsActual": 1.5}, {"symbol": "MSFT", "date": "2026-07-30", "epsActual": 2.0}]}

    def _news(_u, _kw):
        clk2.now = 1.96
        return [{"headline": "Guidance raised", "summary": "Strong", "source": "wire", "datetime": 1785412800}]

    sa, ca, _ = _src([_cal, _news], clock=clk2, cfg=_cfg(workflow_budget_s=2.0))
    reg = MagicMock()
    reg.get.return_value = sa
    out = DataAcquisitionService(registry=reg, config={}).fetch_finnhub_data("2026-07-30")
    assert [i["symbol"] for i in out["transcripts"]] == ["AAPL"] and len(ca.calls) == 2


def _cal_rows() -> list[dict]:
    return [
        {"symbol": "AA", "date": "2026-10-15", "year": 2026, "quarter": 3, "epsActual": 1.82, "epsEstimate": 1.5163, "revenueActual": 3704000000, "revenueEstimate": 3898734812},
        {"symbol": "GLGI", "date": "2026-10-14", "year": 2027, "quarter": 1, "epsActual": -0.09, "epsEstimate": None, "revenueActual": 5320000, "revenueEstimate": None},
        {"symbol": "CMC", "date": "2026-10-15", "year": 2026, "quarter": 4, "epsActual": 2.09, "epsEstimate": 1.9933, "revenueActual": 2658330000, "revenueEstimate": 2598088942},
    ]


@pytest.mark.parametrize(("present", "estimate"), [(False, None), (True, None), (True, -0.1), (True, 0.0), (True, 0.25)])
def test_earnings_optional_estimate_valid(present, estimate) -> None:
    rows = _cal_rows()
    if present:
        rows[1]["epsEstimate"] = estimate
    else:
        del rows[1]["epsEstimate"]
    s, _, _ = _src([{"earningsCalendar": rows}])
    assert s.fetch_recent_earnings("2026-10-08", "2026-10-15") == rows


@pytest.mark.parametrize("estimate", ["invalid", "1.5163", True, False, float("nan"), float("inf"), 10**400, -(10**400)])
def test_earnings_invalid_estimate_rejects_and_retains_siblings(estimate) -> None:
    rows = _cal_rows()
    rows[1]["epsEstimate"] = estimate
    s, _, _ = _src([{"earningsCalendar": rows}])
    with pytest.raises(SourceFetchError) as caught:
        s.fetch_recent_earnings("2026-10-08", "2026-10-15")
    assert caught.value.reason_code == "invalid_response" and caught.value.partial_data["earnings"] == [rows[0], rows[2]]


def test_r3_m2_finnhub_mid_body_read_error_retries_and_recovers() -> None:
    """R3-M2: mid-body httpx.ReadError inside provider_request response_validator retries and recovers."""
    class _BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'[{"headline":'
            raise httpx.ReadError("reset mid-body")

    s, cli, _ = _src([
        httpx.Response(200, headers={"content-type": "application/json"}, stream=_BrokenStream()),
        [{"headline": "Recovered wire", "summary": "S", "source": "x", "datetime": 1, "url": "u", "category": "c"}],
    ])
    res = s.fetch_company_news("AAPL", "2026-05-01", "2026-05-08")
    assert len(res) == 1 and res[0]["headline"] == "Recovered wire" and len(cli.calls) == 2
