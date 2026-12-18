from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.models import AccountSnapshot, MarketBar
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _issue_reference,
    count_degraded_cohorts,
    count_failed_cohorts,
)
from tradingagents.strategies.orchestration.session_executor import SessionInputBundle
from tradingagents.strategies.trading_calendar import previous_session
from tradingagents.strategies.trading.portfolio_policy import annualized_volatility


SESSION = date(2026, 7, 31)
TICKERS = ("OPEN", "PENDING", "CANDIDATE")


def _xnys_sessions(end: date, count: int) -> tuple[date, ...]:
    descending = [end]
    for _ in range(count - 1):
        descending.append(previous_session(descending[-1]))
    return tuple(reversed(descending))


def _history(step: float, *, end: date | None = None) -> pd.DataFrame:
    closes = [100.0]
    for index in range(61):
        signed_step = step if index % 2 == 0 else -step
        closes.append(closes[-1] * (1.0 + signed_step))
    return pd.DataFrame(
        {"Close": closes},
        index=pd.DatetimeIndex(
            _xnys_sessions(end or previous_session(SESSION), len(closes))
        ),
    )


def _invalid_pending_history(kind: str) -> pd.DataFrame:
    history = _history(0.027)
    if kind == "stale":
        return _history(
            0.027, end=previous_session(previous_session(SESSION))
        ).tail(61)
    if kind == "missing_middle":
        return history.drop(history.index[-30])
    index = list(history.index)
    if kind == "duplicate":
        index[-20] = index[-21]
    elif kind == "out_of_order":
        index[-20], index[-21] = index[-21], index[-20]
    else:  # pragma: no cover - parameter invariant
        raise AssertionError(kind)
    invalid = history.copy()
    invalid.index = pd.DatetimeIndex(index)
    return invalid


def _snapshot(ledger, epoch_id: str) -> AccountSnapshot:
    account = ledger.account_state()
    zero = Decimal("0")
    return AccountSnapshot(
        snapshot_id=f"fixture-{ledger.cohort_id}",
        cohort_id=ledger.cohort_id,
        epoch_id=epoch_id,
        session=SESSION,
        valuation_at=datetime(2026, 7, 31, 20, tzinfo=timezone.utc),
        cash=account.cash,
        long_market_value=account.long_market_value,
        short_liability=account.short_liability,
        gross_exposure=account.long_market_value + account.short_liability,
        net_exposure=account.long_market_value - account.short_liability,
        margin_used=account.margin_used,
        buying_power=account.buying_power,
        realized_pnl=zero,
        unrealized_pnl=zero,
        gross_equity=account.net_equity,
        slippage_cost=zero,
        commission_cost=zero,
        other_fees=zero,
        borrow_cost=zero,
        financing_cost=zero,
        dividend_cash=zero,
        net_equity=account.net_equity,
        high_water_mark=account.high_water_mark,
        valid=True,
        invalid_reason="",
    )


def _position(ticker: str, *, pending: bool = False) -> dict[str, object]:
    row: dict[str, object] = {
        "ticker": ticker,
        "direction": "long",
        "marked_value": Decimal("500"),
        "sector": "Industrials",
        "strategy_tags": ("fixture_strategy",),
        "risk_tags": (f"event:{ticker.lower()}",),
    }
    if pending:
        row["eligible_session"] = date(2026, 8, 3)
    return row


