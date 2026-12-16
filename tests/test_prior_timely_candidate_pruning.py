"""Offline regressions for pruning prior-timely signals before candidate validation and synthesis.

Covers the gen_013 Dec 14 -> Dec 15 failure mode where rolling-window strategies
(earnings_call / supply_chain) re-emit an event already evaluated as timely on a
prior session, and DailyRunner previously validated candidate reference bars,
volatility history, enrichment, and horizon committee prompts before per-cohort
``prior_timely_set`` deduplication discarded it.

Uses ``RealWireReplay`` (zero mocks of ``DataAcquisitionService`` or
``DailyRunner._screen_for_horizon``) and denies live network sockets throughout.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import socket
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest

from tests.fixtures.real_payloads.replay import REAL_PAYLOADS_DIR, RealWireReplay
from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.models import MarketBar, SignalRecord
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.price_source import (
    AlpacaSIPPriceSource,
    CandidateBarAttempt,
    CandidateBarResolution,
    YahooActionsBenchmarksSource,
)
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunState,
    DailyRunner,
    _resolve_signal_event_key,
)
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.orchestration.trading_calendar import (
    next_session,
    previous_session,
    session_close,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

_ET = ZoneInfo("America/New_York")


def _after_close(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 17, 0, tzinfo=_ET).astimezone(timezone.utc)


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Live network socket call forbidden in offline tests")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)


def _captured_finnhub_earnings() -> list[dict[str, Any]]:
    payload = json.loads((REAL_PAYLOADS_DIR / "finnhub_live_earnings_news_peers.json").read_text())
    return list(payload["earnings_calendar"]["earningsCalendar"])


def _json_response(req: httpx.Request, payload: Any, status: int = 200) -> httpx.Response:
    body = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        content=body,
        request=req,
    )


def _seed_prior_signal(
    book: Any,
    *,
    epoch_id: str,
    prior_day: date,
    strategy: str,
    ticker: str,
    direction: str,
    event_key: str,
    status: str = "timely",
    signal_payload: dict[str, Any] | None = None,
) -> SignalRecord:
    cutoff = session_close(prior_day)
    ev_at = cutoff - timedelta(hours=2) if status == "timely" else cutoff + timedelta(minutes=30)
    obs_at = ev_at
    sig_id = daily_pipeline.metric_signal_id(epoch_id, strategy, book.policy_id, direction, event_key)
    rec = SignalRecord(
        signal_id=sig_id,
        epoch_id=epoch_id,
        policy_id=book.policy_id,
        event_key=event_key,
        strategy=strategy,
        ticker=ticker,
        direction=direction,
        event_at=ev_at,
        observed_at=obs_at,
        reference_session=prior_day,
        reference_close=Decimal("43.53"),
        decision_at=cutoff if status == "timely" else obs_at,
        evidence_hash=daily_pipeline.stable_id("evh", sig_id),
    )
    payload = signal_payload or {
        "ticker": ticker,
        "strategy": strategy,
        "direction": direction,
        "score": 1.0,
        "metadata": {
            "year": 2026,
            "quarter": 3,
            "report_date": prior_day.isoformat(),
            "published_at": ev_at.isoformat(),
            "observed_at": obs_at.isoformat(),
            "eps_surprise_pct": 12.0,
            "needs_llm_analysis": False,
        },
    }
    journal_payload = {
        "timestamp": prior_day.isoformat(),
        "strategy": strategy,
        "ticker": ticker,
        "direction": direction,
        "score": 1.0,
        "signal_id": sig_id,
        "llm_conviction": 0.0,
        "regime": "normal",
        "traded": False,
        "entry_price": None,
        "metadata": {},
        "status": status,
    }
    book.ledger.record_signal_with_journal(rec, journal_payload, rec.decision_at, {"signal": payload})
    return rec


def _make_vol_frame(end_session: date, rows: int = 35, price: float = 50.0) -> pd.DataFrame:
    days: list[date] = [previous_session(end_session)]
    for _ in range(rows - 1):
        days.append(previous_session(days[-1]))
    days.reverse()
    closes = [price * (1.0 + (0.012 if i % 2 == 0 else -0.008) * ((i % 5) + 1) * 0.25) for i in range(len(days))]
    idx = pd.to_datetime([d.isoformat() for d in days])
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
            "Volume": [100_000] * len(days),
        },
        index=idx,
    )


class _StubCandidatePriceSource:
    """Offline candidate bar resolver recording every requested ticker."""

    def __init__(
        self,
        *,
        missing_tickers: set[str] | None = None,
        bar_close: Decimal = Decimal("50.00"),
    ) -> None:
        self.missing_tickers = {t.upper() for t in (missing_tickers or set())}
        self.bar_close = bar_close
        self.requested_tickers: list[list[str]] = []

    def resolve_candidate_daily_bars(
        self,
        tickers: list[str],
        session: date,
        processed_at: datetime,
        max_age: timedelta,
    ) -> CandidateBarResolution:
        ordered = [t.upper() for t in tickers]
        self.requested_tickers.append(ordered)
        bars: dict[tuple[str, date], MarketBar] = {}
        attempts: list[CandidateBarAttempt] = []
        quarantined: set[str] = set()
        local_failures: dict[str, str] = {}
        for tk in ordered:
            if tk in self.missing_tickers:
                quarantined.add(tk)
                local_failures[tk] = "missing_data"
                attempts.append(
                    CandidateBarAttempt(
                        tk, session, 1, "alpaca_sip", processed_at,
                        None, None, None, None, f"missing raw bar for {tk}/{session}",
                    )
                )
            else:
                bar = MarketBar(
                    tk, session, self.bar_close, self.bar_close + Decimal("1"),
                    self.bar_close - Decimal("1"), self.bar_close,
                    "alpaca_sip", processed_at, False,
                )
                bars[(tk, session)] = bar
                attempts.append(
                    CandidateBarAttempt(
                        tk, session, 1, "alpaca_sip", processed_at,
                        bar.open, bar.high, bar.low, bar.close, None,
                    )
                )
        return CandidateBarResolution(
            bars=bars,
            attempts=tuple(attempts),
            recovered_tickers=frozenset(),
            quarantined_tickers=frozenset(quarantined),
            local_failures=local_failures,
        )


def _pin_pipeline_now(monkeypatch: pytest.MonkeyPatch, target_now: datetime) -> None:
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return target_now if tz is None else target_now.astimezone(tz)

    monkeypatch.setattr(daily_pipeline, "datetime", _FixedDatetime)


def test_real_wire_two_session_prior_timely_missing_sip_bar_stays_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact gen_013 Dec 14 -> Dec 15 offline RealWireReplay reproduction.

    Session 1 (2026-12-07) evaluates and persists the 4 admitted earnings_call
    events as timely across 5k/10k/100k cohorts. Session 2 (2026-12-08) sees the
    same 7-day rolling Finnhub feed re-admit those exact 4 already-timely events,
    while one non-held already-timely ticker has 0 SIP bars on 2026-12-08.

    Because all cohorts already recorded those events as timely on Session 1,
    Session 2 must NOT validate candidate reference bars for them, must NOT write
    a candidate_input_issues row or degrade staging, must NOT pass them into
    PortfolioCommittee.synthesize_horizon, and must produce a clean operational
    report.
    """
    day1 = date(2026, 12, 7)
    day2 = date(2026, 12, 8)
    proc1 = _after_close(day1)
    proc2 = _after_close(day2)

    captured_rows = _captured_finnhub_earnings()
    shifted_rows = [
        {**row, "date": day1.isoformat(), "hour": "bmo"}
        for row in captured_rows
    ]
    # Map all captured earnings symbols to real tape tickers so Session 1 has genuine SIP + Yahoo data.
    tape_cycle = ["AAPL", "ACN", "ADM", "AMZN", "BA", "BAH", "BG", "CBRL", "CF", "CRWD"]
    all_syms = sorted({str(r.get("symbol") or "").strip().upper() for r in shifted_rows if r.get("symbol")})
    aliases = {sym: tape_cycle[i % len(tape_cycle)] for i, sym in enumerate(all_syms)}

    cohorts = [
        CohortConfig("horizon_30d_size_5k", str(tmp_path / "c1"), "30d", "5k", use_llm=False),
        CohortConfig("horizon_30d_size_10k", str(tmp_path / "c2"), "30d", "10k", use_llm=False),
        CohortConfig("horizon_3m_size_10k", str(tmp_path / "c3"), "3m", "10k", use_llm=False),
        CohortConfig("horizon_3m_size_100k", str(tmp_path / "c4"), "3m", "100k", use_llm=False),
    ]
    cfg = GenerationConfig(
        enabled_strategies=("earnings_call",),
    )

    state_dir = tmp_path / "state"
    gen_id = "gen_prior_timely_test"
    commit = "563940844e5e29ed7a119c150b5be6de54169778"

    def _finnhub_day1_override(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.finnhub.io" and req.url.path == "/api/v1/calendar/earnings":
            return _json_response(req, {"earningsCalendar": shifted_rows})
        return None

    # --- Session 1 (2026-12-07): all 4 admitted earnings_call events evaluated as timely ---
    _pin_pipeline_now(monkeypatch, proc1)
    with RealWireReplay(
        session_date=day1.isoformat(),
        now=proc1,
        cache_dir=tmp_path / "yf1",
        ticker_aliases=aliases,
        http_override=_finnhub_day1_override,
    ):
        price_src1 = AlpacaSIPPriceSource(
            sip_source=AlpacaHistoricalSIPSource(),
            actions_source=YahooActionsBenchmarksSource(now=lambda: proc1),
            now=lambda: proc1,
        )
        acq1 = DataAcquisitionService({})
        with DailyRunner(
            cohorts, cfg, generation_id=gen_id, generation_commit=commit,
            state_dir=state_dir, price_source=price_src1, data_acquisition=acq1,
        ) as runner1:
            res1 = runner1.run_daily(day1.isoformat())

    for cname in [c.name for c in cohorts]:
        assert not res1[cname].get("error"), f"Session 1 failed for {cname}: {res1[cname]}"
        assert res1[cname]["execution_valid"] is True, f"Session 1 exec invalid for {cname}: {res1[cname]}"
        assert res1[cname]["staging_valid"] is True, f"Session 1 staging invalid for {cname}: {res1[cname]}"
        assert res1[cname].get("degraded") is False

    # Inspect persisted Session 1 timely earnings_call signals and pick one NON-HELD ticker (PFX analog).
    db_path = state_dir / "generation.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        day1_signals = [
            dict(r)
            for r in conn.execute(
                "SELECT DISTINCT ticker, event_key FROM signals WHERE reference_session = ? AND strategy = 'earnings_call' ORDER BY ticker",
                (day1.isoformat(),),
            ).fetchall()
        ]
        pending_tickers = {
            str(json.loads(r["meta_json"] or "{}").get("ticker", "")).upper()
            for r in conn.execute("SELECT meta_json FROM order_intents WHERE status = 'pending'").fetchall()
        }
        # Also exclude any ticker linked via intent_signals
        pending_tickers |= {
            str(r["ticker"]).upper()
            for r in conn.execute(
                """SELECT DISTINCT s.ticker FROM signals s
                   JOIN intent_signals isg ON isg.signal_id = s.signal_id
                   JOIN order_intents oi ON oi.intent_id = isg.intent_id
                   WHERE oi.status = 'pending'"""
            ).fetchall()
        }
    assert len(day1_signals) == 4, f"Expected 4 timely earnings_call signals on day1, got {day1_signals}"
    day1_tickers = {r["ticker"] for r in day1_signals}
    non_held_day1 = sorted(day1_tickers - pending_tickers)
    # Ensure we definitely have a non-held already-timely ticker (if all 4 were somehow traded, pick one not held;
    # with neutral/policy limits at least one is unheld, or clear pending on one if needed).
    if not non_held_day1:
        # Pick the last ticker and verify test assumption transparently
        pytest.fail(f"Expected at least one non-held timely earnings_call ticker; pending={pending_tickers}")
    pfx_analog = non_held_day1[0]

    # --- Session 2 (2026-12-08): same 4 events re-admitted; pfx_analog returns 0 SIP bars ---
    sip_requested_symbols_day2: list[set[str]] = []
    committee_seen_signals_day2: list[list[dict[str, Any]]] = []
    orig_synth = PortfolioCommittee.synthesize_horizon

    def _spy_synth(self: PortfolioCommittee, *, horizon: str, signals: list[dict[str, Any]], **kw: Any) -> Any:
        committee_seen_signals_day2.append(list(signals))
        return orig_synth(self, horizon=horizon, signals=signals, **kw)

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _spy_synth)

    def _day2_override(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.finnhub.io" and req.url.path == "/api/v1/calendar/earnings":
            return _json_response(req, {"earningsCalendar": shifted_rows})
        if req.url.host == "data.alpaca.markets" and req.url.path == "/v2/stocks/bars":
            syms = {s.strip().upper() for s in req.url.params.get("symbols", "").split(",") if s.strip()}
            sip_requested_symbols_day2.append(syms)
            if pfx_analog in syms:
                # Use replay's real tape bars for all other symbols, and omit ONLY pfx_analog
                # (exact Alpaca SIP row_count=0, pagination_complete=True -> local_proven:missing_data).
                resp = replay2._handle_alpaca_bars(req, req.url.params)
                doc = json.loads(resp.content.decode("utf-8"))
                doc.get("bars", {}).pop(pfx_analog, None)
                return _json_response(req, doc)
        return None

    _pin_pipeline_now(monkeypatch, proc2)
    replay2 = RealWireReplay(
        session_date=day2.isoformat(),
        now=proc2,
        cache_dir=tmp_path / "yf2",
        ticker_aliases=aliases,
        http_override=_day2_override,
    )
    with replay2:
        price_src2 = AlpacaSIPPriceSource(
            sip_source=AlpacaHistoricalSIPSource(),
            actions_source=YahooActionsBenchmarksSource(now=lambda: proc2),
            now=lambda: proc2,
        )
        acq2 = DataAcquisitionService({})
        with DailyRunner(
            cohorts, cfg, generation_id=gen_id, generation_commit=commit,
            state_dir=state_dir, price_source=price_src2, data_acquisition=acq2,
        ) as runner2:
            res2 = runner2.run_daily(day2.isoformat())

    # 1. All cohorts must be valid and non-degraded on Session 2
    for cname in [c.name for c in cohorts]:
        assert not res2[cname].get("error"), f"Session 2 errored for {cname}: {res2[cname]}"
        assert res2[cname]["execution_valid"] is True, f"Session 2 exec invalid for {cname}: {res2[cname]}"
        assert res2[cname]["staging_valid"] is True, f"Session 2 staging invalid for {cname}: {res2[cname]}"
        assert res2[cname].get("degraded") is False, f"Session 2 falsely degraded for {cname}: {res2[cname]}"
        assert res2[cname].get("candidate_bar_quarantines") == []

    # 2. Zero candidate_input_issues rows on Session 2
    with sqlite3.connect(db_path) as conn:
        issues_day2 = conn.execute(
            "SELECT ticker, dependency_kind, payload_json FROM candidate_input_issues WHERE session = ?",
            (day2.isoformat(),),
        ).fetchall()
        health_day2 = conn.execute(
            "SELECT strategy, status FROM strategy_health WHERE session = ?",
            (day2.isoformat(),),
        ).fetchall()
    assert issues_day2 == [], f"Unexpected candidate_input_issues on Session 2: {issues_day2}"
    # strategy_health must still be persisted cleanly (non-silent)
    assert health_day2 and all(st == "signals" for _s, st in health_day2)

    # 3. Alpaca SIP must NEVER have been queried for the non-held already-timely pfx_analog
    assert not any(pfx_analog in syms for syms in sip_requested_symbols_day2), (
        f"Non-held prior-timely ticker {pfx_analog} should not be queried on SIP: {sip_requested_symbols_day2}"
    )

    # 4. PortfolioCommittee.synthesize_horizon must NOT have received any already-timely signals
    for batch in committee_seen_signals_day2:
        assert batch == [], f"Committee received stale prior-timely signals on Session 2: {batch}"

    # 5. Canonical operational report must be CLEAN (using real manifest + frozen config)
    import hashlib

    cfg_dir = tmp_path / "data" / "generations" / gen_id
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "generation-config.json"
    cfg_bytes = json.dumps({"enabled_strategies": ["earnings_call"]}).encode("utf-8")
    cfg_file.write_bytes(cfg_bytes)
    manifest_file = tmp_path / "data" / "generations" / "manifest.json"
    manifest_file.write_text(
        json.dumps({
            "active_generation": gen_id,
            "generations": [{
                "gen_id": gen_id,
                "git_commit": commit,
                "state_dir": str(state_dir),
                "config_file": str(cfg_file),
                "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
            }],
        }),
        encoding="utf-8",
    )
    report = build_operational_report(
        tmp_path,
        gen_id,
        day2.isoformat(),
        expected_cohorts=[c.name for c in cohorts],
    )
    assert report["outcome"] == "clean", (
        f"Expected clean report, got: {report['outcome']} / "
        f"accounting={report.get('accounting_valid')} input_cov={report.get('input_coverage_valid')} "
        f"staging_valid={report.get('staging_valid')} issues={report.get('candidate_input_issues')} "
        f"source_health={report.get('source_health_failures')} diagnostics={report.get('diagnostics')}"
    )
    assert report["staging_valid"] is True
    assert report["accounting_valid"] is True
    assert report["input_coverage_valid"] is True
    assert report["invariant_violations"] == []


def test_genuinely_new_signal_missing_reference_bar_still_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a NEW event_key for the SAME ticker missing its reference bar MUST still degrade."""
    _block_sockets(monkeypatch)
    day1 = date(2026, 8, 3)
    day2 = next_session(day1)
    proc2 = _after_close(day2)
    cutoff2 = session_close(day2)

    cohorts = [CohortConfig("horizon_30d_size_10k", str(tmp_path / "c1"), "30d", "10k", use_llm=False)]
    cfg = GenerationConfig(enabled_strategies=("earnings_call",))
    price_src = _StubCandidatePriceSource(missing_tickers={"PFX"})

    with DailyRunner(
        cohorts, cfg, generation_id="gen_neg_new", generation_commit="a" * 40,
        state_dir=tmp_path / "state", price_source=price_src,
    ) as runner:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
        runner._epoch_id = epoch.epoch_id
        # Seed Q2 earnings as timely on day1
        old_meta = {"year": 2026, "quarter": 2, "report_date": day1.isoformat()}
        old_ek = _resolve_signal_event_key("earnings_call", "PFX", old_meta, day1)
        _seed_prior_signal(
            book, epoch_id=epoch.epoch_id, prior_day=day1,
            strategy="earnings_call", ticker="PFX", direction="neutral",
            event_key=old_ek, status="timely",
        )
        # On day2, PFX emits a brand-new Q3 earnings event_key
        new_sig = {
            "ticker": "PFX",
            "strategy": "earnings_call",
            "direction": "long",
            "score": 1.0,
            "metadata": {
                "year": 2026, "quarter": 3, "report_date": day2.isoformat(),
                "published_at": (cutoff2 - timedelta(hours=1)).isoformat(),
                "observed_at": (cutoff2 - timedelta(hours=1)).isoformat(),
            },
        }
        state = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=proc2,
            epoch_id=epoch.epoch_id,
            valid=[book],
            horizon_signals={"30d": ([new_sig], {"overall_regime": "normal"}, [])},
        )
        early = runner._run_candidate_reference_validation(state)
        assert early is None
        assert price_src.requested_tickers == [["PFX"]]
        assert state.candidate_bar_quarantines == ["PFX"]
        issues = runner._metric_store.read_candidate_input_issues(epoch.epoch_id, day2)
        assert len(issues) == 1
        assert issues[0].ticker == "PFX"
        assert issues[0].dependency_kind == "reference_bar"
        assert issues[0].reason_code == "missing_data"


def test_prior_cutoff_late_signal_not_pruned_and_still_validates_reference_bar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a prior cutoff-late signal is NOT in prior_timely_set and MUST still validate."""
    _block_sockets(monkeypatch)
    day1 = date(2026, 8, 3)
    day2 = next_session(day1)
    proc2 = _after_close(day2)
    cutoff1 = session_close(day1)

    cohorts = [CohortConfig("horizon_30d_size_10k", str(tmp_path / "c1"), "30d", "10k", use_llm=False)]
    cfg = GenerationConfig(enabled_strategies=("earnings_call",))
    price_src = _StubCandidatePriceSource(missing_tickers={"PFX"})

    with DailyRunner(
        cohorts, cfg, generation_id="gen_neg_late", generation_commit="a" * 40,
        state_dir=tmp_path / "state", price_source=price_src,
    ) as runner:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
        runner._epoch_id = epoch.epoch_id
        late_meta = {
            "year": 2026, "quarter": 3, "report_date": day1.isoformat(),
            "published_at": (cutoff1 + timedelta(minutes=30)).isoformat(),
            "observed_at": (cutoff1 + timedelta(minutes=30)).isoformat(),
        }
        late_ek = _resolve_signal_event_key("earnings_call", "PFX", late_meta, day1)
        _seed_prior_signal(
            book, epoch_id=epoch.epoch_id, prior_day=day1,
            strategy="earnings_call", ticker="PFX", direction="long",
            event_key=late_ek, status="cutoff-late",
        )
        carried_sig = {
            "ticker": "PFX",
            "strategy": "earnings_call",
            "direction": "long",
            "score": 1.0,
            "metadata": dict(late_meta),
        }
        state = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=proc2,
            epoch_id=epoch.epoch_id,
            valid=[book],
            horizon_signals={"30d": ([carried_sig], {"overall_regime": "normal"}, [])},
        )
        early = runner._run_candidate_reference_validation(state)
        assert early is None
        assert price_src.requested_tickers == [["PFX"]]
        assert state.candidate_bar_quarantines == ["PFX"]


