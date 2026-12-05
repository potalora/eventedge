"""Deterministic full-year calendar & boundary lifecycle simulation suite.

Drives authentic EventEdge multi-session runs across calendar, DST, seasonal,
outcome-maturity, and horizon/stop transitions completely offline (live sockets
blocked via ``conftest.deny_live_sockets``; only external HTTP/SDK/LLM
boundaries are stubbed — SQLite, PortfolioLedger, SessionExecutor,
ExecutionBridge, RiskGate, PortfolioPolicy, OutcomeCalculator, and real
data-source parsers execute unmodified):

1. Dec 24 half-day (13:00 ET close cutoff) & 3-day holiday gaps (Christmas / NY)
   plus 4-calendar-day ACT/365 short borrow accrual across Christmas.
2. Year rollover 2026 -> 2027 (CFTC Socrata, FRED, USASpending, USDA/NOAA).
3. March 2027 DST spring-forward (-05:00 -> -04:00) + November fall-back.
4. April 1, 2027 growing-season flip (NOAA Apr 1, USDA WHEAT Apr 15, CORN/SOY
   Jun 15, plus 1-day NOAA publication lag).
5. Signal maturity outcomes (5d, 10d, 20d, 30d + 60d + delisted graceful fail).
6. First 30d horizon exit superseding resting_stop without cooldown, plus
   intraday vs gap-down resting-stop triggers & 7-session re-entry cooldown.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib
import json
import math
from pathlib import Path
import re
import sys
from types import ModuleType
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest
import requests
import yfinance

from tests.conftest import deny_live_sockets
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies import http_client
from tradingagents.strategies.config import CohortConfig, HORIZON_PARAMS, RiskDisciplineConfig, RiskGateSettings
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.cftc_source import COMMODITY_CODES, _report_freshness_scope
from tradingagents.strategies.data_sources.drought_monitor_source import STATE_FIPS
from tradingagents.strategies.data_sources.enrichment_source import EnrichmentSource
from tradingagents.strategies.data_sources.noaa_yearly_source import CORN_BELT_STATIONS
from tradingagents.strategies.data_sources.usda_source import condition_scope
from tradingagents.strategies.execution import MarketBar
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaBarFailure, AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.metrics.models import OUTCOME_WINDOWS, SignalMetricRecord
from tradingagents.strategies.metrics.outcomes import OutcomeCalculator
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, AG_TICKERS_WINTER, WeatherAgStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.event_identity import earnings_calendar_observed_at
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date, held_session, is_session, next_session, previous_session, session_close, session_open,
)
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation


ET = ZoneInfo("America/New_York")
UTC = timezone.utc


# ---------------------------------------------------------------------------
# Offline network isolation & shared deterministic helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _offline_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deny all live sockets and disable optional enrichment & retry sleeps."""
    deny_live_sockets(monkeypatch)
    monkeypatch.setitem(sys.modules, "openbb", None)
    monkeypatch.setattr(EnrichmentSource, "is_available", lambda _self: False)
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    monkeypatch.setattr(request_policy.time, "sleep", lambda _s: None)
    http_client.close_http_client()


def _xnys_sessions(start: date, count: int) -> list[date]:
    cur = start if is_session(start) else next_session(start)
    out = [cur]
    while len(out) < count:
        cur = next_session(cur)
        out.append(cur)
    return out


class _SimulatedClock:
    """Mutable aware UTC clock patched onto orchestration & data-source modules."""

    def __init__(self, initial: datetime) -> None:
        self.now: datetime = initial

    def set_post_close(self, session: date, minutes_after: int = 20) -> datetime:
        self.now = session_close(session) + timedelta(minutes=minutes_after)
        return self.now

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = self

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return clock.now.astimezone(tz) if tz else clock.now.replace(tzinfo=None)

        for mod_name in (
            "tradingagents.strategies.orchestration.data_acquisition",
            "tradingagents.strategies.orchestration.session_executor",
            "tradingagents.strategies.orchestration.daily_pipeline",
            "tradingagents.strategies.execution.price_source",
        ):
            monkeypatch.setattr(importlib.import_module(mod_name), "datetime", _FixedDatetime)

        ny_date = lambda: clock.now.astimezone(ET).date().isoformat()
        iso_now = lambda: clock.now.isoformat()

        for src in ("cftc_source", "noaa_yearly_source", "usda_source", "drought_monitor_source", "usaspending_source"):
            mod = importlib.import_module(f"tradingagents.strategies.data_sources.{src}")
            for attr, fn in (
                ("current_session_date", ny_date),
                ("current_vintage_date", ny_date),
                ("acquisition_time", iso_now),
                ("_now", iso_now),
            ):
                if hasattr(mod, attr):
                    monkeypatch.setattr(mod, attr, fn)

        monkeypatch.setattr("tradingagents.strategies.data_sources.evidence.acquisition_time", iso_now)
        monkeypatch.setattr("tradingagents.strategies.data_sources.evidence.current_session_date", ny_date)


class ScenarioPriceSource:
    """Deterministic offline PriceSource with scriptable OHLC bars."""

    def __init__(self, *, default_price: Decimal = Decimal("100"), bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] | None = None) -> None:
        self.default_price = default_price
        self.bar_overrides = dict(bar_overrides or {})

    def _ohlc(self, ticker: str, session: date) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        if (ticker, session) in self.bar_overrides:
            return self.bar_overrides[(ticker, session)]
        px = self.default_price
        return (px, px + Decimal("1"), max(Decimal("0.01"), px - Decimal("1")), px)

    def get_daily_bars(self, tickers: list[str], start_session: date, end_session_inclusive: date, adjusted: bool = False) -> dict[tuple[str, date], MarketBar]:
        assert start_session == end_session_inclusive and adjusted is False
        fetched_at = session_close(start_session) + timedelta(minutes=16)
        return {(tk, start_session): MarketBar(tk, start_session, *self._ohlc(tk, start_session), "alpaca-sip-1d-raw", fetched_at, False) for tk in tickers}

    def get_corporate_actions(self, tickers: list[str], session: date) -> list[Any]:
        _ = (tickers, session)
        return []

    def get_total_return_closes(self, symbols: list[str], start_session: date, end_session_inclusive: date) -> dict[tuple[str, date], AdjustedClose]:
        fetched_at = session_close(end_session_inclusive) + timedelta(minutes=16)
        prev_sess = previous_session(end_session_inclusive)
        out: dict[tuple[str, date], AdjustedClose] = {}
        for symbol in symbols:
            base = Decimal("600") if symbol == "SPY" else Decimal("91")
            for sess in (start_session, end_session_inclusive):
                out[(symbol, sess)] = AdjustedClose(symbol, sess, base, "yfinance-adjusted", fetched_at, previous_session(sess), base)
            out[(symbol, end_session_inclusive)] = AdjustedClose(symbol, end_session_inclusive, base, "yfinance-adjusted", fetched_at, prev_sess, base)
        return out


