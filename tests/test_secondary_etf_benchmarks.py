"""Fixed broad-ETF ledger & execution boundary tests."""
from datetime import date, datetime, timedelta, timezone

UTC = timezone.utc
from decimal import Decimal

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.execution.models import BenchmarkObservation
from tradingagents.strategies.trading_calendar import XNYSCalendar
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger


SYMBOLS = ("SPY", "BIL", "VTI", "VT")
COHORT = "horizon_30d_size_100k"


def test_default_fixed_benchmarks_include_us_total_market_and_global_equities():
    assert DEFAULT_GENERATION_CONFIG.paper_ledger.benchmark_symbols == SYMBOLS


def test_real_ledger_retains_four_etfs(tmp_path):
    ledger = PortfolioLedger(tmp_path / COHORT / "portfolio.db", COHORT, Decimal("100000"))
    calendar, session = XNYSCalendar(), date(2026, 8, 3)
    try:
        for index in range(5):
            observed = datetime.combine(session, datetime.min.time(), UTC) + timedelta(hours=22)
            ledger.mark(session, {}, "epoch-etf", observed)
            for symbol in SYMBOLS:
                ledger.record_benchmark_observation(BenchmarkObservation(
                    observation_id=f"{symbol}-{session}", cohort_id=COHORT, epoch_id="epoch-etf",
                    session=session, symbol=symbol,
                    close=Decimal("100") * (Decimal("1.001") ** index),
                    return_basis="paired_total_return_index_v2",
                    source="retained-four-etf-fixture", observed_at=observed,
                    valid=True, invalid_reason="",
                ))
            session = calendar.next_session(session)
        observations = ledger.read_benchmark_observations(epoch_id="epoch-etf")
        assert {row.symbol for row in observations} == set(SYMBOLS)
        assert len(observations) == 5 * len(SYMBOLS)
    finally:
        ledger.close()


@pytest.mark.parametrize("missing", [False, True])
def test_executor_decouples_missing_etf_pair_while_persisting_present_benchmarks(tmp_path, missing):
    from tradingagents.strategies.execution.price_source import AdjustedClose
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor, SessionInputBundle
    from tradingagents.strategies.trading_calendar import previous_session

    session = date(2026, 8, 3)
    processed = datetime(2026, 8, 3, 22, tzinfo=UTC)
    ledger = PortfolioLedger(tmp_path / "executor.db", "etf-executor", Decimal("100000"))
    config = DEFAULT_GENERATION_CONFIG
    expected = set(SYMBOLS) - ({"VT"} if missing else set())
    benchmarks = {(symbol, session): AdjustedClose(
        symbol=symbol, session=session, close=Decimal("100"), source="fixture-adjusted",
        fetched_at=processed, previous_session=previous_session(session), previous_close=Decimal("99"),
    ) for symbol in SYMBOLS if not (missing and symbol == "VT")}
    bundle = SessionInputBundle(session, (), {}, (), benchmarks)
    try:
        executor = SessionExecutor(ledger, config)
        executor.validate_execution_input_bundle(session, "epoch-etf", bundle, processed)
        result = executor.execute_open_and_mark(session, "epoch-etf", bundle, {}, processed)
        assert result.valid
        assert {row.symbol for row in ledger.read_benchmark_observations()} == expected
    finally:
        ledger.close()


def test_alpaca_sip_total_return_closes_supports_all_four_etf_pairs(monkeypatch):
    import json
    import httpx
    from tradingagents.strategies.execution import price_source as prices
    from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
    from tradingagents.strategies.trading_calendar import previous_session

    monkeypatch.setenv("ALPACA_API_KEY", "offline-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "offline-secret")
    session = date(2026, 8, 3)
    prior = previous_session(session)
    observed = datetime(2026, 8, 3, 22, tzinfo=UTC)
    calls = []
    bars_payload = {
        "bars": {
            "SPY": [{"t": f"{prior}T04:00:00Z", "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000, "n": 10},
                    {"t": f"{session}T04:00:00Z", "o": 101.0, "h": 102.0, "l": 100.0, "c": 101.0, "v": 1000, "n": 10}],
            "BIL": [{"t": f"{prior}T04:00:00Z", "o": 90.0, "h": 90.5, "l": 89.5, "c": 90.0, "v": 1000, "n": 10},
                    {"t": f"{session}T04:00:00Z", "o": 90.01, "h": 90.5, "l": 89.5, "c": 90.01, "v": 1000, "n": 10}],
            "VTI": [{"t": f"{prior}T04:00:00Z", "o": 300.0, "h": 301.0, "l": 299.0, "c": 300.0, "v": 1000, "n": 10},
                    {"t": f"{session}T04:00:00Z", "o": 303.0, "h": 304.0, "l": 302.0, "c": 303.0, "v": 1000, "n": 10}],
            "VT": [{"t": f"{prior}T04:00:00Z", "o": 130.0, "h": 131.0, "l": 129.0, "c": 130.0, "v": 1000, "n": 10},
                   {"t": f"{session}T04:00:00Z", "o": 131.0, "h": 132.0, "l": 130.0, "c": 131.0, "v": 1000, "n": 10}],
        },
        "next_page_token": None,
    }

    def fake_get(url, *, params=None, headers=None, timeout=None, **_kwargs):
        calls.append((url, dict(params or {})))
        body = json.dumps(bars_payload).encode("utf-8")
        return httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(body))}, content=body)

    sip = AlpacaHistoricalSIPSource(get=fake_get)
    closes = prices.AlpacaCorporateActionsSource(now=lambda: observed, sip_source=sip).get_total_return_closes(
        list(SYMBOLS), prior, session)
    paired = prices.paired_adjusted_closes(closes, SYMBOLS, session)
    prices.validate_benchmark_pairs(paired, set(SYMBOLS), session)
    assert set(paired) == {(symbol, session) for symbol in SYMBOLS}
    assert paired["VTI", session].close == Decimal("303")
    assert paired["VTI", session].previous_close == Decimal("300")
    assert paired["VT", session].previous_close == Decimal("130")
    assert calls[0][1]["adjustment"] == "all"
    assert {row.source for row in paired.values()} == {"alpaca-sip-1d-all"}


