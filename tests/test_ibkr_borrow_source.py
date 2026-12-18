"""Comprehensive offline tests for IBKR short-stock borrow-rate feed & DailyRunner TX1/TX2 integration."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import ftplib
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import deny_live_sockets
from tests.fixtures.real_payloads.replay import REAL_PAYLOADS_DIR
from tests.helpers.pipeline_harness import format_ibkr_shortstock_payload
from tests.long_haul import (
    FaultSchedule,
    SyntheticMarket,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualPriceSource,
    build_soak_generation_config,
)
from tradingagents.strategies.config import CohortConfig, GenerationConfig, RiskGateSettings
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.ibkr_borrow_source import (
    BorrowQuote,
    BorrowSnapshot,
    IBKRBorrowSource,
    MAX_BYTES,
    borrow_availability_from_snapshot,
    classify_borrow_failure,
    normalize_ibkr_symbol,
    parse_ibkr_shortstock_usa,
)
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.generation_manager import (
    GENERATION_DB_FILENAME,
    GenerationManager,
)
from tradingagents.strategies.trading_calendar import session_close

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
SAMPLE_PATH = REAL_PAYLOADS_DIR / "ibkr_shortstock_usa_sample.txt"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)
    request_policy._HISTORY.clear()
    yield
    request_policy._HISTORY.clear()


def _wire(bof: str, rows: list[str], *, eof: int | None = None, header: str | None = None) -> str:
    hdr = header or "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|"
    footer = f"#EOF|{len(rows) if eof is None else eof}"
    return "\n".join([bof, hdr, *rows, footer]) + "\n"


def test_parse_real_format_fixture_quotes_normalization_currency_and_na() -> None:
    raw = SAMPLE_PATH.read_text(encoding="utf-8")
    fetched_at = datetime(2026, 12, 18, 21, 30, tzinfo=UTC)
    snap = parse_ibkr_shortstock_usa(raw, fetched_at=fetched_at)

    assert isinstance(snap, BorrowSnapshot)
    assert snap.source == "ibkr-shortstock-usa"
    assert snap.fetched_at == fetched_at
    assert snap.file_timestamp == datetime(2026, 12, 18, 0, 15, 47, tzinfo=ET).astimezone(UTC)

    # >10000000 parsing & standard ETB rate
    aapl = snap.quotes["AAPL"]
    assert aapl == BorrowQuote(
        symbol="AAPL",
        fee_rate=Decimal("0.0025"),
        available=10_000_000,
        rebate_rate=Decimal("0.0388"),
        observed_at=snap.file_timestamp,
    )

    # Space-separated share class normalization: BRK B -> BRK.B, BF B -> BF.B
    assert "BRK.B" in snap.quotes and "BRK B" not in snap.quotes
    assert snap.quotes["BRK.B"].fee_rate == Decimal("0.002872")
    assert snap.quotes["BRK.B"].available == 9_900_000
    assert snap.quotes["BF.B"].fee_rate == Decimal("0.0038")

    # HTB >5% with negative rebate rate
    assert snap.quotes["HTBX"].fee_rate == Decimal("0.1850")
    assert snap.quotes["HTBX"].rebate_rate == Decimal("-0.1437")
    assert snap.quotes["HTBX"].available == 25_000

    # Zero available & NA fee/available rows
    assert snap.quotes["ZAVL"].fee_rate == Decimal("0.0125")
    assert snap.quotes["ZAVL"].available == 0
    assert snap.quotes["NAFE"].fee_rate is None
    assert snap.quotes["NAFE"].rebate_rate is None
    assert snap.quotes["NAFE"].available == 0

    # Non-USD EUR row filtered out
    assert "SAP" not in snap.quotes

    # Availability helper checks <= max_fee_rate AND available > 0 AND fee_rate is not None
    avail = borrow_availability_from_snapshot(
        snap,
        ["AAPL", "BRK.B", "BRK B", "HTBX", "ZAVL", "NAFE", "SAP", "UNKNOWN"],
        max_fee_rate=Decimal("0.05"),
    )
    assert avail == {
        "AAPL": True,
        "BRK.B": True,
        "BRK B": True,
        "HTBX": False,
        "ZAVL": False,
        "NAFE": False,
        "SAP": False,
        "UNKNOWN": False,
    }


def test_parse_exact_dotted_key_wins_over_spaced_and_skips_duplicates_and_malformed() -> None:
    fetched_at = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    bof = "#BOF|2026.12.18|12:00:00"

    # Case 1: Dotted BRK.B appears BEFORE spaced BRK B -> dotted wins, never overwritten
    rows_dotted_first = [
        "BRK.B|USD|BERKSHIRE EXACT|1|ISIN1|3.8000|0.2500|5000000|FIGI1|",
        "BRK B|USD|BERKSHIRE SPACED|2|ISIN2|3.7000|0.9900|1000|FIGI2|",
        "AAPL|USD|APPLE FIRST|3|ISIN3|3.8800|0.2500|1000000|FIGI3|",
        "AAPL|USD|APPLE DUP|3|ISIN3|1.0000|9.9900|100|FIGI3|",
        "NEG|USD|NEGATIVE FEE|4|ISIN4|3.0000|-1.5000|5000|FIGI4|",
        "NANF|USD|NAN FEE|5|ISIN5|3.0000|NaN|5000|FIGI5|",
        "BADAVL|USD|BAD AVAIL|6|ISIN6|3.0000|0.5000|-10|FIGI6|",
        "SHORT|USD|TOO_FEW_COLS",
    ]
    snap1 = parse_ibkr_shortstock_usa(_wire(bof, rows_dotted_first), fetched_at=fetched_at)
    assert snap1.quotes["BRK.B"].fee_rate == Decimal("0.0025")
    assert snap1.quotes["BRK.B"].available == 5_000_000
    assert snap1.quotes["AAPL"].fee_rate == Decimal("0.0025")
    for bad in ("NEG", "NANF", "BADAVL", "SHORT"):
        assert bad not in snap1.quotes

    # Case 2: Spaced BRK B appears BEFORE exact dotted BRK.B -> exact dotted supersedes spaced
    rows_spaced_first = [
        "BRK B|USD|BERKSHIRE SPACED|2|ISIN2|3.7000|0.9900|1000|FIGI2|",
        "BRK.B|USD|BERKSHIRE EXACT|1|ISIN1|3.8000|0.2500|5000000|FIGI1|",
    ]
    snap2 = parse_ibkr_shortstock_usa(_wire(bof, rows_spaced_first), fetched_at=fetched_at)
    assert snap2.quotes["BRK.B"].fee_rate == Decimal("0.0025")
    assert snap2.quotes["BRK.B"].available == 5_000_000
    assert normalize_ibkr_symbol("brk b") == "BRK.B"
    assert normalize_ibkr_symbol("BRK.B") == "BRK.B"


def test_parse_rejects_truncation_stale_future_and_invalid_framing() -> None:
    fetched_at = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    row = "AAPL|USD|APPLE INC|265598|XXXXXXX31005|3.8800|0.2500|>10000000|BBG000B9XRY4|"

    # Truncated: #EOF count mismatches actual rows
    with pytest.raises(ValueError, match="row count mismatch"):
        parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.18|12:00:00", [row], eof=2), fetched_at=fetched_at)

    # Missing #EOF footer (truncated stream)
    with pytest.raises(ValueError, match="#EOF"):
        parse_ibkr_shortstock_usa("#BOF|2026.12.18|12:00:00\n#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n" + row, fetched_at=fetched_at)

    # Stale > max_age (6 days old vs 5d default)
    with pytest.raises(ValueError, match="stale"):
        parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.12|12:00:00", [row]), fetched_at=fetched_at)

    # Future > +15m (13:30 ET = 18:30 UTC vs 18:00 UTC fetched_at)
    with pytest.raises(ValueError, match="future"):
        parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.18|13:30:00", [row]), fetched_at=fetched_at)

    # Within +15m skew (13:10 ET = 18:10 UTC) is accepted
    ok_skew = parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.18|13:10:00", [row]), fetched_at=fetched_at)
    assert "AAPL" in ok_skew.quotes

    # Invalid #SYM header
    with pytest.raises(ValueError, match="#SYM"):
        parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.18|12:00:00", [row], header="#BAD|CUR|FEERATE|"), fetched_at=fetched_at)

    # Naive fetched_at rejected
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_ibkr_shortstock_usa(_wire("#BOF|2026.12.18|12:00:00", [row]), fetched_at=datetime(2026, 12, 18, 18, 0))


def test_ibkr_source_max_bytes_cap_retries_and_empty_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(request_policy.time, "sleep", lambda _s: None)
    now_utc = datetime(2026, 12, 18, 18, 0, tzinfo=UTC)
    valid_bytes = format_ibkr_shortstock_payload(now_utc).encode("utf-8")

    # 1. MAX_BYTES cap enforced inside retrbinary callback (no retry, closes cleanly without quit hang)
    events: list[str] = []

    class _OversizeFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            events.append("connect")
            return "220"

        def login(self, user: str = "", passwd: str = "") -> str:
            return "230"

        def set_pasv(self, val: bool) -> None:
            assert val is True

        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> str:
            callback(b"A" * 1024)
            callback(b"B" * 1024)
            return "226"

        def quit(self) -> str:
            events.append("quit")
            return "221"

        def close(self) -> None:
            events.append("close")

    monkeypatch.setattr(ftplib, "FTP", _OversizeFTP)
    src_cap = IBKRBorrowSource(max_bytes=1500)
    with pytest.raises(SourceFetchError) as exc_info:
        src_cap.fetch_snapshot(now=now_utc)
    assert exc_info.value.reason_code == "invalid_response"
    assert events == ["connect", "close"], "MAX_BYTES abort must not retry or hang on quit()"

    # 2. Transient ftplib.error_temp retries via provider_call and recovers on attempt 2
    attempts = [0]

    class _FlakyFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            attempts[0] += 1
            if attempts[0] == 1:
                raise ftplib.error_temp("421 temporary overload")
            return "220"

        def login(self, user: str = "", passwd: str = "") -> str:
            return "230"

        def set_pasv(self, val: bool) -> None:
            del val

        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> str:
            callback(valid_bytes)
            return "226"

        def quit(self) -> str:
            return "221"

        def close(self) -> None:
            return None

    monkeypatch.setattr(ftplib, "FTP", _FlakyFTP)
    src = IBKRBorrowSource()
    assert src.MAX_BYTES == MAX_BYTES == 16 * 1024 * 1024
    assert src.get_borrow_rates([]) == {}
    assert src.get_borrow_availability([], max_fee_rate=Decimal("0.05")) == {}
    assert attempts[0] == 0, "Empty ticker calls must not trigger FTP"

    rates = src.get_borrow_rates(["AAPL", "BRK.B", "NAFE", "MISSING"], now=now_utc)
    assert attempts[0] == 2
    assert rates == {
        "AAPL": Decimal("0.0025"),
        "BRK.B": Decimal("0.002872"),
        "NAFE": None,
        "MISSING": None,
    }

    # 3. Permanent ftplib.error_perm fails fast without retrying
    perm_attempts = [0]

    class _PermFailFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            perm_attempts[0] += 1
            raise ftplib.error_perm("530 login incorrect")

        def close(self) -> None:
            return None

    monkeypatch.setattr(ftplib, "FTP", _PermFailFTP)
    with pytest.raises(SourceFetchError) as perm_exc:
        src.fetch_snapshot(now=now_utc)
    assert perm_exc.value.reason_code == "provider_error"
    assert perm_attempts[0] == 1


def test_daily_runner_tx1_and_tx2_borrow_lifecycle_outage_zero_avail_and_slot_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end 4-session DailyRunner test covering TX1/TX2 borrow caching, 0-avail, HTB, & FTP outage."""
    monkeypatch.setattr(request_policy.time, "sleep", lambda _s: None)
    market = SyntheticMarket.generate(seed=2026, session_count=30, start_date=date(2026, 6, 15))
    sessions = market.sessions

    # Build controlled transcripts per session (deterministic analyzer returns conviction=0.85):
    # S0: DE (short, ETB), BA (short, HTB 18.5% -> rejected pre-staging), CAT (short, ETB on S0, 0-avail on S1), AAPL (long)
    # S1: TX1 fills DE short & AAPL long, rejects CAT short (0-avail on S1 without P0 abort!). S1 TX2 emits NVDA (short, ETB) + MSFT (long).
    # S2 (IBKR FTP OUTAGE!):
    #   TX1: open short DE accrues 0.30 fallback (flagged=1), due short NVDA safely rejects borrow_unavailable without P0 abort, MSFT long fills!
    #   TX2: AMZN (short) rejected BEFORE staging (borrow_unavailable) while ACN (long) stages cleanly!
    # S3 (IBKR FTP RECOVERED!):
    #   TX1: open short DE accrues real 0.0035 IBKR borrow (flagged=0), ACN long fills!
    for day in sessions[:6]:
        market.finnhub_by_session[day] = {
            "transcripts": [],
            "earnings_calendar": [],
            "disruption_news": [],
            "supply_chains": {},
            "coverage": {"complete": True, "status": "ok"},
        }
        market.usaspending_by_session[day] = {
            "data": {"contracts": [], "coverage": {"complete": True, "returned": 0, "issuer_attribution": {"complete": True, "unresolved": 0, "lookup_failures": 0}}},
            "coverage": {"complete": True, "returned": 0, "issuer_attribution": {"complete": True, "unresolved": 0, "lookup_failures": 0}},
        }
        market.cftc_by_session[day] = {"coverage": {"complete": True, "status": "ok"}}
        market.ag_by_session[day] = {
            "noaa": {"off_season_skipped": True, "coverage": {"complete": True, "status": "off_season_skipped"}},
            "drought_monitor": {"report_date": day.isoformat(), "composite_score": 0.1, "states": {"IA": 0.1}, "coverage": {"complete": True, "status": "ok"}},
            "usda": {"crop_progress": {}, "coverage": {"complete": True, "status": "ok"}},
        }

    dir_by_sym: dict[str, str] = {}

    def _add_earn(sess_idx: int, sym: str, eps_act: float, eps_est: float, yr: int) -> None:
        day = sessions[sess_idx]
        obs_ts = (session_close(day).astimezone(UTC) - timedelta(hours=1)).isoformat()
        dir_by_sym[sym] = "short" if eps_act < eps_est else "long"
        market.finnhub_by_session[day]["transcripts"].append(
            {
                "symbol": sym,
                "year": yr,
                "quarter": 2,
                "date": day.isoformat(),
                "hour": "bmo",
                "epsActual": eps_act,
                "epsEstimate": eps_est,
                "revenueActual": 20_000_000_000,
                "transcript_text": f"{sym} quarterly earnings report on {day.isoformat()}.",
                "text_source": "earnings_news",
                "news_count": 2,
                "published_at": obs_ts,
                "observed_at": obs_ts,
            }
        )

    _add_earn(0, "DE", 1.50, 2.00, 20261)    # short ETB
    _add_earn(0, "BA", 1.50, 2.00, 20262)    # short HTB >5% -> rejected BEFORE staging
    _add_earn(0, "CAT", 1.50, 2.00, 20263)   # short ETB on S0, flipped to AVAILABLE=0 on S1
    _add_earn(0, "AAPL", 2.50, 2.00, 20264)  # long
    _add_earn(1, "NVDA", 1.50, 2.00, 20265)  # short staged S1, due on S2 (IBKR outage!)
    _add_earn(1, "MSFT", 2.50, 2.00, 20266)  # long staged S1, due on S2
    _add_earn(2, "AMZN", 1.50, 2.00, 20267)  # short on S2 (IBKR outage!) -> rejected pre-staging
    _add_earn(2, "ACN", 2.50, 2.00, 20268)   # long on S2 (IBKR outage!) -> stages & fills cleanly

    gen_cfg = replace(
        build_soak_generation_config("matrix", long_only=False),
        enabled_strategies=("earnings_call",),
        risk_gate=replace(build_soak_generation_config("matrix", long_only=False).risk_gate, per_strategy_max=5),
    )
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")

    clock = VirtualClock()
    clock.advance_to_session(sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation("ibkr borrow tx1 tx2", config_file=cfg_path, git_commit="d" * 40, git_branch="test")
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME

    class _DeterministicEarningsAnalyzer:
        def analyze_earnings_call(self, text: str, ticker: str, **_kw: Any) -> AnalysisResult:
            del text
            direction = dir_by_sym.get(ticker, "long")
            return AnalysisResult(
                payload={
                    "direction": direction,
                    "conviction": 0.85,
                    "rationale": f"Deterministic {direction} earnings thesis for {ticker}.",
                    "evidence_claim": f"Verified {direction} EPS surprise for {ticker}.",
                }
            )

    # One $5k long-only book + one $50k short-eligible book
    cohorts = [
        CohortConfig("horizon_3m_size_5k", str(state_dir / "c5k"), "3m", "5k", use_llm=True, committee_mode="formula"),
        CohortConfig("horizon_3m_size_50k", str(state_dir / "c50k"), "3m", "50k", use_llm=True, committee_mode="formula"),
    ]
    price_source = VirtualPriceSource(market, clock, FaultSchedule())
    data_acq = VirtualDataAcquisition(gen_cfg, market, clock, FaultSchedule(), use_llm=True, price_source=price_source)

    ftp_state: dict[str, Any] = {"idx": 0, "calls_by_session": {}}

    class _LifecycleIBKRFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            del host, port, timeout
            idx = ftp_state["idx"]
            ftp_state["calls_by_session"][idx] = ftp_state["calls_by_session"].get(idx, 0) + 1
            if idx == 2:
                raise ftplib.error_temp("421 simulated IBKR FTP outage")
            return "220"

        def login(self, user: str = "", passwd: str = "") -> str:
            return "230"

        def set_pasv(self, val: bool) -> None:
            del val

        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> str:
            idx = ftp_state["idx"]
            overrides: dict[str, tuple[str, str]] = {
                "DE": ("0.3500", "3500000"),
                "BA": ("18.5000", "25000"),
                "CAT": ("0.3000", "0" if idx == 1 else "5000000"),
                "NVDA": ("0.2500", ">10000000"),
            }
            callback(format_ibkr_shortstock_payload(clock.utc_now(), overrides=overrides).encode("utf-8"))
            return "226"

        def quit(self) -> str:
            return "221"

        def close(self) -> None:
            return None

    monkeypatch.setattr(ftplib, "FTP", _LifecycleIBKRFTP)

    runner = DailyRunner(
        cohorts,
        gen_cfg,
        generation_id=gen_info.gen_id,
        generation_commit=gen_info.git_commit,
        state_dir=state_dir,
        price_source=price_source,
        data_acquisition=data_acq,
        analyzer=_DeterministicEarningsAnalyzer(),
        borrow_source=IBKRBorrowSource(),
    )
    try:
        with clock.patch():
            for idx in range(4):
                ftp_state["idx"] = idx
                clock.advance_to_session(sessions[idx], minutes_after_close=30)
                res = runner.run_daily(sessions[idx].isoformat())
                assert all(r["execution_valid"] is True and r["staging_valid"] is True and not r["error"] for r in res.values()), (idx, res)
    finally:
        runner.close()

    # Session caching: S0 (TX2 only) = 1 call, S1 (TX1 + TX2 shared!) = 1 call, S3 (TX1 only) = 1 call!
    assert ftp_state["calls_by_session"][0] == 1
    assert ftp_state["calls_by_session"][1] == 1, "TX1 and TX2 in the same session must share 1 cached IBKR snapshot"
    assert ftp_state["calls_by_session"][3] == 1

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        # $5k stayed strictly long-only across all 4 sessions
        assert conn.execute("SELECT COUNT(*) FROM order_intents WHERE cohort_id = 'horizon_3m_size_5k' AND side = 'short'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM fills WHERE cohort_id = 'horizon_3m_size_5k' AND side = 'buy'").fetchone()[0] >= 3

        # $50k: S0 HTB BA rejected pre-staging (0 short intents on BA), DE & CAT staged
        ba_shorts = conn.execute(
            """SELECT COUNT(*) FROM order_intents o
               JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE o.cohort_id = 'horizon_3m_size_50k' AND o.side = 'short' AND s.ticker = 'BA'"""
        ).fetchone()[0]
        assert ba_shorts == 0
        s0_dec = json.loads(
            conn.execute(
                "SELECT payload_json FROM committee_decisions WHERE cohort_id = 'horizon_3m_size_50k' AND session = ?",
                (sessions[0].isoformat(),),
            ).fetchone()[0]
        )
        assert any(
            d["ticker"] == "BA" and d["decision"] == "rejected" and d["reason"] == "borrow_unavailable"
            for d in s0_dec["policy_decisions"]
        )

        # $50k: S1 fills DE short, rejects CAT short (AVAILABLE=0 on S1) without P0 abort!
        de_fill = conn.execute(
            """SELECT f.side, f.session FROM fills f
               JOIN intent_signals isig ON isig.intent_id = f.intent_id AND isig.cohort_id = f.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE f.cohort_id = 'horizon_3m_size_50k' AND s.ticker = 'DE'"""
        ).fetchone()
        assert de_fill == ("short", sessions[1].isoformat())
        cat_status = conn.execute(
            """SELECT o.status, o.terminal_reason FROM order_intents o
               JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE o.cohort_id = 'horizon_3m_size_50k' AND o.side = 'short' AND s.ticker = 'CAT'"""
        ).fetchone()
        assert cat_status is not None and cat_status[0] == "rejected" and "borrow_unavailable" in str(cat_status[1])

        # $50k: S2 (IBKR FTP outage) -> DE accrues 0.30 fallback (flagged=1), due NVDA short rejected safely,
        # MSFT long filled, new AMZN short rejected BEFORE staging, ACN long staged & filled on S3!
        s2_borrow = conn.execute(
            "SELECT annual_rate, flagged FROM borrow_accruals WHERE cohort_id = 'horizon_3m_size_50k' AND session = ?",
            (sessions[2].isoformat(),),
        ).fetchone()
        assert s2_borrow == ("0.30", 1)
        nvda_status = conn.execute(
            """SELECT o.status, o.terminal_reason FROM order_intents o
               JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE o.cohort_id = 'horizon_3m_size_50k' AND o.side = 'short' AND s.ticker = 'NVDA'"""
        ).fetchone()
        assert nvda_status is not None and nvda_status[0] == "rejected" and "borrow_unavailable" in str(nvda_status[1])
        amzn_shorts = conn.execute(
            """SELECT COUNT(*) FROM order_intents o
               JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE o.cohort_id = 'horizon_3m_size_50k' AND o.side = 'short' AND s.ticker = 'AMZN'"""
        ).fetchone()[0]
        assert amzn_shorts == 0
        acn_fill = conn.execute(
            """SELECT f.side, f.session FROM fills f
               JOIN intent_signals isig ON isig.intent_id = f.intent_id AND isig.cohort_id = f.cohort_id
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE f.cohort_id = 'horizon_3m_size_50k' AND s.ticker = 'ACN'"""
        ).fetchone()
        assert acn_fill == ("buy", sessions[3].isoformat())

        # $50k: S3 (recovered FTP) -> DE accrues real 0.0035 IBKR borrow (flagged=0)!
        s3_borrow = conn.execute(
            "SELECT annual_rate, flagged FROM borrow_accruals WHERE cohort_id = 'horizon_3m_size_50k' AND session = ?",
            (sessions[3].isoformat(),),
        ).fetchone()
        assert s3_borrow == ("0.0035", 0)
        assert conn.execute("SELECT status FROM metric_epochs").fetchone()[0] == "open"
    finally:
        conn.close()


def test_long_only_run_makes_zero_ibkr_ftp_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When all cohorts are long-only (or no short lots/candidates exist), IBKR FTP is never called."""
    market = SyntheticMarket.generate(seed=2026, session_count=3, start_date=date(2026, 6, 15))
    sessions = market.sessions
    gen_cfg = replace(
        build_soak_generation_config("matrix", long_only=True),
        enabled_strategies=("earnings_call",),
    )
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")

    clock = VirtualClock()
    clock.advance_to_session(sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation("long-only zero ftp", config_file=cfg_path, git_commit="e" * 40, git_branch="test")
    state_dir = Path(gen_info.state_dir)
    cohorts = [
        CohortConfig("horizon_3m_size_5k", str(state_dir / "c5k"), "3m", "5k", use_llm=False, committee_mode="formula"),
        CohortConfig("horizon_3m_size_50k", str(state_dir / "c50k"), "3m", "50k", use_llm=False, committee_mode="formula"),
    ]
    price_source = VirtualPriceSource(market, clock, FaultSchedule())
    data_acq = VirtualDataAcquisition(gen_cfg, market, clock, FaultSchedule(), use_llm=False, price_source=price_source)

    def _forbid_ftp(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("IBKR FTP must not be called when no shorts are eligible or open")

    monkeypatch.setattr(ftplib, "FTP", _forbid_ftp)
    runner = DailyRunner(
        cohorts,
        gen_cfg,
        generation_id=gen_info.gen_id,
        generation_commit=gen_info.git_commit,
        state_dir=state_dir,
        price_source=price_source,
        data_acquisition=data_acq,
        borrow_source=IBKRBorrowSource(),
    )
    try:
        with clock.patch():
            for s in sessions[:2]:
                clock.advance_to_session(s, minutes_after_close=30)
                res = runner.run_daily(s.isoformat())
                assert all(r["execution_valid"] and r["staging_valid"] and not r["error"] for r in res.values())
    finally:
        runner.close()


# ===========================================================================
# Round-2 EGM Audit Regression Tests (P1 #1, P1 #2, P1 #4, M1, M2, M3, M4)
# ===========================================================================


def test_m1_strict_rate_and_available_grammar_and_canonical_zero() -> None:
    """M1: reject scientific notation, underscores, and >18-digit AVAILABLE; canonicalize -0.0000 to +0."""
    now = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    payload = "\n".join(
        [
            "#BOF|2026.12.18|00:15:47",
            "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|",
            "SCI|USD|SCIENTIFIC|1|US1|3.0000|1e30|1000|F1|",
            "UNDSC|USD|UNDERSCORE|2|US2|3.0000|1_000|1000|F2|",
            "BIGAV|USD|HUGE AVAIL|3|US3|3.0000|0.2500|1234567890123456789|F3|",
            "NEGZ|USD|NEG ZERO|4|US4|-0.0000|-0.0000|1000|F4|",
            "GOOD|USD|GOOD CORP|5|US5|3.8800|0.2500|>10000000|F5|",
            "#EOF|5",
        ]
    )
    snap = parse_ibkr_shortstock_usa(payload, fetched_at=now)
    assert "SCI" not in snap.quotes
    assert "UNDSC" not in snap.quotes
    assert "BIGAV" not in snap.quotes
    assert snap.quotes["GOOD"].fee_rate == Decimal("0.0025")
    negz = snap.quotes["NEGZ"]
    assert negz.fee_rate == Decimal("0") and not negz.fee_rate.is_signed()
    assert negz.rebate_rate == Decimal("0") and not negz.rebate_rate.is_signed()

    # re.ASCII rejects non-ASCII Unicode digits (e.g., Arabic-Indic ٣) and __init__ guards invalid timeout/max_bytes.
    unicode_digits_payload = "\n".join(
        [
            "#BOF|2026.12.18|00:15:47",
            "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|",
            "ARAB|USD|UNICODE DIGIT|1|US1|3.0000|0.\u0663500|1000|F1|",
            "GOOD|USD|GOOD CORP|2|US2|3.8800|0.2500|>10000000|F2|",
            "#EOF|2",
        ]
    )
    snap_ascii = parse_ibkr_shortstock_usa(unicode_digits_payload, fetched_at=now)
    assert "ARAB" not in snap_ascii.quotes and "GOOD" in snap_ascii.quotes
    for bad_timeout in (0.0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout"):
            IBKRBorrowSource(timeout=bad_timeout)  # type: ignore[arg-type]
    for bad_max_bytes in (0, -100, True):
        with pytest.raises(ValueError, match="max_bytes"):
            IBKRBorrowSource(max_bytes=bad_max_bytes)  # type: ignore[arg-type]


def test_m2_line_splitting_empty_snapshots_dst_fold_and_hyphen_share_class() -> None:
    """M2: Unicode separators inside NAME stay intact, empty snapshots fail closed, DST fold disambiguates, BRK-B works."""
    now = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)

    # 1. Unicode line separator (\u2028) and NEL (\x85) inside NAME must NOT split data rows.
    unicode_payload = "\r\n".join(
        [
            "\ufeff#BOF|2026.12.18|00:15:47",
            "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|",
            "BRK B|USD|BERKSHIRE\u2028HATHAWAY\x85CLASS B|1|US1|3.8428|0.2872|9900000|F1|",
            "#EOF|1",
        ]
    )
    snap = parse_ibkr_shortstock_usa(unicode_payload, fetched_at=now)
    assert "BRK.B" in snap.quotes
    # Hyphenated share-class lookup (SEC company_tickers.json style) resolves BRK.B.
    assert normalize_ibkr_symbol("BRK-B") == "BRK.B"
    assert normalize_ibkr_symbol("bf-b") == "BF.B"
    avail = borrow_availability_from_snapshot(snap, ["BRK-B", "BRK B", "BRK.B"], max_fee_rate=Decimal("0.05"))
    assert avail == {"BRK-B": True, "BRK B": True, "BRK.B": True}

    # 2. Empty snapshots (#EOF|0 or zero valid USD quotes) fail closed.
    empty_eof0 = "#BOF|2026.12.18|00:15:47\n#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n#EOF|0\n"
    with pytest.raises(ValueError, match="zero rows"):
        parse_ibkr_shortstock_usa(empty_eof0, fetched_at=now)

    only_eur = (
        "#BOF|2026.12.18|00:15:47\n"
        "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n"
        "SAP|EUR|SAP SE|1|DE1|1.0000|0.2500|1000|F1|\n"
        "#EOF|1\n"
    )
    with pytest.raises(ValueError, match="no valid USD quotes"):
        parse_ibkr_shortstock_usa(only_eur, fetched_at=now)

    # 3. DST fall-back disambiguation (2026-11-01 01:30:00 ET occurs twice: 05:30Z EDT fold=0 and 06:30Z EST fold=1).
    dst_payload = (
        "#BOF|2026.11.01|01:30:00\n"
        "#SYM|CUR|NAME|CON|ISIN|REBATERATE|FEERATE|AVAILABLE|FIGI|\n"
        "AAPL|USD|APPLE INC|1|US1|3.8800|0.2500|>10000000|F1|\n"
        "#EOF|1\n"
    )
    snap_edt = parse_ibkr_shortstock_usa(dst_payload, fetched_at=datetime(2026, 11, 1, 5, 35, tzinfo=timezone.utc))
    assert snap_edt.file_timestamp == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)

    snap_est = parse_ibkr_shortstock_usa(dst_payload, fetched_at=datetime(2026, 11, 1, 6, 35, tzinfo=timezone.utc))
    assert snap_est.file_timestamp == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)

    # Truly future timestamp during fall-back still fails closed.
    dst_future = dst_payload.replace("01:30:00", "01:55:00")
    with pytest.raises(ValueError, match="future"):
        parse_ibkr_shortstock_usa(dst_future, fetched_at=datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))


def test_p1_4_real_ftp_phase_timeouts_quit_cap_and_truncation_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #4: real ftplib.FTP path tightens per-phase & per-chunk timeouts, caps/skips quit(), retries truncation."""
    now = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)
    valid_bytes = format_ibkr_shortstock_payload(now).encode("utf-8")
    truncated_bytes = valid_bytes[: len(valid_bytes) // 2]

    # 1. Subclass ftplib.FTP to exercise the real transfercmd/conn.recv/voidresp/quit tightening path.
    trace: dict[str, Any] = {
        "sock_timeouts": [],
        "conn_timeouts": [],
        "voidcmds": [],
        "voidresp_called": False,
        "quit_called": False,
        "close_called": False,
    }

    class _FakeSock:
        def settimeout(self, t: float) -> None:
            trace["sock_timeouts"].append(t)

    class _FakeDataConn:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = iter(chunks)

        def __enter__(self) -> _FakeDataConn:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def settimeout(self, t: float) -> None:
            trace["conn_timeouts"].append(t)

        def recv(self, _bufsize: int) -> bytes:
            return next(self._chunks, b"")

    class _MockRealFTP(ftplib.FTP):
        def __init__(self) -> None:
            super().__init__()
            self.sock = None

        def connect(self, host: str = "", port: int = 0, timeout: float = -999, source_address=None) -> str:
            del host, port, source_address
            self.timeout = timeout
            self.sock = _FakeSock()
            return "220 ok"

        def login(self, user: str = "", passwd: str = "", acct: str = "") -> str:
            del user, passwd, acct
            return "230 ok"

        def voidcmd(self, cmd: str) -> str:
            trace["voidcmds"].append(cmd)
            return "200 ok"

        def transfercmd(self, cmd: str, rest=None) -> Any:
            del rest
            assert cmd == "RETR usa.txt"
            mid = len(valid_bytes) // 2
            return _FakeDataConn([valid_bytes[:mid], valid_bytes[mid:]])

        def voidresp(self) -> str:
            trace["voidresp_called"] = True
            return "226 complete"

        def quit(self) -> str:
            trace["quit_called"] = True
            return "221 bye"

        def close(self) -> None:
            trace["close_called"] = True

    src = IBKRBorrowSource(timeout=15.0, ftp_factory=_MockRealFTP)
    with request_policy.provider_budget("ibkr_borrow", time.monotonic() + 20.0, max_attempts=1):
        snap = src.fetch_snapshot(now=now)
    assert "AAPL" in snap.quotes
    assert trace["voidcmds"] == ["TYPE I"]
    assert trace["voidresp_called"] is True
    assert trace["quit_called"] is True
    assert trace["close_called"] is True
    # Multiple control socket tightenings (pre-login, pre-TYPE I, pre-transfercmd, pre-voidresp, pre-quit)
    # and the final pre-quit timeout must be capped at <= 1.0s!
    assert len(trace["sock_timeouts"]) >= 5
    assert trace["sock_timeouts"][-1] <= 1.0
    assert len(trace["conn_timeouts"]) == 3  # 2 data chunks + 1 EOF recv

    # 2. Skip quit() when remaining budget < 0.5s, while still closing socket immediately.
    trace["quit_called"] = False
    trace["close_called"] = False
    fake_clock = [0.0]

    def _clock() -> float:
        return fake_clock[0]

    class _ShortBudgetFTP(_MockRealFTP):
        def voidresp(self) -> str:
            fake_clock[0] = 9.75  # only 0.25s left (< 0.5s quit threshold)
            return super().voidresp()

    src_short = IBKRBorrowSource(timeout=15.0, ftp_factory=_ShortBudgetFTP)
    with request_policy.provider_budget("ibkr_borrow", 10.0, max_attempts=1, clock=_clock, sleep=lambda _s: None):
        snap_short = src_short.fetch_snapshot(now=now)
    assert "AAPL" in snap_short.quotes
    assert trace["quit_called"] is False
    assert trace["close_called"] is True

    # 3. Transient #EOF truncation retries inside provider_call and recovers on attempt 2,
    #    whereas stale/schema ValueError fails immediately on attempt 1 without retry!
    trunc_attempts = {"n": 0}

    class _TruncThenGoodFTP:
        def connect(self, *_a: Any, **_kw: Any) -> str:
            return "220"

        def login(self, *_a: Any, **_kw: Any) -> str:
            return "230"

        def set_pasv(self, _v: bool) -> None:
            return None

        def retrbinary(self, _cmd: str, cb: Any) -> str:
            trunc_attempts["n"] += 1
            cb(truncated_bytes if trunc_attempts["n"] == 1 else valid_bytes)
            return "226"

        def quit(self) -> str:
            return "221"

        def close(self) -> None:
            return None

    src_retry = IBKRBorrowSource(ftp_factory=_TruncThenGoodFTP)
    with request_policy.provider_budget("ibkr_borrow", time.monotonic() + 10.0, max_attempts=2, sleep=lambda _s: None):
        recovered = src_retry.fetch_snapshot(now=now)
    assert trunc_attempts["n"] == 2 and "AAPL" in recovered.quotes

    # Non-retryable stale snapshot must fail on attempt 1 with ValueError (no retry).
    stale_attempts = {"n": 0}
    stale_bytes = format_ibkr_shortstock_payload(now - timedelta(days=10)).encode("utf-8")

    class _StaleFTP(_TruncThenGoodFTP):
        def retrbinary(self, _cmd: str, cb: Any) -> str:
            stale_attempts["n"] += 1
            cb(stale_bytes)
            return "226"

    src_stale = IBKRBorrowSource(ftp_factory=_StaleFTP)
    with request_policy.provider_budget("ibkr_borrow", time.monotonic() + 10.0, max_attempts=3, sleep=lambda _s: None):
        with pytest.raises(ValueError, match="stale"):
            src_stale.fetch_snapshot(now=now)
    assert stale_attempts["n"] == 1


def test_p1_2_fetch_snapshot_computes_fetched_at_after_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1 #2: fetch_snapshot(now=None) computes fetched_at AFTER _download_raw finishes."""
    from tradingagents.strategies.data_sources import ibkr_borrow_source as mod

    t0 = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=25)
    clock_now = [t0]

    class _AdvancingDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            val = clock_now[0]
            return val if tz is None else val.astimezone(tz)

    monkeypatch.setattr(mod, "datetime", _AdvancingDatetime)

    # Payload #BOF is t1 - 2 min (which would look +23 min in the future relative to t0,
    # but is cleanly 2 min old relative to post-download t1!).
    fresh_payload = format_ibkr_shortstock_payload(t1 - timedelta(minutes=2))

    src = IBKRBorrowSource()

    def _slow_download() -> str:
        clock_now[0] = t1
        return fresh_payload

    monkeypatch.setattr(src, "_download_raw", _slow_download)
    snap = src.fetch_snapshot(now=None)
    assert snap.fetched_at == t1
    assert "AAPL" in snap.quotes


