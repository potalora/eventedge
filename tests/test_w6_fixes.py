"""Targeted regression tests for Wave 6 orchestration audit fixes (#149)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _has_yfinance_price_outage,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    YAHOO_RESEARCH_CORE_TICKERS,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

from test_shared_policy_volatility_evidence import SESSION, _history, _run_staging_matrix


def _multiindex_prices(tickers: list[str], *, frame: pd.DataFrame | None = None) -> pd.DataFrame:
    base = _history(0.025) if frame is None else frame
    frames = {}
    for tk in tickers:
        for col in base.columns:
            frames[(col, tk)] = base[col].copy()
    return pd.DataFrame(frames, index=base.index)


# ---------------------------------------------------------------------------
# 1. [BUG-MEDIUM] Provider-wide Yahoo core-ticker failure with partial prices
# ---------------------------------------------------------------------------


def test_fetch_yfinance_13_of_13_failed_with_partial_usable_rows_is_outage(monkeypatch):
    """All 13 core tickers failing with stale/NaN last bar still produce partial_data['prices'],
    which MUST still fail closed as prices_outage=True."""
    source = YFinanceSource()
    stale_frame = _history(0.025).copy()
    stale_frame.iloc[-1, stale_frame.columns.get_loc("Close")] = np.nan
    all_stale_df = _multiindex_prices(list(YAHOO_RESEARCH_CORE_TICKERS), frame=stale_frame)

    import yfinance as yf

    monkeypatch.setattr(yf, "download", lambda *a, **kw: all_stale_df.copy())
    monkeypatch.setattr(source, "fetch_vix", lambda *a, **kw: pd.DataFrame({"Close": [18.5]}))

    service = DataAcquisitionService(
        {}, registry=SimpleNamespace(get=lambda n: source if n == "yfinance" else None)
    )
    yf_payload = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())

    # YFinanceSource retained usable rows for all 13 tickers, yet 0/13 are healthy.
    assert len(yf_payload["prices"]) == len(YAHOO_RESEARCH_CORE_TICKERS)
    assert yf_payload["prices_outage"] is True
    assert _has_yfinance_price_outage(yf_payload) is True


def test_fetch_yfinance_non_core_failed_op_and_only_failed_partial_rows_fail_closed(monkeypatch):
    source = YFinanceSource()
    monkeypatch.setattr(source, "fetch_vix", lambda *a, **kw: pd.DataFrame({"Close": [18.5]}))
    service = DataAcquisitionService(
        {}, registry=SimpleNamespace(get=lambda n: source if n == "yfinance" else None)
    )

    # Case A: Unexpected non-core key in failed_operations must fail closed even with healthy peers.
    healthy_df = _multiindex_prices(list(YAHOO_RESEARCH_CORE_TICKERS))

    def fail_non_core(*args, **kwargs):
        raise SourceFetchError(
            "Yahoo symbol history incomplete",
            reason_code="invalid_response",
            failed_operations={"NOT_A_CORE_TICKER": "invalid_response"},
            partial_data={"prices": healthy_df},
        )

    monkeypatch.setattr(source, "fetch_prices", fail_non_core)
    res_non_core = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())
    assert res_non_core["prices_outage"] is True
    assert _has_yfinance_price_outage(res_non_core) is True

    # Case B: Subset of core tickers failed, but partial_data['prices'] ONLY has failed tickers
    # (0 healthy non-failed core tickers present).
    partial_only_failed = _multiindex_prices(["FMC"])

    def fail_only_failed_rows(*args, **kwargs):
        raise SourceFetchError(
            "Yahoo symbol history incomplete",
            reason_code="invalid_response",
            failed_operations={"FMC": "invalid_response"},
            partial_data={"prices": partial_only_failed},
        )

    monkeypatch.setattr(source, "fetch_prices", fail_only_failed_rows)
    res_no_healthy = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())
    assert res_no_healthy["prices_outage"] is True
    assert _has_yfinance_price_outage(res_no_healthy) is True


def test_fetch_yfinance_single_failed_core_with_12_healthy_peers_not_outage(monkeypatch):
    source = YFinanceSource()
    healthy_core = [t for t in YAHOO_RESEARCH_CORE_TICKERS if t != "FMC"]
    partial_df = _multiindex_prices(healthy_core)

    def fail_fmc(*args, **kwargs):
        raise SourceFetchError(
            "Yahoo symbol history incomplete",
            reason_code="invalid_response",
            failed_operations={"FMC": "invalid_response"},
            partial_data={"prices": partial_df},
        )

    monkeypatch.setattr(source, "fetch_prices", fail_fmc)
    monkeypatch.setattr(source, "fetch_vix", lambda *a, **kw: pd.DataFrame({"Close": [18.5]}))

    service = DataAcquisitionService(
        {}, registry=SimpleNamespace(get=lambda n: source if n == "yfinance" else None)
    )
    yf_payload = service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())

    assert yf_payload["prices_outage"] is False
    assert _has_yfinance_price_outage(yf_payload) is False
    assert yf_payload["prices_failed_tickers"] == ["FMC"]
    assert set(yf_payload["prices"]) == set(healthy_core)


# ---------------------------------------------------------------------------
# 2. [BUG-MEDIUM] Quarantined candidate in prices_failed_tickers on solo refetch
# ---------------------------------------------------------------------------


def _isolated_fmc_payload(monkeypatch) -> dict:
    source = YFinanceSource()
    healthy_core = [t for t in YAHOO_RESEARCH_CORE_TICKERS if t != "FMC"]
    partial_df = _multiindex_prices(healthy_core)
    monkeypatch.setattr(
        source,
        "fetch_prices",
        lambda *a, **kw: (_ for _ in ()).throw(
            SourceFetchError(
                "Yahoo symbol history incomplete",
                reason_code="invalid_response",
                failed_operations={"FMC": "invalid_response"},
                partial_data={"prices": partial_df},
            )
        ),
    )
    monkeypatch.setattr(source, "fetch_vix", lambda *a, **kw: pd.DataFrame({"Close": [18.5]}))
    service = DataAcquisitionService(
        {}, registry=SimpleNamespace(get=lambda n: source if n == "yfinance" else None)
    )
    return service.fetch_yfinance_data("2026-01-01", SESSION.isoformat())


def test_known_failed_core_candidate_solo_empty_refetch_quarantines_cleanly(tmp_path, monkeypatch):
    """FMC in prices_failed_tickers (12 healthy peers) emitted as a candidate whose solo refetch
    returns empty DataFrame (invalid_response, failed_operations={}) must quarantine cleanly
    without aborting all 16 cohorts."""
    yf_payload = _isolated_fmc_payload(monkeypatch)
    assert yf_payload["prices_outage"] is False
    assert yf_payload["prices_failed_tickers"] == ["FMC"]

    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        self.data_acquisition.price_cache.update(yf_payload["prices"])

        def fake_refetch(tickers, start, end, *, strict=False):
            if list(tickers) == ["FMC"]:
                raise SourceFetchError(
                    "Yahoo research history unavailable",
                    reason_code="invalid_response",
                )
            return {tk: self.data_acquisition.price_cache[tk] for tk in tickers if tk in self.data_acquisition.price_cache}

        monkeypatch.setattr(self.data_acquisition, "fetch_missing_prices", fake_refetch)
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NCL": _history(0.033)},
        signal_tickers=("FMC", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert len(staged) == 16
        assert all(obs["signals"] == ("NCL",) for obs in staged.values())
        assert all(
            row["error"] is False
            and row["execution_valid"] is True
            and row["staging_valid"] is True
            and row["degraded"] is False
            for row in results.values()
        )
        issues = owner._metric_store.read_candidate_input_issues(owner._epoch_id, SESSION)
        assert [(i.ticker, i.dependency_kind, i.reason_code, i.severity) for i in issues] == [
            ("FMC", "volatility_history", "invalid_data", "isolated")
        ]
    finally:
        owner.close()


@pytest.mark.parametrize("reason_code", ["timeout", "transport_error"])
def test_known_failed_core_candidate_non_invalid_response_still_fails_closed(
    tmp_path, monkeypatch, reason_code
):
    """Non-invalid_response errors (timeout / transport_error) on solo refetch MUST still fail closed."""
    yf_payload = _isolated_fmc_payload(monkeypatch)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        self.data_acquisition.price_cache.update(yf_payload["prices"])

        def fake_refetch(tickers, start, end, *, strict=False):
            raise SourceFetchError(f"Yahoo {reason_code}", reason_code=reason_code)

        monkeypatch.setattr(self.data_acquisition, "fetch_missing_prices", fake_refetch)
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NCL": _history(0.033)},
        signal_tickers=("FMC", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert not staged
        assert all(row["error"] and not row["staging_valid"] for row in results.values())
    finally:
        owner.close()


def test_unproven_non_core_candidate_solo_empty_refetch_still_fails_closed(tmp_path, monkeypatch):
    """Unproven non-core ticker with empty solo refetch (failed_operations={}) MUST still fail closed."""
    yf_payload = _isolated_fmc_payload(monkeypatch)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        self.data_acquisition.price_cache.update(yf_payload["prices"])

        def fake_refetch(tickers, start, end, *, strict=False):
            if list(tickers) == ["ZZZ"]:
                raise SourceFetchError(
                    "Yahoo research history unavailable",
                    reason_code="invalid_response",
                )
            return {tk: self.data_acquisition.price_cache[tk] for tk in tickers if tk in self.data_acquisition.price_cache}

        monkeypatch.setattr(self.data_acquisition, "fetch_missing_prices", fake_refetch)
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    owner, results, _calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        {"NCL": _history(0.033)},
        signal_tickers=("ZZZ", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    try:
        assert not staged
        assert all(row["error"] and not row["staging_valid"] for row in results.values())
    finally:
        owner.close()


def test_known_failed_core_with_partial_rows_excluded_from_peer_candidates(tmp_path, monkeypatch):
    """A failed core ticker with partial rows in price_cache cannot vouch as a healthy peer."""
    yf_payload = {
        "prices": {"FMC": _history(0.025)},
        "prices_outage": False,
        "prices_failed_tickers": ["FMC"],
    }
    ipo_short = _history(0.031).tail(15)
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"] = dict(yf_payload)
        # Only FMC (a known failed core ticker) and the short-history IPO exist in price_cache.
        self.data_acquisition.price_cache.clear()
        self.data_acquisition.price_cache["FMC"] = _history(0.025)
        self.data_acquisition.price_cache["NEWIPO"] = ipo_short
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
        {"NEWIPO": ipo_short},
        signal_tickers=("NEWIPO",),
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
# 3. [BUG-MEDIUM] Filter "neutral" signals out of PortfolioCommittee.synthesize_horizon
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
def test_portfolio_committee_neutral_only_horizon_returns_no_candidates_zero_llm_calls(enabled):
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=enabled)
    neutral_signals = [
        {
            "ticker": "AAPL",
            "strategy": "earnings_call",
            "direction": "neutral",
            "score": 0.2,
            "llm_conviction": 0.2,
            "metadata": {"llm_analysis": {"conviction": 0.2, "thesis": "No clear edge"}},
        }
    ]
    with (
        patch.object(committee, "_get_client", return_value=object()),
        patch.object(committee, "_call_llm") as mock_llm,
    ):
        recs = committee.synthesize_horizon("30d", neutral_signals, regime={"overall_regime": "normal"})

    assert recs == []
    assert mock_llm.call_count == 0
    assert committee.last_decision_status["status"] == "no_candidates"
    assert committee.last_decision_status["degraded"] is False
    assert committee.last_decision_status["input_count"] == 1
    assert committee.last_decision_status["eligible_count"] == 0
    assert committee.last_decision_status["selected_count"] == 0


def test_portfolio_committee_mixed_neutral_and_long_excludes_neutral_from_prompt():
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    signals = [
        {
            "ticker": "AAPL",
            "strategy": "supply_chain",
            "direction": "neutral",
            "score": 0.1,
            "llm_conviction": 0.1,
            "metadata": {"llm_analysis": {"conviction": 0.1, "thesis": "Neutral noise"}},
        },
        {
            "ticker": "MSFT",
            "strategy": "earnings_call",
            "direction": "long",
            "score": 0.85,
            "llm_conviction": 0.85,
            "event_key": "ev-msft",
            "metadata": {"llm_analysis": {"conviction": 0.85, "thesis": "Strong cloud beat"}},
        },
    ]
    captured_prompts: list[str] = []

    def fake_call_llm(*, system: str, prompt: str, max_tokens: int = 1024) -> str:
        captured_prompts.append(prompt)
        return json.dumps(
            [
                {
                    "ticker": "MSFT",
                    "direction": "long",
                    "confidence": 0.85,
                    "rationale": "Strong cloud beat",
                    "contributing_strategies": ["earnings_call"],
                    "regime_alignment": "aligned",
                }
            ]
        )

    with (
        patch.object(committee, "_get_client", return_value=object()),
        patch.object(committee, "_call_llm", side_effect=fake_call_llm),
    ):
        recs = committee.synthesize_horizon("30d", signals, regime={"overall_regime": "benign"})

    assert len(captured_prompts) == 1
    assert "AAPL" not in captured_prompts[0]
    assert "Neutral noise" not in captured_prompts[0]
    assert "MSFT" in captured_prompts[0]
    assert len(recs) == 1
    assert recs[0].ticker == "MSFT"
    assert recs[0].direction == "long"
    assert committee.last_decision_status["status"] == "selected"
    assert committee.last_decision_status["degraded"] is False
    assert committee.last_decision_status["input_count"] == 2
    assert committee.last_decision_status["eligible_count"] == 1
    assert committee.last_decision_status["selected_count"] == 1


def test_portfolio_committee_neutral_deadline_exhausted_still_fails_closed():
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=True)
    signals = [
        {
            "ticker": "AAPL",
            "strategy": "earnings_call",
            "direction": "neutral",
            "metadata": {"analysis_failure_reason": "model_deadline_exhausted"},
        }
    ]
    recs = committee.synthesize_horizon("30d", signals, regime={"overall_regime": "normal"})
    assert recs == []
    assert committee.last_decision_status["status"] == "failed"
    assert committee.last_decision_status["degraded"] is True
    assert committee.last_decision_status["reason"] == "model_deadline_exhausted"


# ---------------------------------------------------------------------------
# 4. Adjacent [MINOR] guards
# ---------------------------------------------------------------------------


def test_portfolio_committee_extract_llm_conviction_handles_non_mapping_metadata():
    assert PortfolioCommittee._extract_llm_conviction({"metadata": "not-a-dict"}) is None
    assert PortfolioCommittee._extract_llm_conviction({"metadata": [1, 2, 3]}) is None


def test_fetch_finnhub_data_sorts_explicit_none_published_at_last(monkeypatch):
    class FakeFinnhub:
        def new_workflow_deadline(self, max_budget_s=None):
            return None

        def fetch_recent_earnings(self, date_from, date_to, deadline=None):
            return [
                {
                    "symbol": "AAPL",
                    "date": "2026-10-08",
                    "epsActual": 2.0,
                    "epsEstimate": 1.5,
                    "year": 2026,
                    "quarter": 3,
                }
            ]

        def fetch_earnings_news(self, symbol, edate, deadline=None):
            return [
                {
                    "source": "WireA",
                    "headline": "Missing timestamp",
                    "summary": "Should sort last",
                    "published_at": None,
                },
                {
                    "source": "WireB",
                    "headline": "Newest dated article",
                    "summary": "Should sort first",
                    "published_at": "2026-10-09T14:00:00+00:00",
                },
            ]

        def fetch_supply_chains(self, *a, **kw):
            return {}

        def fetch_company_news(self, *a, **kw):
            return []

    service = DataAcquisitionService(
        {"finnhub_acquisition": {"earnings_news_budget": 5, "earnings_article_budget": 1}},
        registry=SimpleNamespace(get=lambda n: FakeFinnhub() if n == "finnhub" else None),
    )
    payload = service.fetch_finnhub_data("2026-10-09")
    transcripts = payload["transcripts"]
    assert len(transcripts) == 1
    assert "Newest dated article" in transcripts[0]["transcript_text"]
    assert "Missing timestamp" not in transcripts[0]["transcript_text"]