def _run_staging_matrix(
    tmp_path,
    monkeypatch,
    histories,
    *,
    refetch_histories=None,
    signal_tickers=("CANDIDATE",),
    signal_horizons=None,
    open_tickers=("OPEN",),
    pending_tickers=("PENDING",),
    governed_reference_tickers=(),
    stage_observations=None,
    fetch_error: Exception | None = None,
    mutate_before_fetch_error: bool = False,
    fail_stage_once_name: str | None = None,
    price_source=None,
):
    missing_fetch_calls: list[tuple[tuple[str, ...], str, str]] = []

    class _FixtureVolatilityPriceSource:
        readiness_delay = timedelta(0)

        def fetch_close_history(
            self,
            tickers: list[str] | tuple[str, ...],
            start: date,
            end: date,
            *,
            adjustment: str = "split",
            now: datetime | None = None,
        ) -> CloseHistoryResult:
            missing_fetch_calls.append((tuple(tickers), start.isoformat(), end.isoformat()))
            available = refetch_histories or histories
            fetched = {ticker: available[ticker] for ticker in tickers if ticker in available}
            if fetch_error is not None:
                if mutate_before_fetch_error:
                    runner.data_acquisition.price_cache.update(fetched)
                raise fetch_error
            return CloseHistoryResult(
                closes=fetched,
                missing=tuple(ticker for ticker in tickers if ticker not in available),
                provider_outage=False,
            )

    config = DEFAULT_GENERATION_CONFIG
    runner = DailyRunner(
        build_default_cohorts(tmp_path, use_llm=False),
        config,
        generation_id="gen-volatility-fixture",
        generation_commit="fixture-commit",
        state_dir=tmp_path,
        price_source=price_source if price_source is not None else _FixtureVolatilityPriceSource(),
    )
    if fail_stage_once_name == "__first__":
        fail_stage_once_name = runner.cohorts[0].config.name

    def fetch_shared_data(_start: str, _end: str, **_kwargs: object) -> dict:
        runner.data_acquisition.price_cache.update(histories)
        return {"yfinance": {"prices": histories}}

    monkeypatch.setattr(runner.data_acquisition, "fetch_all_data", fetch_shared_data)
    signals = [
        {
            "ticker": ticker,
            "direction": "long",
            "score": 2.0,
            "strategy": "fixture_strategy",
            "event_key": f"event-{ticker.lower()}",
            "source_event_keys": (f"source-{ticker.lower()}",),
            "strategy_tags": ("fixture_strategy",),
            "risk_tags": (f"event:{ticker.lower()}",),
            "metadata": {
                "event_key": f"event-{ticker.lower()}",
                "observed_at": "2026-07-31T19:30:00+00:00",
            },
        }
        for ticker in signal_tickers
    ]
    from tradingagents.strategies.metrics.health import classify_strategy_run

    def screen_fixture(_data, trading_date, horizon, **_kwargs):
        health = [
            classify_strategy_run(
                epoch_id=runner._epoch_id,
                session=date.fromisoformat(trading_date),
                policy_id=runner._policy_id_for_horizon(horizon),
                strategy=strategy,
                data_sources=(),
                candidates=[],
                provider_errors={},
                exception=None,
            )
            for strategy in sorted(runner._active_strategy_names)
        ]
        health = [
            replace(
                record,
                status="disabled_by_policy",
                evidence={"reason": runner._disabled_strategies[record.strategy]},
            )
            if record.strategy in runner._disabled_strategies
            else record
            for record in health
        ]
        selected = signals if signal_horizons is None or horizon in signal_horizons else []
        return deepcopy(selected), {}, health

    monkeypatch.setattr(runner, "_screen_for_horizon", screen_fixture)
    monkeypatch.setattr(
        runner,
        "_fetch_enrichment",
        lambda _signals, **_kwargs: {
            "profiles": {
                ticker: {"sector": "Industrials"}
                for ticker in set(histories)
                | set(signal_tickers)
                | set(open_tickers)
                | set(pending_tickers)
                | set(governed_reference_tickers)
            }
        },
    )

    def reference_bar(ticker: str) -> MarketBar:
        return MarketBar(
            ticker=ticker,
            session=SESSION,
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            source="fixture",
            fetched_at=datetime(2026, 7, 31, 20, tzinfo=timezone.utc),
            adjusted=False,
        )

    monkeypatch.setattr(
        "tradingagents.strategies.orchestration.session_executor.ensure_reference_bars",
        lambda _source, tickers, *_args, **_kwargs: {
            ticker: reference_bar(ticker) for ticker in tickers
        },
    )
    monkeypatch.setattr(
        "tradingagents.strategies.orchestration.daily_pipeline.ensure_reference_bars",
        lambda _source, tickers, *_args, **_kwargs: {
            ticker: reference_bar(ticker) for ticker in tickers
        },
    )

    runner._observed_volatility = {}
    for book in runner.cohorts:
        ledger = book.ledger
        monkeypatch.setattr(ledger, "session_completed", lambda *_args: True)
        monkeypatch.setattr(
            ledger,
            "read_snapshots",
            lambda _start, _end, *, epoch_id, valid_only=True, _ledger=ledger: [
                _snapshot(_ledger, epoch_id)
            ],
        )
        monkeypatch.setattr(
            book.executor,
            "validated_execution_reference_bars",
            lambda *_args, **_kwargs: {
                ticker: reference_bar(ticker)
                for ticker in governed_reference_tickers
            },
        )
        monkeypatch.setattr(
            ledger,
            "policy_open_lot_projection",
            lambda _session: tuple(_position(ticker) for ticker in open_tickers),
        )
        monkeypatch.setattr(
            ledger,
            "policy_pending_entry_projection",
            lambda: tuple(
                _position(ticker, pending=True) for ticker in pending_tickers
            ),
        )

    original_stage = runner._stage_cohort_in_tx
    failed_once = [False]

    def capture_stage(
        book,
        session,
        epoch_id,
        cutoff,
        elig,
        shared_signals,
        non_actionable_signals,
        shared_regime,
        shared_data,
        reference_bars,
        vol_evidence,
        profiles,
        enrichment,
        horizon_recs,
        horizon_status,
        model_coverage,
        records,
        raw_timely,
        late_ids,
    ):
        name = book.config.name
        runner._observed_volatility[name] = dict(vol_evidence or {})
        if stage_observations is not None:
            stage_observations[name] = {
                "signals": tuple(signal["ticker"] for signal in shared_signals),
                "reference_bars": tuple(sorted(reference_bars)),
            }
        if name == fail_stage_once_name and not failed_once[0]:
            failed_once[0] = True
            raise RuntimeError("fixture staging interruption")
        return original_stage(
            book,
            session,
            epoch_id,
            cutoff,
            elig,
            shared_signals,
            non_actionable_signals,
            shared_regime,
            shared_data,
            reference_bars,
            vol_evidence,
            profiles,
            enrichment,
            horizon_recs,
            horizon_status,
            model_coverage,
            records,
            raw_timely,
            late_ids,
        )

    monkeypatch.setattr(runner, "_stage_cohort_in_tx", capture_stage)

    results = runner.run_daily(SESSION.isoformat())
    return runner, results, missing_fetch_calls


