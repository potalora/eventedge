"""Fixed broad-ETF ledger & execution boundary tests."""
from datetime import UTC, date, datetime, timedelta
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
def test_executor_requires_every_configured_etf_pair_before_acceptance(tmp_path, missing):
    from tradingagents.strategies.execution.price_source import AdjustedClose, BarValidationError
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor, SessionInputBundle
    from tradingagents.strategies.trading_calendar import previous_session

    session = date(2026, 8, 3)
    processed = datetime(2026, 8, 3, 22, tzinfo=UTC)
    ledger = PortfolioLedger(tmp_path / "executor.db", "etf-executor", Decimal("100000"))
    config = DEFAULT_GENERATION_CONFIG
    benchmarks = {(symbol, session): AdjustedClose(
        symbol=symbol, session=session, close=Decimal("100"), source="fixture-adjusted",
        fetched_at=processed, previous_session=previous_session(session), previous_close=Decimal("99"),
    ) for symbol in SYMBOLS if not (missing and symbol == "VT")}
    bundle = SessionInputBundle(session, (), {}, (), benchmarks)
    try:
        executor = SessionExecutor(ledger, config)
        if missing:
            with pytest.raises(BarValidationError, match="VT"):
                executor.validate_execution_input_bundle(session, "epoch-etf", bundle, processed)
            assert ledger.read_snapshots() == []
            assert ledger.read_benchmark_observations() == []
        else:
            executor.validate_execution_input_bundle(session, "epoch-etf", bundle, processed)
            result = executor.execute_open_and_mark(session, "epoch-etf", bundle, {}, processed)
            assert result.valid
            assert {row.symbol for row in ledger.read_benchmark_observations()} == set(SYMBOLS)
    finally:
        ledger.close()


def test_native_yahoo_multi_ticker_adjusted_shape_supports_all_four_etf_pairs(monkeypatch):
    import pandas as pd
    from tradingagents.strategies.execution import price_source as prices
    from tradingagents.strategies.trading_calendar import previous_session

    session = date(2026, 8, 3)
    prior = previous_session(session)
    observed = datetime(2026, 8, 3, 22, tzinfo=UTC)
    frame = pd.DataFrame(
        [[100., 90., 300., 130.], [101., 90.01, 303., 131.]],
        index=pd.to_datetime([prior, session]),
        columns=pd.MultiIndex.from_product([["Close"], SYMBOLS]),
    )
    calls = []

    def download(symbols, **options):
        calls.append((symbols, options))
        return frame

    monkeypatch.setattr(prices.yf, "download", download)
    closes = prices.YahooActionsBenchmarksSource(now=lambda: observed).get_total_return_closes(
        list(SYMBOLS), prior, session)
    paired = prices.paired_adjusted_closes(closes, SYMBOLS, session)
    prices.validate_benchmark_pairs(paired, set(SYMBOLS), session)
    assert set(paired) == {(symbol, session) for symbol in SYMBOLS}
    assert paired["VTI", session].close == Decimal("303")
    assert paired["VTI", session].previous_close == Decimal("300")
    assert paired["VT", session].previous_close == Decimal("130")
    assert calls[0][0] == list(SYMBOLS)
    assert calls[0][1]["auto_adjust"] is True
    assert {row.source for row in paired.values()} == {"yfinance-adjusted"}
