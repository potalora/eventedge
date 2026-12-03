from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.contracts import POLICY_DOCUMENT_VERSION
from tradingagents.strategies.execution.models import AccountSnapshot, MarketBar
from tradingagents.strategies.orchestration.cohort_orchestrator import (
    CohortOrchestrator,
    build_default_cohorts,
)
from tradingagents.strategies.orchestration.daily_pipeline import _issue_reference
from tradingagents.strategies.orchestration.session_executor import SessionInputBundle
from tradingagents.strategies.orchestration.trading_calendar import previous_session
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
    config = deepcopy(DEFAULT_CONFIG)
    config["autoresearch"]["state_dir"] = str(tmp_path)
    config["autoresearch"]["paper_trade"]["portfolio_committee_enabled"] = False
    orchestrator = CohortOrchestrator(
        build_default_cohorts(config),
        config,
        generation_id="gen-volatility-fixture",
        generation_commit="fixture-commit",
        price_source=price_source if price_source is not None else object(),
    )
    if fail_stage_once_name == "__first__":
        fail_stage_once_name = orchestrator.cohorts[0]["config"].name

    first_engine = orchestrator.cohorts[0]["engine"]

    def fetch_shared_data(_start: str, _end: str, **_kwargs: object) -> dict:
        first_engine.data_acquisition.price_cache.update(histories)
        return {"yfinance": {"prices": histories}}

    monkeypatch.setattr(first_engine, "_fetch_all_data", fetch_shared_data)
    missing_fetch_calls: list[tuple[tuple[str, ...], str, str]] = []

    def fetch_missing_prices(tickers: list[str], start: str, end: str, *, strict=False) -> None:
        missing_fetch_calls.append((tuple(tickers), start, end))
        if fetch_error is not None and not mutate_before_fetch_error:
            raise fetch_error
        available = refetch_histories or histories
        first_engine.data_acquisition.price_cache.update(
            {ticker: available[ticker] for ticker in tickers if ticker in available}
        )
        if fetch_error is not None:
            raise fetch_error

    monkeypatch.setattr(first_engine, "_fetch_missing_prices", fetch_missing_prices)
    monkeypatch.setattr(first_engine.data_acquisition, "fetch_missing_prices", fetch_missing_prices)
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

    def screen_fixture(_data, trading_date, horizon):
        health = [classify_strategy_run(
            epoch_id=orchestrator._epoch_id, session=date.fromisoformat(trading_date),
            policy_id=orchestrator._policy_id_for_horizon(horizon), strategy=strategy,
            data_sources=(), candidates=[], provider_errors={}, exception=None,
        ) for strategy in sorted(orchestrator._active_strategy_names)]
        health = [
            replace(record, status="disabled_by_policy", evidence={
                "reason": orchestrator._disabled_strategies[record.strategy]
            }) if record.strategy in orchestrator._disabled_strategies else record
            for record in health
        ]
        selected = signals if signal_horizons is None or horizon in signal_horizons else []
        return deepcopy(selected), {}, health

    monkeypatch.setattr(orchestrator, "_screen_for_horizon", screen_fixture)
    monkeypatch.setattr(
        orchestrator,
        "_fetch_openbb_enrichment",
        lambda _signals: {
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

    for cohort in orchestrator.cohorts:
        ledger = cohort["ledger"]
        name = cohort["config"].name
        monkeypatch.setattr(ledger, "session_completed", lambda *_args: True)
        monkeypatch.setattr(
            ledger,
            "read_snapshots",
            lambda _start, _end, *, epoch_id, valid_only=True, _ledger=ledger: [
                _snapshot(_ledger, epoch_id)
            ],
        )
        monkeypatch.setattr(
            cohort["executor"],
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
        if stage_observations is not None or name == fail_stage_once_name:
            original_stage = cohort["engine"].screen_and_stage

            def capture_stage(
                *args, _original=original_stage, _name=name, _failed=[False], **kwargs
            ):
                if stage_observations is not None:
                    stage_observations[_name] = {
                        "signals": tuple(
                            signal["ticker"] for signal in kwargs["shared_signals"]
                        ),
                        "reference_bars": tuple(
                            sorted(kwargs["data"]["_execution_reference_bars"])
                        ),
                    }
                if _name == fail_stage_once_name and not _failed[0]:
                    _failed[0] = True
                    raise RuntimeError("fixture staging interruption")
                return _original(*args, **kwargs)

            monkeypatch.setattr(cohort["engine"], "screen_and_stage", capture_stage)

    results = orchestrator.run_daily(SESSION.isoformat())
    return orchestrator, results, missing_fetch_calls


def test_all_16_cohorts_bind_the_same_shared_60_session_volatility(
    tmp_path, monkeypatch
) -> None:
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _history(0.027),
        "CANDIDATE": _history(0.033),
    }
    expected = {
        ticker: annualized_volatility(frame, lookback_sessions=60, floor=0.15)
        for ticker, frame in histories.items()
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path, monkeypatch, histories
    )

    try:
        assert missing_fetch_calls == []
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            binding = cohort["ledger"].read_policy_session_context(SESSION)
            assert binding is not None
            observed = binding["context"]["annualized_volatility"]
            cohort_name = cohort["config"].name
            assert set(observed) == set(TICKERS), cohort_name
            assert observed == pytest.approx(expected), cohort_name
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


def test_missing_required_measured_volatility_fails_closed(
    tmp_path, monkeypatch
) -> None:
    histories = {
        "OPEN": _history(0.021),
        "CANDIDATE": _history(0.033),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path, monkeypatch, histories
    )

    try:
        assert len(missing_fetch_calls) == 1
        assert missing_fetch_calls[0][0] == ("PENDING",)
        assert len(results) == 16
        assert all(result["error"] for result in results.values())
        assert all(
            "volatility" in result["invalid_reason"].lower()
            for result in results.values()
        )
        assert all(
            cohort["ledger"].read_policy_session_context(SESSION) is None
            for cohort in orchestrator.cohorts
        )
        assert orchestrator.cohorts[0]["state"].load_latest_regime() is None
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


def test_shared_measured_volatility_rotates_policy_document_version() -> None:
    assert POLICY_DOCUMENT_VERSION == "execution-policy-v4"


def test_insufficient_cached_history_is_refetched_once_for_all_cohorts(
    tmp_path, monkeypatch
) -> None:
    full_pending_history = _history(0.027)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": full_pending_history.tail(12),
        "CANDIDATE": _history(0.033),
    }
    expected = {
        "OPEN": annualized_volatility(
            histories["OPEN"], lookback_sessions=60, floor=0.15
        ),
        "PENDING": annualized_volatility(
            full_pending_history, lookback_sessions=60, floor=0.15
        ),
        "CANDIDATE": annualized_volatility(
            histories["CANDIDATE"], lookback_sessions=60, floor=0.15
        ),
    }

    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"PENDING": full_pending_history},
    )

    try:
        assert missing_fetch_calls == [
            (
                ("PENDING",),
                (SESSION - timedelta(days=120)).isoformat(),
                SESSION.isoformat(),
            )
        ]
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            binding = cohort["ledger"].read_policy_session_context(SESSION)
            assert binding is not None
            assert binding["context"]["annualized_volatility"] == pytest.approx(
                expected
            )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


