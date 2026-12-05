"""Deterministic full-year lifecycle & calendar boundary simulation suite.

Drives authentic EventEdge multi-session runs across every dormant calendar
and lifecycle transition completely offline (zero live sockets; only external
HTTP/SDK/LLM boundaries are stubbed — SQLite, PortfolioLedger, SessionExecutor,
ExecutionBridge, RiskGate, PortfolioPolicy, OutcomeCalculator, GenerationManager,
and real data-source parsers execute unmodified):

1. Dec 24 half-day (13:00 ET close cutoff) & 3-day holiday gaps (Christmas / New Year's).
2. Year rollover 2026 -> 2027 (CFTC Socrata, FRED, USASpending, USDA/NOAA reporting years).
3. March 2027 DST transition (America/New_York -05:00 -> -04:00).
4. April 1, 2027 growing-season flip (NOAA & USDA off_season_skipped -> active fetching).
5. Signal maturity outcomes (5d, 10d, 20d, 30d production windows + 60d horizon).
6. First 30d horizon exit, resting-stop intraday drop / gap-down, and 7-day re-entry cooldown.
7. Corporate actions on open lots: stock split, cash dividend ex-date -> payment-date settlement.
8. Risk-gate saturation & sizing guards: max_positions=8, per_strategy_max=3,
   daily_loss_limit_pct=0.03, max_drawdown_pct=0.15, VIX > 25 stressed regime,
   open-gap chase trim & rejection (max_open_chase_pct=0.05).
9. Long-run state limits: run_history > _MAX_RUN_HISTORY (100), SQLite-backed
   _count_completed_sessions(), PRAGMA quick_check == "ok", and exact Decimal
   cash/equity conservation across every session snapshot.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib
import json
import math
from pathlib import Path
import re
import socket
import sqlite3
import sys
from types import ModuleType
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest
import requests
import yfinance

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies import http_client
from tradingagents.strategies.config import (
    ACTIVE_STRATEGIES,
    CohortConfig,
    HORIZON_PARAMS,
    PortfolioPolicyConfig as ConfigPortfolioPolicy,
    RiskDisciplineConfig,
    RiskGateSettings,
    build_cohorts_for_config,
)
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.cftc_source import (
    COMMODITY_CODES,
    _report_freshness_scope,
)
from tradingagents.strategies.data_sources.drought_monitor_source import STATE_FIPS
from tradingagents.strategies.data_sources.enrichment_source import EnrichmentSource
from tradingagents.strategies.data_sources.noaa_yearly_source import CORN_BELT_STATIONS
from tradingagents.strategies.data_sources.usda_source import condition_scope
from tradingagents.strategies.execution import (
    CorporateAction,
    MarketBar,
)
from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaBarFailure,
    AlpacaHistoricalSIPSource,
)
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.metrics.models import OUTCOME_WINDOWS, SignalMetricRecord
from tradingagents.strategies.metrics.outcomes import OutcomeCalculator
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.weather_ag import (
    AG_TICKERS_FULL,
    AG_TICKERS_WINTER,
    WeatherAgStrategy,
)
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.event_identity import (
    earnings_calendar_observed_at,
)
from tradingagents.strategies.orchestration.generation_manager import (
    _MAX_RUN_HISTORY,
    GenerationManager,
    _count_completed_sessions,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    XNYSCalendar,
    exchange_date,
    held_session,
    is_session,
    next_session,
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation


ET = ZoneInfo("America/New_York")
UTC = timezone.utc
XNYS = XNYSCalendar()


# ---------------------------------------------------------------------------
# Offline network isolation (guaranteed across every test in this module)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _forbid_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail immediately if any code path attempts a live network connection."""

    def _blocked(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("live socket access is forbidden in full-year lifecycle tests")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setitem(sys.modules, "openbb", None)
    monkeypatch.setattr(EnrichmentSource, "is_available", lambda _self: False)
    monkeypatch.setattr(request_policy, "PROVIDER_LIMITS", {})
    monkeypatch.setattr(request_policy.time, "sleep", lambda _s: None)
    http_client.close_http_client()


# ---------------------------------------------------------------------------
# Shared deterministic simulation helpers
# ---------------------------------------------------------------------------


def _xnys_sessions(start: date, count: int) -> list[date]:
    """Return *count* consecutive XNYS sessions starting at or after *start*."""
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
            "tradingagents.strategies.orchestration.generation_manager",
            "tradingagents.strategies.execution.price_source",
        ):
            mod = importlib.import_module(mod_name)
            monkeypatch.setattr(mod, "datetime", _FixedDatetime)

        ny_date = lambda: clock.now.astimezone(ET).date().isoformat()
        iso_now = lambda: clock.now.isoformat()

        for src_name in ("cftc_source", "noaa_yearly_source", "usda_source", "drought_monitor_source", "usaspending_source"):
            mod = importlib.import_module(f"tradingagents.strategies.data_sources.{src_name}")
            if hasattr(mod, "current_session_date"):
                monkeypatch.setattr(mod, "current_session_date", ny_date)
            if hasattr(mod, "current_vintage_date"):
                monkeypatch.setattr(mod, "current_vintage_date", ny_date)
            if hasattr(mod, "acquisition_time"):
                monkeypatch.setattr(mod, "acquisition_time", iso_now)
            if hasattr(mod, "_now"):
                monkeypatch.setattr(mod, "_now", iso_now)

        monkeypatch.setattr(
            "tradingagents.strategies.data_sources.evidence.acquisition_time",
            iso_now,
        )
        monkeypatch.setattr(
            "tradingagents.strategies.data_sources.evidence.current_session_date",
            ny_date,
        )


class ScenarioPriceSource:
    """Deterministic offline PriceSource with scriptable bars and corporate actions."""

    def __init__(
        self,
        *,
        default_price: Decimal = Decimal("100"),
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] | None = None,
        ticker_defaults: dict[str, Decimal] | None = None,
        actions_by_session: dict[date, list[CorporateAction]] | None = None,
        dividend_enricher: Callable[[tuple[CorporateAction, ...]], tuple[CorporateAction, ...]] | None = None,
    ) -> None:
        self.default_price = default_price
        self.bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = dict(
            bar_overrides or {}
        )
        self.ticker_defaults: dict[str, Decimal] = dict(ticker_defaults or {})
        self.actions_by_session: dict[date, list[CorporateAction]] = {
            k: list(v) for k, v in (actions_by_session or {}).items()
        }
        self._dividend_enricher = dividend_enricher
        self.raw_calls: list[tuple[tuple[str, ...], date]] = []
        self.action_calls: list[tuple[tuple[str, ...], date]] = []

    def _ohlc(self, ticker: str, session: date) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        if (ticker, session) in self.bar_overrides:
            return self.bar_overrides[(ticker, session)]
        px = self.ticker_defaults.get(ticker, self.default_price)
        return (px, px + Decimal("1"), max(Decimal("0.01"), px - Decimal("1")), px)

    def get_daily_bars(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        adjusted: bool = False,
    ) -> dict[tuple[str, date], MarketBar]:
        assert start_session == end_session_inclusive
        assert adjusted is False
        session = start_session
        self.raw_calls.append((tuple(sorted(tickers)), session))
        fetched_at = session_close(session) + timedelta(minutes=16)
        bars: dict[tuple[str, date], MarketBar] = {}
        for ticker in tickers:
            op, hi, lo, cl = self._ohlc(ticker, session)
            bars[(ticker, session)] = MarketBar(
                ticker=ticker,
                session=session,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                source="alpaca-sip-1d-raw",
                fetched_at=fetched_at,
                adjusted=False,
            )
        return bars

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        self.action_calls.append((tuple(sorted(tickers)), session))
        allowed = set(tickers)
        return [
            a
            for a in self.actions_by_session.get(session, [])
            if a.ticker in allowed
        ]

    def get_total_return_closes(
        self,
        symbols: list[str],
        start_session: date,
        end_session_inclusive: date,
    ) -> dict[tuple[str, date], AdjustedClose]:
        fetched_at = session_close(end_session_inclusive) + timedelta(minutes=16)
        prev_sess = previous_session(end_session_inclusive)
        out: dict[tuple[str, date], AdjustedClose] = {}
        for symbol in symbols:
            base = Decimal("600") if symbol == "SPY" else Decimal("91")
            for sess in (start_session, end_session_inclusive):
                out[(symbol, sess)] = AdjustedClose(
                    symbol=symbol,
                    session=sess,
                    close=base,
                    source="yfinance-adjusted",
                    fetched_at=fetched_at,
                    previous_session=previous_session(sess),
                    previous_close=base,
                )
            # Ensure exact pair key for end_session_inclusive references prev_sess
            out[(symbol, end_session_inclusive)] = AdjustedClose(
                symbol=symbol,
                session=end_session_inclusive,
                close=base,
                source="yfinance-adjusted",
                fetched_at=fetched_at,
                previous_session=prev_sess,
                previous_close=base,
            )
        return out

    def enrich_dividend_payment_terms(
        self, actions: tuple[CorporateAction, ...]
    ) -> tuple[CorporateAction, ...]:
        if self._dividend_enricher is not None:
            return self._dividend_enricher(actions)
        return ()


class ScriptedStrategy:
    """Deterministic strategy emitting scripted candidates on specific sessions."""

    track = "paper_trade"
    data_sources = ["yfinance"]

    def __init__(
        self,
        name: str,
        *,
        schedule: dict[str, list[Candidate]] | None = None,
        hold_days: int | None = None,
        use_horizon_default: bool = False,
        exit_fn: Callable[..., tuple[bool, str]] | None = None,
    ) -> None:
        self.name = name
        self.schedule: dict[str, list[Candidate]] = dict(schedule or {})
        self._hold_days = hold_days
        self._use_horizon_default = use_horizon_default
        self._exit_fn = exit_fn

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        if self._use_horizon_default:
            return {"hold_days": HORIZON_PARAMS[horizon]["hold_days_default"]}
        return {"hold_days": self._hold_days if self._hold_days is not None else 999}

    def screen(self, data: dict, date_str: str, params: dict) -> list[Candidate]:
        _ = (data, params)
        return list(self.schedule.get(date_str, ()))

    def check_exit(
        self,
        ticker: str,
        entry_price: float,
        current_price: float,
        holding_days: int,
        params: dict,
        data: dict,
        direction: str = "long",
    ) -> tuple[bool, str]:
        if self._exit_fn is not None:
            return self._exit_fn(
                ticker, entry_price, current_price, holding_days, params, data, direction
            )
        hold = params.get("hold_days", 999)
        if holding_days >= hold:
            return True, "hold_period"
        return False, ""

    def build_propose_prompt(self, context: dict) -> str:
        _ = context
        return "scripted"


def _make_candidate(
    ticker: str,
    session: date,
    *,
    strategy: str = "scripted_a",
    direction: str = "long",
    score: float = 5.0,
    observed_at: datetime | None = None,
    event_key: str | None = None,
) -> Candidate:
    obs = observed_at if observed_at is not None else (session_close(session) - timedelta(hours=1))
    ek = event_key or f"{strategy}:{ticker}:{session.isoformat()}"
    meta: dict[str, Any] = {
        "source": "scripted",
        "event_key": ek,
        "observed_at": obs.isoformat(),
    }
    if strategy == "earnings_call":
        meta["year"] = session.year
        meta["quarter"] = ((session.month - 1) // 3) + 1
        meta["published_at"] = obs.isoformat()
    return Candidate(
        ticker=ticker,
        date=session.isoformat(),
        direction=direction,
        score=score,
        metadata=meta,
        event_key=ek,
    )


def _offline_price_series(
    ticker: str, start_session: date, end_session: date
) -> pd.DataFrame:
    """Build exact contiguous XNYS price history covering volatility lookback."""
    sessions: list[date] = []
    cur = start_session if is_session(start_session) else next_session(start_session)
    while cur <= end_session:
        sessions.append(cur)
        cur = next_session(cur)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in sessions])
    seed = sum(ord(ch) for ch in ticker)
    closes = [100.0 * (1.0 + 0.002 * math.sin((i + seed) * 0.65)) for i in range(len(idx))]
    return pd.DataFrame({"Close": closes, "Volume": [1_000_000] * len(idx)}, index=idx)