class ScriptedStrategy:
    """Deterministic strategy emitting scripted candidates on specific sessions."""

    track = "paper_trade"
    data_sources = ["yfinance"]

    def __init__(self, name: str, *, schedule: dict[str, list[Candidate]] | None = None, hold_days: int = 999, use_horizon_default: bool = False, exit_fn: Callable[..., tuple[bool, str]] | None = None) -> None:
        self.name = name
        self.schedule = dict(schedule or {})
        self._hold_days = hold_days
        self._use_horizon_default = use_horizon_default
        self._exit_fn = exit_fn

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        return {"hold_days": HORIZON_PARAMS[horizon]["hold_days_default"] if self._use_horizon_default else self._hold_days}

    def screen(self, data: dict, date_str: str, params: dict) -> list[Candidate]:
        _ = (data, params)
        return list(self.schedule.get(date_str, ()))

    def check_exit(self, ticker: str, entry_price: float, current_price: float, holding_days: int, params: dict, data: dict, direction: str = "long") -> tuple[bool, str]:
        if self._exit_fn is not None:
            return self._exit_fn(ticker, entry_price, current_price, holding_days, params, data, direction)
        return (True, "hold_period") if holding_days >= params.get("hold_days", 999) else (False, "")

    def build_propose_prompt(self, context: dict) -> str:
        _ = context
        return "scripted"


def _make_candidate(
    ticker: str,
    session: date,
    *,
    strategy: str = "scripted_a",
    direction: str = "long",
    observed_at: datetime | None = None,
    event_key: str | None = None,
    llm_conviction: float | None = None,
) -> Candidate:
    obs = observed_at if observed_at is not None else (session_close(session) - timedelta(hours=1))
    ek = event_key or f"{strategy}:{ticker}:{session.isoformat()}"
    meta: dict[str, Any] = {"source": "scripted", "event_key": ek, "observed_at": obs.isoformat()}
    if strategy == "earnings_call":
        meta.update(year=session.year, quarter=((session.month - 1) // 3) + 1, published_at=obs.isoformat())
    cand = Candidate(ticker=ticker, date=session.isoformat(), direction=direction, score=5.0, metadata=meta, event_key=ek)
    if llm_conviction is not None:
        cand.llm_conviction = llm_conviction
    return cand


def _offline_price_series(ticker: str, start_session: date, end_session: date) -> pd.DataFrame:
    sessions: list[date] = []
    cur = start_session if is_session(start_session) else next_session(start_session)
    while cur <= end_session:
        sessions.append(cur)
        cur = next_session(cur)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in sessions])
    seed = sum(ord(ch) for ch in ticker)
    closes = [100.0 * (1.0 + 0.002 * math.sin((i + seed) * 0.65)) for i in range(len(idx))]
    return pd.DataFrame({"Close": closes, "Volume": [1_000_000] * len(idx)}, index=idx)


def _wire_offline_research_data(runner: DailyRunner) -> None:
    def _fetch_all(start: str, end: str, **_kwargs: Any) -> dict[str, Any]:
        _ = start
        end_d = date.fromisoformat(end)
        idx = pd.DatetimeIndex([pd.Timestamp(end_d)])
        return {
            "yfinance": {"prices": runner.data_acquisition.price_cache, "vix": pd.DataFrame({"Close": [18.0]}, index=idx)},
            "fred": {"BAMLH0A0HYM2": pd.Series([3.2], index=idx), "T10Y2Y": pd.Series([0.4], index=idx)},
        }

    def _fetch_missing(tickers: list[str], start: str, end: str, **_kwargs: Any) -> dict[str, pd.DataFrame]:
        s_day = date.fromisoformat(str(start))
        end_inc = date.fromisoformat(str(end)) - timedelta(days=1)
        if not is_session(end_inc):
            end_inc = previous_session(end_inc)
        out: dict[str, pd.DataFrame] = {}
        for tk in tickers:
            existing = runner.data_acquisition.price_cache.get(tk)
            if existing is None or existing.empty or existing.index[-1].date() < end_inc or existing.index[0].date() > s_day:
                runner.data_acquisition.price_cache[tk] = _offline_price_series(tk, s_day, end_inc)
            out[tk] = runner.data_acquisition.price_cache[tk]
        return out

    runner.data_acquisition.fetch_all_data = _fetch_all  # type: ignore[method-assign]
    runner.data_acquisition.fetch_missing_prices = _fetch_missing  # type: ignore[method-assign]
    runner._fetch_enrichment = lambda _signals: {}  # type: ignore[method-assign]


@contextmanager
def _patched_committee(position_size_pct: float = 0.20, *, confidence: float = 0.85, abstain: bool = False):
    """Patch PortfolioCommittee.synthesize_horizon with deterministic offline recs."""
    def _synthesize(*args: Any, **kwargs: Any) -> list[TradeRecommendation]:
        if abstain:
            return []
        signals = args[1] if len(args) >= 2 and isinstance(args[0], str) else (args[0] if args else kwargs.get("signals", []))
        recs, seen = [], set()
        for sig in signals:
            tk = str(sig["ticker"])
            if tk not in seen:
                seen.add(tk)
                recs.append(
                    TradeRecommendation(
                        ticker=tk, direction=str(sig["direction"]), position_size_pct=position_size_pct,
                        confidence=confidence, rationale="deterministic calendar fixture",
                        contributing_strategies=[str(sig["strategy"])],
                        event_key=str(sig.get("event_key") or (sig.get("metadata") or {}).get("event_key") or ""),
                        strategy_tags=(str(sig["strategy"]),),
                    )
                )
        return recs

    with patch("tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon", side_effect=_synthesize):
        yield


def _drought_monitor_response(clock: _SimulatedClock, aoi: str) -> requests.Response:
    as_of_d = clock.now.astimezone(ET).date()
    obs_d = as_of_d - timedelta(days=(as_of_d.weekday() - 1) % 7)
    by_fips = {fips: state for state, fips in STATE_FIPS.items()}
    return _make_response([
        {"stateAbbreviation": by_fips[f], "mapDate": obs_d.strftime("%Y%m%d"), "statisticFormatID": 2, "none": 100, "d0": 0, "d1": 0, "d2": 0, "d3": 0, "d4": 0}
        for f in aoi.split(",")
    ])