@pytest.mark.parametrize(
    "invalid_kind",
    ("stale", "missing_middle", "duplicate", "out_of_order"),
)
def test_invalid_cached_session_sequence_is_refetched_once_for_all_cohorts(
    tmp_path, monkeypatch, invalid_kind
) -> None:
    full_pending_history = _history(0.027)
    histories = {
        "OPEN": _history(0.021),
        "PENDING": _invalid_pending_history(invalid_kind),
        "CANDIDATE": _history(0.033),
    }
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"PENDING": full_pending_history},
    )

    try:
        assert len(missing_fetch_calls) == 1
        tickers, start, end = missing_fetch_calls[0]
        assert tickers == ("PENDING",)
        assert date.fromisoformat(start) <= _xnys_sessions(
            previous_session(SESSION), 61
        )[0]
        assert end == SESSION.isoformat()
        assert len(results) == 16
        assert all(not result["error"] for result in results.values())
        for cohort in orchestrator.cohorts:
            binding = cohort["ledger"].read_policy_session_context(SESSION)
            assert binding is not None
            observed = binding["context"]["annualized_volatility"]
            assert observed["PENDING"] == pytest.approx(
                annualized_volatility(
                    full_pending_history,
                    lookback_sessions=60,
                    floor=0.15,
                )
            )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        issues = orchestrator._metric_store.read_candidate_input_issues(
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
        from tradingagents.strategies.orchestration.daily_pipeline import summarize_cohort_results

        summary = summarize_cohort_results(results, SESSION.isoformat())
        assert summary.outcome == "clean"
        assert summary.execution_valid is True
        assert all(row == {"signals": ("NCL",), "reference_bars": ("NCL",)}
                   for row in staged.values())
        assert orchestrator.cohorts[0]["state"].load_latest_regime()["staging_valid"]
        for cohort in orchestrator.cohorts:
            ledger = cohort["ledger"]
            binding = ledger.read_policy_session_context(SESSION)
            assert set(binding["context"]["annualized_volatility"]) == {"OPEN", "PENDING", "NCL"}
            assert not any(row["ticker"] == "UI" for row in ledger.read_policy_candidate_decisions(
                SESSION, SESSION, epoch_id=orchestrator._epoch_id))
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
        orchestrator.cohorts[0]["engine"].data_acquisition.price_cache["UI"] = _history(0.031)
        before = list(calls)
        replay = orchestrator.run_daily(SESSION.isoformat())
        assert calls == before
        assert all(not row["error"] and row["staging_valid"]
                   and row["candidate_input_issues"] == [expected_ref]
                   for row in replay.values())
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        issues = orchestrator._metric_store.read_candidate_input_issues(orchestrator._epoch_id, SESSION)
        assert len(issues) == 2 and issues[0].reason_code == 'insufficient_history'
        assert all(not row['error'] and row['staging_valid'] is other_short
                   and row['degraded'] is not other_short for row in results.values())
        assert orchestrator.cohorts[0]['state'].load_latest_regime()['staging_valid'] is other_short
    finally:
        for cohort in orchestrator.cohorts:
            cohort['ledger'].close()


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
        assert [call[0] for call in missing_fetch_calls] == [("UI",), ("ZKH",)]
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [
            (issue.ticker, issue.dependency_kind, issue.reason_code)
            for issue in issues
        ] == [
            ("UI", "volatility_history", "missing_data"),
            ("ZKH", "volatility_history", "invalid_data"),
        ]
        assert all(
            result["error"] is False
            and result["degraded"] is True
            and result["execution_valid"] is True
            and result["staging_valid"] is False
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
        regime = orchestrator.cohorts[0]["state"].load_latest_regime()
        assert regime["execution_valid"] is True
        assert regime["staging_valid"] is False
        assert regime["candidate_bar_quarantines"] == []
        assert "candidate_input_issues" not in regime
        for cohort in orchestrator.cohorts:
            ledger = cohort["ledger"]
            binding = ledger.read_policy_session_context(SESSION)
            assert binding is not None
            assert set(binding["context"]["annualized_volatility"]) == {
                "OPEN",
                "PENDING",
                "NCL",
            }
            assert not {
                decision["ticker"]
                for decision in ledger.read_policy_candidate_decisions(
                    SESSION,
                    SESSION,
                    epoch_id=orchestrator._epoch_id,
                )
            } & {"UI", "ZKH"}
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
        assert not {
            outcome.ticker
            for outcome in orchestrator._metric_store.read_outcomes(
                orchestrator._epoch_id
            )
            if outcome.exit_session == SESSION
        } & {"UI", "ZKH"}
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        assert all(result["error"] is True for result in results.values())
        assert all(
            "volatility" in result["invalid_reason"].lower()
            for result in results.values()
        )
        assert orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        ) == ()
        assert all(
            cohort["ledger"].read_policy_session_context(SESSION) is None
            for cohort in orchestrator.cohorts
        )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [(issue.ticker, issue.reason_code) for issue in issues] == [
            ("UI", "invalid_data")
        ]
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
        assert secret not in issues[0].detail
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [(issue.ticker, issue.reason_code) for issue in issues] == [
            ("UI", "invalid_data")
        ]
        assert all(
            observation == {"signals": (), "reference_bars": ()}
            for observation in staged.values()
        )
        expected_ref = _issue_reference(issues[0], sorted(results))
        assert all(
            result["error"] is False
            and result["degraded"] is True
            and result["staging_valid"] is False
            and result["candidate_input_issues"] == [expected_ref]
            for result in results.values()
        )
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
        assert secret not in issues[0].detail
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


def test_governed_provider_error_fails_closed_after_valid_cache_mutation(
    tmp_path, monkeypatch, caplog
) -> None:
    secret = "credential=SECRET-GOVERNED-AFTER-MUTATION"
    full_open_history = _history(0.021)
    histories = {
        "OPEN": full_open_history.tail(12),
        "PENDING": _history(0.027),
        "CANDIDATE": _history(0.033),
    }
    staged: dict[str, dict[str, tuple[str, ...]]] = {}
    orchestrator, results, missing_fetch_calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        refetch_histories={"OPEN": full_open_history},
        stage_observations=staged,
        fetch_error=RuntimeError(secret),
        mutate_before_fetch_error=True,
    )

    try:
        assert [call[0] for call in missing_fetch_calls] == [("OPEN",)]
        assert staged == {}
        assert all(
            result["error"] is True
            and result["staging_valid"] is False
            and result["invalid_reason"]
            == "shared staging volatility evidence failed: provider_error"
            for result in results.values()
        )
        assert orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        ) == ()
        for cohort in orchestrator.cohorts:
            ledger = cohort["ledger"]
            assert ledger.read_policy_session_context(SESSION) is None
            assert ledger.read_policy_candidate_decisions(
                SESSION,
                SESSION,
                epoch_id=orchestrator._epoch_id,
            ) == ()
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
        assert not any(
            outcome.exit_session == SESSION
            for outcome in orchestrator._metric_store.read_outcomes(
                orchestrator._epoch_id
            )
        )
        assert orchestrator.cohorts[0]["state"].load_latest_regime() is None
        assert secret not in json.dumps(results, sort_keys=True, default=str)
        assert secret not in caplog.text
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        fail_stage_once_name="__first__",
    )

    try:
        issue = orchestrator._metric_store.load_candidate_input_issue(
            epoch_id=orchestrator._epoch_id,
            session=SESSION,
            dependency_kind="volatility_history",
            ticker="UI",
        )
        assert issue is not None
        assert sum(result["error"] is True for result in first.values()) == 1

        replay = orchestrator.run_daily(SESSION.isoformat())

        assert all(result["error"] is False for result in replay.values())
        expected_ref = _issue_reference(issue, sorted(replay))
        assert all(
            result["candidate_input_issues"] == [expected_ref]
            for result in replay.values()
        )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        fail_stage_once_name="__first__",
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
        second_orchestrator, replay, _ = _run_staging_matrix(
            tmp_path,
            monkeypatch,
            second_histories,
            signal_tickers=("UI",),
        )

        assert all(result["error"] is False for result in replay.values())
        assert all(
            result["candidate_input_issues"] == [issue_reference]
            for result in replay.values()
        )
    finally:
        for cohort in first_orchestrator.cohorts:
            cohort["ledger"].close()
        if second_orchestrator is not None:
            for cohort in second_orchestrator.cohorts:
                cohort["ledger"].close()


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
        assert [call[0] for call in missing_fetch_calls] == [("UI",), ("ZKH",)]
        issues = orchestrator._metric_store.read_candidate_input_issues(
            orchestrator._epoch_id, SESSION
        )
        assert [(issue.ticker, issue.reason_code) for issue in issues] == [
            ("ZKH", "missing_data")
        ]
        assert all(
            observation["signals"] == ("NCL", "UI")
            and observation["reference_bars"] == ("NCL", "UI")
            for observation in staged.values()
        )
        expected_ref = _issue_reference(issues[0], sorted(results))
        assert all(
            result["error"] is False
            and result["degraded"] is True
            and result["staging_valid"] is False
            and result["candidate_input_issues"] == [expected_ref]
            for result in results.values()
        )
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()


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
        issue = orchestrator._metric_store.load_candidate_input_issue(
            epoch_id=orchestrator._epoch_id,
            session=SESSION,
            dependency_kind="volatility_history",
            ticker="UI",
        )
        assert issue is not None
        assert issue.reason_code == reason_code
    finally:
        for cohort in orchestrator.cohorts:
            cohort["ledger"].close()