def _observed_intent_volatility(book) -> dict[str, float]:
    intents = book.ledger.pending_intents(date(2026, 8, 3))
    assert intents, f"expected staged intent for {book.config.name}"
    observed: dict[str, float] = {}
    for intent in intents:
        row = book.ledger._connection.execute(
            "SELECT s.ticker FROM intent_signals l JOIN signals s ON s.signal_id = l.signal_id WHERE l.intent_id = ? LIMIT 1",
            (intent.intent_id,),
        ).fetchone()
        assert row is not None, f"missing signal link for {intent.intent_id}"
        meta = book.ledger.intent_meta(intent.intent_id)
        assert "candidate_annualized_volatility" in meta
        assert "annualized_volatility" not in meta
        observed[str(row[0])] = float(meta["candidate_annualized_volatility"])
    return observed


def test_all_16_cohorts_bind_the_same_shared_60_session_volatility(
    tmp_path, monkeypatch
) -> None:
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "CANDIDATE": _history(0.033),
    }
    expected_cand = annualized_volatility(
        histories["CANDIDATE"], lookback_sessions=60, floor=0.15
    )
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path, monkeypatch, histories
    )

    try:
        assert missing_fetch_calls == []
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            cohort_name = cohort.config.name
            observed = _observed_intent_volatility(cohort)
            assert set(observed) == {"CANDIDATE"}, cohort_name
            assert observed == pytest.approx({"CANDIDATE": expected_cand}), cohort_name
    finally:
        orchestrator.close()