def test_mixed_old_and_new_events_same_ticker_prunes_only_old_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same ticker with one prior-timely event and one new event keeps the new event and still validates ticker."""
    _block_sockets(monkeypatch)
    day1 = date(2026, 8, 3)
    day2 = next_session(day1)
    proc2 = _after_close(day2)
    cutoff2 = session_close(day2)

    cohorts = [CohortConfig("horizon_30d_size_10k", str(tmp_path / "c1"), "30d", "10k", use_llm=False)]
    cfg = GenerationConfig(enabled_strategies=("supply_chain",))
    price_src = _StubCandidatePriceSource()

    with DailyRunner(
        cohorts, cfg, generation_id="gen_mixed", generation_commit="a" * 40,
        state_dir=tmp_path / "state", price_source=price_src,
    ) as runner:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
        runner._epoch_id = epoch.epoch_id

        old_meta = {
            "article_id": "sc-old-amd",
            "published_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
            "observed_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
        }
        old_ek = _resolve_signal_event_key("supply_chain", "AMD", old_meta, day1)
        _seed_prior_signal(
            book, epoch_id=epoch.epoch_id, prior_day=day1,
            strategy="supply_chain", ticker="AMD", direction="short",
            event_key=old_ek, status="timely",
        )

        old_sig = {"ticker": "AMD", "strategy": "supply_chain", "direction": "short", "score": 0.6, "metadata": old_meta}
        new_sig = {
            "ticker": "AMD", "strategy": "supply_chain", "direction": "short", "score": 0.6,
            "metadata": {
                "article_id": "sc-new-amd",
                "published_at": (cutoff2 - timedelta(hours=1)).isoformat(),
                "observed_at": (cutoff2 - timedelta(hours=1)).isoformat(),
            },
        }
        state = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=proc2,
            epoch_id=epoch.epoch_id,
            valid=[book],
            horizon_signals={"30d": ([old_sig, new_sig], {"overall_regime": "normal"}, [])},
        )
        early = runner._run_candidate_reference_validation(state)
        assert early is None
        assert price_src.requested_tickers == [["AMD"]]
        remaining = state.horizon_signals["30d"][0]
        assert len(remaining) == 1
        assert remaining[0]["metadata"]["article_id"] == "sc-new-amd"


def test_asymmetric_cohorts_keep_signal_when_any_valid_cohort_lacks_prior_timely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If Book A has prior_timely but Book B on the same horizon does not, reference validation MUST run."""
    _block_sockets(monkeypatch)
    day1 = date(2026, 8, 3)
    day2 = next_session(day1)
    proc2 = _after_close(day2)

    # Assign distinct policy_ids on a shared DB (below) so book_a and book_b have independent prior_timely_sets.
    cohorts = [
        CohortConfig(
            "horizon_30d_strat_earnings_call", str(tmp_path / "c1"), "30d", "10k",
            use_llm=False, allowed_strategies=("earnings_call",),
        ),
        CohortConfig(
            "horizon_30d_strat_earnings_call_b", str(tmp_path / "c2"), "30d", "50k",
            use_llm=False, allowed_strategies=("earnings_call",),
        ),
    ]
    cfg = GenerationConfig(
        cohort_layout="isolated",
        enabled_strategies=("earnings_call",),
    )
    price_src = _StubCandidatePriceSource()

    with DailyRunner(
        cohorts, cfg, generation_id="gen_asym", generation_commit="a" * 40,
        state_dir=tmp_path / "state", price_source=price_src,
    ) as runner:
        book_a, book_b = runner.cohorts
        book_a.policy_id = "policy-30d-a"
        book_b.policy_id = "policy-30d-b"
        epoch = book_a.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
        runner._epoch_id = epoch.epoch_id

        meta = {
            "year": 2026, "quarter": 3, "report_date": day1.isoformat(),
            "published_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
            "observed_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
        }
        ek = _resolve_signal_event_key("earnings_call", "PFX", meta, day1)
        # Seed ONLY in book_a, NOT in book_b
        _seed_prior_signal(
            book_a, epoch_id=epoch.epoch_id, prior_day=day1,
            strategy="earnings_call", ticker="PFX", direction="long",
            event_key=ek, status="timely",
        )
        sig = {"ticker": "PFX", "strategy": "earnings_call", "direction": "long", "score": 1.0, "metadata": meta}
        state = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=proc2,
            epoch_id=epoch.epoch_id,
            valid=[book_a, book_b],
            horizon_signals={"30d": ([sig], {"overall_regime": "normal"}, [])},
        )
        early = runner._run_candidate_reference_validation(state)
        assert early is None
        # Must NOT prune because book_b still needs PFX!
        assert price_src.requested_tickers == [["PFX"]]
        assert len(state.horizon_signals["30d"][0]) == 1


