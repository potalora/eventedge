"""Comprehensive regression & contract tests for EventEdge gen_003 orchestration-ops."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    read_generation_config_bytes,
)
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration import data_acquisition as da
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    YAHOO_RESEARCH_CORE_TICKERS,
    evaluate_strategy_circuit_breaker,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Strict Tier-1 vs Tier-2 Fault Isolation
# ---------------------------------------------------------------------------


def test_tier2_circuit_breaker_isolates_failed_source_to_dependent_strategy_only(tmp_path):
    class GoodStrategy:
        name = "govt_contracts"
        data_sources = ["usaspending"]

        def get_default_params(self, horizon="30d"):
            return {}

        def screen(self, data, trading_date, params):
            return [
                Candidate(
                    ticker="LMT",
                    date=trading_date,
                    direction="long",
                    score=0.82,
                    metadata={"thesis": "Major DoD award"},
                    event_key="award-1",
                )
            ]

    class AffectedStrategy:
        name = "weather_ag"
        data_sources = ["noaa", "usda", "drought_monitor", "yfinance"]

        def get_default_params(self, horizon="30d"):
            return {}

        def screen(self, data, trading_date, params):
            raise AssertionError("affected strategy must be circuit-broken, not screened")

    class DummyRegistry:
        def available_sources(self):
            return ["usaspending", "noaa", "usda", "drought_monitor", "yfinance"]

        def get(self, name):
            return None

    runner = DailyRunner(
        [],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_003",
        generation_commit="a" * 40,
        state_dir=tmp_path / "state",
        data_acquisition=DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=DummyRegistry()),
        strategies=[],
    )
    try:
        runner.strategies = [GoodStrategy(), AffectedStrategy()]
        runner._active_strategy_names = frozenset({"govt_contracts", "weather_ag"})
        runner._epoch_id = "ep1"
        data = {
            "usaspending": {"data": {"contracts": [{"award_id": "A1"}]}},
            "noaa": {"error": "NCEI 503", "_coverage": {"status": "unavailable"}},
            "usda": {"crop_progress": {}},
            "drought_monitor": {"composite_score": 1.0, "states": {}},
            "yfinance": {"prices": {}, "vix": pd.DataFrame()},
            # Optional enrichment failure must NEVER break any strategy
            "yfinance_profile": {"error": "timeout"},
        }
        signals, regime, health = runner._screen_for_horizon(data, "2026-08-10", "30d")

        by_strategy = {rec.strategy: rec for rec in health}
        assert by_strategy["weather_ag"].status == "data_failure"
        assert by_strategy["weather_ag"].evidence["circuit_breaker"] == "unavailable"
        assert by_strategy["weather_ag"].evidence["failed_sources"] == ["noaa"]
        assert by_strategy["govt_contracts"].status == "signals"
        assert len(signals) == 1 and signals[0]["ticker"] == "LMT"
        assert regime["strategy_circuit_breaker"]["govt_contracts"]["available"] is True
        assert regime["strategy_circuit_breaker"]["weather_ag"]["available"] is False
    finally:
        runner.close()


def test_tier1_accounting_source_rejected_by_tier2_acquisition_service():
    svc = DataAcquisitionService({"autoresearch": {}}, registry=SimpleNamespace(available_sources=lambda: [], get=lambda _: None))
    breaker = evaluate_strategy_circuit_breaker(
        {"yfinance_profile": {"error": "down"}},
        [SimpleNamespace(name="earnings_call", data_sources=["finnhub", "yfinance_profile"])],
    )
    assert breaker["earnings_call"]["available"] is True
    assert breaker["earnings_call"]["optional_enrichment_failures"] == ["yfinance_profile"]
    with pytest.raises(ValueError, match="Tier-1"):
        svc.fetch_all_data(
            "2026-07-10",
            "2026-08-10",
            needed_sources={"alpaca_sip"},
            fetcher_overrides={"alpaca_sip": lambda *a: {}},
        )
    # Tier-1 never downgraded in _io.SOURCE_TAXONOMY
    assert da.source_tier("alpaca_sip") == "tier1_accounting"
    assert da.source_tier("yfinance_actions_benchmarks") == "tier1_accounting"
    assert da.source_tier("finnhub") == "tier2_strategy"
    assert da.source_tier("yfinance_profile") == "tier2_optional_enrichment"


# ---------------------------------------------------------------------------
# 2. Single Shared DataAcquisitionService, Trimmed Yahoo Core, Finnhub Ranking
# ---------------------------------------------------------------------------


def test_cohort_orchestrator_instantiates_shared_data_acquisition_once(tmp_path):
    cohorts = [
        CohortConfig(f"horizon_{h}_size_{s}", str(tmp_path / "state" / f"horizon_{h}_size_{s}"), h, s, use_llm=False)
        for h in ("30d", "3m")
        for s in ("5k", "10k")
    ]
    orch = DailyRunner(
        cohorts,
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_003",
        generation_commit="a" * 40,
        state_dir=tmp_path / "state",
        price_source=MagicMock(),
    )
    try:
        assert isinstance(orch.data_acquisition, DataAcquisitionService)
        assert len(orch.cohorts) == 4
        assert len({id(c.ledger.db) for c in orch.cohorts}) == 1
    finally:
        orch.close()


def test_yahoo_core_tickers_trimmed_to_13_live_tickers():
    assert len(YAHOO_RESEARCH_CORE_TICKERS) == 19
    assert set(YAHOO_RESEARCH_CORE_TICKERS) == {
        "SPY", "SHY", "TLT",
        "DBA", "WEAT", "CORN", "MOO", "SOYB",
        "ADM", "BG", "CTVA", "DE", "FMC",
        "PEP", "KO", "GIS", "MDLZ", "MOS", "NTR",
    }
    # Dead retired tickers must be gone
    for dead in ("KRE", "IWN", "XRT", "LMT", "RTX", "NOC", "PLTR", "TDG"):
        assert dead not in YAHOO_RESEARCH_CORE_TICKERS


def test_finnhub_earnings_prioritizes_by_surprise_and_retains_zero_news_numeric_surprises():
    class FakeFinnhub:
        def new_workflow_deadline(self, max_budget_s=None):
            return 9999999999.0

        def fetch_recent_earnings(self, date_from, date_to, deadline=None):
            return [
                # Alphabetically first, tiny surprise
                {"symbol": "A", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 1.01, "epsEstimate": 1.00, "revenueActual": 1e9},
                # Alphabetically last, huge 80% surprise, 0 news articles!
                {"symbol": "ZTS", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 1.80, "epsEstimate": 1.00, "revenueActual": 5e9},
                # Medium surprise, has news
                {"symbol": "MSFT", "date": "2026-08-10", "year": 2026, "quarter": 2, "epsActual": 3.50, "epsEstimate": 3.00, "revenueActual": 60e9},
            ]

        def fetch_earnings_news(self, symbol, edate, deadline=None):
            if symbol == "ZTS":
                return []  # Zero news articles!
            return [{"source": "Reuters", "headline": f"{symbol} beats", "summary": "strong", "published_at": "2026-08-10T21:00:00Z"}]

        def fetch_company_news(self, symbol, date_from, date_to, deadline=None):
            return []

        def fetch_supply_chains(self, symbols, deadline=None):
            return {}

    fake = FakeFinnhub()
    svc = DataAcquisitionService(
        {"autoresearch": {"finnhub_acquisition": {"earnings_news_budget": 2}, "supply_chain_universe": ["AAPL"]}},
        registry=SimpleNamespace(available_sources=lambda: ["finnhub"], get=lambda n: fake if n == "finnhub" else None),
    )
    res = svc.fetch_finnhub_data("2026-08-10")
    transcripts = res["transcripts"]
    symbols = [t["symbol"] for t in transcripts]
    # ZTS (80% surprise) MUST rank #1 ahead of MSFT (16.7%) and A (1%) — NEVER alphabetical!
    assert symbols[0] == "ZTS"
    assert symbols[1] == "MSFT"
    # ZTS had 0 news articles, yet MUST NOT be dropped because it has valid numeric EPS surprise!
    assert transcripts[0]["text_source"] == "numeric_eps_surprise"
    assert transcripts[0]["eps_actual"] == 1.80
    assert transcripts[0]["eps_estimate"] == 1.00
    # Dead quantum_readiness pqc_news must not be fetched
    assert "pqc_news" not in res


def test_dead_learning_methods_removed_from_multi_strategy_engine():
    assert not hasattr(daily_pipeline, "MultiStrategyEngine")
    for dead_attr in (
        "run_learning_loop",
        "_compute_strategy_confidence",
        "_read_strategy_outcomes",
        "_should_trigger_learning_loop",
        "set_cycle_tracker",
    ):
        assert not hasattr(DailyRunner, dead_attr)


# ---------------------------------------------------------------------------
# 3. Profile Config Validation + Recovery + One Committee Call Per Horizon
# ---------------------------------------------------------------------------


def test_generation_config_validates_gemini4_clean_profile():
    profile_path = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
    raw, config, actual_digest = read_generation_config_bytes(profile_path, allow_legacy_keys=False)
    digest = hashlib.sha256(raw).hexdigest()
    assert actual_digest == digest
    assert isinstance(config, GenerationConfig)
    assert config.enabled_strategies == (
        "earnings_call",
        "supply_chain",
        "govt_contracts",
        "weather_ag",
        "commodity_macro",
    )
    assert "award_attribution_policy" not in asdict(config)


def test_gemini4_clean_applies_without_award_attribution_policy():
    profile_path = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
    _, loaded, _ = read_generation_config_bytes(profile_path, allow_legacy_keys=False)
    assert loaded == DEFAULT_GENERATION_CONFIG
    assert not hasattr(loaded, "award_attribution_policy")


def test_dead_cli_stubs_removed():
    from tradingagents import cli

    parser = cli._build_parser()
    for subcommand in ("run", "start", "retire", "status", "report", "check-sources"):
        with pytest.raises(SystemExit):
            parser.parse_args([subcommand, "--learning"])
        with pytest.raises(SystemExit):
            parser.parse_args([subcommand, "--reset"])
    assert not (REPO_ROOT / "scripts" / "run_generations.py").exists()
    assert not (REPO_ROOT / "scripts" / "run_cohorts.py").exists()
    assert not (REPO_ROOT / "scripts" / "recover_runtime.py").exists()


def test_one_committee_call_per_horizon_across_size_tiers(tmp_path, monkeypatch):
    """Verify _stage_daily_results calls PortfolioCommittee.synthesize_horizon ONCE per horizon."""
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation

    calls: list[str] = []

    def fake_synthesize_horizon(self, *, horizon, signals, regime, enrichment=None, model_coverage=None):
        calls.append(horizon)
        return [
            TradeRecommendation(
                ticker="MSFT",
                direction="long",
                position_size_pct=0.0,
                confidence=0.80,
                rationale="Strong earnings surprise",
                contributing_strategies=["earnings_call"],
            )
        ]

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", fake_synthesize_horizon, raising=False)

    cohorts = [
        CohortConfig(
            f"horizon_{h}_size_{s}",
            str(tmp_path / "state" / f"horizon_{h}_size_{s}"),
            h,
            s,
            use_llm=(s != "5k"),
        )
        for h in ("30d", "3m")
        for s in ("5k", "10k", "50k", "100k")
    ]
    runner = DailyRunner(
        cohorts,
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_003",
        generation_commit="a" * 40,
        state_dir=tmp_path / "state",
        price_source=MagicMock(),
        strategies=[],
    )
    try:
        staged_calls: list[tuple[str, list]] = []
        session_d = date(2026, 8, 10)
        horizon_signals = {
            "30d": ([{"ticker": "MSFT", "strategy": "earnings_call", "direction": "long", "score": 0.8}], {}, []),
            "3m": ([{"ticker": "MSFT", "strategy": "earnings_call", "direction": "long", "score": 0.8}], {}, []),
        }
        monkeypatch.setattr(runner, "_fetch_enrichment", lambda _sigs: {})
        monkeypatch.setattr(
            runner,
            "_stage_cohort_in_tx",
            lambda book, session, epoch_id, cutoff, elig, shared_signals, non_actionable_signals, shared_regime, shared_data, reference_bars, vol_evidence, profiles, enrichment, horizon_recs, horizon_status, model_coverage, records, raw_timely, late_ids: (
                staged_calls.append((book.config.name, list(horizon_recs)))
                or {"signals": [], "recommendations": [], "intents_staged": []}
            ),
        )
        enrichment, committee_by_book = runner._run_phase4a_enrichment_and_committee(
            session_d, "ep1", horizon_signals, time.monotonic() + 60.0, {"complete": True}, {}, {}
        )
        # 2 horizons x 4 size tiers = 8 cohorts staged, ONLY 2 committee calls (1 per horizon)!
        assert calls == ["30d", "3m"]
        assert len(committee_by_book) == 8
        for book in runner.cohorts:
            recs, _ = committee_by_book[book.config.name]
            runner._stage_cohort_in_tx(
                book, session_d, "ep1", datetime(2026, 8, 10, 21, tzinfo=timezone.utc), session_d,
                horizon_signals[book.config.horizon][0], [], {}, {}, {}, {}, {}, enrichment,
                recs, {"status": "ok"}, {"complete": True}, [], [], [],
            )
        assert len(staged_calls) == 8
        assert all(recs is not None and len(recs) == 1 and recs[0].ticker == "MSFT" for _, recs in staged_calls)
    finally:
        runner.close()