def test_missing_candidate_measured_volatility_degrades_or_fails_closed(
    tmp_path, monkeypatch
) -> None:
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path, monkeypatch, histories
    )

    try:
        assert len(missing_fetch_calls) == 1
        assert missing_fetch_calls[0][0] == ("CANDIDATE",)
        assert len(results) == 16
        assert all(not result["error"] and result["staging_valid"] for result in results.values())
        issues = orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert len(issues) == 1
        assert issues[0].ticker == "CANDIDATE"
        assert issues[0].dependency_kind == "volatility_history"
        assert issues[0].reason_code == "missing_data"
        assert issues[0].severity == "isolated"
        assert all(
            cohort.ledger.staging_completed(SESSION, orchestrator._epoch_id, cohort.policy_id)
            and result["signals"] == []
            and result["intents_staged"] == []
            for cohort, result in zip(orchestrator.cohorts, results.values())
        )
    finally:
        orchestrator.close()


def test_insufficient_cached_history_is_refetched_once_for_all_cohorts(
    tmp_path, monkeypatch
) -> None:
    full_candidate_history = _history(0.033)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "CANDIDATE": full_candidate_history.tail(12),
    }
    expected = {
        "CANDIDATE": annualized_volatility(
            full_candidate_history, lookback_sessions=60, floor=0.15
        ),
    }

    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"CANDIDATE": full_candidate_history},
    )

    try:
        assert missing_fetch_calls == [
            (
                ("CANDIDATE",),
                _xnys_sessions(previous_session(SESSION), 61)[0].isoformat(),
                previous_session(SESSION).isoformat(),
            )
        ]
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            assert _observed_intent_volatility(cohort) == pytest.approx(expected)
    finally:
        orchestrator.close()


@pytest.mark.parametrize(
    "invalid_kind",
    ("stale", "missing_middle", "duplicate", "out_of_order"),
)
def test_invalid_cached_session_sequence_is_refetched_once_for_all_cohorts(
    tmp_path, monkeypatch, invalid_kind
) -> None:
    full_candidate_history = _history(0.033)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "CANDIDATE": _invalid_pending_history(invalid_kind),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"CANDIDATE": full_candidate_history},
    )

    try:
        assert len(missing_fetch_calls) == 1
        tickers, start, end = missing_fetch_calls[0]
        assert tickers == ("CANDIDATE",)
        assert date.fromisoformat(start) <= _xnys_sessions(
            previous_session(SESSION), 61
        )[0]
        assert end == previous_session(SESSION).isoformat()
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            observed = _observed_intent_volatility(cohort)
            assert observed["CANDIDATE"] == pytest.approx(
                annualized_volatility(
                    full_candidate_history,
                    lookback_sessions=60,
                    floor=0.15,
                )
            )
    finally:
        orchestrator.close()


