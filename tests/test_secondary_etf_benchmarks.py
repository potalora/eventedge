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
