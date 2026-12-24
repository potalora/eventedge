"""35-session messy-provider end-to-end stress test across all 16 matrix cohorts.

Exercises real ``DailyRunner`` + SQLite ``GenerationDB`` + ``build_operational_report``
+ ``check_session_invariants`` over 35 consecutive XNYS trading sessions crossing
month-ends (June/July 2026), holidays (Juneteenth, Independence Day), splits,
dividends, earnings, and catch-up boundaries under realistic messy provider behavior:
1. Intermittent USASpending partial detail timeouts (1/2 isolated, never degrading 16 books)
2. Newly-IPO'd <61-bar candidate + missing Finnhub profile triggering ``skipped_events``
   (verifying zero multi-day re-admission loop)
3. Intermittent missing diagnostic ETF benchmarks (G3: P0 & metric_epoch stay valid)
4. Post-midnight 00:05 ET T+1 and Saturday catch-up runs (R4 causality)
5. Full Tier-2 outage mid-week triggering Protective-Exit Fallback TX (open lots get
   resting stops without ``staging_runs``) followed by same-session recovery retry -> ``complete``
6. $5k/$10k sub-floor slot reclamation (``min_value_rejections == 0``)
7. Zero live ``yfinance`` calls, 0 invariant violations, 100% clean/recovered sessions,
   and final SQLite ``PRAGMA quick_check == "ok"``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import ftplib
import json
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import deny_live_sockets
from tests.helpers.pipeline_harness import format_ibkr_shortstock_payload
from tests.long_haul import (
    FaultEvent,
    FaultSchedule,
    QUARANTINE_TICKER,
    SyntheticMarket,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualGeminiTransport,
    VirtualPriceSource,
    build_soak_generation_config,
)
from tests.long_haul.virtual_exchange import _build_price_frames, _build_usaspending_payload
from tradingagents.strategies.config import build_cohorts_for_config
from tradingagents.strategies.data_sources.award_identity import resolve_award_issuer
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.ibkr_borrow_source import IBKRBorrowSource
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.generation_manager import (
    GENERATION_DB_FILENAME,
    GenerationManager,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    check_session_invariants,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
START_DATE = date(2026, 6, 15)  # Crosses Juneteenth (6/19), Jun month-end, Jul 3 holiday, Jul month-end
TOTAL_SESSIONS = 35
HIGH_PRICE_TICKER = "BKNG"


def _add_high_price_ticker(market: SyntheticMarket, symbol: str = HIGH_PRICE_TICKER, scale: Decimal = Decimal("12")) -> None:
    """Add a high-price liquid equity (~$2,400/share) so $5k/$10k genuinely hit zero-share staging skips."""
    for d in market.all_sessions:
        ref = market.bars[("AAPL", d)]
        market.bars[(symbol, d)] = replace(
            ref,
            open=(ref.open * scale).quantize(Decimal("0.0001")),
            high=(ref.high * scale).quantize(Decimal("0.0001")),
            low=(ref.low * scale).quantize(Decimal("0.0001")),
            close=(ref.close * scale).quantize(Decimal("0.0001")),
            adj_close=(ref.adj_close * scale).quantize(Decimal("0.0001")),
        )
    market.price_frames.update(_build_price_frames(market.bars, market.all_sessions, (symbol,)))


def _inject_partial_usaspending_timeout(
    market: SyntheticMarket, session: date, tag: str
) -> None:
    """Inject a 1-of-2 USASpending detail timeout (isolated; LMT admitted, never degrades 16 books)."""
    prev_iso = previous_session(session).isoformat()
    obs_ts = (session_close(session).astimezone(UTC) - timedelta(hours=2)).isoformat()
    ok_contract: dict[str, Any] = {
        "award_id": f"STRESS-OK-{tag}",
        "award_key": f"usaspending:STRESS-OK-{tag}",
        "generated_internal_id": f"CONT_AWD_STRESS_OK_{tag}",
        "recipient_name": "LOCKHEED MARTIN CORPORATION",
        "recipient_uei": "H7PNSVNN5827",
        "recipient_id": "REC-H7PNSVNN5827",
        "parent_recipient_uei": "",
        "parent_recipient_name": "",
        "recipient_identity_status": "native_award_verified",
        "recipient_identity_source": "virtual_usaspending",
        "amount": 1_500_000_000.0,
        "agency": "Department of Defense",
        "base_obligation_date": prev_iso,
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "observed_at": obs_ts,
    }
    ok_contract["issuer_attribution"] = resolve_award_issuer(ok_contract)
    failed_contract: dict[str, Any] = {
        "award_id": f"STRESS-TMO-{tag}",
        "award_key": f"usaspending:STRESS-TMO-{tag}",
        "generated_internal_id": f"CONT_AWD_STRESS_TMO_{tag}",
        "recipient_name": "ACME PRIVATE HOLDINGS LLC",
        "recipient_uei": "Z99999999999",
        "recipient_id": "REC-Z99999999999",
        "parent_recipient_uei": "",
        "parent_recipient_name": "",
        "recipient_identity_status": "lookup_failed",
        "recipient_identity_source": "virtual_usaspending",
        "amount": 250_000_000.0,
        "agency": "Department of Defense",
        "base_obligation_date": prev_iso,
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "observed_at": obs_ts,
    }
    market.usaspending_by_session[session] = _build_usaspending_payload(
        session, [ok_contract, failed_contract], detail_lookups_performed=2
    )


def test_35_session_messy_provider_stress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """35 consecutive XNYS sessions survive realistic messy providers with 0 invariant violations."""
    deny_live_sockets(monkeypatch)

    # Hard Zero-Yahoo runtime assertion: any live yfinance call immediately fails the test.
    import yfinance as yf

    yfinance_calls: list[Any] = []

    def _forbid_yfinance(*args: Any, **kwargs: Any) -> Any:
        yfinance_calls.append((args, kwargs))
        raise AssertionError("Zero-Yahoo invariant violated: live yfinance call attempted")

    monkeypatch.setattr(yf, "download", _forbid_yfinance)
    monkeypatch.setattr(yf.Ticker, "get_info", _forbid_yfinance)

    market = SyntheticMarket.generate(
        seed=2026, session_count=TOTAL_SESSIONS, start_date=START_DATE
    )
    sessions = market.sessions
    assert len(sessions) == TOTAL_SESSIONS
    # Confirm calendar spans holidays (Juneteenth 6/19, Jul 3 observed) and both June & July month-ends.
    assert date(2026, 6, 19) not in sessions
    assert date(2026, 7, 3) not in sessions
    assert date(2026, 6, 30) in sessions and date(2026, 7, 31) in sessions

    # Pick explicit messy-provider session indices across the 35-session run.
    usaspending_partial_idxs = {4, 18}
    ibkr_outage_idx = 5  # Simulated IBKR FTP outage: existing short accrues 0.30 fallback, new short rejected pre-staging, longs run clean
    ipo_short_history_idx = 6  # Session 6 & 7: newly-IPO'd <61-bar candidate -> skipped_events dedup
    missing_benchmark_idxs = {9, 22}  # G3: missing ETF benchmarks must keep P0 & epoch valid
    post_midnight_idx = 12  # 00:05 ET T+1 catch-up (R4 causality)
    friday_idx = next(i for i in range(13, 20) if sessions[i].weekday() == 4)  # Saturday catch-up
    full_outage_idx = 24  # Mid-run full Tier-2 outage -> Protective-Exit Fallback TX -> same-session recovery

    for idx in usaspending_partial_idxs:
        _inject_partial_usaspending_timeout(market, sessions[idx], f"s{idx}")

    # IR-M4: add a high-price (~$2,400/sh) liquid ticker so $5k/$10k genuinely fire staging_sizing_skips,
    # and add XOM (in DEFAULT_SUPPLY_CHAIN_UNIVERSE) as a dedicated fresh short ticker for the IBKR outage session.
    _add_high_price_ticker(market)
    _add_high_price_ticker(market, symbol="XOM", scale=Decimal("1"))
    for hp_idx, hp_yr in ((2, 20261), (14, 20262)):
        hp_day = sessions[hp_idx]
        hp_obs = (session_close(hp_day).astimezone(UTC) - timedelta(hours=1)).isoformat()
        bucket = market.finnhub_by_session.setdefault(hp_day, {})
        cal = list(bucket.get("earnings_calendar", ()))
        cal.append(
            {
                "symbol": HIGH_PRICE_TICKER,
                "year": hp_yr,
                "quarter": 2,
                "date": hp_day.isoformat(),
                "hour": "bmo",
                "epsActual": 42.50,
                "epsEstimate": 31.00,
                "revenueActual": 8_500_000_000,
                "observed_at": hp_obs,
            }
        )
        bucket["earnings_calendar"] = cal

    # Inject deterministic short-side supply-chain disruptions exercising real IBKR borrow feed:
    # - Session 1 (DE, ETB 0.35%/yr): $50k/$100k stage & fill real short + accrue real IBKR borrow; $5k/$10k stay long-only.
    # - Session 3 (BA, HTB 18.5%/yr > 5%): rejected BEFORE staging (borrow_unavailable), never crowding out valid longs.
    # - Session 5 (XOM during IBKR FTP outage): fails closed on new short while DE accrues 0.30 fallback & longs run clean.
    for sc_idx, sc_sym, sc_headline in (
        (1, "DE", "DE faces supply chain factory shutdown and severe component shortage case 1"),
        (3, "BA", "BA faces supply chain factory shutdown and severe component shortage case 1"),
        (ibkr_outage_idx, "XOM", "XOM faces supply chain factory shutdown and severe component shortage case 1"),
    ):
        sc_day = sessions[sc_idx]
        sc_obs = (session_close(sc_day).astimezone(UTC) - timedelta(hours=1)).isoformat()
        bucket = market.finnhub_by_session.setdefault(sc_day, {})
        news = list(bucket.get("disruption_news", ()))
        news.append(
            {
                "id": f"stress-short-{sc_idx}-{sc_sym}",
                "symbol": sc_sym,
                "headline": sc_headline,
                "summary": "Tier-1 suppliers reported backlog.",
                "source": "virtual-wire",
                "url": f"https://example.invalid/stress-short/{sc_idx}/{sc_sym}",
                "published_at": sc_obs,
            }
        )
        bucket["disruption_news"] = news
        chains = dict(bucket.get("supply_chains") or {})
        chains[sc_sym] = ["AAPL", "CAT", "DE"]
        bucket["supply_chains"] = chains

    # Inject a persistent newly-IPO'd candidate across sessions 6 and 7 to prove skipped_events stops loops.
    ipo_ticker = QUARANTINE_TICKER
    for idx in (ipo_short_history_idx, ipo_short_history_idx + 1):
        s_day = sessions[idx]
        obs_ts = (session_close(s_day).astimezone(UTC) - timedelta(hours=1)).isoformat()
        bucket = market.finnhub_by_session.setdefault(s_day, {})
        cal = list(bucket.get("earnings_calendar", ()))
        cal.append(
            {
                "symbol": ipo_ticker,
                "year": 2026,
                "quarter": 2,
                "date": sessions[ipo_short_history_idx].isoformat(),
                "hour": "bmo",
                "epsActual": 1.85,
                "epsEstimate": 1.10,
                "revenueActual": 4_200_000_000,
                "observed_at": obs_ts,
            }
        )
        bucket["earnings_calendar"] = cal

    faults = FaultSchedule.from_events(
        [
            FaultEvent(session_index=10, kind="late_post_close", target="earnings_call"),
            FaultEvent(session_index=15, kind="idempotent_replay", target="all"),
        ]
    )

    gen_cfg = build_soak_generation_config("matrix")
    assert gen_cfg.risk_gate.long_only is False, "Live matrix profile unlocks 50k/100k shorting via IBKR borrow feed"
    cfg_path = tmp_path / "gen-config.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")

    clock = VirtualClock()
    clock.advance_to_session(sessions[0])
    mgr = GenerationManager(tmp_path)
    with clock.patch():
        gen_info = mgr.start_generation(
            "35-session messy-provider stress test",
            config_file=cfg_path,
            git_commit="c" * 40,
            git_branch="stress-test",
        )
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME
    cohorts = build_cohorts_for_config(gen_cfg, state_dir=state_dir, use_llm=True)
    assert len(cohorts) == 16

    price_source = VirtualPriceSource(market, clock, faults)
    data_acq = VirtualDataAcquisition(
        gen_cfg, market, clock, faults, use_llm=True, price_source=price_source
    )
    gemini = VirtualGeminiTransport(seed=2026)

    # Track active messy-provider toggles without mocking DataAcquisitionService.
    state: dict[str, Any] = {
        "session_idx": 0,
        "tier2_outage_active": False,
        "ipo_vol_requests": [],
        "benchmark_outages_triggered": 0,
        "ibkr_ftp_calls": 0,
        "ibkr_outage_hits": 0,
    }

    # Mount real wire-format IBKR FTP boundary (real IBKRBorrowSource + parse_ibkr_shortstock_usa,
    # zero execute_open_and_mark monkeypatch, zero live sockets).
    from tradingagents.strategies.data_sources import request_policy

    monkeypatch.setattr(request_policy.time, "sleep", lambda _s: None)

    class _StressIBKRFTP:
        def connect(self, host: str = "", port: int = 21, timeout: float | None = None) -> str:
            del port, timeout
            assert host == "ftp2.interactivebrokers.com"
            state["ibkr_ftp_calls"] += 1
            if state["session_idx"] == ibkr_outage_idx:
                state["ibkr_outage_hits"] += 1
                raise ftplib.error_temp("421 simulated IBKR FTP outage")
            return "220 offline IBKR FTP"

        def login(self, user: str = "", passwd: str = "") -> str:
            del passwd
            assert user == "shortstock"
            return "230 logged in"

        def set_pasv(self, val: bool) -> None:
            assert val is True

        def retrbinary(self, cmd: str, callback: Any, blocksize: int = 8192) -> str:
            assert cmd == "RETR usa.txt"
            raw = format_ibkr_shortstock_payload(
                clock.utc_now(),
                overrides={
                    "DE": ("0.3500", "3500000"),     # ETB <= 5%
                    "BA": ("18.5000", "25000"),      # HTB > 5% -> rejected BEFORE staging
                    "XOM": ("0.3500", "5000000"),    # ETB when FTP is healthy; outage hits on session 5
                },
            ).encode("utf-8")
            for offset in range(0, len(raw), max(1, blocksize)):
                callback(raw[offset : offset + blocksize])
            return "226 complete"

        def quit(self) -> str:
            return "221 bye"

        def close(self) -> None:
            return None

    monkeypatch.setattr(ftplib, "FTP", _StressIBKRFTP)
    borrow_source = IBKRBorrowSource()

    orig_fetch_close_history = price_source.fetch_close_history
    orig_get_benchmarks = price_source.get_total_return_closes
    orig_enrichment = data_acq.registry.get("enrichment")
    orig_fetch_profiles = orig_enrichment.fetch_profiles

    def _messy_fetch_close_history(
        tickers: Any, start: date, end: date, *, adjustment: str = "split", now: datetime | None = None
    ) -> CloseHistoryResult:
        if state["tier2_outage_active"]:
            return CloseHistoryResult(closes={}, missing=tuple(tickers), provider_outage=True)
        res = orig_fetch_close_history(tickers, start, end, adjustment=adjustment, now=now)
        if ipo_ticker in tickers:
            state["ipo_vol_requests"].append(state["session_idx"])
            short_df = res.closes[ipo_ticker].tail(15) if ipo_ticker in res.closes else None
            closes = dict(res.closes)
            if short_df is not None:
                closes[ipo_ticker] = short_df
            return CloseHistoryResult(closes=closes, missing=res.missing, provider_outage=False)
        return res

    def _messy_get_benchmarks(
        symbols: Any, start_session: date, end_session_inclusive: date
    ) -> dict[Any, Any]:
        if state["session_idx"] in missing_benchmark_idxs:
            state["benchmark_outages_triggered"] += 1
            raise SourceFetchError("simulated G3 missing ETF benchmark", reason_code="provider_error")
        return orig_get_benchmarks(symbols, start_session, end_session_inclusive)

    def _messy_fetch_profiles(tickers: Any) -> dict[str, Any]:
        out = orig_fetch_profiles(tickers)
        profiles = dict(out.get("profiles") or {}) if isinstance(out, dict) else {}
        if HIGH_PRICE_TICKER in profiles:
            profiles[HIGH_PRICE_TICKER] = {
                "sector": "Consumer Cyclical",
                "market_cap": 1.4e11,
                "pre_session_market_cap": 1.4e11,
                "asset_type": "EQUITY",
            }
        if "XOM" in profiles:
            profiles["XOM"] = {
                "sector": "Energy",
                "market_cap": 4.5e11,
                "pre_session_market_cap": 4.5e11,
                "asset_type": "EQUITY",
            }
        if state["session_idx"] in (ipo_short_history_idx, ipo_short_history_idx + 1):
            profiles.pop(ipo_ticker, None)
        return {**out, "profiles": profiles} if isinstance(out, dict) else out

    price_source.fetch_close_history = _messy_fetch_close_history  # type: ignore[method-assign]
    price_source.get_total_return_closes = _messy_get_benchmarks  # type: ignore[method-assign]
    orig_enrichment.fetch_profiles = _messy_fetch_profiles  # type: ignore[method-assign]

    runner = DailyRunner(
        cohorts,
        gen_cfg,
        generation_id=gen_info.gen_id,
        generation_commit=gen_info.git_commit,
        state_dir=state_dir,
        price_source=price_source,
        data_acquisition=data_acq,
        borrow_source=borrow_source,
    )

    clean_sessions = 0
    fallback_verified = False
    staging_sizing_skips_by_tier: dict[str, int] = {"5k": 0, "10k": 0, "50k": 0, "100k": 0}
    govt_partial_lmt_sessions: set[int] = set()
    try:
        with clock.patch(), gemini.patch():
            for idx, session in enumerate(sessions):
                state["session_idx"] = idx
                day_str = session.isoformat()

                # R4 causality: post-midnight 00:05 ET T+1 and Saturday 10:00 ET weekend catch-up.
                if idx == post_midnight_idx:
                    catchup_dt = datetime.combine(
                        session + timedelta(days=1), time(0, 5), ET
                    ).astimezone(UTC)
                    clock.set(catchup_dt)
                elif idx == friday_idx:
                    saturday_dt = datetime.combine(
                        session + timedelta(days=1), time(10, 0), ET
                    ).astimezone(UTC)
                    clock.set(saturday_dt)
                else:
                    clock.advance_to_session(session, minutes_after_close=30)

                if idx == full_outage_idx:
                    # 1) Full Tier-2 outage mid-week -> Protective-Exit Fallback TX (no staging_runs).
                    state["tier2_outage_active"] = True
                    outage_res = runner.run_daily(day_str)
                    assert all(r["execution_valid"] is True for r in outage_res.values())
                    assert all(r["staging_valid"] is False for r in outage_res.values())

                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                    try:
                        staging_rows = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM staging_runs WHERE session = ?",
                                (day_str,),
                            ).fetchone()[0]
                        )
                        assert staging_rows == 0, "Protective-Exit Fallback TX must NOT write staging_runs"
                        open_lot_count = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM lots WHERE open_qty > 0"
                            ).fetchone()[0]
                        )
                        assert open_lot_count > 0, "Expected open lots by mid-run outage session"
                        stop_rows = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM order_intents "
                                "WHERE status = 'pending' "
                                "AND (stop_price IS NOT NULL OR side IN ('sell', 'cover'))"
                            ).fetchone()[0]
                        )
                        assert stop_rows >= open_lot_count, (
                            f"Every open lot ({open_lot_count}) must be stop-protected ({stop_rows}) during Tier-2 outage"
                        )
                    finally:
                        conn.close()

                    # 2) Same-session recovery retry -> transitions cleanly to complete!
                    state["tier2_outage_active"] = False
                    res = runner.run_daily(day_str)
                    assert all(
                        r["execution_valid"] is True and r["staging_valid"] is True and not r["error"]
                        for r in res.values()
                    )
                    replayed = runner.run_daily(day_str)
                    assert all(r["replayed"] is True and r["staging_valid"] is True for r in replayed.values())
                    fallback_verified = True
                else:
                    res = runner.run_daily(day_str)
                    assert all(
                        r["execution_valid"] is True and r["staging_valid"] is True and not r["error"]
                        for r in res.values()
                    ), f"Session {day_str} (idx={idx}) not clean: { {k: (v.get('error'), v.get('invalid_reason'), v.get('staging_valid')) for k, v in res.items()} }"

                # Track staging_sizing_skips per tier across all 35 sessions.
                for cid, row in res.items():
                    tier = cid.rsplit("_size_", 1)[-1]
                    if tier in staging_sizing_skips_by_tier:
                        staging_sizing_skips_by_tier[tier] += len(row.get("staging_sizing_skips") or ())

                # Verify operational report & invariants on every session.
                report = build_operational_report(tmp_path, gen_info.gen_id, day_str)
                assert report["accounting_valid"] is True, f"Session {day_str} accounting invalid"
                assert report["invariant_violations"] == [], (
                    f"Session {day_str} invariant violations: {report['invariant_violations']}"
                )
                assert report["outcome"] == "clean", (
                    f"Session {day_str} outcome={report.get('outcome')} reasons={report.get('degraded_reasons')}"
                )
                with GenerationDB.open_readonly(db_path) as ro_db:
                    with ro_db.connect(readonly=True) as ro_conn:
                        violations = check_session_invariants(
                            ro_conn,
                            session=day_str,
                            epoch_id=runner._epoch_id,
                            cohorts=[c.name for c in cohorts],
                            report=report,
                            strict_ledger=True,
                        )
                    assert violations == [], f"Session {day_str} check_session_invariants: {violations}"
                    epoch = ro_db.load_epoch(runner._epoch_id)
                    assert epoch is not None and epoch.status == "open"
                    if idx in usaspending_partial_idxs:
                        govt_health = [
                            h
                            for h in ro_db.read_strategy_health(runner._epoch_id, session=session)
                            if h.strategy == "govt_contracts"
                        ]
                        assert govt_health and all(h.status == "signals" for h in govt_health), (
                            f"Partial USASpending timeout on {day_str} must isolate 1/2 lookup_failed and emit LMT: "
                            f"{[(h.policy_id, h.status, h.evidence.get('provider_errors')) for h in govt_health]}"
                        )
                        assert all(
                            any(r.get("ticker") == "LMT" for r in h.evidence.get("admission_manifest", {}).get("admitted", ()))
                            for h in govt_health
                        ), f"Expected LMT admitted in govt_contracts manifest on {day_str}"
                        assert any(
                            any(s.get("strategy") == "govt_contracts" and s.get("ticker") == "LMT" for s in (row.get("signals") or ()))
                            for row in res.values()
                        ), f"Expected LMT govt_contracts signal emitted on partial-timeout session {day_str}"
                        govt_partial_lmt_sessions.add(idx)

                # On session 6 verify skipped_events recorded ipo_ticker; on session 7 verify zero re-admission!
                if idx == ipo_short_history_idx:
                    with GenerationDB.open_readonly(db_path) as ro_db:
                        issues = ro_db.read_candidate_input_issues(runner._epoch_id, session)
                        assert any(
                            iss.ticker == ipo_ticker and iss.severity == "isolated"
                            for iss in issues
                        )
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                    try:
                        skipped_cnt = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM skipped_events WHERE session = ? AND strategy = 'earnings_call'",
                                (day_str,),
                            ).fetchone()[0]
                        )
                        assert skipped_cnt > 0, "Isolated <61-bar candidate must be recorded in skipped_events"
                    finally:
                        conn.close()
                elif idx == ipo_short_history_idx + 1:
                    assert ipo_short_history_idx + 1 not in state["ipo_vol_requests"], (
                        "skipped_events must prevent multi-day re-admission loop on session T+1"
                    )

                clean_sessions += 1

        # Verify all messy scenarios actually executed and held invariants.
        assert clean_sessions == TOTAL_SESSIONS
        assert fallback_verified is True
        assert govt_partial_lmt_sessions == usaspending_partial_idxs
        assert state["benchmark_outages_triggered"] >= len(missing_benchmark_idxs)
        assert state["ibkr_ftp_calls"] > 0 and state["ibkr_outage_hits"] > 0
        assert yfinance_calls == [], f"Live yfinance calls detected: {yfinance_calls}"

        # Verify:
        # 1. $5k/$10k sub-floor slot reclamation & strict long-only (0 short intents/fills, 0 min_value_rejections).
        # 2. $50k/$100k execute real short fills (DE) & accrue real IBKR borrow fees (0.0035, flagged=0).
        # 3. HTB >5% short candidate (BA on session 3) rejected BEFORE staging (borrow_unavailable, 0 short intents).
        # 4. IBKR FTP outage (session 5): existing short DE accrues 0.30 fallback (flagged=1), new short XOM rejected
        #    BEFORE staging (0 short intents on XOM), while valid longs run completely clean.
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            # Real IBKR borrow accruals (0.0035 non-flagged) & outage fallback (0.30 flagged) on $50k/$100k.
            real_borrow_rows = int(
                conn.execute(
                    "SELECT COUNT(*) FROM borrow_accruals "
                    "WHERE flagged = 0 AND annual_rate = '0.0035' "
                    "AND (cohort_id LIKE '%_size_50k' OR cohort_id LIKE '%_size_100k')"
                ).fetchone()[0]
            )
            assert real_borrow_rows > 0, "Expected real non-flagged IBKR borrow accruals (0.0035) on $50k/$100k"
            outage_day_str = sessions[ibkr_outage_idx].isoformat()
            fallback_borrow_rows = int(
                conn.execute(
                    "SELECT COUNT(*) FROM borrow_accruals "
                    "WHERE session = ? AND flagged = 1 AND annual_rate = '0.30'",
                    (outage_day_str,),
                ).fetchone()[0]
            )
            assert fallback_borrow_rows > 0, (
                f"Expected conservative 0.30 fallback borrow accrual on IBKR outage session {outage_day_str}"
            )
            outage_op_rep = build_operational_report(
                tmp_path, gen_info.gen_id, outage_day_str, state_dir=state_dir, expected_cohorts=[c.name for c in cohorts]
            )
            fb_anomalies = [
                a for a in outage_op_rep["quiet_anomalies"] if a["code"] == "borrow_fallback_rate_applied"
            ]
            assert fb_anomalies and "DE" in (fb_anomalies[0].get("tickers") or ()), (
                f"Expected borrow_fallback_rate_applied quiet anomaly with ticker DE on {outage_day_str}: {outage_op_rep['quiet_anomalies']}"
            )
            # HTB BA (session 3) and outage XOM (session 5) must NEVER stage short order_intents.
            for rejected_sym, sess_idx in (("BA", 3), ("XOM", ibkr_outage_idx)):
                rej_day = sessions[sess_idx].isoformat()
                staged_bad_shorts = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM order_intents o
                           JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
                           JOIN signals s ON s.signal_id = isig.signal_id
                           WHERE o.side = 'short' AND s.ticker = ? AND s.reference_session = ?""",
                        (rejected_sym, rej_day),
                    ).fetchone()[0]
                )
                assert staged_bad_shorts == 0, (
                    f"{rejected_sym} short on {rej_day} must be rejected BEFORE staging, found {staged_bad_shorts} intents"
                )
                dec_rows = conn.execute(
                    "SELECT payload_json FROM committee_decisions "
                    "WHERE session = ? AND (cohort_id LIKE '%_size_50k' OR cohort_id LIKE '%_size_100k')",
                    (rej_day,),
                ).fetchall()
                borrow_unavail_hits = sum(
                    1
                    for (raw_payload,) in dec_rows
                    for dec in (json.loads(raw_payload).get("policy_decisions") or ())
                    if dec.get("ticker") == rejected_sym
                    and dec.get("direction") == "short"
                    and dec.get("decision") == "rejected"
                    and dec.get("reason") == "borrow_unavailable"
                )
                assert borrow_unavail_hits > 0, (
                    f"Expected pre-staging borrow_unavailable policy decision for {rejected_sym} on {rej_day}"
                )
            # Long trades on the HTB session (session 3) must not be crowded out.
            s3_long_intents = int(
                conn.execute(
                    """SELECT COUNT(*) FROM order_intents o
                       JOIN intent_signals isig ON isig.intent_id = o.intent_id AND isig.cohort_id = o.cohort_id
                       JOIN signals s ON s.signal_id = isig.signal_id
                       WHERE o.side = 'buy' AND s.reference_session = ?""",
                    (sessions[3].isoformat(),),
                ).fetchone()[0]
            )
            assert s3_long_intents > 0, "Valid longs on HTB session 3 must not be crowded out"

            for tier in ("5k", "10k", "50k", "100k"):
                if tier in ("5k", "10k"):
                    assert staging_sizing_skips_by_tier[tier] > 0, (
                        f"Size tier {tier} expected staging_sizing_skips > 0 on high-price ticker {HIGH_PRICE_TICKER}"
                    )
                fills = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM fills WHERE cohort_id LIKE ? AND side = 'buy'",
                        (f"%_size_{tier}",),
                    ).fetchone()[0]
                )
                assert fills > 0, f"Size tier {tier} starved across 35 sessions"
                short_fills = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM fills WHERE cohort_id LIKE ? AND side = 'short'",
                        (f"%_size_{tier}",),
                    ).fetchone()[0]
                )
                short_intents = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE cohort_id LIKE ? AND side = 'short'",
                        (f"%_size_{tier}",),
                    ).fetchone()[0]
                )
                if tier in ("5k", "10k"):
                    assert short_fills == 0 and short_intents == 0, (
                        f"Small tier {tier} must remain strictly long-only (fills={short_fills}, intents={short_intents})"
                    )
                    min_val_rej = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM order_intents "
                            "WHERE cohort_id LIKE ? AND status = 'rejected' "
                            "AND terminal_reason LIKE '%min_position_value%'",
                            (f"%_size_{tier}",),
                        ).fetchone()[0]
                    )
                    assert min_val_rej == 0, f"Size tier {tier} had {min_val_rej} min_position_value rejections"
                else:
                    assert short_fills > 0 and short_intents > 0, (
                        f"Short-eligible tier {tier} expected real short fills (fills={short_fills}, intents={short_intents})"
                    )
        finally:
            conn.close()
    finally:
        runner.close()