def _build_runner(
    tmp_path: Path,
    *,
    price_source: ScenarioPriceSource,
    strategies: list[Any],
    size_profile: str = "5k",
    horizon: str = "30d",
    risk_gate: RiskGateSettings | None = None,
    risk_discipline: RiskDisciplineConfig | None = None,
    slippage_bps: str = "10",
) -> DailyRunner:
    cohort_cfg = CohortConfig(
        name=f"horizon_{horizon}_size_{size_profile}",
        state_dir=str(tmp_path / f"cohort_{horizon}_{size_profile}"),
        horizon=horizon,
        size_profile=size_profile,
        use_llm=False,
    )
    config = replace(
        DEFAULT_GENERATION_CONFIG,
        blocked_tickers=(),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
            bar_max_age_hours=24,
            slippage_bps=slippage_bps,
        ),
        risk_gate=risk_gate
        or replace(
            DEFAULT_GENERATION_CONFIG.risk_gate,
            min_position_value=100.0,
            max_position_pct=0.25,
            max_positions=8,
            per_strategy_max=3,
        ),
        risk_discipline=risk_discipline or DEFAULT_GENERATION_CONFIG.risk_discipline,
    )
    runner = DailyRunner(
        [cohort_cfg],
        config,
        generation_id="gen_901",
        generation_commit="19f88c5d0ccc0000000000000000000000000000",
        state_dir=tmp_path / "state",
        price_source=price_source,
        strategies=[],
    )
    runner.strategies = list(strategies)
    runner._active_strategy_names = frozenset(s.name for s in strategies)
    _wire_offline_research_data(runner)
    return runner


def _assert_conservation(runner: DailyRunner, start: date, end: date) -> int:
    checked = 0
    for cohort in runner.cohorts:
        snapshots = cohort.ledger.read_snapshots(start, end)
        assert snapshots
        for snap in snapshots:
            assert snap.valid is True
            assert (
                snap.cash + snap.long_market_value - snap.short_liability + snap.dividend_receivable
                == snap.net_equity
            )
            costs = snap.slippage_cost + snap.commission_cost + snap.other_fees + snap.borrow_cost + snap.financing_cost
            assert snap.gross_equity - costs == snap.net_equity
            checked += 1
    return checked


def _make_response(payload: Any, status: int = 200, *, headers: dict[str, str] | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = payload if isinstance(payload, bytes) else (payload if isinstance(payload, str) else json.dumps(payload)).encode("utf-8")
    resp._content_consumed = True
    resp.headers.update(headers or {})
    return resp


def _install_http_stub(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[..., requests.Response],
) -> None:
    """Intercept httpx, requests, and NOAA streaming HTTP calls cleanly."""

    def _handle_httpx(_self: Any, request: httpx.Request) -> httpx.Response:
        base_url = str(request.url).split("?", 1)[0]
        params = {k: (vs if len(vs) > 1 else vs[0]) for k in request.url.params if (vs := request.url.params.get_list(k))}
        kw: dict[str, Any] = {"params": params}
        if request.content:
            kw["json"] = json.loads(request.content.decode("utf-8"))
        resp = handler(request.method, base_url, **kw)
        return httpx.Response(resp.status_code, headers=dict(resp.headers), content=resp.content, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _handle_httpx)
    monkeypatch.setattr(requests.sessions.Session, "request", lambda _s, m, u, **kw: handler(m, u, **kw))
    monkeypatch.setattr("tradingagents.strategies.data_sources.noaa_yearly_source._yearly_http_get", lambda u, **kw: handler("GET", u, **kw))


# ===========================================================================
# 1. Dec 24 Half-Day (13:00 ET Cutoff) & 3-Day Holiday Gaps (Christmas / NY)
# ===========================================================================


class TestDec24HalfDayAndHolidayGaps:
    """Verify 13:00 ET half-day cutoffs, SIP readiness, holiday gaps, and 4-day borrow."""

    def test_dec24_half_day_cutoff_sip_readiness_and_christmas_gap_fill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec24, dec25, dec28 = date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 28)

        assert is_session(dec24) is True and is_session(dec25) is False
        assert next_session(dec24) == dec28
        assert session_close(dec24) == datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        assert session_close(dec24).astimezone(ET).hour == 13
        assert earnings_calendar_observed_at("2026-12-24", "amc") == datetime(2026, 12, 24, 18, 0, tzinfo=UTC)

        # AlpacaHistoricalSIPSource enforces 13:00 ET + 15m readiness on Dec 24.
        monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
        monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")
        sip = AlpacaHistoricalSIPSource(
            get=lambda url, **_kw: _make_response(
                {
                    "bars": {
                        "AAPL": [
                            {"t": "2026-12-24T05:00:00Z", "o": "100", "h": "102", "l": "99.5", "c": "101", "v": 1_200_000, "n": 18_500}
                        ]
                    },
                    "next_page_token": None,
                }
            )
        )
        assert sip.fetch_daily_bar("AAPL", dec24, now=datetime(2026, 12, 24, 18, 10, tzinfo=UTC)).failure == AlpacaBarFailure.SESSION_NOT_READY
        ready = sip.fetch_daily_bar("AAPL", dec24, now=datetime(2026, 12, 24, 18, 20, tzinfo=UTC))
        assert ready.failure is None and ready.bar is not None and ready.bar.close == Decimal("101")

        # SessionExecutor clock rejects 12:59 ET on Dec 24, accepts 13:20 ET.
        with pytest.raises(ValueError, match="precedes the exact XNYS close"):
            SessionExecutor._validate_clock(dec24, "epoch-1", datetime(2026, 12, 24, 17, 59, tzinfo=UTC))
        SessionExecutor._validate_clock(dec24, "epoch-1", datetime(2026, 12, 24, 18, 20, tzinfo=UTC))

        # DailyRunner: 12:30 ET timely vs 14:00 ET cutoff_late on Dec 24; fills Dec 28.
        clock = _SimulatedClock(datetime(2026, 12, 24, 18, 20, tzinfo=UTC))
        clock.install(monkeypatch)
        strat = ScriptedStrategy(
            "halfday_strat",
            schedule={
                "2026-12-24": [
                    _make_candidate("AAPL", dec24, strategy="halfday_strat", observed_at=datetime(2026, 12, 24, 17, 30, tzinfo=UTC)),
                    _make_candidate("MSFT", dec24, strategy="halfday_strat", observed_at=datetime(2026, 12, 24, 19, 0, tzinfo=UTC)),
                ]
            },
        )
        runner = _build_runner(tmp_path, price_source=ScenarioPriceSource(), strategies=[strat])
        try:
            with _patched_committee(0.20):
                row24 = next(iter(runner.run_daily(dec24.isoformat()).values()))
                assert row24["error"] is False and row24["execution_valid"] is True
                by_ticker = {s["ticker"]: s for s in row24["signals"]}
                assert by_ticker["MSFT"]["signal_id"] in row24["cutoff_late"]
                assert by_ticker["AAPL"]["signal_id"] not in row24["cutoff_late"]

                pending = runner.cohorts[0].ledger.pending_intents(dec28)
                assert len(pending) == 1 and pending[0].eligible_session == dec28

                clock.set_post_close(dec28)
                row28 = next(iter(runner.run_daily(dec28.isoformat()).values()))
                assert row28["execution_valid"] is True and len(row28["trades_opened"]) == 1
                assert _assert_conservation(runner, dec24, dec28) == 2
        finally:
            runner.close()

    def test_new_years_3day_holiday_gap_rollover_fill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec31, jan01, jan04 = date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 4)
        assert is_session(dec31) is True and is_session(jan01) is False and next_session(dec31) == jan04

        clock = _SimulatedClock(session_close(dec31) + timedelta(minutes=20))
        clock.install(monkeypatch)
        strat = ScriptedStrategy("ny_strat", schedule={"2026-12-31": [_make_candidate("NVDA", dec31, strategy="ny_strat")]})
        runner = _build_runner(tmp_path, price_source=ScenarioPriceSource(), strategies=[strat])
        try:
            with _patched_committee(0.20):
                assert next(iter(runner.run_daily(dec31.isoformat()).values()))["execution_valid"] is True
                pending = runner.cohorts[0].ledger.pending_intents(jan04)
                assert len(pending) == 1 and pending[0].eligible_session == jan04

                clock.set_post_close(jan04)
                row2 = next(iter(runner.run_daily(jan04.isoformat()).values()))
                assert row2["execution_valid"] is True and len(row2["trades_opened"]) == 1
                assert _assert_conservation(runner, dec31, jan04) == 2
        finally:
            runner.close()

    def test_short_borrow_accrues_4_calendar_days_across_christmas_holiday_gap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec23, dec24, dec28 = date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 28)
        assert (dec28 - dec24).days == 4

        clock = _SimulatedClock(session_close(dec23) + timedelta(minutes=20))
        clock.install(monkeypatch)
        short_cand = _make_candidate("TSLA", dec23, strategy="short_holiday_strat", direction="short", llm_conviction=0.85)
        strat = ScriptedStrategy("short_holiday_strat", schedule={"2026-12-23": [short_cand]})
        source = ScenarioPriceSource(default_price=Decimal("100"))
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="50k",
            risk_gate=RiskGateSettings(max_positions=10, max_position_pct=0.10, min_position_value=100.0, long_only=False),
            slippage_bps="0",
        )
        try:
            with _patched_committee(0.05, confidence=1.0):
                assert next(iter(runner.run_daily(dec23.isoformat()).values()))["execution_valid"] is True
                cohort = runner.cohorts[0]

                clock.set_post_close(dec24)
                b24 = SessionExecutor.fetch_input_bundle(dec24, ("BIL", "SPY", "TSLA"), source, ("SPY", "BIL"))
                assert cohort.executor.execute_open_and_mark(dec24, runner._epoch_id, b24, {"TSLA": Decimal("0.02")}, clock.now).valid
                assert len(cohort.ledger.read_fills(dec24, dec24)) == 1

                clock.set_post_close(dec28)
                b28 = SessionExecutor.fetch_input_bundle(dec28, ("BIL", "SPY", "TSLA"), source, ("SPY", "BIL"))
                res28 = cohort.executor.execute_open_and_mark(dec28, runner._epoch_id, b28, {"TSLA": Decimal("0.02")}, clock.now)
                assert res28.valid and res28.snapshot is not None
                expected_borrow = (Decimal("2500") * Decimal("0.02") * Decimal("4") / Decimal("365")).quantize(Decimal("0.0001"))
                assert res28.snapshot.borrow_cost == expected_borrow
                assert _assert_conservation(runner, dec23, dec28) == 3
        finally:
            runner.close()


