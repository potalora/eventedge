"""Offline controls for candidate-only versus provider/implementation failure."""
from types import SimpleNamespace

import pandas as pd
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _StagingOutageAbort,
)
from tests.helpers.pipeline_harness import empty_data_acquisition
from test_shared_policy_volatility_evidence import SESSION, _history, _run_staging_matrix


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import socket
    def blocked(*args, **kwargs):
        raise AssertionError("provider classification tests must remain offline")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


def _run_case(tmp_path, monkeypatch, *, failure=None, healthy=True, source_error=False, use_sip=True):
    original = DailyRunner._run_phase3b_candidate_volatility

    def validate(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips):
        if source_error:
            shared_data = {**shared_data, "yfinance": {**shared_data.get("yfinance", {}), "error": "provider outage"}}
        return original(self, session, processed_at, shared_data, horizon_signals, stage_issue, record_skips)

    monkeypatch.setattr(DailyRunner, "_run_phase3b_candidate_volatility", validate)

    def _fetch_close_history(tickers, start, end, *, adjustment="split", now=None):
        if failure is not None:
            raise failure
        if healthy:
            return CloseHistoryResult(closes={"NCL": _history(.033)}, missing=tuple(t for t in tickers if t != "NCL"), provider_outage=False)
        return CloseHistoryResult(closes={}, missing=tuple(tickers), provider_outage=False)

    ps = SimpleNamespace(fetch_close_history=_fetch_close_history) if use_sip else object()
    staged = {}
    histories = {"UI": _history(.031).iloc[:0]}
    if healthy:
        histories["NCL"] = _history(.033)
    return (*_run_staging_matrix(
        tmp_path, monkeypatch, histories, signal_tickers=("UI",),
        open_tickers=(), pending_tickers=(), stage_observations=staged,
        price_source=ps,
    ), staged)


@pytest.mark.parametrize("failure,healthy,source_error,use_sip", [
    (RuntimeError("unexpected defect"), True, False, True),
    (SourceFetchError("outage", reason_code="provider_error"), True, False, True),
    (SourceFetchError("symbol absent", reason_code="invalid_response", failed_operations={"UI": "invalid_response"}), False, False, True),
    (None, False, False, False),
    (None, False, False, True),
    (None, False, True, False),
])
def test_unproven_candidate_failure_holds_all_books(tmp_path, monkeypatch, failure, healthy, source_error, use_sip):
    owner, results, calls, staged = _run_case(
        tmp_path, monkeypatch, failure=failure, healthy=healthy, source_error=source_error, use_sip=use_sip)
    try:
        assert not staged
        assert all(row["error"] and not row["staging_valid"] for row in results.values())
        assert not owner.generation_db.read_candidate_input_issues(owner._epoch_id, SESSION)
    finally:
        owner.close()


@pytest.mark.parametrize("outage", [False, True])
def test_strict_acquisition_rejects_unknown_empty_response(tmp_path, monkeypatch, outage):
    runner = object.__new__(DailyRunner)
    runner.config = SimpleNamespace(
        portfolio_policy=SimpleNamespace(volatility_lookback_sessions=60, annualized_volatility_floor=0.15)
    )
    runner.data_acquisition = empty_data_acquisition()
    runner._price_source = (
        SimpleNamespace(
            fetch_close_history=lambda *_a, **_kw: CloseHistoryResult(closes={}, missing=("UI",), provider_outage=True)
        )
        if outage
        else object()
    )
    with pytest.raises(_StagingOutageAbort):
        runner._run_phase3b_candidate_volatility(
            SESSION,
            pd.Timestamp("2026-07-31T20:00:00Z").to_pydatetime(),
            {"yfinance": {"prices": {}}},
            {"3m": ([{"ticker": "UI"}], {}, ())},
            lambda *_a, **_kw: None,
            lambda *_a, **_kw: None,
        )


def test_proven_local_miss_with_healthy_peer_remains_isolated(tmp_path, monkeypatch):
    owner, results, calls, staged = _run_case(tmp_path, monkeypatch, failure=None)
    try:
        issues = owner.generation_db.read_candidate_input_issues(owner._epoch_id, SESSION)
        assert len(issues) == 1 and issues[0].ticker == "UI"
        assert issues[0].severity == "isolated"
        assert len(staged) == 16
        assert all(not row["error"] and not row["degraded"] and row["staging_valid"] for row in results.values())
    finally:
        owner.close()