@pytest.mark.parametrize("history_length", (1, 12, 60))
def test_isolated_short_history_candidate_is_skipped_in_all_books_without_invalidating_staging(
    tmp_path, monkeypatch, history_length
) -> None:
    short = _history(0.031).tail(history_length)
    staged = {}
    orchestrator, results, calls = _run_staging_matrix(
        tmp_path, monkeypatch,
        {"OPEN": _history(0.021), "PENDING": _history(0.027),
         "NCL": _history(0.033), "UI": short},
        signal_tickers=("NCL", "UI"), stage_observations=staged,
    )
    try:
        assert [call[0] for call in calls] == [("UI",)]
        issues = orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [(issue.ticker, issue.reason_code) for issue in issues] == [
            ("UI", "insufficient_history")
        ]
        assert len(results) == len(staged) == 16
        expected_ref = _issue_reference(issues[0], sorted(results))
        assert all(not row["error"] and row["execution_valid"] and row["staging_valid"]
                   and not row["degraded"] and row["candidate_input_issues"] == [expected_ref]
                   for row in results.values())
        failed_count, total_cohorts, _ = count_failed_cohorts(results)
        degraded_count, _, _ = count_degraded_cohorts(results)
        assert (failed_count, degraded_count, total_cohorts) == (0, 0, 16)
        assert all(row == {"signals": ("NCL",), "reference_bars": ("NCL",)}
                   for row in staged.values())
        assert orchestrator.generation_db.load_latest_regime()["staging_valid"]
        for cohort in orchestrator.cohorts:
            ledger = cohort.ledger
            assert set(_observed_intent_volatility(cohort)) == {"NCL"}
            assert not any(signal.ticker == "UI" for signal in ledger.read_signals(
                SESSION, SESSION, epoch_id=orchestrator._epoch_id))
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM marks WHERE ticker = 'UI'"
            ).fetchone()[0] == 0
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM order_intents i JOIN intent_signals link "
                "ON link.intent_id=i.intent_id JOIN signals s ON s.signal_id=link.signal_id "
                "WHERE s.ticker='UI'"
            ).fetchone()[0] == 0
            assert ledger._connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        # Equal replay uses the durable skip, not a newly sufficient provider cache.
        orchestrator.data_acquisition.price_cache["UI"] = _history(0.031)
        before = list(calls)
        replay = orchestrator.run_daily(SESSION.isoformat())
        assert calls == before
        assert all(not row["error"] and row["staging_valid"]
                   and row["candidate_input_issues"] == [expected_ref]
                   for row in replay.values())
    finally:
        orchestrator.close()


@pytest.mark.parametrize('kind', ['empty', 'stale', 'gap', 'duplicate', 'out_of_order', 'zero', 'nan', 'future'])
def test_short_history_exception_rejects_invalid_suffix(kind):
    from tradingagents.strategies.orchestration.daily_pipeline import _classify_volatility_reason
    short = _history(.031).tail(12).copy()
    if kind == 'empty':
        short = short.iloc[:0]
    elif kind == 'stale':
        short = short.iloc[:-1]
    elif kind == 'gap':
        short = short.drop(short.index[5])
    elif kind in {'zero', 'nan'}:
        short.iloc[5, 0] = 0 if kind == 'zero' else float('nan')
    else:
        index = list(short.index)
        if kind == 'duplicate':
            index[5] = index[4]
        elif kind == 'out_of_order':
            index[4], index[5] = index[5], index[4]
        elif kind == 'future':
            index[-1] = pd.Timestamp(SESSION)
        short.index = pd.DatetimeIndex(index)
    reason = _classify_volatility_reason(
        {'UI': short}, 'UI', _xnys_sessions(previous_session(SESSION), 61))
    assert reason != 'insufficient_history'


@pytest.mark.parametrize('other_short', [True, False])
def test_short_history_with_another_issue_is_not_isolated(tmp_path, monkeypatch, other_short):
    orchestrator, results, calls = _run_staging_matrix(tmp_path, monkeypatch,
        {'OPEN': _history(.021), 'PENDING': _history(.027), 'NCL': _history(.033),
         'UI': _history(.031).tail(12),
         'ZKH': _history(.031).tail(12) if other_short else _history(.031).iloc[:0]},
        signal_tickers=('NCL', 'UI', 'ZKH'))
    try:
        issues = orchestrator.generation_db.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
        assert len(issues) == 2 and issues[0].reason_code == 'insufficient_history'
        assert all(issue.severity == 'isolated' for issue in issues)
        assert all(not row['error'] and row['staging_valid'] is True
                   and row['degraded'] is False for row in results.values())
        assert orchestrator.generation_db.load_latest_regime()['staging_valid'] is True
    finally:
        orchestrator.close()


