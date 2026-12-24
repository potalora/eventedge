"""Deterministic Virtual Exchange, Clock, Gemini 4 HTTP stub, and soak runner.

Injects ONLY at external market-data, Tier-2 source, clock, and Gemini HTTP
boundaries while exercising real ``DailyRunner``, ``SessionExecutor``,
``PortfolioLedger``, ``GenerationDB``, ``GenerationManager``, ``LLMAnalyzer``,
``PortfolioCommittee``, ``operational_report``, and CLI commands.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import statistics
import time
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, GenerationConfig, build_cohorts_for_config
from tradingagents.strategies.data_sources.award_identity import resolve_award_issuer
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.ibkr_borrow_source import (
    BorrowSnapshot,
    IBKRBorrowSource,
    parse_ibkr_shortstock_usa,
)
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.request_policy import fetch_strict_json
from tradingagents.strategies.data_sources.usaspending_source import (
    DEFAULT_MAX_DETAIL_LOOKUPS,
    USASpendingSource,
)
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.execution import CorporateAction, MarketBar, stable_id
from tradingagents.strategies.execution.alpaca_daily_bar import (
    CloseHistoryResult,
    SOURCE as SIP_BAR_SOURCE,
)
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    CandidateBarAttempt,
    CandidateBarResolution,
    LiquidityCheckResult,
    LiquidityMetrics,
)
from tradingagents.strategies.modules.commodity_macro import COMMODITY_ETFS
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    STRATEGY_REQUIRED_SOURCES,
    YAHOO_RESEARCH_CORE_TICKERS,
)
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    history_entry_from_report,
    write_operational_report,
)
from tradingagents.strategies.trading_calendar import (
    is_session,
    next_session,
    previous_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME

from .faults import FaultSchedule, default_fault_schedule
from .oracle import InvariantViolation, SessionOracle, normalized_db_state_hash, sqlite_file_hashes


UTC = timezone.utc

# Spans Mar 2026 -> Mar 2027 across 252 sessions: growing-season boundaries (Apr/Oct),
# DST flips (Mar/Nov/Mar), 13:00 ET half-days, US holidays, and 2026->2027 rollover.
DEFAULT_START_DATE = date(2026, 3, 2)
BENCHMARK_SYMBOLS: tuple[str, ...] = ("SPY", "IWM", "BIL", "VTI", "VT")
EQUITY_UNIVERSE: tuple[str, ...] = ("AAPL", "MSFT", "AMZN", "NVDA", "CAT", "DE", "LMT", "BA", "ACN", "BAH", "OMC")
QUARANTINE_TICKER = "QRTN"
REVERSE_SPLIT_TICKER = "RVSP"
HIGH_VOL_TICKER = "HVOL"

_MATRIX_COHORT_RE = re.compile(r"^horizon_[^_]+_size_([^_]+)$")


def _parse_matrix_size_tier(cohort_id: str) -> str | None:
    match = _MATRIX_COHORT_RE.match(cohort_id)
    return match.group(1) if match else None


def _size_tier_sort_key(tier: str) -> tuple[int, str]:
    if tier.endswith("k") and tier[:-1].isdigit():
        return (int(tier[:-1]), tier)
    return (10**9, tier)

# Verified native UEI issuers from bundled config/govt_contracts_uei_crosswalk.json
_VERIFIED_AWARD_ISSUERS: tuple[tuple[str, str, str], ...] = (
    ("ACN", "C47BNA8GM833", "ACCENTURE FEDERAL SERVICES LLC"),
    ("OMC", "CZJKHV86FSB2", "KETCHUM INC"),
    ("LMT", "H7PNSVNN5827", "LOCKHEED MARTIN CORPORATION"),
    ("BA", "NU2UC8MX6NK1", "THE BOEING COMPANY"),
)

# Reviewed private / non-listed UEIs from bundled config/govt_contracts_uei_crosswalk.json
_VERIFIED_NO_LISTED_AWARD_ISSUERS: tuple[tuple[str, str], ...] = (
    ("J7M9HPTGJ1S9", "TRIWEST HEALTHCARE ALLIANCE CORP"),
    ("DT8KJHZXVJH5", "CARAHSOFT TECHNOLOGY CORP"),
    ("H1KPDZLCMNR8", "HENSEL PHELPS CONSTRUCTION CO"),
)

# Synthetic unreviewed contractor UEI (valid 12-char format, absent from static crosswalk)
_UNRESOLVED_AWARD_ISSUER: tuple[str, str] = (
    "ZZ99UNREV001",
    "UNREVIEWED FEDERAL LOGISTICS LLC",
)

# Compact ticker metadata: (base_price, sector, market_cap, asset_type)
_TICKER_META: dict[str, tuple[float, str, float, str]] = {
    "SPY": (540.0, "ETF", 5.0e11, "ETF"), "IWM": (215.0, "ETF", 7.0e10, "ETF"), "BIL": (91.5, "ETF", 3.5e10, "ETF"),
    "VTI": (270.0, "ETF", 4.0e11, "ETF"), "VT": (115.0, "ETF", 4.0e10, "ETF"),
    "SHY": (82.0, "ETF", 2.5e10, "ETF"), "TLT": (92.0, "ETF", 5.0e10, "ETF"),
    "AAPL": (195.0, "Technology", 3.1e12, "EQUITY"), "MSFT": (410.0, "Technology", 2.9e12, "EQUITY"),
    "AMZN": (185.0, "Consumer Cyclical", 2.0e12, "EQUITY"), "NVDA": (125.0, "Technology", 2.8e12, "EQUITY"),
    "CAT": (340.0, "Industrials", 1.8e11, "EQUITY"), "DE": (390.0, "Industrials", 1.2e11, "EQUITY"),
    "LMT": (465.0, "Industrials", 1.1e11, "EQUITY"), "BA": (180.0, "Industrials", 1.3e11, "EQUITY"),
    "ACN": (330.0, "Technology", 2.0e11, "EQUITY"), "BAH": (150.0, "Industrials", 1.8e10, "EQUITY"),
    "OMC": (95.0, "Communication Services", 1.9e10, "EQUITY"),
    "DBA": (25.0, "ETF", 1.0e9, "ETF"), "WEAT": (6.2, "ETF", 2.0e8, "ETF"),
    "CORN": (20.5, "ETF", 2.0e8, "ETF"), "MOO": (72.0, "ETF", 1.0e9, "ETF"),
    "SOYB": (24.0, "ETF", 1.0e8, "ETF"),
    "ADM": (58.0, "Consumer Defensive", 2.8e10, "EQUITY"), "BG": (96.0, "Consumer Defensive", 1.4e10, "EQUITY"),
    "CTVA": (55.0, "Basic Materials", 3.8e10, "EQUITY"), "FMC": (58.0, "Basic Materials", 7.5e9, "EQUITY"),
    "PEP": (168.0, "Consumer Defensive", 2.2e11, "EQUITY"), "KO": (64.0, "Consumer Defensive", 2.6e11, "EQUITY"),
    "GIS": (68.0, "Consumer Defensive", 3.9e10, "EQUITY"), "MDLZ": (70.0, "Consumer Defensive", 9.0e10, "EQUITY"),
    "MOS": (30.0, "Basic Materials", 1.0e10, "EQUITY"), "NTR": (54.0, "Basic Materials", 2.7e10, "EQUITY"),
    "GLD": (225.0, "ETF", 6.5e10, "ETF"), "SLV": (28.0, "ETF", 1.5e10, "ETF"),
    "PDBC": (14.0, "ETF", 5.0e9, "ETF"), "COPX": (42.0, "ETF", 2.5e9, "ETF"),
    "XLE": (90.0, "ETF", 3.5e10, "ETF"), "USO": (75.0, "ETF", 2.0e9, "ETF"),
    "UNG": (16.0, "ETF", 1.0e9, "ETF"),
    "QRTN": (48.0, "Industrials", 5.0e9, "EQUITY"), "RVSP": (24.0, "Industrials", 8.0e9, "EQUITY"),
    "HVOL": (14.0, "Technology", 1.5e9, "EQUITY"),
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


def _build_usaspending_payload(
    day: date,
    contracts: list[dict[str, Any]],
    *,
    detail_lookups_performed: int = 0,
) -> dict[str, Any]:
    """Build a live-shaped USASpending payload using real ``USASpendingSource._identity_coverage``."""
    detail_state = {
        "lookups_used": detail_lookups_performed,
        "deduplicated": 0,
        "skipped": 0,
        "max_lookups": DEFAULT_MAX_DETAIL_LOOKUPS,
    }
    coverage: dict[str, Any] = {
        "mode": "exhaustive_window",
        "complete": True,
        "returned": len(contracts),
        "date_from": (day - timedelta(days=30)).isoformat(),
        "date_to": day.isoformat(),
        "pages": 1,
        "date_type": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "issuer_attribution": USASpendingSource._identity_coverage(
            contracts, detail_state=detail_state
        ),
    }
    return {
        "data": {"contracts": contracts, "coverage": coverage},
        "coverage": coverage,
    }


def _build_price_frames(
    bars: Mapping[tuple[str, date], _BarSpec],
    all_sessions: tuple[date, ...],
    tickers: Iterable[str],
) -> dict[str, pd.DataFrame]:
    index = pd.DatetimeIndex([pd.Timestamp(d) for d in all_sessions])
    return {
        tk: pd.DataFrame(
            {
                "Open": [float(bars[(tk, d)].open) for d in all_sessions],
                "High": [float(bars[(tk, d)].high) for d in all_sessions],
                "Low": [float(bars[(tk, d)].low) for d in all_sessions],
                "Close": [float(bars[(tk, d)].close) for d in all_sessions],
                "Volume": [bars[(tk, d)].volume for d in all_sessions],
            },
            index=index,
        )
        for tk in tickers
    }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo, hi = int(idx), min(len(ordered) - 1, int(idx) + 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


class VirtualClock:
    """Deterministic UTC clock advanced session-by-session past XNYS close."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 3, 2, 21, 30, tzinfo=UTC)

    def set(self, instant: datetime) -> None:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("VirtualClock requires timezone-aware datetime")
        self._now = instant.astimezone(UTC)

    def advance_to_session(self, session: date, *, minutes_after_close: int = 30) -> datetime:
        self._now = session_close(session).astimezone(UTC) + timedelta(minutes=minutes_after_close)
        return self._now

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
            ("tradingagents.strategies.trading_calendar.datetime", _FrozenDateTime),
            ("tradingagents.strategies.state.generation_db.datetime", _FrozenDateTime),
            ("tradingagents.strategies.state.generation_db._utc_now_iso", clock.utc_now_iso),
            ("tradingagents.strategies.state.ledger.book.datetime", _FrozenDateTime),
            ("tradingagents.strategies.orchestration.generation_manager.datetime", _FrozenDateTime),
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
    enrich_session: date | None = None  # Delayed payment-terms enrichment date (>= ex_session)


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
    yc_slope_by_session: dict[date, float]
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
            set(BENCHMARK_SYMBOLS) | set(YAHOO_RESEARCH_CORE_TICKERS) | set(EQUITY_UNIVERSE)
            | set(AG_TICKERS_FULL.values()) | set(COMMODITY_ETFS)
            | {QUARANTINE_TICKER, REVERSE_SPLIT_TICKER, HIGH_VOL_TICKER}
        )

        # Multi-regime macro trajectory covering real benign / stressed / crisis / normal regimes
        regime_by_session: dict[date, str] = {}
        vix_by_session: dict[date, float] = {}
        hy_by_session: dict[date, float] = {}
        yc_by_session: dict[date, float] = {}
        for day in warmup:
            regime_by_session[day] = "benign_rally"
            vix_by_session[day] = round(13.2 + rng.uniform(-0.8, 0.8), 2)
            hy_by_session[day] = round(2.7 + rng.uniform(-0.1, 0.1), 2)
            yc_by_session[day] = round(0.85 + rng.uniform(-0.08, 0.08), 3)

        for idx, day in enumerate(sessions):
            frac = idx / max(1, session_count - 1)
            if frac < 0.28:
                reg, vix_b, hy_b, yc_b = "benign_rally", 13.0, 2.65, 0.85
            elif frac < 0.48:
                reg, vix_b, hy_b, yc_b = "stressed_drawdown", 30.0, 5.2, 0.12
            elif frac < 0.56:
                reg, vix_b, hy_b, yc_b = "crisis_shock", 37.5, 6.45, -0.38
            elif frac < 0.74:
                reg, vix_b, hy_b, yc_b = "gap_volatility", 20.5, 3.6, 0.45
            else:
                reg, vix_b, hy_b, yc_b = "recovery_rotation", 17.5, 3.3, 0.72
            regime_by_session[day] = reg
            vix_by_session[day] = round(max(10.0, vix_b + rng.uniform(-1.0, 1.0)), 2)
            hy_by_session[day] = round(max(2.1, hy_b + rng.uniform(-0.12, 0.12)), 2)
            yc_by_session[day] = round(yc_b + rng.uniform(-0.05, 0.05), 3)

        # Corporate actions: exact 2:1, fractional 3:2 forward, and 1:2 reverse splits
        # on held tickers (exercising held-lot cash-in-lieu), delayed-enrichment ex->pay
        # dividends, plus a 1:2 reverse split on RVSP targeting a pending entry intent.
        actions_map: dict[date, list[_ActionSpec]] = {}

        def _add_action(spec: _ActionSpec) -> None:
            actions_map.setdefault(spec.ex_session, []).append(spec)

        rvsp_signal_idx: int | None = None
        if session_count >= 12:
            # Schedule splits right inside active holding windows (earnings_pool emits
            # AAPL idx=0, MSFT idx=2, AMZN idx=4, NVDA idx=6, repeating every 16 sessions).
            split_targets = [
                (min(session_count - 3, 6), "AAPL", Decimal("0.5")),
                (min(session_count - 3, 9), "MSFT", Decimal("1.5")),
                (min(session_count - 3, max(11, int(session_count * 0.16))), "AAPL", Decimal("2")),
            ]
            if session_count >= 100:
                split_targets.extend(
                    [
                        (int(session_count * 0.48), "AMZN", Decimal("0.5")),
                        (int(session_count * 0.72), "NVDA", Decimal("1.5")),
                        (int(session_count * 0.84), "AAPL", Decimal("0.5")),
                    ]
                )
            seen_splits: set[tuple[str, date]] = set()
            for s_idx, tk, ratio in split_targets:
                if 2 <= s_idx < session_count - 2 and (tk, sessions[s_idx]) not in seen_splits:
                    seen_splits.add((tk, sessions[s_idx]))
                    _add_action(_ActionSpec(tk, sessions[s_idx], "split", ratio=ratio))

            # Reverse 1:2 split on unheld RVSP the morning after its single staged buy signal
            rvsp_signal_idx = max(3, min(session_count - 4, int(session_count * 0.22)))
            _add_action(_ActionSpec(REVERSE_SPLIT_TICKER, sessions[rvsp_signal_idx + 1], "split", ratio=Decimal("0.5")))

            div_tickers = ("AAPL", "MSFT", "AMZN", "ACN", "BAH", "DE", "ADM")
            step = max(4, session_count // 12)
            for k, d_idx in enumerate(range(3, session_count - 6, step)):
                ex_day = sessions[d_idx]
                enrich_day = sessions[min(session_count - 2, d_idx + 2)]
                pay_day = sessions[min(session_count - 1, d_idx + 4)]
                _add_action(
                    _ActionSpec(
                        ticker=div_tickers[k % len(div_tickers)],
                        ex_session=ex_day,
                        action_type="cash_dividend",
                        cash_per_share=Decimal("0.50"),
                        payment_date=pay_day,
                        enrich_session=enrich_day,
                    )
                )

        actions_by_session = {d: tuple(v) for d, v in actions_map.items()}
        split_lookup = {
            (a.ticker, a.ex_session): a.ratio
            for acts in actions_by_session.values()
            for a in acts
            if a.action_type == "split" and a.ratio is not None
        }
        div_lookup = {
            (a.ticker, a.ex_session): a.cash_per_share
            for acts in actions_by_session.values()
            for a in acts
            if a.action_type == "cash_dividend" and a.cash_per_share is not None
        }

        # Targeted stress events: flash dips (-18% low -> -15% resting stops),
        # strategy stop-loss close dip (-13% close, low -13.5% > -15% resting stop -> check_exit -12% stop_loss),
        # and >5% overnight open gaps on T+1 odd sessions -> max_open_chase_pct rejections.
        flash_dip_targets: set[tuple[str, date]] = set()
        strategy_stop_targets: set[tuple[str, date]] = set()
        open_gap_targets: set[tuple[str, date]] = set()
        for idx, day in enumerate(sessions):
            reg = regime_by_session[day]
            if reg in {"stressed_drawdown", "crisis_shock"} and idx % 3 == 1:
                for tk in ("AAPL", "MSFT", "ACN", "BAH", "AMZN", "GLD", "ADM"):
                    flash_dip_targets.add((tk, day))
            if reg == "stressed_drawdown" and idx % 3 == 2:
                for tk in ("CAT", "LMT", "BA", "NVDA", "MSFT"):
                    strategy_stop_targets.add((tk, day))
            if reg == "gap_volatility" and idx % 2 == 1:
                for tk in EQUITY_UNIVERSE:
                    open_gap_targets.add((tk, day))

        bars: dict[tuple[str, date], _BarSpec] = {}
        active_set = set(sessions)
        ag_comm_set = set(AG_TICKERS_FULL.values()) | set(COMMODITY_ETFS)
        for tk in tickers:
            tk_rng = random.Random(seed * 1009 + int(hashlib.sha256(tk.encode()).hexdigest()[:8], 16))
            raw_close = _TICKER_META.get(tk, (100.0, "ETF", 1e10, "ETF"))[0]
            adj_close = raw_close
            is_bond = tk in {"BIL", "SHY"}
            is_high_vol = tk == HIGH_VOL_TICKER

            for day in all_sessions:
                reg = regime_by_session[day]
                split_ratio = split_lookup.get((tk, day))
                if split_ratio is not None:
                    raw_close = raw_close / float(split_ratio)

                if is_bond:
                    drift, vol = 0.00018, 0.0004
                elif is_high_vol:
                    # Isolated high-vol small/mid-cap equity (~65% annualized vol)
                    if reg == "benign_rally":
                        drift, vol = 0.0014, 0.041
                    elif reg in {"stressed_drawdown", "crisis_shock"}:
                        drift, vol = -0.0020, 0.041
                    elif reg == "gap_volatility":
                        drift, vol = 0.0005, 0.041
                    else:
                        drift, vol = 0.0016, 0.041
                elif reg == "benign_rally":
                    drift, vol = (0.0022 if tk in ag_comm_set else 0.0014), 0.012
                elif reg in {"stressed_drawdown", "crisis_shock"}:
                    drift, vol = (0.0012 if tk in {"GLD", "SLV", "TLT"} else -0.0030), 0.022
                elif reg == "gap_volatility":
                    drift, vol = 0.0005, 0.018
                else:
                    drift, vol = 0.0016, 0.013

                gap = tk_rng.gauss(0.0, vol * 0.35)
                if (tk, day) in open_gap_targets and day in active_set:
                    gap = 0.075
                open_px = max(1.0, raw_close * (1.0 + gap))
                if (tk, day) in strategy_stop_targets and day in active_set:
                    # -13% close dip staying above -15% resting stop -> triggers EarningsCallStrategy.check_exit (-12%) stop_loss
                    close_px = max(1.0, open_px * 0.87)
                    high_px = open_px * 1.005
                    low_px = max(0.50, open_px * 0.865)
                else:
                    close_px = max(1.0, open_px * (1.0 + drift + tk_rng.gauss(0.0, vol)))
                    high_px = max(open_px, close_px) * (1.0 + abs(tk_rng.gauss(0.006, 0.004)))
                    low_px = max(0.50, min(open_px, close_px) * (1.0 - abs(tk_rng.gauss(0.006, 0.004))))
                    if (tk, day) in flash_dip_targets and day in active_set:
                        low_px = max(0.50, min(low_px, open_px * 0.82))

                div_amt = float(div_lookup.get((tk, day), Decimal("0")))
                adj_close = max(0.50, adj_close * (1.0 + ((close_px + div_amt) / max(0.01, raw_close)) - 1.0))
                raw_close = close_px

                b_open, b_close = _dec_px(open_px), _dec_px(close_px)
                bars[(tk, day)] = _BarSpec(
                    open=b_open,
                    high=max(b_open, b_close, _dec_px(high_px)),
                    low=min(b_open, b_close, _dec_px(low_px)),
                    close=b_close,
                    volume=int(1_500_000 + tk_rng.randint(0, 750_000)),
                    adj_close=_dec_px(adj_close),
                )

        price_frames = _build_price_frames(bars, all_sessions, tickers)
        vix_frame = pd.DataFrame(
            {"Close": [vix_by_session[d] for d in all_sessions]},
            index=pd.DatetimeIndex([pd.Timestamp(d) for d in all_sessions]),
        )

        # FRED daily VIXCLS/BAMLH0A0HYM2/T10Y2Y + 18-month monthly FEDFUNDS/CPIAUCSL
        fred_series: dict[str, dict[str, float]] = {
            "VIXCLS": {d.isoformat(): vix_by_session[d] for d in all_sessions},
            "BAMLH0A0HYM2": {d.isoformat(): hy_by_session[d] for d in all_sessions},
            "T10Y2Y": {d.isoformat(): yc_by_session[d] for d in all_sessions},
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
            month_cursor = (
                date(month_cursor.year + 1, 1, 1) if month_cursor.month == 12
                else date(month_cursor.year, month_cursor.month + 1, 1)
            )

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

            transcripts: list[dict[str, Any]] = []
            earnings_cal: list[dict[str, Any]] = []
            disruption_news: list[dict[str, Any]] = []
            if idx % 2 == 0:
                sym = earnings_pool[(idx // 2) % len(earnings_pool)]
                earnings_cal.append(
                    {
                        "symbol": sym,
                        "year": day.year * 10 + (idx // 16),
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": 2.38 if (idx % 6 != 4) else 1.72,
                        "epsEstimate": 2.00,
                        "revenueActual": 25_000_000_000,
                        "observed_at": obs_ts,
                    }
                )
            if idx % 8 == 7:
                earnings_cal.append(
                    {
                        "symbol": HIGH_VOL_TICKER,
                        "year": day.year * 10 + 600 + (idx // 8),
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": 1.15,
                        "epsEstimate": 1.00,
                        "revenueActual": 450_000_000,
                        "observed_at": obs_ts,
                    }
                )
            week_num = idx // 5
            extreme_silver_short = (vix_by_session[day] >= 15.0 and week_num % 2 == 1)
            if extreme_silver_short and idx % 5 == 2:
                # Deterministic two-strategy short convergence (earnings_call + commodity_macro)
                # on SLV clearing _short_passes_gate even under use_llm=False for $50k/$100k books.
                earnings_cal.append(
                    {
                        "symbol": "SLV",
                        "year": day.year * 10 + 800 + week_num,
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": 1.65,
                        "epsEstimate": 2.00,
                        "revenueActual": 15_000_000_000,
                        "observed_at": obs_ts,
                    }
                )
            if rvsp_signal_idx is not None and idx == rvsp_signal_idx:
                earnings_cal.append(
                    {
                        "symbol": REVERSE_SPLIT_TICKER,
                        "year": day.year * 10 + 700,
                        "quarter": qtr,
                        "date": day.isoformat(),
                        "hour": "bmo",
                        "epsActual": 2.80,
                        "epsEstimate": 2.00,
                        "revenueActual": 80_000_000_000,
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
                        "transcript_text": f"{sym2} beat EPS with raised guidance on {day.isoformat()}.",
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
                        "headline": f"{sc_sym} faces supply chain port congestion and component shortage",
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

            contracts: list[dict[str, Any]] = []
            detail_lookups_performed = 0
            if idx % 3 == 0:
                issuer_tk, uei, legal_name = _VERIFIED_AWARD_ISSUERS[(idx // 3) % len(_VERIFIED_AWARD_ISSUERS)]
                award_id = f"CONT_AWD_{seed}_{idx:04d}_{issuer_tk}"
                listed_contract: dict[str, Any] = {
                    "award_id": award_id,
                    "award_key": f"usaspending:{award_id}",
                    "recipient_name": legal_name,
                    "recipient_uei": uei,
                    "recipient_id": f"REC-{uei}",
                    "parent_recipient_uei": "",
                    "parent_recipient_name": "",
                    "recipient_identity_status": "search_recipient",
                    "recipient_identity_source": "virtual_usaspending",
                    "amount": 420_000_000.0 + (idx % 5) * 45_000_000.0,
                    "base_obligation_date": prev_day.isoformat(),
                    "award_scope": "new_awards_only",
                    "amount_basis": "cumulative_award_obligations",
                    "observed_at": obs_ts,
                }
                listed_contract["issuer_attribution"] = resolve_award_issuer(listed_contract)
                contracts.append(listed_contract)

                # Periodic mixed partial-crosswalk sessions matching live USASpending:
                # listed UEI award + 2 larger reviewed non-listed UEI awards + smaller
                # excluded unresolved UEI award (analysis_budget=3 admits listed + 2 private).
                if idx % 6 == 0:
                    priv_base = (idx // 6) % len(_VERIFIED_NO_LISTED_AWARD_ISSUERS)
                    for p_offset, priv_amount in enumerate((680_000_000.0, 590_000_000.0)):
                        priv_uei, priv_name = _VERIFIED_NO_LISTED_AWARD_ISSUERS[
                            (priv_base + p_offset) % len(_VERIFIED_NO_LISTED_AWARD_ISSUERS)
                        ]
                        priv_award_id = f"CONT_AWD_{seed}_{idx:04d}_PRIV{p_offset}"
                        priv_contract: dict[str, Any] = {
                            "award_id": priv_award_id,
                            "award_key": f"usaspending:{priv_award_id}",
                            "recipient_name": priv_name,
                            "recipient_uei": priv_uei,
                            "recipient_id": f"REC-{priv_uei}",
                            "parent_recipient_uei": "",
                            "parent_recipient_name": "",
                            "recipient_identity_status": "search_recipient",
                            "recipient_identity_source": "virtual_usaspending",
                            "amount": priv_amount,
                            "base_obligation_date": prev_day.isoformat(),
                            "award_scope": "new_awards_only",
                            "amount_basis": "cumulative_award_obligations",
                            "observed_at": obs_ts,
                        }
                        priv_contract["issuer_attribution"] = resolve_award_issuer(priv_contract)
                        contracts.append(priv_contract)

                    unrev_uei, unrev_name = _UNRESOLVED_AWARD_ISSUER
                    unrev_award_id = f"CONT_AWD_{seed}_{idx:04d}_UNREV"
                    unrev_contract: dict[str, Any] = {
                        "award_id": unrev_award_id,
                        "award_key": f"usaspending:{unrev_award_id}",
                        "recipient_name": unrev_name,
                        "recipient_uei": unrev_uei,
                        "recipient_id": f"REC-{unrev_uei}",
                        "parent_recipient_uei": "",
                        "parent_recipient_name": "",
                        "recipient_identity_status": "native_award_verified",
                        "recipient_identity_source": "virtual_usaspending",
                        "amount": 125_000_000.0,
                        "base_obligation_date": prev_day.isoformat(),
                        "award_scope": "new_awards_only",
                        "amount_basis": "cumulative_award_obligations",
                        "observed_at": obs_ts,
                    }
                    unrev_contract["issuer_attribution"] = resolve_award_issuer(unrev_contract)
                    contracts.append(unrev_contract)
                    detail_lookups_performed = 1
                    contracts.sort(key=lambda row: (-float(row["amount"]), str(row["award_id"])))
            usaspending_by_session[day] = _build_usaspending_payload(
                day, contracts, detail_lookups_performed=detail_lookups_performed
            )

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
                "silver": {
                    "percentile": 0.94 if extreme_silver_short else 0.50,
                    "direction_signal": "short" if extreme_silver_short else "neutral",
                    "net_position": 85_000 if extreme_silver_short else 5_000,
                    "report_id": f"COT-SILVER-{seed}-W{week_num:03d}",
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

            growing = 4 <= day.month <= 9
            ag_active = (idx % 7 == 3)
            week_end = prev_day - timedelta(days=prev_day.weekday())
            prior_week = week_end - timedelta(days=7)
            noaa_payload = (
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
            ag_by_session[day] = {
                "noaa": noaa_payload,
                "drought_monitor": {
                    "report_date": prev_day.isoformat(),
                    "composite_score": 1.6 if (growing and ag_active) else 0.1,
                    "states": {"IA": 1.8 if (growing and ag_active) else 0.1, "IL": 1.4 if (growing and ag_active) else 0.1},
                    "available_at": obs_ts,
                    "coverage": {"complete": True, "status": "ok"},
                },
                "usda": {
                    "crop_progress": {
                        "CORN": [
                            {"week_ending": prior_week.isoformat(), "state": "US", "crop_class": "ALL", "good_pct": 52.0, "excellent_pct": 16.0, "good_excellent_pct": 68.0, "survey_active": True},
                            {"week_ending": week_end.isoformat(), "state": "US", "crop_class": "ALL", "good_pct": 48.0 if (growing and ag_active) else 52.0, "excellent_pct": 15.0 if (growing and ag_active) else 16.0, "good_excellent_pct": 63.0 if (growing and ag_active) else 68.0, "survey_active": True},
                        ]
                    },
                    "available_at": obs_ts,
                    "coverage": {"complete": True, "status": "ok"},
                },
            }

        return cls(
            seed=seed, sessions=sessions, warmup=warmup, all_sessions=all_sessions,
            bars=bars, vix_by_session=vix_by_session, hy_spread_by_session=hy_by_session,
            yc_slope_by_session=yc_by_session, regime_by_session=regime_by_session,
            actions_by_session=actions_by_session, price_frames=price_frames, vix_frame=vix_frame,
            fred_series=fred_series, finnhub_by_session=finnhub_by_session,
            usaspending_by_session=usaspending_by_session, cftc_by_session=cftc_by_session,
            ag_by_session=ag_by_session,
        )

    def with_future_mutated(self, cutoff_session_index: int, *, mutation_seed: int = 99991) -> SyntheticMarket:
        """Return a counterfactual market identical for ``<= cutoff`` and radically mutated after."""
        if not (0 <= cutoff_session_index < len(self.sessions) - 1):
            raise ValueError("cutoff_session_index must leave at least one future session")
        cutoff_day = self.sessions[cutoff_session_index]
        alt = SyntheticMarket.generate(
            seed=mutation_seed, session_count=len(self.sessions),
            start_date=self.sessions[0], warmup_count=len(self.warmup),
        )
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

        vix_map = {d: (self.vix_by_session[d] if d <= cutoff_day else round(alt.vix_by_session[d] + 19.0, 2)) for d in self.all_sessions}
        hy_map = {d: (self.hy_spread_by_session[d] if d <= cutoff_day else round(alt.hy_spread_by_session[d] + 4.0, 2)) for d in self.all_sessions}
        yc_map = {d: (self.yc_slope_by_session[d] if d <= cutoff_day else round(alt.yc_slope_by_session[d] - 1.2, 3)) for d in self.all_sessions}
        actions: dict[date, tuple[_ActionSpec, ...]] = {}
        for d in self.sessions:
            if d <= cutoff_day:
                if d in self.actions_by_session:
                    actions[d] = self.actions_by_session[d]
            else:
                actions[d] = alt.actions_by_session.get(d, ()) + (_ActionSpec("AMZN", d, "cash_dividend", cash_per_share=Decimal("2.50"), payment_date=d, enrich_session=d),)

        cutoff_iso = cutoff_day.isoformat()
        fred = {
            sid: {k: (v if k <= cutoff_iso else round(alt.fred_series[sid].get(k, v) * 1.4, 2)) for k, v in m.items()}
            for sid, m in self.fred_series.items()
        }
        return SyntheticMarket(
            seed=self.seed, sessions=self.sessions, warmup=self.warmup, all_sessions=self.all_sessions,
            bars=bars, vix_by_session=vix_map, hy_spread_by_session=hy_map, yc_slope_by_session=yc_map,
            regime_by_session={d: (self.regime_by_session[d] if d <= cutoff_day else "crisis_shock") for d in self.all_sessions},
            actions_by_session=actions,
            price_frames=_build_price_frames(bars, self.all_sessions, self.price_frames.keys()),
            vix_frame=pd.DataFrame({"Close": [vix_map[d] for d in self.all_sessions]}, index=self.vix_frame.index),
            fred_series=fred,
            finnhub_by_session={d: (self.finnhub_by_session[d] if d <= cutoff_day else alt.finnhub_by_session[d]) for d in self.sessions},
            usaspending_by_session={d: (self.usaspending_by_session[d] if d <= cutoff_day else alt.usaspending_by_session[d]) for d in self.sessions},
            cftc_by_session={d: (self.cftc_by_session[d] if d <= cutoff_day else alt.cftc_by_session[d]) for d in self.sessions},
            ag_by_session={d: (self.ag_by_session[d] if d <= cutoff_day else alt.ag_by_session[d]) for d in self.sessions},
        )


class VirtualPriceSource:
    """Offline Tier-1 ``PriceSource`` backed by ``SyntheticMarket`` with delayed dividend enrichment."""

    def __init__(self, market: SyntheticMarket, clock: VirtualClock, faults: FaultSchedule | None = None) -> None:
        self.market = market
        self.clock = clock
        self.faults = faults or FaultSchedule()
        self._session_idx_map = {d: i for i, d in enumerate(market.sessions)}
        self._current_session: date = market.sessions[0]

    def set_current_session(self, session: date) -> None:
        self._current_session = session

    def _extra_reverse_split_sessions(self) -> dict[str, list[date]]:
        extra: dict[str, list[date]] = {}
        for ev in self.faults.events:
            if ev.kind == "ex_date_reverse_split_catchup" and 0 <= ev.session_index < len(self.market.sessions):
                tk = (ev.target or "AAPL").strip().upper()
                sp_day = self.market.sessions[ev.session_index]
                has_market_split = any(
                    a.ticker == tk and a.action_type == "split"
                    for a in self.market.actions_by_session.get(sp_day, ())
                )
                if not has_market_split:
                    extra.setdefault(tk, []).append(sp_day)
        return extra

    def _bar_at(self, ticker: str, day: date, fetched_at: datetime) -> MarketBar | None:
        spec = self.market.bars.get((ticker, day))
        if spec is None:
            return None
        factor = Decimal("1")
        for sp_day in self._extra_reverse_split_sessions().get(ticker, ()):
            if day >= sp_day:
                factor *= Decimal("2")
        return MarketBar(
            ticker,
            day,
            spec.open * factor,
            spec.high * factor,
            spec.low * factor,
            spec.close * factor,
            SIP_BAR_SOURCE,
            fetched_at,
            False,
        )

    def get_daily_bars(
        self, tickers: list[str], start_session: date, end_session_inclusive: date, adjusted: bool = False
    ) -> dict[tuple[str, date], MarketBar]:
        if adjusted:
            raise ValueError("VirtualPriceSource serves raw unadjusted bars only")
        now = self.clock.utc_now()
        out: dict[tuple[str, date], MarketBar] = {}
        for day in self.market.all_sessions:
            if start_session <= day <= end_session_inclusive:
                day_idx = self._session_idx_map.get(day, -1)
                delisted = self.faults.delisted_held_tickers(day_idx) if day_idx >= 0 else frozenset()
                for raw_t in tickers:
                    tk = str(raw_t).strip().upper()
                    if tk in delisted:
                        continue
                    bar = self._bar_at(tk, day, now)
                    if bar is not None:
                        out[(tk, day)] = bar
        return out

    def fetch_close_history(
        self,
        tickers: Sequence[str],
        start: date,
        end: date,
        *,
        adjustment: str = "split",
        now: datetime | None = None,
    ) -> CloseHistoryResult:
        fetched_at = now if now is not None else self.clock.utc_now()
        closes: dict[str, pd.DataFrame] = {}
        missing: list[str] = []
        seen: set[str] = set()
        split_events_by_ticker: dict[str, list[tuple[date, Decimal]]] = {}
        if adjustment == "split":
            for sess, acts in self.market.actions_by_session.items():
                for act in acts:
                    if act.action_type == "split" and act.ratio is not None and act.ratio > 0:
                        split_events_by_ticker.setdefault(act.ticker, []).append((sess, act.ratio))
            for tk, sp_days in self._extra_reverse_split_sessions().items():
                for sp_day in sp_days:
                    split_events_by_ticker.setdefault(tk, []).append((sp_day, Decimal("0.5")))
        for raw_t in tickers:
            if raw_t is None:
                continue
            tk = str(raw_t).strip().upper()
            if not tk or tk in seen:
                continue
            seen.add(tk)
            per_session: dict[date, Decimal] = {}
            splits = split_events_by_ticker.get(tk, ())
            for day in self.market.all_sessions:
                if not (start <= day <= end):
                    continue
                spec = self.market.bars.get((tk, day))
                if spec is None:
                    continue
                if adjustment == "all":
                    per_session[day] = spec.adj_close
                elif adjustment == "split":
                    bar_factor = Decimal("1")
                    for sp_day in self._extra_reverse_split_sessions().get(tk, ()):
                        if day >= sp_day:
                            bar_factor *= Decimal("2")
                    factor = Decimal("1")
                    for sp_day, ratio in splits:
                        if sp_day > day:
                            factor *= ratio
                    per_session[day] = (spec.close * bar_factor) / factor
                else:
                    per_session[day] = spec.close
            if not per_session:
                missing.append(tk)
                continue
            sorted_dates = sorted(per_session)
            frame = pd.DataFrame(
                {"Close": [float(per_session[d]) for d in sorted_dates]},
                index=pd.DatetimeIndex([pd.Timestamp(d) for d in sorted_dates], name="Date"),
            )
            frame.attrs["decimal_closes"] = dict(per_session)
            frame.attrs["fetched_at"] = fetched_at
            closes[tk] = frame
        return CloseHistoryResult(closes=closes, missing=tuple(missing), provider_outage=False)

    def get_corporate_actions(self, tickers: list[str], session: date) -> list[CorporateAction]:
        now = self.clock.utc_now()
        wanted = {str(t).strip().upper() for t in tickers}
        out: list[CorporateAction] = []
        idx = self._session_idx_map.get(session, -1)
        for spec in self.market.actions_by_session.get(session, ()):
            if spec.ticker not in wanted:
                continue
            aid = stable_id("corp_action", spec.ticker, spec.ex_session.isoformat(), spec.action_type, str(spec.ratio or spec.cash_per_share))
            if spec.action_type == "split":
                out.append(CorporateAction(aid, spec.ticker, spec.ex_session, "split", spec.ratio, None, "virtual_actions", now, True))
            else:
                # Delayed enrichment: payment_date=None on ex-date until current_session >= enrich_session
                ready = spec.payment_date is not None and (spec.enrich_session is None or self._current_session >= spec.enrich_session)
                out.append(
                    CorporateAction(
                        aid, spec.ticker, spec.ex_session, "cash_dividend", None, spec.cash_per_share,
                        "virtual_actions", now, True,
                        payment_date=spec.payment_date if ready else None,
                        payment_observed_at=now if ready else None,
                        payment_source="virtual_actions" if ready else None,
                        payment_reference=f"div:{aid}" if ready else None,
                    )
                )
        if idx >= 0 and self.faults.has_kind(idx, "ex_date_reverse_split_catchup"):
            sessions_list = self.market.sessions
            enrich_day = sessions_list[min(len(sessions_list) - 2, idx + 2)]
            pay_day = sessions_list[min(len(sessions_list) - 1, idx + 4)]
            ready = self._current_session >= enrich_day
            for ev in self.faults.active_at(idx, kind="ex_date_reverse_split_catchup"):
                tk = (ev.target or "AAPL").strip().upper()
                if tk not in wanted:
                    continue
                if not any(a.ticker == tk and a.action_type == "split" for a in out):
                    aid_sp = stable_id("corp_action", tk, session.isoformat(), "split", "0.5")
                    out.append(CorporateAction(aid_sp, tk, session, "split", Decimal("0.5"), None, "virtual_actions", now, True))
                if not any(a.ticker == tk and a.action_type == "cash_dividend" for a in out):
                    aid_div = stable_id("corp_action", tk, session.isoformat(), "cash_dividend", "0.50")
                    out.append(
                        CorporateAction(
                            aid_div, tk, session, "cash_dividend", None, Decimal("0.50"),
                            "virtual_actions", now, True,
                            payment_date=pay_day if ready else None,
                            payment_observed_at=now if ready else None,
                            payment_source="virtual_actions" if ready else None,
                            payment_reference=f"div:{aid_div}" if ready else None,
                        )
                    )
        return out

    def enrich_dividend_payment_terms(
        self, actions: Iterable[CorporateAction], *, session: date | None = None
    ) -> list[CorporateAction]:
        now = self.clock.utc_now()
        cur_sess = session or self._current_session
        enriched: list[CorporateAction] = []
        for act in actions:
            if act.payment_date is not None:
                enriched.append(act)
                continue
            matched = False
            for spec in self.market.actions_by_session.get(act.session, ()):
                if spec.ticker == act.ticker and spec.action_type == "cash_dividend" and spec.payment_date is not None:
                    matched = True
                    if spec.enrich_session is None or cur_sess >= spec.enrich_session:
                        enriched.append(
                            CorporateAction(
                                act.action_id, act.ticker, act.session, act.action_type, act.ratio,
                                act.cash_per_share, act.source, act.fetched_at, act.verified,
                                payment_date=spec.payment_date,
                                payment_observed_at=now,
                                payment_source="virtual_actions",
                                payment_reference=f"div:{act.action_id}",
                            )
                        )
                    break
            if not matched and act.action_type == "cash_dividend":
                sess_idx = self._session_idx_map.get(act.session, -1)
                if sess_idx >= 0 and self.faults.has_kind(sess_idx, "ex_date_reverse_split_catchup"):
                    sessions_list = self.market.sessions
                    enrich_day = sessions_list[min(len(sessions_list) - 2, sess_idx + 2)]
                    pay_day = sessions_list[min(len(sessions_list) - 1, sess_idx + 4)]
                    if cur_sess >= enrich_day:
                        enriched.append(
                            CorporateAction(
                                act.action_id, act.ticker, act.session, act.action_type, act.ratio,
                                act.cash_per_share, act.source, act.fetched_at, act.verified,
                                payment_date=pay_day,
                                payment_observed_at=now,
                                payment_source="virtual_actions",
                                payment_reference=f"div:{act.action_id}",
                            )
                        )
        return enriched

    def get_total_return_closes(
        self, symbols: list[str], start_session: date, end_session_inclusive: date
    ) -> dict[tuple[str, date], AdjustedClose]:
        now = self.clock.utc_now()
        out: dict[tuple[str, date], AdjustedClose] = {}
        for day in self.market.all_sessions:
            if start_session <= day <= end_session_inclusive:
                for raw_s in symbols:
                    sym = str(raw_s).strip().upper()
                    spec = self.market.bars.get((sym, day))
                    if spec is not None:
                        out[(sym, day)] = AdjustedClose(sym, day, spec.adj_close, "virtual_benchmarks", now)
        return out

    def resolve_candidate_daily_bars(
        self, tickers: list[str], session: date, processed_at: datetime, max_age: timedelta
    ) -> CandidateBarResolution:
        _ = max_age
        idx = self._session_idx_map.get(session, -1)
        missing_fault = self.faults.missing_candidate_tickers(idx) if idx >= 0 else frozenset()
        outage_fault = self.faults.candidate_outage_tickers(idx) if idx >= 0 else frozenset()
        bars: dict[tuple[str, date], MarketBar] = {}
        attempts: list[CandidateBarAttempt] = []
        quarantined: set[str] = set()
        local_failures: dict[str, str] = {}
        for raw_t in sorted({str(t).strip().upper() for t in tickers if str(t).strip()}):
            if raw_t in outage_fault:
                quarantined.add(raw_t)
                local_failures[raw_t] = "provider_error"
                attempts.append(CandidateBarAttempt(raw_t, session, 1, SIP_BAR_SOURCE, processed_at, None, None, None, None, f"provider outage {raw_t}/{session.isoformat()}"))
                continue
            if raw_t in missing_fault or (raw_t, session) not in self.market.bars:
                quarantined.add(raw_t)
                local_failures[raw_t] = "missing_data"
                attempts.append(CandidateBarAttempt(raw_t, session, 1, SIP_BAR_SOURCE, processed_at, None, None, None, None, f"missing {raw_t}/{session.isoformat()}"))
                continue
            bar = self._bar_at(raw_t, session, processed_at)
            assert bar is not None
            bars[(raw_t, session)] = bar
            attempts.append(CandidateBarAttempt(raw_t, session, 1, bar.source, bar.fetched_at, bar.open, bar.high, bar.low, bar.close, None))
        return CandidateBarResolution(bars, tuple(attempts), frozenset(), frozenset(quarantined), local_failures or None)

    def fetch_liquidity_metrics(
        self,
        tickers: list[str],
        end_session: date,
        *,
        lookback_sessions: int = 20,
        now: datetime | None = None,
    ) -> LiquidityCheckResult:
        _ = now
        if type(lookback_sessions) is not int or lookback_sessions <= 0:
            raise ValueError("lookback_sessions must be a positive int")
        sessions_list = [end_session]
        cur = end_session
        for _ in range(lookback_sessions - 1):
            cur = previous_session(cur)
            sessions_list.append(cur)
        expected_sessions = tuple(reversed(sessions_list))

        idx = self._session_idx_map.get(end_session, -1)
        missing_fault = self.faults.missing_candidate_tickers(idx) if idx >= 0 else frozenset()

        metrics: dict[str, LiquidityMetrics] = {}
        for raw_t in tickers:
            if raw_t is None:
                continue
            tk = str(raw_t).strip().upper()
            if not tk or tk in metrics:
                continue
            dollar_vols: list[Decimal] = []
            latest_close: Decimal | None = None
            for day in expected_sessions:
                if day == end_session and tk in missing_fault:
                    continue
                spec = self.market.bars.get((tk, day))
                if spec is None or spec.volume <= 0 or spec.close <= 0:
                    continue
                latest_close = spec.close
                dollar_vols.append(spec.close * Decimal(spec.volume))
            if not dollar_vols:
                metrics[tk] = LiquidityMetrics(
                    ticker=tk,
                    active_bars=0,
                    window_sessions=lookback_sessions,
                    latest_close=None,
                    median_dollar_volume=None,
                )
            else:
                median_dv = statistics.median(dollar_vols)
                if not isinstance(median_dv, Decimal):
                    median_dv = Decimal(str(median_dv))
                metrics[tk] = LiquidityMetrics(
                    ticker=tk,
                    active_bars=len(dollar_vols),
                    window_sessions=lookback_sessions,
                    latest_close=latest_close,
                    median_dollar_volume=median_dv,
                )
        return LiquidityCheckResult(metrics=metrics, provider_outage=False)


class _VirtualYFinanceSource(YFinanceSource):
    """In-memory ``YFinanceSource`` subclass with real yfinance half-open ``[start, end)`` semantics."""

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
            return df.loc[(df.index >= start_ts) & (df.index < end_ts)].copy() if df is not None else pd.DataFrame()
        frames = {
            tk: sliced
            for tk in cleaned
            if (df := self._market.price_frames.get(tk)) is not None
            and not (sliced := df.loc[(df.index >= start_ts) & (df.index < end_ts)]).empty
        }
        return pd.concat(frames, axis=1).swaplevel(axis=1).sort_index(axis=1) if frames else pd.DataFrame()


class _VirtualEnrichmentSource:
    """Offline Tier-2 enrichment source supplying dated sector & market-cap profiles."""

    name = "enrichment"
    requires_api_key = False

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock

    def is_available(self) -> bool:
        return True

    def fetch_profiles(self, tickers: Sequence[str]) -> dict[str, Any]:
        profiles = {}
        for raw in tickers:
            tk = str(raw).strip().upper()
            _, sector, mcap, asset_type = _TICKER_META.get(tk, (100.0, "ETF", 2.5e10, "ETF"))
            profiles[tk] = {"sector": sector, "market_cap": mcap, "pre_session_market_cap": mcap, "asset_type": asset_type}
        return {"profiles": profiles, "errors": {}}

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        del params
        return {}


class _VirtualStubSource:
    requires_api_key = False

    def __init__(self, name: str) -> None:
        self.name = name

    def is_available(self) -> bool:
        return True

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}


_VIRTUAL_BORROW_HTB: dict[str, tuple[str, str, str]] = {
    # Hard-to-borrow (>5%/yr) tickers exercising pre-staging borrow_unavailable rejection
    # while leaving long entries on the same tickers completely unaffected.
    "HVOL": ("-7.8700", "12.0000", "50000"),
    "LMT": ("-4.3700", "8.5000", "250000"),
}
_VIRTUAL_BORROW_ET = ZoneInfo("America/New_York")


class VirtualBorrowSource(IBKRBorrowSource):
    """Deterministic offline IBKR borrow source backed by real ``parse_ibkr_shortstock_usa``."""

    def __init__(
        self,
        market: SyntheticMarket,
        clock: VirtualClock,
        faults: FaultSchedule | None = None,
        *,
        overrides: Mapping[str, tuple[str, str, str]] | None = None,
    ) -> None:
        super().__init__()
        self._market = market
        self._clock = clock
        self._faults = faults or FaultSchedule()
        self._session_idx_map = {d: i for i, d in enumerate(market.sessions)}
        self._current_session: date | None = None
        self._overrides = dict(overrides or {})
        self.fetch_count = 0
        self.outage_count = 0

    def set_current_session(self, session: date) -> None:
        self._current_session = session

    def _render_wire_payload(self, instant: datetime) -> str:
        et_now = instant.astimezone(_VIRTUAL_BORROW_ET)
        tickers = sorted(set(_TICKER_META) | set(self._market.price_frames) | set(self._overrides))
        rows: list[str] = []
        for idx, tk in enumerate(tickers, start=1):
            if tk in self._overrides:
                rebate_pct, fee_pct, avail = self._overrides[tk]
            elif tk in _VIRTUAL_BORROW_HTB:
                rebate_pct, fee_pct, avail = _VIRTUAL_BORROW_HTB[tk]
            else:
                rebate_pct, fee_pct, avail = ("3.8300", "0.3000", ">10000000")
            rows.append(
                f"{tk}|USD|{tk} CORP|{100000 + idx}|XXXXXXX{idx:05d}|{rebate_pct}|{fee_pct}|{avail}|BBG000V{idx:05d}|"
            )
        header = "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|"
        return "\n".join([f"#BOF|{et_now:%Y.%m.%d}|{et_now:%H:%M:%S}", header, *rows, f"#EOF|{len(rows)}"]) + "\n"

    def fetch_snapshot(self, now: datetime | None = None) -> BorrowSnapshot:
        self.fetch_count += 1
        if self._current_session is not None:
            idx = self._session_idx_map.get(self._current_session)
            if idx is not None and self._faults.has_kind(idx, "ibkr_borrow_outage"):
                self.outage_count += 1
                raise SourceFetchError(
                    "Simulated IBKR borrow FTP outage",
                    reason_code="transport_error",
                )
        instant = now if now is not None else self._clock.utc_now()
        raw_text = self._render_wire_payload(instant)
        return parse_ibkr_shortstock_usa(raw_text, fetched_at=instant, max_age=self._max_age)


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
        price_source: Any | None = None,
    ) -> None:
        registry = DataSourceRegistry()
        registry.register(_VirtualYFinanceSource(market))
        registry.register(_VirtualEnrichmentSource(clock))
        for name in ("finnhub", "fred", "usaspending", "noaa", "usda", "drought_monitor", "cftc"):
            registry.register(_VirtualStubSource(name))
        super().__init__(config, registry=registry, price_source=price_source)
        self.market = market
        self.clock = clock
        self.faults = faults or FaultSchedule()
        self.use_llm = use_llm
        self._session_idx_map = {d: i for i, d in enumerate(market.sessions)}
        self.injected_faults: list[dict[str, Any]] = []
        self._noaa_attempt_counts: dict[str, int] = {}

    def _session_idx(self, end_date: str) -> int:
        return self._session_idx_map.get(date.fromisoformat(end_date), -1)

    def fetch_yfinance_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        start_ts, end_ts = pd.Timestamp(start_date), pd.Timestamp(end_date)
        prices = {
            tk: df.loc[(df.index >= start_ts) & (df.index < end_ts)]
            for tk in YAHOO_RESEARCH_CORE_TICKERS
            if (df := self.market.price_frames.get(tk)) is not None
        }
        vix = self.market.vix_frame.loc[(self.market.vix_frame.index >= start_ts) & (self.market.vix_frame.index < end_ts)]
        return {"prices": prices, "vix": vix, "prices_failed_tickers": [], "coverage": {"complete": True, "status": "ok"}}

    def _raise_http200_malformed(self, provider: str, end_date: str) -> None:
        self.injected_faults.append({"session": end_date, "kind": "http200_malformed", "target": provider})
        fetch_strict_json(
            provider,
            f"https://{provider}.example.invalid/feed",
            operation="long_haul_http200_malformed",
            transport=lambda url, **_opts: httpx.Response(
                200,
                content=b"<!doctype html><html><body>502 Bad Gateway</body></html>",
                headers={"content-type": "text/html"},
                request=httpx.Request("GET", url),
            ),
        )

    def fetch_finnhub_data(
        self,
        end_date: str,
        *,
        prior_earnings_event_keys: Collection[str] | None = None,
    ) -> dict[str, Any]:
        _ = prior_earnings_event_keys
        day, idx = date.fromisoformat(end_date), self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "finnhub"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "finnhub"})
            raise SourceFetchError("simulated finnhub outage", reason_code="provider_error")
        if idx >= 0 and self.faults.has_rate_limit(idx, "finnhub"):
            self.injected_faults.append({"session": end_date, "kind": "partial_rate_limit", "target": "finnhub"})
            raise SourceFetchError("simulated finnhub HTTP 429 burst", reason_code="http_error", http_status=429)
        if idx >= 0 and self.faults.has_http200_malformed(idx, "finnhub"):
            self._raise_http200_malformed("finnhub", end_date)

        base = self.market.finnhub_by_session.get(day, {})
        transcripts = list(base.get("transcripts", ())) if self.use_llm else []
        disruption_news = list(base.get("disruption_news", ())) if self.use_llm else []
        earnings_cal = list(base.get("earnings_calendar", ()))

        if idx >= 0 and self.faults.has_kind(idx, "late_post_close"):
            late_ts = (session_close(day).astimezone(UTC) + timedelta(minutes=15)).isoformat()
            self.injected_faults.append({"session": end_date, "kind": "late_post_close", "target": "earnings_call"})
            earnings_cal.append({
                "symbol": "MSFT", "year": day.year * 10 + 900 + idx, "quarter": ((day.month - 1) // 3) + 1,
                "date": day.isoformat(), "hour": "amc", "epsActual": 3.80, "epsEstimate": 3.10,
                "revenueActual": 55_000_000_000, "observed_at": late_ts,
            })

        if idx >= 0:
            missing_tks = self.faults.missing_candidate_tickers(idx)
            dedup_hit = False
            for ev in self.faults.events:
                if ev.kind == "multiday_event_dedup" and (
                    ev.active_at(idx) or idx == ev.session_index + ev.duration_sessions
                ):
                    dedup_hit = True
                    tk = (ev.target or QUARANTINE_TICKER).strip().upper()
                    fresh_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
                    late_ts = (session_close(day).astimezone(UTC) + timedelta(minutes=15)).isoformat()
                    self.injected_faults.append({"session": end_date, "kind": "multiday_event_dedup", "target": tk})
                    earnings_cal.append({
                        "symbol": tk, "year": 9000 + ev.session_index, "quarter": 1,
                        "date": day.isoformat(), "hour": "bmo", "epsActual": 1.65, "epsEstimate": 1.20,
                        "revenueActual": 5_000_000_000, "observed_at": fresh_ts,
                    })
                    earnings_cal.append({
                        "symbol": tk, "year": 9100 + ev.session_index, "quarter": 1,
                        "date": day.isoformat(), "hour": "amc", "epsActual": 1.70, "epsEstimate": 1.20,
                        "revenueActual": 5_200_000_000, "observed_at": late_ts,
                    })
            if QUARANTINE_TICKER in missing_tks and not dedup_hit:
                obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
                self.injected_faults.append({"session": end_date, "kind": "missing_candidate_bar", "target": QUARANTINE_TICKER})
                earnings_cal.append({
                    "symbol": QUARANTINE_TICKER, "year": day.year * 10 + 800 + idx, "quarter": ((day.month - 1) // 3) + 1,
                    "date": day.isoformat(), "hour": "bmo", "epsActual": 1.60, "epsEstimate": 1.20,
                    "revenueActual": 5_000_000_000, "observed_at": obs_ts,
                })
            for outage_tk in sorted(self.faults.candidate_outage_tickers(idx)):
                obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
                self.injected_faults.append({"session": end_date, "kind": "candidate_provider_outage", "target": outage_tk})
                earnings_cal.append({
                    "symbol": outage_tk, "year": 9200 + idx, "quarter": 1,
                    "date": day.isoformat(), "hour": "bmo", "epsActual": 1.55, "epsEstimate": 1.10,
                    "revenueActual": 4_500_000_000, "observed_at": obs_ts,
                })
            for ev in self.faults.events:
                if ev.kind == "candidate_provider_outage" and idx == ev.session_index + ev.duration_sessions:
                    tk = (ev.target or HIGH_VOL_TICKER).strip().upper()
                    obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
                    earnings_cal.append({
                        "symbol": tk, "year": 9200 + ev.session_index, "quarter": 1,
                        "date": day.isoformat(), "hour": "bmo", "epsActual": 1.55, "epsEstimate": 1.10,
                        "revenueActual": 4_500_000_000, "observed_at": obs_ts,
                    })

        return {
            "transcripts": transcripts, "earnings_calendar": earnings_cal,
            "disruption_news": disruption_news, "supply_chains": dict(base.get("supply_chains", {})),
            "coverage": {"complete": True, "status": "ok"},
        }

    def fetch_fred_data(self, start_date: str, end_date: str) -> dict[str, Any]:
        _ = start_date
        out: dict[str, Any] = {sid: {k: v for k, v in m.items() if k <= end_date} for sid, m in self.market.fred_series.items()}
        out["coverage"] = {"complete": True, "status": "ok"}
        return out

    def fetch_usaspending_data(self, end_date: str) -> dict[str, Any]:
        day, idx = date.fromisoformat(end_date), self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "usaspending"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "usaspending"})
            raise SourceFetchError("simulated usaspending outage", reason_code="provider_error")
        if idx >= 0 and self.faults.has_rate_limit(idx, "usaspending"):
            self.injected_faults.append({"session": end_date, "kind": "partial_rate_limit", "target": "usaspending"})
            raise SourceFetchError("simulated usaspending HTTP 429 burst", reason_code="http_error", http_status=429)
        if idx >= 0 and self.faults.has_http200_malformed(idx, "usaspending"):
            self._raise_http200_malformed("usaspending", end_date)
        return self.market.usaspending_by_session.get(day, _build_usaspending_payload(day, []))

    def fetch_cftc_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day, idx = date.fromisoformat(end_date), self._session_idx(end_date)
        if idx >= 0 and self.faults.is_source_down(idx, "cftc"):
            self.injected_faults.append({"session": end_date, "kind": "tier2_outage", "target": "cftc"})
            raise SourceFetchError("simulated cftc single-source outage", reason_code="provider_error")
        if idx >= 0 and self.faults.has_http200_malformed(idx, "cftc"):
            self._raise_http200_malformed("cftc", end_date)
        return self.market.cftc_by_session.get(day, {"coverage": {"complete": True, "status": "ok"}})

    def fetch_noaa_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        day, idx = date.fromisoformat(end_date), self._session_idx(end_date)
        payload = dict(self.market.ag_by_session.get(day, {}).get("noaa", {"off_season_skipped": True}))
        if idx >= 0 and self.faults.has_kind(idx, "noaa_volatile_retry") and not payload.get("off_season_skipped"):
            attempt = self._noaa_attempt_counts.get(end_date, 0) + 1
            self._noaa_attempt_counts[end_date] = attempt
            ts = (self.clock.utc_now() + timedelta(seconds=attempt * 17)).isoformat()
            payload["coverage"] = {
                "complete": True,
                "status": "ok",
                "files": [
                    {
                        "year": day.year,
                        "acquired_at": ts,
                        "acquisition_started_at": ts,
                        "acquisition_completed_at": ts,
                        "cache_hit": "miss" if attempt == 1 else "daily",
                    }
                ],
            }
        return payload

    def fetch_drought_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        return self.market.ag_by_session.get(date.fromisoformat(end_date), {}).get("drought_monitor", {})

    def fetch_usda_data(self, end_date: str, vintage: str | None = None) -> dict[str, Any]:
        _ = vintage
        return self.market.ag_by_session.get(date.fromisoformat(end_date), {}).get("usda", {})


class VirtualGeminiTransport:
    """Deterministic Gemini 4 HTTP mock exercising thought parts, structured JSON, and 503 retry."""

    def __init__(self, *, seed: int = 2026) -> None:
        self.seed = seed
        self.calls = 0
        self.retries_injected = 0
        self.fenced_responses = 0
        self._inject_retry_next = False
        self._inject_fenced_next = False

    def arm_retry_and_fenced_fault(self) -> None:
        self._inject_retry_next = True
        self._inject_fenced_next = True

    def _build_body(self, system: str, prompt: str) -> str:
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
                if key not in seen:
                    entry = {"ticker": ticker, "direction": direction, "confidence": 0.78, "rationale": f"Grounded catalyst on {ticker}", "contributing_strategies": [strat], "regime_alignment": "aligned"}
                    seen[key] = entry
                    recs.append(entry)
                elif strat not in seen[key]["contributing_strategies"]:
                    seen[key]["contributing_strategies"].append(strat)
                    seen[key]["confidence"] = 0.88
            return json.dumps(recs[:4], sort_keys=True)

        digest = int(hashlib.sha256(f"{self.seed}:{prompt[:200]}".encode()).hexdigest()[:8], 16)
        conviction = round(0.68 + (digest % 22) / 100.0, 2)
        if "agricultural supply disruption" in system.lower():
            return json.dumps({"direction": "long", "score": conviction, "reasoning": "Drought and crop decline support ag supply tightness."}, sort_keys=True)
        if "supply chain disruption" in system.lower():
            sc_direction = "long" if (digest % 2 == 0) else "short"
            if sc_direction == "long":
                return json.dumps(
                    {
                        "direction": "long",
                        "conviction": conviction,
                        "primary_impact": "Competitor bottleneck lifts domestic pricing power.",
                        "secondary_impacts": [],
                        "duration_estimate": "4-6 weeks",
                        "rationale": "Verified supplier disruption benefits resilient producer.",
                    },
                    sort_keys=True,
                )
            return json.dumps(
                {
                    "direction": "short",
                    "conviction": conviction,
                    "primary_impact": "Component backlog pressures margins.",
                    "secondary_impacts": [],
                    "duration_estimate": "4-6 weeks",
                    "rationale": "Verified supplier bottleneck.",
                },
                sort_keys=True,
            )
        return json.dumps({"direction": "long", "conviction": conviction, "tone_assessment": "Constructive guidance.", "guidance_changes": ["Raised annual outlook"], "red_flags": [], "rationale": "Positive EPS beat.", "evidence_claim": "Company beat EPS above consensus."}, sort_keys=True)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self._inject_retry_next:
            self._inject_retry_next = False
            self.retries_injected += 1
            return httpx.Response(503, json={"error": {"message": "simulated transient 503"}})

        payload = json.loads(request.content.decode("utf-8"))
        gen_cfg = payload.get("generationConfig") or {}
        if int(gen_cfg.get("maxOutputTokens") or 0) < 65535 or not (gen_cfg.get("thinkingConfig") or {}).get("thinkingLevel"):
            return httpx.Response(400, json={"error": {"message": "invalid Gemini 4 generationConfig"}})

        sys_text = "".join(str(p.get("text", "")) for p in ((payload.get("systemInstruction") or {}).get("parts") or []) if isinstance(p, dict))
        contents = payload.get("contents") or []
        prompt_text = "".join(str(p.get("text", "")) for p in (contents[0].get("parts") or []) if isinstance(p, dict)) if contents and isinstance(contents[0], dict) else ""
        body_text = self._build_body(sys_text, prompt_text)
        if self._inject_fenced_next:
            self._inject_fenced_next = False
            self.fenced_responses += 1
            body_text = f"```json\n{body_text}\n```"

        model_name = request.url.path.rsplit("/models/", 1)[-1].split(":", 1)[0]
        return httpx.Response(
            200,
            json={
                "modelVersion": f"{model_name}-virtual-2026",
                "responseId": f"virt-{self.seed}-{self.calls}",
                "candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"thought": True, "text": "Evaluating structured economic evidence."}, {"text": body_text}]}}],
            },
        )

    @contextmanager
    def patch(self):
        client = httpx.Client(transport=httpx.MockTransport(self.handle_request))
        try:
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"GEMINI_API_KEY": "virtual-gemini-test-key"}))
                stack.enter_context(patch("tradingagents.strategies.data_sources.llm_utils.get_http_client", return_value=client))
                stack.enter_context(patch("tradingagents.strategies.data_sources.llm_utils.model_backoff", lambda *_a, **_kw: None))
                yield self
        finally:
            client.close()


@dataclass(frozen=True)
class SoakConfig:
    """Configuration for one deterministic long-haul soak run."""

    seed: int = 2026
    sessions: int = 252
    layout: str = "matrix"
    use_llm: bool = False
    long_only: bool | None = None
    start_date: date = DEFAULT_START_DATE
    faults: FaultSchedule | None = None
    verify_every_session: bool = True
    check_quick_check_every_session: bool = False
    write_operational_reports: bool = False
    record_manifest_history: bool = True
    reopen_every: int = 50


@dataclass(frozen=True)
class SoakReport:
    """Compact deterministic telemetry summary emitted by a long-haul soak run."""

    seed: int
    layout: str
    use_llm: bool
    sessions_run: int
    last_session: str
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
    reopens_count: int
    regimes_seen: tuple[str, ...]
    replay_db_unchanged: bool
    p0_rollback_verified: bool
    quick_check: str
    violations: tuple[dict[str, str], ...] = field(default_factory=tuple)
    db_path: str = ""
    gen_id: str = "gen_001"
    llm_calls: int = 0
    llm_retries: int = 0
    fills_by_size_tier: dict[str, int] = field(default_factory=dict)
    min_value_rejections_by_size_tier: dict[str, int] = field(default_factory=dict)
    entry_terminal_by_size_tier: dict[str, int] = field(default_factory=dict)
    short_fills: int = 0
    borrow_accruals: int = 0
    flagged_borrow_accruals: int = 0
    short_fills_by_size_tier: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.violations and self.quick_check == "ok"

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, **asdict(self)}


def build_soak_generation_config(layout: str = "matrix", *, long_only: bool | None = None) -> GenerationConfig:
    """Build a typed ``GenerationConfig`` matching production defaults for ``layout``."""
    if layout != "matrix":
        raise ValueError(f"Unsupported soak layout {layout!r}; only 'matrix' is active")
    raw = DEFAULT_GENERATION_CONFIG.to_dict()
    raw["risk_gate"]["global_stop_loss_pct"] = 0.15
    raw["risk_gate"]["long_only"] = False if long_only is None else bool(long_only)
    raw["candidate_analysis_workers"] = 4
    return GenerationConfig.from_dict(raw)


def run_soak(work_dir: Path, cfg: SoakConfig, *, market: SyntheticMarket | None = None) -> SoakReport:
    """Execute a full offline multi-session EventEdge soak and return ``SoakReport``."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    gen_config = build_soak_generation_config(cfg.layout, long_only=cfg.long_only)
    syn_market = market or SyntheticMarket.generate(seed=cfg.seed, session_count=cfg.sessions, start_date=cfg.start_date)
    schedule = cfg.faults if cfg.faults is not None else default_fault_schedule(cfg.sessions, seed=cfg.seed, include_llm_retry=cfg.use_llm)
    clock = VirtualClock()
    clock.advance_to_session(syn_market.sessions[0])

    cfg_path = work_dir / "soak-config.json"
    cfg_path.write_text(gen_config.canonical_json() + "\n", encoding="utf-8")
    mgr = GenerationManager(work_dir)
    with clock.patch():
        gen_info = mgr.start_generation(
            f"long-haul soak layout={cfg.layout} seed={cfg.seed}",
            config_file=cfg_path, git_commit="a" * 40, git_branch="soak",
        )
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME
    cohort_configs: list[CohortConfig] = build_cohorts_for_config(gen_config, state_dir=state_dir, use_llm=cfg.use_llm)
    expected_cohort_names = tuple(c.name for c in cohort_configs)

    price_source = VirtualPriceSource(syn_market, clock, schedule)
    borrow_source = VirtualBorrowSource(syn_market, clock, schedule)
    data_acq = VirtualDataAcquisition(
        gen_config, syn_market, clock, schedule, use_llm=cfg.use_llm, price_source=price_source
    )
    gemini = VirtualGeminiTransport(seed=cfg.seed)
    oracle = SessionOracle(
        slippage_bps=gen_config.paper_ledger.slippage_bps,
        reentry_cooldown_days=gen_config.risk_discipline.reentry_cooldown_days,
        check_quick_check=cfg.check_quick_check_every_session,
    )

    def _new_runner() -> DailyRunner:
        return DailyRunner(
            cohort_configs, gen_config, generation_id=gen_info.gen_id, generation_commit=gen_info.git_commit,
            state_dir=state_dir, price_source=price_source, data_acquisition=data_acq,
            borrow_source=borrow_source,
        )

    session_durations_ms: list[float] = []
    violations: list[InvariantViolation] = []
    replay_db_unchanged = True
    p0_rollback_verified = True
    reopens_count = 0
    t_total0 = time.monotonic()

    with ExitStack() as stack:
        stack.enter_context(clock.patch())
        if cfg.use_llm:
            stack.enter_context(gemini.patch())

        runner = _new_runner()
        try:
            for idx, day in enumerate(syn_market.sessions):
                day_str = day.isoformat()
                # Periodic cold-start DB close/reopen matching production cron starts
                if cfg.reopen_every > 0 and idx > 0 and idx % cfg.reopen_every == 0:
                    runner.close()
                    runner = _new_runner()
                    reopens_count += 1

                price_source.set_current_session(day)
                borrow_source.set_current_session(day)
                if schedule.has_kind(idx, "ibkr_borrow_outage"):
                    data_acq.injected_faults.append({"session": day_str, "kind": "ibkr_borrow_outage", "target": "ibkr_borrow"})
                if schedule.has_kind(idx, "post_midnight_catchup"):
                    clock.set(datetime(day.year, day.month, day.day, 6, 0, tzinfo=UTC) + timedelta(days=1))
                    data_acq.injected_faults.append({"session": day_str, "kind": "post_midnight_catchup", "target": "clock"})
                elif schedule.has_kind(idx, "ex_date_reverse_split_catchup"):
                    clock.set(datetime(day.year, day.month, day.day, 6, 0, tzinfo=UTC) + timedelta(days=1))
                    targets = ",".join(sorted((ev.target or "AAPL").upper() for ev in schedule.active_at(idx, kind="ex_date_reverse_split_catchup")))
                    data_acq.injected_faults.append({"session": day_str, "kind": "ex_date_reverse_split_catchup", "target": targets})
                else:
                    clock.advance_to_session(day)
                if schedule.has_kind(idx, "held_delisting"):
                    data_acq.injected_faults.append({"session": day_str, "kind": "held_delisting", "target": ",".join(sorted(schedule.delisted_held_tickers(idx)))})

                if cfg.use_llm and schedule.has_kind(idx, "llm_malformed_retry"):
                    gemini.arm_retry_and_fenced_fault()
                    data_acq.injected_faults.append({"session": day_str, "kind": "llm_malformed_retry", "target": "gemini"})

                # Mid-P0 simulated crash proving full DB-wide rollback atomicity via normalized_db_state_hash
                if schedule.has_kind(idx, "mid_p0_crash"):
                    target_book = runner.cohorts[-1]
                    crash_phase = schedule.active_at(idx, kind="mid_p0_crash")[0].target or "execute_entries"
                    fired = {"yes": False}

                    def _crash_hook(phase: str) -> None:
                        if phase == crash_phase and not fired["yes"]:
                            fired["yes"] = True
                            raise RuntimeError("simulated_mid_p0_crash")

                    before_hash = normalized_db_state_hash(db_path)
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
                        data_acq.injected_faults.append({"session": day_str, "kind": "mid_p0_crash", "target": crash_phase})
                        after_hash = normalized_db_state_hash(db_path)
                        if not crashed or before_hash != after_hash:
                            p0_rollback_verified = False
                            violations.append(InvariantViolation(day_str, "*", "mid_p0_rollback_atomicity", f"crashed={crashed} hash_changed={before_hash != after_hash}"))
                    finally:
                        target_book.executor._after_phase_mutation = orig_hook

                # Apr-Sep same-day Phase-3/4 crash + retry with mutated volatile NOAA coverage
                if schedule.has_kind(idx, "noaa_volatile_retry"):
                    orig_stage = runner._stage_cohort_in_tx
                    tripped = {"yes": False}

                    def _fail_staging(*args: Any, **kwargs: Any) -> Any:
                        if not tripped["yes"]:
                            tripped["yes"] = True
                            raise RuntimeError("simulated_staging_retry")
                        return orig_stage(*args, **kwargs)

                    runner._stage_cohort_in_tx = _fail_staging  # type: ignore[method-assign]
                    try:
                        try:
                            runner.run_daily(day_str)
                        except RuntimeError as exc:
                            if "simulated_staging_retry" not in str(exc):
                                raise
                        data_acq.injected_faults.append({"session": day_str, "kind": "noaa_volatile_retry", "target": "noaa"})
                    finally:
                        runner._stage_cohort_in_tx = orig_stage  # type: ignore[method-assign]

                t0 = time.perf_counter()
                results = runner.run_daily(day_str)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                session_durations_ms.append(elapsed_ms)

                for cname in expected_cohort_names:
                    cres = results.get(cname) or {}
                    if cres.get("error"):
                        violations.append(InvariantViolation(day_str, cname, "cohort_execution_error", f"invalid_reason={cres.get('invalid_reason')!r}"))

                # Real operational report + history_entry_from_report
                has_usaspending_fault = (
                    schedule.is_source_down(idx, "usaspending")
                    or schedule.has_rate_limit(idx, "usaspending")
                )
                allowed_data_failure_strategies = tuple(
                    sorted(
                        strat
                        for strat, req_sources in STRATEGY_REQUIRED_SOURCES.items()
                        if any(
                            schedule.is_source_down(idx, src)
                            or schedule.has_rate_limit(idx, src)
                            or schedule.has_http200_malformed(idx, src)
                            for src in req_sources
                        )
                    )
                )
                has_degrading_fault = any(
                    schedule.has_kind(idx, k)
                    for k in ("tier2_outage", "partial_rate_limit", "http200_malformed", "candidate_provider_outage")
                )
                need_report_for_oracle = cfg.verify_every_session
                should_write = cfg.write_operational_reports or idx == len(syn_market.sessions) - 1
                rep: dict[str, Any] | None = None
                if cfg.record_manifest_history or should_write or need_report_for_oracle:
                    rep = build_operational_report(work_dir, gen_info.gen_id, day_str, state_dir=state_dir, expected_cohorts=expected_cohort_names)
                    if cfg.record_manifest_history:
                        mgr.record_run_history(gen_info.gen_id, history_entry_from_report(rep, elapsed_s=round(elapsed_ms / 1000.0, 4)))
                    if should_write:
                        write_operational_report(rep, work_dir / "docs" / "reports")

                if cfg.verify_every_session:
                    expected_strategies = tuple(sorted(runner._active_strategy_names))
                    expected_policy_ids = tuple(sorted({book.policy_id for book in runner.cohorts}))
                    epoch_id = (
                        str(rep["epoch_id"])
                        if isinstance(rep, Mapping) and rep.get("epoch_id")
                        else getattr(runner, "_epoch_id", None)
                    )
                    violations.extend(
                        oracle.verify_session(
                            runner.generation_db.shared_connection,
                            day,
                            epoch_id=epoch_id,
                            expected_cohorts=expected_cohort_names,
                            expected_strategies=expected_strategies,
                            expected_policy_ids=expected_policy_ids,
                            require_staging=True,
                            allow_govt_contracts_data_failure=has_usaspending_fault,
                            allowed_data_failure_strategies=allowed_data_failure_strategies,
                            allow_llm_unavailable_data_failure=not cfg.use_llm,
                            allow_committee_degraded=False,
                            operational_report=rep,
                            require_clean_outcome=cfg.use_llm and not has_degrading_fault,
                        )
                    )

                if schedule.has_kind(idx, "idempotent_replay"):
                    before_hashes = sqlite_file_hashes(db_path)
                    replay_res = runner.run_daily(day_str)
                    after_hashes = sqlite_file_hashes(db_path)
                    data_acq.injected_faults.append({"session": day_str, "kind": "idempotent_replay", "target": "all"})
                    all_replayed = all(bool((replay_res.get(c) or {}).get("replayed")) for c in expected_cohort_names)
                    if before_hashes != after_hashes or not all_replayed:
                        replay_db_unchanged = False
                        violations.append(InvariantViolation(day_str, "*", "idempotent_replay_immutability", f"all_replayed={all_replayed} before={before_hashes} after={after_hashes}"))
        finally:
            runner.close()

    elapsed_s = time.monotonic() - t_total0
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        quick_check = str(conn.execute("PRAGMA quick_check").fetchone()[0])
        if quick_check != "ok":
            violations.append(InvariantViolation(syn_market.sessions[-1].isoformat(), "*", "sqlite_quick_check", f"final quick_check={quick_check!r}"))
        total_signals = int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
        total_fills = int(conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0])
        short_fills = int(conn.execute("SELECT COUNT(*) FROM fills WHERE side = 'short'").fetchone()[0])
        borrow_accruals = int(conn.execute("SELECT COUNT(*) FROM borrow_accruals").fetchone()[0])
        flagged_borrow_accruals = int(
            conn.execute("SELECT COUNT(*) FROM borrow_accruals WHERE flagged = 1").fetchone()[0]
        )
        stop_fills = int(conn.execute("SELECT COUNT(*) FROM fills f JOIN order_intents i ON i.intent_id = f.intent_id WHERE i.price_rule = 'resting_stop'").fetchone()[0])
        open_chase_rejections = int(conn.execute("SELECT COUNT(*) FROM order_intents WHERE status = 'rejected' AND terminal_reason LIKE 'max_open_chase_pct%'").fetchone()[0])
        dividends_accrued = int(conn.execute("SELECT COUNT(*) FROM dividend_receivables").fetchone()[0])
        dividends_paid = int(conn.execute("SELECT COUNT(*) FROM dividend_receivables WHERE settled_session IS NOT NULL").fetchone()[0])
        splits_applied = int(conn.execute("SELECT COUNT(*) FROM lot_action_applications a JOIN corporate_actions c ON c.action_id = a.action_id WHERE c.action_type = 'split'").fetchone()[0])
        outcomes_scored = int(conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0])
        late_signals_seen = int(conn.execute("""SELECT COUNT(*) FROM signal_candidate_contexts WHERE payload_json LIKE '%"status":"cutoff-late"%'""").fetchone()[0])
        regimes_seen = tuple(sorted({str(r[0]) for r in conn.execute("SELECT DISTINCT regime_label FROM regime_snapshots")}))
        matrix_tiers = sorted(
            {
                tier
                for cname in expected_cohort_names
                if (tier := _parse_matrix_size_tier(cname)) is not None
            },
            key=_size_tier_sort_key,
        )
        fills_by_size_tier: dict[str, int] = {t: 0 for t in matrix_tiers}
        min_value_rejections_by_size_tier: dict[str, int] = {t: 0 for t in matrix_tiers}
        entry_terminal_by_size_tier: dict[str, int] = {t: 0 for t in matrix_tiers}
        short_fills_by_size_tier: dict[str, int] = {t: 0 for t in matrix_tiers}
        if matrix_tiers:
            for cohort_id, cnt in conn.execute("SELECT cohort_id, COUNT(*) FROM fills GROUP BY cohort_id"):
                tier = _parse_matrix_size_tier(str(cohort_id))
                if tier is not None:
                    fills_by_size_tier[tier] = fills_by_size_tier.get(tier, 0) + int(cnt)
            for cohort_id, cnt in conn.execute("SELECT cohort_id, COUNT(*) FROM fills WHERE side = 'short' GROUP BY cohort_id"):
                tier = _parse_matrix_size_tier(str(cohort_id))
                if tier is not None:
                    short_fills_by_size_tier[tier] = short_fills_by_size_tier.get(tier, 0) + int(cnt)
            for cohort_id, cnt in conn.execute(
                """SELECT cohort_id, COUNT(*) FROM order_intents
                   WHERE status = 'rejected' AND terminal_reason LIKE 'min_position_value:%'
                   GROUP BY cohort_id"""
            ):
                tier = _parse_matrix_size_tier(str(cohort_id))
                if tier is not None:
                    min_value_rejections_by_size_tier[tier] = (
                        min_value_rejections_by_size_tier.get(tier, 0) + int(cnt)
                    )
            for cohort_id, cnt in conn.execute(
                """SELECT cohort_id, COUNT(*) FROM order_intents
                   WHERE side IN ('buy', 'short')
                     AND status IN ('filled', 'rejected', 'cancelled', 'expired')
                   GROUP BY cohort_id"""
            ):
                tier = _parse_matrix_size_tier(str(cohort_id))
                if tier is not None:
                    entry_terminal_by_size_tier[tier] = entry_terminal_by_size_tier.get(tier, 0) + int(cnt)
    finally:
        conn.close()

    sqlite_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_bytes = Path(f"{db_path}-wal").stat().st_size if Path(f"{db_path}-wal").is_file() else 0
    window = min(50, max(1, len(session_durations_ms) // 2))
    first50_p50 = statistics.median(session_durations_ms[:window]) if session_durations_ms else 0.0
    last50_p50 = statistics.median(session_durations_ms[-window:]) if session_durations_ms else 0.0

    return SoakReport(
        seed=cfg.seed, layout=cfg.layout, use_llm=cfg.use_llm,
        sessions_run=len(syn_market.sessions), last_session=syn_market.sessions[-1].isoformat(),
        cohorts_count=len(expected_cohort_names), elapsed_s=round(elapsed_s, 3),
        p50_session_ms=round(_percentile(session_durations_ms, 0.50), 2),
        p95_session_ms=round(_percentile(session_durations_ms, 0.95), 2),
        max_session_ms=round(max(session_durations_ms) if session_durations_ms else 0.0, 2),
        first50_p50_ms=round(first50_p50, 2), last50_p50_ms=round(last50_p50, 2),
        scaling_ratio=round((last50_p50 / first50_p50) if first50_p50 > 0 else 1.0, 3),
        sqlite_bytes=sqlite_bytes, wal_bytes=wal_bytes, total_signals=total_signals,
        total_fills=total_fills, stop_fills=stop_fills, open_chase_rejections=open_chase_rejections,
        dividends_accrued=dividends_accrued, dividends_paid=dividends_paid, splits_applied=splits_applied,
        outcomes_scored=outcomes_scored, late_signals_seen=late_signals_seen,
        faults_injected=len(data_acq.injected_faults), reopens_count=reopens_count,
        regimes_seen=regimes_seen, replay_db_unchanged=replay_db_unchanged,
        p0_rollback_verified=p0_rollback_verified, quick_check=quick_check,
        violations=tuple(v.to_dict() for v in violations), db_path=str(db_path),
        gen_id=gen_info.gen_id, llm_calls=gemini.calls, llm_retries=gemini.retries_injected,
        fills_by_size_tier=fills_by_size_tier,
        min_value_rejections_by_size_tier=min_value_rejections_by_size_tier,
        entry_terminal_by_size_tier=entry_terminal_by_size_tier,
        short_fills=short_fills,
        borrow_accruals=borrow_accruals,
        flagged_borrow_accruals=flagged_borrow_accruals,
        short_fills_by_size_tier=short_fills_by_size_tier,
    )