@pytest.mark.parametrize("response", ["empty", "transport", "defect"])
def test_real_yahoo_path_does_not_invent_symbol_evidence(monkeypatch, response):
    import yfinance as yf
    monkeypatch.setattr(
        "tradingagents.strategies.data_sources.yfinance_source.ensure_yfinance_tz_cache", lambda: None)
    def download(*args, **kwargs):
        if response == "transport":
            raise TimeoutError("fixture transport failure")
        if response == "defect":
            raise RuntimeError("fixture implementation defect")
        return pd.DataFrame()
    monkeypatch.setattr(yf, "download", download)
    source = YFinanceSource()
    if response == "defect":
        with pytest.raises((RuntimeError, SourceFetchError)):
            source.fetch_prices(["UI"], "2026-01-01", "2026-07-31")
    else:
        with pytest.raises(SourceFetchError) as caught:
            source.fetch_prices(["UI"], "2026-01-01", "2026-07-31")
        assert not caught.value.failed_operations


def test_strict_acquisition_preserves_failure_under_r9():
    def fail(*args, **kwargs):
        raise RuntimeError("unexpected strategy defect")

    runner = object.__new__(DailyRunner)
    runner.config = SimpleNamespace(
        portfolio_policy=SimpleNamespace(volatility_lookback_sessions=60, annualized_volatility_floor=0.15)
    )
    runner.data_acquisition = empty_data_acquisition()
    runner._price_source = SimpleNamespace(fetch_close_history=fail)
    with pytest.raises(_StagingOutageAbort, match="provider_error"):
        runner._run_phase3b_candidate_volatility(
            SESSION,
            pd.Timestamp("2026-07-31T20:00:00Z").to_pydatetime(),
            {"yfinance": {"prices": {}}},
            {"3m": ([{"ticker": "UI"}], {}, ())},
            lambda *_a, **_kw: None,
            lambda *_a, **_kw: None,
        )


@pytest.mark.parametrize("response", ["full", "short", "sip_outage", "day1_ipo"])
def test_invalid_cached_candidate_history_reaches_strict_sip_acquisition(
    tmp_path, monkeypatch, response
):
    from tradingagents.strategies.trading_calendar import previous_session

    full = _history(.031)
    short = full.tail(12)
    ncl_full = _history(.033)
    requests = []

    def fetch_close_history(tickers, start, end, *, adjustment="split", now=None):
        requests.append((list(tickers), start.isoformat(), end.isoformat()))
        if response == "sip_outage":
            return CloseHistoryResult(closes={}, missing=tuple(tickers), provider_outage=True)
        if response == "day1_ipo":
            if list(tickers) == ["UI"]:
                return CloseHistoryResult(closes={}, missing=("UI",), provider_outage=False)
            return CloseHistoryResult(closes={"NCL": ncl_full}, missing=(), provider_outage=False)
        frame = {"full": full, "short": short}[response]
        return CloseHistoryResult(closes={tk: frame for tk in tickers}, missing=(), provider_outage=False)

    ps = SimpleNamespace(fetch_close_history=fetch_close_history)
    staged = {}
    owner, results, _ = _run_staging_matrix(
        tmp_path, monkeypatch, {"UI": short, "NCL": ncl_full},
        signal_tickers=("UI", "NCL"), open_tickers=(), pending_tickers=(),
        stage_observations=staged,
        price_source=ps,
    )
    try:
        expected_calls = 1
        assert len(requests) == expected_calls, "invalid cache must not satisfy the strict history refresh"
        tickers, start, end = requests[0]
        assert tickers == ["UI"] and start <= full.index[-61].date().isoformat()
        assert end == previous_session(SESSION).isoformat()
        assert len(results) == 16
        issues = owner.generation_db.read_candidate_input_issues(owner._epoch_id, SESSION)
        if response == "full":
            assert len(staged) == 16 and all("UI" in row["signals"] for row in staged.values())
            assert all(row["staging_valid"] and not row["degraded"] for row in results.values())
            assert not issues
        elif response == "short":
            assert len(staged) == 16 and all("UI" not in row["signals"] for row in staged.values())
            assert all(row["staging_valid"] and not row["degraded"] for row in results.values())
            assert [(issue.ticker, issue.reason_code, issue.severity) for issue in issues] == [
                ("UI", "insufficient_history", "isolated")
            ]
        elif response == "day1_ipo":
            assert len(staged) == 16 and all(row["signals"] == ("NCL",) for row in staged.values())
            assert all(row["staging_valid"] and not row["degraded"] for row in results.values())
            assert [(issue.ticker, issue.reason_code, issue.severity) for issue in issues] == [
                ("UI", "missing_data", "isolated")
            ]
        else:
            assert not staged and not issues
            assert all(row["error"] and not row["staging_valid"] for row in results.values())
    finally:
        owner.close()