# ===========================================================================
# 2. Year Rollover 2026 -> 2027 (CFTC Socrata, FRED, USASpending, USDA/NOAA)
# ===========================================================================


class TestYearRollover2026To2027:
    """Drive real data-source parsers across the 2026 -> 2027 calendar boundary."""

    def test_cross_year_windows_cftc_fred_usaspending_usda_noaa(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRED_API_KEY", "offline-fred")
        monkeypatch.setenv("USDA_NASS_API_KEY", "offline-usda")
        monkeypatch.setenv("EVENTEDGE_SOURCE_CACHE_DIR", str(tmp_path / "cache"))
        monkeypatch.setitem(sys.modules, "cot_reports", ModuleType("cot_reports"))

        clock = _SimulatedClock(datetime(2026, 12, 31, 21, 20, tzinfo=UTC))
        clock.install(monkeypatch)
        trace: list[tuple[str, str, dict[str, Any]]] = []
        fred_requests: list[tuple[str, dict[str, Any]]] = []

        def _http(method: str, url: str, **kwargs: Any) -> requests.Response:
            params = dict(kwargs.get("params") or {})
            body = kwargs.get("json")
            trace.append((method.upper(), url, params if not body else {"params": params, "json": body}))

            if url == "https://publicreporting.cftc.gov/resource/72hh-3qpy.json":
                dates = re.findall(r"'(\d{4}-\d{2}-\d{2})T", str(params.get("$where", "")))
                assert len(dates) == 2
                tuesdays = pd.date_range(dates[0], dates[1], freq="W-TUE")
                return _make_response(
                    [
                        {
                            "market_and_exchange_names": mkt,
                            "report_date_as_yyyy_mm_dd": f"{day.date().isoformat()}T00:00:00.000",
                            "m_money_positions_long_all": str(10_000 + (i % 17) * 250),
                            "m_money_positions_short_all": str(8_000 + (i % 11) * 150),
                        }
                        for mkt in COMMODITY_CODES.values()
                        for i, day in enumerate(tuesdays)
                    ]
                )

            if "api.usaspending.gov" in url:
                tp = (body or {})["filters"]["time_period"][0]
                awards = [
                    {
                        "generated_internal_id": "CONT_AWD_DEC2026",
                        "Award ID": "AWD-2026-DEC",
                        "Recipient Name": "LOCKHEED MARTIN CORP",
                        "Recipient UEI": "ZQM3B1N5K999",
                        "Award Amount": 120_000_000.0,
                        "Awarding Agency": "Department of Defense",
                        "Base Obligation Date": "2026-12-22",
                        "Start Date": "2026-12-22",
                        "Last Modified Date": "2026-12-22 14:00:00",
                    }
                ]
                if tp["end_date"] >= "2027-01-04":
                    awards.append(
                        {
                            **awards[0],
                            "generated_internal_id": "CONT_AWD_JAN2027",
                            "Award ID": "AWD-2027-JAN",
                            "Award Amount": 95_000_000.0,
                            "Base Obligation Date": "2027-01-04",
                            "Start Date": "2027-01-04",
                            "Last Modified Date": "2027-01-04 14:00:00",
                        }
                    )
                return _make_response({"results": awards, "page_metadata": {"page": 1, "hasNext": False}})

            if "api.stlouisfed.org/fred/series/observations" in url:
                sid = str(params["series_id"])
                rt = str(params["realtime_start"])
                fred_requests.append((sid, dict(params)))
                freq = "MS" if sid in {"UNRATE", "CPIAUCSL", "PAYEMS", "FEDFUNDS"} else ("W-THU" if sid == "ICSA" else "B")
                dates = pd.date_range(str(params["observation_start"]), min(str(params["observation_end"]), rt), freq=freq)
                val = {"BAMLH0A0HYM2": 3.4, "BAMLC0A4CBBB": 1.2, "UNRATE": 4.1, "CPIAUCSL": 321.5, "PAYEMS": 160_500.0, "ICSA": 212_000.0, "FEDFUNDS": 4.25, "VIXCLS": 17.5, "T10Y2Y": 0.35}.get(sid, 2.0)
                obs = [{"date": d.date().isoformat(), "value": f"{val:.2f}", "realtime_start": rt, "realtime_end": rt} for d in dates]
                return _make_response({"count": len(obs), "offset": 0, "limit": 100000, "observations": obs})

            if "usdmdataservices.unl.edu" in url:
                return _drought_monitor_response(clock, str(params["aoi"]))

            raise AssertionError(f"unexpected HTTP request: {method} {url}")

        _install_http_stub(monkeypatch, _http)
        monkeypatch.setattr(
            yfinance,
            "download",
            lambda tickers, **_kw: pd.DataFrame(
                {(f, s): [1_000_000 if f == "Volume" else 100.0] * 3 for s in ([tickers] if isinstance(tickers, str) else list(tickers)) for f in ("Open", "High", "Low", "Close", "Volume")},
                index=pd.DatetimeIndex([pd.Timestamp("2026-12-30"), pd.Timestamp("2026-12-31"), pd.Timestamp("2027-01-04")]),
            ),
        )

        svc = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)
        sources = {"cftc", "fred", "usaspending", "usda", "noaa", "drought_monitor"}

        # 2026-12-31: winter wheat already targets reporting_year=2027.
        data_2026 = svc.fetch_all_data("2026-10-01", "2026-12-31", needed_sources=sources)
        assert "error" not in data_2026["cftc"] and "error" not in data_2026["fred"]
        assert data_2026["noaa"]["off_season_skipped"] is True and data_2026["usda"]["off_season_skipped"] is True
        assert data_2026["usda"]["coverage"]["crops"]["CORN"]["reporting_year"] == 2026
        assert data_2026["usda"]["coverage"]["crops"]["WHEAT"]["reporting_year"] == 2027
        assert condition_scope("WHEAT", "2026-11-20")["reporting_year"] == 2027
        assert condition_scope("WHEAT", "2026-11-20")["active_classes"] == ["WINTER"]

        # 2027-01-04: cross-year windows across CFTC, FRED, USASpending, USDA, NOAA.
        trace.clear()
        fred_requests.clear()
        clock.now = datetime(2027, 1, 4, 21, 20, tzinfo=UTC)
        data_2027 = svc.fetch_all_data("2026-10-01", "2027-01-04", needed_sources=sources)

        assert "error" not in data_2027["cftc"]
        cftc_calls = [p for _, u, p in trace if "publicreporting.cftc.gov" in u]
        assert len(cftc_calls) == 1
        cftc_dates = re.findall(r"'(\d{4}-\d{2}-\d{2})T", cftc_calls[0]["$where"])
        assert cftc_dates[0].startswith("2025-") and cftc_dates[1] == "2027-01-04"
        assert set(COMMODITY_CODES.keys()).issubset(set(data_2027["cftc"].keys()))

        assert "error" not in data_2027["fred"] and data_2027["fred"]["vintage"]["as_of"] == "2027-01-04"
        assert fred_requests and all(
            fp["observation_start"] <= "2025-07-04" and fp["observation_end"] == "2027-01-04" and fp["realtime_start"] == "2027-01-04"
            for _, fp in fred_requests
        )
        hy = data_2027["fred"]["BAMLH0A0HYM2"]
        assert hy.index.min().year <= 2026 and hy.index.max().year == 2027

        usa_calls = [p for _, u, p in trace if "api.usaspending.gov" in u]
        tp = usa_calls[0]["json"]["filters"]["time_period"][0]
        assert tp["start_date"] == "2026-12-05" and tp["end_date"] == "2027-01-04"
        award_years = {str(c.get("start_date") or c.get("action_date") or "")[:4] for c in data_2027["usaspending"]["data"]["contracts"]}
        assert {"2026", "2027"}.issubset(award_years)

        assert data_2027["noaa"]["off_season_skipped"] is True and data_2027["usda"]["off_season_skipped"] is True
        assert all(crop["reporting_year"] == 2027 for crop in data_2027["usda"]["coverage"]["crops"].values())
        assert not any("ncei.noaa.gov" in u or "quickstats.nass.usda.gov" in u for _, u, _ in trace)