def test_candidate_only_invalid_volatility_is_persisted_filtered_and_not_fabricated(
    tmp_path, monkeypatch
) -> None:
    duplicate = _invalid_pending_history("duplicate")
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "NCL": _history(0.033),
        "UI": pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
        "ZKH": duplicate,
    }
    staged: dict[str, dict[str, tuple[str, ...]]] = {}
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("NCL", "UI", "ZKH"),
        stage_observations=staged,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI", "ZKH")]
        issues = orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [
            (issue.ticker, issue.dependency_kind, issue.reason_code, issue.severity)
            for issue in issues
        ] == [
            ("UI", "volatility_history", "missing_data", "isolated"),
            ("ZKH", "volatility_history", "invalid_data", "isolated"),
        ]
        assert all(
            result["error"] is False
            and result["degraded"] is False
            and result["execution_valid"] is True
            and result["staging_valid"] is True
            and result["candidate_bar_quarantines"] == []
            and result["candidate_input_issues"]
            for result in results.values()
        )
        assert set(staged) == set(results)
        assert all(
            observation == {
                "signals": ("NCL",),
                "reference_bars": ("NCL",),
            }
            for observation in staged.values()
        )
        regime = orchestrator.generation_db.load_latest_regime()
        assert regime["execution_valid"] is True
        assert regime["staging_valid"] is True
        assert regime["candidate_bar_quarantines"] == []
        assert "candidate_input_issues" not in regime
        for cohort in orchestrator.cohorts:
            ledger = cohort.ledger
            assert set(_observed_intent_volatility(cohort)) == {
                "NCL",
            }
            assert not {
                signal.ticker
                for signal in ledger.read_signals(
                    SESSION,
                    SESSION,
                    epoch_id=orchestrator._epoch_id,
                )
            } & {"UI", "ZKH"}
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM marks WHERE ticker IN ('UI', 'ZKH') "
                "AND session = ?",
                (SESSION.isoformat(),),
            ).fetchone()[0] == 0
            assert ledger._connection.execute(
                """
                SELECT COUNT(*)
                FROM fills f
                JOIN intent_signals link ON link.intent_id = f.intent_id
                JOIN signals signal ON signal.signal_id = link.signal_id
                WHERE signal.ticker IN ('UI', 'ZKH') AND f.session = ?
                """,
                (SESSION.isoformat(),),
            ).fetchone()[0] == 0
    finally:
        orchestrator.close()


@pytest.mark.parametrize("governed_kind", ("open", "pending", "p0"))
@pytest.mark.parametrize("short_history", (False, True))
def test_candidate_governed_overlap_with_invalid_volatility_remains_strict(
    tmp_path, monkeypatch, governed_kind, short_history
) -> None:
    open_tickers = ("UI",) if governed_kind == "open" else ("OPEN",)
    pending_tickers = ("UI",) if governed_kind == "pending" else ("PENDING",)
    governed_reference_tickers = ("UI",) if governed_kind == "p0" else ()
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "UI": _history(.031).tail(12) if short_history else pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("UI",),
        open_tickers=open_tickers,
        pending_tickers=pending_tickers,
        governed_reference_tickers=governed_reference_tickers,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI",)]
        # R3 decoupled held/pending positions from volatility: governed execution stays valid
        # and the invalid candidate ticker is isolated via candidate_input_issues instead of failing P0.
        assert all(
            result["error"] is False and result["execution_valid"] is True
            for result in results.values()
        )
        issues = orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert len(issues) == 1
        assert issues[0].ticker == "UI"
        assert issues[0].dependency_kind == "volatility_history"
        assert issues[0].reason_code == (
            "insufficient_history" if short_history else "missing_data"
        )
        assert issues[0].severity == "isolated"
        assert all(
            cohort.ledger.staging_completed(
                SESSION, orchestrator._epoch_id, cohort.policy_id
            )
            and result["signals"] == []
            and result["intents_staged"] == []
            for cohort, result in zip(orchestrator.cohorts, results.values())
        )
    finally:
        orchestrator.close()