def _wire_offline_research_data(
    runner: DailyRunner,
    *,
    vix_level: float = 18.0,
    hy_spread: float = 3.2,
    yield_curve: float = 0.4,
) -> None:
    """Keep all research fetches 100% deterministic & offline without mocking ledgers."""

    def _fetch_all(start: str, end: str, **_kwargs: Any) -> dict[str, Any]:
        end_d = date.fromisoformat(end)
        vix_df = pd.DataFrame({"Close": [vix_level]}, index=pd.DatetimeIndex([pd.Timestamp(end_d)]))
        return {
            "yfinance": {
                "prices": runner.data_acquisition.price_cache,
                "vix": vix_df,
            },
            "fred": {
                "BAMLH0A0HYM2": pd.Series([hy_spread], index=pd.DatetimeIndex([pd.Timestamp(end_d)])),
                "T10Y2Y": pd.Series([yield_curve], index=pd.DatetimeIndex([pd.Timestamp(end_d)])),
            },
        }

    def _fetch_missing(tickers: list[str], start: str, end: str, **_kwargs: Any) -> dict[str, pd.DataFrame]:
        # end is exclusive in yfinance convention; pull inclusive through previous_session/end
        s_day = date.fromisoformat(str(start))
        e_day = date.fromisoformat(str(end))
        end_inc = e_day - timedelta(days=1)
        if not is_session(end_inc):
            end_inc = previous_session(end_inc)
        out: dict[str, pd.DataFrame] = {}
        for ticker in tickers:
            existing = runner.data_acquisition.price_cache.get(ticker)
            if existing is None or existing.empty or existing.index[-1].date() < end_inc or existing.index[0].date() > s_day:
                df = _offline_price_series(ticker, s_day, end_inc)
                runner.data_acquisition.price_cache[ticker] = df
            out[ticker] = runner.data_acquisition.price_cache[ticker]
        return out

    runner.data_acquisition.fetch_all_data = _fetch_all  # type: ignore[method-assign]
    runner.data_acquisition.fetch_missing_prices = _fetch_missing  # type: ignore[method-assign]
    runner._fetch_enrichment = lambda _signals: {}  # type: ignore[method-assign]


def _committee_from_signals(
    position_size_pct: float = 0.15, *, confidence: float = 0.85
) -> Callable[..., list[TradeRecommendation]]:
    """Deterministic committee returning one recommendation per unique timely signal."""

    def _synthesize(*args: Any, **kwargs: Any) -> list[TradeRecommendation]:
        signals = (
            args[1]
            if len(args) >= 2 and isinstance(args[0], str)
            else (args[0] if args else kwargs.get("signals", []))
        )
        recs: list[TradeRecommendation] = []
        seen: set[str] = set()
        for sig in signals:
            ticker = str(sig["ticker"])
            if ticker in seen:
                continue
            seen.add(ticker)
            recs.append(
                TradeRecommendation(
                    ticker=ticker,
                    direction=str(sig["direction"]),
                    position_size_pct=position_size_pct,
                    confidence=confidence,
                    rationale="deterministic lifecycle fixture",
                    contributing_strategies=[str(sig["strategy"])],
                    event_key=str(sig.get("event_key") or (sig.get("metadata") or {}).get("event_key") or ""),
                    strategy_tags=(str(sig["strategy"]),),
                )
            )
        return recs

    return _synthesize


def _build_runner(
    tmp_path: Path,
    *,
    price_source: ScenarioPriceSource,
    strategies: list[Any],
    cohort_configs: list[CohortConfig] | None = None,
    size_profile: str = "5k",
    horizon: str = "30d",
    risk_gate: RiskGateSettings | None = None,
    risk_discipline: RiskDisciplineConfig | None = None,
    portfolio_policy: ConfigPortfolioPolicy | None = None,
    vix_level: float = 18.0,
    generation_id: str = "gen_901",
    state_dir: Path | None = None,
    slippage_bps: str = "10",
) -> DailyRunner:
    configs = cohort_configs or [
        CohortConfig(
            name=f"horizon_{horizon}_size_{size_profile}",
            state_dir=str(tmp_path / f"cohort_{horizon}_{size_profile}"),
            horizon=horizon,
            size_profile=size_profile,
            use_llm=False,
        )
    ]
    rg = risk_gate or replace(
        DEFAULT_GENERATION_CONFIG.risk_gate,
        min_position_value=100.0,
        max_position_pct=0.25,
        max_positions=8,
        per_strategy_max=3,
    )
    rd = risk_discipline or DEFAULT_GENERATION_CONFIG.risk_discipline
    pp = portfolio_policy or DEFAULT_GENERATION_CONFIG.portfolio_policy
    config = replace(
        DEFAULT_GENERATION_CONFIG,
        blocked_tickers=(),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
            bar_max_age_hours=24,
            slippage_bps=slippage_bps,
        ),
        risk_gate=rg,
        risk_discipline=rd,
        portfolio_policy=pp,
    )
    runner = DailyRunner(
        configs,
        config,
        generation_id=generation_id,
        generation_commit="19f88c5d0ccc0000000000000000000000000000",
        state_dir=state_dir or (tmp_path / "state"),
        price_source=price_source,
        strategies=[],
    )
    runner.strategies = list(strategies)
    runner._active_strategy_names = frozenset(s.name for s in strategies)
    _wire_offline_research_data(runner, vix_level=vix_level)
    return runner


def _assert_conservation(runner: DailyRunner, start: date, end: date) -> int:
    """Assert exact Decimal cash/equity conservation on every snapshot in [start, end]."""
    checked = 0
    for cohort in runner.cohorts:
        snapshots = cohort.ledger.read_snapshots(start, end)
        assert snapshots, f"no snapshots found for {cohort.config.name}"
        for snap in snapshots:
            assert snap.valid is True, f"invalid snapshot on {snap.session}: {snap.invalid_reason}"
            assert (
                snap.cash + snap.long_market_value - snap.short_liability + snap.dividend_receivable
                == snap.net_equity
            ), f"equity conservation violated on {snap.session} for {cohort.config.name}"
            if snap.dividend_receivable == Decimal("0"):
                assert snap.cash + snap.long_market_value - snap.short_liability == snap.net_equity
            total_costs = (
                snap.slippage_cost
                + snap.commission_cost
                + snap.other_fees
                + snap.borrow_cost
                + snap.financing_cost
            )
            assert snap.gross_equity - total_costs == snap.net_equity
            checked += 1
    return checked