# ===========================================================================
# 3. March 2027 DST Spring-Forward (-05:00 -> -04:00) & November Fall-Back
# ===========================================================================


class TestMarch2027DSTTransition:
    """Verify DST transitions across session clocks, CFTC, SIP, and DailyRunner."""

    def test_dst_spring_forward_and_fall_back_clocks_sip_and_cutoffs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fri_est, mon_edt, tue_edt = date(2027, 3, 12), date(2027, 3, 15), date(2027, 3, 16)

        assert session_open(fri_est) == datetime(2027, 3, 12, 14, 30, tzinfo=UTC)
        assert session_close(fri_est) == datetime(2027, 3, 12, 21, 0, tzinfo=UTC)
        assert session_open(mon_edt) == datetime(2027, 3, 15, 13, 30, tzinfo=UTC)
        assert session_close(mon_edt) == datetime(2027, 3, 15, 20, 0, tzinfo=UTC)
        assert exchange_date(datetime(2027, 3, 13, 4, 30, tzinfo=UTC)) == date(2027, 3, 12)
        assert exchange_date(datetime(2027, 3, 15, 4, 30, tzinfo=UTC)) == date(2027, 3, 15)

        # CFTC Friday 15:30 ET release shifts from 20:30 UTC (EST) to 19:30 UTC (EDT).
        assert _report_freshness_scope("2027-03-12", "2027-03-12T20:35:00+00:00")["expected_release_at"] == "2027-03-12T15:30:00-05:00"
        assert _report_freshness_scope("2027-03-19", "2027-03-19T19:35:00+00:00")["expected_release_at"] == "2027-03-19T15:30:00-04:00"

        # Alpaca SIP enforces exact ET-midnight UTC bar timestamp shift (T05:00:00Z -> T04:00:00Z).
        monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
        monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")

        def _sip(stamp: str) -> AlpacaHistoricalSIPSource:
            return AlpacaHistoricalSIPSource(
                get=lambda _u, **_kw: _make_response(
                    {"bars": {"AAPL": [{"t": stamp, "o": "150", "h": "152", "l": "149", "c": "151", "v": 500_000, "n": 8_000}]}, "next_page_token": None}
                )
            )

        assert _sip("2027-03-12T05:00:00Z").fetch_daily_bar("AAPL", fri_est, now=datetime(2027, 3, 12, 21, 20, tzinfo=UTC)).failure is None
        assert _sip("2027-03-15T05:00:00Z").fetch_daily_bar("AAPL", mon_edt, now=datetime(2027, 3, 15, 20, 20, tzinfo=UTC)).failure == AlpacaBarFailure.INVALID_RESPONSE
        assert _sip("2027-03-15T04:00:00Z").fetch_daily_bar("AAPL", mon_edt, now=datetime(2027, 3, 15, 20, 20, tzinfo=UTC)).failure is None

        # Same 20:30 UTC wall-clock hour is timely on Fri EST (15:30 ET) and cutoff_late on Mon EDT (16:30 ET).
        clock = _SimulatedClock(datetime(2027, 3, 12, 21, 20, tzinfo=UTC))
        clock.install(monkeypatch)
        strat = ScriptedStrategy(
            "dst_strat",
            schedule={
                "2027-03-12": [_make_candidate("AAPL", fri_est, strategy="dst_strat", observed_at=datetime(2027, 3, 12, 20, 30, tzinfo=UTC))],
                "2027-03-15": [
                    _make_candidate("MSFT", mon_edt, strategy="dst_strat", observed_at=datetime(2027, 3, 15, 20, 30, tzinfo=UTC)),
                    _make_candidate("AMZN", mon_edt, strategy="dst_strat", observed_at=datetime(2027, 3, 15, 19, 30, tzinfo=UTC)),
                ],
            },
        )
        runner = _build_runner(tmp_path, price_source=ScenarioPriceSource(), strategies=[strat])
        try:
            with _patched_committee(0.20):
                r_fri = next(iter(runner.run_daily(fri_est.isoformat()).values()))
                assert r_fri["execution_valid"] is True and not r_fri["cutoff_late"]

                clock.set_post_close(mon_edt)
                r_mon = next(iter(runner.run_daily(mon_edt.isoformat()).values()))
                assert r_mon["execution_valid"] is True and len(r_mon["trades_opened"]) == 1
                mon_by_tk = {s["ticker"]: s for s in r_mon["signals"]}
                assert mon_by_tk["MSFT"]["signal_id"] in r_mon["cutoff_late"]
                assert mon_by_tk["AMZN"]["signal_id"] not in r_mon["cutoff_late"]

                clock.set_post_close(tue_edt)
                r_tue = next(iter(runner.run_daily(tue_edt.isoformat()).values()))
                assert r_tue["execution_valid"] is True and len(r_tue["trades_opened"]) == 1
                assert _assert_conservation(runner, fri_est, tue_edt) == 3
        finally:
            runner.close()

        # November 2027 fall-back DST (Sun Nov 7: EDT -04:00 -> EST -05:00).
        fri_nov, mon_nov = date(2027, 11, 5), date(2027, 11, 8)
        assert session_open(fri_nov) == datetime(2027, 11, 5, 13, 30, tzinfo=UTC)
        assert session_close(fri_nov) == datetime(2027, 11, 5, 20, 0, tzinfo=UTC)
        assert session_open(mon_nov) == datetime(2027, 11, 8, 14, 30, tzinfo=UTC)
        assert session_close(mon_nov) == datetime(2027, 11, 8, 21, 0, tzinfo=UTC)


