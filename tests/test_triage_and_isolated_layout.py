"""Behavioral tests for S1 triage fixes (T2-T5) and opt-in isolated cohort layout."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import inspect
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import REPO_ROOT, assert_worktree_import, deny_live_sockets

from tradingagents.strategies.config import (
    ACTIVE_STRATEGIES,
    CohortConfig,
    ConfigValidationError,
    GenerationConfig,
    RiskGateSettings,
    SIZE_PROFILES,
    USASpendingConfig,
    build_cohorts_for_config,
    build_default_cohorts,
    build_isolated_cohorts,
    read_generation_config_bytes,
)
from tradingagents.strategies.execution import MarketBar
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.modules.weather_ag import (
    AG_TICKERS_FULL,
    AG_TICKERS_WINTER,
    WeatherAgStrategy,
)
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunState,
    DailyRunner,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    STRATEGY_REQUIRED_SOURCES,
    YAHOO_RESEARCH_CORE_TICKERS,
    evaluate_strategy_circuit_breaker,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    read_generation_session_status,
    session_already_complete,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.orchestration.trading_calendar import session_close
from tradingagents.strategies.state.generation_db import (
    COHORT_TABLES,
    GENERATION_DB_FILENAME,
    SHARED_TABLES,
    V3_TABLES,
    V3_VIEWS,
    GenerationDB,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)

README_PATH = REPO_ROOT / "README.md"
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
SESSION = date(2026, 8, 12)  # Wednesday XNYS session


@pytest.fixture(autouse=True)
def _no_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _raw_bar(ticker: str, session: date = SESSION, price: str = "100.00") -> MarketBar:
    px = Decimal(price)
    return MarketBar(
        ticker=ticker,
        session=session,
        open=px,
        high=px,
        low=px,
        close=px,
        source="alpaca_sip",
        fetched_at=session_close(session),
        adjusted=False,
    )


def _signal_dict(
    *,
    ticker: str,
    strategy: str,
    direction: str,
    score: float,
    raw_signal_score: float | None = None,
    llm_conviction: float | None = None,
    raw_direction: str | None = None,
    extra_meta: dict | None = None,
    event_id: str = "ev1",
) -> dict:
    obs_iso = "2026-08-12T15:00:00+00:00"
    meta: dict = {
        "observed_at": obs_iso,
        "event_at": obs_iso,
        "event_key": f"{strategy}:{ticker}:{event_id}",
    }
    if strategy == "earnings_call":
        meta.update({"year": 2026, "quarter": 2, "report_date": "2026-08-12"})
    elif strategy == "supply_chain":
        meta.update(
            {
                "source": "reuters",
                "published_at": obs_iso,
                "headline": f"{ticker} event {event_id}",
            }
        )
    elif strategy == "commodity_macro":
        meta.update(
            {
                "report_id": f"cot-{ticker}-{event_id}",
                "window_end": "2026-08-11",
                "commodity": (
                    "gold"
                    if ticker == "GLD"
                    else ("copper" if ticker == "COPX" else ("nat_gas" if ticker == "UNG" else "crude_oil"))
                ),
            }
        )
    elif strategy == "govt_contracts":
        meta.update(
            {
                "source": "usaspending",
                "award_key": f"AWD-{ticker}-{event_id}",
                "base_obligation_date": "2026-08-12",
            }
        )
    if raw_direction is not None:
        meta["raw_direction"] = raw_direction
    if extra_meta:
        meta.update(extra_meta)
    return {
        "ticker": ticker,
        "strategy": strategy,
        "direction": direction,
        "score": score,
        "raw_signal_score": score if raw_signal_score is None else raw_signal_score,
        "llm_conviction": llm_conviction,
        "metadata": meta,
        "event_key": f"{strategy}:{ticker}:{event_id}",
        "source_event_keys": (f"{strategy}:{ticker}:{event_id}",),
        "strategy_tags": (strategy,),
        "risk_tags": (),
        "journal_only": False,
    }


def _seed_runner_for_staging(
    tmp_path: Path,
    cohorts: list[CohortConfig],
    config: GenerationConfig,
    horizon_signals: dict[str, tuple[list[dict], dict, list]],
    tickers: list[str],
) -> tuple[DailyRunner, DailyRunState]:
    state_dir = tmp_path / "state"
    runner = DailyRunner(
        cohorts,
        config,
        generation_id="gen_test",
        generation_commit="a" * 40,
        state_dir=state_dir,
        price_source=MagicMock(),
        analyzer=MagicMock() if any(c.use_llm for c in cohorts) else None,
        strategies=[],
    )
    epoch_id = "epoch_test"
    runner._epoch_id = epoch_id
    try:
        with runner.generation_db.transaction() as conn:
            conn.execute(
                """INSERT INTO metric_epochs(
                       epoch_id, generation_id, schema_version, status,
                       start_session, end_session, payload_json
                   ) VALUES (?, ?, 1, 'open', ?, NULL, '{}')""",
                (epoch_id, "gen_test", SESSION.isoformat()),
            )
        bars = {t: _raw_bar(t) for t in tickers}
        cutoff = session_close(SESSION)
        for book in runner.cohorts:
            book.marked_account = book.ledger.mark(SESSION, {}, epoch_id, cutoff)
            book.ledger.record_session_complete(SESSION, cutoff)
    except Exception:
        runner.close()
        raise
    state = DailyRunState(
        owner=runner,
        trading_date=SESSION.isoformat(),
        session=SESSION,
        processed_at=cutoff,
        epoch_id=epoch_id,
        results={},
        valid=list(runner.cohorts),
        shared_data={},
        horizon_signals=horizon_signals,
        governed_reference_bars=bars,
        candidate_reference_bars={},
        shared_volatility_evidence={t: 0.20 for t in tickers},
        model_deadline=time.monotonic() + 60.0,
        model_coverage={"complete": True},
        cohort_scopes={b.config.name: () for b in runner.cohorts},
    )
    return runner, state


def _risk_context(
    profile_name: str,
    *,
    force_long_only: bool = False,
    portfolio_value: float = 100_000.0,
) -> PortfolioRiskContext:
    profile = SIZE_PROFILES[profile_name]
    cfg = PortfolioPolicyConfig.from_size_profile(
        profile,
        GenerationConfig().portfolio_policy,
        force_long_only=force_long_only,
    )
    return PortfolioRiskContext(
        portfolio_value=portfolio_value,
        cash=portfolio_value,
        positions=(),
        pending_positions=(),
        sectors={},
        annualized_volatility={},
        earnings_dates={},
        short_interest={},
        borrow_available={"AAPL": True, "GLD": True, "SLV": True},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        require_borrow=False,
    )


# ---------------------------------------------------------------------------
# T2: long_only enforcement
# ---------------------------------------------------------------------------


class TestT2LongOnlyEnforcement:
    def test_for_size_profile_honors_parent_long_only_flag(self) -> None:
        long_only_cfg = GenerationConfig(risk_gate=RiskGateSettings(long_only=True))
        for size in ("5k", "10k", "50k", "100k"):
            assert long_only_cfg.for_size_profile(SIZE_PROFILES[size]).risk_gate.long_only is True

        short_ok_cfg = GenerationConfig(risk_gate=RiskGateSettings(long_only=False))
        assert short_ok_cfg.for_size_profile(SIZE_PROFILES["5k"]).risk_gate.long_only is True
        assert short_ok_cfg.for_size_profile(SIZE_PROFILES["10k"]).risk_gate.long_only is True
        assert short_ok_cfg.for_size_profile(SIZE_PROFILES["50k"]).risk_gate.long_only is False
        assert short_ok_cfg.for_size_profile(SIZE_PROFILES["100k"]).risk_gate.long_only is False

        _, profile_cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE)
        assert profile_cfg.risk_gate.long_only is True
        assert profile_cfg.for_size_profile(SIZE_PROFILES["100k"]).risk_gate.long_only is True

    def test_policy_from_size_profile_threads_force_long_only_without_breaking_direct_callers(
        self,
    ) -> None:
        default_ctx = _risk_context("100k")
        assert default_ctx.config.short_eligible is True

        forced_ctx = _risk_context("100k", force_long_only=True)
        assert forced_ctx.config.short_eligible is False

        short_rec = TradeRecommendation(
            ticker="AAPL",
            direction="short",
            position_size_pct=0.04,
            confidence=0.80,
            contributing_strategies=["earnings_call"],
            event_key="ev-short",
            strategy_tags=("earnings_call",),
        )
        accepted, decisions = PortfolioPolicy().evaluate([short_rec], forced_ctx)
        assert accepted == []
        assert decisions[0].decision == "rejected"
        assert decisions[0].reason == "short_ineligible"

    def test_session_executor_threads_risk_gate_long_only(self, tmp_path: Path) -> None:
        profile = SIZE_PROFILES["100k"]
        ledger = PortfolioLedger(tmp_path / "ledger.db", "c100", Decimal("100000"))
        try:
            typed_lo = GenerationConfig(risk_gate=RiskGateSettings(long_only=True)).for_size_profile(profile)
            ex_lo = SessionExecutor(ledger, typed_lo, size_profile=profile)
            assert ex_lo.portfolio_policy_config is not None
            assert ex_lo.portfolio_policy_config.short_eligible is False

            typed_short = GenerationConfig(risk_gate=RiskGateSettings(long_only=False)).for_size_profile(profile)
            ex_short = SessionExecutor(ledger, typed_short, size_profile=profile)
            assert ex_short.portfolio_policy_config is not None
            assert ex_short.portfolio_policy_config.short_eligible is True

            mapping_lo = {
                "autoresearch": {
                    "portfolio_policy": GenerationConfig().portfolio_policy.to_dict(),
                    "risk_gate": {"long_only": True},
                }
            }
            ex_map = SessionExecutor(ledger, mapping_lo, size_profile=profile)
            assert ex_map.portfolio_policy_config is not None
            assert ex_map.portfolio_policy_config.short_eligible is False

            # Omitted risk_gate in dict config must match typed RiskGateSettings(long_only=True)
            for size_key in ("50k", "100k"):
                sp = SIZE_PROFILES[size_key]
                ex_omitted = SessionExecutor(
                    ledger,
                    {"autoresearch": {"portfolio_policy": GenerationConfig().portfolio_policy.to_dict()}},
                    size_profile=sp,
                )
                assert ex_omitted.portfolio_policy_config is not None
                assert ex_omitted.portfolio_policy_config.short_eligible is False

            ex_dict_short = SessionExecutor(
                ledger,
                {
                    "autoresearch": {
                        "portfolio_policy": GenerationConfig().portfolio_policy.to_dict(),
                        "risk_gate": {"long_only": False},
                    }
                },
                size_profile=SIZE_PROFILES["50k"],
            )
            assert ex_dict_short.portfolio_policy_config is not None
            assert ex_dict_short.portfolio_policy_config.short_eligible is True
        finally:
            ledger.close()

    @pytest.mark.parametrize("long_only,expected_intents", [(True, 0), (False, 1)])
    def test_stage_cohort_gates_shorts_on_cohort_risk_gate_long_only(
        self, tmp_path: Path, long_only: bool, expected_intents: int
    ) -> None:
        cfg = GenerationConfig(risk_gate=RiskGateSettings(long_only=long_only))
        cohort = CohortConfig(
            name="horizon_3m_size_100k",
            state_dir=str(tmp_path / "state" / "horizon_3m_size_100k"),
            horizon="3m",
            size_profile="100k",
            use_llm=True,
            committee_mode="formula",
        )
        sig = _signal_dict(
            ticker="AAPL",
            strategy="earnings_call",
            direction="short",
            score=0.85,
            llm_conviction=0.85,
            raw_direction="short",
        )
        runner, state = _seed_runner_for_staging(
            tmp_path,
            [cohort],
            cfg,
            {"3m": ([sig], {"overall_regime": "normal"}, [])},
            ["AAPL"],
        )
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = runner._stage_daily_results(state)
            res = results["horizon_3m_size_100k"]
            assert res["error"] is False
            assert len(res["intents_staged"]) == expected_intents
            if expected_intents:
                assert res["recommendations"][0]["direction"] == "short"
        finally:
            runner.close()


# ---------------------------------------------------------------------------
# T3: data_sources parity with STRATEGY_REQUIRED_SOURCES
# ---------------------------------------------------------------------------


class TestT3DataSourcesParity:
    def test_strategy_data_sources_match_required_sources(self) -> None:
        strategies = [
            CommodityMacroStrategy(),
            EarningsCallStrategy(),
            GovtContractsStrategy(),
            SupplyChainStrategy(),
            WeatherAgStrategy(),
        ]
        assert {strat.name for strat in strategies} == set(STRATEGY_REQUIRED_SOURCES)
        for strat in strategies:
            assert len(strat.data_sources) == len(set(strat.data_sources)), strat.name
            assert set(strat.data_sources) == set(STRATEGY_REQUIRED_SOURCES[strat.name]), strat.name

    def test_yfinance_and_finnhub_outages_do_not_falsely_trip_healthy_strategies(self) -> None:
        strategies = [
            CommodityMacroStrategy(),
            EarningsCallStrategy(),
            GovtContractsStrategy(),
            SupplyChainStrategy(),
            WeatherAgStrategy(),
        ]
        yf_outage = {
            "yfinance": {"error": "timeout"},
            "cftc": {"ok": True},
            "fred": {"ok": True},
            "finnhub": {"ok": True},
            "usaspending": {"ok": True},
            "noaa": {"ok": True},
            "usda": {"ok": True},
            "drought_monitor": {"ok": True},
        }
        decisions = evaluate_strategy_circuit_breaker(yf_outage, strategies)
        assert decisions["weather_ag"]["available"] is False
        assert decisions["commodity_macro"]["available"] is True
        assert decisions["earnings_call"]["available"] is True
        assert decisions["govt_contracts"]["available"] is True
        assert decisions["supply_chain"]["available"] is True

        fh_outage = {**yf_outage, "yfinance": {"ok": True}, "finnhub": {"error": "http 429"}}
        fh_decisions = evaluate_strategy_circuit_breaker(fh_outage, strategies)
        assert fh_decisions["earnings_call"]["available"] is False
        assert fh_decisions["supply_chain"]["available"] is False
        assert fh_decisions["commodity_macro"]["available"] is True
        assert fh_decisions["govt_contracts"]["available"] is True
        assert fh_decisions["weather_ag"]["available"] is True

        usa_outage = {**yf_outage, "yfinance": {"ok": True}, "usaspending": {"error": "http 503"}}
        usa_decisions = evaluate_strategy_circuit_breaker(usa_outage, strategies)
        assert usa_decisions["govt_contracts"]["available"] is False
        assert usa_decisions["commodity_macro"]["available"] is True
        assert usa_decisions["earnings_call"]["available"] is True
        assert usa_decisions["supply_chain"]["available"] is True
        assert usa_decisions["weather_ag"]["available"] is True


# ---------------------------------------------------------------------------
# T4: YAHOO_RESEARCH_CORE_TICKERS single source of truth
# ---------------------------------------------------------------------------


class TestT4YahooResearchCoreTickers:
    def test_derived_from_regime_and_ag_tickers_full(self) -> None:
        expected = ("SPY", "SHY", "TLT") + tuple(AG_TICKERS_FULL.values())
        assert YAHOO_RESEARCH_CORE_TICKERS == expected
        assert len(YAHOO_RESEARCH_CORE_TICKERS) == 19
        assert len(set(YAHOO_RESEARCH_CORE_TICKERS)) == 19
        for added in ("PEP", "KO", "GIS", "MDLZ", "MOS", "NTR"):
            assert added in YAHOO_RESEARCH_CORE_TICKERS
        for winter_key in AG_TICKERS_WINTER:
            assert AG_TICKERS_FULL[winter_key] in YAHOO_RESEARCH_CORE_TICKERS

        readme = README_PATH.read_text(encoding="utf-8")
        assert f"{len(YAHOO_RESEARCH_CORE_TICKERS)} core live tickers" in readme
        assert f"all {len(AG_TICKERS_FULL)} `weather_ag` tickers" in readme

    def test_fetch_yfinance_fails_closed_at_failed_operations_truncation_cap(self) -> None:
        import pandas as pd
        from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
        from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource

        idx = pd.date_range("2026-07-01", periods=5, freq="B")
        cols = pd.MultiIndex.from_product([["Close"], list(YAHOO_RESEARCH_CORE_TICKERS)])
        partial_df = pd.DataFrame(100.0, index=idx, columns=cols)

        class StubYFinance(YFinanceSource):
            def __init__(self, n_failed: int) -> None:
                super().__init__()
                self._n_failed = n_failed

            def fetch_prices(self, tickers, start_date, end_date):
                failed = {tk: "invalid_response" for tk in tickers[: self._n_failed]}
                raise SourceFetchError(
                    "Yahoo symbol history incomplete",
                    reason_code="invalid_response",
                    failed_operations=failed,
                    partial_data={"prices": partial_df},
                )

            def fetch_vix(self, start_date, end_date):
                return pd.DataFrame({"Close": [18.0]})

        # 1/19 failed is untruncated -> isolated ticker failure, not a full outage
        svc_one = DataAcquisitionService(
            {}, registry=SimpleNamespace(get=lambda n: StubYFinance(1) if n == "yfinance" else None)
        )
        res_one = svc_one.fetch_yfinance_data("2026-07-01", SESSION.isoformat())
        assert res_one["prices_outage"] is False
        assert res_one["prices_failed_tickers"] == [YAHOO_RESEARCH_CORE_TICKERS[0]]

        # 16/19 hits SourceFetchError's 16-entry islice cap -> must fail closed as outage
        svc_cap = DataAcquisitionService(
            {}, registry=SimpleNamespace(get=lambda n: StubYFinance(16) if n == "yfinance" else None)
        )
        res_cap = svc_cap.fetch_yfinance_data("2026-07-01", SESSION.isoformat())
        assert res_cap["prices_outage"] is True


# ---------------------------------------------------------------------------
# T5: PortfolioSizeProfile commodity rules + README schema count
# ---------------------------------------------------------------------------


class TestT5CommodityRulesAndReadmeSchemaCount:
    def test_policy_reuses_strategy_exposure_path_for_commodity_cap(self) -> None:
        # A commodity_eligible=False profile rejects commodity_macro completely via max_commodity_allocation_pct=0.0
        ineligible_profile = replace(SIZE_PROFILES["5k"], commodity_eligible=False)
        ineligible_cfg = PortfolioPolicyConfig.from_size_profile(
            ineligible_profile,
            GenerationConfig().portfolio_policy,
        )
        assert ineligible_cfg.max_commodity_allocation_pct == 0.0
        ctx_ineligible = replace(_risk_context("5k", portfolio_value=5_000.0), config=ineligible_cfg)
        gld_rec = TradeRecommendation(
            ticker="GLD",
            direction="long",
            position_size_pct=0.10,
            confidence=0.80,
            contributing_strategies=["commodity_macro"],
            event_key="cm-gld",
            strategy_tags=("commodity_macro",),
        )
        accepted_inelig, dec_inelig = PortfolioPolicy().evaluate([gld_rec], ctx_ineligible)
        assert accepted_inelig == []
        assert dec_inelig[0].reason == "strategy:commodity_macro"

        # $5k caps cumulative commodity_macro exposure at 15% (vs 50% general strategy cap)
        ctx_5k = _risk_context("5k", portfolio_value=5_000.0)
        assert ctx_5k.config.max_commodity_allocation_pct == 0.15
        slv_08 = TradeRecommendation(
            ticker="SLV",
            direction="long",
            position_size_pct=0.08,
            confidence=0.80,
            contributing_strategies=["commodity_macro"],
            event_key="cm-slv",
            strategy_tags=("commodity_macro",),
        )
        ec_15 = TradeRecommendation(
            ticker="AAPL",
            direction="long",
            position_size_pct=0.15,
            confidence=0.90,
            contributing_strategies=["earnings_call"],
            event_key="ec-aapl",
            strategy_tags=("earnings_call",),
        )
        accepted_5k, dec_5k = PortfolioPolicy().evaluate([gld_rec, slv_08, ec_15], ctx_5k)
        assert [r.ticker for r in accepted_5k] == ["GLD", "SLV", "AAPL"]
        assert accepted_5k[0].position_size_pct == pytest.approx(0.10)
        assert accepted_5k[1].position_size_pct == pytest.approx(0.05)
        assert dec_5k[1].decision == "trimmed"
        assert dec_5k[1].reason == "strategy:commodity_macro"
        assert accepted_5k[2].position_size_pct == pytest.approx(0.15)
        assert dec_5k[2].decision == "accepted"

        # $10k caps cumulative commodity_macro exposure at 10% (vs 40% general strategy cap)
        ctx_10k = _risk_context("10k", portfolio_value=10_000.0)
        gld_06 = replace(gld_rec, position_size_pct=0.06)
        accepted_10k, dec_10k = PortfolioPolicy().evaluate([gld_06, slv_08, ec_15], ctx_10k)
        assert [r.ticker for r in accepted_10k] == ["GLD", "SLV", "AAPL"]
        assert accepted_10k[0].position_size_pct == pytest.approx(0.06)
        assert accepted_10k[1].position_size_pct == pytest.approx(0.04)
        assert dec_10k[1].decision == "trimmed"
        assert dec_10k[1].reason == "strategy:commodity_macro"
        assert accepted_10k[2].position_size_pct == pytest.approx(0.15)
        assert dec_10k[2].decision == "accepted"

    def test_stage_cohort_enforces_commodity_eligible_and_instrument_allowlist(
        self, tmp_path: Path
    ) -> None:
        cohorts = [
            CohortConfig(
                name="horizon_3m_size_5k",
                state_dir=str(tmp_path / "state" / "5k"),
                horizon="3m",
                size_profile="5k",
                use_llm=True,
                committee_mode="formula",
            ),
            CohortConfig(
                name="horizon_3m_size_10k",
                state_dir=str(tmp_path / "state" / "10k"),
                horizon="3m",
                size_profile="10k",
                use_llm=True,
                committee_mode="formula",
            ),
            CohortConfig(
                name="horizon_3m_size_50k",
                state_dir=str(tmp_path / "state" / "50k"),
                horizon="3m",
                size_profile="50k",
                use_llm=True,
                committee_mode="formula",
            ),
        ]
        signals = [
            _signal_dict(
                ticker="GLD",
                strategy="commodity_macro",
                direction="long",
                score=0.80,
                llm_conviction=0.80,
                event_id="gld",
            ),
            _signal_dict(
                ticker="USO",
                strategy="commodity_macro",
                direction="long",
                score=0.80,
                llm_conviction=0.80,
                event_id="uso-cm",
            ),
            # Co-occurring non-commodity signal on USO remains eligible on $5k/$10k
            _signal_dict(
                ticker="USO",
                strategy="supply_chain",
                direction="long",
                score=0.80,
                llm_conviction=0.80,
                event_id="uso-sc",
            ),
            _signal_dict(
                ticker="UNG",
                strategy="commodity_macro",
                direction="long",
                score=0.85,
                llm_conviction=0.85,
                event_id="ung-cm",
            ),
        ]
        runner, state = _seed_runner_for_staging(
            tmp_path,
            cohorts,
            GenerationConfig(),
            {"3m": (signals, {"overall_regime": "normal"}, [])},
            ["GLD", "USO", "UNG"],
        )
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = runner._stage_daily_results(state)

            for sz in ("5k", "10k"):
                recs = {r["ticker"]: r for r in results[f"horizon_3m_size_{sz}"]["recommendations"]}
                assert "GLD" in recs
                assert recs["GLD"]["contributing_strategies"] == ["commodity_macro"]
                assert "UNG" not in recs
                assert recs["USO"]["contributing_strategies"] == ["supply_chain"]
                # Confidence strictly re-evaluated from supply_chain=0.80 * 0.85 (normal), not inflated 1.0
                assert recs["USO"]["confidence"] == pytest.approx(0.68)

            recs_50k = {r["ticker"]: r for r in results["horizon_3m_size_50k"]["recommendations"]}
            assert set(recs_50k) == {"USO", "UNG"}
            assert recs_50k["USO"]["contributing_strategies"] == [
                "commodity_macro",
                "supply_chain",
            ]
            assert recs_50k["UNG"]["contributing_strategies"] == ["commodity_macro"]
            total_cm_weight = sum(
                r["position_size_pct"]
                for r in recs_50k.values()
                if "commodity_macro" in r["contributing_strategies"]
            )
            # USO (7.5%) + UNG (trimmed to 2.5%) exhaust the 10% commodity cap, rejecting GLD.
            assert total_cm_weight == pytest.approx(
                SIZE_PROFILES["50k"].max_commodity_allocation_pct
            )
            assert "GLD" not in recs_50k
        finally:
            runner.close()

    def test_t5_cooccurring_weak_signal_dropped_when_commodity_macro_stripped(
        self, tmp_path: Path
    ) -> None:
        cohorts = [
            CohortConfig(
                name=f"horizon_3m_size_{sz}",
                state_dir=str(tmp_path / "state" / sz),
                horizon="3m",
                size_profile=sz,
                use_llm=True,
                committee_mode="formula",
            )
            for sz in ("5k", "10k", "50k")
        ]
        # USO: ineligible commodity_macro=0.80 on 5k/10k + weak earnings_call=0.40 (< 0.65 long gate)
        signals = [
            _signal_dict(
                ticker="USO",
                strategy="commodity_macro",
                direction="long",
                score=0.80,
                llm_conviction=0.80,
                event_id="uso-cm",
            ),
            _signal_dict(
                ticker="USO",
                strategy="earnings_call",
                direction="long",
                score=0.40,
                llm_conviction=0.40,
                event_id="uso-ec",
            ),
        ]
        runner, state = _seed_runner_for_staging(
            tmp_path,
            cohorts,
            GenerationConfig(),
            {"3m": (signals, {"overall_regime": "normal"}, [])},
            ["USO"],
        )
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = runner._stage_daily_results(state)
            for sz in ("5k", "10k"):
                res = results[f"horizon_3m_size_{sz}"]
                assert res["recommendations"] == []
                assert res["intents_staged"] == []
            res_50k = results["horizon_3m_size_50k"]
            assert [r["ticker"] for r in res_50k["recommendations"]] == ["USO"]
            assert len(res_50k["intents_staged"]) == 1
        finally:
            runner.close()

    def test_readme_table_and_view_counts_match_live_v3_schema(self, tmp_path: Path) -> None:
        db = GenerationDB.for_state_dir(tmp_path / "schema_check")
        try:
            with db.connect(readonly=True) as conn:
                tables = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                views = {
                    row["name"]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'view'"
                    ).fetchall()
                }
        finally:
            db.close()

        assert tables == V3_TABLES
        assert views == V3_VIEWS
        assert len(SHARED_TABLES) == 11
        assert len(COHORT_TABLES) == 17
        assert len(tables) == len(SHARED_TABLES) + len(COHORT_TABLES) == 28
        assert views == {"accounting_state"}

        readme = README_PATH.read_text(encoding="utf-8")
        expected_phrase = (
            f"{len(tables)} tables ({len(SHARED_TABLES)} shared + {len(COHORT_TABLES)} cohort) "
            f"+ {len(views)} `accounting_state` VIEW"
        )
        assert expected_phrase in readme
        assert "36 total tables" not in readme


# ---------------------------------------------------------------------------
# Isolated one-change-at-a-time layout + config + report + USASpending wiring
# ---------------------------------------------------------------------------


class TestIsolatedConfigAndLayout:
    def test_generation_config_defaults_roundtrip_and_backwards_compat(self) -> None:
        _, loaded_profile, _ = read_generation_config_bytes(GEMINI4_PROFILE)
        default_cfg = GenerationConfig()
        assert loaded_profile.enabled_strategies == ("earnings_call",)
        assert GenerationConfig.from_dict(loaded_profile.to_dict()) == loaded_profile
        assert default_cfg.cohort_layout == "matrix"
        assert default_cfg.isolated_horizon == "3m"
        assert default_cfg.search_mode == "push"
        assert default_cfg.pull_max_calls == 6
        assert default_cfg.prediction_market_enrichment is False
        assert default_cfg.usaspending == USASpendingConfig(
            min_fetch_amount=50_000_000.0,
            max_pages=200,
            scoring_mode="absolute_legacy",
            min_award_amount=10_000_000.0,
            min_award_to_mcap=0.005,
            full_score_ratio=0.05,
            crosswalk_path=None,
            crosswalk_sha256=None,
        )
        # cap_normalized auto-defaults min_fetch_amount & min_award_amount to $1M unless overridden
        cap_default = USASpendingConfig(scoring_mode="cap_normalized")
        assert (cap_default.min_fetch_amount, cap_default.min_award_amount) == (1_000_000.0, 1_000_000.0)
        assert USASpendingConfig.from_dict({"scoring_mode": "cap_normalized"}) == cap_default
        cap_zero = USASpendingConfig(scoring_mode="cap_normalized", min_fetch_amount=0.0, min_award_amount=0.0)
        assert (cap_zero.min_fetch_amount, cap_zero.min_award_amount) == (0.0, 0.0)
        cap_override = USASpendingConfig.from_dict({"scoring_mode": "cap_normalized", "min_fetch_amount": 5_000_000.0})
        assert (cap_override.min_fetch_amount, cap_override.min_award_amount) == (5_000_000.0, 1_000_000.0)
        for null_key in ("min_fetch_amount", "min_award_amount"):
            with pytest.raises(ConfigValidationError):
                USASpendingConfig.from_dict({"scoring_mode": "cap_normalized", null_key: None})

        custom = GenerationConfig(
            cohort_layout="isolated",
            isolated_horizon="6m",
            search_mode="pull",
            pull_max_calls=4,
            prediction_market_enrichment=True,
            usaspending=USASpendingConfig(
                min_fetch_amount=1_000_000.0,
                max_pages=400,
                scoring_mode="cap_normalized",
                min_award_amount=1_000_000.0,
                min_award_to_mcap=0.005,
                full_score_ratio=0.05,
                crosswalk_path="/var/tmp/crosswalk.json",
                crosswalk_sha256="a" * 64,
            ),
        )
        assert GenerationConfig.from_dict(custom.to_dict()) == custom
        assert custom.sha256() != default_cfg.sha256()

    @pytest.mark.parametrize(
        "override",
        [
            {"cohort_layout": "pyramid"},
            {"isolated_horizon": "2y"},
            {"search_mode": "hybrid"},
            {"pull_max_calls": 2},
            {"pull_max_calls": 7},
            {"pull_max_calls": True},
            {"prediction_market_enrichment": "true"},
            {"usaspending": {"scoring_mode": "fuzzy"}},
            {"usaspending": {"min_fetch_amount": -1.0}},
            {"usaspending": {"max_pages": 0}},
            {"usaspending": {"max_pages": 1001}},
            {"usaspending": {"min_award_to_mcap": 0.10, "full_score_ratio": 0.05}},
            {"usaspending": {"crosswalk_path": "/var/tmp/crosswalk.json"}},
            {"usaspending": {"crosswalk_sha256": "a" * 64}},
            {"usaspending": {"crosswalk_sha256": "not-a-sha"}},
            {"usaspending": {"unknown_key": 1}},
        ],
    )
    def test_generation_config_rejects_invalid_new_fields(self, override: dict) -> None:
        base = GenerationConfig().to_dict()
        for k, v in override.items():
            base[k] = {**base[k], **v} if isinstance(v, dict) else v
        with pytest.raises(ConfigValidationError):
            GenerationConfig.from_dict(base)

    def test_cohort_config_validates_new_fields(self) -> None:
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", allowed_strategies=())
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", allowed_strategies=("earnings_call", "earnings_call"))
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", allowed_strategies=("typo_strategy",))
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", allowed_strategies="earnings_call")  # type: ignore[arg-type]
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", committee_mode="voting")
        with pytest.raises(ConfigValidationError):
            CohortConfig("c", "s", "3m", "100k", search_mode="stream")

    def test_build_isolated_and_dispatch_for_config(self) -> None:
        assert_worktree_import()
        iso = build_isolated_cohorts("/tmp/state", horizon="3m", use_llm=True)
        assert len(iso) == 8
        assert all(c.size_profile == "100k" and c.horizon == "3m" for c in iso)
        by_name = {c.name: c for c in iso}
        expected_names = [f"iso_src_{s}" for s in ACTIVE_STRATEGIES] + [
            "iso_rule_baseline",
            "iso_push_formula",
            "iso_full_ai_pm",
        ]
        assert [c.name for c in iso] == expected_names
        assert "iso_pull_formula" not in by_name
        for s in ACTIVE_STRATEGIES:
            c = by_name[f"iso_src_{s}"]
            assert c.allowed_strategies == (s,)
            assert c.committee_mode == "formula"
            assert c.search_mode == "push"
            assert c.use_llm is (s != "govt_contracts")
        assert (by_name["iso_rule_baseline"].use_llm, by_name["iso_rule_baseline"].committee_mode, by_name["iso_rule_baseline"].search_mode) == (False, "formula", "push")
        assert (by_name["iso_push_formula"].use_llm, by_name["iso_push_formula"].committee_mode, by_name["iso_push_formula"].search_mode) == (True, "formula", "push")
        assert (by_name["iso_full_ai_pm"].use_llm, by_name["iso_full_ai_pm"].committee_mode, by_name["iso_full_ai_pm"].search_mode) == (True, "committee", "push")

        matrix_cfg = GenerationConfig(cohort_layout="matrix")
        assert len(build_cohorts_for_config(matrix_cfg, "/tmp/state")) == 16
        iso_cfg = GenerationConfig(cohort_layout="isolated", isolated_horizon="6m")
        dispatched = build_cohorts_for_config(iso_cfg, "/tmp/state")
        assert len(dispatched) == 8
        assert all(c.horizon == "6m" for c in dispatched)

    def test_daily_runner_rejects_pull_search_mode_and_drops_dead_pull_kwargs(
        self, tmp_path: Path
    ) -> None:
        sig = inspect.signature(DailyRunner.__init__)
        for removed in ("pull_handlers", "pull_plan_builder", "pull_snapshots", "pull_cache_dir"):
            assert removed not in sig.parameters

        pull_cohort = CohortConfig("c_pull", str(tmp_path / "c"), "3m", "100k", search_mode="pull")
        with pytest.raises(ConfigValidationError, match="eventedge ablate"):
            DailyRunner(
                [pull_cohort],
                GenerationConfig(),
                generation_id="gen_test",
                generation_commit="a" * 40,
                state_dir=tmp_path / "s1",
                price_source=MagicMock(),
                strategies=[],
            )
        assert not (tmp_path / "s1" / GENERATION_DB_FILENAME).exists()

        with pytest.raises(ConfigValidationError, match="eventedge ablate"):
            DailyRunner(
                build_isolated_cohorts(tmp_path / "s2"),
                GenerationConfig(cohort_layout="isolated", search_mode="pull"),
                generation_id="gen_test",
                generation_commit="a" * 40,
                state_dir=tmp_path / "s2",
                price_source=MagicMock(),
                strategies=[],
            )

    def test_enrich_with_llm_snapshots_raw_direction_before_mutation(self, tmp_path: Path) -> None:
        analyzer = SimpleNamespace(
            analyze_earnings_call=lambda *args, **kwargs: {
                "direction": "short",
                "conviction": 0.91,
                "rationale": "guidance cut",
            }
        )
        runner = DailyRunner(
            build_default_cohorts(tmp_path / "state")[:1],
            GenerationConfig(),
            generation_id="gen_test",
            generation_commit="a" * 40,
            state_dir=tmp_path / "state",
            price_source=MagicMock(),
            analyzer=analyzer,
            strategies=[],
        )
        try:
            cand = Candidate(
                ticker="AAPL",
                date=SESSION.isoformat(),
                direction="long",
                score=0.82,
                metadata={
                    "needs_llm_analysis": True,
                    "analysis_type": "earnings_call",
                    "analysis_text": "EPS beat but weak guide",
                },
            )
            enriched = runner._enrich_with_llm([cand], "earnings_call")
            out = enriched[0]
            assert out.direction == "short"
            assert out.llm_conviction == pytest.approx(0.91)
            assert out.metadata["raw_direction"] == "long"
            assert out.raw_signal_score == pytest.approx(0.82)
        finally:
            runner.close()

    def test_matrix_cache_collapses_to_four_calls_per_session(self, tmp_path: Path) -> None:
        cohorts = build_default_cohorts(tmp_path / "state", use_llm=False)
        sig = _signal_dict(ticker="AAPL", strategy="govt_contracts", direction="long", score=0.80)
        horizon_signals = {
            h: ([sig], {"overall_regime": "normal"}, []) for h in ("30d", "3m", "6m", "1y")
        }
        runner, state = _seed_runner_for_staging(
            tmp_path, cohorts, GenerationConfig(), horizon_signals, ["AAPL"]
        )
        try:
            orig = PortfolioCommittee.synthesize_horizon
            call_horizons: list[str] = []

            def spy(self_comm, *, horizon, **kwargs):
                call_horizons.append(horizon)
                return orig(self_comm, horizon=horizon, **kwargs)

            with (
                patch.object(runner, "_fetch_enrichment", return_value={}),
                patch.object(PortfolioCommittee, "synthesize_horizon", spy),
            ):
                results = runner._stage_daily_results(state)
            assert len(results) == 16
            assert sorted(call_horizons) == ["1y", "30d", "3m", "6m"]
        finally:
            runner.close()

    def test_isolated_layout_separates_raw_push_source_and_ai_pm(self, tmp_path: Path) -> None:
        cfg = GenerationConfig(
            cohort_layout="isolated",
            isolated_horizon="3m",
            risk_gate=RiskGateSettings(long_only=False),
        )
        cohorts = build_isolated_cohorts(tmp_path / "state", horizon="3m", use_llm=True)
        assert len(cohorts) == 8

        # AAPL: raw rule signal was LONG 0.82; push LLM flipped it to SHORT 0.90
        # MSFT: supply_chain LONG raw 0.50 (below 0.65 rule gate); push LLM 0.78
        aapl_sig = _signal_dict(
            ticker="AAPL",
            strategy="earnings_call",
            direction="short",
            score=0.90,
            raw_signal_score=0.82,
            llm_conviction=0.90,
            raw_direction="long",
            extra_meta={"llm_analysis": {"direction": "short", "conviction": 0.90, "rationale": "cut"}},
        )
        msft_sig = _signal_dict(
            ticker="MSFT",
            strategy="supply_chain",
            direction="long",
            score=0.78,
            raw_signal_score=0.50,
            llm_conviction=0.78,
            raw_direction="long",
            extra_meta={"llm_analysis": {"direction": "long", "conviction": 0.78, "rationale": "demand"}},
        )

        runner, state = _seed_runner_for_staging(
            tmp_path / "iso",
            cohorts,
            cfg,
            {"3m": ([aapl_sig, msft_sig], {"overall_regime": "normal"}, [])},
            ["AAPL", "MSFT"],
        )
        try:
            llm_pm_calls = 0

            def fake_llm_synth(self_comm, signals, *args, **kwargs):
                nonlocal llm_pm_calls
                llm_pm_calls += 1
                return [
                    TradeRecommendation(
                        ticker="MSFT",
                        direction="long",
                        position_size_pct=0.0,
                        confidence=0.88,
                        rationale="ai pm pick",
                        contributing_strategies=["supply_chain"],
                    )
                ]

            with (
                patch.object(runner, "_fetch_enrichment", return_value={}),
                patch.object(PortfolioCommittee, "_llm_synthesize", fake_llm_synth),
            ):
                results = runner._stage_daily_results(state)

            assert len(results) == 8
            assert "iso_pull_formula" not in results
            assert llm_pm_calls == 1  # Only iso_full_ai_pm uses LLM PM synthesis

            ec_recs = results["iso_src_earnings_call"]["recommendations"]
            assert [(r["ticker"], r["direction"]) for r in ec_recs] == [("AAPL", "short")]
            sc_recs = results["iso_src_supply_chain"]["recommendations"]
            assert [(r["ticker"], r["direction"]) for r in sc_recs] == [("MSFT", "long")]
            assert results["iso_src_govt_contracts"]["recommendations"] == []

            rule_res = results["iso_rule_baseline"]
            assert [(r["ticker"], r["direction"]) for r in rule_res["recommendations"]] == [("AAPL", "long")]
            assert len(rule_res["intents_staged"]) == 1

            push_res = results["iso_push_formula"]
            assert {(r["ticker"], r["direction"]) for r in push_res["recommendations"]} == {
                ("AAPL", "short"),
                ("MSFT", "long"),
            }
            assert push_res["committee_decision_status"]["search_mode"] == "push"

            pm_recs = results["iso_full_ai_pm"]["recommendations"]
            assert [(r["ticker"], r["direction"]) for r in pm_recs] == [("MSFT", "long")]
        finally:
            runner.close()


class TestOperationalReportExpectedCohorts:
    def test_parameterized_expected_cohorts_for_isolated_generation(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        iso_names = tuple(c.name for c in build_isolated_cohorts(state_dir, horizon="3m"))
        db = GenerationDB.for_state_dir(state_dir)
        sess = SESSION.isoformat()
        cutoff = session_close(SESSION)
        try:
            with db.transaction() as conn:
                conn.execute(
                    """INSERT INTO metric_epochs(
                           epoch_id, generation_id, schema_version, status,
                           start_session, end_session, payload_json
                       ) VALUES ('ep1', 'gen_iso', 1, 'open', ?, NULL, '{}')""",
                    (sess,),
                )
            for cohort_id in iso_names:
                ledger = PortfolioLedger(db, cohort_id, Decimal("100000"))
                try:
                    ledger.mark(SESSION, {}, "ep1", cutoff)
                    ledger.record_session_complete(SESSION, cutoff)
                    ledger.complete_staging(SESSION, "ep1", "foundation-3m", cutoff, lambda: None)
                finally:
                    ledger.close()
            with db.transaction() as conn:
                for strat in ACTIVE_STRATEGIES:
                    conn.execute(
                        """INSERT INTO strategy_health(
                               health_id, epoch_id, session, strategy, status, payload_json
                           ) VALUES (?, 'ep1', ?, ?, 'legitimate_no_event', ?)""",
                        (
                            f"h:{strat}",
                            sess,
                            strat,
                            json.dumps({"policy_id": "foundation-3m", "evidence": {}}),
                        ),
                    )
        finally:
            db.close()

        db_path = state_dir / GENERATION_DB_FILENAME
        # Default (None) still expects all 16 canonical matrix cohorts
        assert session_already_complete(state_dir, sess) is False
        default_status = read_generation_session_status(db_path, "gen_iso")
        assert default_status["consecutive_valid_sessions"] == 0
        assert default_status["recent_sessions"][0]["complete"] is False
        default_report = build_operational_report(tmp_path, "gen_iso", sess, state_dir=state_dir)
        assert len(default_report["cohorts"]) == 16
        assert default_report["outcome"] == "incomplete"

        # Parameterized with the 8 isolated cohorts
        assert session_already_complete(state_dir, sess, expected_cohorts=iso_names) is True
        iso_status = read_generation_session_status(
            db_path, "gen_iso", expected_cohorts=iso_names
        )
        assert iso_status["consecutive_valid_sessions"] == 1
        assert iso_status["recent_sessions"][0]["complete"] is True
        assert iso_status["recent_sessions"][0]["valid_cohorts"] == 8
        iso_report = build_operational_report(
            tmp_path,
            "gen_iso",
            sess,
            state_dir=state_dir,
            expected_cohorts=iso_names,
        )
        assert set(iso_report["cohorts"]) == set(iso_names)
        assert iso_report["accounting_valid"] is True
        assert iso_report["staging_complete"] is True
        assert iso_report["outcome"] == "clean"

        # Direct build_operational_report (expected_cohorts=None) derives the 8 isolated books from frozen config!
        cfg_path = state_dir / "generation-config.json"
        cfg_bytes = GenerationConfig(cohort_layout="isolated", isolated_horizon="3m").canonical_json().encode("utf-8")
        cfg_path.write_bytes(cfg_bytes)
        manifest_dir = tmp_path / "data" / "generations"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        (manifest_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "generations": [
                        {
                            "gen_id": "gen_iso",
                            "git_commit": "a" * 40,
                            "state_dir": str(state_dir),
                            "config_file": str(cfg_path),
                            "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        direct_report = build_operational_report(tmp_path, "gen_iso", sess)
        assert set(direct_report["cohorts"]) == set(iso_names)
        assert len(direct_report["cohorts"]) == 8
        assert direct_report["outcome"] == "clean"

        # Tampered frozen config SHA emits frozen_profile_invalid diagnostic instead of raising
        cfg_path.write_bytes(cfg_bytes + b" ")
        tampered = build_operational_report(tmp_path, "gen_iso", sess)
        assert {"code": "frozen_profile_invalid"} in tampered["diagnostics"]

        with pytest.raises(ValueError):
            session_already_complete(state_dir, sess, expected_cohorts=())
        with pytest.raises(ValueError):
            session_already_complete(state_dir, sess, expected_cohorts=("a", "a"))
        with pytest.raises(ValueError):
            session_already_complete(state_dir, sess, expected_cohorts="iso_rule_baseline")


class TestUSASpendingConfigWiring:
    def test_fetch_usaspending_data_reads_config_defaults_and_overrides(self) -> None:
        calls: list[dict] = []

        class S3StyleSource:
            def get_recent_large_contracts(
                self,
                min_amount: float = 50_000_000,
                days_back: int = 30,
                as_of: str | None = None,
                max_pages: int = 200,
            ) -> list[dict]:
                calls.append(
                    {
                        "min_amount": min_amount,
                        "days_back": days_back,
                        "as_of": as_of,
                        "max_pages": max_pages,
                    }
                )
                return []

        registry = SimpleNamespace(get=lambda name: S3StyleSource() if name == "usaspending" else None)
        svc_default = DataAcquisitionService(GenerationConfig(), registry=registry)
        svc_default.fetch_usaspending_data("2026-08-12")
        assert calls[-1] == {
            "min_amount": 50_000_000.0,
            "days_back": 30,
            "as_of": "2026-08-12",
            "max_pages": 200,
        }

        custom_cfg = GenerationConfig(
            usaspending=USASpendingConfig(min_fetch_amount=1_500_000.0, max_pages=75)
        )
        svc_custom = DataAcquisitionService(custom_cfg, registry=registry)
        svc_custom.fetch_usaspending_data("2026-08-12")
        assert calls[-1] == {
            "min_amount": 1_500_000.0,
            "days_back": 30,
            "as_of": "2026-08-12",
            "max_pages": 75,
        }

    def test_fetch_usaspending_data_requires_max_pages_parameter(self) -> None:
        class LegacySourceWithoutMaxPages:
            def get_recent_large_contracts(
                self,
                min_amount: float = 100_000_000,
                days_back: int = 30,
                as_of: str | None = None,
            ) -> list[dict]:
                return []

        registry = SimpleNamespace(
            get=lambda name: LegacySourceWithoutMaxPages() if name == "usaspending" else None
        )
        default_err = DataAcquisitionService(GenerationConfig(), registry=registry).fetch_usaspending_data(
            "2026-08-12"
        )
        assert "error" in default_err

        non_default = GenerationConfig(usaspending=USASpendingConfig(max_pages=50))
        custom_err = DataAcquisitionService(non_default, registry=registry).fetch_usaspending_data(
            "2026-08-12"
        )
        assert "error" in custom_err

    def test_fetch_usaspending_data_parses_mapping_config_via_usaspending_config(self) -> None:
        calls: list[tuple[float, int]] = []

        class RecordingSource:
            def get_recent_large_contracts(
                self,
                min_amount: float = 50_000_000,
                days_back: int = 30,
                as_of: str | None = None,
                max_pages: int = 200,
            ) -> list[dict]:
                calls.append((min_amount, max_pages))
                return []

        registry = SimpleNamespace(get=lambda name: RecordingSource() if name == "usaspending" else None)
        res = DataAcquisitionService(
            {"usaspending": {"scoring_mode": "cap_normalized"}}, registry=registry
        ).fetch_usaspending_data("2026-08-12")
        assert "error" not in res
        assert calls == [(1_000_000.0, 200)]

        # Explicit None / bool / non-mapping values fail closed inside Tier-2 error handling.
        for bad_cfg in (
            {"usaspending": {"min_fetch_amount": None}},
            {"usaspending": {"max_pages": True}},
            {"usaspending": {"min_fetch_amount": True}},
            {"usaspending": {"max_pages": 1001}},
            {"usaspending": None},
            {"usaspending": "invalid"},
        ):
            calls.clear()
            err = DataAcquisitionService(bad_cfg, registry=registry).fetch_usaspending_data("2026-08-12")
            assert "error" in err
            assert calls == []


def test_build_cohorts_for_config_propagates_search_mode_to_isolated_and_matrix(tmp_path: Path) -> None:
    iso = build_cohorts_for_config(
        GenerationConfig(cohort_layout="isolated", search_mode="pull"), tmp_path
    )
    mat = build_cohorts_for_config(
        GenerationConfig(cohort_layout="matrix", search_mode="pull"), tmp_path
    )
    assert len(iso) == 8 and {c.search_mode for c in iso} == {"pull"}
    assert len(mat) == 16 and {c.search_mode for c in mat} == {"pull"}


def test_session_executor_long_only_none_fails_closed() -> None:
    ledger = MagicMock()
    policy = GenerationConfig().portfolio_policy.to_dict()
    for cfg, expected_short_eligible in (
        ({"risk_gate": {"long_only": None}, "portfolio_policy": policy}, False),
        ({"risk_gate": {}, "portfolio_policy": policy}, False),
        ({"risk_gate": None, "portfolio_policy": policy}, False),
        ({"risk_gate": {"long_only": False}, "portfolio_policy": policy}, True),
        ({"risk_gate": {"long_only": True}, "portfolio_policy": policy}, False),
        (
            SimpleNamespace(
                execution_mode="paper",
                portfolio_policy=policy,
                paper_ledger=SimpleNamespace(to_dict=lambda: {}),
                short_selling=SimpleNamespace(to_dict=lambda: {}),
                risk_gate=SimpleNamespace(long_only=None),
            ),
            False,
        ),
    ):
        executor = SessionExecutor(ledger, cfg, size_profile=SIZE_PROFILES["100k"])
        assert executor.portfolio_policy_config is not None
        assert executor.portfolio_policy_config.short_eligible is expected_short_eligible


def test_readme_documents_live_source_count_enrichment_isolated_layout_and_cli() -> None:
    from tradingagents.strategies.orchestration._io import SOURCE_TAXONOMY

    readme = README_PATH.read_text(encoding="utf-8")
    direct_count = len(SOURCE_TAXONOMY.accounting_sources) + len(SOURCE_TAXONOMY.strategy_sources)
    assert direct_count == 10
    assert f"{direct_count} direct source integrations" in readme
    assert "`prediction_markets`" in readme
    assert "`isolated` 8-book" in readme
    for subcmd in ("cli audit ", "cli ablate ", "cli prediction-lab "):
        assert subcmd in readme


def test_pending_late_signals_retains_llm_neutralized_signal_only_for_rule_baseline(
    tmp_path: Path,
) -> None:
    from tradingagents.strategies.orchestration import daily_pipeline as dp
    from tradingagents.strategies.orchestration.trading_calendar import next_session

    assert_worktree_import(dp)
    cfg = GenerationConfig(cohort_layout="isolated", isolated_horizon="3m")
    cohorts = build_isolated_cohorts(tmp_path / "state", horizon="3m", use_llm=True)
    day1 = SESSION
    day2 = next_session(day1)
    late_iso = "2026-08-12T21:30:00+00:00"  # 17:30 EDT (> 16:00 EDT close)

    # AAPL: rule signal was LONG 0.78; LLM flipped it to NEUTRAL 0.20 (after close).
    aapl_late = _signal_dict(
        ticker="AAPL",
        strategy="earnings_call",
        direction="neutral",
        score=0.20,
        raw_signal_score=0.78,
        llm_conviction=0.20,
        raw_direction="long",
        event_id="late-aapl",
        extra_meta={
            "observed_at": late_iso,
            "event_at": late_iso,
            "needs_llm_analysis": True,
            "analysis_status": "validated",
            "llm_analysis": {"direction": "neutral", "conviction": 0.20, "rationale": "mixed"},
        },
    )
    # MSFT: rule signal was NEUTRAL 0.20; LLM flipped it to LONG 0.82 (after close).
    msft_late = _signal_dict(
        ticker="MSFT",
        strategy="earnings_call",
        direction="long",
        score=0.82,
        raw_signal_score=0.20,
        llm_conviction=0.82,
        raw_direction="neutral",
        event_id="late-msft",
        extra_meta={
            "observed_at": late_iso,
            "event_at": late_iso,
            "needs_llm_analysis": True,
            "analysis_status": "validated",
            "llm_analysis": {"direction": "long", "conviction": 0.82, "rationale": "beat"},
        },
    )

    runner, state_day1 = _seed_runner_for_staging(
        tmp_path / "iso",
        cohorts,
        cfg,
        {"3m": ([aapl_late, msft_late], {"overall_regime": "normal"}, [])},
        ["AAPL", "MSFT"],
    )
    try:
        with patch.object(runner, "_fetch_enrichment", return_value={}):
            res_day1 = runner._stage_daily_results(state_day1)
        assert all(r["intents_staged"] == [] for r in res_day1.values())

        books = {b.config.name: b for b in runner.cohorts}
        epoch_id = state_day1.epoch_id
        assert epoch_id is not None

        rule_pending = runner._pending_late_signals(books["iso_rule_baseline"], day2, epoch_id)
        assert [s["ticker"] for s in rule_pending] == ["AAPL"]
        # Returned payload stays canonical/unprojected so LLM-enabled books are not contaminated.
        assert rule_pending[0]["direction"] == "neutral"
        assert rule_pending[0]["metadata"]["raw_direction"] == "long"

        for llm_name in ("iso_push_formula", "iso_src_earnings_call", "iso_full_ai_pm"):
            llm_pending = runner._pending_late_signals(books[llm_name], day2, epoch_id)
            assert [s["ticker"] for s in llm_pending] == ["MSFT"], llm_name

        # End-to-end T+1 retention + staging: iso_rule_baseline trades AAPL long, LLM books trade MSFT long.
        cutoff_day2 = session_close(day2)
        for book in runner.cohorts:
            book.marked_account = book.ledger.mark(day2, {}, epoch_id, cutoff_day2)
            book.ledger.record_session_complete(day2, cutoff_day2)
        state_day2 = DailyRunState(
            owner=runner,
            trading_date=day2.isoformat(),
            session=day2,
            processed_at=cutoff_day2,
            epoch_id=epoch_id,
            results={},
            valid=list(runner.cohorts),
            shared_data={},
            horizon_signals={"3m": ([], {"overall_regime": "normal"}, [])},
            governed_reference_bars={t: _raw_bar(t, session=day2) for t in ("AAPL", "MSFT")},
            candidate_reference_bars={},
            shared_volatility_evidence={"AAPL": 0.20, "MSFT": 0.20},
            model_deadline=time.monotonic() + 60.0,
            model_coverage={"complete": True},
            cohort_scopes={b.config.name: () for b in runner.cohorts},
        )
        retained_sigs, retained_health = runner._include_retained_late_signals(
            state_day2, "3m", [], []
        )
        state_day2.horizon_signals["3m"] = (
            retained_sigs,
            {"overall_regime": "normal"},
            retained_health,
        )
        with (
            patch.object(runner, "_fetch_enrichment", return_value={}),
            patch.object(
                PortfolioCommittee,
                "_llm_synthesize",
                lambda self_comm, signals, *a, **kw: [
                    TradeRecommendation(
                        ticker=s["ticker"],
                        direction=s["direction"],
                        position_size_pct=0.0,
                        confidence=0.82,
                        rationale="retained",
                        contributing_strategies=[s["strategy"]],
                    )
                    for s in signals
                    if s.get("direction") in {"long", "short"}
                ],
            ),
        ):
            res_day2 = runner._stage_daily_results(state_day2)

        assert [(r["ticker"], r["direction"]) for r in res_day2["iso_rule_baseline"]["recommendations"]] == [
            ("AAPL", "long")
        ]
        assert len(res_day2["iso_rule_baseline"]["intents_staged"]) == 1
        for llm_name in ("iso_push_formula", "iso_src_earnings_call", "iso_full_ai_pm"):
            recs = res_day2[llm_name]["recommendations"]
            assert [(r["ticker"], r["direction"]) for r in recs] == [("MSFT", "long")], llm_name
    finally:
        runner.close()

