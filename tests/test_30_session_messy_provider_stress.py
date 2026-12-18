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

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import deny_live_sockets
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
from tests.long_haul.virtual_exchange import _build_usaspending_payload
from tradingagents.strategies.config import build_cohorts_for_config
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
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
from tradingagents.strategies.trading_calendar import next_session, session_close

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
START_DATE = date(2026, 6, 15)  # Crosses Juneteenth (6/19), Jun month-end, Jul 3 holiday, Jul month-end
TOTAL_SESSIONS = 35


def _inject_partial_usaspending_timeout(
    market: SyntheticMarket, session: date, tag: str
) -> None:
    """Inject a 1-of-2 USASpending detail timeout (isolated; never degrades all 16 books)."""
    iso = session.isoformat()
    obs_ts = (session_close(session).astimezone(UTC) - timedelta(hours=2)).isoformat()
    contracts = [
        {
            "award_id": f"STRESS-OK-{tag}",
            "generated_internal_id": f"CONT_AWD_STRESS_OK_{tag}",
            "recipient": "LOCKHEED MARTIN CORP",
            "recipient_uei": "Z11111111111",
            "amount": 950_000_000.0,
            "agency": "Department of Defense",
            "start_date": iso,
            "available_at": obs_ts,
            "observed_at": obs_ts,
            "recipient_identity_status": "native_award_verified",
            "issuer_ticker": "LMT",
        },
        {
            "award_id": f"STRESS-TMO-{tag}",
            "generated_internal_id": f"CONT_AWD_STRESS_TMO_{tag}",
            "recipient": "ACME PRIVATE HOLDINGS LLC",
            "recipient_uei": "Z99999999999",
            "amount": 250_000_000.0,
            "agency": "Department of Defense",
            "start_date": iso,
            "available_at": obs_ts,
            "observed_at": obs_ts,
            "recipient_identity_status": "lookup_failed",
        },
    ]
    market.usaspending_by_session[session] = _build_usaspending_payload(
        session, contracts, detail_lookups_performed=2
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
    ipo_short_history_idx = 6  # Session 6 & 7: newly-IPO'd <61-bar candidate -> skipped_events dedup
    missing_benchmark_idxs = {9, 22}  # G3: missing ETF benchmarks must keep P0 & epoch valid
    post_midnight_idx = 12  # 00:05 ET T+1 catch-up (R4 causality)
    friday_idx = next(i for i in range(13, 20) if sessions[i].weekday() == 4)  # Saturday catch-up
    full_outage_idx = 24  # Mid-run full Tier-2 outage -> Protective-Exit Fallback TX -> same-session recovery

    for idx in usaspending_partial_idxs:
        _inject_partial_usaspending_timeout(market, sessions[idx], f"s{idx}")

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
    }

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
        if state["session_idx"] in (ipo_short_history_idx, ipo_short_history_idx + 1):
            out.pop(ipo_ticker, None)
        return out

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
    )

    clean_sessions = 0
    fallback_verified = False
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
        assert state["benchmark_outages_triggered"] >= len(missing_benchmark_idxs)
        assert yfinance_calls == [], f"Live yfinance calls detected: {yfinance_calls}"

        # Verify $5k and $10k sub-floor slot reclamation (fills > 0 and min_value_rejections == 0).
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            for tier in ("5k", "10k"):
                fills = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM fills WHERE cohort_id LIKE ? AND side = 'buy'",
                        (f"%_size_{tier}",),
                    ).fetchone()[0]
                )
                assert fills > 0, f"Size tier {tier} starved across 35 sessions"
                min_val_rej = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents "
                        "WHERE cohort_id LIKE ? AND status = 'rejected' "
                        "AND terminal_reason LIKE '%min_position_value%'",
                        (f"%_size_{tier}",),
                    ).fetchone()[0]
                )
                assert min_val_rej == 0, f"Size tier {tier} had {min_val_rej} min_position_value rejections"
        finally:
            conn.close()
    finally:
        runner.close()
