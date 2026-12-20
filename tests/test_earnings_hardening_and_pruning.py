"""Regression tests for Track Q EventEdge pruning, telemetry, and earnings_call hardening."""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tradingagents.strategies.config import GenerationConfig, read_generation_config_bytes
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.modules.earnings_call import (
    DEFAULT_STOP_LOSS_PCT,
    EPS_SURPRISE_DENOM_FLOOR,
    EarningsCallStrategy,
    compute_eps_surprise_pct,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    YAHOO_REGIME_CORE_TICKERS,
    YAHOO_RESEARCH_CORE_TICKERS,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


class _FakeFinnhubSource:
    name = "finnhub"

    def __init__(self, calendar_rows: list[dict[str, Any]]) -> None:
        self._calendar_rows = calendar_rows
        self.calendar_windows: list[tuple[str, str]] = []
        self.news_symbols: list[str] = []
        self.sc_news_symbols: list[str] = []
        self.peers_called: int = 0

    def is_available(self) -> bool:
        return True

    def new_workflow_deadline(self, max_budget_s: float | None = None) -> float:
        return 1e18

    def fetch_recent_earnings(
        self, date_from: str, date_to: str, *, deadline: float | None = None
    ) -> list[dict[str, Any]]:
        self.calendar_windows.append((date_from, date_to))
        return list(self._calendar_rows)

    def fetch_earnings_news(
        self, symbol: str, earnings_date: str, *, deadline: float | None = None
    ) -> list[dict[str, Any]]:
        self.news_symbols.append(symbol)
        return [
            {
                "source": "Reuters",
                "headline": f"{symbol} beats quarterly expectations",
                "summary": "Revenue and EPS topped consensus.",
                "published_at": f"{earnings_date}T21:00:00+00:00",
            }
        ]

    def fetch_company_news(
        self, symbol: str, date_from: str, date_to: str, *, deadline: float | None = None
    ) -> list[dict[str, Any]]:
        self.sc_news_symbols.append(symbol)
        return []

    def fetch_supply_chains(
        self, symbols: list[str], *, deadline: float | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        self.peers_called += 1
        return {}


class _FakeYFinanceSource(YFinanceSource):
    name = "yfinance"

    def __init__(self) -> None:
        self.requested_tickers: list[list[str]] = []

    def is_available(self) -> bool:
        return True

    def fetch_prices(self, tickers: list[str], start_date: str, end_date: str):
        import pandas as pd

        self.requested_tickers.append(list(tickers))
        idx = pd.to_datetime([end_date])
        cols = pd.MultiIndex.from_product([["Close"], tickers])
        return pd.DataFrame([[100.0] * len(tickers)], index=idx, columns=cols)

    def fetch_vix(self, start_date: str, end_date: str):
        import pandas as pd

        return pd.DataFrame({"Close": [18.0]}, index=pd.to_datetime([end_date]))


def test_gemini4_clean_profile_prunes_dead_strategies_and_hardens_telemetry() -> None:
    _, cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE)
    assert cfg.enabled_strategies == ("earnings_call",)
    assert "IWM" in cfg.paper_ledger.benchmark_symbols
    assert cfg.paper_ledger.slippage_bps == "25"
    assert cfg.paper_ledger.cost_model_version == "equity-25bps-act365-v3"
    assert cfg.risk_gate.global_stop_loss_pct == 0.15


def test_earnings_surprise_signed_pct_and_025_denom_floor() -> None:
    assert EPS_SURPRISE_DENOM_FLOOR == 0.25
    # Micro-cap $0.01 estimate should use 0.25 floor, not 0.10
    assert compute_eps_surprise_pct({"epsActual": 0.11, "epsEstimate": 0.01}) == 40.0
    # Negative surprise preserves negative sign in percent units
    assert compute_eps_surprise_pct({"epsActual": -0.25, "epsEstimate": 0.50}) == -150.0


def test_earnings_check_exit_uses_configurable_12pct_stop() -> None:
    strat = EarningsCallStrategy()
    params = strat.get_default_params("30d")
    assert params["stop_loss_pct"] == DEFAULT_STOP_LOSS_PCT == 0.12

    # Normal -6% post-earnings volatility must NOT stop out
    assert strat.check_exit("NVDA", 100.0, 94.0, 3, params, {}, direction="long") == (False, "")
    # -13% breaches the 12% tail stop
    assert strat.check_exit("NVDA", 100.0, 87.0, 3, params, {}, direction="long") == (True, "stop_loss")
    # Explicit None disables close-to-close stop
    assert strat.check_exit("NVDA", 100.0, 80.0, 3, {"hold_days": 20, "stop_loss_pct": None}, {}) == (False, "")
    # Invalid stop_loss_pct values fail closed
    for bad in (True, False, 0.0, -0.05, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="stop_loss_pct"):
            strat.check_exit("NVDA", 100.0, 99.0, 3, {"hold_days": 20, "stop_loss_pct": bad}, {})


def test_finnhub_prefilters_illiquid_before_news_budget_and_skips_supply_chain() -> None:
    rows = [
        # Huge nominal surprise on illiquid penny stock -> would steal budget slot 1 without upstream prefilter
        {"symbol": "ILLQ", "date": "2026-10-14", "year": 2026, "quarter": 3, "epsActual": 2.00, "epsEstimate": 0.01},
        # Moderate surprise (+35%) on liquid stock -> must get the 1 news budget slot
        {"symbol": "LIQD", "date": "2026-10-14", "year": 2026, "quarter": 3, "epsActual": 1.35, "epsEstimate": 1.00},
        # Negative surprise (-25%) on liquid stock -> verifies signed percentage output
        {"symbol": "NEGD", "date": "2026-10-14", "year": 2026, "quarter": 3, "epsActual": 0.75, "epsEstimate": 1.00},
    ]
    fake_finnhub = _FakeFinnhubSource(rows)
    reg = DataSourceRegistry()
    reg.register(fake_finnhub)

    cfg = GenerationConfig.from_dict({"enabled_strategies": ["earnings_call"]})
    svc = DataAcquisitionService(cfg, registry=reg)
    svc.ar_config["finnhub_acquisition"] = {"earnings_news_budget": 1, "earnings_article_budget": 2}

    prefilter_calls: list[list[str]] = []

    def _prefilter(symbols: Any) -> dict[str, str]:
        prefilter_calls.append(list(symbols))
        return {"ILLQ": "illiquid_or_untradable"}

    out = svc.fetch_finnhub_data(
        "2026-10-14",
        liquidity_prefilter=_prefilter,
        blocked_tickers=("GOOG",),
    )

    # 1. Tightened 3-day calendar lookback (2026-10-11 .. 2026-10-14)
    assert fake_finnhub.calendar_windows == [("2026-10-11", "2026-10-14")]
    # 2. Single upstream prefilter ran before slicing earnings_news_budget=1
    assert prefilter_calls == [["ILLQ", "LIQD", "NEGD"]]
    assert fake_finnhub.news_symbols == ["LIQD"]
    assert out["earnings_liquidity_exclusions"] == {"ILLQ": "illiquid_or_untradable"}
    assert out["coverage"]["earnings_news_skipped_illiquid"] == 1
    # 3. Supply-chain Finnhub news & peers completely skipped when disabled
    assert fake_finnhub.sc_news_symbols == []
    assert fake_finnhub.peers_called == 0
    assert out["coverage"]["supply_chain_query_universe"] == []
    # 4. Signed percent eps_surprise_pct (NOT unsigned fraction)
    by_sym = {t["symbol"]: t for t in out["transcripts"]}
    assert by_sym["LIQD"]["eps_surprise_pct"] == 35.0
    assert by_sym["NEGD"]["eps_surprise_pct"] == -25.0


def test_yfinance_skips_ag_tickers_when_weather_ag_disabled() -> None:
    fake_yf = _FakeYFinanceSource()
    reg = DataSourceRegistry()
    reg.register(fake_yf)

    cfg_pruned = GenerationConfig.from_dict({"enabled_strategies": ["earnings_call"]})
    svc_pruned = DataAcquisitionService(cfg_pruned, registry=reg)
    out_pruned = svc_pruned.fetch_yfinance_data("2026-10-01", "2026-10-14")
    assert fake_yf.requested_tickers[-1] == list(YAHOO_REGIME_CORE_TICKERS)
    assert out_pruned["prices_outage"] is False
    assert set(out_pruned["prices"]) == set(YAHOO_REGIME_CORE_TICKERS)

    cfg_ag = GenerationConfig.from_dict({"enabled_strategies": ["weather_ag"]})
    svc_ag = DataAcquisitionService(cfg_ag, registry=reg)
    out_ag = svc_ag.fetch_yfinance_data("2026-10-01", "2026-10-14")
    assert fake_yf.requested_tickers[-1] == list(YAHOO_RESEARCH_CORE_TICKERS)
    assert out_ag["prices_outage"] is False
    assert set(out_ag["prices"]) == set(YAHOO_RESEARCH_CORE_TICKERS)


def test_prefilter_exception_does_not_poison_finnhub_and_holiday_lookback_preserves_prior_session() -> None:
    # 2026-04-06 is Monday after Good Friday -> previous_session is Thu 2026-04-02 (4 calendar days prior)
    rows = [
        {"symbol": "LIQD", "date": "2026-04-02", "year": 2026, "quarter": 1, "epsActual": 1.40, "epsEstimate": 1.00},
    ]
    fake_finnhub = _FakeFinnhubSource(rows)
    reg = DataSourceRegistry()
    reg.register(fake_finnhub)

    cfg = GenerationConfig.from_dict({"enabled_strategies": ["earnings_call"]})
    svc = DataAcquisitionService(cfg, registry=reg)

    def _boom(_symbols: Any) -> dict[str, str]:
        raise RuntimeError("unexpected SIP client error")

    out = svc.fetch_finnhub_data("2026-04-06", liquidity_prefilter=_boom)
    assert "error" not in out
    assert fake_finnhub.calendar_windows == [("2026-04-02", "2026-04-06")]
    assert out["earnings_liquidity_exclusions"] == {}
    assert [t["symbol"] for t in out["transcripts"]] == ["LIQD"]
    assert fake_finnhub.news_symbols == ["LIQD"]
