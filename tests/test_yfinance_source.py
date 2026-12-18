"""Dedicated offline tests for YFinanceSource, AlpacaCorporateActionsSource, and Finnhub EnrichmentSource profiles."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tests.conftest import deny_live_sockets
from tests.fixtures.real_payloads.replay import (
    RealWireReplay,
    load_captured_yfinance_frame,
)
from tradingagents.strategies.data_sources.enrichment_source import EnrichmentSource
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.yfinance_source import (
    YFinanceSource,
    normalize_ticker,
    normalize_tickers,
)
from tradingagents.strategies.execution.price_source import AlpacaCorporateActionsSource

_ET = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def test_yfinance_source_protocol_and_ticker_normalization() -> None:
    src = YFinanceSource()
    assert src.name == "yfinance"
    assert src.requires_api_key is False
    assert src.is_available() is True
    assert normalize_ticker("BRK/B") == "BRK-B"
    assert normalize_tickers(["SPY", "BRK/B"]) == ["SPY", "BRK-B"]
    assert "error" in src.fetch({"method": "unsupported"})


def test_yfinance_source_fetch_prices_and_vix_captured_multiindex(tmp_path: Path) -> None:
    """Real captured MultiIndex OHLCV + ^VIX fixtures parse cleanly through YFinanceSource."""
    with RealWireReplay(session_date="2026-12-08", use_yf_fixture=True, cache_dir=tmp_path / "yf") as replay:
        src = YFinanceSource()
        df = src.fetch_prices(["SPY", "AAPL", "NVDA"], "2026-09-01", "2026-12-09")
        assert isinstance(df.columns, pd.MultiIndex)
        assert len(df) >= 60
        for tk in ("SPY", "AAPL", "NVDA"):
            assert ("Close", tk) in df.columns
            assert df[("Close", tk)].notna().all()
            assert (df[("Close", tk)] > 0).all()

        # Single-ticker dispatch also returns valid MultiIndex-normalized prices
        single_res = src.fetch({"method": "prices", "tickers": ["SPY"], "start": "2026-11-01", "end": "2026-12-09"})
        assert "error" not in single_res and single_res["data"]

        vix = src.fetch_vix("2026-09-01", "2026-12-09")
        assert not isinstance(vix.columns, pd.MultiIndex)
        assert "Close" in vix.columns
        assert len(vix) >= 60
        assert (vix["Close"] > 0).all()
        assert len(replay.yfinance_calls) == 3


def test_yfinance_source_rejects_empty_nan_and_preserves_partial_failures(tmp_path: Path) -> None:
    """NaN/zero closes and missing symbols fail closed while retaining valid partial history."""
    captured = load_captured_yfinance_frame("equities")

    # 1. Partial failure: valid AAPL + missing FAKE -> SourceFetchError with AAPL retained in partial_data
    with RealWireReplay(session_date="2026-12-08", use_yf_fixture=True, cache_dir=tmp_path / "yf"):
        src = YFinanceSource()
        with pytest.raises(SourceFetchError) as exc:
            src.fetch_prices(["AAPL", "FAKE_MISSING"], "2026-11-01", "2026-12-09")
        assert exc.value.reason_code == "invalid_response"
        assert exc.value.failed_operations == {"FAKE_MISSING": "invalid_response"}
        partial = exc.value.partial_data["prices"]
        assert ("Close", "AAPL") in partial.columns
        assert ("Close", "FAKE_MISSING") not in partial.columns

    # 2. Trailing NaN close on NVDA rejects NVDA while retaining SPY
    corrupted = captured.copy()
    corrupted.iloc[-1, corrupted.columns.get_loc(("Close", "NVDA"))] = float("nan")
    with patch("yfinance.download", return_value=corrupted):
        with pytest.raises(SourceFetchError) as exc_nan:
            YFinanceSource().fetch_prices(["SPY", "NVDA"], "2026-09-01", "2026-12-09")
        assert exc_nan.value.reason_code == "invalid_response"
        assert "NVDA" in exc_nan.value.failed_operations
        assert "SPY" not in exc_nan.value.failed_operations

    # 3. Empty DataFrame fails closed for both prices and VIX (R10 provider_maintenance)
    with patch("yfinance.download", return_value=pd.DataFrame()):
        with pytest.raises(SourceFetchError) as exc_empty:
            YFinanceSource().fetch_prices(["SPY"], "2026-11-01", "2026-12-09")
        assert exc_empty.value.reason_code == "provider_maintenance"
        with pytest.raises(SourceFetchError) as exc_vix:
            YFinanceSource().fetch_vix("2026-11-01", "2026-12-09")
        assert exc_vix.value.reason_code == "provider_maintenance"

    # 4. Non-positive VIX close fails closed
    bad_vix = load_captured_yfinance_frame("vix").copy()
    bad_vix.iloc[-1, bad_vix.columns.get_loc(("Close", "^VIX"))] = 0.0
    with patch("yfinance.download", return_value=bad_vix):
        with pytest.raises(SourceFetchError) as exc_vix_zero:
            YFinanceSource().fetch_vix("2026-09-01", "2026-12-09")
        assert exc_vix_zero.value.reason_code == "invalid_response"


def test_yfinance_source_remaps_slash_tickers_back(tmp_path: Path) -> None:
    """Slash tickers (e.g. BRK/B) are normalized to BRK-B for Yahoo and remapped back."""
    base = load_captured_yfinance_frame("equities")
    brk_cols = [(f, "BRK-B") for f, t in base.columns if t == "AAPL"]
    brk_df = base[[c for c in base.columns if c[1] == "AAPL"]].copy()
    brk_df.columns = pd.MultiIndex.from_tuples(brk_cols, names=["Price", "Ticker"])
    with patch("yfinance.download", return_value=brk_df) as dl:
        res = YFinanceSource().fetch_prices(["BRK/B"], "2026-09-01", "2026-12-09")
        assert dl.call_args.args[0] == ["BRK-B"]
        assert ("Close", "BRK/B") in res.columns


def test_alpaca_corporate_actions_source_real_actions_and_total_return_closes(tmp_path: Path) -> None:
    """AlpacaCorporateActionsSource parses real splits, dividends, and adjustment='all' closes."""
    # Real AAPL dividend on 2025-11-10 + total-return benchmark closes for SPY
    day = date(2025, 11, 10)
    now = datetime(2025, 11, 10, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(session_date="2025-11-10", now=now, cache_dir=tmp_path / "yf") as replay:
        src = AlpacaCorporateActionsSource(now=lambda: now)
        actions = src.get_corporate_actions(["AAPL"], day)
        assert len(actions) == 1
        div = actions[0]
        assert div.action_type == "cash_dividend"
        assert div.cash_per_share == Decimal("0.26")
        assert div.payment_date == date(2025, 11, 13)
        assert div.payment_source == "alpaca-corporate-actions-v1"

        closes = src.get_total_return_closes(["SPY"], date(2025, 11, 7), day)
        assert ("SPY", date(2025, 11, 7)) in closes and ("SPY", day) in closes
        assert closes[("SPY", day)].source == "alpaca-sip-1d-all"
        assert closes[("SPY", day)].close > Decimal("0")
        assert replay.yfinance_calls == []

    # Real CRWD 4:1 forward split on 2026-07-02
    split_day = date(2026, 7, 2)
    split_now = datetime(2026, 7, 2, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
    with RealWireReplay(session_date="2026-07-02", now=split_now, cache_dir=tmp_path / "yf2"):
        actions = AlpacaCorporateActionsSource(now=lambda: split_now).get_corporate_actions(["CRWD"], split_day)
        assert len(actions) == 1
        assert actions[0].action_type == "split"
        assert actions[0].ratio == Decimal("4")


def test_enrichment_source_fetch_profiles_captured_equity_vs_etf(tmp_path: Path) -> None:
    """EnrichmentSource.fetch_profiles handles Finnhub /stock/profile2 equities (AAPL, LMT) vs ETFs (SPY, DBA) with 0 Yahoo calls."""
    with RealWireReplay(session_date="2026-12-08", cache_dir=tmp_path / "yf") as replay:
        es = EnrichmentSource()
        res = es.fetch_profiles(["AAPL", "LMT", "SPY", "DBA"])
        assert res["errors"] == {}
        assert replay.yfinance_calls == []
        profiles = res["profiles"]
        assert set(profiles) == {"AAPL", "LMT", "SPY", "DBA"}
        # Equities carry sector/industry/market_cap from Finnhub /stock/profile2
        assert profiles["AAPL"]["sector"] == "Consumer Electronics"
        assert profiles["AAPL"]["industry"] == "Consumer Electronics"
        assert profiles["LMT"]["sector"] == "Aerospace & Defense"
        assert profiles["AAPL"]["market_cap"] > 0
        # ETFs normalize with asset_type='ETF' and corporate_sector_status='not_applicable'
        for etf in ("SPY", "DBA"):
            assert profiles[etf]["asset_type"] == "ETF"
            assert profiles[etf]["corporate_sector_status"] == "not_applicable"
            assert profiles[etf]["market_cap"] is None
            assert "sector" not in profiles[etf]
