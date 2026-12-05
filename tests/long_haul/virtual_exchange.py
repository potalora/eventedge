"""Deterministic Virtual Exchange, Clock, Gemini 4 HTTP stub, and soak runner.

Injects ONLY at external market-data, Tier-2 source, clock, and Gemini HTTP
boundaries while exercising the real ``DailyRunner``, ``SessionExecutor``,
``PortfolioLedger``, ``GenerationDB``, ``GenerationManager``, ``LLMAnalyzer``,
``PortfolioCommittee``, ``operational_report``, and CLI commands.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import statistics
import time
from typing import Any
from unittest.mock import patch

import httpx
import pandas as pd

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    build_cohorts_for_config,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.execution import (
    CorporateAction,
    MarketBar,
    stable_id,
)
from tradingagents.strategies.execution.alpaca_daily_bar import (
    SOURCE as SIP_BAR_SOURCE,
)
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    CandidateBarAttempt,
    CandidateBarResolution,
)
from tradingagents.strategies.modules.commodity_macro import COMMODITY_ETFS
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    YAHOO_RESEARCH_CORE_TICKERS,
)
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    write_operational_report,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import (
    is_session,
    next_session,
    previous_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME

from .faults import FaultSchedule, default_fault_schedule
from .oracle import InvariantViolation, SessionOracle, sqlite_file_hashes


UTC = timezone.utc

# Default start date chosen so 252 XNYS sessions span Mar 2026 -> Mar 2027:
# crosses growing-season start/end (Apr/Oct), DST flips (Mar/Nov/Mar),
# 13:00 ET half-days (Jul 2, Nov 27, Dec 24), all US holidays, and 2026->2027 rollover.
DEFAULT_START_DATE = date(2026, 3, 2)

BENCHMARK_SYMBOLS: tuple[str, ...] = ("SPY", "BIL", "VTI", "VT")
EQUITY_UNIVERSE: tuple[str, ...] = (
    "AAPL",
    "MSFT",
    "AMZN",
    "NVDA",
    "CAT",
    "DE",
    "LMT",
    "BA",
    "ACN",
    "BAH",
    "OMC",
)
QUARANTINE_TICKER = "QRTN"

# Verified UEI / legal-name issuers from bundled config/govt_contracts_uei_crosswalk.json
_VERIFIED_AWARD_ISSUERS: tuple[tuple[str, str, str], ...] = (
    ("ACN", "C47BNA8GM833", "ACCENTURE FEDERAL SERVICES LLC"),
    ("OMC", "CZJKHV86FSB2", "KETCHUM INC"),
    ("AMZN", "Q9L8M7N6P5R4", "AMAZON WEB SERVICES INC"),
    ("BAH", "A1B2C3D4E5F6", "BOOZ ALLEN HAMILTON HOLDING CORPORATION"),
)

_SECTOR_MAP: dict[str, tuple[str, float, str]] = {
    "AAPL": ("Technology", 3.1e12, "EQUITY"),
    "MSFT": ("Technology", 2.9e12, "EQUITY"),
    "AMZN": ("Consumer Cyclical", 2.0e12, "EQUITY"),
    "NVDA": ("Technology", 2.8e12, "EQUITY"),
    "CAT": ("Industrials", 1.8e11, "EQUITY"),
    "DE": ("Industrials", 1.2e11, "EQUITY"),
    "LMT": ("Industrials", 1.1e11, "EQUITY"),
    "BA": ("Industrials", 1.3e11, "EQUITY"),
    "ACN": ("Technology", 2.0e11, "EQUITY"),
    "BAH": ("Industrials", 1.8e10, "EQUITY"),
    "OMC": ("Communication Services", 1.9e10, "EQUITY"),
    "ADM": ("Consumer Defensive", 2.8e10, "EQUITY"),
    "BG": ("Consumer Defensive", 1.4e10, "EQUITY"),
    "CTVA": ("Basic Materials", 3.8e10, "EQUITY"),
    "FMC": ("Basic Materials", 7.5e9, "EQUITY"),
    "PEP": ("Consumer Defensive", 2.2e11, "EQUITY"),
    "KO": ("Consumer Defensive", 2.6e11, "EQUITY"),
    "GIS": ("Consumer Defensive", 3.9e10, "EQUITY"),
    "MDLZ": ("Consumer Defensive", 9.0e10, "EQUITY"),
    "MOS": ("Basic Materials", 1.0e10, "EQUITY"),
    "NTR": ("Basic Materials", 2.7e10, "EQUITY"),
    "QRTN": ("Industrials", 5.0e9, "EQUITY"),
}

_BASE_PRICES: dict[str, float] = {
    "SPY": 540.0,
    "BIL": 91.5,
    "VTI": 270.0,
    "VT": 115.0,
    "SHY": 82.0,
    "TLT": 92.0,
    "AAPL": 195.0,
    "MSFT": 410.0,
    "AMZN": 185.0,
    "NVDA": 125.0,
    "CAT": 340.0,
    "DE": 390.0,
    "LMT": 465.0,
    "BA": 180.0,
    "ACN": 330.0,
    "BAH": 150.0,
    "OMC": 95.0,
    "DBA": 25.0,
    "WEAT": 6.2,
    "CORN": 20.5,
    "MOO": 72.0,
    "SOYB": 24.0,
    "ADM": 58.0,
    "BG": 96.0,
    "CTVA": 55.0,
    "FMC": 58.0,
    "PEP": 168.0,
    "KO": 64.0,
    "GIS": 68.0,
    "MDLZ": 70.0,
    "MOS": 30.0,
    "NTR": 54.0,
    "GLD": 225.0,
    "SLV": 28.0,
    "PDBC": 14.0,
    "COPX": 42.0,
    "XLE": 90.0,
    "USO": 75.0,
    "UNG": 16.0,
    "QRTN": 48.0,
}


def xnys_sessions(start_date: date, count: int) -> tuple[date, ...]:
    """Return ``count`` consecutive real XNYS sessions on or after ``start_date``."""
    if count <= 0:
        raise ValueError("count must be positive")
    cur = start_date if is_session(start_date) else next_session(start_date)
    out = [cur]
    while len(out) < count:
        cur = next_session(cur)
        out.append(cur)
    return tuple(out)


def warmup_sessions(first_session: date, count: int = 65) -> tuple[date, ...]:
    """Return ``count`` real XNYS sessions strictly before ``first_session``."""
    desc: list[date] = []
    cur = first_session
    for _ in range(count):
        cur = previous_session(cur)
        desc.append(cur)
    return tuple(reversed(desc))


def _dec_px(val: float) -> Decimal:
    return Decimal(f"{max(0.50, val):.4f}")


class VirtualClock:
    """Deterministic UTC clock advanced session-by-session past XNYS close."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 3, 2, 21, 30, tzinfo=UTC)

    def set(self, instant: datetime) -> None:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("VirtualClock requires timezone-aware datetime")
        self._now = instant.astimezone(UTC)

    def advance_to_session(self, session: date, *, minutes_after_close: int = 30) -> datetime:
        instant = session_close(session).astimezone(UTC) + timedelta(minutes=minutes_after_close)
        self._now = instant
        return instant

    def now(self, tz: Any = None) -> datetime:
        return self._now.astimezone(tz) if tz is not None else self._now.replace(tzinfo=None)

    def utc_now(self) -> datetime:
        return self._now

    def utc_now_iso(self) -> str:
        return self._now.isoformat()

    @contextmanager
    def patch(self):
        clock = self

        class _FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return clock.now(tz)

        targets = (
            ("tradingagents.strategies.orchestration.daily_pipeline.datetime", _FrozenDateTime),
            ("tradingagents.strategies.orchestration.session_executor.datetime", _FrozenDateTime),
            ("tradingagents.strategies.orchestration.session_executor._utc_now", clock.utc_now),
            ("tradingagents.strategies.execution.price_source._utc_now", clock.utc_now),
            ("tradingagents.strategies.orchestration.data_acquisition.datetime", _FrozenDateTime),
            ("tradingagents.strategies.orchestration.trading_calendar.datetime", _FrozenDateTime),
            ("tradingagents.strategies.state.generation_db.datetime", _FrozenDateTime),
            ("tradingagents.strategies.state.generation_db._utc_now_iso", clock.utc_now_iso),
            ("tradingagents.strategies.state.ledger.book.datetime", _FrozenDateTime),
            ("tradingagents.strategies.orchestration.generation_manager.datetime", _FrozenDateTime),
            ("tradingagents.strategies.metrics.store.datetime", _FrozenDateTime),
        )
        with ExitStack() as stack:
            for target, replacement in targets:
                stack.enter_context(patch(target, replacement))
            yield self


