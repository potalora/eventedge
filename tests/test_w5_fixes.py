"""Targeted regression tests for Wave 5 audit fixes (#137, #138)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources import noaa_yearly_source as noaa_module
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import (
    EarningsCallStrategy,
    earnings_priority_key,
)
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _has_yfinance_price_outage,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    YAHOO_RESEARCH_CORE_TICKERS,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

from test_noaa_yearly_source import StreamedCSVResponse, _build_cornbelt_csv
from test_shared_policy_volatility_evidence import SESSION, _history, _run_staging_matrix


# ---------------------------------------------------------------------------
# 1. [BUG-MEDIUM] #137 — Separate ^VIX / isolated core-ticker failures from
#    provider-level price outages
# ---------------------------------------------------------------------------


def _multiindex_prices(tickers: list[str]) -> pd.DataFrame:
    base = _history(0.025)
    frames = {}
    for tk in tickers:
        for col in base.columns:
            frames[(col, tk)] = base[col]
    return pd.DataFrame(frames, index=base.index)


def test_fetch_yfinance_vix_only_failure_sets_prices_outage_false_and_allows_ipo_quarantine(
    tmp_path, monkeypatch
):
    from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult

    sip_stub = SimpleNamespace(
        fetch_close_history=lambda tickers, start, end, *, adjustment="split": CloseHistoryResult(
            closes={tk: _history(0.025) for tk in tickers},
            missing=[],
            provider_outage=False,
        )
    )
    fred_stub = SimpleNamespace(
        is_available=lambda: True,
        requires_api_key=False,
        fetch_credit_spreads=lambda *_a, **_kw: {},
        fetch_economic_indicators=lambda *_a, **_kw: {
            "UNRATE": pd.Series([4.0], index=pd.DatetimeIndex([pd.Timestamp("2026-01-15")]))
        },
    )

    service = DataAcquisitionService(
        {},
        registry=SimpleNamespace(
            get=lambda n: fred_stub if n == "fred" else None,
            available_sources=lambda: {"fred"},
        ),
        price_source=sip_stub,
    )
    all_data = service.fetch_all_data(
        "2026-01-01", SESSION.isoformat(), needed_sources={"yfinance", "fred"}
    )
    yf_payload = all_data["yfinance"]

    assert yf_payload.get("vix_error") == "FRED VIXCLS unavailable"
    assert "error" not in yf_payload
    assert yf_payload["prices_outage"] is False
    assert "prices_failed_tickers" not in yf_payload
    assert set(yf_payload["prices"]) >= set(YAHOO_RESEARCH_CORE_TICKERS) - {"VXX"}
    assert _has_yfinance_price_outage(yf_payload) is False

    # End-to-end 16-cohort staging with a recent IPO candidate in to_quarantine must succeed.
    ipo_short = _history(0.031).tail(15)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        monkeypatch.setattr(
            self.data_acquisition,
            "fetch_missing_prices",
            lambda tickers, start, end, *, strict=False: {
                tk: self.data_acquisition.price_cache.setdefault(tk, ipo_short) for tk in tickers
            },
        )
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NEWIPO": ipo_short, "NCL": _history(0.033)},
        signal_tickers=("NEWIPO", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert len(staged) == 16
        assert all(not row["error"] and row["staging_valid"] and not row["degraded"] for row in results.values())
        issues = owner._metric_store.read_candidate_input_issues(owner._epoch_id, SESSION)
        assert [(i.ticker, i.reason_code) for i in issues] == [("NEWIPO", "insufficient_history")]
    finally:
        owner.close()


def test_fetch_yfinance_isolated_core_ticker_failure_allows_ipo_quarantine(tmp_path, monkeypatch):
    from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult

    healthy_core = [t for t in YAHOO_RESEARCH_CORE_TICKERS if t != "WEAT"]
    sip_stub = SimpleNamespace(
        fetch_close_history=lambda tickers, start, end, *, adjustment="split": CloseHistoryResult(
            closes={tk: _history(0.025) for tk in tickers if tk != "WEAT"},
            missing=["WEAT"],
            provider_outage=False,
        )
    )

    service = DataAcquisitionService({}, price_source=sip_stub)
    yf_payload = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())

    assert yf_payload.get("error")
    assert yf_payload["prices_outage"] is False
    assert yf_payload["prices_failed_tickers"] == ["WEAT"]
    assert "SPY" in yf_payload["prices"] and "WEAT" not in yf_payload["prices"]
    assert set(healthy_core) <= set(yf_payload["prices"]) | {"VXX"}

    ipo_short = _history(0.031).tail(15)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        monkeypatch.setattr(
            self.data_acquisition,
            "fetch_missing_prices",
            lambda tickers, start, end, *, strict=False: {
                tk: self.data_acquisition.price_cache.setdefault(tk, ipo_short) for tk in tickers
            },
        )
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NEWIPO": ipo_short, "NCL": _history(0.033)},
        signal_tickers=("NEWIPO", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert len(staged) == 16
        assert all(not row["error"] and row["staging_valid"] for row in results.values())
    finally:
        owner.close()


@pytest.mark.parametrize("outage_kind", ["empty_prices", "http_503", "all_tickers_failed"])
def test_fetch_yfinance_provider_outage_sets_prices_outage_true_and_fails_closed(
    tmp_path, monkeypatch, outage_kind
):
    source = YFinanceSource()
    if outage_kind == "empty_prices":
        monkeypatch.setattr(source, "fetch_prices", lambda *a, **kw: pd.DataFrame())
    elif outage_kind == "http_503":
        monkeypatch.setattr(
            source,
            "fetch_prices",
            lambda *a, **kw: (_ for _ in ()).throw(
                SourceFetchError("Yahoo 503", reason_code="http_error", http_status=503)
            ),
        )
    else:
        monkeypatch.setattr(
            source,
            "fetch_prices",
            lambda *a, **kw: (_ for _ in ()).throw(
                SourceFetchError(
                    "Yahoo symbol history incomplete",
                    reason_code="invalid_response",
                    failed_operations={tk: "invalid_response" for tk in YAHOO_RESEARCH_CORE_TICKERS},
                    partial_data={"prices": pd.DataFrame()},
                )
            ),
        )
    monkeypatch.setattr(source, "fetch_vix", lambda *a, **kw: pd.DataFrame({"Close": [18.5]}))

    service = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: source if n == "yfinance" else None))
    yf_payload = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())

    assert yf_payload["prices_outage"] is True
    assert _has_yfinance_price_outage(yf_payload) is True

    ipo_short = _history(0.031).tail(15)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        monkeypatch.setattr(
            self.data_acquisition,
            "fetch_missing_prices",
            lambda tickers, start, end, *, strict=False: {
                tk: self.data_acquisition.price_cache.setdefault(tk, ipo_short) for tk in tickers
            },
        )
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NEWIPO": ipo_short, "NCL": _history(0.033)},
        signal_tickers=("NEWIPO", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert not staged
        assert all(row["error"] and not row["staging_valid"] for row in results.values())
    finally:
        owner.close()


# ---------------------------------------------------------------------------
# 2. [BUG-MEDIUM] #138 item 1 — Nullable strings in Finnhub /company-news
# ---------------------------------------------------------------------------


def test_finnhub_nullable_company_news_fields_do_not_crash_supply_chain(monkeypatch):
    src = FinnhubSource(api_key="test-key")
    monkeypatch.setattr(
        src,
        "_request_json",
        lambda *a, **kw: [
            {
                "headline": "Factory fire causes major supply chain disruption",
                "summary": None,
                "source": None,
                "url": "https://example.com/disruption-1",
                "category": None,
                "datetime": 1760000000,
            }
        ],
    )
    articles = src.fetch_company_news("AAPL", "2026-10-01", "2026-10-09")
    assert len(articles) == 1
    assert articles[0]["summary"] == ""
    assert articles[0]["source"] == ""
    assert articles[0]["category"] == ""
    assert articles[0]["url"] == "https://example.com/disruption-1"

    disruption_news = [dict(a, symbol="AAPL") for a in articles]
    candidates = SupplyChainStrategy().screen(
        {"finnhub": {"disruption_news": disruption_news, "supply_chains": {"AAPL": ["TSM"]}}},
        "2026-10-09",
        {"analysis_budget": 4},
    )
    assert len(candidates) == 1
    assert candidates[0].ticker == "AAPL"
    assert candidates[0].metadata["summary"] == ""
    assert candidates[0].metadata["source"] == ""


def test_supply_chain_and_commodity_macro_defensively_handle_none_fields():
    raw_news = [
        {"symbol": None, "headline": "Port strike", "summary": None, "url": "https://example.com/0"},
        {
            "symbol": "AAPL",
            "headline": "Semiconductor shortage slows assembly",
            "summary": None,
            "source": None,
            "url": "https://example.com/1",
            "published_at": "2026-10-09T12:00:00+00:00",
        },
    ]
    cands = SupplyChainStrategy().screen(
        {"finnhub": {"disruption_news": raw_news, "supply_chains": {}}},
        "2026-10-09",
        {"analysis_budget": 4},
    )
    assert [c.ticker for c in cands] == ["AAPL"]
    assert cands[0].metadata["summary"] == ""
    assert cands[0].metadata["source"] == ""

    assert (
        CommodityMacroStrategy._scan_catalysts(
            "gold", {"finnhub": {"news": None, "disruption_news": None}}
        )
        is False
    )
    assert (
        CommodityMacroStrategy._scan_catalysts(
            "gold",
            {
                "finnhub": {
                    "news": None,
                    "disruption_news": [{"headline": None}, {"headline": "Gold hits record high"}],
                }
            },
        )
        is True
    )


# ---------------------------------------------------------------------------
# 3. [BUG-MEDIUM] #138 item 2 — NOAAYearlySource disk cache not poisoned
# ---------------------------------------------------------------------------


def test_noaa_cache_not_poisoned_by_http_200_html_error_page(monkeypatch, tmp_path):
    valid_csv = _build_cornbelt_csv("2026-06-12", "2026-07-18")
    html_error = b"<html><body>Service temporarily unavailable</body></html>"
    responses = [
        StreamedCSVResponse(html_error, status_code=200, headers={"ETag": '"bad-etag"'}),
        StreamedCSVResponse(valid_csv, status_code=200, headers={"ETag": '"good-etag"'}),
    ]
    http_calls = []

    def fake_get(url, **kwargs):
        http_calls.append(kwargs.get("headers", {}))
        return responses.pop(0)

    monkeypatch.setattr(noaa_module, "_yearly_http_get", fake_get)
    monkeypatch.setattr(noaa_module, "current_vintage_date", lambda: "2026-07-18")

    src = noaa_module.NOAAYearlySource(cache_dir=tmp_path)
    with pytest.raises(SourceFetchError, match="header invalid"):
        src.fetch_ag_weather_summary("2026-07-18")

    # Invalid HTTP 200 payload must NOT be written to disk cache.
    assert list(tmp_path.iterdir()) == []
    assert len(http_calls) == 1

    # Second call retries NOAA and caches once validated & complete.
    ok = src.fetch_ag_weather_summary("2026-07-18")
    assert ok["coverage"]["complete"] is True
    assert len(http_calls) == 2
    assert len(list(tmp_path.glob("*.csv"))) == 1

    # Third call hits daily cache with zero additional HTTP calls.
    cached = src.fetch_ag_weather_summary("2026-07-18")
    assert cached["coverage"]["files"][0]["cache_hit"] == "daily"
    assert len(http_calls) == 2


def test_noaa_cache_not_poisoned_by_incomplete_state_coverage_and_supports_304(
    monkeypatch, tmp_path
):
    complete_csv = _build_cornbelt_csv("2026-06-12", "2026-07-18")
    # Drop all rows belonging to IA stations so state coverage is incomplete.
    ia_stations = {st for st, state in noaa_module.CORN_BELT_STATIONS.items() if state == "IA"}
    incomplete_lines = [
        line
        for line in complete_csv.decode("utf-8").splitlines()
        if not any(line.startswith(f'"{st}",') for st in ia_stations)
    ]
    incomplete_csv = ("\n".join(incomplete_lines) + "\n").encode("utf-8")

    responses = [
        StreamedCSVResponse(incomplete_csv, status_code=200, headers={"ETag": '"partial-v1"'}),
        StreamedCSVResponse(complete_csv, status_code=200, headers={"ETag": '"complete-v2"'}),
        StreamedCSVResponse(b"", status_code=304, headers={"ETag": '"complete-v2"'}),
    ]
    http_calls = []

    def fake_get(url, **kwargs):
        http_calls.append(kwargs.get("headers", {}))
        return responses.pop(0)

    monkeypatch.setattr(noaa_module, "_yearly_http_get", fake_get)
    monkeypatch.setattr(noaa_module, "current_vintage_date", lambda: "2026-07-18")

    src = noaa_module.NOAAYearlySource(cache_dir=tmp_path)
    with pytest.raises(SourceFetchError) as exc_info:
        src.fetch_ag_weather_summary("2026-07-18")
    assert exc_info.value.reason_code == "batch_failure"
    assert list(tmp_path.iterdir()) == []
    assert len(http_calls) == 1

    # Retry succeeds once IA stations publish, and commits cache.
    ok = src.fetch_ag_weather_summary("2026-07-18")
    assert ok["coverage"]["complete"] is True
    assert len(http_calls) == 2

    # Next-day vintage revalidates via 304 and updates vintage metadata on disk.
    monkeypatch.setattr(noaa_module, "current_vintage_date", lambda: "2026-07-19")
    revalidated = src.fetch_ag_weather_summary("2026-07-18")
    assert revalidated["coverage"]["files"][0]["cache_hit"] == "etag_304"
    assert len(http_calls) == 3
    assert http_calls[2].get("If-None-Match") == '"complete-v2"'

    # Subsequent call on the new vintage day hits daily cache without extra HTTP calls.
    same_new_day = src.fetch_ag_weather_summary("2026-07-18")
    assert same_new_day["coverage"]["files"][0]["cache_hit"] == "daily"
    assert len(http_calls) == 3


# ---------------------------------------------------------------------------
# 4. [BUG-MEDIUM] #138 item 3 — Exact inline EPS meet handling
# ---------------------------------------------------------------------------


def test_earnings_call_exact_eps_meet_without_news_is_skipped_and_never_evicts_news():
    strat = EarningsCallStrategy()
    meet_no_news = {
        "symbol": "MEET",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "eps_actual": 1.00,
        "eps_estimate": 1.00,
        "transcript_text": "",
        "news_count": 0,
    }
    calendar_meet = {
        "symbol": "CALM",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "epsActual": 2.50,
        "epsEstimate": 2.50,
    }
    news_only = {
        "symbol": "NEWS",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "transcript_text": "Company raised full-year operating margin guidance.",
        "news_count": 2,
    }

    # Exact meets with no news must never emit a short/score=0.0 candidate.
    empty = strat.screen(
        {"finnhub": {"transcripts": [meet_no_news], "earnings_calendar": [calendar_meet]}},
        "2026-10-15",
        {"analysis_budget": 4},
    )
    assert empty == []

    # Under budget=1, exact meet does NOT evict a valid news_only candidate.
    admitted = strat.screen(
        {
            "finnhub": {
                "transcripts": [meet_no_news, news_only],
                "earnings_calendar": [calendar_meet],
            }
        },
        "2026-10-15",
        {"analysis_budget": 1},
    )
    assert [c.ticker for c in admitted] == ["NEWS"]
    assert admitted[0].metadata["evidence_mode"] == "news_only"
    assert admitted[0].metadata["needs_llm_analysis"] is True


def test_earnings_call_exact_eps_meet_with_news_preserves_metadata_and_ranks_after_nonzero():
    strat = EarningsCallStrategy()
    meet_with_news = {
        "symbol": "MEETN",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "eps_actual": 1.00,
        "eps_estimate": 1.00,
        "market_cap": 900_000_000_000,
        "transcript_text": "CEO announced unexpected restructuring and buyback.",
        "news_count": 1,
    }
    small_beat = {
        "symbol": "BEAT",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "eps_actual": 1.05,
        "eps_estimate": 1.00,
        "market_cap": 1_000_000_000,
        "transcript_text": "",
        "news_count": 0,
    }

    # Priority key treats 0.0 surprise as non-surprise tier (has_surprise == 1).
    assert earnings_priority_key(small_beat)[0] == 0
    assert earnings_priority_key(meet_with_news)[0] == 1
    assert earnings_priority_key(small_beat) < earnings_priority_key(meet_with_news)

    admitted = strat.screen(
        {"finnhub": {"transcripts": [meet_with_news, small_beat]}},
        "2026-10-15",
        {"analysis_budget": 2},
    )
    assert [c.ticker for c in admitted] == ["BEAT", "MEETN"]
    meet_cand = admitted[1]
    assert meet_cand.direction == "long"
    assert meet_cand.score == 0.5
    assert meet_cand.metadata["evidence_mode"] == "news_only"
    assert meet_cand.metadata["needs_llm_analysis"] is True
    assert meet_cand.metadata["signal_tier"] == "paper_only"
    assert meet_cand.metadata["eps_actual"] == 1.00
    assert meet_cand.metadata["eps_estimate"] == 1.00
    assert meet_cand.metadata["eps_surprise_pct"] == 0.0


# ---------------------------------------------------------------------------
# 5. [MINOR] PortfolioCommittee._llm_synthesize short-circuits empty post-filter
# ---------------------------------------------------------------------------


@patch.object(PortfolioCommittee, "_get_client")
@patch.object(PortfolioCommittee, "_call_llm")
def test_committee_llm_synthesize_short_circuits_when_all_shorts_blocked(mock_call, mock_client):
    mock_client.return_value = object()
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    blocked_only = [
        {
            "ticker": "LCID",
            "direction": "short",
            "score": 0.45,
            "strategy": "supply_chain",
            "metadata": {"llm_analysis": {"conviction": 0.45}},
        }
    ]

    recs = committee.synthesize_horizon("30d", blocked_only)
    assert recs == []
    assert committee.last_decision_status["status"] == "abstained"
    assert committee.last_decision_status["degraded"] is False
    mock_call.assert_not_called()