def test_p1_1_and_p1_2_and_m4_zero_lock_io_no_wasted_tx2_fetch_fresh_clock_and_structured_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P1 #1 + P1 #2 + M4: zero FTP calls under SQLite lock, 0 TX-2 calls when no short recs, fresh TX-2 clock, safe log."""
    from tradingagents.strategies.orchestration import daily_pipeline as dp

    market = SyntheticMarket.generate(seed=2026, session_count=4, start_date=date(2026, 6, 15))
    sessions = market.sessions
    gen_cfg = replace(
        build_soak_generation_config("matrix", long_only=False),
        enabled_strategies=("earnings_call",),
    )
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")

    clock = VirtualClock()
    clock.advance_to_session(sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation("egm-r2-p1-checks", config_file=cfg_path, git_commit="b" * 40, git_branch="test")
    state_dir = Path(gen_info.state_dir)
    cohorts = [
        CohortConfig("horizon_3m_size_50k", str(state_dir / "c50k"), "3m", "50k", use_llm=False, committee_mode="formula"),
    ]
    price_source = VirtualPriceSource(market, clock, FaultSchedule())
    data_acq = VirtualDataAcquisition(gen_cfg, market, clock, FaultSchedule(), use_llm=False, price_source=price_source)

    # 1. Formula-only single-strategy short signal (earnings miss) fails _short_passes_gate -> horizon_recs has 0 shorts
    #    -> TX 2 MUST make ZERO IBKR FTP calls!
    s0 = sessions[0]
    obs0 = (session_close(s0).astimezone(timezone.utc) - timedelta(hours=1)).isoformat()
    market.finnhub_by_session[s0]["earnings_calendar"] = [
        {
            "symbol": "DE",
            "year": 20269,
            "quarter": 2,
            "date": s0.isoformat(),
            "hour": "bmo",
            "epsActual": 1.40,
            "epsEstimate": 2.00,
            "revenueActual": 15_000_000_000,
            "observed_at": obs0,
        }
    ]

    fetch_log: list[tuple[datetime | None, bool]] = []

    class _SpyBorrowSource(IBKRBorrowSource):
        def __init__(self) -> None:
            super().__init__()
            self.runner_ref: DailyRunner | None = None
            self.mode: str = "ok"

        def fetch_snapshot(self, now: datetime | None = None) -> BorrowSnapshot:
            assert self.runner_ref is not None
            conn = self.runner_ref.generation_db.shared_connection
            in_tx = bool(conn.in_transaction) if conn is not None else False
            fetch_log.append((now, in_tx))
            assert not in_tx, "IBKR borrow fetch MUST NOT execute inside an active SQLite transaction!"
            if self.mode == "stale":
                raw = format_ibkr_shortstock_payload((now or clock.utc_now()) - timedelta(days=10))
                return parse_ibkr_shortstock_usa(raw, fetched_at=now or clock.utc_now(), max_age=self._max_age)
            raw = format_ibkr_shortstock_payload(now or clock.utc_now())
            return parse_ibkr_shortstock_usa(raw, fetched_at=now or clock.utc_now(), max_age=self._max_age)

    spy_src = _SpyBorrowSource()
    runner = DailyRunner(
        cohorts, gen_cfg, generation_id=gen_info.gen_id, generation_commit=gen_info.git_commit,
        state_dir=state_dir, price_source=price_source, data_acquisition=data_acq, borrow_source=spy_src,
    )
    spy_src.runner_ref = runner
    try:
        with clock.patch():
            clock.advance_to_session(s0, minutes_after_close=15)
            res0 = runner.run_daily(s0.isoformat())
            assert res0["horizon_3m_size_50k"]["staging_valid"] is True
            # Formula-only single-strategy short failed _short_passes_gate -> 0 short recommendations -> 0 FTP calls!
            assert fetch_log == [], f"Expected 0 wasted TX-2 FTP calls when horizon_recs has no shorts, got {fetch_log}"

            # 2. P1 #2: _fresh_borrow_now advances past a 25-minute Phase 2-4A delay (live/active clock),
            #    while preserving a historical processed_at (> bar_max_age behind real wall clock).
            tx1_at = session_close(sessions[1]) + timedelta(minutes=15)
            tx2_at = tx1_at + timedelta(minutes=25)
            clock.set(tx2_at)
            assert runner._fresh_borrow_now(tx1_at) == tx2_at
            historical_at = tx2_at - timedelta(days=30)
            assert runner._fresh_borrow_now(historical_at) == historical_at

            # 3. M4: structured reason_code logged on stale/future/truncated failures without raw payloads.
            spy_src.mode = "stale"
            runner._session_borrow_cache = None
            with caplog.at_level(logging.WARNING, logger=dp.logger.name):
                snap_none = runner._resolve_borrow_snapshot(sessions[1], tx2_at)
            assert snap_none is None
            assert any("ibkr_borrow" in r.message and "reason_code=stale" in r.message for r in caplog.records)
            assert classify_borrow_failure(ValueError("IBKR shortstock snapshot timestamp is in the future")) == "future"
            assert classify_borrow_failure(ValueError("invalid IBKR shortstock #BOF header")) == "invalid_header"
            assert classify_borrow_failure(SourceFetchError("IBKR shortstock transfer truncated", reason_code="transport_error")) == "truncated"
    finally:
        runner.close()


def test_m3_cross_cohort_zero_avail_open_short_accrues_real_fee_while_new_short_rejects(
    tmp_path: Path,
) -> None:
    """M3: Cohort A open short accrues 0.02 (NOT 0.30) while Cohort B due new short rejects borrow_unavailable on available=0."""
    market = SyntheticMarket.generate(seed=2026, session_count=4, start_date=date(2026, 6, 15))
    sessions = market.sessions
    gen_cfg = replace(
        build_soak_generation_config("matrix", long_only=False),
        enabled_strategies=("supply_chain", "earnings_call"),
    )
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")

    clock = VirtualClock()
    clock.advance_to_session(sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation("m3-cross-cohort", config_file=cfg_path, git_commit="c" * 40, git_branch="test")
    state_dir = Path(gen_info.state_dir)
    cohorts = [
        CohortConfig("horizon_3m_size_50k", str(state_dir / "c3m"), "3m", "50k", use_llm=True, allowed_strategies=("supply_chain",), committee_mode="formula"),
        CohortConfig("horizon_6m_size_50k", str(state_dir / "c6m"), "6m", "50k", use_llm=True, allowed_strategies=("earnings_call",), committee_mode="formula"),
    ]
    price_source = VirtualPriceSource(market, clock, FaultSchedule())
    data_acq = VirtualDataAcquisition(gen_cfg, market, clock, FaultSchedule(), use_llm=True, price_source=price_source)

    for s in sessions:
        market.finnhub_by_session[s]["disruption_news"] = []
        market.finnhub_by_session[s]["earnings_calendar"] = []
        market.finnhub_by_session[s]["transcripts"] = []

    obs0 = (session_close(sessions[0]).astimezone(timezone.utc) - timedelta(hours=1)).isoformat()
    obs1 = (session_close(sessions[1]).astimezone(timezone.utc) - timedelta(hours=1)).isoformat()
    # S0: supply_chain short DE -> Cohort A stages DE short on S0, fills on S1, holds open on S2!
    market.finnhub_by_session[sessions[0]]["disruption_news"] = [
        {
            "id": "sc-m3-de-s0",
            "symbol": "DE",
            "headline": "DE faces severe factory disruption and component shortage",
            "summary": "Major factory backlog hits DE.",
            "source": "wire",
            "url": "https://example.invalid/m3/de/s0",
            "published_at": obs0,
        }
    ]
    # S1: earnings_call short DE -> Cohort B stages DE short on S1, due for open fill on S2!
    market.finnhub_by_session[sessions[1]]["transcripts"] = [
        {
            "symbol": "DE",
            "year": 20267,
            "quarter": 2,
            "date": sessions[1].isoformat(),
            "hour": "bmo",
            "epsActual": 1.30,
            "epsEstimate": 2.00,
            "revenueActual": 12_000_000_000,
            "transcript_text": "DE cut guidance sharply on severe margin pressure.",
            "text_source": "earnings_news",
            "news_count": 2,
            "published_at": obs1,
            "observed_at": obs1,
        }
    ]

    class _ShortAnalyzer:
        def analyze_supply_chain(self, *_a: Any, **_kw: Any) -> AnalysisResult:
            return AnalysisResult(payload={"direction": "short", "conviction": 0.85, "rationale": "short DE"})

        def analyze_earnings_call(self, *_a: Any, **_kw: Any) -> AnalysisResult:
            return AnalysisResult(payload={"direction": "short", "conviction": 0.85, "rationale": "short DE"})

    class _PerSessionBorrowSource(IBKRBorrowSource):
        def __init__(self) -> None:
            super().__init__()
            self.overrides: dict[str, tuple[str, str]] = {}

        def fetch_snapshot(self, now: datetime | None = None) -> BorrowSnapshot:
            instant = now or clock.utc_now()
            raw = format_ibkr_shortstock_payload(instant, overrides=self.overrides)
            return parse_ibkr_shortstock_usa(raw, fetched_at=instant, max_age=self._max_age)

    borrow_src = _PerSessionBorrowSource()
    runner = DailyRunner(
        cohorts, gen_cfg, generation_id=gen_info.gen_id, generation_commit=gen_info.git_commit,
        state_dir=state_dir, price_source=price_source, data_acquisition=data_acq,
        analyzer=_ShortAnalyzer(), borrow_source=borrow_src,
    )
    try:
        with clock.patch():
            # S0 & S1: DE is easy-to-borrow (0.35%, >10M available) -> Cohort A fills DE on S1, Cohort B stages DE on S1.
            borrow_src.overrides = {"DE": ("0.3500", ">10000000")}
            for s in sessions[:2]:
                clock.advance_to_session(s, minutes_after_close=30)
                res = runner.run_daily(s.isoformat())
                assert all(not r["error"] and r["execution_valid"] for r in res.values())

            # S2: DE has valid carry rate 2.00% (0.02) BUT available = 0 (no new locates)!
            borrow_src.overrides = {"DE": ("2.0000", "0")}
            clock.advance_to_session(sessions[2], minutes_after_close=30)
            res2 = runner.run_daily(sessions[2].isoformat())
            assert all(not r["error"] and r["execution_valid"] for r in res2.values())
    finally:
        runner.close()

    conn = sqlite3.connect(f"file:{state_dir / GENERATION_DB_FILENAME}?mode=ro", uri=True)
    try:
        # Cohort A held open DE short -> MUST accrue exact 0.02 (flagged=0), NEVER 0.30!
        a_borrow = conn.execute(
            "SELECT annual_rate, flagged FROM borrow_accruals WHERE cohort_id = 'horizon_3m_size_50k' AND session = ?",
            (sessions[2].isoformat(),),
        ).fetchone()
        assert a_borrow is not None and Decimal(a_borrow[0]) == Decimal("0.02") and a_borrow[1] == 0, (
            f"Cohort A must accrue real 0.02 fee_rate, got {a_borrow}"
        )

        # Cohort B had due new DE short -> MUST reject borrow_unavailable (0 short fills)!
        b_intent = conn.execute(
            "SELECT status, terminal_reason FROM order_intents WHERE cohort_id = 'horizon_6m_size_50k' AND side = 'short'"
        ).fetchone()
        assert b_intent is not None and b_intent[0] == "rejected" and "borrow_unavailable" in str(b_intent[1])
        b_short_fills = int(
            conn.execute(
                "SELECT COUNT(*) FROM fills WHERE cohort_id = 'horizon_6m_size_50k' AND side = 'short'"
            ).fetchone()[0]
        )
        assert b_short_fills == 0
    finally:
        conn.close()