def test_candidate_volatility_provider_exception_is_sanitized_into_issue(
    tmp_path, monkeypatch, caplog
) -> None:
    secret = "credential=SECRET-VOLATILITY-TOKEN"
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("UI",),
        fetch_error=SourceFetchError(secret, reason_code="invalid_response",
                                     failed_operations={"UI": "invalid_response"}),
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI",)]
        # Under PR 2B R9, SIP fetch_close_history boundary exceptions fail closed cleanly
        # via protective-exit fallback TX without creating partial candidate issues or leaking secrets.
        assert all(
            result["error"] is True
            and result["staging_valid"] is False
            and result["invalid_reason"]
            == "shared staging volatility evidence failed: invalid_response"
            for result in results.values()
        )
        assert orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        ) == ()
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
    finally:
        orchestrator.close()


def test_candidate_provider_error_quarantines_even_after_valid_cache_mutation(
    tmp_path, monkeypatch, caplog
) -> None:
    secret = "credential=SECRET-AFTER-CACHE-MUTATION"
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
    }
    staged: dict[str, dict[str, tuple[str, ...]]] = {}
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"UI": _history(0.031)},
        signal_tickers=("UI",),
        stage_observations=staged,
        fetch_error=SourceFetchError(secret, reason_code="invalid_response",
                                     failed_operations={"UI": "invalid_response"}),
        mutate_before_fetch_error=True,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI",)]
        assert staged == {}
        assert all(
            result["error"] is True
            and result["staging_valid"] is False
            and result["invalid_reason"]
            == "shared staging volatility evidence failed: invalid_response"
            for result in results.values()
        )
        assert orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        ) == ()
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
    finally:
        orchestrator.close()


def test_governed_provider_error_fails_closed_after_valid_cache_mutation(
    tmp_path, monkeypatch, caplog
) -> None:
    secret = "credential=SECRET-GOVERNED-AFTER-MUTATION"
    full_candidate_history = _history(0.033)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "CANDIDATE": full_candidate_history.tail(12),
    }
    staged: dict[str, dict[str, tuple[str, ...]]] = {}
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"CANDIDATE": full_candidate_history},
        stage_observations=staged,
        fetch_error=RuntimeError(secret),
        mutate_before_fetch_error=True,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("CANDIDATE",)]
        assert staged == {}
        assert all(
            result["error"] is True
            and result["staging_valid"] is False
            and result["invalid_reason"]
            == "shared staging volatility evidence failed: provider_error"
            for result in results.values()
        )
        assert orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        ) == ()
        for cohort in orchestrator.cohorts:
            ledger = cohort.ledger
            assert not ledger.staging_completed(
                SESSION, orchestrator._epoch_id, cohort.policy_id
            )
            assert ledger.committee_decision(
                SESSION, orchestrator._epoch_id, cohort.policy_id
            ) is None
            assert ledger._connection.execute(
                "SELECT COUNT(*) FROM order_intents"
            ).fetchone()[0] == 0
            assert all(
                ledger._connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE session = ?",
                    (SESSION.isoformat(),),
                ).fetchone()[0]
                == 0
                for table in ("fills", "marks")
            )
        assert orchestrator.generation_db.load_latest_regime() is None
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
    finally:
        orchestrator.close()


