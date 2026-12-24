"""Primary SIP prices are normal governed inputs, never Yahoo recovery."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import httpx
import pytest

from test_metric_epoch_runtime import _context
from test_request_policy import Clock
from test_session_executor import _config, _ledger
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.execution import price_source as prices
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaBarFailure, AlpacaDailyBarResult, AlpacaHistoricalSIPSource, SOURCE
from tradingagents.strategies.execution.price_source import GovernedMarketDataError, resolve_governed_bars
from tradingagents.strategies.orchestration.session_executor import SessionExecutor, SessionInputBundle
from tradingagents.strategies.trading_calendar import previous_session

SESSION = date(2026, 10, 2)
NOW = datetime(2026, 10, 6, 22, tzinfo=timezone.utc)
OBSERVED = {
    ("AYI", SESSION): ("303.9", "312.055", "303.9", "308.76"),
    ("BR", SESSION): ("161.15", "161.15", "156.86", "156.93"),
    ("AYI", date(2026, 10, 5)): ("308.87", "308.87", "301.085", "304.84"),
}


def _source(monkeypatch, *, mutation=None, now=NOW):
    monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")
    def get(url, **kw):
        sess = date.fromisoformat(kw["params"]["start"][:10])
        tickers = kw["params"]["symbols"].split(",")
        body = {"bars": {t: [dict(t=f"{sess}T04:00:00Z", v=1, n=1, **dict(zip("ohlc", OBSERVED[t, sess])))] for t in tickers}, "next_page_token": None}
        if mutation:
            single = {"symbol": tickers[0], "bars": body["bars"][tickers[0]], "next_page_token": None}
            mutation(single)
            body["bars"] = {single.get("symbol", tickers[0]): single["bars"]}
            body["next_page_token"] = single.get("next_page_token")
        return httpx.Response(200, json=body)
    return prices.AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=get), now=lambda: now)


def test_primary_sip_factory_governed_benchmarks_and_epoch_context(monkeypatch):
    # Coherent SIP primary & governed resolution without Yahoo.
    monkeypatch.setattr(prices, "_utc_now", lambda: NOW)
    src = _source(monkeypatch)
    for key in OBSERVED:
        ticker, sess = key
        cand = src.resolve_candidate_daily_bars([ticker], sess, NOW, timedelta(hours=24))
        bar = cand.bars[key]
        assert (bar.open, bar.high, bar.low, bar.close) == tuple(map(Decimal, OBSERVED[key])) and bar.source == SOURCE
        assert cand.recovered_tickers == cand.quarantined_tickers == frozenset() and cand.attempts[0].validation_error is None

    gov = resolve_governed_bars(src, ["AYI", "BR"], SESSION, now=NOW)
    assert set(gov) == {"AYI", "BR"} and gov["AYI"].source == gov["BR"].source == SOURCE

    # Factory defaults & rejects raw Yahoo/IEX.
    assert isinstance(prices.build_price_source({}), prices.AlpacaSIPPriceSource)
    assert isinstance(prices.build_price_source({"autoresearch": {"paper_ledger": {"pricing_version": "raw-alpaca-sip-v1"}}}), prices.AlpacaSIPPriceSource)
    for ver in ("raw-yfinance-v1", "raw-iex-v1"):
        with pytest.raises(ValueError, match="unsupported pricing_version"):
            prices.build_price_source({"autoresearch": {"paper_ledger": {"pricing_version": ver}}})

    # Total-return benchmark is explicit & yahoo_dependencies is empty; epoch context tracks pricing_version.
    close = prices.AdjustedClose("SPY", SESSION, Decimal("640"), "alpaca-sip-1d-all", NOW)
    src._actions_source = Mock(get_total_return_closes=Mock(return_value={("SPY", SESSION): close}))
    assert src.get_total_return_closes(["SPY"], SESSION, SESSION)["SPY", SESSION] == close and src.yahoo_dependencies == ()
    ctx = _context(DEFAULT_GENERATION_CONFIG)
    assert ctx.pricing_version == "raw-alpaca-sip-v1"
    assert _context(replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, pricing_version="declared-adjusted-v2"))).config_hash != ctx.config_hash


def test_primary_sip_invalid_mutations_evidence_rechecks_and_typed_failures(monkeypatch):
    monkeypatch.setattr(prices, "_utc_now", lambda: NOW)
    for mut in (
        lambda p: p.update(symbol="OTHER"), lambda p: p.update(next_page_token="more"),
        lambda p: p["bars"].append(p["bars"][0].copy()), lambda p: p["bars"][0].update(t="2026-10-05T04:00:00Z"),
        lambda p: p["bars"][0].update(l="304.98"),
    ):
        src = _source(monkeypatch, mutation=mut)
        cand = src.resolve_candidate_daily_bars(["AYI"], SESSION, NOW, timedelta(hours=24))
        assert cand.bars == {} and cand.quarantined_tickers == frozenset({"AYI"}) and cand.attempts[0].validation_error.startswith("invalid_response AYI/2026-10-02")
        with pytest.raises(GovernedMarketDataError) as err:
            resolve_governed_bars(src, ["AYI"], SESSION, now=NOW)
        assert "AYI" in err.value.failure_map

    base_src = _source(monkeypatch)
    obs = base_src._sip_source.fetch_daily_bar("AYI", SESSION, now=NOW)
    for field, val in (("feed", "iex"), ("adjustment", "all"), ("timeframe", "1Min"), ("row_count", 2), ("pagination_complete", False)):
        base_src._sip_source = Mock(fetch_daily_bar=Mock(return_value=replace(obs, **{field: val})))
        cand = base_src.resolve_candidate_daily_bars(["AYI"], SESSION, NOW, timedelta(hours=24))
        assert cand.bars == {} and cand.attempts[0].validation_error.startswith("invalid_response AYI/2026-10-02")

    for chg in ({"fetched_at": NOW + timedelta(minutes=1)}, {"fetched_at": datetime(2026, 10, 2, 20, 14, tzinfo=timezone.utc)}, {"ticker": "BR"}, {"session": date(2026, 10, 5)}, {"source": "yfinance"}, {"adjusted": True}):
        base_src._sip_source = Mock(fetch_daily_bar=Mock(return_value=replace(obs, bar=replace(obs.bar, **chg))))
        cand = base_src.resolve_candidate_daily_bars(["AYI"], SESSION, NOW, timedelta(hours=24))
        assert cand.bars == {} and cand.attempts[0].validation_error == "invalid_response AYI/2026-10-02"

    for reason in (AlpacaBarFailure.MISSING_CREDENTIALS, AlpacaBarFailure.SESSION_NOT_READY, AlpacaBarFailure.TRANSPORT_ERROR):
        base_src._sip_source = Mock(fetch_daily_bar=Mock(return_value=AlpacaDailyBarResult(None, reason)))
        with pytest.raises(prices.SIPPriceError) as err:
            base_src.get_daily_bars(["AYI"], SESSION, SESSION)
        assert err.value.failure_map == {"AYI": reason} and "offline-secret" not in str(err.value)

    # Failed request not cached; shared budget never restarted per ticker.
    get_seq = Mock(side_effect=[AlpacaDailyBarResult(None, AlpacaBarFailure.TRANSPORT_ERROR), obs])
    base_src._sip_source = Mock(fetch_daily_bar=get_seq)
    assert base_src.resolve_candidate_daily_bars(["AYI"], SESSION, NOW, timedelta(hours=24)).bars == {}
    assert base_src.get_daily_bars(["AYI"], SESSION, SESSION)[("AYI", SESSION)].close == obs.bar.close and get_seq.call_count == 2

    clock, calls = Clock(), []
    monkeypatch.setattr(request_policy.time, "monotonic", clock)
    monkeypatch.setattr(request_policy.time, "sleep", clock.sleep)
    def _exh(url, **kw):
        calls.append(url); clock.now += 301; raise httpx.ReadTimeout("private message")
    res = prices.AlpacaSIPPriceSource(sip_source=AlpacaHistoricalSIPSource(get=_exh), now=lambda: NOW).resolve_candidate_daily_bars(["AYI", "BR"], SESSION, NOW, timedelta(hours=24))
    assert res.quarantined_tickers == frozenset({"AYI", "BR"}) and len(calls) == 1


def test_primary_executor_accepts_sip_and_rejects_yahoo_raw(tmp_path):
    cfg = _config(); cfg["autoresearch"]["paper_ledger"]["pricing_version"] = "raw-alpaca-sip-v1"
    bm = prices.AdjustedClose("SPY", SESSION, Decimal("650"), "yfinance-adjusted", NOW, previous_session(SESSION), Decimal("650"))
    bundle = SessionInputBundle(SESSION, ("AYI",), {("AYI", SESSION): prices.MarketBar("AYI", SESSION, *map(Decimal, OBSERVED["AYI", SESSION]), SOURCE, NOW, False)}, (), {("SPY", SESSION): bm, ("BIL", SESSION): replace(bm, symbol="BIL", close=Decimal("91"), previous_close=Decimal("91"))})

    l1 = _ledger(tmp_path / "ok")
    try:
        r1 = SessionExecutor(l1, cfg).execute_open_and_mark(SESSION, "epoch", bundle, {}, NOW)
        assert r1.valid and l1.session_completed(SESSION) and l1.read_marks(SESSION)["AYI"] == bundle.bars[("AYI", SESSION)]
    finally:
        l1.close()

    l2 = _ledger(tmp_path / "bad")
    try:
        bad = replace(bundle, bars={k: replace(b, source="yfinance") for k, b in bundle.bars.items()})
        r2 = SessionExecutor(l2, cfg).execute_open_and_mark(SESSION, "epoch", bad, {}, NOW)
        assert not r2.valid and "primary SIP" in r2.invalid_reason and not l2.session_completed(SESSION)
    finally:
        l2.close()