def _assert_sqlite_quick_check(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("PRAGMA quick_check").fetchall()
    assert rows == [("ok",)], f"SQLite quick_check failed: {rows}"


def _make_response(payload: Any, status: int = 200, *, headers: dict[str, str] | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    if isinstance(payload, bytes):
        resp._content = payload
    elif isinstance(payload, str):
        resp._content = payload.encode("utf-8")
    else:
        resp._content = json.dumps(payload).encode("utf-8")
    resp._content_consumed = True
    resp.headers.update(headers or {})
    return resp


# ===========================================================================
# 1. Dec 24 Half-Day (13:00 ET Cutoff) & 3-Day Holiday Gaps (Christmas / NY)
# ===========================================================================


class TestDec24HalfDayAndHolidayGaps:
    """Verify 13:00 ET half-day cutoffs, SIP readiness, and 3-day holiday gaps."""

    def test_dec24_half_day_cutoff_sip_readiness_and_christmas_gap_fill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec24 = date(2026, 12, 24)
        dec25 = date(2026, 12, 25)
        dec28 = date(2026, 12, 28)

        # 1a. Exact XNYS calendar contract for Dec 24 half-day & Christmas gap.
        assert is_session(dec24) is True
        assert is_session(dec25) is False
        assert next_session(dec24) == dec28
        assert session_close(dec24) == datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        assert session_close(dec24).astimezone(ET).hour == 13
        assert earnings_calendar_observed_at("2026-12-24", "amc") == datetime(
            2026, 12, 24, 18, 0, tzinfo=UTC
        )

        # 1b. AlpacaHistoricalSIPSource enforces 13:00 ET + 15m readiness on Dec 24.
        monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
        monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")

        def _alpaca_dec24_get(url: str, *, params: dict[str, Any], **_kwargs: Any) -> requests.Response:
            assert url == "https://data.alpaca.markets/v2/stocks/bars"
            return _make_response(
                {
                    "bars": {
                        "AAPL": [
                            {
                                "t": "2026-12-24T05:00:00Z",  # midnight EST (-05:00)
                                "o": "100.00",
                                "h": "102.00",
                                "l": "99.50",
                                "c": "101.00",
                                "v": 1_200_000,
                                "n": 18_500,
                            }
                        ]
                    },
                    "next_page_token": None,
                }
            )

        sip = AlpacaHistoricalSIPSource(get=_alpaca_dec24_get)
        too_early = sip.fetch_daily_bar("AAPL", dec24, now=datetime(2026, 12, 24, 18, 10, tzinfo=UTC))
        assert too_early.failure == AlpacaBarFailure.SESSION_NOT_READY
        ready = sip.fetch_daily_bar("AAPL", dec24, now=datetime(2026, 12, 24, 18, 20, tzinfo=UTC))
        assert ready.failure is None and ready.bar is not None
        assert ready.bar.session == dec24 and ready.bar.close == Decimal("101.00")

        # 1c. SessionExecutor clock rejects 12:59 ET on Dec 24, accepts 13:20 ET.
        with pytest.raises(ValueError, match="precedes the exact XNYS close"):
            SessionExecutor._validate_clock(dec24, "epoch-1", datetime(2026, 12, 24, 17, 59, tzinfo=UTC))
        SessionExecutor._validate_clock(dec24, "epoch-1", datetime(2026, 12, 24, 18, 20, tzinfo=UTC))

        # 1d. Authentic DailyRunner on Dec 24 -> Dec 28:
        # AAPL observed 12:30 ET (17:30 UTC) is timely;
        # MSFT observed 14:00 ET (19:00 UTC) would be timely on a 16:00 ET day,
        # but MUST be cutoff_late on the 13:00 ET Dec 24 half-day!
        clock = _SimulatedClock(datetime(2026, 12, 24, 18, 20, tzinfo=UTC))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "halfday_strat",
            schedule={
                "2026-12-24": [
                    _make_candidate(
                        "AAPL",
                        dec24,
                        strategy="halfday_strat",
                        observed_at=datetime(2026, 12, 24, 17, 30, tzinfo=UTC),
                    ),
                    _make_candidate(
                        "MSFT",
                        dec24,
                        strategy="halfday_strat",
                        observed_at=datetime(2026, 12, 24, 19, 0, tzinfo=UTC),
                    ),
                ]
            },
        )
        source = ScenarioPriceSource()
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                res_dec24 = runner.run_daily(dec24.isoformat())
                row24 = next(iter(res_dec24.values()))
                assert row24["error"] is False and row24["execution_valid"] is True

                # Exactly MSFT is cutoff_late; AAPL is staged for Dec 28 (across 3-day gap).
                by_ticker = {s["ticker"]: s for s in row24["signals"]}
                assert by_ticker["MSFT"]["signal_id"] in row24["cutoff_late"]
                assert by_ticker["AAPL"]["signal_id"] not in row24["cutoff_late"]

                cohort = runner.cohorts[0]
                pending = cohort.ledger.pending_intents(dec28)
                assert len(pending) == 1
                assert pending[0].eligible_session == dec28
                assert pending[0].side == "buy"

                # Advance across Christmas holiday + weekend to Monday Dec 28.
                clock.set_post_close(dec28)
                res_dec28 = runner.run_daily(dec28.isoformat())
                row28 = next(iter(res_dec28.values()))
                assert row28["error"] is False and row28["execution_valid"] is True
                assert len(row28["trades_opened"]) == 1

                fills = cohort.ledger.read_fills(dec28, dec28)
                assert len(fills) == 1 and fills[0].session == dec28
                assert _assert_conservation(runner, dec24, dec28) == 2
        finally:
            runner.close()

    def test_new_years_3day_holiday_gap_rollover_fill(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec31 = date(2026, 12, 31)
        jan01 = date(2027, 1, 1)
        jan04 = date(2027, 1, 4)

        assert is_session(dec31) is True
        assert is_session(jan01) is False
        assert next_session(dec31) == jan04

        clock = _SimulatedClock(session_close(dec31) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "ny_strat",
            schedule={
                "2026-12-31": [_make_candidate("NVDA", dec31, strategy="ny_strat")],
            },
        )
        source = ScenarioPriceSource()
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                r1 = runner.run_daily(dec31.isoformat())
                assert next(iter(r1.values()))["execution_valid"] is True
                pending = runner.cohorts[0].ledger.pending_intents(jan04)
                assert len(pending) == 1 and pending[0].eligible_session == jan04

                clock.set_post_close(jan04)
                r2 = runner.run_daily(jan04.isoformat())
                row2 = next(iter(r2.values()))
                assert row2["execution_valid"] is True and len(row2["trades_opened"]) == 1
                assert _assert_conservation(runner, dec31, jan04) == 2
        finally:
            runner.close()

    def test_short_borrow_accrues_4_calendar_days_across_christmas_holiday_gap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dec23 = date(2026, 12, 23)
        dec24 = date(2026, 12, 24)
        dec28 = date(2026, 12, 28)
        assert (dec28 - dec24).days == 4

        clock = _SimulatedClock(session_close(dec23) + timedelta(minutes=20))
        clock.install(monkeypatch)

        short_cand = _make_candidate("TSLA", dec23, strategy="short_holiday_strat", direction="short")
        short_cand.llm_conviction = 0.85
        strat = ScriptedStrategy(
            "short_holiday_strat",
            schedule={"2026-12-23": [short_cand]},
        )
        source = ScenarioPriceSource(default_price=Decimal("100"))
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="50k",
            risk_gate=RiskGateSettings(
                max_positions=10,
                max_position_pct=0.10,
                min_position_value=100.0,
                long_only=False,
            ),
            slippage_bps="0",
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.05, confidence=1.0),
            ):
                # dec23: stage short; dec24: fill short at 50k * 5% = $2,500 = 25 shares @ $100
                # (supply borrow rate=0.02 via SessionExecutor/DailyRunner short borrow path).
                runner._fetch_enrichment = lambda _s: {}  # type: ignore[method-assign]
                with patch.object(
                    runner,
                    "_borrow_rates_for_session",
                    return_value={"TSLA": Decimal("0.02")},
                    create=True,
                ):
                    assert next(iter(runner.run_daily(dec23.isoformat()).values()))["execution_valid"] is True
                    clock.set_post_close(dec24)
                    # Open short directly via SessionExecutor with explicit 2% borrow rate so we test exact 4-day holiday accrual!
                    cohort = runner.cohorts[0]
                    bundle24 = SessionExecutor.fetch_input_bundle(
                        dec24, ("BIL", "SPY", "TSLA"), source, ("SPY", "BIL")
                    )
                    res24 = cohort.executor.execute_open_and_mark(
                        dec24, runner._epoch_id, bundle24, {"TSLA": Decimal("0.02")}, clock.now
                    )
                    assert res24.valid is True
                    assert len(cohort.ledger.read_fills(dec24, dec24)) == 1

                    # Advance across 4 calendar days (Dec 24 -> Dec 28) with 2% annual borrow rate.
                    clock.set_post_close(dec28)
                    bundle28 = SessionExecutor.fetch_input_bundle(
                        dec28, ("BIL", "SPY", "TSLA"), source, ("SPY", "BIL")
                    )
                    res28 = cohort.executor.execute_open_and_mark(
                        dec28, runner._epoch_id, bundle28, {"TSLA": Decimal("0.02")}, clock.now
                    )
                    assert res28.valid is True and res28.snapshot is not None
                    # 25 shares * $100 * 0.02 * (4 / 365) = 0.547945... -> quantized to 4 decimals = 0.5479
                    expected_borrow = (Decimal("2500") * Decimal("0.02") * Decimal("4") / Decimal("365")).quantize(
                        Decimal("0.0001")
                    )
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

        def _http_handler(method: str, url: str, **kwargs: Any) -> requests.Response:
            params = dict(kwargs.get("params") or {})
            body = kwargs.get("json")
            trace.append((method.upper(), url, params if not body else {"params": params, "json": body}))

            if url == "https://publicreporting.cftc.gov/resource/72hh-3qpy.json":
                where = str(params.get("$where", ""))
                dates = re.findall(r"'(\d{4}-\d{2}-\d{2})T", where)
                assert len(dates) == 2, f"unexpected CFTC $where: {where}"
                start_d, end_d = dates[0], dates[1]
                # Generate weekly Tuesday COT reports spanning both years
                tuesdays = pd.date_range(start_d, end_d, freq="W-TUE")
                rows = [
                    {
                        "market_and_exchange_names": market_name,
                        "report_date_as_yyyy_mm_dd": f"{day.date().isoformat()}T00:00:00.000",
                        "m_money_positions_long_all": str(10_000 + (i % 17) * 250),
                        "m_money_positions_short_all": str(8_000 + (i % 11) * 150),
                    }
                    for market_name in COMMODITY_CODES.values()
                    for i, day in enumerate(tuesdays)
                ]
                return _make_response(rows)

            if "api.usaspending.gov" in url:
                filters = (body or {}).get("filters", {})
                tp = filters["time_period"][0]
                return _make_response(
                    {
                        "results": [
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
                            },
                            *(
                                [
                                    {
                                        "generated_internal_id": "CONT_AWD_JAN2027",
                                        "Award ID": "AWD-2027-JAN",
                                        "Recipient Name": "LOCKHEED MARTIN CORP",
                                        "Recipient UEI": "ZQM3B1N5K999",
                                        "Award Amount": 95_000_000.0,
                                        "Awarding Agency": "Department of Defense",
                                        "Base Obligation Date": "2027-01-04",
                                        "Start Date": "2027-01-04",
                                        "Last Modified Date": "2027-01-04 14:00:00",
                                    }
                                ]
                                if tp["end_date"] >= "2027-01-04"
                                else []
                            ),
                        ],
                        "page_metadata": {"page": 1, "hasNext": False},
                    }
                )

            if "api.stlouisfed.org/fred/series/observations" in url:
                sid = str(params["series_id"])
                obs_start = str(params["observation_start"])
                obs_end = str(params["observation_end"])
                rt = str(params["realtime_start"])
                fred_requests.append((sid, dict(params)))
                freq = "MS" if sid in {"UNRATE", "CPIAUCSL", "PAYEMS", "FEDFUNDS"} else ("W-THU" if sid == "ICSA" else "B")
                dates = pd.date_range(obs_start, min(obs_end, rt), freq=freq)
                base_val = {
                    "BAMLH0A0HYM2": 3.4,
                    "BAMLC0A4CBBB": 1.2,
                    "UNRATE": 4.1,
                    "CPIAUCSL": 321.5,
                    "PAYEMS": 160_500.0,
                    "ICSA": 212_000.0,
                    "FEDFUNDS": 4.25,
                    "VIXCLS": 17.5,
                    "T10Y2Y": 0.35,
                }.get(sid, 2.0)
                obs = [
                    {
                        "date": d.date().isoformat(),
                        "value": f"{base_val:.2f}",
                        "realtime_start": rt,
                        "realtime_end": rt,
                    }
                    for d in dates
                ]
                return _make_response(
                    {
                        "count": len(obs),
                        "offset": 0,
                        "limit": 100000,
                        "observations": obs,
                    }
                )

            if "usdmdataservices.unl.edu" in url:
                as_of_d = clock.now.astimezone(ET).date()
                obs_d = as_of_d - timedelta(days=(as_of_d.weekday() - 1) % 7)
                by_fips = {fips: state for state, fips in STATE_FIPS.items()}
                return _make_response(
                    [
                        {
                            "stateAbbreviation": by_fips[fips],
                            "mapDate": obs_d.strftime("%Y%m%d"),
                            "statisticFormatID": 2,
                            "none": 100,
                            "d0": 0,
                            "d1": 0,
                            "d2": 0,
                            "d3": 0,
                            "d4": 0,
                        }
                        for fips in str(params["aoi"]).split(",")
                    ]
                )

            raise AssertionError(f"unexpected HTTP request during year rollover: {method} {url}")

        def _handle_httpx(_self: Any, request: httpx.Request) -> httpx.Response:
            raw_url = str(request.url)
            base_url = raw_url.split("?", 1)[0]
            params = {
                k: (vs if len(vs) > 1 else vs[0])
                for k in request.url.params
                if (vs := request.url.params.get_list(k))
            }
            kw: dict[str, Any] = {"params": params}
            if request.content:
                kw["json"] = json.loads(request.content.decode("utf-8"))
            resp = _http_handler(request.method, base_url, **kw)
            return httpx.Response(
                status_code=resp.status_code,
                headers=dict(resp.headers),
                content=resp.content,
                request=request,
            )

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _handle_httpx)
        monkeypatch.setattr(
            requests.sessions.Session,
            "request",
            lambda _self, method, url, **kw: _http_handler(method, url, **kw),
        )
        monkeypatch.setattr(
            "tradingagents.strategies.data_sources.noaa_yearly_source._yearly_http_get",
            lambda url, **kw: _http_handler("GET", url, **kw),
        )

        # Stub yfinance research download only (not the target of year-rollover assertion).
        def _fake_yf(tickers: Any, **_kw: Any) -> pd.DataFrame:
            syms = [tickers] if isinstance(tickers, str) else list(tickers)
            dates = pd.DatetimeIndex([pd.Timestamp("2026-12-30"), pd.Timestamp("2026-12-31"), pd.Timestamp("2027-01-04")])
            cols = {}
            for s in syms:
                for field in ("Open", "High", "Low", "Close", "Volume"):
                    cols[(field, s)] = [1_000_000] * len(dates) if field == "Volume" else [100.0] * len(dates)
            df = pd.DataFrame(cols, index=dates)
            df.columns = pd.MultiIndex.from_tuples(df.columns)
            return df

        monkeypatch.setattr(yfinance, "download", _fake_yf)

        svc = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)

        # --- Session A: 2026-12-31 (last session of 2026) ---
        data_2026 = svc.fetch_all_data(
            "2026-10-01",
            "2026-12-31",
            needed_sources={"cftc", "fred", "usaspending", "usda", "noaa", "drought_monitor"},
        )
        assert "error" not in data_2026["cftc"]
        assert "error" not in data_2026["fred"]
        assert data_2026["noaa"]["off_season_skipped"] is True
        assert data_2026["usda"]["off_season_skipped"] is True
        assert data_2026["usda"]["coverage"]["crops"]["CORN"]["reporting_year"] == 2026
        assert data_2026["usda"]["coverage"]["crops"]["WHEAT"]["reporting_year"] == 2027  # Nov/Dec winter wheat -> next year!
        assert condition_scope("WHEAT", "2026-11-20")["reporting_year"] == 2027
        assert condition_scope("WHEAT", "2026-11-20")["active_classes"] == ["WINTER"]

        # --- Session B: 2027-01-04 (first session of 2027) ---
        trace.clear()
        fred_requests.clear()
        clock.now = datetime(2027, 1, 4, 21, 20, tzinfo=UTC)
        data_2027 = svc.fetch_all_data(
            "2026-10-01",
            "2027-01-04",
            needed_sources={"cftc", "fred", "usaspending", "usda", "noaa", "drought_monitor"},
        )

        # CFTC Socrata crossed 2025 -> 2026 -> 2027 cleanly and passed freshness check.
        assert "error" not in data_2027["cftc"]
        cftc_calls = [p for _, u, p in trace if "publicreporting.cftc.gov" in u]
        assert len(cftc_calls) == 1
        cftc_dates = re.findall(r"'(\d{4}-\d{2}-\d{2})T", cftc_calls[0]["$where"])
        assert cftc_dates[0].startswith("2025-") and cftc_dates[1] == "2027-01-04"
        assert set(COMMODITY_CODES.keys()).issubset(set(data_2027["cftc"].keys()))

        # FRED crossed 2025 -> 2027 (18-month lookback) with vintage=2027-01-04.
        assert "error" not in data_2027["fred"]
        assert data_2027["fred"]["vintage"]["as_of"] == "2027-01-04"
        assert fred_requests
        for _sid, fp in fred_requests:
            assert fp["observation_start"] <= "2025-07-04"
            assert fp["observation_end"] == "2027-01-04"
            assert fp["realtime_start"] == "2027-01-04"
        hy_series = data_2027["fred"]["BAMLH0A0HYM2"]
        assert hy_series.index.min().year <= 2026 and hy_series.index.max().year == 2027

        # USASpending crossed 2026-12-05 -> 2027-01-04 and returned awards from both years.
        usa_calls = [p for _, u, p in trace if "api.usaspending.gov" in u]
        assert usa_calls
        tp = usa_calls[0]["json"]["filters"]["time_period"][0]
        assert tp["start_date"] == "2026-12-05" and tp["end_date"] == "2027-01-04"
        usa_contracts = data_2027["usaspending"]["data"]["contracts"]
        award_years = {str(c.get("start_date") or c.get("action_date") or "")[:4] for c in usa_contracts}
        assert {"2026", "2027"}.issubset(award_years)

        # USDA/NOAA off-season in Jan 2027 with reporting_year=2027 and ZERO NCEI/NASS HTTP calls.
        assert data_2027["noaa"]["off_season_skipped"] is True
        assert data_2027["noaa"]["as_of"] == "2027-01-04"
        assert data_2027["usda"]["off_season_skipped"] is True
        assert all(
            crop["reporting_year"] == 2027
            for crop in data_2027["usda"]["coverage"]["crops"].values()
        )
        assert not any("ncei.noaa.gov" in u or "quickstats.nass.usda.gov" in u for _, u, _ in trace)

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "BUG (tradingagents/strategies/data_sources/fred_source.py:233): "
            "On US bond holidays when XNYS is open (e.g. Columbus Day 2027-10-11), FRED appends "
            "a trailing '.' missing-value placeholder for BAMLH0A0HYM2/T10Y2Y, which fails "
            "usable.iloc[-1] and trips commodity_macro circuit breaker across all 16 cohorts."
        ),
    )
    def test_fred_bond_holiday_trailing_dot_on_open_xnys_session_bug(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tradingagents.strategies.data_sources.fred_source import FREDSource

        columbus_day = date(2027, 10, 11)
        assert is_session(columbus_day) is True  # XNYS is open; US bond markets are closed!

        def _fred_holiday_http(_self: Any, request: httpx.Request) -> httpx.Response:
            obs = [
                {"date": "2027-10-08", "value": "3.45", "realtime_start": "2027-10-11", "realtime_end": "2027-10-11"},
                {"date": "2027-10-11", "value": ".", "realtime_start": "2027-10-11", "realtime_end": "2027-10-11"},
            ]
            payload = json.dumps({"count": 2, "offset": 0, "limit": 100000, "observations": obs}).encode()
            return httpx.Response(200, headers={"Content-Type": "application/json"}, content=payload, request=request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _fred_holiday_http)
        src = FREDSource(api_key="offline-fred")
        series = src.fetch_series("BAMLH0A0HYM2", "2027-10-01", "2027-10-11", as_of="2027-10-11")
        assert float(series.dropna().iloc[-1]) == pytest.approx(3.45)


# ===========================================================================
# 3. March 2027 DST Transition (America/New_York -05:00 -> -04:00)
# ===========================================================================


class TestMarch2027DSTTransition:
    """Verify spring-forward DST (Sun 2027-03-14) across clocks, SIP, CFTC, and runner."""

    def test_dst_spring_forward_open_close_sip_cutoff_and_multisession_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fri_est = date(2027, 3, 12)  # EST (-05:00)
        mon_edt = date(2027, 3, 15)  # EDT (-04:00), day after Sun Mar 14 spring-forward
        tue_edt = date(2027, 3, 16)

        # 3a. Exact UTC open/close shift across DST spring-forward.
        assert session_open(fri_est) == datetime(2027, 3, 12, 14, 30, tzinfo=UTC)
        assert session_close(fri_est) == datetime(2027, 3, 12, 21, 0, tzinfo=UTC)
        assert session_open(mon_edt) == datetime(2027, 3, 15, 13, 30, tzinfo=UTC)
        assert session_close(mon_edt) == datetime(2027, 3, 15, 20, 0, tzinfo=UTC)

        # exchange_date respects EST (-05:00) vs EDT (-04:00) at 04:30 UTC.
        assert exchange_date(datetime(2027, 3, 13, 4, 30, tzinfo=UTC)) == date(2027, 3, 12)
        assert exchange_date(datetime(2027, 3, 15, 4, 30, tzinfo=UTC)) == date(2027, 3, 15)

        # 3b. CFTC Friday 15:30 ET release clock shifts from 20:30 UTC to 19:30 UTC.
        est_scope = _report_freshness_scope("2027-03-12", "2027-03-12T20:35:00+00:00")
        assert est_scope["expected_observation_date"] == "2027-03-09"
        assert est_scope["expected_release_at"] == "2027-03-12T15:30:00-05:00"
        edt_scope = _report_freshness_scope("2027-03-19", "2027-03-19T19:35:00+00:00")
        assert edt_scope["expected_observation_date"] == "2027-03-16"
        assert edt_scope["expected_release_at"] == "2027-03-19T15:30:00-04:00"

        # 3c. Alpaca SIP enforces midnight ET UTC shift (T05:00:00Z -> T04:00:00Z).
        monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
        monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")

        def _sip_for_stamp(stamp: str) -> AlpacaHistoricalSIPSource:
            return AlpacaHistoricalSIPSource(
                get=lambda _url, **_kw: _make_response(
                    {
                        "bars": {
                            "AAPL": [
                                {
                                    "t": stamp,
                                    "o": "150",
                                    "h": "152",
                                    "l": "149",
                                    "c": "151",
                                    "v": 500_000,
                                    "n": 8_000,
                                }
                            ]
                        },
                        "next_page_token": None,
                    }
                )
            )

        res_est = _sip_for_stamp("2027-03-12T05:00:00Z").fetch_daily_bar(
            "AAPL", fri_est, now=datetime(2027, 3, 12, 21, 20, tzinfo=UTC)
        )
        assert res_est.failure is None and res_est.bar is not None

        # Passing EST midnight (T05:00:00Z) on EDT Monday MUST fail validation!
        bad_edt = _sip_for_stamp("2027-03-15T05:00:00Z").fetch_daily_bar(
            "AAPL", mon_edt, now=datetime(2027, 3, 15, 20, 20, tzinfo=UTC)
        )
        assert bad_edt.failure == AlpacaBarFailure.INVALID_RESPONSE

        good_edt = _sip_for_stamp("2027-03-15T04:00:00Z").fetch_daily_bar(
            "AAPL", mon_edt, now=datetime(2027, 3, 15, 20, 20, tzinfo=UTC)
        )
        assert good_edt.failure is None and good_edt.bar is not None

        # 3d. Authentic DailyRunner across Fri Mar 12 (EST) -> Mon Mar 15 (EDT) -> Tue Mar 16:
        # Same UTC hour 20:30 UTC is TIMELY on Fri (15:30 EST < 16:00 EST)
        # and CUTOFF_LATE on Mon (16:30 EDT > 16:00 EDT)!
        clock = _SimulatedClock(datetime(2027, 3, 12, 21, 20, tzinfo=UTC))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "dst_strat",
            schedule={
                "2027-03-12": [
                    _make_candidate(
                        "AAPL",
                        fri_est,
                        strategy="dst_strat",
                        observed_at=datetime(2027, 3, 12, 20, 30, tzinfo=UTC),
                    )
                ],
                "2027-03-15": [
                    _make_candidate(
                        "MSFT",
                        mon_edt,
                        strategy="dst_strat",
                        observed_at=datetime(2027, 3, 15, 20, 30, tzinfo=UTC),
                    ),
                    _make_candidate(
                        "AMZN",
                        mon_edt,
                        strategy="dst_strat",
                        observed_at=datetime(2027, 3, 15, 19, 30, tzinfo=UTC),
                    ),
                ],
            },
        )
        source = ScenarioPriceSource()
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                r_fri = next(iter(runner.run_daily(fri_est.isoformat()).values()))
                assert r_fri["execution_valid"] is True and not r_fri["cutoff_late"]
                assert len(runner.cohorts[0].ledger.pending_intents(mon_edt)) == 1

                clock.set_post_close(mon_edt)
                r_mon = next(iter(runner.run_daily(mon_edt.isoformat()).values()))
                assert r_mon["execution_valid"] is True
                assert len(r_mon["trades_opened"]) == 1  # Fri AAPL fills at Mon EDT open
                mon_by_ticker = {s["ticker"]: s for s in r_mon["signals"]}
                assert mon_by_ticker["MSFT"]["signal_id"] in r_mon["cutoff_late"]
                assert mon_by_ticker["AMZN"]["signal_id"] not in r_mon["cutoff_late"]

                clock.set_post_close(tue_edt)
                r_tue = next(iter(runner.run_daily(tue_edt.isoformat()).values()))
                assert r_tue["execution_valid"] is True
                assert len(r_tue["trades_opened"]) == 1  # Mon timely AMZN fills Tue
                assert _assert_conservation(runner, fri_est, tue_edt) == 3
        finally:
            runner.close()

        # 3e. Also verify Nov 2027 fall-back DST (Sun Nov 7: EDT -04:00 -> EST -05:00).
        fri_nov_edt = date(2027, 11, 5)
        mon_nov_est = date(2027, 11, 8)
        assert session_open(fri_nov_edt) == datetime(2027, 11, 5, 13, 30, tzinfo=UTC)
        assert session_close(fri_nov_edt) == datetime(2027, 11, 5, 20, 0, tzinfo=UTC)
        assert session_open(mon_nov_est) == datetime(2027, 11, 8, 14, 30, tzinfo=UTC)
        assert session_close(mon_nov_est) == datetime(2027, 11, 8, 21, 0, tzinfo=UTC)