def test_equal_volatility_issue_replay_filters_without_candidate_refetch(
    tmp_path, monkeypatch
) -> None:
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "NCL": _history(0.033),
        "UI": pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
    }
    orchestrator, first, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("NCL", "UI"),
    )

    try:
        issue = orchestrator.generation_db.load_candidate_input_issue(
            epoch_id=orchestrator._epoch_id,
            session=SESSION,
            dependency_kind="volatility_history",
            ticker="UI",
        )
        assert issue is not None
        assert all(result["error"] is False for result in first.values())
        before = list(missing_fetch_calls)

        replay = orchestrator.run_daily(SESSION.isoformat())

        assert missing_fetch_calls == before
        assert all(result["error"] is False and result["replayed"] is True for result in replay.values())
        expected_ref = _issue_reference(issue, sorted(replay))
        assert all(
            result["candidate_input_issues"] == [expected_ref]
            for result in replay.values()
        )
    finally:
        orchestrator.close()


def test_fresh_process_replays_durable_volatility_issue_without_candidate_cache(
    tmp_path, monkeypatch
) -> None:
    first_histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "UI": pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
    }
    first_orchestrator, first, first_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        first_histories,
        signal_tickers=("UI",),
    )
    second_orchestrator = None

    try:
        issue_reference = next(iter(first.values()))["candidate_input_issues"][0]
        assert [call[0] for call in first_fetch_calls] == [("UI",)]
        second_histories = {
            "OPEN": _history(0.021),
            "PENDING": _history(0.027),
            "UI": pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
        }
        second_orchestrator, replay, second_fetch_calls = _run_staging_matrix(
            tmp_path,
            monkeypatch,
            second_histories,
            signal_tickers=("UI",),
        )

        assert second_fetch_calls == []
        assert all(result["error"] is False and result["replayed"] is True for result in replay.values())
        assert all(
            result["candidate_input_issues"] == [issue_reference]
            for result in replay.values()
        )
    finally:
        first_orchestrator.close()
        if second_orchestrator is not None:
            second_orchestrator.close()


def test_candidate_volatility_retry_recovers_one_ticker_and_isolates_another(
    tmp_path, monkeypatch
) -> None:
    full_ui_history = _history(0.031)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "NCL": _history(0.033),
        "UI": full_ui_history.tail(12),
        "ZKH": pd.DataFrame({"Close": []}, index=pd.DatetimeIndex([])),
    }
    staged: dict[str, dict[str, tuple[str, ...]]] = {}
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"UI": full_ui_history},
        signal_tickers=("NCL", "UI", "ZKH"),
        stage_observations=staged,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI", "ZKH")]
        issues = orchestrator.generation_db.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [(issue.ticker, issue.reason_code, issue.severity) for issue in issues] == [
            ("ZKH", "missing_data", "isolated")
        ]
        assert all(
            observation["signals"] == ("NCL", "UI")
            and observation["reference_bars"] == ("NCL", "UI")
            for observation in staged.values()
        )
        expected_ref = _issue_reference(issues[0], sorted(results))
        assert all(
            result["error"] is False
            and result["degraded"] is False
            and result["staging_valid"] is True
            and result["candidate_input_issues"] == [expected_ref]
            for result in results.values()
        )
    finally:
        orchestrator.close()


@pytest.mark.parametrize(
    ("invalid_kind", "reason_code"),
    (
        ("missing_middle", "missing_data"),
        ("stale", "stale_data"),
        ("duplicate", "invalid_data"),
        ("out_of_order", "invalid_data"),
    ),
)
def test_candidate_volatility_issue_preserves_exact_session_evidence(
    tmp_path, monkeypatch, invalid_kind, reason_code
) -> None:
    invalid = _invalid_pending_history(invalid_kind)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "UI": invalid,
    }
    orchestrator, _results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("UI",),
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("UI",)]
        issue = orchestrator.generation_db.load_candidate_input_issue(
            epoch_id=orchestrator._epoch_id,
            session=SESSION,
            dependency_kind="volatility_history",
            ticker="UI",
        )
        assert issue is not None
        assert issue.reason_code == reason_code
    finally:
        orchestrator.close()