# ===========================================================================
# 4. April 1, 2027 Growing-Season Flip (NOAA & USDA off_season -> active)
# ===========================================================================


class TestApril2027GrowingSeasonFlip:
    """Verify NOAA (Apr 1) and USDA (Apr 15 winter wheat, Jun 15 all) season flips."""

    def test_march_off_season_to_april_active_noaa_usda_and_weather_ag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("USDA_NASS_API_KEY", "offline-usda")
        monkeypatch.setenv("EVENTEDGE_SOURCE_CACHE_DIR", str(tmp_path / "season_cache"))

        clock = _SimulatedClock(datetime(2027, 3, 31, 20, 20, tzinfo=UTC))
        clock.install(monkeypatch)
        noaa_requests: list[str] = []
        usda_requests: list[dict[str, Any]] = []
        noaa_lag_days = {"value": 0}

        def _http(method: str, url: str, **kwargs: Any) -> requests.Response:
            params = dict(kwargs.get("params") or {})

            if "ncei.noaa.gov/access/services/data/v1" in url:
                noaa_requests.append(url)
                qs = parse_qs(urlparse(url).query)
                end_d = date.fromisoformat(qs["endDate"][0]) - timedelta(days=noaa_lag_days["value"])
                days = pd.date_range(qs["startDate"][0], end_d.isoformat(), freq="D")
                lines = ["STATION,DATE,TMAX,TMAX_ATTRIBUTES,TMIN,TMIN_ATTRIBUTES,PRCP,PRCP_ATTRIBUTES"]
                lines.extend(
                    f'{st},{day.date().isoformat()},360,",,W",180,",,W",0,",,W"'
                    for st in sorted(CORN_BELT_STATIONS)
                    for day in days
                )
                return _make_response("\n".join(lines) + "\n", headers={"Content-Type": "text/csv"})

            if "quickstats.nass.usda.gov" in url:
                usda_requests.append(dict(params))
                as_of_d = clock.now.astimezone(ET).date()
                prior_sun = as_of_d - timedelta(days=(as_of_d.weekday() + 1) % 7)
                commodity = str(params["commodity_desc"])
                scope = condition_scope(commodity, as_of_d.isoformat())
                st_param = params["state_alpha"]
                allowed = set(st_param) if isinstance(st_param, list) else set(str(st_param).split(","))
                rows = [
                    {
                        "commodity_desc": commodity,
                        "year": params["year"],
                        "state_alpha": st,
                        "class_desc": cls,
                        "week_ending": (prior_sun - timedelta(weeks=wk)).isoformat(),
                        "unit_desc": unit,
                        "Value": val,
                    }
                    for cls, states in scope["class_states"].items()
                    for st in states
                    if st in allowed
                    for wk in (1, 0)
                    for unit, val in (
                        ("PCT GOOD", "42" if wk == 0 else "50"),
                        ("PCT EXCELLENT", "15" if wk == 0 else "20"),
                        ("PCT FAIR", "25" if wk == 0 else "20"),
                        ("PCT POOR", "13" if wk == 0 else "8"),
                        ("PCT VERY POOR", "5" if wk == 0 else "2"),
                    )
                ]
                return _make_response({"data": rows})

            if "usdmdataservices.unl.edu" in url:
                return _drought_monitor_response(clock, str(params["aoi"]))

            raise AssertionError(f"unexpected HTTP call: {method} {url}")

        _install_http_stub(monkeypatch, _http)
        svc = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)
        strategy = WeatherAgStrategy()
        ag_prices = {tk: _offline_price_series(tk, date(2027, 1, 4), date(2027, 6, 20)) for tk in AG_TICKERS_FULL.values()}

        # 1) March 31: both NOAA & USDA off_season_skipped; winter ticker subset only.
        noaa_mar = svc.fetch_noaa_data("2027-03-31", "2027-03-31")
        usda_mar = svc.fetch_usda_data("2027-03-31", "2027-03-31")
        drought_mar = svc.fetch_drought_data("2027-03-31", "2027-03-31")
        assert noaa_mar["off_season_skipped"] is True and noaa_mar["in_growing_season"] is False
        assert usda_mar["off_season_skipped"] is True and not noaa_requests and not usda_requests

        cands_mar = strategy.screen(
            {"yfinance": {"prices": ag_prices}, "noaa": noaa_mar, "usda": usda_mar, "drought_monitor": {**drought_mar, "composite_score": 2.5}},
            "2027-03-31",
            strategy.get_default_params("30d"),
        )
        winter_tickers = {AG_TICKERS_FULL[k] for k in AG_TICKERS_WINTER}
        assert cands_mar and {c.ticker for c in cands_mar} <= winter_tickers

        # 2) April 1: NOAA flips to active 22-station fetch; WeatherAg expands to full 16 tickers.
        clock.now = datetime(2027, 4, 1, 20, 20, tzinfo=UTC)
        noaa_apr1 = svc.fetch_noaa_data("2027-04-01", "2027-04-01")
        usda_apr1 = svc.fetch_usda_data("2027-04-01", "2027-04-01")
        drought_apr1 = svc.fetch_drought_data("2027-04-01", "2027-04-01")
        assert len(noaa_requests) == 1 and noaa_apr1.get("off_season_skipped") is not True
        assert noaa_apr1["in_growing_season"] is True and noaa_apr1["states_reporting"] == 10 and noaa_apr1["coverage"]["complete"] is True
        assert usda_apr1["off_season_skipped"] is True and not usda_requests

        cands_apr1 = strategy.screen(
            {"yfinance": {"prices": ag_prices}, "noaa": noaa_apr1, "usda": usda_apr1, "drought_monitor": drought_apr1},
            "2027-04-01",
            strategy.get_default_params("30d"),
        )
        assert cands_apr1 and ({c.ticker for c in cands_apr1} & (set(AG_TICKERS_FULL.values()) - winter_tickers))

        # 3) April 15: USDA WINTER WHEAT flips active (CORN/SOYBEANS still off_season_skipped).
        clock.now = datetime(2027, 4, 15, 20, 20, tzinfo=UTC)
        usda_apr15 = svc.fetch_usda_data("2027-04-15", "2027-04-15")
        assert "error" not in usda_apr15 and usda_apr15["coverage"]["complete"] is True
        assert [r["commodity_desc"] for r in usda_requests] == ["WHEAT"]
        assert usda_apr15["coverage"]["crops"]["CORN"]["off_season_skipped"] is True
        assert usda_apr15["coverage"]["crops"]["SOYBEANS"]["off_season_skipped"] is True

        # 4) June 15: USDA CORN, SOYBEANS, and WHEAT all active.
        usda_requests.clear()
        clock.now = datetime(2027, 6, 15, 20, 20, tzinfo=UTC)
        usda_jun15 = svc.fetch_usda_data("2027-06-15", "2027-06-15")
        assert "error" not in usda_jun15 and usda_jun15["coverage"]["complete"] is True
        assert {r["commodity_desc"] for r in usda_requests} == {"CORN", "SOYBEANS", "WHEAT"}

        # 5) Realistic 1-day NOAA publication lag on April 1 (selected_end = 2027-03-31).
        noaa_lag_days["value"] = 1
        clock.now = datetime(2027, 4, 1, 20, 20, tzinfo=UTC)
        svc_lag = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)
        svc_lag.registry.get("noaa")._cache_dir = tmp_path / "lagged_cache"
        noaa_lag = svc_lag.fetch_noaa_data("2027-04-01", "2027-04-01")
        assert "error" not in noaa_lag and noaa_lag["coverage"]["complete"] is True
        assert noaa_lag["observation_lag_days"] == 1 and noaa_lag["observation_date"] == "2027-03-31"