# ===========================================================================
# 4. April 1, 2027 Growing-Season Flip (NOAA & USDA off_season -> active)
# ===========================================================================


class TestApril2027GrowingSeasonFlip:
    """Verify NOAA (Apr 1) and USDA (Apr 15 winter wheat, Jun 15 corn/soy) season flips."""

    def test_march_off_season_to_april_active_noaa_usda_and_weather_ag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("USDA_NASS_API_KEY", "offline-usda")
        monkeypatch.setenv("EVENTEDGE_SOURCE_CACHE_DIR", str(tmp_path / "season_cache"))

        clock = _SimulatedClock(datetime(2027, 3, 31, 20, 20, tzinfo=UTC))
        clock.install(monkeypatch)

        noaa_requests: list[str] = []
        usda_requests: list[dict[str, Any]] = []
        # Toggle simulated 1-day NOAA publication lag for April 1 boundary check.
        noaa_lag_days = {"value": 0}

        def _http_handler(method: str, url: str, **kwargs: Any) -> requests.Response:
            params = dict(kwargs.get("params") or {})

            if "ncei.noaa.gov/access/services/data/v1" in url:
                noaa_requests.append(url)
                # Extract startDate/endDate from URL query string (NOAAYearlySource embeds query in URL).
                from urllib.parse import parse_qs, urlparse

                qs = parse_qs(urlparse(url).query)
                start_s = qs["startDate"][0]
                end_s = qs["endDate"][0]
                end_d = date.fromisoformat(end_s) - timedelta(days=noaa_lag_days["value"])
                days = pd.date_range(start_s, end_d.isoformat(), freq="D")
                # TMAX in tenths of C: 360 -> 96.8F (>95F heat stress); PRCP=0 -> -100% deficit.
                lines = ["STATION,DATE,TMAX,TMAX_ATTRIBUTES,TMIN,TMIN_ATTRIBUTES,PRCP,PRCP_ATTRIBUTES"]
                for station in sorted(CORN_BELT_STATIONS):
                    for day in days:
                        lines.append(
                            f'{station},{day.date().isoformat()},360,",,W",180,",,W",0,",,W"'
                        )
                return _make_response("\n".join(lines) + "\n", headers={"Content-Type": "text/csv"})

            if "quickstats.nass.usda.gov" in url:
                usda_requests.append(dict(params))
                as_of_d = clock.now.astimezone(ET).date()
                prior_sunday = as_of_d - timedelta(days=(as_of_d.weekday() + 1) % 7)
                commodity = str(params["commodity_desc"])
                scope = condition_scope(commodity, as_of_d.isoformat())
                state_param = params["state_alpha"]
                allowed_states = set(state_param) if isinstance(state_param, list) else set(str(state_param).split(","))
                rows = [
                    {
                        "commodity_desc": commodity,
                        "year": params["year"],
                        "state_alpha": state,
                        "class_desc": crop_class,
                        "week_ending": (prior_sunday - timedelta(weeks=wk)).isoformat(),
                        "unit_desc": unit,
                        "Value": val,
                    }
                    for crop_class, states in scope["class_states"].items()
                    for state in states
                    if state in allowed_states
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
                as_of_d = clock.now.astimezone(ET).date()
                obs_d = as_of_d - timedelta(days=(as_of_d.weekday() - 1) % 7)
                by_fips = {fips: state for state, fips in STATE_FIPS.items()}
                return _make_response(
                    [
                        {
                            "stateAbbreviation": by_fips[fips],
                            "mapDate": obs_d.strftime("%Y%m%d"),
                            "statisticFormatID": 2,
                            "none": 100,
                            "d0": 0,
                            "d1": 0,
                            "d2": 0,
                            "d3": 0,
                            "d4": 0,
                        }
                        for fips in str(params["aoi"]).split(",")
                    ]
                )

            raise AssertionError(f"unexpected HTTP call in season-flip test: {method} {url}")

        def _handle_httpx(_self: Any, request: httpx.Request) -> httpx.Response:
            raw_url = str(request.url)
            base_url = raw_url.split("?", 1)[0]
            params = {
                k: (vs if len(vs) > 1 else vs[0])
                for k in request.url.params
                if (vs := request.url.params.get_list(k))
            }
            resp = _http_handler(request.method, base_url, params=params)
            return httpx.Response(
                status_code=resp.status_code,
                headers=dict(resp.headers),
                content=resp.content,
                request=request,
            )

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _handle_httpx)
        monkeypatch.setattr(
            requests.sessions.Session,
            "request",
            lambda _self, method, url, **kw: _http_handler(method, url, **kw),
        )
        monkeypatch.setattr(
            "tradingagents.strategies.data_sources.noaa_yearly_source._yearly_http_get",
            lambda url, **kw: _http_handler("GET", url, **kw),
        )

        svc = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)
        strategy = WeatherAgStrategy()

        # Build synthetic ag price series for WeatherAgStrategy.screen
        ag_prices = {
            ticker: _offline_price_series(ticker, date(2027, 1, 4), date(2027, 6, 20))
            for ticker in AG_TICKERS_FULL.values()
        }

        # --- 1) March 31, 2027: both NOAA and USDA are off_season_skipped ---
        noaa_mar = svc.fetch_noaa_data("2027-03-31", "2027-03-31")
        usda_mar = svc.fetch_usda_data("2027-03-31", "2027-03-31")
        drought_mar = svc.fetch_drought_data("2027-03-31", "2027-03-31")

        assert noaa_mar["off_season_skipped"] is True
        assert noaa_mar["in_growing_season"] is False
        assert usda_mar["off_season_skipped"] is True
        assert len(noaa_requests) == 0 and len(usda_requests) == 0

        # Even if drought were forced in March, WeatherAgStrategy only screens winter tickers.
        cands_mar = strategy.screen(
            {
                "yfinance": {"prices": ag_prices},
                "noaa": noaa_mar,
                "usda": usda_mar,
                "drought_monitor": {**drought_mar, "composite_score": 2.5},
            },
            "2027-03-31",
            strategy.get_default_params("30d"),
        )
        assert cands_mar
        assert {c.ticker for c in cands_mar} <= {AG_TICKERS_FULL[k] for k in AG_TICKERS_WINTER}

        # --- 2) April 1, 2027: NOAA flips from off_season_skipped to active fetch ---
        clock.now = datetime(2027, 4, 1, 20, 20, tzinfo=UTC)
        noaa_apr1 = svc.fetch_noaa_data("2027-04-01", "2027-04-01")
        usda_apr1 = svc.fetch_usda_data("2027-04-01", "2027-04-01")
        drought_apr1 = svc.fetch_drought_data("2027-04-01", "2027-04-01")

        assert len(noaa_requests) == 1
        assert noaa_apr1.get("off_season_skipped") is not True
        assert noaa_apr1["in_growing_season"] is True
        assert noaa_apr1["states_reporting"] == 10
        assert noaa_apr1["coverage"]["complete"] is True
        assert noaa_apr1["heat_stress_days"] >= 2
        # USDA winter wheat does not start until Apr 15, so Apr 1 is still off_season_skipped.
        assert usda_apr1["off_season_skipped"] is True
        assert len(usda_requests) == 0

        # WeatherAgStrategy now uses full 16-ticker growing-season universe and fires on NOAA heat!
        cands_apr1 = strategy.screen(
            {
                "yfinance": {"prices": ag_prices},
                "noaa": noaa_apr1,
                "usda": usda_apr1,
                "drought_monitor": drought_apr1,
            },
            "2027-04-01",
            strategy.get_default_params("30d"),
        )
        assert cands_apr1
        winter_tickers = {AG_TICKERS_FULL[k] for k in AG_TICKERS_WINTER}
        summer_only_tickers = set(AG_TICKERS_FULL.values()) - winter_tickers
        assert {c.ticker for c in cands_apr1} & summer_only_tickers

        # --- 3) April 15, 2027: USDA WINTER WHEAT flips from off_season_skipped to active ---
        clock.now = datetime(2027, 4, 15, 20, 20, tzinfo=UTC)
        usda_apr15 = svc.fetch_usda_data("2027-04-15", "2027-04-15")
        assert "error" not in usda_apr15
        assert usda_apr15.get("off_season_skipped") is not True
        assert usda_apr15["coverage"]["complete"] is True
        assert usda_apr15["coverage"]["crops"]["WHEAT"].get("off_season_skipped") is not True
        assert usda_apr15["coverage"]["crops"]["CORN"]["off_season_skipped"] is True
        assert usda_apr15["coverage"]["crops"]["SOYBEANS"]["off_season_skipped"] is True
        assert [r["commodity_desc"] for r in usda_requests] == ["WHEAT"]
        assert usda_apr15["crop_progress"]["WHEAT"]

        # --- 4) June 15, 2027: USDA CORN, SOYBEANS, and WHEAT (WINTER+SPRING) all active ---
        usda_requests.clear()
        clock.now = datetime(2027, 6, 15, 20, 20, tzinfo=UTC)
        usda_jun15 = svc.fetch_usda_data("2027-06-15", "2027-06-15")
        assert "error" not in usda_jun15
        assert usda_jun15["coverage"]["complete"] is True
        assert {r["commodity_desc"] for r in usda_requests} == {"CORN", "SOYBEANS", "WHEAT"}
        assert all(usda_jun15["crop_progress"][c] for c in ("CORN", "SOYBEANS", "WHEAT"))

        # --- 5) Realistic 1-day NOAA publication lag on April 1 (selected_end = March 31) ---
        # Must still complete cleanly without raising or failing coverage!
        noaa_lag_days["value"] = 1
        clock.now = datetime(2027, 4, 1, 20, 20, tzinfo=UTC)
        # Clear disk cache dir so the lagged response is actually fetched and parsed.
        svc_lagged = DataAcquisitionService(DEFAULT_GENERATION_CONFIG)
        svc_lagged.registry.get("noaa")._cache_dir = tmp_path / "lagged_cache"
        noaa_apr1_lag = svc_lagged.fetch_noaa_data("2027-04-01", "2027-04-01")
        assert "error" not in noaa_apr1_lag
        assert noaa_apr1_lag["coverage"]["complete"] is True
        assert noaa_apr1_lag["observation_lag_days"] == 1
        assert noaa_apr1_lag["observation_date"] == "2027-03-31"


