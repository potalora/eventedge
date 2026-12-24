"""Shared 60-session volatility evidence, containment, and replay tests across 16 cohorts."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pandas as pd
import pytest

from tests.helpers.pipeline_harness import (
    empty_data_acquisition,
    make_account_snapshot,
    make_close_history,
    make_market_bar,
    trailing_sessions,
)
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _classify_volatility_reason,
    _issue_reference,
)
from tradingagents.strategies.trading.portfolio_policy import annualized_volatility
from tradingagents.strategies.trading_calendar import previous_session

SESSION = date(2026, 7, 31)
_VALUATION_AT = datetime(2026, 7, 31, 20, tzinfo=timezone.utc)


def _history(step: float, *, end: date | None = None) -> pd.DataFrame:
    return make_close_history(step, end=end or previous_session(SESSION), length=62)


def _invalid_pending_history(kind: str) -> pd.DataFrame:
    if kind == "stale":
        return _history(0.027, end=previous_session(previous_session(SESSION))).tail(61)
    history = _history(0.027)
    if kind == "missing_middle":
        return history.drop(history.index[-30])
    index = list(history.index)
    if kind == "duplicate":
        index[-20] = index[-21]
    elif kind == "out_of_order":
        index[-20], index[-21] = index[-21], index[-20]
    else:  # pragma: no cover
        raise AssertionError(kind)
    invalid = history.copy()
    invalid.index = pd.DatetimeIndex(index)
    return invalid


def _position(ticker: str, *, pending: bool = False) -> dict[str, object]:
    row: dict[str, object] = {"ticker": ticker, "direction": "long", "marked_value": Decimal("500"), "sector": "Industrials", "strategy_tags": ("fixture_strategy",), "risk_tags": (f"event:{ticker.lower()}",)}
    if pending:
        row["eligible_session"] = date(2026, 8, 3)
    return row


def _run_staging_matrix(
    tmp_path, monkeypatch, histories, *,
    refetch_histories=None, signal_tickers=("CANDIDATE",), signal_horizons=None,
    open_tickers=("OPEN",), pending_tickers=("PENDING",), governed_reference_tickers=(),
    stage_observations=None, fetch_error: Exception | None = None,
    mutate_before_fetch_error: bool = False, fail_stage_once_name: str | None = None, price_source=None,
):
    missing_fetch_calls: list[tuple[tuple[str, ...], str, str]] = []

    class _FixtureVolSource:
        readiness_delay = timedelta(0)

        def fetch_close_history(self, tickers, start: date, end: date, *, adjustment: str = "split", now=None) -> CloseHistoryResult:
            missing_fetch_calls.append((tuple(tickers), start.isoformat(), end.isoformat()))
            avail = refetch_histories or histories
            fetched = {t: avail[t] for t in tickers if t in avail}
            if fetch_error is not None:
                if mutate_before_fetch_error:
                    runner.data_acquisition.price_cache.update(fetched)
                raise fetch_error
            return CloseHistoryResult(closes=fetched, missing=tuple(t for t in tickers if t not in avail), provider_outage=False)

    class _FixtureSignalStrategy:
        name, track, data_sources = "fixture_strategy", "paper_trade", []

        def get_default_params(self, horizon: str = "30d") -> dict[str, object]:
            return {"horizon": horizon}

        def screen(self, _data: object, _trading_date: str, params: dict[str, object]) -> list[Candidate]:
            if signal_horizons is not None and str(params.get("horizon", "30d")) not in signal_horizons:
                return []
            return [Candidate(ticker=t, date=SESSION.isoformat(), direction="long", score=2.0, event_key=f"event-{t.lower()}", source_event_keys=(f"source-{t.lower()}",), strategy_tags=("fixture_strategy",), risk_tags=(f"event:{t.lower()}",), metadata={"event_key": f"event-{t.lower()}", "observed_at": "2026-07-31T19:30:00+00:00"}) for t in signal_tickers]

    config = DEFAULT_GENERATION_CONFIG
    runner = DailyRunner(
        build_default_cohorts(tmp_path, use_llm=False), config,
        generation_id="gen-volatility-fixture", generation_commit="fixture-commit", state_dir=tmp_path,
        data_acquisition=empty_data_acquisition(config, price_source=object()),
        price_source=price_source if price_source is not None else _FixtureVolSource(), strategies=[],
    )
    runner.strategies, runner._active_strategy_names, runner._disabled_strategies = [_FixtureSignalStrategy()], frozenset({"fixture_strategy"}), {}
    runner.data_acquisition.price_cache.update(histories)
    if fail_stage_once_name == "__first__":
        fail_stage_once_name = runner.cohorts[0].config.name

    all_tks = set(histories) | set(signal_tickers) | set(open_tickers) | set(pending_tickers) | set(governed_reference_tickers)
    monkeypatch.setattr(runner, "_fetch_enrichment", lambda _s, **_kw: {"profiles": {t: {"sector": "Industrials"} for t in all_tks}})
    ref_bar = lambda t: make_market_bar(t, SESSION, Decimal("100"), fetched_at=_VALUATION_AT)
    for mod in ("session_executor", "daily_pipeline"):
        monkeypatch.setattr(f"tradingagents.strategies.orchestration.{mod}.ensure_reference_bars", lambda _s, tks, *_a, **_kw: {t: ref_bar(t) for t in tks})

    runner._observed_volatility = {}
    for book in runner.cohorts:
        led = book.ledger
        monkeypatch.setattr(led, "session_completed", lambda *_a: True)
        monkeypatch.setattr(led, "read_snapshots", lambda _s, _e, *, epoch_id, valid_only=True, _l=led: [make_account_snapshot(_l, epoch_id, SESSION, _VALUATION_AT)])
        monkeypatch.setattr(book.executor, "validated_execution_reference_bars", lambda *_a, **_kw: {t: ref_bar(t) for t in governed_reference_tickers})
        monkeypatch.setattr(led, "policy_open_lot_projection", lambda _s: tuple(_position(t) for t in open_tickers))
        monkeypatch.setattr(led, "policy_pending_entry_projection", lambda: tuple(_position(t, pending=True) for t in pending_tickers))

    orig_stage, failed_once = runner._stage_cohort_in_tx, [False]

    def _capture(book, session, epoch_id, cutoff, elig, shared_signals, non_actionable_signals, shared_regime, shared_data, reference_bars, vol_evidence, *rest):
        name = book.config.name
        runner._observed_volatility[name] = dict(vol_evidence or {})
        if stage_observations is not None:
            stage_observations[name] = {"signals": tuple(s["ticker"] for s in shared_signals), "reference_bars": tuple(sorted(reference_bars))}
        if name == fail_stage_once_name and not failed_once[0]:
            failed_once[0] = True
            raise RuntimeError("fixture staging interruption")
        return orig_stage(book, session, epoch_id, cutoff, elig, shared_signals, non_actionable_signals, shared_regime, shared_data, reference_bars, vol_evidence, *rest)

    monkeypatch.setattr(runner, "_stage_cohort_in_tx", _capture)
    return runner, runner.run_daily(SESSION.isoformat()), missing_fetch_calls


def _observed_intent_volatility(book) -> dict[str, float]:
    intents = book.ledger.pending_intents(date(2026, 8, 3))
    assert intents, f"expected staged intent for {book.config.name}"
    observed: dict[str, float] = {}
    for intent in intents:
        row = book.ledger._connection.execute("SELECT s.ticker FROM intent_signals l JOIN signals s ON s.signal_id = l.signal_id WHERE l.intent_id = ? LIMIT 1", (intent.intent_id,)).fetchone()
        assert row is not None
        meta = book.ledger.intent_meta(intent.intent_id)
        assert "candidate_annualized_volatility" in meta and "annualized_volatility" not in meta
        observed[str(row[0])] = float(meta["candidate_annualized_volatility"])
    return observed


def _base_histories(**extra: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return {"OPEN": _history(0.021), "PENDING": _history(0.027), **extra}


def test_all_16_cohorts_bind_the_same_shared_60_session_volatility(tmp_path, monkeypatch) -> None:
    cand = _history(0.033)
    expected = annualized_volatility(cand, lookback_sessions=60, floor=0.15)
    orch, results, calls = _run_staging_matrix(tmp_path, monkeypatch, _base_histories(CANDIDATE=cand))
    try:
        assert calls == [] and len(results) == 16 and all(not r["error"] for r in results.values())
        assert all(_observed_intent_volatility(b) == pytest.approx({"CANDIDATE": expected}) for b in orch.cohorts)
    finally:
        orch.close()


@pytest.mark.parametrize("cache_defect", ("short", "stale", "missing_middle", "duplicate", "out_of_order"))
def test_bad_cached_history_is_refetched_once_for_all_cohorts(tmp_path, monkeypatch, cache_defect) -> None:
    full = _history(0.033)
    bad = full.tail(12) if cache_defect == "short" else _invalid_pending_history(cache_defect)
    expected = annualized_volatility(full, lookback_sessions=60, floor=0.15)
    orch, results, calls = _run_staging_matrix(tmp_path, monkeypatch, _base_histories(CANDIDATE=bad), refetch_histories={"CANDIDATE": full})
    try:
        assert len(calls) == 1 and calls[0][0] == ("CANDIDATE",) and calls[0][2] == previous_session(SESSION).isoformat()
        assert date.fromisoformat(calls[0][1]) <= trailing_sessions(previous_session(SESSION), 61)[0]
        assert len(results) == 16 and all(not r["error"] for r in results.values())
        assert all(_observed_intent_volatility(b) == pytest.approx({"CANDIDATE": expected}) for b in orch.cohorts)
    finally:
        orch.close()


@pytest.mark.parametrize("kind", ["empty", "stale", "gap", "duplicate", "out_of_order", "zero", "nan", "future"])
def test_short_history_exception_rejects_invalid_suffix(kind) -> None:
    short = _history(0.031).tail(12).copy()
    if kind == "empty":
        short = short.iloc[:0]
    elif kind == "stale":
        short = short.iloc[:-1]
    elif kind == "gap":
        short = short.drop(short.index[5])
    elif kind in {"zero", "nan"}:
        short.iloc[5, 0] = 0 if kind == "zero" else float("nan")
    else:
        idx = list(short.index)
        if kind == "duplicate":
            idx[5] = idx[4]
        elif kind == "out_of_order":
            idx[4], idx[5] = idx[5], idx[4]
        elif kind == "future":
            idx[-1] = pd.Timestamp(SESSION)
        short.index = pd.DatetimeIndex(idx)
    assert _classify_volatility_reason({"UI": short}, "UI", tuple(trailing_sessions(previous_session(SESSION), 61))) != "insufficient_history"


def test_candidate_only_invalid_volatility_filtered_and_retry_recovers_peer(tmp_path, monkeypatch) -> None:
    # 1. Missing UI + duplicate ZKH isolated, NCL staged cleanly.
    staged: dict = {}
    orch, results, calls = _run_staging_matrix(
        tmp_path / "filter", monkeypatch,
        _base_histories(NCL=_history(0.033), UI=pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])), ZKH=_invalid_pending_history("duplicate")),
        signal_tickers=("NCL", "UI", "ZKH"), stage_observations=staged,
    )
    try:
        assert [c[0] for c in calls] == [("UI", "ZKH")]
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, SESSION)
        assert [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in issues] == [("UI", "volatility_history", "missing_data", "isolated"), ("ZKH", "volatility_history", "invalid_data", "isolated")]
        assert all(not r["error"] and not r["degraded"] and r["execution_valid"] and r["staging_valid"] and r["candidate_bar_quarantines"] == [] and r["candidate_input_issues"] for r in results.values())
        assert all(v == {"signals": ("NCL",), "reference_bars": ("NCL",)} for v in staged.values())
        regime = orch.generation_db.load_latest_regime()
        assert regime["execution_valid"] and regime["staging_valid"] and regime["candidate_bar_quarantines"] == [] and "candidate_input_issues" not in regime
        for book in orch.cohorts:
            assert set(_observed_intent_volatility(book)) == {"NCL"}
            assert not ({s.ticker for s in book.ledger.read_signals(SESSION, SESSION, epoch_id=orch._epoch_id)} & {"UI", "ZKH"})
            assert book.ledger._connection.execute("SELECT COUNT(*) FROM marks WHERE ticker IN ('UI', 'ZKH') AND session = ?", (SESSION.isoformat(),)).fetchone()[0] == 0
    finally:
        orch.close()

    # 2. Retry recovers UI while isolating missing ZKH.
    full_ui, staged2 = _history(0.031), {}
    orch2, res2, calls2 = _run_staging_matrix(
        tmp_path / "recover", monkeypatch,
        _base_histories(NCL=_history(0.033), UI=full_ui.tail(12), ZKH=pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([]))),
        refetch_histories={"UI": full_ui}, signal_tickers=("NCL", "UI", "ZKH"), stage_observations=staged2,
    )
    try:
        assert [c[0] for c in calls2] == [("UI", "ZKH")]
        issues2 = orch2.generation_db.read_candidate_input_issues(orch2._epoch_id, SESSION)
        assert [(i.ticker, i.reason_code, i.severity) for i in issues2] == [("ZKH", "missing_data", "isolated")]
        assert all(v == {"signals": ("NCL", "UI"), "reference_bars": ("NCL", "UI")} for v in staged2.values())
        assert all(not r["error"] and not r["degraded"] and r["staging_valid"] and r["candidate_input_issues"] == [_issue_reference(issues2[0], sorted(res2))] for r in res2.values())
    finally:
        orch2.close()


@pytest.mark.parametrize("governed_kind", ("open", "pending", "p0"))
@pytest.mark.parametrize("short_history", (False, True))
def test_candidate_governed_overlap_with_invalid_volatility_isolates_candidate(tmp_path, monkeypatch, governed_kind, short_history) -> None:
    ui_frame = _history(0.031).tail(12) if short_history else pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([]))
    orch, results, calls = _run_staging_matrix(
        tmp_path, monkeypatch, _base_histories(UI=ui_frame), signal_tickers=("UI",),
        open_tickers=("UI",) if governed_kind == "open" else ("OPEN",),
        pending_tickers=("UI",) if governed_kind == "pending" else ("PENDING",),
        governed_reference_tickers=("UI",) if governed_kind == "p0" else (),
    )
    try:
        assert [c[0] for c in calls] == [("UI",)] and all(not r["error"] and r["execution_valid"] and r["signals"] == [] and r["intents_staged"] == [] for r in results.values())
        issues = orch.generation_db.read_candidate_input_issues(orch._epoch_id, SESSION)
        assert [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in issues] == [("UI", "volatility_history", "insufficient_history" if short_history else "missing_data", "isolated")]
    finally:
        orch.close()


@pytest.mark.parametrize("mode", ("source_error", "source_error_after_cache_mutation", "runtime_error_after_cache_mutation"))
def test_volatility_provider_exception_fails_closed_and_sanitizes_secret(tmp_path, monkeypatch, caplog, mode) -> None:
    secret, is_rt = f"credential=SECRET-{mode}", mode == "runtime_error_after_cache_mutation"
    err = RuntimeError(secret) if is_rt else SourceFetchError(secret, reason_code="invalid_response", failed_operations={"UI": "invalid_response"})
    full_cand, staged = _history(0.033), {}
    orch, results, calls = _run_staging_matrix(
        tmp_path, monkeypatch, _base_histories(CANDIDATE=full_cand.tail(12)) if is_rt else _base_histories(),
        refetch_histories={"CANDIDATE": full_cand} if is_rt else ({"UI": _history(0.031)} if "mutation" in mode else None),
        signal_tickers=("CANDIDATE",) if is_rt else ("UI",), stage_observations=staged, fetch_error=err, mutate_before_fetch_error="mutation" in mode,
    )
    try:
        assert [c[0] for c in calls] == [("CANDIDATE" if is_rt else "UI",)] and staged == {}
        expected_reason = f"shared staging volatility evidence failed: {'provider_error' if is_rt else 'invalid_response'}"
        assert all(r["error"] and not r["staging_valid"] and r["invalid_reason"] == expected_reason for r in results.values())
        assert orch.generation_db.read_candidate_input_issues(orch._epoch_id, SESSION) == ()
        if is_rt:
            assert orch.generation_db.load_latest_regime() is None
            assert all(not b.ledger.staging_completed(SESSION, orch._epoch_id, b.policy_id) and b.ledger._connection.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0 for b in orch.cohorts)
        assert secret not in json.dumps(results, sort_keys=True, default=str) and secret not in caplog.text
    finally:
        orch.close()


def test_same_and_fresh_process_replay_durable_volatility_issue_without_refetch(tmp_path, monkeypatch) -> None:
    empty_ui = pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([]))
    orch1, first, calls1 = _run_staging_matrix(tmp_path, monkeypatch, _base_histories(NCL=_history(0.033), UI=empty_ui), signal_tickers=("NCL", "UI"))
    orch2 = None
    try:
        issue = orch1.generation_db.load_candidate_input_issue(epoch_id=orch1._epoch_id, session=SESSION, dependency_kind="volatility_history", ticker="UI")
        assert issue is not None and [c[0] for c in calls1] == [("UI",)]
        expected_ref = _issue_reference(issue, sorted(first))
        before = list(calls1)
        replay1 = orch1.run_daily(SESSION.isoformat())
        assert calls1 == before and all(not r["error"] and r["replayed"] and r["candidate_input_issues"] == [expected_ref] for r in replay1.values())
        orch2, replay2, calls2 = _run_staging_matrix(tmp_path, monkeypatch, _base_histories(NCL=_history(0.033), UI=empty_ui), signal_tickers=("NCL", "UI"))
        assert calls2 == [] and all(not r["error"] and r["replayed"] and r["candidate_input_issues"] == [expected_ref] for r in replay2.values())
    finally:
        orch1.close()
        if orch2 is not None:
            orch2.close()