# ===========================================================================
# 5. Signal Maturity Outcomes (5d, 10d, 20d, 30d + 60d + Delisted Resilience)
# ===========================================================================


class TestSignalMaturityOutcomes:
    """Verify _record_due_outcomes fires cleanly at each exact maturity window."""

    def test_due_outcomes_fire_at_5d_10d_20d_30d_and_60d_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert OUTCOME_WINDOWS == (5, 10, 20, 30)
        sessions = _xnys_sessions(date(2027, 1, 4), 62)
        s0, entry_session = sessions[0], sessions[1]
        due_map = {w: held_session(entry_session, w) for w in OUTCOME_WINDOWS}
        due_60 = held_session(entry_session, 60)

        bar_overrides = {
            ("AAPL", sess): (Decimal("100") + Decimal(i), Decimal("101") + Decimal(i), Decimal("99") + Decimal(i), Decimal("100.5") + Decimal(i))
            for i, sess in enumerate(sessions)
        }
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)
        strat = ScriptedStrategy("maturity_strat", schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="maturity_strat")]})
        source = ScenarioPriceSource(bar_overrides=bar_overrides)
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            with _patched_committee(0.15):
                store = runner._metric_store
                for sess in sessions[:32]:
                    clock.set_post_close(sess)
                    assert next(iter(runner.run_daily(sess.isoformat()).values()))["execution_valid"] is True
                    matured = {o.holding_sessions: o for o in store.read_outcomes(runner._epoch_id)}
                    expected = {w for w, due_d in due_map.items() if sess >= due_d}
                    assert set(matured.keys()) == expected
                    for w in expected:
                        rec = matured[w]
                        entry_open = bar_overrides[("AAPL", entry_session)][0]
                        exit_close = bar_overrides[("AAPL", due_map[w])][3]
                        assert rec.status == "valid" and rec.entry_price == entry_open and rec.exit_price == exit_close
                        assert rec.raw_return == (exit_close - entry_open) / entry_open == rec.signed_return

                # Idempotent replay on 30d maturity session must not duplicate outcomes.
                before = len(store.read_outcomes(runner._epoch_id))
                runner.run_daily(due_map[30].isoformat())
                assert len(store.read_outcomes(runner._epoch_id)) == before

                # 60d horizon calculation via OutcomeCalculator over exact XNYS bars.
                sig = runner.cohorts[0].ledger.read_signals(s0, s0)[0]
                metric_sig = SignalMetricRecord(
                    sig.event_key, sig.signal_id, sig.epoch_id, sig.policy_id, sig.strategy, sig.ticker, sig.direction, sig.decision_at, sig.reference_session
                )
                bars_60 = {
                    **source.get_daily_bars(["AAPL"], entry_session, entry_session, adjusted=False),
                    **source.get_daily_bars(["AAPL"], due_60, due_60, adjusted=False),
                }
                out_60 = OutcomeCalculator().build(metric_sig, 60, bars_60)
                assert out_60.status == "valid" and out_60.exit_session == due_60
                assert out_60.raw_return == (bar_overrides[("AAPL", due_60)][3] - bar_overrides[("AAPL", entry_session)][0]) / bar_overrides[("AAPL", entry_session)][0]
                assert _assert_conservation(runner, s0, sessions[31]) == 32
        finally:
            runner.close()

    def test_delisted_signal_outcome_fails_gracefully_without_aborting_tier1_accounting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 1, 11), 8)
        s0, s_entry = sessions[0], sessions[1]
        due_5d = held_session(s_entry, 5)
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)
        strat = ScriptedStrategy("delist_strat", schedule={s0.isoformat(): [_make_candidate("DLST", s0, strategy="delist_strat")]})

        class _DelistingPriceSource(ScenarioPriceSource):
            def get_daily_bars(self, tickers: list[str], start_session: date, end_session_inclusive: date, adjusted: bool = False) -> dict[tuple[str, date], MarketBar]:
                bars = super().get_daily_bars(tickers, start_session, end_session_inclusive, adjusted=adjusted)
                if start_session >= due_5d:
                    bars.pop(("DLST", start_session), None)
                return bars

        runner = _build_runner(tmp_path, price_source=_DelistingPriceSource(default_price=Decimal("50")), strategies=[strat])
        try:
            with _patched_committee(abstain=True):
                for sess in sessions:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["error"] is False and row["execution_valid"] is True

                outcomes = [o for o in runner._metric_store.read_outcomes(runner._epoch_id) if o.ticker == "DLST" and o.holding_sessions == 5]
                assert len(outcomes) == 1 and outcomes[0].status == "invalid" and outcomes[0].invalid_reason == "missing_exit_bar"
                assert _assert_conservation(runner, s0, sessions[-1]) == len(sessions)
        finally:
            runner.close()