def test_skipped_benchmark_session_chains_without_reset_and_ignores_invalid_rows(tmp_path):
    """DC-B3 + valid-row filter: skipped benchmark session chains from last valid anchor without 100.00 reset."""
    from dataclasses import replace
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    from tradingagents.strategies.execution.price_source import AdjustedClose, paired_adjusted_closes
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor
    from tradingagents.strategies.trading_calendar import next_session, previous_session, session_close

    s0 = date(2026, 8, 3)
    s_prev, s1 = previous_session(s0), next_session(s0)
    s2 = next_session(s1)
    bench_closes = {
        ("SPY", s_prev): Decimal("500"),
        ("SPY", s0): Decimal("500"),
        ("SPY", s1): Decimal("510"),
        ("SPY", s2): Decimal("550"),  # +10% from s0 -> chains 100 -> 110!
    }
    fetch_ranges: list[tuple[date, date]] = []

    class _BenchSource:
        def __init__(self, fail_sessions: set[date]) -> None:
            self.fail_sessions = fail_sessions

        def get_daily_bars(self, tickers, start, end):
            return {}

        def get_corporate_actions(self, tickers, session):
            return []

        def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
            fetch_ranges.append((start_session, end_session_inclusive))
            if end_session_inclusive in self.fail_sessions:
                raise SourceFetchError("simulated benchmark gap", reason_code="provider_error")
            now = session_close(end_session_inclusive) + timedelta(minutes=15)
            return {
                (sym, d): AdjustedClose(sym, d, px, "alpaca", now, "all")
                for (sym, d), px in bench_closes.items()
                if sym in symbols and start_session <= d <= end_session_inclusive
            }

    cfg = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY",)))
    ledger = PortfolioLedger(tmp_path / "bench.sqlite3", "horizon_30d_size_50k", Decimal("50000"))
    try:
        ex = SessionExecutor(ledger, cfg)
        assert ex.execute_open_and_mark(s0, "ep-b3", _BenchSource(set()), {}, session_close(s0) + timedelta(minutes=20)).valid
        assert ledger.latest_benchmark_observations_before(s1, "ep-b3", ("SPY",))["SPY"].close == Decimal("100.00")

        # s1: benchmark outage skips observation; also inject an invalid s1 row to verify valid-row filter.
        assert ex.execute_open_and_mark(s1, "ep-b3", _BenchSource({s1}), {}, session_close(s1) + timedelta(minutes=20)).valid
        ledger.record_benchmark_observation(BenchmarkObservation(
            "SPY-invalid-s1", "horizon_30d_size_50k", "ep-b3", s1, "SPY", Decimal("999.00"),
            "paired_total_return_index_v2", "corrupt", session_close(s1) + timedelta(minutes=20), False, "corrupt",
        ))
        assert ledger.latest_benchmark_observations_before(s2, "ep-b3", ("SPY",))["SPY"].session == s0

        # s2: chains from s0 (last valid anchor) -> s2 in one same-vintage fetch: 100 * 550 / 500 = 110.0000!
        assert ex.execute_open_and_mark(s2, "ep-b3", _BenchSource(set()), {}, session_close(s2) + timedelta(minutes=20)).valid
        obs_s2 = ledger.latest_benchmark_observations_before(next_session(s2), "ep-b3", ("SPY",))["SPY"]
        assert obs_s2.session == s2 and obs_s2.close == Decimal("110.0000") and obs_s2.valid is True
        assert (s0, s2) in fetch_ranges

        pairs = paired_adjusted_closes(
            {k: AdjustedClose(k[0], k[1], v, "alpaca", session_close(s2), "all") for k, v in bench_closes.items()},
            ("SPY",), s2, prior_sessions={"SPY": s0},
        )
        assert pairs[("SPY", s2)].previous_session == s0 and pairs[("SPY", s2)].previous_close == Decimal("500")
    finally:
        ledger.close()
