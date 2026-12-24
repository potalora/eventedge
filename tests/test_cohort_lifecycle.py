"""Authoritative multi-day cohort & candidate-bar lifecycle tests."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import sqlite3
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tests.helpers.pipeline_harness import empty_data_acquisition
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import AdjustedClose, CandidateBarAttempt, CandidateBarResolution
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import CohortConfig, DailyRunner, _issue_reference
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading_calendar import is_session, next_session, previous_session, session_close

COMMITTEE_TARGET = "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon"


class FakeStrategy:
    name, track, data_sources = "fake_strat", "paper_trade", ["yfinance"]

    def __init__(self, hold_days: int = 10, ticker: str = "AAPL", score: float = 5.0):
        self._hold_days, self._ticker, self._score = hold_days, ticker, score

    def get_param_space(self, horizon: str = "30d"):
        return {"hold_days": (5, 30)}

    def get_default_params(self, horizon: str = "30d"):
        return {"hold_days": self._hold_days}

    def screen(self, data, trading_date, params):
        return [Candidate(ticker=self._ticker, date=trading_date, direction="long", score=self._score,
                          metadata={"source": "test", "event_key": f"{self.name}:{trading_date}", "observed_at": f"{trading_date}T19:00:00+00:00"})]

    def check_exit(self, ticker, entry_price, current_price, holding_days, params, data, direction="long"):
        if holding_days >= params.get("hold_days", self._hold_days):
            return True, "hold_period"
        ret = (current_price - entry_price) / entry_price if entry_price > 0 else 0
        return (True, "stop_loss") if (ret if direction == "long" else -ret) <= -0.10 else (False, "")

    def build_propose_prompt(self, context):
        return "test"


class FakeStrategy2(FakeStrategy):
    name = "fake_strat_2"

    def __init__(self):
        super().__init__(ticker="MSFT", score=3.0)


class _HealthPaddingStrategy:
    track, data_sources = "paper_trade", []

    def __init__(self, name: str) -> None:
        self.name = name

    def get_default_params(self, horizon: str = "30d") -> dict:
        return {}

    def screen(self, data, trading_date, params) -> list[Candidate]:
        return []

    def check_exit(self, *a, **kw):
        return False, ""

    def build_propose_prompt(self, context):
        return "fixture"


def _with_health_padding(strategies: list[object]) -> list[object]:
    names, idx = {s.name for s in strategies}, 1
    while len(strategies) < 12:
        name = f"fixture_health_padding_{idx}"
        idx += 1
        if name not in names:
            strategies.append(_HealthPaddingStrategy(name))
            names.add(name)
    return strategies


def _synthetic_close_history(tickers, start: date, end: date) -> CloseHistoryResult:
    sessions, cur = [], start if is_session(start) else next_session(start)
    while cur <= end:
        sessions.append(cur)
        cur = next_session(cur)
    idx = pd.DatetimeIndex([pd.Timestamp(d) for d in sessions])
    closes = {}
    for t in tickers:
        rng, prices = np.random.RandomState(42 + abs(hash(t)) % 10000), [100.0]
        for r in rng.normal(0.001, 0.01, size=max(0, len(idx) - 1)):
            prices.append(prices[-1] * (1.0 + r))
        closes[t] = pd.DataFrame({"Close": prices[: len(idx)], "Volume": [1_000_000] * len(idx)}, index=idx)
    return CloseHistoryResult(closes=closes, missing=(), provider_outage=False)


class AuthoritativePriceSource:
    """Exact raw/action/adjusted/SIP fixture with call accounting."""

    def __init__(self):
        self.raw_calls: list[tuple[tuple[str, ...], date]] = []
        self.action_calls: list[tuple[tuple[str, ...], date]] = []
        self.benchmark_calls: list[date] = []
        self._raw_at: dict[date, datetime] = {}
        self._bm_at: dict[date, datetime] = {}

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, adjusted=False):
        assert start_session == end_session_inclusive and adjusted is False
        self.raw_calls.append((tuple(sorted(tickers)), start_session))
        at = self._raw_at.setdefault(start_session, max(datetime.now(timezone.utc), session_close(start_session) + timedelta(minutes=20)))
        return {(t, start_session): MarketBar(t, start_session, Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"), "alpaca-sip-1d-raw", at, False) for t in tickers}

    def get_corporate_actions(self, tickers, session):
        self.action_calls.append((tuple(sorted(tickers)), session))
        return []

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        self.benchmark_calls.append(end_session_inclusive)
        at = self._bm_at.setdefault(end_session_inclusive, max(datetime.now(timezone.utc), session_close(end_session_inclusive) + timedelta(minutes=20)))
        return {(s, d): AdjustedClose(s, d, Decimal("650") if s == "SPY" else Decimal("91"), "yfinance-adjusted", at, previous_session(d), Decimal("650") if s == "SPY" else Decimal("91")) for s in symbols for d in (start_session, end_session_inclusive)}

    def fetch_close_history(self, tickers, start, end, *, adjustment="split", now=None):
        return _synthetic_close_history(tickers, start, end)


def _cohort_config(tmp_path, name: str, horizon: str = "30d") -> CohortConfig:
    return CohortConfig(name=name, state_dir=str(tmp_path / name), horizon=horizon, size_profile="5k", use_llm=False)


def _authoritative_orchestrator(tmp_path, cohorts=1, hold_days=2, strategy_modules=None, model="gemini-4-hydrogen", *, cohort_configs=None, source=None, state_dir_override=None):
    source = source or AuthoritativePriceSource()
    configs = cohort_configs or [_cohort_config(tmp_path, f"cohort_{i}") for i in range(cohorts)]
    config = replace(
        DEFAULT_GENERATION_CONFIG,
        bounded_model={"sonnet": "gemini-4-hydrogen", "opus": "gemini-4-neon"}.get(model, model),
        blocked_tickers=(), total_capital=5000.0,
        paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY", "BIL"), bar_max_age_hours=24),
        risk_gate=replace(DEFAULT_GENERATION_CONFIG.risk_gate, min_position_value=1.0, max_position_pct=0.5, max_positions=5),
    )
    active = _with_health_padding(list(strategy_modules if strategy_modules is not None else [FakeStrategy(hold_days=hold_days), FakeStrategy2()]))
    orch = DailyRunner(configs, config, generation_id="gen_test", generation_commit="test-commit", state_dir=state_dir_override or (tmp_path / "base"), data_acquisition=empty_data_acquisition(config, price_source=source), price_source=source, strategies=[])
    orch.strategies, orch._active_strategy_names = active, frozenset(s.name for s in active)
    orch._fetch_enrichment = lambda *_a, **_kw: {}
    return orch, source


def _committee(*args, **kwargs):
    sigs = args[1] if len(args) >= 2 and isinstance(args[0], str) else (args[0] if args else kwargs.get("signals", []))
    return [] if not sigs else [TradeRecommendation(sigs[0]["ticker"], sigs[0]["direction"], 0.20, 0.6, "fixture", [sigs[0]["strategy"]])]


class _CandidateLifecycleStrategy(FakeStrategy):
    name = "candidate_lifecycle"

    def __init__(self, first_session: date, *, overlap_only: bool = False, later_tickers=("ALX", "MSFT")):
        super().__init__()
        self._first_session, self._overlap_only, self._later_tickers = first_session, overlap_only, later_tickers

    def screen(self, data, trading_date, params):
        tickers = ("AAPL",) if date.fromisoformat(trading_date) == self._first_session or self._overlap_only else self._later_tickers
        return [Candidate(ticker=t, date=trading_date, direction="long", score=5.0, metadata={"source": "fixture", "event_key": f"candidate-lifecycle:{t}:{trading_date}", "observed_at": f"{trading_date}T19:00:00+00:00"}) for t in tickers]


class _CandidateRecoveryPriceSource:
    def __init__(self, outcome: str = "quarantined", *, failure_ticker: str = "ALX") -> None:
        self._gov, self.outcome, self.failure_ticker = AuthoritativePriceSource(), outcome, failure_ticker
        self.governed_invalid: bool | str = False
        self.candidate_calls: list[tuple[tuple[str, ...], date]] = []

    def __getattr__(self, name: str):
        return getattr(self._gov, name)

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, adjusted=False):
        bars = self._gov.get_daily_bars(tickers, start_session, end_session_inclusive, adjusted)
        bad = "AAPL" if self.governed_invalid is True else self.governed_invalid
        corrupt = bad if (bad and bad in tickers) else (self.failure_ticker if self.failure_ticker in tickers and self.outcome in {"quarantined", "recovered"} else None)
        if corrupt:
            b = bars[(corrupt, start_session)]
            bars[(corrupt, start_session)] = MarketBar(b.ticker, b.session, b.open, Decimal("102"), b.low, Decimal("103"), b.source, b.fetched_at, b.adjusted)
        return bars

    def resolve_candidate_daily_bars(self, tickers, session, processed_at, max_age=timedelta(hours=24)):
        req = tuple(sorted(tickers))
        self.candidate_calls.append((req, session))
        bars = self._gov.get_daily_bars(list(req), session, session, adjusted=False)
        attempts, recovered, quarantined = [], set(), set()
        for t in req:
            b = bars[(t, session)]
            if t != self.failure_ticker or self.outcome == "valid":
                attempts.append(CandidateBarAttempt(t, session, 1, b.source, b.fetched_at, b.open, b.high, b.low, b.close, None))
                continue
            err = f"incoherent {t} candidate bar"
            retry_err = None if self.outcome == "recovered" else err
            attempts.extend((
                CandidateBarAttempt(t, session, 1, b.source, processed_at, b.open, Decimal("102"), b.low, Decimal("103"), err),
                CandidateBarAttempt(t, session, 2, b.source, b.fetched_at, b.open, b.high, b.low, b.close if retry_err is None else Decimal("103"), retry_err),
            ))
            if retry_err is None:
                recovered.add(t)
            else:
                quarantined.add(t)
                bars.pop((t, session))
        return CandidateBarResolution(bars, tuple(attempts), frozenset(recovered), frozenset(quarantined))


def _candidate_orch(tmp_path, source, *, overlap_only=False, later_tickers=("ALX", "MSFT")):
    first = date(2026, 3, 30)
    configs = [_cohort_config(tmp_path, "horizon_30d", "30d"), _cohort_config(tmp_path, "horizon_3m", "3m")]
    orch, _ = _authoritative_orchestrator(tmp_path, strategy_modules=[_CandidateLifecycleStrategy(first, overlap_only=overlap_only, later_tickers=later_tickers)], cohort_configs=configs, source=source)
    return orch, first


class TestMultiDaySimulation:
    def test_30_day_lifecycle_and_disabled_cohort_divergence(self, tmp_path):
        orch, _ = _authoritative_orchestrator(tmp_path / "sim", hold_days=2)
        sessions = [date(2026, 3, 30)]
        for _ in range(5):
            sessions.append(next_session(sessions[-1]))
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            daily = [orch.run_daily(s.isoformat()) for s in sessions]
        fills = orch.cohorts[0].ledger.read_fills()
        assert daily[0]["cohort_0"]["trades_opened"] == [] and fills[0].session == sessions[1] and fills[0].side == "buy"
        assert any(f.side == "sell" for f in fills) and len(orch.cohorts[0].ledger.read_snapshots(valid_only=True)) == len(sessions)

        orch2, src2 = _authoritative_orchestrator(tmp_path / "div", cohorts=2)
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            res2 = orch2.run_daily(sessions[0].isoformat())
        assert set(res2) == {"cohort_0", "cohort_1"} and len(src2.benchmark_calls) == 1 and src2.raw_calls == [(("AAPL", "MSFT"), sessions[0])]
        assert all(not hasattr(c.executor, "_adaptive_confidence") for c in orch2.cohorts)


class TestCandidateBarLifecycle:
    @pytest.mark.parametrize(("later_tickers", "failure_ticker", "expected_staged"), [(("ALX", "MSFT"), "ALX", ["MSFT"]), (("NCL", "UI", "ZKH"), "UI", ["NCL", "ZKH"])])
    def test_candidate_quarantine_preserves_p0_and_filters_every_horizon(self, tmp_path, later_tickers, failure_ticker, expected_staged):
        src = _CandidateRecoveryPriceSource("quarantined", failure_ticker=failure_ticker)
        orch, first = _candidate_orch(tmp_path, src, later_tickers=later_tickers)
        session, staged, orig = next_session(first), {}, orch._stage_cohort_in_tx
        orch._stage_cohort_in_tx = lambda b, s, ep, cu, el, sigs, *a, **kw: (staged.__setitem__(b.config.name, [x["ticker"] for x in sigs]), orig(b, s, ep, cu, el, sigs, *a, **kw))[1]

        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch.run_daily(first.isoformat())
            result = orch.run_daily(session.isoformat())

        assert staged == {"horizon_30d": expected_staged, "horizon_3m": expected_staged}
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, session)
        assert [(i.ticker, i.dependency_kind, i.reason_code) for i in issues] == [(failure_ticker, "reference_bar", "invalid_data")]
        expected_ref = [_issue_reference(issues[0], sorted(result))]
        assert all(not r["error"] and r["degraded"] and r["execution_valid"] and not r["staging_valid"] and r["candidate_bar_quarantines"] == [failure_ticker] and r["candidate_input_issues"] == expected_ref for r in result.values())
        assert orch.generation_db.load_epoch(orch._epoch_id).status == "open"
        assert {rec.status for rec in orch.generation_db.read_strategy_health(orch._epoch_id, session=session) if rec.strategy == "candidate_lifecycle"} == {"signals"}
        regime = orch.generation_db.load_latest_regime()
        assert regime["execution_valid"] and not regime["staging_valid"] and regime["candidate_bar_quarantines"] == [failure_ticker]
        for book in orch.cohorts:
            led = book.ledger
            assert not any(sig.ticker == failure_ticker for sig in led.read_signals(session, session, epoch_id=orch._epoch_id))
            assert led._connection.execute("SELECT COUNT(*) FROM order_intents WHERE json_extract(meta_json, '$.ticker') = ?", (failure_ticker,)).fetchone()[0] == 0
            assert not any(rec.get("ticker") == failure_ticker for rec in (led.committee_decision(session, orch._epoch_id, book.policy_id) or {}).get("recommendations", ()))
            assert led._connection.execute("SELECT COUNT(*) FROM marks WHERE ticker = ? AND session = ?", (failure_ticker, session.isoformat())).fetchone()[0] == 0
            assert led._connection.execute("SELECT COUNT(*) FROM fills f JOIN intent_signals l ON l.intent_id = f.intent_id JOIN signals s ON s.signal_id = l.signal_id WHERE s.ticker = ? AND f.session = ?", (failure_ticker, session.isoformat())).fetchone()[0] == 0

    def test_recovered_candidate_reaches_staging_and_governed_overlap_reuses_p0_bar(self, tmp_path):
        src = _CandidateRecoveryPriceSource("recovered")
        orch, first = _candidate_orch(tmp_path / "rec", src)
        staged, orig, first_name = [], orch._stage_cohort_in_tx, orch.cohorts[0].config.name
        orch._stage_cohort_in_tx = lambda b, s, ep, cu, el, sigs, *a, **kw: (staged.extend(x["ticker"] for x in sigs) if b.config.name == first_name else None, orig(b, s, ep, cu, el, sigs, *a, **kw))[1]
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch.run_daily(first.isoformat())
            staged.clear()
            res = orch.run_daily(next_session(first).isoformat())
        assert staged == ["ALX", "MSFT"] and all(v["staging_valid"] for v in res.values())

        src2 = _CandidateRecoveryPriceSource("valid")
        orch2, first2 = _candidate_orch(tmp_path / "ovl", src2, overlap_only=True)
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch2.run_daily(first2.isoformat())
            before = len(src2.candidate_calls)
            res2 = orch2.run_daily(next_session(first2).isoformat())
        assert len(src2.candidate_calls) == before and all(v["staging_valid"] for v in res2.values())
        assert orch2.generation_db.read_candidate_input_issues(orch2._epoch_id, next_session(first2)) == ()

    @pytest.mark.parametrize("bad_kind", ("extra_governed_bar", "bar_and_quarantined", "successful_quarantine", "ohlc_mismatch", "ticker_mismatch"))
    def test_invalid_candidate_bar_resolution_never_reaches_staging(self, tmp_path, bad_kind):
        src = _CandidateRecoveryPriceSource("valid")
        orch, first = _candidate_orch(tmp_path, src)
        session, orig_res, orig_stage, stage_calls = next_session(first), src.resolve_candidate_daily_bars, orch._stage_cohort_in_tx, [0]
        orch._stage_cohort_in_tx = lambda b, sess, *a, **kw: (stage_calls.__setitem__(0, stage_calls[0] + int(sess == session)), orig_stage(b, sess, *a, **kw))[1]

        def _corrupt(*a, **kw):
            r = orig_res(*a, **kw)
            bars = dict(r.bars)
            if bad_kind == "extra_governed_bar":
                cb = next(iter(bars.values()))
                bars[("AAPL", session)] = MarketBar("AAPL", session, cb.open, cb.high, cb.low, cb.close, cb.source, cb.fetched_at, False)
                return CandidateBarResolution(bars, r.attempts, r.recovered_tickers, r.quarantined_tickers)
            if bad_kind in {"bar_and_quarantined", "successful_quarantine"}:
                if bad_kind == "successful_quarantine":
                    bars.pop(("ALX", session), None)
                return CandidateBarResolution(bars, r.attempts, r.recovered_tickers, frozenset({"ALX"}))
            ob = bars[("ALX", session)]
            bars[("ALX", session)] = MarketBar("ZKH" if bad_kind == "ticker_mismatch" else "ALX", session, ob.open, ob.high + Decimal("1") if bad_kind == "ohlc_mismatch" else ob.high, ob.low, ob.close, ob.source, ob.fetched_at, False)
            return CandidateBarResolution(bars, r.attempts, r.recovered_tickers, r.quarantined_tickers)

        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch.run_daily(first.isoformat())
            src.resolve_candidate_daily_bars = _corrupt
            res = orch.run_daily(session.isoformat())
        assert stage_calls[0] == 0 and orch.generation_db.read_candidate_input_issues(orch._epoch_id, session) == () and orch.generation_db.load_epoch(orch._epoch_id).status == "open"
        for item in res.values():
            assert item["error"] and item["execution_valid"] and not item["staging_valid"]
            assert ("candidate/governed classification conflict" in item["invalid_reason"] and "AAPL" in item["invalid_reason"]) if bad_kind == "extra_governed_bar" else (item["invalid_reason"] == "candidate reference-bar validation failed")

    def test_benchmark_candidate_raw_bar_and_decoupled_benchmark_vs_held_fail_closed(self, tmp_path):
        class _SpyStrat(_CandidateLifecycleStrategy):
            def screen(self, data, td, params):
                return [Candidate(ticker="SPY", date=td, direction="long", score=5.0, metadata={"source": "bm", "event_key": f"bm:SPY:{td}", "observed_at": f"{td}T19:00:00+00:00"})]

        src, first = _CandidateRecoveryPriceSource("valid"), date(2026, 3, 30)
        orch, _ = _authoritative_orchestrator(tmp_path / "spy", strategy_modules=[_SpyStrat(first)], source=src)
        ref_bars, orig = [], orch._stage_cohort_in_tx
        orch._stage_cohort_in_tx = lambda b, s, ep, cu, el, sig, na, reg, sd, rb, *a, **kw: (ref_bars.append(dict(rb)), orig(b, s, ep, cu, el, sig, na, reg, sd, rb, *a, **kw))[1]
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            res = orch.run_daily(first.isoformat())
        assert src.candidate_calls == [(("SPY",), first)] and not res["cohort_0"]["error"] and res["cohort_0"]["staging_valid"] and ref_bars[0]["SPY"].adjusted is False

        src2 = _CandidateRecoveryPriceSource("valid")
        orch2, _ = _authoritative_orchestrator(tmp_path / "bm", strategy_modules=[_CandidateLifecycleStrategy(first)], source=src2)
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            assert orch2.run_daily(first.isoformat())["cohort_0"]["execution_valid"]
            s2, orig_bm = next_session(first), src2._gov.get_total_return_closes
            src2.get_total_return_closes = lambda *a, **kw: (_ for _ in ()).throw(SourceFetchError("benchmark outage"))
            assert orch2.run_daily(s2.isoformat())["cohort_0"]["execution_valid"] and orch2.generation_db.load_epoch(orch2._epoch_id).status == "open"
            src2.get_total_return_closes, src2.governed_invalid = orig_bm, "AAPL"
            res3 = orch2.run_daily(next_session(s2).isoformat())
        assert all(v["error"] and not v["degraded"] and not v["execution_valid"] and not v["staging_valid"] and v["candidate_bar_quarantines"] == [] for v in res3.values())
        epoch = orch2.generation_db.load_epoch(orch2._epoch_id)
        assert epoch.status == "invalid" and epoch.boundary_reason == "critical_market_data_gap"

    def test_replay_tamper_conflicting_p0_bars_secret_and_post_quarantine_vol_failure(self, tmp_path, caplog):
        # 1. Equal replay with 0 I/O + tampered issue fails closed without provider I/O.
        src = _CandidateRecoveryPriceSource("quarantined")
        orch, first = _candidate_orch(tmp_path / "replay", src)
        session = next_session(first)
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch.run_daily(first.isoformat())
            orch.run_daily(session.isoformat())
            after = len(src.candidate_calls)
            src.resolve_candidate_daily_bars = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("called on replay"))
            assert all(r["replayed"] and not r["error"] and r["degraded"] and not r["staging_valid"] and r["candidate_bar_quarantines"] == ["ALX"] for r in orch.run_daily(session.isoformat()).values())
            with sqlite3.connect(orch.generation_db.path) as conn:
                payload = json.loads(conn.execute("SELECT payload_json FROM candidate_input_issues").fetchone()[0])
                payload["returned_history_digest"] = "sha256:" + "0" * 64
                conn.execute("UPDATE candidate_input_issues SET payload_json = ?", (json.dumps(payload, sort_keys=True, separators=(",", ":")),))
            tampered = orch.run_daily(session.isoformat())["horizon_3m"]
        assert len(src.candidate_calls) == after and tampered["replayed"] and tampered["execution_valid"] and not tampered["staging_valid"] and tampered["degraded"] and orch.generation_db.load_epoch(orch._epoch_id).status == "open"

        # 2. Unequal completed vs unfinished P0 reference bars raises ValueError.
        src2 = _CandidateRecoveryPriceSource("valid")
        orch2, first2 = _candidate_orch(tmp_path / "conflict", src2, overlap_only=True)
        orig_bars = orch2.cohorts[1].executor.validated_execution_reference_bars
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch2.run_daily(first2.isoformat())
            orch2.cohorts[1].executor.validated_execution_reference_bars = lambda *a, **kw: {**orig_bars(*a, **kw), "AAPL": replace(orig_bars(*a, **kw)["AAPL"], high=orig_bars(*a, **kw)["AAPL"].high + Decimal("1"), close=orig_bars(*a, **kw)["AAPL"].close + Decimal("1"))}
            with pytest.raises(ValueError, match="conflicting governed execution bar"):
                orch2.run_daily(next_session(first2).isoformat())
        assert orch2.generation_db.load_epoch(orch2._epoch_id).status == "open"

        # 3. Resolver exception secret never exposed or persisted.
        sentinel, src3 = "credential=SECRET-CANDIDATE-TOKEN", _CandidateRecoveryPriceSource("valid")
        orch3, _ = _candidate_orch(tmp_path / "secret", src3)
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch3.run_daily(first.isoformat())
            src3.resolve_candidate_daily_bars = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(sentinel))
            res3 = orch3.run_daily(session.isoformat())
        assert sentinel not in json.dumps(res3, sort_keys=True, default=str) and sentinel not in caplog.text
        assert all(v["error"] and v["invalid_reason"] == "candidate reference-bar validation failed" and v["execution_valid"] and not v["staging_valid"] and "candidate_input_issues" not in v for v in res3.values())
        assert orch3.generation_db.read_candidate_input_issues(orch3._epoch_id, session) == ()

        # 4. Post-quarantine volatility failure preserves both error & candidate_bar_quarantines.
        src4 = _CandidateRecoveryPriceSource("quarantined")
        orch4, _ = _candidate_orch(tmp_path / "vol", src4)
        orig_fetch = src4._gov.fetch_close_history
        with patch(COMMITTEE_TARGET, side_effect=_committee):
            orch4.run_daily(first.isoformat())
            orch4.config = replace(orch4.config, portfolio_policy=replace(orch4.config.portfolio_policy, volatility_lookback_sessions=5, annualized_volatility_floor=0.15))
            src4.fetch_close_history = lambda tks, s, e, *, adjustment="split", now=None: (_ for _ in ()).throw(RuntimeError("vol fail")) if "SPY" not in tks else orig_fetch(tks, s, e, adjustment=adjustment, now=now)
            res4 = orch4.run_daily(session.isoformat())
        assert all(v["error"] and v["degraded"] and v["execution_valid"] and not v["staging_valid"] and v["candidate_bar_quarantines"] == ["ALX"] for v in res4.values())