# ===========================================================================
# 6. First 30d Horizon Exit, Resting-Stop Intraday/Gap, & 7-Day Cooldown
# ===========================================================================


class TestHorizonExitRestingStopAndCooldown:
    """Verify 30d horizon exit, resting-stop triggers, and 7-session cooldown."""

    def test_first_30d_horizon_exit_supersedes_resting_stop_without_cooldown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert HORIZON_PARAMS["30d"]["hold_days_default"] == 25
        sessions = _xnys_sessions(date(2027, 1, 4), 24)
        s0, s_entry = sessions[0], sessions[1]
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        real_ec = EarningsCallStrategy()
        strat = ScriptedStrategy(
            "earnings_call",
            schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="earnings_call")]},
            use_horizon_default=True,
            exit_fn=real_ec.check_exit,
        )
        runner = _build_runner(
            tmp_path,
            price_source=ScenarioPriceSource(default_price=Decimal("100")),
            strategies=[strat],
            horizon="30d",
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=7),
        )
        try:
            with _patched_committee(0.20):
                ledger = runner.cohorts[0].ledger
                exit_staged: date | None = None
                exit_filled: date | None = None
                for sess in sessions:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["execution_valid"] is True

                    if sess == s_entry:
                        pending_exits = ledger.pending_exit_intents("AAPL")
                        assert len(pending_exits) == 1 and pending_exits[0].price_rule == "resting_stop"

                    if exit_staged is None and (sess - s_entry).days >= 25:
                        exit_staged = sess
                        pending_exits = ledger.pending_exit_intents("AAPL")
                        assert len(pending_exits) == 1 and pending_exits[0].price_rule == "next_session_open"
                        cancelled = ledger.connection.execute(
                            "SELECT terminal_reason FROM order_intents WHERE price_rule = 'resting_stop' AND status = 'cancelled'"
                        ).fetchall()
                        assert len(cancelled) == 1 and "superseded" in str(cancelled[0]["terminal_reason"])
                    elif exit_staged is not None and exit_filled is None:
                        exit_filled = sess
                        assert len(row["trades_closed"]) == 1 and ledger.open_positions() == []
                        assert ledger.cooling_tickers(sess, 7) == set()
                        break

                assert exit_staged is not None and exit_filled is not None
                assert _assert_conservation(runner, s0, exit_filled) >= 18
        finally:
            runner.close()

    def test_resting_stop_intraday_drop_gap_down_and_7day_reentry_cooldown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 2, 1), 11)
        s0, s_stop = sessions[0], sessions[2]
        s_cool_mid, s_cool_last, s_unblocked = sessions[5], sessions[8], sessions[9]

        bar_overrides = {
            # AAPL: intraday drop through $92 stop -> fills at exact $92.00
            ("AAPL", s_stop): (Decimal("97"), Decimal("98"), Decimal("90"), Decimal("93")),
            # MSFT: gap-down open below $92 stop -> fills at $85.00 (bar.open)
            ("MSFT", s_stop): (Decimal("85"), Decimal("88"), Decimal("84"), Decimal("86")),
        }
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)
        strat = ScriptedStrategy(
            "stop_strat",
            schedule={
                s0.isoformat(): [
                    _make_candidate("AAPL", s0, strategy="stop_strat", event_key="ev-aapl-1"),
                    _make_candidate("MSFT", s0, strategy="stop_strat", event_key="ev-msft-1"),
                ],
                previous_session(s_cool_mid).isoformat(): [_make_candidate("AAPL", previous_session(s_cool_mid), strategy="stop_strat", event_key="ev-cool-mid")],
                previous_session(s_cool_last).isoformat(): [_make_candidate("AAPL", previous_session(s_cool_last), strategy="stop_strat", event_key="ev-cool-last")],
                previous_session(s_unblocked).isoformat(): [_make_candidate("AAPL", previous_session(s_unblocked), strategy="stop_strat", event_key="ev-unblocked")],
            },
        )
        runner = _build_runner(
            tmp_path,
            price_source=ScenarioPriceSource(default_price=Decimal("100"), bar_overrides=bar_overrides),
            strategies=[strat],
            size_profile="10k",
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=7),
            slippage_bps="0",
        )
        try:
            with _patched_committee(0.15):
                ledger = runner.cohorts[0].ledger
                for sess in sessions[:10]:
                    clock.set_post_close(sess)
                    assert next(iter(runner.run_daily(sess.isoformat()).values()))["execution_valid"] is True

                fills_by_tk = {ledger.signals_for_intent(f.intent_id)[0].ticker: f for f in ledger.read_fills(s_stop, s_stop)}
                assert fills_by_tk["AAPL"].fill_price == Decimal("92.00")
                assert fills_by_tk["MSFT"].fill_price == Decimal("85")

                rejected = ledger.connection.execute(
                    "SELECT eligible_session, terminal_reason FROM order_intents WHERE side = 'buy' AND status = 'rejected' ORDER BY eligible_session"
                ).fetchall()
                assert [r["eligible_session"] for r in rejected] == [s_cool_mid.isoformat(), s_cool_last.isoformat()]
                assert all("cooldown:" in str(r["terminal_reason"]) for r in rejected)

                unblocked_fills = ledger.read_fills(s_unblocked, s_unblocked)
                assert len(unblocked_fills) == 1 and unblocked_fills[0].side == "buy"
                assert _assert_conservation(runner, s0, sessions[9]) == 10
        finally:
            runner.close()