def test_stage_daily_results_excludes_prior_timely_from_committee_synthesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct _stage_daily_results call must exclude prior-timely signals before synthesize_horizon."""
    _block_sockets(monkeypatch)
    day1 = date(2026, 8, 3)
    day2 = next_session(day1)
    cutoff2 = session_close(day2)
    proc2 = _after_close(day2)

    cohorts = [CohortConfig("horizon_30d_size_10k", str(tmp_path / "c1"), "30d", "10k", use_llm=False)]
    cfg = GenerationConfig(enabled_strategies=("earnings_call", "govt_contracts"))

    seen_committee: list[list[dict[str, Any]]] = []

    def _spy_synth(self: PortfolioCommittee, *, horizon: str, signals: list[dict[str, Any]], **_kw: Any) -> list[Any]:
        seen_committee.append(list(signals))
        return []

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _spy_synth)

    with DailyRunner(
        cohorts, cfg, generation_id="gen_comm", generation_commit="a" * 40,
        state_dir=tmp_path / "state",
    ) as runner:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
        runner._epoch_id = epoch.epoch_id

        old_meta = {
            "year": 2026, "quarter": 3, "report_date": day1.isoformat(),
            "published_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
            "observed_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
        }
        old_ek = _resolve_signal_event_key("earnings_call", "DOYU", old_meta, day1)
        _seed_prior_signal(
            book, epoch_id=epoch.epoch_id, prior_day=day1,
            strategy="earnings_call", ticker="DOYU", direction="short",
            event_key=old_ek, status="timely",
        )

        old_sig = {"ticker": "DOYU", "strategy": "earnings_call", "direction": "short", "score": 1.0, "metadata": old_meta}
        new_sig = {
            "ticker": "MDLN", "strategy": "govt_contracts", "direction": "long", "score": 0.5,
            "metadata": {
                "source": "usaspending",
                "award_id": "AWD-NEW-1",
                "published_at": (cutoff2 - timedelta(hours=1)).isoformat(),
                "observed_at": (cutoff2 - timedelta(hours=1)).isoformat(),
            },
        }
        mdln_bar = MarketBar("MDLN", day2, Decimal("40"), Decimal("42"), Decimal("39"), Decimal("41"), "alpaca_sip", proc2, False)
        book.ledger.record_marks(day2, {"MDLN": mdln_bar}, proc2, persist_all=True)
        book.marked_account = book.ledger.snapshot_account(day2, epoch.epoch_id, proc2)
        book.ledger.record_session_complete(day2, proc2)

        monkeypatch.setattr(runner, "_fetch_enrichment", lambda _sigs: {})
        state = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=proc2,
            epoch_id=epoch.epoch_id,
            valid=[book],
            horizon_signals={"30d": ([old_sig, new_sig], {"overall_regime": "normal"}, [])},
            governed_reference_bars={"MDLN": mdln_bar},
            shared_volatility_evidence={"MDLN": 0.25},
        )
        res = runner._stage_daily_results(state)
        assert not res["horizon_30d_size_10k"].get("error"), res["horizon_30d_size_10k"]
        assert res["horizon_30d_size_10k"]["staging_valid"] is True
        assert len(seen_committee) == 1
        assert [s["ticker"] for s in seen_committee[0]] == ["MDLN"]


def test_prior_timely_missing_volatility_does_not_degrade_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An already-timely non-held candidate missing Yahoo volatility history must not quarantine/degrade."""
    day1 = date(2026, 12, 7)
    day2 = date(2026, 12, 8)
    proc2 = _after_close(day2)

    cohorts = [CohortConfig("horizon_30d_size_10k", str(tmp_path / "c1"), "30d", "10k", use_llm=False)]
    cfg = GenerationConfig(enabled_strategies=("earnings_call",))
    price_src = _StubCandidatePriceSource()

    with RealWireReplay(session_date=day2.isoformat(), now=proc2, cache_dir=tmp_path / "yf") as replay:
        with DailyRunner(
            cohorts, cfg, generation_id="gen_vol_prune", generation_commit="a" * 40,
            state_dir=tmp_path / "state", price_source=price_src,
        ) as runner:
            book = runner.cohorts[0]
            epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, day1)
            runner._epoch_id = epoch.epoch_id

            old_meta = {
                "year": 2026, "quarter": 3, "report_date": day1.isoformat(),
                "published_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
                "observed_at": (session_close(day1) - timedelta(hours=1)).isoformat(),
            }
            old_ek = _resolve_signal_event_key("earnings_call", "LAKE", old_meta, day1)
            _seed_prior_signal(
                book, epoch_id=epoch.epoch_id, prior_day=day1,
                strategy="earnings_call", ticker="LAKE", direction="long",
                event_key=old_ek, status="timely",
            )
            # Seed healthy peer SPY in price_cache; LAKE is absent from both price_cache and real tape
            runner.data_acquisition.price_cache["SPY"] = _make_vol_frame(day2)
            spy_bar = MarketBar("SPY", day2, Decimal("500"), Decimal("502"), Decimal("499"), Decimal("501"), "alpaca_sip", proc2, False)

            old_sig = {"ticker": "LAKE", "strategy": "earnings_call", "direction": "long", "score": 1.0, "metadata": old_meta}
            state = DailyRunState(
                owner=runner,
                trading_date=day2.isoformat(),
                session=day2,
                processed_at=proc2,
                epoch_id=epoch.epoch_id,
                valid=[book],
                shared_data={"yfinance": {"prices": {"SPY": runner.data_acquisition.price_cache["SPY"]}}},
                horizon_signals={"30d": ([old_sig], {"overall_regime": "normal"}, [])},
                governed_reference_bars={"SPY": spy_bar},
            )
            assert runner._run_candidate_reference_validation(state) is None
            assert runner._run_candidate_volatility_validation(state) is None
            assert price_src.requested_tickers == []
            fetched_yf_syms = {t for call in replay.yfinance_calls for t in call.get("tickers", ())}
            assert "LAKE" not in fetched_yf_syms
            assert state.volatility_quarantines == set()
            assert runner._metric_store.read_candidate_input_issues(epoch.epoch_id, day2) == ()