@dataclass(frozen=True)
class _BarSpec:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    adj_close: Decimal


@dataclass(frozen=True)
class _ActionSpec:
    ticker: str
    ex_session: date
    action_type: str  # "split" | "cash_dividend"
    ratio: Decimal | None = None
    cash_per_share: Decimal | None = None
    payment_date: date | None = None


@dataclass
class SyntheticMarket:
    """Seedable multi-regime market + corporate-action + strategy event world."""

    seed: int
    sessions: tuple[date, ...]
    warmup: tuple[date, ...]
    all_sessions: tuple[date, ...]
    bars: dict[tuple[str, date], _BarSpec]
    vix_by_session: dict[date, float]
    hy_spread_by_session: dict[date, float]
    regime_by_session: dict[date, str]
    actions_by_session: dict[date, tuple[_ActionSpec, ...]]
    price_frames: dict[str, pd.DataFrame]
    vix_frame: pd.DataFrame
    fred_series: dict[str, dict[str, float]]
    finnhub_by_session: dict[date, dict[str, Any]]
    usaspending_by_session: dict[date, dict[str, Any]]
    cftc_by_session: dict[date, dict[str, Any]]
    ag_by_session: dict[date, dict[str, dict[str, Any]]]

    @classmethod
    def generate(
        cls,
        *,
        seed: int = 2026,
        session_count: int = 252,
        start_date: date = DEFAULT_START_DATE,
        warmup_count: int = 65,
    ) -> SyntheticMarket:
        sessions = xnys_sessions(start_date, session_count)
        warmup = warmup_sessions(sessions[0], warmup_count)
        all_sessions = warmup + sessions
        rng = random.Random(seed)

        tickers = sorted(
            set(BENCHMARK_SYMBOLS)
            | set(YAHOO_RESEARCH_CORE_TICKERS)
            | set(EQUITY_UNIVERSE)
            | set(AG_TICKERS_FULL.values())
            | set(COMMODITY_ETFS)
            | {QUARANTINE_TICKER}
        )

        # Piecewise multi-regime schedule over active sessions
        regime_by_session: dict[date, str] = {}
        vix_by_session: dict[date, float] = {}
        hy_spread_by_session: dict[date, float] = {}
        for day in warmup:
            regime_by_session[day] = "benign_rally"
            vix_by_session[day] = round(14.5 + rng.uniform(-1.0, 1.5), 2)
            hy_spread_by_session[day] = round(3.3 + rng.uniform(-0.15, 0.15), 2)

        for idx, day in enumerate(sessions):
            frac = idx / max(1, session_count - 1)
            if frac < 0.28:
                reg, vix_base, hy_base = "benign_rally", 14.5, 3.2
            elif frac < 0.55:
                reg, vix_base, hy_base = "stressed_drawdown", 30.5, 5.5
            elif frac < 0.72:
                reg, vix_base, hy_base = "gap_volatility", 22.0, 4.4
            else:
                reg, vix_base, hy_base = "recovery_rotation", 16.5, 3.6
            regime_by_session[day] = reg
            vix_by_session[day] = round(max(10.0, vix_base + rng.uniform(-2.0, 2.5)), 2)
            hy_spread_by_session[day] = round(max(2.5, hy_base + rng.uniform(-0.2, 0.25)), 2)

        # Schedule realistic forward 2:1 splits and ex->pay cash dividends
        actions_map: dict[date, list[_ActionSpec]] = {}

        def _add_action(spec: _ActionSpec) -> None:
            actions_map.setdefault(spec.ex_session, []).append(spec)

        if session_count >= 12:
            split_targets = [
                (min(session_count - 3, max(4, int(session_count * 0.16))), "AAPL"),
                (min(session_count - 3, max(6, int(session_count * 0.24))), "ACN"),
                (min(session_count - 3, max(8, int(session_count * 0.72))), "MSFT"),
            ]
            if session_count >= 100:
                split_targets.extend(
                    [
                        (int(session_count * 0.48), "BAH"),
                        (int(session_count * 0.84), "AMZN"),
                    ]
                )
            seen_splits: set[tuple[str, date]] = set()
            for s_idx, tk in split_targets:
                if 2 <= s_idx < session_count - 2 and (tk, sessions[s_idx]) not in seen_splits:
                    seen_splits.add((tk, sessions[s_idx]))
                    _add_action(
                        _ActionSpec(
                            ticker=tk,
                            ex_session=sessions[s_idx],
                            action_type="split",
                            ratio=Decimal("2"),
                        )
                    )

            div_tickers = ("AAPL", "MSFT", "AMZN", "ACN", "BAH", "DE", "ADM")
            step = max(4, session_count // 12)
            for k, d_idx in enumerate(range(3, session_count - 6, step)):
                tk = div_tickers[k % len(div_tickers)]
                ex_day = sessions[d_idx]
                pay_day = sessions[min(session_count - 1, d_idx + 4)]
                _add_action(
                    _ActionSpec(
                        ticker=tk,
                        ex_session=ex_day,
                        action_type="cash_dividend",
                        cash_per_share=Decimal("0.50"),
                        payment_date=pay_day,
                    )
                )

        actions_by_session = {d: tuple(v) for d, v in actions_map.items()}
        split_lookup: dict[tuple[str, date], Decimal] = {
            (a.ticker, a.ex_session): a.ratio
            for acts in actions_by_session.values()
            for a in acts
            if a.action_type == "split" and a.ratio is not None
        }
        div_lookup: dict[tuple[str, date], Decimal] = {
            (a.ticker, a.ex_session): a.cash_per_share
            for acts in actions_by_session.values()
            for a in acts
            if a.action_type == "cash_dividend" and a.cash_per_share is not None
        }

        # Pre-pick targeted flash-dip sessions (trigger resting stops) and open-gap chase sessions
        flash_dip_targets: set[tuple[str, date]] = set()
        open_gap_targets: set[tuple[str, date]] = set()
        for idx, day in enumerate(sessions):
            reg = regime_by_session[day]
            if reg == "stressed_drawdown" and idx % 3 == 1:
                for tk in ("AAPL", "MSFT", "ACN", "BAH", "AMZN", "GLD", "ADM"):
                    flash_dip_targets.add((tk, day))
            if reg == "gap_volatility" and idx % 2 == 1:
                for tk in ("AAPL", "MSFT", "AMZN", "NVDA", "CAT", "DE", "LMT", "BA", "ACN", "BAH", "OMC"):
                    open_gap_targets.add((tk, day))

        # Generate OHLCV bars + continuous total-return adjusted closes
        bars: dict[tuple[str, date], _BarSpec] = {}
        active_set = set(sessions)
        for tk in tickers:
            tk_rng = random.Random(seed * 1009 + int(hashlib.sha256(tk.encode()).hexdigest()[:8], 16))
            raw_close = _BASE_PRICES.get(tk, 100.0)
            adj_close = raw_close
            is_bond = tk in {"BIL", "SHY"}
            is_ag_or_comm = tk in set(AG_TICKERS_FULL.values()) | set(COMMODITY_ETFS)

            for day in all_sessions:
                reg = regime_by_session[day]
                split_ratio = split_lookup.get((tk, day))
                if split_ratio is not None:
                    raw_close = raw_close / float(split_ratio)

                if is_bond:
                    drift, vol = 0.00018, 0.0004
                elif reg == "benign_rally":
                    drift, vol = (0.0022 if is_ag_or_comm else 0.0014), 0.012
                elif reg == "stressed_drawdown":
                    drift, vol = (0.0012 if tk in {"GLD", "SLV", "TLT"} else -0.0030), 0.022
                elif reg == "gap_volatility":
                    drift, vol = 0.0005, 0.018
                else:
                    drift, vol = 0.0016, 0.013

                gap = tk_rng.gauss(0.0, vol * 0.35)
                if (tk, day) in open_gap_targets and day in active_set:
                    gap = 0.075  # > 5% max_open_chase_pct trigger
                open_px = max(1.0, raw_close * (1.0 + gap))
                ret = drift + tk_rng.gauss(0.0, vol)
                close_px = max(1.0, open_px * (1.0 + ret))
                hi_pad = abs(tk_rng.gauss(0.006, 0.004))
                lo_pad = abs(tk_rng.gauss(0.006, 0.004))
                high_px = max(open_px, close_px) * (1.0 + hi_pad)
                low_px = max(0.50, min(open_px, close_px) * (1.0 - lo_pad))

                if (tk, day) in flash_dip_targets and day in active_set:
                    # Intraday flash dip -12% below open to exercise resting stop fills cleanly
                    low_px = max(0.50, min(low_px, open_px * 0.875))

                # Total-return adjusted close reflects raw return + dividend reinvestment
                div_amt = float(div_lookup.get((tk, day), Decimal("0")))
                daily_tr = ((close_px + div_amt) / max(0.01, raw_close)) - 1.0
                adj_close = max(0.50, adj_close * (1.0 + daily_tr))
                raw_close = close_px

                b_open = _dec_px(open_px)
                b_close = _dec_px(close_px)
                b_high = max(b_open, b_close, _dec_px(high_px))
                b_low = min(b_open, b_close, _dec_px(low_px))
                bars[(tk, day)] = _BarSpec(
                    open=b_open,
                    high=b_high,
                    low=b_low,
                    close=b_close,
                    volume=int(1_500_000 + tk_rng.randint(0, 750_000)),
                    adj_close=_dec_px(adj_close),
                )

        # Build pandas DataFrames for fast causal slicing
        index = pd.DatetimeIndex([pd.Timestamp(d) for d in all_sessions])
        price_frames: dict[str, pd.DataFrame] = {}
        for tk in tickers:
            price_frames[tk] = pd.DataFrame(
                {
                    "Open": [float(bars[(tk, d)].open) for d in all_sessions],
                    "High": [float(bars[(tk, d)].high) for d in all_sessions],
                    "Low": [float(bars[(tk, d)].low) for d in all_sessions],
                    "Close": [float(bars[(tk, d)].close) for d in all_sessions],
                    "Volume": [bars[(tk, d)].volume for d in all_sessions],
                },
                index=index,
            )
        vix_frame = pd.DataFrame(
            {"Close": [vix_by_session[d] for d in all_sessions]},
            index=index,
        )

        # FRED monthly CPI + FEDFUNDS (18 months back so _real_rate_points always has 12m YoY) + daily VIXCLS/HY
        fred_series: dict[str, dict[str, float]] = {
            "VIXCLS": {d.isoformat(): vix_by_session[d] for d in all_sessions},
            "BAMLH0A0HYM2": {d.isoformat(): hy_spread_by_session[d] for d in all_sessions},
            "FEDFUNDS": {},
            "CPIAUCSL": {},
        }
        month_cursor = date(all_sessions[0].year - 1, all_sessions[0].month, 1)
        end_month = date(all_sessions[-1].year, all_sessions[-1].month, 1)
        m_step = 0
        while month_cursor <= end_month:
            key = month_cursor.isoformat()
            fred_series["FEDFUNDS"][key] = round(4.50 - 0.02 * m_step, 2)
            fred_series["CPIAUCSL"][key] = round(310.0 + 0.65 * m_step, 2)
            m_step += 1
            if month_cursor.month == 12:
                month_cursor = date(month_cursor.year + 1, 1, 1)
            else:
                month_cursor = date(month_cursor.year, month_cursor.month + 1, 1)

        # Strategy event schedules per active session (causal timestamps <= session_close)
        finnhub_by_session: dict[date, dict[str, Any]] = {}
        usaspending_by_session: dict[date, dict[str, Any]] = {}
        cftc_by_session: dict[date, dict[str, Any]] = {}
        ag_by_session: dict[date, dict[str, dict[str, Any]]] = {}

        earnings_pool = ("AAPL", "MSFT", "AMZN", "NVDA", "CAT", "DE", "LMT", "BA")
        sc_pool = ("CAT", "NVDA", "BA", "DE", "AAPL")
        for idx, day in enumerate(sessions):
            prev_day = previous_session(day)
            obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
            qtr = ((day.month - 1) // 3) + 1

            # Finnhub: rotating numeric-surprise + news-enriched earnings & supply-chain disruption
            transcripts: list[dict[str, Any]] = []
            earnings_cal: list[dict[str, Any]] = []
            disruption_news: list[dict[str, Any]] = []
            if idx % 2 == 0:
                sym = earnings_pool[(idx // 2) % len(earnings_pool)]
                # Unique fiscal key per occurrence across a 1-year horizon
                fiscal_year = day.year * 10 + (idx // 16)
                eps_est = 2.00
                eps_act = 2.38 if (idx % 6 != 4) else 1.72
                # Numeric-only entry (actionable under both use_llm=False and use_llm=True)
                earnings_cal.append(
                    {
                        "symbol": sym,
                        "year": fiscal_year,
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": eps_act,
                        "epsEstimate": eps_est,
                        "revenueActual": 25_000_000_000,
                        "observed_at": obs_ts,
                    }
                )
            if idx % 5 == 1:
                sym2 = earnings_pool[((idx // 5) + 3) % len(earnings_pool)]
                transcripts.append(
                    {
                        "symbol": sym2,
                        "year": day.year * 10 + (idx // 15) + 100,
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": 3.15,
                        "epsEstimate": 2.75,
                        "revenueActual": 40_000_000_000,
                        "transcript_text": (
                            f"{sym2} reported strong quarterly beat with raised full-year guidance "
                            f"and expanding operating margins on {day.isoformat()}."
                        ),
                        "text_source": "earnings_news",
                        "news_count": 2,
                        "published_at": obs_ts,
                        "observed_at": obs_ts,
                    }
                )
            if idx % 6 == 2:
                sc_sym = sc_pool[(idx // 6) % len(sc_pool)]
                disruption_news.append(
                    {
                        "id": f"sc-{seed}-{idx}-{sc_sym}",
                        "symbol": sc_sym,
                        "headline": f"{sc_sym} faces regional supply chain port congestion and component shortage",
                        "summary": f"Tier-1 suppliers for {sc_sym} reported temporary factory backlog on {day.isoformat()}.",
                        "source": "virtual-wire",
                        "url": f"https://example.invalid/sc/{seed}/{idx}/{sc_sym}",
                        "published_at": obs_ts,
                    }
                )

            finnhub_by_session[day] = {
                "transcripts": transcripts,
                "earnings_calendar": earnings_cal,
                "disruption_news": disruption_news,
                "supply_chains": {s: ["AAPL", "CAT", "DE"] for s in sc_pool},
                "coverage": {"complete": True, "status": "ok"},
            }

            # USASpending: periodic verified awards matching bundled crosswalk
            contracts: list[dict[str, Any]] = []
            if idx % 3 == 0:
                issuer_tk, uei, legal_name = _VERIFIED_AWARD_ISSUERS[(idx // 3) % len(_VERIFIED_AWARD_ISSUERS)]
                award_id = f"CONT_AWD_{seed}_{idx:04d}_{issuer_tk}"
                contracts.append(
                    {
                        "award_id": award_id,
                        "award_key": f"usaspending:{award_id}",
                        "recipient_name": legal_name,
                        "recipient_uei": uei,
                        "recipient_id": f"REC-{uei}",
                        "parent_recipient_uei": "",
                        "parent_recipient_name": "",
                        "recipient_identity_status": "native_award_verified",
                        "recipient_identity_source": "virtual_usaspending",
                        "amount": 420_000_000.0 + (idx % 5) * 45_000_000.0,
                        "base_obligation_date": prev_day.isoformat(),
                        "award_scope": "new_awards_only",
                        "amount_basis": "cumulative_award_obligations",
                        "observed_at": obs_ts,
                    }
                )
            usaspending_by_session[day] = {
                "data": {"contracts": contracts},
                "coverage": {"complete": True, "status": "ok"},
            }

            # CFTC COT positioning (weekly cadence with contrarian extremes)
            week_num = idx // 5
            extreme_long = (week_num % 2 == 0)
            cftc_by_session[day] = {
                "gold": {
                    "percentile": 0.08 if extreme_long else 0.52,
                    "direction_signal": "long" if extreme_long else "neutral",
                    "net_position": -120_000 if extreme_long else 25_000,
                    "report_id": f"COT-GOLD-{seed}-W{week_num:03d}",
                    "window_end": prev_day.isoformat(),
                    "available_at": obs_ts,
                },
                "copper": {
                    "percentile": 0.09 if (week_num % 3 == 1) else 0.55,
                    "direction_signal": "long" if (week_num % 3 == 1) else "neutral",
                    "net_position": -45_000 if (week_num % 3 == 1) else 8_000,
                    "report_id": f"COT-COPPER-{seed}-W{week_num:03d}",
                    "window_end": prev_day.isoformat(),
                    "available_at": obs_ts,
                },
                "coverage": {"complete": True, "status": "ok"},
            }

            # Weather / Ag: respects growing season (Apr-Sep) vs off-season (Oct-Mar)
            growing = 4 <= day.month <= 9
            ag_active = (idx % 7 == 3)
            week_end = prev_day - timedelta(days=prev_day.weekday())  # Monday anchor
            prior_week = week_end - timedelta(days=7)
            noaa_payload: dict[str, Any] = (
                {
                    "observation_date": prev_day.isoformat(),
                    "heat_stress_days": 4 if ag_active else 0,
                    "precip_deficit_pct": -18.0 if ag_active else -2.0,
                    "frost_events": 0,
                    "available_at": obs_ts,
                    "coverage": {"complete": True, "status": "ok"},
                }
                if growing
                else {
                    "off_season_skipped": True,
                    "available_at": obs_ts,
                    "coverage": {"complete": True, "status": "off_season_skipped"},
                }
            )
            drought_payload: dict[str, Any] = {
                "report_date": prev_day.isoformat(),
                "composite_score": 1.6 if ag_active else 0.1,
                "states": {"IA": 1.8 if ag_active else 0.1, "IL": 1.4 if ag_active else 0.1},
                "available_at": obs_ts,
                "coverage": {"complete": True, "status": "ok"},
            }
            usda_payload: dict[str, Any] = {
                "crop_progress": {
                    "CORN": [
                        {
                            "week_ending": prior_week.isoformat(),
                            "state": "US",
                            "crop_class": "ALL",
                            "good_pct": 52.0,
                            "excellent_pct": 16.0,
                            "good_excellent_pct": 68.0,
                            "survey_active": True,
                        },
                        {
                            "week_ending": week_end.isoformat(),
                            "state": "US",
                            "crop_class": "ALL",
                            "good_pct": 48.0 if ag_active else 52.0,
                            "excellent_pct": 15.0 if ag_active else 16.0,
                            "good_excellent_pct": 63.0 if ag_active else 68.0,
                            "survey_active": True,
                        },
                    ]
                },
                "available_at": obs_ts,
                "coverage": {"complete": True, "status": "ok"},
            }
            ag_by_session[day] = {
                "noaa": noaa_payload,
                "drought_monitor": drought_payload,
                "usda": usda_payload,
            }

        return cls(
            seed=seed,
            sessions=sessions,
            warmup=warmup,
            all_sessions=all_sessions,
            bars=bars,
            vix_by_session=vix_by_session,
            hy_spread_by_session=hy_spread_by_session,
            regime_by_session=regime_by_session,
            actions_by_session=actions_by_session,
            price_frames=price_frames,
            vix_frame=vix_frame,
            fred_series=fred_series,
            finnhub_by_session=finnhub_by_session,
            usaspending_by_session=usaspending_by_session,
            cftc_by_session=cftc_by_session,
            ag_by_session=ag_by_session,
        )

    def with_future_mutated(
        self, cutoff_session_index: int, *, mutation_seed: int = 99991
    ) -> SyntheticMarket:
        """Return a counterfactual market identical for ``<= cutoff`` and radically mutated after."""
        if not (0 <= cutoff_session_index < len(self.sessions) - 1):
            raise ValueError("cutoff_session_index must leave at least one future session")
        cutoff_day = self.sessions[cutoff_session_index]
        alt = SyntheticMarket.generate(
            seed=mutation_seed,
            session_count=len(self.sessions),
            start_date=self.sessions[0],
            warmup_count=len(self.warmup),
        )

        # Keep every observation <= cutoff_day byte-for-byte identical; radically mutate > cutoff_day
        bars: dict[tuple[str, date], _BarSpec] = {}
        for (tk, day), base_spec in self.bars.items():
            if day <= cutoff_day:
                bars[(tk, day)] = base_spec
            else:
                alt_spec = alt.bars[(tk, day)]
                factor = Decimal("1.85") if (day.toordinal() % 2 == 0) else Decimal("0.55")
                bars[(tk, day)] = _BarSpec(
                    open=_dec_px(float(alt_spec.open * factor)),
                    high=_dec_px(float(alt_spec.high * factor * Decimal("1.10"))),
                    low=_dec_px(float(alt_spec.low * factor * Decimal("0.90"))),
                    close=_dec_px(float(alt_spec.close * factor)),
                    volume=alt_spec.volume * 3,
                    adj_close=_dec_px(float(alt_spec.adj_close * factor)),
                )

        vix_by_session = {
            d: (self.vix_by_session[d] if d <= cutoff_day else round(alt.vix_by_session[d] + 19.0, 2))
            for d in self.all_sessions
        }
        hy_by_session = {
            d: (self.hy_spread_by_session[d] if d <= cutoff_day else round(alt.hy_spread_by_session[d] + 4.0, 2))
            for d in self.all_sessions
        }
        regime_by_session = {
            d: (self.regime_by_session[d] if d <= cutoff_day else "stressed_drawdown")
            for d in self.all_sessions
        }

        actions_by_session: dict[date, tuple[_ActionSpec, ...]] = {}
        for d in self.sessions:
            if d <= cutoff_day:
                if d in self.actions_by_session:
                    actions_by_session[d] = self.actions_by_session[d]
            else:
                extra = _ActionSpec(
                    ticker="AMZN",
                    ex_session=d,
                    action_type="cash_dividend",
                    cash_per_share=Decimal("2.50"),
                    payment_date=d,
                )
                actions_by_session[d] = alt.actions_by_session.get(d, ()) + (extra,)

        index = pd.DatetimeIndex([pd.Timestamp(d) for d in self.all_sessions])
        price_frames = {
            tk: pd.DataFrame(
                {
                    "Open": [float(bars[(tk, d)].open) for d in self.all_sessions],
                    "High": [float(bars[(tk, d)].high) for d in self.all_sessions],
                    "Low": [float(bars[(tk, d)].low) for d in self.all_sessions],
                    "Close": [float(bars[(tk, d)].close) for d in self.all_sessions],
                    "Volume": [bars[(tk, d)].volume for d in self.all_sessions],
                },
                index=index,
            )
            for tk in self.price_frames
        }
        vix_frame = pd.DataFrame({"Close": [vix_by_session[d] for d in self.all_sessions]}, index=index)

        fred_series: dict[str, dict[str, float]] = {}
        cutoff_iso = cutoff_day.isoformat()
        for series_id, mapping in self.fred_series.items():
            alt_map = alt.fred_series[series_id]
            fred_series[series_id] = {
                k: (v if k <= cutoff_iso else round(alt_map.get(k, v) * 1.4, 2))
                for k, v in mapping.items()
            }

        finnhub = {
            d: (self.finnhub_by_session[d] if d <= cutoff_day else alt.finnhub_by_session[d])
            for d in self.sessions
        }
        usa = {
            d: (self.usaspending_by_session[d] if d <= cutoff_day else alt.usaspending_by_session[d])
            for d in self.sessions
        }
        cftc = {
            d: (self.cftc_by_session[d] if d <= cutoff_day else alt.cftc_by_session[d])
            for d in self.sessions
        }
        ag = {
            d: (self.ag_by_session[d] if d <= cutoff_day else alt.ag_by_session[d])
            for d in self.sessions
        }

        return SyntheticMarket(
            seed=self.seed,
            sessions=self.sessions,
            warmup=self.warmup,
            all_sessions=self.all_sessions,
            bars=bars,
            vix_by_session=vix_by_session,
            hy_spread_by_session=hy_by_session,
            regime_by_session=regime_by_session,
            actions_by_session=actions_by_session,
            price_frames=price_frames,
            vix_frame=vix_frame,
            fred_series=fred_series,
            finnhub_by_session=finnhub,
            usaspending_by_session=usa,
            cftc_by_session=cftc,
            ag_by_session=ag,
        )


class VirtualPriceSource:
    """Offline Tier-1 ``PriceSource`` backed by ``SyntheticMarket``."""

    def __init__(
        self,
        market: SyntheticMarket,
        clock: VirtualClock,
        faults: FaultSchedule | None = None,
    ) -> None:
        self.market = market
        self.clock = clock
        self.faults = faults or FaultSchedule()
        self._session_idx_map = {d: i for i, d in enumerate(market.sessions)}

    def _bar_at(self, ticker: str, day: date, fetched_at: datetime) -> MarketBar | None:
        spec = self.market.bars.get((ticker, day))
        if spec is None:
            return None
        return MarketBar(
            ticker=ticker,
            session=day,
            open=spec.open,
            high=spec.high,
            low=spec.low,
            close=spec.close,
            source=SIP_BAR_SOURCE,
            fetched_at=fetched_at,
            adjusted=False,
        )

    def get_daily_bars(
        self,
        tickers: list[str],
        start_session: date,
        end_session_inclusive: date,
        adjusted: bool = False,
    ) -> dict[tuple[str, date], MarketBar]:
        if adjusted:
            raise ValueError("VirtualPriceSource serves raw unadjusted bars only")
        now = self.clock.utc_now()
        out: dict[tuple[str, date], MarketBar] = {}
        for day in self.market.all_sessions:
            if start_session <= day <= end_session_inclusive:
                for raw_t in tickers:
                    tk = str(raw_t).strip().upper()
                    bar = self._bar_at(tk, day, now)
                    if bar is not None:
                        out[(tk, day)] = bar
        return out

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        now = self.clock.utc_now()
        wanted = {str(t).strip().upper() for t in tickers}
        specs = self.market.actions_by_session.get(session, ())
        out: list[CorporateAction] = []
        for spec in specs:
            if spec.ticker not in wanted:
                continue
            aid = stable_id(
                "corp_action",
                spec.ticker,
                spec.ex_session.isoformat(),
                spec.action_type,
                str(spec.ratio or spec.cash_per_share),
            )
            if spec.action_type == "split":
                out.append(
                    CorporateAction(
                        action_id=aid,
                        ticker=spec.ticker,
                        session=spec.ex_session,
                        action_type="split",
                        ratio=spec.ratio,
                        cash_per_share=None,
                        source="virtual_actions",
                        fetched_at=now,
                        verified=True,
                    )
                )
            else:
                out.append(
                    CorporateAction(
                        action_id=aid,
                        ticker=spec.ticker,
                        session=spec.ex_session,
                        action_type="cash_dividend",
                        ratio=None,
                        cash_per_share=spec.cash_per_share,
                        source="virtual_actions",
                        fetched_at=now,
                        verified=True,
                        payment_date=spec.payment_date,
                        payment_observed_at=now if spec.payment_date is not None else None,
                        payment_source="virtual_actions" if spec.payment_date is not None else None,
                        payment_reference=f"div:{aid}" if spec.payment_date is not None else None,
                    )
                )
        return out

    def enrich_dividend_payment_terms(
        self, actions: Iterable[CorporateAction]
    ) -> list[CorporateAction]:
        now = self.clock.utc_now()
        enriched: list[CorporateAction] = []
        for act in actions:
            if act.payment_date is not None:
                enriched.append(act)
                continue
            for spec in self.market.actions_by_session.get(act.session, ()):
                if spec.ticker == act.ticker and spec.action_type == "cash_dividend" and spec.payment_date is not None:
                    enriched.append(
                        CorporateAction(
                            action_id=act.action_id,
                            ticker=act.ticker,
                            session=act.session,
                            action_type=act.action_type,
                            ratio=act.ratio,
                            cash_per_share=act.cash_per_share,
                            source=act.source,
                            fetched_at=act.fetched_at,
                            verified=act.verified,
                            payment_date=spec.payment_date,
                            payment_observed_at=now,
                            payment_source="virtual_actions",
                            payment_reference=f"div:{act.action_id}",
                        )
                    )
                    break
        return enriched

    def get_total_return_closes(
        self,
        symbols: list[str],
        start_session: date,
        end_session_inclusive: date,
    ) -> dict[tuple[str, date], AdjustedClose]:
        now = self.clock.utc_now()
        out: dict[tuple[str, date], AdjustedClose] = {}
        for day in self.market.all_sessions:
            if start_session <= day <= end_session_inclusive:
                for raw_s in symbols:
                    sym = str(raw_s).strip().upper()
                    spec = self.market.bars.get((sym, day))
                    if spec is not None:
                        out[(sym, day)] = AdjustedClose(
                            symbol=sym,
                            session=day,
                            close=spec.adj_close,
                            source="virtual_benchmarks",
                            fetched_at=now,
                        )
        return out

    def resolve_candidate_daily_bars(
        self,
        tickers: list[str],
        session: date,
        processed_at: datetime,
        max_age: timedelta,
    ) -> CandidateBarResolution:
        _ = max_age
        idx = self._session_idx_map.get(session, -1)
        missing_fault = self.faults.missing_candidate_tickers(idx) if idx >= 0 else frozenset()
        bars: dict[tuple[str, date], MarketBar] = {}
        attempts: list[CandidateBarAttempt] = []
        quarantined: set[str] = set()
        local_failures: dict[str, str] = {}
        for raw_t in sorted({str(t).strip().upper() for t in tickers if str(t).strip()}):
            if raw_t in missing_fault or (raw_t, session) not in self.market.bars:
                quarantined.add(raw_t)
                local_failures[raw_t] = "missing_data"
                attempts.append(
                    CandidateBarAttempt(
                        ticker=raw_t,
                        session=session,
                        attempt=1,
                        source=SIP_BAR_SOURCE,
                        fetched_at=processed_at,
                        open=None,
                        high=None,
                        low=None,
                        close=None,
                        validation_error=f"missing {raw_t}/{session.isoformat()}",
                    )
                )
                continue
            bar = self._bar_at(raw_t, session, processed_at)
            assert bar is not None
            bars[(raw_t, session)] = bar
            attempts.append(
                CandidateBarAttempt(
                    ticker=raw_t,
                    session=session,
                    attempt=1,
                    source=bar.source,
                    fetched_at=bar.fetched_at,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    validation_error=None,
                )
            )
        return CandidateBarResolution(
            bars=bars,
            attempts=tuple(attempts),
            recovered_tickers=frozenset(),
            quarantined_tickers=frozenset(quarantined),
            local_failures=local_failures or None,
        )


class _VirtualYFinanceSource(YFinanceSource):
    """In-memory ``YFinanceSource`` subclass for zero-network research history."""

    def __init__(self, market: SyntheticMarket) -> None:
        super().__init__()
        self._market = market

    def is_available(self) -> bool:
        return True

    def fetch_prices(self, tickers: list[str], start_date: str, end_date: str) -> pd.DataFrame:
        cleaned = [str(t).strip().upper() for t in tickers if str(t).strip()]
        if not cleaned:
            return pd.DataFrame()
        start_ts, end_ts = pd.Timestamp(start_date), pd.Timestamp(end_date)
        if len(cleaned) == 1:
            df = self._market.price_frames.get(cleaned[0])
            if df is None:
                return pd.DataFrame()
            return df.loc[(df.index >= start_ts) & (df.index < end_ts)].copy()
        frames: dict[str, pd.DataFrame] = {}
        for tk in cleaned:
            df = self._market.price_frames.get(tk)
            if df is not None:
                sliced = df.loc[(df.index >= start_ts) & (df.index < end_ts)]
                if not sliced.empty:
                    frames[tk] = sliced
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, axis=1).swaplevel(axis=1).sort_index(axis=1)


class _VirtualEnrichmentSource:
    """Offline Tier-2 enrichment source supplying dated sector & market-cap profiles."""

    name = "enrichment"
    requires_api_key = False

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock

    def is_available(self) -> bool:
        return True

    def fetch_profiles(self, tickers: Sequence[str]) -> dict[str, Any]:
        as_of = self._clock.utc_now().date().isoformat()
        profiles: dict[str, dict[str, Any]] = {}
        for raw in tickers:
            tk = str(raw).strip().upper()
            sector, mcap, asset_type = _SECTOR_MAP.get(tk, ("ETF", 2.5e10, "ETF"))
            profiles[tk] = {
                "sector": sector,
                "market_cap": mcap,
                "pre_session_market_cap": mcap,
                "asset_type": asset_type,
                "as_of_date": as_of,
            }
        return {"profiles": profiles, "errors": {}}

    def fetch_short_interest(self, tickers: Sequence[str]) -> dict[str, Any]:
        return {"short_interest": {str(t).upper(): {"short_pct_float": 0.03} for t in tickers}, "errors": {}}

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("method") == "factors_fama_french":
            return {"factors": {"mkt_rf": 0.0005, "smb": 0.0001, "hml": -0.0001}}
        return {}


class _VirtualStubSource:
    """Minimal registry entry marking a Tier-2 source available."""

    requires_api_key = False

    def __init__(self, name: str) -> None:
        self.name = name

    def is_available(self) -> bool:
        return True

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        _ = params
        return {}


class VirtualDataAcquisition(DataAcquisitionService):
    """Zero-network ``DataAcquisitionService`` backed by ``SyntheticMarket`` + ``FaultSchedule``."""

    def __init__(
        self,
        config: GenerationConfig,
        market: SyntheticMarket,
        clock: VirtualClock,
        faults: FaultSchedule | None = None,
        *,
        use_llm: bool = False,
    ) -> None:
        registry = DataSourceRegistry()
        registry.register(_VirtualYFinanceSource(market))
        registry.register(_VirtualEnrichmentSource(clock))
        for name in ("finnhub", "fred", "usaspending", "noaa", "usda", "drought_monitor", "cftc"):
            registry.register(_VirtualStubSource(name))
        super().__init__(config, registry=registry)
        self.market = market
        self.clock = clock
        self.faults = faults or FaultSchedule()
        self.use_llm = use_llm
        self._session_idx_map = {d: i for i, d in enumerate(market.sessions)}
        self.injected_faults: list[dict[str, Any]] = []

    def _session_idx(self, end_date: str) -> int:
        return self._session_idx_map.get(date.fromisoformat(end_date), -1)

    def fetch_yfinance_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        start_ts, end_ts = pd.Timestamp(start_date), pd.Timestamp(end_date)
        prices: dict[str, pd.DataFrame] = {}
        for tk in YAHOO_RESEARCH_CORE_TICKERS:
            df = self.market.price_frames.get(tk)
            if df is not None:
                prices[tk] = df.loc[(df.index >= start_ts) & (df.index < end_ts)]
        vix = self.market.vix_frame.loc[(self.market.vix_frame.index >= start_ts) & (self.market.vix_frame.index < end_ts)]
        return {
            "prices": prices,
            "vix": vix,
            "prices_failed_tickers": [],
            "coverage": {"complete": True, "status": "ok"},
        }

    def fetch_finnhub_data(self, end_date: str) -> dict[str, Any]:
        day = date.fromisoformat(end_date)
        idx = self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "finnhub"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "finnhub"})
            raise SourceFetchError("simulated finnhub outage", reason_code="provider_error")
        if idx >= 0 and self.faults.has_rate_limit(idx, "finnhub"):
            self.injected_faults.append({"session": end_date, "kind": "partial_rate_limit", "target": "finnhub"})
            raise SourceFetchError("simulated finnhub HTTP 429 burst", reason_code="rate_limited", status_code=429)

        base = self.market.finnhub_by_session.get(day, {})
        transcripts = list(base.get("transcripts", ())) if self.use_llm else []
        disruption_news = list(base.get("disruption_news", ())) if self.use_llm else []
        earnings_cal = list(base.get("earnings_calendar", ()))

        # Late post-close acquisition fault: observed_at strictly AFTER session_close(day)
        if idx >= 0 and self.faults.has_kind(idx, "late_post_close"):
            late_ts = (session_close(day).astimezone(UTC) + timedelta(minutes=15)).isoformat()
            self.injected_faults.append({"session": end_date, "kind": "late_post_close", "target": "earnings_call"})
            earnings_cal.append(
                {
                    "symbol": "MSFT",
                    "year": day.year * 10 + 900 + idx,
                    "quarter": ((day.month - 1) // 3) + 1,
                    "date": day.isoformat(),
                    "hour": "amc",
                    "epsActual": 3.80,
                    "epsEstimate": 3.10,
                    "revenueActual": 55_000_000_000,
                    "observed_at": late_ts,
                }
            )

        # Missing candidate bar fault: inject candidate-only ticker QRTN (never held)
        if idx >= 0 and QUARANTINE_TICKER in self.faults.missing_candidate_tickers(idx):
            obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
            self.injected_faults.append(
                {"session": end_date, "kind": "missing_candidate_bar", "target": QUARANTINE_TICKER}
            )
            earnings_cal.append(
                {
                    "symbol": QUARANTINE_TICKER,
                    "year": day.year * 10 + 800 + idx,
                    "quarter": ((day.month - 1) // 3) + 1,
                    "date": day.isoformat(),
                    "hour": "bmo",
                    "epsActual": 1.60,
                    "epsEstimate": 1.20,
                    "revenueActual": 5_000_000_000,
                    "observed_at": obs_ts,
                }
            )

        return {
            "transcripts": transcripts,
            "earnings_calendar": earnings_cal,
            "disruption_news": disruption_news,
            "supply_chains": dict(base.get("supply_chains", {})),
            "coverage": {"complete": True, "status": "ok"},
        }

    def fetch_fred_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        _ = start_date
        out: dict[str, Any] = {}
        for series_id, mapping in self.market.fred_series.items():
            # Strictly causal slicing <= end_date (still leaves full series in market for counterfactual tests)
            out[series_id] = {k: v for k, v in mapping.items() if k <= end_date}
        out["coverage"] = {"complete": True, "status": "ok"}
        return out

    def fetch_usaspending_data(self, end_date: str) -> dict[str, Any]:
        day = date.fromisoformat(end_date)
        idx = self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "usaspending"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "usaspending"})
            raise SourceFetchError("simulated usaspending outage", reason_code="provider_error")
        if idx >= 0 and self.faults.has_rate_limit(idx, "usaspending"):
            self.injected_faults.append(
                {"session": end_date, "kind": "partial_rate_limit", "target": "usaspending"}
            )
            raise SourceFetchError("simulated usaspending HTTP 429 burst", reason_code="rate_limited", status_code=429)
        return self.market.usaspending_by_session.get(
            day, {"data": {"contracts": []}, "coverage": {"complete": True, "status": "ok"}}
        )

    def fetch_cftc_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day = date.fromisoformat(end_date)
        idx = self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "cftc"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "cftc"})
            raise SourceFetchError("simulated cftc single-source outage", reason_code="provider_error")
        return self.market.cftc_by_session.get(day, {"coverage": {"complete": True, "status": "ok"}})

    def fetch_noaa_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day = date.fromisoformat(end_date)
        payload = self.market.ag_by_session.get(day, {}).get("noaa", {"off_season_skipped": True})
        if not self.use_llm:
            # Keep weather_ag quiet under --no-llm so non-LLM soak stays cleanly un-degraded
            return {**payload, "heat_stress_days": 0, "precip_deficit_pct": 0.0, "frost_events": 0}
        return payload

    def fetch_drought_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day = date.fromisoformat(end_date)
        payload = self.market.ag_by_session.get(day, {}).get("drought_monitor", {})
        if not self.use_llm:
            return {**payload, "composite_score": 0.0}
        return payload

    def fetch_usda_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day = date.fromisoformat(end_date)
        payload = self.market.ag_by_session.get(day, {}).get("usda", {})
        if not self.use_llm:
            # Flat crop condition under --no-llm so weather_ag requires no LLM calls
            flat_weeks = [
                {**row, "good_pct": 52.0, "excellent_pct": 16.0, "good_excellent_pct": 68.0}
                for row in payload.get("crop_progress", {}).get("CORN", ())
            ]
            return {**payload, "crop_progress": {"CORN": flat_weeks}}
        return payload


class VirtualGeminiTransport:
    """Deterministic Gemini 4 HTTP mock exercising thought parts, structured JSON, and 503 retry."""

    def __init__(self, *, seed: int = 2026) -> None:
        self.seed = seed
        self.calls: int = 0
        self.retries_injected: int = 0
        self.fenced_responses: int = 0
        self._inject_retry_next: bool = False
        self._inject_fenced_next: bool = False

    def arm_retry_and_fenced_fault(self) -> None:
        self._inject_retry_next = True
        self._inject_fenced_next = True

    def _build_body(self, system: str, prompt: str) -> str:
        # 1. PortfolioCommittee horizon synthesis
        if "portfolio manager synthesizing trading signals" in system.lower():
            recs: list[dict[str, Any]] = []
            seen: dict[tuple[str, str], dict[str, Any]] = {}
            for line in prompt.splitlines():
                m = re.match(r"^\s+([A-Z0-9._-]+)\s+(long|short)\s+(\{.*\})\s*$", line)
                if not m:
                    continue
                ticker, direction, raw_json = m.group(1), m.group(2), m.group(3)
                try:
                    sig = json.loads(raw_json)
                except ValueError:
                    continue
                strat = str(sig.get("strategy") or "").strip()
                if not strat:
                    continue
                key = (ticker, direction)
                entry = seen.get(key)
                if entry is None:
                    entry = {
                        "ticker": ticker,
                        "direction": direction,
                        "confidence": 0.78,
                        "rationale": f"Grounded catalyst on {ticker}",
                        "contributing_strategies": [strat],
                        "regime_alignment": "aligned",
                    }
                    seen[key] = entry
                    recs.append(entry)
                elif strat not in entry["contributing_strategies"]:
                    entry["contributing_strategies"].append(strat)
                    entry["confidence"] = 0.88
            return json.dumps(recs[:4], sort_keys=True)

        # 2. LLMAnalyzer calls (earnings_call, supply_chain, ag_weather, commodity_macro)
        digest = int(hashlib.sha256(f"{self.seed}:{prompt[:200]}".encode()).hexdigest()[:8], 16)
        conviction = round(0.68 + (digest % 22) / 100.0, 2)
        if "agricultural supply disruption" in system.lower():
            return json.dumps(
                {
                    "direction": "long",
                    "score": conviction,
                    "reasoning": "Drought and crop deterioration support ag supply tightness.",
                },
                sort_keys=True,
            )
        if "supply chain disruption" in system.lower():
            return json.dumps(
                {
                    "direction": "short",
                    "conviction": conviction,
                    "primary_impact": "Component backlog pressures near-term margins.",
                    "secondary_impacts": [],
                    "duration_estimate": "4-6 weeks",
                    "rationale": "Verified supplier bottleneck.",
                },
                sort_keys=True,
            )
        return json.dumps(
            {
                "direction": "long",
                "conviction": conviction,
                "tone_assessment": "Constructive earnings guidance.",
                "guidance_changes": ["Raised annual margin outlook"],
                "red_flags": [],
                "rationale": "Positive earnings surprise with healthy liquidity.",
                "evidence_claim": "Company reported positive EPS beat above consensus.",
            },
            sort_keys=True,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self._inject_retry_next:
            self._inject_retry_next = False
            self.retries_injected += 1
            return httpx.Response(503, json={"error": {"message": "simulated transient 503"}})

        payload = json.loads(request.content.decode("utf-8"))
        # Verify Gemini 4 wire contract: thinkingConfig.thinkingLevel & maxOutputTokens >= 65535
        gen_cfg = payload.get("generationConfig") or {}
        if int(gen_cfg.get("maxOutputTokens") or 0) < 65535:
            return httpx.Response(400, json={"error": {"message": "maxOutputTokens below 65535"}})
        if not (gen_cfg.get("thinkingConfig") or {}).get("thinkingLevel"):
            return httpx.Response(400, json={"error": {"message": "missing thinkingLevel"}})

        sys_parts = (payload.get("systemInstruction") or {}).get("parts") or []
        system_text = "".join(str(p.get("text", "")) for p in sys_parts if isinstance(p, dict))
        contents = payload.get("contents") or []
        prompt_text = ""
        if contents and isinstance(contents[0], dict):
            prompt_text = "".join(
                str(p.get("text", ""))
                for p in (contents[0].get("parts") or [])
                if isinstance(p, dict)
            )

        body_text = self._build_body(system_text, prompt_text)
        if self._inject_fenced_next:
            self._inject_fenced_next = False
            self.fenced_responses += 1
            body_text = f"```json\n{body_text}\n```"

        model_name = request.url.path.rsplit("/models/", 1)[-1].split(":", 1)[0]
        response_json = {
            "modelVersion": f"{model_name}-virtual-2026",
            "responseId": f"virt-{self.seed}-{self.calls}",
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"thought": True, "text": "Evaluating structured economic evidence."},
                            {"text": body_text},
                        ],
                    },
                }
            ],
        }
        return httpx.Response(200, json=response_json)

    @contextmanager
    def patch(self):
        client = httpx.Client(transport=httpx.MockTransport(self.handle_request))
        try:
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"GEMINI_API_KEY": "virtual-gemini-test-key"}))
                stack.enter_context(
                    patch("tradingagents.strategies.llm_utils.get_http_client", return_value=client)
                )
                stack.enter_context(
                    patch("tradingagents.strategies.llm_utils.model_backoff", lambda *_a, **_kw: None)
                )
                yield self
        finally:
            client.close()


@dataclass(frozen=True)
class SoakConfig:
    """Configuration for one deterministic long-haul soak run."""

    seed: int = 2026
    sessions: int = 252
    layout: str = "matrix"  # "matrix" | "isolated"
    use_llm: bool = False
    start_date: date = DEFAULT_START_DATE
    faults: FaultSchedule | None = None
    verify_every_session: bool = True
    check_quick_check_every_session: bool = False
    write_operational_reports: bool = False
    record_manifest_history: bool = True


@dataclass(frozen=True)
class SoakReport:
    """Compact deterministic telemetry summary emitted by a long-haul soak run."""

    seed: int
    layout: str
    use_llm: bool
    sessions_run: int
    cohorts_count: int
    elapsed_s: float
    p50_session_ms: float
    p95_session_ms: float
    max_session_ms: float
    first50_p50_ms: float
    last50_p50_ms: float
    scaling_ratio: float
    sqlite_bytes: int
    wal_bytes: int
    total_signals: int
    total_fills: int
    stop_fills: int
    open_chase_rejections: int
    dividends_accrued: int
    dividends_paid: int
    splits_applied: int
    outcomes_scored: int
    late_signals_seen: int
    faults_injected: int
    replay_db_unchanged: bool
    p0_rollback_verified: bool
    quick_check: str
    violations: tuple[dict[str, str], ...] = field(default_factory=tuple)
    db_path: str = ""
    gen_id: str = "gen_001"
    llm_calls: int = 0
    llm_retries: int = 0

    @property
    def ok(self) -> bool:
        return not self.violations and self.quick_check == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, **asdict(self)}


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def build_soak_generation_config(layout: str) -> GenerationConfig:
    """Build a typed ``GenerationConfig`` matching production defaults for ``layout``."""
    raw = DEFAULT_GENERATION_CONFIG.to_dict()
    raw["cohort_layout"] = layout
    if layout == "isolated":
        raw["isolated_horizon"] = "3m"
    # Keep candidate analysis worker pool modest for deterministic offline runs
    raw["candidate_analysis_workers"] = 4
    return GenerationConfig.from_dict(raw)