# ===========================================================================
# 5. Signal Maturity Outcomes (5d, 10d, 20d, 30d + 60d Window)
# ===========================================================================


class TestSignalMaturityOutcomes:
    """Verify _record_due_outcomes fires cleanly at each exact maturity window."""

    def test_due_outcomes_fire_at_5d_10d_20d_30d_and_60d_window(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Production EventEdge OUTCOME_WINDOWS contract is (5, 10, 20, 30).
        assert OUTCOME_WINDOWS == (5, 10, 20, 30)

        # Build 62 XNYS sessions starting 2027-01-04 (covers entry + 5d/10d/20d/30d + 60d check).
        sessions = _xnys_sessions(date(2027, 1, 4), 62)
        s0 = sessions[0]
        entry_session = sessions[1]
        due_map = {w: held_session(entry_session, w) for w in OUTCOME_WINDOWS}
        due_60 = held_session(entry_session, 60)

        # Script monotonically rising exact Decimal closes so every window has a distinct exact return.
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for idx, sess in enumerate(sessions):
            px = Decimal("100") + Decimal(idx)
            bar_overrides[("AAPL", sess)] = (px, px + Decimal("1"), px - Decimal("1"), px + Decimal("0.5"))

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "maturity_strat",
            schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="maturity_strat")]},
        )
        source = ScenarioPriceSource(bar_overrides=bar_overrides)
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.15),
            ):
                store = runner._metric_store
                # Run through session covering 30d maturity (index 31) and verify exact incremental firing.
                for sess in sessions[:32]:
                    clock.set_post_close(sess)
                    res = runner.run_daily(sess.isoformat())
                    assert next(iter(res.values()))["execution_valid"] is True

                    outcomes = store.read_outcomes(runner._epoch_id)
                    matured = {o.holding_sessions: o for o in outcomes}
                    expected_windows = {w for w, due_d in due_map.items() if sess >= due_d}
                    assert set(matured.keys()) == expected_windows

                    for w in expected_windows:
                        rec = matured[w]
                        assert rec.status == "valid"
                        assert rec.entry_session == entry_session
                        assert rec.exit_session == due_map[w]
                        entry_open = bar_overrides[("AAPL", entry_session)][0]
                        exit_close = bar_overrides[("AAPL", due_map[w])][3]
                        assert rec.entry_price == entry_open
                        assert rec.exit_price == exit_close
                        assert rec.raw_return == (exit_close - entry_open) / entry_open
                        assert rec.signed_return == rec.raw_return

                # Idempotent replay on the 30d maturity session must not duplicate outcomes.
                count_before = len(store.read_outcomes(runner._epoch_id))
                runner.run_daily(due_map[30].isoformat())
                assert len(store.read_outcomes(runner._epoch_id)) == count_before

                # Also verify 60d horizon calculation via OutcomeCalculator over exact XNYS bars.
                persisted_sig = runner.cohorts[0].ledger.read_signals(s0, s0)[0]
                metric_sig = SignalMetricRecord(
                    event_key=persisted_sig.event_key,
                    signal_id=persisted_sig.signal_id,
                    epoch_id=persisted_sig.epoch_id,
                    policy_id=persisted_sig.policy_id,
                    strategy=persisted_sig.strategy,
                    ticker=persisted_sig.ticker,
                    direction=persisted_sig.direction,
                    decision_at=persisted_sig.decision_at,
                    reference_session=persisted_sig.reference_session,
                )
                bars_60 = {
                    **source.get_daily_bars(["AAPL"], entry_session, entry_session, adjusted=False),
                    **source.get_daily_bars(["AAPL"], due_60, due_60, adjusted=False),
                }
                out_60 = OutcomeCalculator().build(metric_sig, 60, bars_60)
                assert out_60.status == "valid"
                assert out_60.holding_sessions == 60
                assert out_60.exit_session == due_60
                expected_60 = (bar_overrides[("AAPL", due_60)][3] - bar_overrides[("AAPL", entry_session)][0]) / bar_overrides[("AAPL", entry_session)][0]
                assert out_60.raw_return == expected_60

                assert _assert_conservation(runner, s0, sessions[31]) == 32
        finally:
            runner.close()

    def test_delisted_signal_outcome_fails_gracefully_without_aborting_tier1_accounting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing bar for an unheld matured signal marks ONLY that outcome invalid."""
        sessions = _xnys_sessions(date(2027, 1, 11), 8)
        s0, s_entry = sessions[0], sessions[1]
        due_5d = held_session(s_entry, 5)

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "delist_strat",
            schedule={s0.isoformat(): [_make_candidate("DLST", s0, strategy="delist_strat")]},
        )

        class _DelistingPriceSource(ScenarioPriceSource):
            def get_daily_bars(
                self, tickers: list[str], start_session: date, end_session_inclusive: date, adjusted: bool = False
            ) -> dict[tuple[str, date], MarketBar]:
                bars = super().get_daily_bars(tickers, start_session, end_session_inclusive, adjusted=adjusted)
                if start_session >= due_5d:
                    bars.pop(("DLST", start_session), None)
                return bars

        source = _DelistingPriceSource(default_price=Decimal("50"))
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            # Committee abstains -> DLST is recorded as a signal (journaled) without opening a held lot,
            # so on due_5d DLST is a diagnostic-only outcome dependency that disappears (delisted).
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                return_value=[],
            ):
                for sess in sessions:
                    clock.set_post_close(sess)
                    res = runner.run_daily(sess.isoformat())
                    row = next(iter(res.values()))
                    assert row["error"] is False and row["execution_valid"] is True

                outcomes = [
                    o
                    for o in runner._metric_store.read_outcomes(runner._epoch_id)
                    if o.ticker == "DLST" and o.holding_sessions == 5
                ]
                assert len(outcomes) == 1
                assert outcomes[0].status == "invalid"
                assert outcomes[0].invalid_reason == "missing_exit_bar"
                assert _assert_conservation(runner, s0, sessions[-1]) == len(sessions)
        finally:
            runner.close()

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "BUG (tradingagents/strategies/orchestration/session_executor.py:480-494): "
            "record_due_outcomes reads corporate_actions only from persisted held-ticker rows "
            "+ current_actions, omitting splits/dividends for unheld/exited signals inside "
            "(entry_session, exit_session] and persisting a bogus ~-50% raw return as valid."
        ),
    )
    def test_unheld_signal_split_during_5d_outcome_window_bug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 1, 18), 8)
        s0, s_entry, s_split = sessions[0], sessions[1], sessions[3]
        due_5d = held_session(s_entry, 5)

        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for sess in sessions:
            px = Decimal("50") if sess >= s_split else Decimal("100")
            bar_overrides[("SPLT", sess)] = (px, px + Decimal("1"), px - Decimal("1"), px)

        actions_by_session = {
            s_split: [
                CorporateAction(
                    "unheld-split-2for1",
                    "SPLT",
                    s_split,
                    "split",
                    Decimal("2"),
                    None,
                    "yfinance",
                    session_close(s_split) + timedelta(minutes=16),
                    True,
                )
            ]
        }

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "split_outcome_strat",
            schedule={s0.isoformat(): [_make_candidate("SPLT", s0, strategy="split_outcome_strat")]},
        )
        source = ScenarioPriceSource(
            default_price=Decimal("100"),
            bar_overrides=bar_overrides,
            actions_by_session=actions_by_session,
        )
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat])
        try:
            # Committee abstains so SPLT is an unheld diagnostic signal that splits 2:1 on s_split.
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                return_value=[],
            ):
                for sess in sessions:
                    clock.set_post_close(sess)
                    res = runner.run_daily(sess.isoformat())
                    assert next(iter(res.values()))["execution_valid"] is True

                outcomes = [
                    o
                    for o in runner._metric_store.read_outcomes(runner._epoch_id)
                    if o.ticker == "SPLT" and o.holding_sessions == 5
                ]
                assert len(outcomes) == 1
                assert outcomes[0].status == "valid"
                # True total return of $100 -> 2:1 split -> $50 is 0.00 (NOT -0.50!).
                assert outcomes[0].raw_return == Decimal("0")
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
        # HORIZON_PARAMS["30d"]["hold_days_default"] == 25 calendar days.
        assert HORIZON_PARAMS["30d"]["hold_days_default"] == 25
        sessions = _xnys_sessions(date(2027, 1, 4), 24)
        s0, s_entry = sessions[0], sessions[1]

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        # Delegate check_exit directly to real EarningsCallStrategy.check_exit!
        real_ec = EarningsCallStrategy()
        strat = ScriptedStrategy(
            "earnings_call",
            schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="earnings_call")]},
            use_horizon_default=True,
            exit_fn=real_ec.check_exit,
        )
        source = ScenarioPriceSource(default_price=Decimal("100"))
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            horizon="30d",
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=7),
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                exit_staged_session: date | None = None
                exit_filled_session: date | None = None
                ledger = runner.cohorts[0].ledger

                for sess in sessions:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["execution_valid"] is True

                    if sess == s_entry:
                        # Lot opened at s_entry and a resting_stop was automatically staged.
                        assert len(row["trades_opened"]) == 1
                        pending_exits = ledger.pending_exit_intents("AAPL")
                        assert len(pending_exits) == 1
                        assert pending_exits[0].price_rule == "resting_stop"

                    if exit_staged_session is None and (sess - s_entry).days >= 25:
                        exit_staged_session = sess
                        # Resting stop superseded by next_session_open horizon exit.
                        pending_exits = ledger.pending_exit_intents("AAPL")
                        assert len(pending_exits) == 1
                        assert pending_exits[0].price_rule == "next_session_open"
                        cancelled = ledger.connection.execute(
                            "SELECT terminal_reason FROM order_intents WHERE price_rule = 'resting_stop' AND status = 'cancelled'"
                        ).fetchall()
                        assert len(cancelled) == 1
                        assert "superseded" in str(cancelled[0]["terminal_reason"])

                    elif exit_staged_session is not None and exit_filled_session is None:
                        exit_filled_session = sess
                        assert len(row["trades_closed"]) == 1
                        assert ledger.open_positions() == []
                        # Normal horizon exit MUST NOT trigger resting-stop cooldown.
                        assert ledger.cooling_tickers(sess, 7) == set()
                        break

                assert exit_staged_session is not None and exit_filled_session is not None
                assert _assert_conservation(runner, s0, exit_filled_session) >= 18
        finally:
            runner.close()

    def test_resting_stop_intraday_drop_gap_down_and_7day_reentry_cooldown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 2, 1), 14)
        s0, s_open, s_stop = sessions[0], sessions[1], sessions[2]
        # Cooldown window = 7 sessions (s_stop .. sessions[8]); sessions[9] is first allowed session.
        s_cooldown_mid = sessions[5]  # 3 sessions after s_stop -> STILL blocked
        s_cooldown_last = sessions[8]  # 6 sessions after s_stop -> STILL blocked (7th day inclusive)
        s_unblocked = sessions[9]  # 7 sessions after s_stop -> ALLOWED

        # Entry at 100, global_stop_loss_pct=0.08 -> resting stop price is 100.10 * 0.92?
        # Note: entry_price on lot includes 10 bps slippage (100.10 -> stop = 92.092), so set slippage_bps="0"
        # for crystal-clear exact $92.00 stop arithmetic.
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {
            # AAPL: intraday drop through $92 stop (open=97 > 92 >= low=90) -> fills at $92.00!
            ("AAPL", s_stop): (Decimal("97"), Decimal("98"), Decimal("90"), Decimal("93")),
            # MSFT: gap-down open below $92 stop (open=85 <= 92) -> fills at $85.00 (bar.open)!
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
                # Attempt to re-enter AAPL so eligible_session hits mid-cooldown, last cooldown day, and unblocked day.
                previous_session(s_cooldown_mid).isoformat(): [
                    _make_candidate("AAPL", previous_session(s_cooldown_mid), strategy="stop_strat", event_key="ev-aapl-cool-mid"),
                ],
                previous_session(s_cooldown_last).isoformat(): [
                    _make_candidate("AAPL", previous_session(s_cooldown_last), strategy="stop_strat", event_key="ev-aapl-cool-last"),
                ],
                previous_session(s_unblocked).isoformat(): [
                    _make_candidate("AAPL", previous_session(s_unblocked), strategy="stop_strat", event_key="ev-aapl-unblocked"),
                ],
            },
        )
        source = ScenarioPriceSource(default_price=Decimal("100"), bar_overrides=bar_overrides)
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="10k",
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=7),
            slippage_bps="0",
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.15),
            ):
                ledger = runner.cohorts[0].ledger
                for sess in sessions[:10]:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["execution_valid"] is True

                # Verify exact stop fill prices on s_stop:
                stop_fills = ledger.read_fills(s_stop, s_stop)
                assert len(stop_fills) == 2
                fills_by_ticker = {
                    ledger.signals_for_intent(f.intent_id)[0].ticker: f for f in stop_fills
                }
                assert fills_by_ticker["AAPL"].reference_price == Decimal("92.00")
                assert fills_by_ticker["AAPL"].fill_price == Decimal("92.00")
                assert fills_by_ticker["MSFT"].reference_price == Decimal("85")
                assert fills_by_ticker["MSFT"].fill_price == Decimal("85")

                # Verify cooldown rejections on s_cooldown_mid and s_cooldown_last.
                rejected_rows = ledger.connection.execute(
                    """SELECT eligible_session, status, terminal_reason
                       FROM order_intents
                       WHERE side = 'buy' AND status = 'rejected'
                       ORDER BY eligible_session"""
                ).fetchall()
                assert [r["eligible_session"] for r in rejected_rows] == [
                    s_cooldown_mid.isoformat(),
                    s_cooldown_last.isoformat(),
                ]
                assert all("cooldown:" in str(r["terminal_reason"]) for r in rejected_rows)

                # Verify AAPL re-entry SUCCEEDS on s_unblocked (first session after 7-session cooldown).
                unblocked_fills = ledger.read_fills(s_unblocked, s_unblocked)
                assert len(unblocked_fills) == 1
                assert unblocked_fills[0].side == "buy"
                assert ledger.signals_for_intent(unblocked_fills[0].intent_id)[0].ticker == "AAPL"
                assert _assert_conservation(runner, s0, sessions[9]) == 10
        finally:
            runner.close()

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "BUG (tradingagents/strategies/state/ledger/book.py:1704-1717 + "
            "daily_pipeline.py:2988-3003): strategy check_exit stop_loss (-5%) cancels "
            "resting_stop and exits via price_rule='next_session_open', bypassing "
            "PortfolioLedger.cooling_tickers which filters strictly on price_rule='resting_stop'."
        ),
    )
    def test_strategy_check_exit_stop_loss_triggers_7day_cooldown_bug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 2, 16), 6)
        s0, s_open, s_drop, s_exit, s_reenter = sessions[0], sessions[1], sessions[2], sessions[3], sessions[4]

        # Drop -6% (from $100 to $94): above global 8% resting_stop ($92),
        # so resting_stop does NOT fire, but EarningsCallStrategy.check_exit (-5%) fires stop_loss!
        bar_overrides = {
            ("AAPL", s_drop): (Decimal("96"), Decimal("97"), Decimal("93"), Decimal("94")),
            ("AAPL", s_exit): (Decimal("94"), Decimal("95"), Decimal("93"), Decimal("94")),
            ("AAPL", s_reenter): (Decimal("94"), Decimal("95"), Decimal("93"), Decimal("94")),
        }

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        real_ec = EarningsCallStrategy()
        strat = ScriptedStrategy(
            "earnings_call",
            schedule={
                s0.isoformat(): [_make_candidate("AAPL", s0, strategy="earnings_call")],
            },
            use_horizon_default=True,
            exit_fn=real_ec.check_exit,
        )
        source = ScenarioPriceSource(default_price=Decimal("100"), bar_overrides=bar_overrides)
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=7),
            slippage_bps="0",
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                ledger = runner.cohorts[0].ledger
                for sess in (s0, s_open, s_drop, s_exit):
                    clock.set_post_close(sess)
                    assert next(iter(runner.run_daily(sess.isoformat()).values()))["execution_valid"] is True

                # Confirm position exited on s_exit via EarningsCallStrategy stop_loss.
                assert ledger.open_positions() == []
                assert len(ledger.read_fills(s_exit, s_exit)) == 1
                # A stop-loss close MUST put AAPL into the 7-session re-entry cooldown!
                assert "AAPL" in ledger.cooling_tickers(s_reenter, 7)
        finally:
            runner.close()


# ===========================================================================
# 7. Corporate Actions: Split & Cash Dividend Ex-Date -> Payment-Date
# ===========================================================================


class TestCorporateActionsSplitAndDividendLifecycle:
    """Verify 2:1 split & cash dividend ex-date -> payment-date receivable settlement."""

    def test_split_and_dividend_ex_date_to_payment_date_settlement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 4, 5), 7)
        s0, s_fill, s_split, s_ex, s_terms, s_pay, s_post = sessions

        split_action = CorporateAction(
            action_id="split-aapl-2for1",
            ticker="AAPL",
            session=s_split,
            action_type="split",
            ratio=Decimal("2"),
            cash_per_share=None,
            source="yfinance",
            fetched_at=session_close(s_split) + timedelta(minutes=16),
            verified=True,
        )
        # Cash dividend arrives on ex-date with payment_date=None, then enriched on s_terms for s_pay!
        div_action_ex = CorporateAction(
            action_id="div-aapl-q2",
            ticker="AAPL",
            session=s_ex,
            action_type="cash_dividend",
            ratio=None,
            cash_per_share=Decimal("1.50"),
            source="yfinance",
            fetched_at=session_close(s_ex) + timedelta(minutes=16),
            verified=True,
            payment_date=None,
        )

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        def _enrich_dividends(pending: tuple[CorporateAction, ...]) -> tuple[CorporateAction, ...]:
            # Payment terms become observable at s_terms close (strictly before s_pay open).
            if clock.now.astimezone(ET).date() < s_terms:
                return ()
            return tuple(
                replace(
                    a,
                    payment_date=s_pay,
                    payment_observed_at=session_close(s_terms),
                    payment_source="sec-8k-fixture",
                    payment_reference="div-notice-2027q2",
                )
                for a in pending
                if a.action_id == "div-aapl-q2"
            )

        # Post-split price halves cleanly from $100 -> $50.
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for sess in (s0, s_fill):
            bar_overrides[("AAPL", sess)] = (Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"))
        for sess in (s_split, s_ex, s_terms, s_pay, s_post):
            bar_overrides[("AAPL", sess)] = (Decimal("50"), Decimal("51"), Decimal("49"), Decimal("50"))

        strat = ScriptedStrategy(
            "corp_strat",
            schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="corp_strat")]},
        )
        source = ScenarioPriceSource(
            bar_overrides=bar_overrides,
            actions_by_session={s_split: [split_action], s_ex: [div_action_ex]},
            dividend_enricher=_enrich_dividends,
        )
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="5k",
            slippage_bps="0",
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20),
            ):
                ledger = runner.cohorts[0].ledger

                # s0: stage buy (20% of $5,000 = $1,000 -> 10 shares @ $100).
                assert next(iter(runner.run_daily(s0.isoformat()).values()))["execution_valid"] is True

                # s_fill: fills 10 shares @ $100 -> cash=$4,000, resting stop=10 shares @ $92.
                clock.set_post_close(s_fill)
                assert next(iter(runner.run_daily(s_fill.isoformat()).values()))["execution_valid"] is True
                snap_fill = ledger.read_snapshots(s_fill, s_fill)[0]
                assert snap_fill.cash == Decimal("4000")
                assert snap_fill.long_market_value == Decimal("1000")

                # s_split: 2:1 split -> 20 shares @ $50 basis, resting stop -> 20 shares @ $46, cash unchanged.
                clock.set_post_close(s_split)
                assert next(iter(runner.run_daily(s_split.isoformat()).values()))["execution_valid"] is True
                lot = ledger.connection.execute(
                    "SELECT original_qty, open_qty, entry_price FROM lots WHERE ticker = 'AAPL'"
                ).fetchone()
                assert (int(lot["original_qty"]), int(lot["open_qty"]), Decimal(str(lot["entry_price"]))) == (
                    20,
                    20,
                    Decimal("50"),
                )
                stop_intent = ledger.pending_exit_intents("AAPL")[0]
                assert stop_intent.requested_qty == 20 and stop_intent.stop_price == Decimal("46")
                snap_split = ledger.read_snapshots(s_split, s_split)[0]
                assert snap_split.cash == Decimal("4000")
                assert snap_split.long_market_value == Decimal("1000")
                assert snap_split.net_equity == Decimal("5000")

                # s_ex: cash dividend $1.50 * 20 shares = $30.00 receivable (cash still $4,000!).
                clock.set_post_close(s_ex)
                assert next(iter(runner.run_daily(s_ex.isoformat()).values()))["execution_valid"] is True
                div_row = ledger.connection.execute(
                    "SELECT amount, payment_date, settled_session FROM dividend_receivables"
                ).fetchone()
                assert Decimal(str(div_row["amount"])) == Decimal("30.0000")
                assert div_row["payment_date"] is None and div_row["settled_session"] is None
                snap_ex = ledger.read_snapshots(s_ex, s_ex)[0]
                assert snap_ex.cash == Decimal("4000")
                assert snap_ex.dividend_receivable == Decimal("30.0000")
                assert snap_ex.net_equity == Decimal("5030.0000")

                # s_terms: payment_date enriched to s_pay, still unsettled.
                clock.set_post_close(s_terms)
                assert next(iter(runner.run_daily(s_terms.isoformat()).values()))["execution_valid"] is True
                div_row_terms = ledger.connection.execute(
                    "SELECT payment_date, settled_session FROM dividend_receivables"
                ).fetchone()
                assert div_row_terms["payment_date"] == s_pay.isoformat()
                assert div_row_terms["settled_session"] is None
                assert ledger.read_snapshots(s_terms, s_terms)[0].cash == Decimal("4000")

                # s_pay: dividend settles into cash (+$30.00), receivable -> $0, net equity conserved!
                clock.set_post_close(s_pay)
                assert next(iter(runner.run_daily(s_pay.isoformat()).values()))["execution_valid"] is True
                div_row_pay = ledger.connection.execute(
                    "SELECT settled_session FROM dividend_receivables"
                ).fetchone()
                assert div_row_pay["settled_session"] == s_pay.isoformat()
                snap_pay = ledger.read_snapshots(s_pay, s_pay)[0]
                assert snap_pay.cash == Decimal("4030.0000")
                assert snap_pay.dividend_receivable == Decimal("0")
                assert snap_pay.net_equity == Decimal("5030.0000")

                # s_post: confirm zero duplicate settlement on subsequent session.
                clock.set_post_close(s_post)
                assert next(iter(runner.run_daily(s_post.isoformat()).values()))["execution_valid"] is True
                snap_post = ledger.read_snapshots(s_post, s_post)[0]
                assert snap_post.cash == Decimal("4030.0000")
                assert snap_post.dividend_receivable == Decimal("0")

                assert _assert_conservation(runner, s0, s_post) == 7
        finally:
            runner.close()


# ===========================================================================
# 8. Risk-Gate Saturation & Sizing Guards
# ===========================================================================


class TestRiskGateSaturationAndSizingGuards:
    """Verify max_positions=8, per_strategy_max=3, 3% daily loss, 15% drawdown, VIX>25, 5% open chase."""

    def test_max_positions_8_and_per_strategy_max_3(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 5, 3), 5)
        s0, s1, s2, s3, s4 = sessions

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        # 3 strategies feeding distinct tickers across sessions:
        # s0 -> 3 fills from strat_a (T1, T2, T3)
        # s1 -> 4th from strat_a (T4 -> MUST be rejected by per_strategy_max=3!) + 3 from strat_b (T5, T6, T7)
        # s2 -> 2 from strat_c (T8, T9 -> hits max_positions=8!)
        # s3 -> 3rd from strat_c (T10 -> MUST be rejected by max_positions=8!)
        strat_a = ScriptedStrategy(
            "strat_a",
            schedule={
                s0.isoformat(): [
                    _make_candidate("AAA", s0, strategy="strat_a"),
                    _make_candidate("AAB", s0, strategy="strat_a"),
                    _make_candidate("AAC", s0, strategy="strat_a"),
                ],
                s1.isoformat(): [
                    _make_candidate("AAD", s1, strategy="strat_a"),
                ],
            },
        )
        strat_b = ScriptedStrategy(
            "strat_b",
            schedule={
                s1.isoformat(): [
                    _make_candidate("BBA", s1, strategy="strat_b"),
                    _make_candidate("BBB", s1, strategy="strat_b"),
                    _make_candidate("BBC", s1, strategy="strat_b"),
                ],
            },
        )
        strat_c = ScriptedStrategy(
            "strat_c",
            schedule={
                s2.isoformat(): [
                    _make_candidate("CCA", s2, strategy="strat_c"),
                    _make_candidate("CCB", s2, strategy="strat_c"),
                ],
                s3.isoformat(): [
                    _make_candidate("CCC", s3, strategy="strat_c"),
                ],
            },
        )
        source = ScenarioPriceSource(default_price=Decimal("50"))
        # Use 10k profile (max_positions=8, sector cap 40% -> set distinct sectors or keep total <= 8*8%=64%)
        # Wait: all default sectors are "Unknown" (sector_concentration_cap=0.40 on 10k!).
        # Assign distinct sectors via enrichment so max_positions=8 is the binding constraint!
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat_a, strat_b, strat_c],
            size_profile="10k",
            risk_gate=RiskGateSettings(
                max_positions=8,
                per_strategy_max=3,
                max_position_pct=0.20,
                min_position_value=100.0,
            ),
            slippage_bps="0",
        )
        sectors = {
            "AAA": "Tech", "AAB": "Health", "AAC": "Energy", "AAD": "Utils",
            "BBA": "Finance", "BBB": "Industrial", "BBC": "Materials",
            "CCA": "Consumer", "CCB": "Telecom", "CCC": "RealEstate",
        }
        runner._fetch_enrichment = lambda _sigs: {  # type: ignore[method-assign]
            "profiles": {tk: {"sector": sec} for tk, sec in sectors.items()}
        }
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.08, confidence=0.40),
            ):
                ledger = runner.cohorts[0].ledger
                for sess in sessions:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["execution_valid"] is True

                # Verify AAD (4th strat_a) was rejected by per_strategy_max=3 at execution!
                aad_rejected = ledger.connection.execute(
                    """SELECT i.status, i.terminal_reason
                       FROM order_intents i
                       JOIN intent_signals isg ON isg.intent_id = i.intent_id
                       JOIN signals s ON s.signal_id = isg.signal_id
                       WHERE s.ticker = 'AAD'"""
                ).fetchall()
                assert len(aad_rejected) == 1
                assert aad_rejected[0]["status"] == "rejected"
                assert "per_strategy_max" in str(aad_rejected[0]["terminal_reason"])

                # Verify book saturated at exactly 8 open positions and CCC (9th) rejected by max_positions!
                open_tickers = {p["ticker"] for p in ledger.open_positions()}
                assert len(open_tickers) == 8
                assert "CCC" not in open_tickers

                # Verify committee policy decision on s3 explicitly recorded max_positions rejection for CCC.
                frozen = ledger.committee_decision(s3, runner._epoch_id, runner.cohorts[0].policy_id)
                assert frozen is not None
                ccc_decisions = [d for d in frozen["policy_decisions"] if d["ticker"] == "CCC"]
                assert len(ccc_decisions) == 1
                assert ccc_decisions[0]["decision"] == "rejected"
                assert ccc_decisions[0]["reason"] == "max_positions"

                assert _assert_conservation(runner, s0, s4) == 5
        finally:
            runner.close()

    def test_daily_loss_limit_3pct_and_max_drawdown_15pct(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 5, 10), 5)
        s0, s1, s2, s3, s4 = sessions

        # s0: stage AAPL (25% of $5k = $1,250 = 12 shares @ $100 -> cash $3,800).
        # s1: AAPL fills at $100 (stop at $92); stage MSFT for s2!
        # s2: AAPL gaps down to $20 (-$960 loss = -19.2% of $5,000 opening equity!).
        #     Wait: at s2 opening_equity = $3,800 + 12*$20 = $4,040, realized loss = -$960 ->
        #     -960 / 4040 = 23.8% >> 3% daily_loss_limit_pct -> blocks MSFT on s2 with daily_loss_limit!
        # s3: stage NVDA for s4! On s4, daily realized loss is $0, while equity = $4,040 vs HWM $5,000
        #     -> drawdown = (5000 - 4040) / 5000 = 19.2% >= 15% max_drawdown_pct -> blocks NVDA with max_drawdown!
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {
            ("AAPL", s2): (Decimal("20"), Decimal("21"), Decimal("19"), Decimal("20")),
        }

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "loss_strat",
            schedule={
                s0.isoformat(): [_make_candidate("AAPL", s0, strategy="loss_strat")],
                s1.isoformat(): [_make_candidate("MSFT", s1, strategy="loss_strat")],
                s3.isoformat(): [_make_candidate("NVDA", s3, strategy="loss_strat")],
            },
        )
        source = ScenarioPriceSource(default_price=Decimal("100"), bar_overrides=bar_overrides)
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="5k",
            risk_gate=RiskGateSettings(
                max_positions=5,
                per_strategy_max=3,
                max_position_pct=0.25,
                min_position_value=100.0,
                daily_loss_limit_pct=0.03,
                max_drawdown_pct=0.15,
            ),
            slippage_bps="0",
        )
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.24),
            ):
                ledger = runner.cohorts[0].ledger
                for sess in sessions:
                    clock.set_post_close(sess)
                    row = next(iter(runner.run_daily(sess.isoformat()).values()))
                    assert row["execution_valid"] is True

                # MSFT on s2 rejected by daily_loss_limit (>= 3% realized loss today).
                msft_row = ledger.connection.execute(
                    """SELECT i.status, i.terminal_reason
                       FROM order_intents i
                       JOIN intent_signals isg ON isg.intent_id = i.intent_id
                       JOIN signals s ON s.signal_id = isg.signal_id
                       WHERE s.ticker = 'MSFT'"""
                ).fetchone()
                assert msft_row["status"] == "rejected"
                assert "daily_loss_limit" in str(msft_row["terminal_reason"])

                # NVDA on s4 rejected by max_drawdown (>= 15% drawdown from HWM with $0 daily loss).
                nvda_row = ledger.connection.execute(
                    """SELECT i.status, i.terminal_reason
                       FROM order_intents i
                       JOIN intent_signals isg ON isg.intent_id = i.intent_id
                       JOIN signals s ON s.signal_id = isg.signal_id
                       WHERE s.ticker = 'NVDA'"""
                ).fetchone()
                assert nvda_row["status"] == "rejected"
                assert "max_drawdown" in str(nvda_row["terminal_reason"])

                assert _assert_conservation(runner, s0, s4) == 5
        finally:
            runner.close()

    def test_vix_above_25_stressed_regime_persisted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s0 = date(2027, 5, 17)
        s1 = next_session(s0)
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy("vix_strat")
        source = ScenarioPriceSource()
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat], vix_level=28.5)
        try:
            r0 = next(iter(runner.run_daily(s0.isoformat()).values()))
            assert r0["execution_valid"] is True
            assert r0["regime"]["vix_level"] == pytest.approx(28.5)
            assert r0["regime"]["vix_regime"] == "elevated"
            assert r0["regime"]["overall_regime"] == "stressed"

            # Verify persisted regime_snapshots table in generation.sqlite3.
            with runner.generation_db.connect(readonly=True) as conn:
                snap_row = conn.execute(
                    "SELECT regime_label, vix_close, payload_json FROM regime_snapshots WHERE session = ?",
                    (s0.isoformat(),),
                ).fetchone()
            assert snap_row is not None
            assert snap_row["regime_label"] == "stressed"
            assert float(snap_row["vix_close"]) == pytest.approx(28.5)
            payload = json.loads(snap_row["payload_json"])
            assert payload["vix_regime"] == "elevated"
            assert payload["overall_regime"] == "stressed"

            # Flip VIX back to normal (18.0) on s1 and verify normal regime transition.
            _wire_offline_research_data(runner, vix_level=18.0)
            clock.set_post_close(s1)
            r1 = next(iter(runner.run_daily(s1.isoformat()).values()))
            assert r1["regime"]["overall_regime"] == "normal"
            assert r1["regime"]["vix_regime"] == "normal"
        finally:
            runner.close()

    def test_open_gap_chase_trim_and_rejection_at_5pct(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 5, 24), 2)
        s0, s1 = sessions

        # 5k profile has max_position_pct=0.25 ($1,250 on $5,000 equity).
        # With annualized_volatility_floor=0.15 and smooth prices, both AAPL & MSFT size at 25% = $1,250.
        # At s0 close=$125 -> 10 shares staged ($1,250 <= 25% cap).
        # On s1 open:
        # - AAPL opens at $128.75 (+3.0% gap <= 5% max_open_chase_pct): 10 * 128.75 = $1,287.50 > $1,250
        #   -> ExecutionBridge TRIMS to 9 shares ($1,158.75 <= $1,250) and fills cleanly!
        # - MSFT opens at $132.50 (+6.0% gap > 5% max_open_chase_pct):
        #   -> ExecutionBridge REJECTS with max_open_chase_pct!
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {
            ("AAPL", s0): (Decimal("125"), Decimal("126"), Decimal("124"), Decimal("125")),
            ("MSFT", s0): (Decimal("125"), Decimal("126"), Decimal("124"), Decimal("125")),
            ("AAPL", s1): (Decimal("128.75"), Decimal("130"), Decimal("128"), Decimal("129")),
            ("MSFT", s1): (Decimal("132.50"), Decimal("134"), Decimal("131"), Decimal("133")),
        }

        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "gap_strat",
            schedule={
                s0.isoformat(): [
                    _make_candidate("AAPL", s0, strategy="gap_strat"),
                    _make_candidate("MSFT", s0, strategy="gap_strat"),
                ]
            },
        )
        source = ScenarioPriceSource(default_price=Decimal("125"), bar_overrides=bar_overrides)
        runner = _build_runner(
            tmp_path,
            price_source=source,
            strategies=[strat],
            size_profile="5k",
            portfolio_policy=ConfigPortfolioPolicy(max_open_chase_pct=0.05),
            slippage_bps="0",
        )
        # Distinct sectors so max_position_pct (25%) is the exact binding cap for AAPL trim.
        runner._fetch_enrichment = lambda _sigs: {  # type: ignore[method-assign]
            "profiles": {"AAPL": {"sector": "Tech"}, "MSFT": {"sector": "Software"}}
        }
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.25, confidence=1.0),
            ):
                ledger = runner.cohorts[0].ledger
                assert next(iter(runner.run_daily(s0.isoformat()).values()))["execution_valid"] is True

                # Both intents staged at 10 shares ($1,250 / $125).
                pending = {
                    ledger.signals_for_intent(i.intent_id)[0].ticker: i
                    for i in ledger.pending_intents(s1)
                }
                assert pending["AAPL"].requested_qty == 10
                assert pending["MSFT"].requested_qty == 10

                clock.set_post_close(s1)
                assert next(iter(runner.run_daily(s1.isoformat()).values()))["execution_valid"] is True

                # AAPL filled with trimmed quantity (9 < 10)!
                fills = ledger.read_fills(s1, s1)
                assert len(fills) == 1
                assert ledger.signals_for_intent(fills[0].intent_id)[0].ticker == "AAPL"
                assert fills[0].quantity == 9
                assert fills[0].reference_price == Decimal("128.75")

                # MSFT rejected for >5% overnight gap chase!
                msft_intent = ledger.intent(pending["MSFT"].intent_id)
                assert msft_intent is not None and msft_intent.status == "rejected"
                msft_reason = ledger.connection.execute(
                    "SELECT terminal_reason FROM order_intents WHERE intent_id = ?",
                    (pending["MSFT"].intent_id,),
                ).fetchone()["terminal_reason"]
                assert "max_open_chase_pct" in str(msft_reason)

                assert _assert_conservation(runner, s0, s1) == 2
        finally:
            runner.close()

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "BUG (tradingagents/strategies/orchestration/session_executor.py:1054-1060, 1155-1170): "
            "_current_intent_policy_context excludes the candidate intent and never injects "
            "meta['sector'] into intent_context.sectors, causing T+1 open execution to evaluate "
            "every new equity as sector='Unknown'."
        ),
    )
    def test_t1_open_execution_preserves_staged_candidate_sector_bug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions = _xnys_sessions(date(2027, 6, 1), 2)
        s0, s1 = sessions
        clock = _SimulatedClock(session_close(s0) + timedelta(minutes=20))
        clock.install(monkeypatch)

        strat = ScriptedStrategy(
            "sector_strat",
            schedule={s0.isoformat(): [_make_candidate("AAPL", s0, strategy="sector_strat")]},
        )
        source = ScenarioPriceSource(default_price=Decimal("100"))
        runner = _build_runner(tmp_path, price_source=source, strategies=[strat], size_profile="5k", slippage_bps="0")
        runner._fetch_enrichment = lambda _sigs: {"profiles": {"AAPL": {"sector": "Technology"}}}  # type: ignore[method-assign]
        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.20, confidence=0.8),
            ):
                assert next(iter(runner.run_daily(s0.isoformat()).values()))["execution_valid"] is True
                cohort = runner.cohorts[0]
                pending = cohort.ledger.pending_intents(s1)
                assert len(pending) == 1
                # Confirmed persisted on intent_meta at staging time:
                assert cohort.ledger.intent_meta(pending[0].intent_id)["sector"] == "Technology"

                ctx = cohort.executor._current_intent_policy_context(
                    s1,
                    pending[0].intent_id,
                    {"AAPL": Decimal("100")},
                    {},
                    annualized_volatility_evidence={"AAPL": 0.15},
                    candidate_ticker="AAPL",
                )
                assert ctx.sectors.get("AAPL") == "Technology"
        finally:
            runner.close()


# ===========================================================================
# 9. Long-Run State Limits (>100 Sessions, SQLite Quick Check, Conservation)
# ===========================================================================


class TestLongRunStateLimitsAndFullYearConservation:
    """Drive 105 consecutive sessions across Dec 2026 -> May 2027 with full SQLite checks."""

    def test_105_sessions_run_history_cap_sqlite_count_quick_check_and_conservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 105 consecutive XNYS sessions spanning Dec 21, 2026 -> May 21, 2027:
        # crosses Dec 24 half-day, Christmas gap, 2026->2027 year rollover,
        # MLK/Presidents/Good Friday holidays, Mar 14 DST spring-forward, Apr 1 season boundary!
        total_sessions = _MAX_RUN_HISTORY + 5  # 105 > 100
        sessions = _xnys_sessions(date(2026, 12, 21), total_sessions)
        assert date(2026, 12, 24) in sessions
        assert date(2026, 12, 31) in sessions
        assert date(2027, 1, 4) in sessions
        assert date(2027, 3, 12) in sessions and date(2027, 3, 15) in sessions
        assert date(2027, 4, 1) in sessions

        # Bootstrap a real generation via GenerationManager with a frozen isolated config (8 cohorts).
        isolated_cfg = replace(
            DEFAULT_GENERATION_CONFIG,
            cohort_layout="isolated",
            isolated_horizon="30d",
            blocked_tickers=(),
            paper_ledger=replace(
                DEFAULT_GENERATION_CONFIG.paper_ledger,
                benchmark_symbols=("SPY", "BIL"),
                bar_max_age_hours=24,
            ),
        )
        profile_path = tmp_path / "isolated_profile.json"
        profile_path.write_text(json.dumps(isolated_cfg.to_dict(), indent=2), encoding="utf-8")

        manager = GenerationManager(tmp_path)
        gen = manager.start_generation(
            "105-session full-year lifecycle verification",
            config_file=profile_path,
            git_commit="19f88c5d0ccc0000000000000000000000000000",
            git_branch="main",
        )
        cohorts = build_cohorts_for_config(isolated_cfg, state_dir=gen.state_dir, use_llm=False)
        assert len(cohorts) == 8

        clock = _SimulatedClock(session_close(sessions[0]) + timedelta(minutes=20))
        clock.install(monkeypatch)

        # Schedule periodic signals across the 105-session campaign (every 25 sessions)
        # so entries, holds, horizon exits, and 5d/10d/20d/30d outcomes all exercise continuously.
        tickers_cycle = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"]
        ec_schedule: dict[str, list[Candidate]] = {}
        for idx in range(0, 85, 25):
            sess = sessions[idx]
            tk = tickers_cycle[(idx // 25) % len(tickers_cycle)]
            ec_schedule[sess.isoformat()] = [
                _make_candidate(
                    tk,
                    sess,
                    strategy="earnings_call",
                    event_key=f"longrun:{tk}:{idx}",
                )
            ]
        # Provide all 5 ACTIVE_STRATEGIES so isolated books map cleanly.
        strategies = [
            ScriptedStrategy(
                "earnings_call",
                schedule=ec_schedule,
                hold_days=15,
            ),
            *[ScriptedStrategy(name) for name in ACTIVE_STRATEGIES if name != "earnings_call"],
        ]

        # Include a mid-campaign split and cash dividend on AAPL to test long-run conservation with actions.
        s_split = sessions[4]
        s_div_ex = sessions[6]
        s_div_pay = sessions[9]
        bar_overrides: dict[tuple[str, date], tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for idx, sess in enumerate(sessions):
            px = Decimal("50") if idx >= 4 else Decimal("100")
            bar_overrides[("AAPL", sess)] = (px, px + Decimal("1"), px - Decimal("1"), px)

        actions_by_session = {
            s_split: [
                CorporateAction(
                    "longrun-split",
                    "AAPL",
                    s_split,
                    "split",
                    Decimal("2"),
                    None,
                    "yfinance",
                    session_close(s_split) + timedelta(minutes=16),
                    True,
                )
            ],
            s_div_ex: [
                CorporateAction(
                    "longrun-div",
                    "AAPL",
                    s_div_ex,
                    "cash_dividend",
                    None,
                    Decimal("1.00"),
                    "yfinance",
                    session_close(s_div_ex) + timedelta(minutes=16),
                    True,
                    payment_date=s_div_pay,
                    payment_observed_at=session_close(s_div_ex),
                    payment_source="fixture",
                    payment_reference="longrun-q1",
                )
            ],
        }
        source = ScenarioPriceSource(
            default_price=Decimal("100"),
            bar_overrides=bar_overrides,
            actions_by_session=actions_by_session,
        )

        # Pre-populate research price cache once across the entire campaign window for speed.
        runner = DailyRunner(
            cohorts,
            isolated_cfg,
            generation_id=gen.gen_id,
            generation_commit=gen.git_commit,
            state_dir=Path(gen.state_dir),
            price_source=source,
            strategies=[],
        )
        runner.strategies = strategies
        runner._active_strategy_names = frozenset(s.name for s in strategies)
        full_start = sessions[0] - timedelta(days=120)
        for tk in tickers_cycle:
            runner.data_acquisition.price_cache[tk] = _offline_price_series(tk, full_start, sessions[-1])
        _wire_offline_research_data(runner, vix_level=18.0)

        try:
            with patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                side_effect=_committee_from_signals(0.08, confidence=0.40),
            ):
                for sess in sessions:
                    clock.set_post_close(sess)
                    res = runner.run_daily(sess.isoformat())
                    assert len(res) == 8
                    assert all(
                        not row["error"] and row["execution_valid"] and row["staging_valid"]
                        for row in res.values()
                    )
                    manager.record_run_history(
                        gen.gen_id,
                        {
                            "date": sess.isoformat(),
                            "action": "daily",
                            "outcome": "clean",
                            "success": True,
                            "execution_valid": True,
                        },
                    )

            # 9a. manifest.json run_history is strictly capped at _MAX_RUN_HISTORY (100).
            reloaded = manager.get_generation(gen.gen_id)
            assert reloaded is not None
            assert len(reloaded.run_history) == _MAX_RUN_HISTORY == 100
            assert reloaded.run_history[0]["date"] == sessions[5].isoformat()
            assert reloaded.run_history[-1]["date"] == sessions[-1].isoformat()

            # 9b. _count_completed_sessions() retains the TRUE count (105) from SQLite!
            manifest = json.loads(manager.manifest_path.read_text(encoding="utf-8"))
            gen_row = next(r for r in manifest["generations"] if r["gen_id"] == gen.gen_id)
            assert _count_completed_sessions(tmp_path, gen_row) == total_sessions == 105

            # 9c. PRAGMA quick_check == "ok" on unified generation.sqlite3.
            db_path = Path(gen.state_dir) / GENERATION_DB_FILENAME
            _assert_sqlite_quick_check(db_path)

            # 9d. Exact Decimal conservation across all 105 * 8 = 840 snapshots.
            checked = _assert_conservation(runner, sessions[0], sessions[-1])
            assert checked == total_sessions * len(cohorts) == 840

            # 9e. Outcomes matured across all 4 production windows during the campaign.
            outcomes = runner._metric_store.read_outcomes(runner._epoch_id)
            assert {o.holding_sessions for o in outcomes} == set(OUTCOME_WINDOWS)
        finally:
            runner.close()