def run_soak(
    work_dir: Path,
    cfg: SoakConfig,
    *,
    market: SyntheticMarket | None = None,
) -> SoakReport:
    """Execute a full offline multi-session EventEdge soak and return ``SoakReport``."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    gen_config = build_soak_generation_config(cfg.layout)
    syn_market = market or SyntheticMarket.generate(
        seed=cfg.seed,
        session_count=cfg.sessions,
        start_date=cfg.start_date,
    )
    schedule = (
        cfg.faults
        if cfg.faults is not None
        else default_fault_schedule(cfg.sessions, include_llm_retry=cfg.use_llm)
    )
    clock = VirtualClock()
    clock.advance_to_session(syn_market.sessions[0])

    # Bootstrap real GenerationManager + frozen config so CLI status/report/run_history work identically
    cfg_path = work_dir / "soak-config.json"
    cfg_path.write_text(gen_config.canonical_json() + "\n", encoding="utf-8")
    mgr = GenerationManager(work_dir)
    with clock.patch():
        gen_info = mgr.start_generation(
            f"long-haul soak layout={cfg.layout} seed={cfg.seed}",
            config_file=cfg_path,
            git_commit="a" * 40,
            git_branch="soak",
        )
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME

    cohort_configs: list[CohortConfig] = build_cohorts_for_config(
        gen_config, state_dir=state_dir, use_llm=cfg.use_llm
    )
    price_source = VirtualPriceSource(syn_market, clock, schedule)
    data_acq = VirtualDataAcquisition(
        gen_config, syn_market, clock, schedule, use_llm=cfg.use_llm
    )
    gemini = VirtualGeminiTransport(seed=cfg.seed)
    oracle = SessionOracle(
        slippage_bps=gen_config.paper_ledger.slippage_bps,
        reentry_cooldown_days=gen_config.risk_discipline.reentry_cooldown_days,
        check_quick_check=cfg.check_quick_check_every_session,
    )

    session_durations_ms: list[float] = []
    violations: list[InvariantViolation] = []
    replay_db_unchanged = True
    p0_rollback_verified = True
    expected_cohort_names = tuple(c.name for c in cohort_configs)
    t_total0 = time.monotonic()

    with ExitStack() as stack:
        stack.enter_context(clock.patch())
        if cfg.use_llm:
            stack.enter_context(gemini.patch())

        runner = DailyRunner(
            cohort_configs,
            gen_config,
            generation_id=gen_info.gen_id,
            generation_commit=gen_info.git_commit,
            state_dir=state_dir,
            price_source=price_source,
            data_acquisition=data_acq,
        )
        stack.enter_context(runner)

        for idx, day in enumerate(syn_market.sessions):
            day_str = day.isoformat()
            clock.advance_to_session(day)

            # Arm Gemini transient 503 + markdown-fenced JSON fault when scheduled
            if cfg.use_llm and schedule.has_kind(idx, "llm_malformed_retry"):
                gemini.arm_retry_and_fenced_fault()
                data_acq.injected_faults.append(
                    {"session": day_str, "kind": "llm_malformed_retry", "target": "gemini"}
                )

            # Mid-P0 crash fault: trigger RuntimeError inside atomic cross-cohort P0 transaction,
            # assert zero partial state committed, then retry cleanly.
            if schedule.has_kind(idx, "mid_p0_crash"):
                target_book = runner.cohorts[-1]
                crash_phase = schedule.active_at(idx, kind="mid_p0_crash")[0].target or "execute_entries"
                crash_fired = {"fired": False}

                def _crash_hook(phase: str) -> None:
                    if phase == crash_phase and not crash_fired["fired"]:
                        crash_fired["fired"] = True
                        raise RuntimeError("simulated_mid_p0_crash")

                pre_fills = int(
                    runner.generation_db.shared_connection.execute(
                        "SELECT COUNT(*) FROM fills"
                    ).fetchone()[0]
                )
                pre_snaps = int(
                    runner.generation_db.shared_connection.execute(
                        "SELECT COUNT(*) FROM account_snapshots WHERE session = ?",
                        (day_str,),
                    ).fetchone()[0]
                )
                pre_runs = int(
                    runner.generation_db.shared_connection.execute(
                        "SELECT COUNT(*) FROM session_runs WHERE session = ?",
                        (day_str,),
                    ).fetchone()[0]
                )
                orig_hook = target_book.executor._after_phase_mutation
                target_book.executor._after_phase_mutation = _crash_hook
                try:
                    crashed = False
                    try:
                        runner.run_daily(day_str)
                    except RuntimeError as exc:
                        if "simulated_mid_p0_crash" not in str(exc):
                            raise
                        crashed = True
                    data_acq.injected_faults.append(
                        {"session": day_str, "kind": "mid_p0_crash", "target": crash_phase}
                    )
                    post_fills = int(
                        runner.generation_db.shared_connection.execute(
                            "SELECT COUNT(*) FROM fills"
                        ).fetchone()[0]
                    )
                    post_snaps = int(
                        runner.generation_db.shared_connection.execute(
                            "SELECT COUNT(*) FROM account_snapshots WHERE session = ?",
                            (day_str,),
                        ).fetchone()[0]
                    )
                    post_runs = int(
                        runner.generation_db.shared_connection.execute(
                            "SELECT COUNT(*) FROM session_runs WHERE session = ?",
                            (day_str,),
                        ).fetchone()[0]
                    )
                    if not crashed or post_fills != pre_fills or post_snaps != pre_snaps or post_runs != pre_runs:
                        p0_rollback_verified = False
                        violations.append(
                            InvariantViolation(
                                day_str,
                                "*",
                                "mid_p0_rollback_atomicity",
                                f"crashed={crashed} fills {pre_fills}->{post_fills} snaps {pre_snaps}->{post_snaps} runs {pre_runs}->{post_runs}",
                            )
                        )
                finally:
                    target_book.executor._after_phase_mutation = orig_hook

            t0 = time.perf_counter()
            results = runner.run_daily(day_str)
            session_durations_ms.append((time.perf_counter() - t0) * 1000.0)

            # Verify no cohort suffered a fatal execution error
            for cname in expected_cohort_names:
                cres = results.get(cname) or {}
                if cres.get("error"):
                    violations.append(
                        InvariantViolation(
                            day_str,
                            cname,
                            "cohort_execution_error",
                            f"invalid_reason={cres.get('invalid_reason')!r}",
                        )
                    )

            # Record bounded run_history (tests >100 session rollover cleanly!)
            if cfg.record_manifest_history:
                any_degraded = any(bool((results.get(c) or {}).get("degraded")) for c in expected_cohort_names)
                mgr.record_run_history(
                    gen_info.gen_id,
                    {
                        "date": day_str,
                        "outcome": "degraded" if any_degraded else "clean",
                        "success": True,
                        "execution_valid": True,
                    },
                )

            # Optional operational report write on final session (or every session if configured)
            if cfg.write_operational_reports or idx == len(syn_market.sessions) - 1:
                rep = build_operational_report(
                    work_dir, gen_info.gen_id, day_str, state_dir=state_dir
                )
                write_operational_report(rep, work_dir / "docs" / "reports")

            # Every-session invariant oracle
            if cfg.verify_every_session:
                violations.extend(
                    oracle.verify_session(
                        runner.generation_db.shared_connection,
                        day,
                        expected_cohorts=expected_cohort_names,
                        require_staging=True,
                    )
                )

            # Idempotent replay fault: re-run already-completed session & verify byte-identical DB + -wal
            if schedule.has_kind(idx, "idempotent_replay"):
                before_hashes = sqlite_file_hashes(db_path)
                replay_res = runner.run_daily(day_str)
                after_hashes = sqlite_file_hashes(db_path)
                data_acq.injected_faults.append(
                    {"session": day_str, "kind": "idempotent_replay", "target": "all"}
                )
                all_replayed = all(
                    bool((replay_res.get(c) or {}).get("replayed")) for c in expected_cohort_names
                )
                if before_hashes != after_hashes or not all_replayed:
                    replay_db_unchanged = False
                    violations.append(
                        InvariantViolation(
                            day_str,
                            "*",
                            "idempotent_replay_immutability",
                            f"all_replayed={all_replayed} before={before_hashes} after={after_hashes}",
                        )
                    )

    elapsed_s = time.monotonic() - t_total0

    # Final read-only telemetry & PRAGMA quick_check
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        quick_check = str(conn.execute("PRAGMA quick_check").fetchone()[0])
        if quick_check != "ok":
            violations.append(
                InvariantViolation(
                    syn_market.sessions[-1].isoformat(),
                    "*",
                    "sqlite_quick_check",
                    f"final quick_check={quick_check!r}",
                )
            )
        total_signals = int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
        total_fills = int(conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0])
        stop_fills = int(
            conn.execute(
                """SELECT COUNT(*) FROM fills f
                   JOIN order_intents i ON i.intent_id = f.intent_id
                   WHERE i.price_rule = 'resting_stop'"""
            ).fetchone()[0]
        )
        open_chase_rejections = int(
            conn.execute(
                """SELECT COUNT(*) FROM order_intents
                   WHERE status = 'rejected' AND terminal_reason LIKE 'max_open_chase_pct%'"""
            ).fetchone()[0]
        )
        dividends_accrued = int(
            conn.execute("SELECT COUNT(*) FROM dividend_receivables").fetchone()[0]
        )
        dividends_paid = int(
            conn.execute(
                "SELECT COUNT(*) FROM dividend_receivables WHERE settled_session IS NOT NULL"
            ).fetchone()[0]
        )
        splits_applied = int(
            conn.execute(
                """SELECT COUNT(*) FROM lot_action_applications a
                   JOIN corporate_actions c ON c.action_id = a.action_id
                   WHERE c.action_type = 'split'"""
            ).fetchone()[0]
        )
        outcomes_scored = int(conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0])
        late_signals_seen = int(
            conn.execute(
                """SELECT COUNT(*) FROM signal_candidate_contexts
                   WHERE payload_json LIKE '%"status":"cutoff-late"%'"""
            ).fetchone()[0]
        )
    finally:
        conn.close()

    sqlite_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_path = Path(f"{db_path}-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0

    window = min(50, max(1, len(session_durations_ms) // 2))
    first50_p50 = statistics.median(session_durations_ms[:window]) if session_durations_ms else 0.0
    last50_p50 = statistics.median(session_durations_ms[-window:]) if session_durations_ms else 0.0
    scaling_ratio = (last50_p50 / first50_p50) if first50_p50 > 0 else 1.0

    return SoakReport(
        seed=cfg.seed,
        layout=cfg.layout,
        use_llm=cfg.use_llm,
        sessions_run=len(syn_market.sessions),
        cohorts_count=len(expected_cohort_names),
        elapsed_s=round(elapsed_s, 3),
        p50_session_ms=round(_percentile(session_durations_ms, 0.50), 2),
        p95_session_ms=round(_percentile(session_durations_ms, 0.95), 2),
        max_session_ms=round(max(session_durations_ms) if session_durations_ms else 0.0, 2),
        first50_p50_ms=round(first50_p50, 2),
        last50_p50_ms=round(last50_p50, 2),
        scaling_ratio=round(scaling_ratio, 3),
        sqlite_bytes=sqlite_bytes,
        wal_bytes=wal_bytes,
        total_signals=total_signals,
        total_fills=total_fills,
        stop_fills=stop_fills,
        open_chase_rejections=open_chase_rejections,
        dividends_accrued=dividends_accrued,
        dividends_paid=dividends_paid,
        splits_applied=splits_applied,
        outcomes_scored=outcomes_scored,
        late_signals_seen=late_signals_seen,
        faults_injected=len(data_acq.injected_faults),
        replay_db_unchanged=replay_db_unchanged,
        p0_rollback_verified=p0_rollback_verified,
        quick_check=quick_check,
        violations=tuple(v.to_dict() for v in violations),
        db_path=str(db_path),
        gen_id=gen_info.gen_id,
        llm_calls=gemini.calls,
        llm_retries=gemini.retries_injected,
    )
