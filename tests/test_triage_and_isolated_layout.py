"""Behavioral tests for S1 triage fixes (T2-T5), matrix config/layout, and cohort staging."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from tests.conftest import REPO_ROOT, assert_worktree_import, deny_live_sockets
from tests.helpers.pipeline_harness import offline_borrow_source
from tradingagents.strategies._io import SOURCE_TAXONOMY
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
    read_generation_config_bytes,
)
from tradingagents.strategies.execution import MarketBar
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.modules.supply_chain import SupplyChainStrategy
from tradingagents.strategies.modules.weather_ag import AG_TICKERS_FULL, AG_TICKERS_WINTER, WeatherAgStrategy
from tradingagents.strategies.orchestration import daily_pipeline as _dp, staging_core as _sc
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, _book_policy_config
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
from tradingagents.strategies.state.generation_db import (
    COHORT_TABLES,
    GENERATION_DB_FILENAME,
    SHARED_TABLES,
    V3_TABLES,
    V3_VIEWS,
    GenerationDB,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)
from tradingagents.strategies.trading_calendar import next_session, session_close

README_PATH = REPO_ROOT / "README.md"
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
SESSION = date(2026, 8, 12)  # Wednesday XNYS session


@pytest.fixture(autouse=True)
def _no_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _raw_bar(ticker: str, session: date = SESSION, price: str = "100.00") -> MarketBar:
    px = Decimal(price)
    return MarketBar(ticker, session, px, px, px, px, "alpaca_sip", session_close(session), False)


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
    meta: dict = {"observed_at": obs_iso, "event_at": obs_iso, "event_key": f"{strategy}:{ticker}:{event_id}"}
    if strategy == "earnings_call":
        meta.update(year=2026, quarter=2, report_date="2026-08-12")
    elif strategy == "supply_chain":
        meta.update(source="reuters", published_at=obs_iso, headline=f"{ticker} event {event_id}")
    elif strategy == "commodity_macro":
        comm = {"GLD": "gold", "COPX": "copper", "UNG": "nat_gas"}.get(ticker, "crude_oil")
        meta.update(report_id=f"cot-{ticker}-{event_id}", window_end="2026-08-11", commodity=comm)
    elif strategy == "govt_contracts":
        meta.update(source="usaspending", award_key=f"AWD-{ticker}-{event_id}", base_obligation_date="2026-08-12")
    if raw_direction is not None:
        meta["raw_direction"] = raw_direction
    if extra_meta:
        meta.update(extra_meta)
    ek = f"{strategy}:{ticker}:{event_id}"
    return {
        "ticker": ticker, "strategy": strategy, "direction": direction, "score": score,
        "raw_signal_score": score if raw_signal_score is None else raw_signal_score,
        "llm_conviction": llm_conviction, "metadata": meta, "event_key": ek,
        "source_event_keys": (ek,), "strategy_tags": (strategy,), "risk_tags": (), "journal_only": False,
    }


def _seed_runner_for_staging(
    tmp_path: Path,
    cohorts: list[CohortConfig],
    config: GenerationConfig,
    horizon_signals: dict[str, tuple[list[dict], dict, list]],
    tickers: list[str],
    *,
    generation_id: str = "gen_test",
    generation_commit: str = "a" * 40,
    epoch_id: str = "epoch_test",
    registry=None,
    strategies: list | None = None,
    processed_at=None,
) -> tuple[DailyRunner, SimpleNamespace]:
    data_acq = DataAcquisitionService(config, registry=registry) if registry is not None else None
    cutoff = session_close(SESSION)
    runner = DailyRunner(
        cohorts, config, generation_id=generation_id, generation_commit=generation_commit,
        state_dir=tmp_path / "state", price_source=MagicMock(), data_acquisition=data_acq,
        analyzer=MagicMock() if any(c.use_llm for c in cohorts) else None,
        strategies=[] if strategies is None else strategies,
        borrow_source=offline_borrow_source(cutoff if processed_at is None else processed_at),
    )
    runner._epoch_id = epoch_id
    try:
        with runner.generation_db.transaction() as conn:
            conn.execute(
                "INSERT INTO metric_epochs(epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) "
                "VALUES (?, ?, 3, 'open', ?, NULL, '{}')",
                (epoch_id, generation_id, SESSION.isoformat()),
            )
        for book in runner.cohorts:
            book.marked_account = book.ledger.mark(SESSION, {}, epoch_id, cutoff)
            book.ledger.record_session_complete(SESSION, cutoff)
    except Exception:
        runner.close()
        raise
    state = SimpleNamespace(
        owner=runner, trading_date=SESSION.isoformat(), session=SESSION,
        processed_at=cutoff if processed_at is None else processed_at,
        epoch_id=epoch_id, results={}, valid=list(runner.cohorts), shared_data={},
        horizon_signals=horizon_signals, horizon_non_actionable={},
        governed_reference_bars={t: _raw_bar(t) for t in tickers}, candidate_reference_bars={},
        shared_volatility_evidence={t: 0.20 for t in tickers}, prefetched_profiles={},
        model_deadline=time.monotonic() + 60.0, model_coverage={"complete": True},
        cohort_scopes={b.config.name: () for b in runner.cohorts},
    )
    return runner, state


def _stage_seeded_state(runner: DailyRunner, state: SimpleNamespace) -> dict:
    cutoff = session_close(state.session)
    act_signals: dict[str, tuple[list[dict], dict, list]] = {}
    non_act: dict[str, list[dict]] = {}
    for h, (sigs, reg, hlth) in state.horizon_signals.items():
        filters = [
            (b.config.allowed_strategies, bool(_book_policy_config(b).short_eligible),
             _sc.should_strip_llm_signal(use_llm=b.config.use_llm, committee_mode=b.config.committee_mode), b.size_profile)
            for b in runner.cohorts if b.config.horizon == h
        ]
        act, na = _sc.partition_signals_by_cutoff(sigs, cutoff, filters)
        act_signals[h], non_act[h] = (act, reg, hlth), na
    state.horizon_signals, state.horizon_non_actionable = act_signals, non_act
    enrichment, committee_by_book = runner._run_phase4a_enrichment_and_committee(
        state.session, state.epoch_id, act_signals, state.model_deadline, state.model_coverage, getattr(state, "prefetched_profiles", {}), {},
    )
    prior_any, prior_timely = runner.cohorts[0].ledger.read_prior_evaluated_events(state.epoch_id, state.session)
    return runner._commit_staging_tx2(
        session=state.session, epoch_id=state.epoch_id, governed_bars=state.governed_reference_bars,
        candidate_bars=state.candidate_reference_bars, bar_quarantines=[], shared_data=state.shared_data,
        horizon_signals=act_signals, horizon_non_actionable=non_act, vol_evidence=state.shared_volatility_evidence,
        enrichment=enrichment, committee_by_book=committee_by_book, model_coverage=state.model_coverage,
        prior_any=prior_any, prior_timely=prior_timely, pending_issues=(), pending_cohorts={}, pending_skips={},
        processed_at=state.processed_at,
    )


def _risk_context(profile_name: str, *, force_long_only: bool = False, portfolio_value: float = 100_000.0) -> PortfolioRiskContext:
    cfg = PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES[profile_name], GenerationConfig().portfolio_policy, force_long_only=force_long_only)
    return PortfolioRiskContext(
        portfolio_value=portfolio_value, cash=portfolio_value, positions=(), pending_positions=(),
        sectors={}, annualized_volatility={}, earnings_dates={}, short_interest={},
        borrow_available={"AAPL": True, "GLD": True, "SLV": True}, margin_used=0.0,
        consumed_event_keys=frozenset(), config=cfg, require_borrow=False,
    )


def _rec(ticker: str, strategy: str, size: float, *, direction: str = "long", conf: float = 0.80, event_key: str | None = None) -> TradeRecommendation:
    return TradeRecommendation(
        ticker=ticker, direction=direction, position_size_pct=size, confidence=conf,
        contributing_strategies=[strategy], event_key=event_key or f"{strategy}-{ticker}", strategy_tags=(strategy,),
    )


def _all_strategies() -> list:
    return [CommodityMacroStrategy(), EarningsCallStrategy(), GovtContractsStrategy(), SupplyChainStrategy(), WeatherAgStrategy()]


class TestT2LongOnlyEnforcement:
    def test_for_size_profile_honors_parent_long_only_flag(self) -> None:
        default_cfg = GenerationConfig()
        _, profile_cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE)
        assert default_cfg.risk_gate.long_only is True
        assert profile_cfg.risk_gate.long_only is False
        for lo in (default_cfg, GenerationConfig(risk_gate=RiskGateSettings(long_only=True))):
            for sz in ("5k", "10k", "50k", "100k"):
                assert lo.for_size_profile(SIZE_PROFILES[sz]).risk_gate.long_only is True

        for unlocked in (
            profile_cfg,
            GenerationConfig(risk_gate=RiskGateSettings(long_only=False)),
            GenerationConfig(risk_gate=RiskGateSettings(long_only=None)),
        ):
            assert [
                unlocked.for_size_profile(SIZE_PROFILES[s]).risk_gate.long_only
                for s in ("5k", "10k", "50k", "100k")
            ] == [True, True, False, False]

    def test_policy_from_size_profile_threads_force_long_only(self) -> None:
        assert _risk_context("100k").config.short_eligible is True
        forced = _risk_context("100k", force_long_only=True)
        assert forced.config.short_eligible is False
        accepted, dec = PortfolioPolicy().evaluate([_rec("AAPL", "earnings_call", 0.04, direction="short")], forced)
        assert accepted == [] and (dec[0].decision, dec[0].reason) == ("rejected", "short_ineligible")

    def test_session_executor_threads_risk_gate_long_only(self, tmp_path: Path) -> None:
        profile = SIZE_PROFILES["100k"]
        policy = GenerationConfig().portfolio_policy.to_dict()
        ledger = PortfolioLedger(tmp_path / "ledger.db", "c100", Decimal("100000"))
        try:
            ns_cfg = SimpleNamespace(
                execution_mode="paper", portfolio_policy=policy,
                paper_ledger=SimpleNamespace(to_dict=lambda: {}),
                short_selling=SimpleNamespace(to_dict=lambda: {}),
                risk_gate=SimpleNamespace(long_only=None),
            )
            cases = [
                (GenerationConfig(risk_gate=RiskGateSettings(long_only=True)).for_size_profile(profile), "100k", False),
                (GenerationConfig(risk_gate=RiskGateSettings(long_only=False)).for_size_profile(profile), "100k", True),
                ({"autoresearch": {"portfolio_policy": policy, "risk_gate": {"long_only": True}}}, "100k", False),
                ({"autoresearch": {"portfolio_policy": policy}}, "50k", True),
                ({"autoresearch": {"portfolio_policy": policy}}, "100k", True),
                ({"autoresearch": {"portfolio_policy": policy, "risk_gate": {"long_only": False}}}, "50k", True),
                ({"risk_gate": {"long_only": None}, "portfolio_policy": policy}, "100k", True),
                ({"risk_gate": {}, "portfolio_policy": policy}, "100k", True),
                ({"risk_gate": None, "portfolio_policy": policy}, "100k", True),
                ({"risk_gate": {"long_only": False}, "portfolio_policy": policy}, "100k", True),
                ({"risk_gate": {"long_only": True}, "portfolio_policy": policy}, "100k", False),
                (ns_cfg, "100k", True),
                ({"risk_gate": {"long_only": None}, "portfolio_policy": policy}, "5k", False),
                ({"risk_gate": {"long_only": None}, "portfolio_policy": policy}, "10k", False),
            ]
            for cfg, sz, expected in cases:
                ex = SessionExecutor(ledger, cfg, size_profile=SIZE_PROFILES[sz])
                assert ex.portfolio_policy_config is not None and ex.portfolio_policy_config.short_eligible is expected
        finally:
            ledger.close()

    @pytest.mark.parametrize("long_only,expected_intents", [(True, 0), (False, 1)])
    def test_stage_cohort_gates_shorts_on_cohort_risk_gate_long_only(self, tmp_path: Path, long_only: bool, expected_intents: int) -> None:
        cohort = CohortConfig("horizon_3m_size_100k", str(tmp_path / "state" / "c"), "3m", "100k", use_llm=True, committee_mode="formula")
        sig = _signal_dict(ticker="AAPL", strategy="earnings_call", direction="short", score=0.85, llm_conviction=0.85, raw_direction="short")
        runner, state = _seed_runner_for_staging(tmp_path, [cohort], GenerationConfig(risk_gate=RiskGateSettings(long_only=long_only)), {"3m": ([sig], {"overall_regime": "normal"}, [])}, ["AAPL"])
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                res = _stage_seeded_state(runner, state)["horizon_3m_size_100k"]
            assert res["error"] is False and len(res["intents_staged"]) == expected_intents
            if expected_intents:
                assert res["recommendations"][0]["direction"] == "short"
        finally:
            runner.close()


class TestT3DataSourcesParity:
    def test_strategy_data_sources_and_circuit_breaker_isolation(self) -> None:
        strategies = _all_strategies()
        assert {s.name for s in strategies} == set(STRATEGY_REQUIRED_SOURCES)
        for s in strategies:
            assert len(s.data_sources) == len(set(s.data_sources)) and set(s.data_sources) == set(STRATEGY_REQUIRED_SOURCES[s.name])

        healthy = {k: {"ok": True} for k in ("yfinance", "cftc", "fred", "finnhub", "usaspending", "noaa", "usda", "drought_monitor")}
        for failed_src, expected_down in (("yfinance", {"weather_ag"}), ("finnhub", {"earnings_call", "supply_chain"}), ("usaspending", {"govt_contracts"})):
            dec = evaluate_strategy_circuit_breaker({**healthy, failed_src: {"error": "outage"}}, strategies)
            assert {name for name, d in dec.items() if not d["available"]} == expected_down


class TestT4YahooResearchCoreTickers:
    def test_derived_from_regime_and_ag_tickers_full(self) -> None:
        assert YAHOO_RESEARCH_CORE_TICKERS == ("SPY", "SHY", "TLT") + tuple(AG_TICKERS_FULL.values())
        assert len(YAHOO_RESEARCH_CORE_TICKERS) == len(set(YAHOO_RESEARCH_CORE_TICKERS)) == 19
        assert {"PEP", "KO", "GIS", "MDLZ", "MOS", "NTR"} <= set(YAHOO_RESEARCH_CORE_TICKERS)
        assert all(AG_TICKERS_FULL[k] in YAHOO_RESEARCH_CORE_TICKERS for k in AG_TICKERS_WINTER)
        readme = README_PATH.read_text(encoding="utf-8")
        assert f"{len(YAHOO_RESEARCH_CORE_TICKERS)} core live tickers" in readme
        assert f"all {len(AG_TICKERS_FULL)} `weather_ag` tickers" in readme

    def test_fetch_yfinance_fails_closed_at_failed_operations_truncation_cap(self) -> None:
        frame = pd.DataFrame({"Close": [100.0] * 5}, index=pd.date_range("2026-07-01", periods=5, freq="B"))

        class StubSIP:
            def __init__(self, n_failed: int, *, outage: bool = False) -> None:
                self._n, self._outage = n_failed, outage

            def fetch_close_history(self, tickers, start, end, *, adjustment="split"):
                failed = list(tickers[: self._n])
                return CloseHistoryResult(closes={t: frame.copy() for t in tickers if t not in failed}, missing=failed, provider_outage=self._outage)

        r1 = DataAcquisitionService({}, price_source=StubSIP(1)).fetch_yfinance_data("2026-07-01", SESSION.isoformat())
        assert r1["prices_outage"] is False and len(r1["prices_failed_tickers"]) == 1
        assert DataAcquisitionService({}, price_source=StubSIP(len(YAHOO_RESEARCH_CORE_TICKERS))).fetch_yfinance_data("2026-07-01", SESSION.isoformat())["prices_outage"] is True
        assert DataAcquisitionService({}, price_source=StubSIP(0, outage=True)).fetch_yfinance_data("2026-07-01", SESSION.isoformat())["prices_outage"] is True


class TestT5CommodityRulesAndReadmeSchemaCount:
    def test_policy_reuses_strategy_exposure_path_for_commodity_cap(self) -> None:
        inelig_cfg = PortfolioPolicyConfig.from_size_profile(replace(SIZE_PROFILES["5k"], commodity_eligible=False), GenerationConfig().portfolio_policy)
        assert inelig_cfg.max_commodity_allocation_pct == 0.0
        gld, slv, ec = _rec("GLD", "commodity_macro", 0.10), _rec("SLV", "commodity_macro", 0.08), _rec("AAPL", "earnings_call", 0.15, conf=0.90)
        acc, dec = PortfolioPolicy().evaluate([gld], replace(_risk_context("5k", portfolio_value=5_000.0), config=inelig_cfg))
        assert acc == [] and dec[0].reason == "strategy:commodity_macro"

        for sz, val, gld_sz, expected_slv in (("5k", 5_000.0, 0.10, 0.05), ("10k", 10_000.0, 0.06, 0.04)):
            ctx = _risk_context(sz, portfolio_value=val)
            acc, dec = PortfolioPolicy().evaluate([replace(gld, position_size_pct=gld_sz), slv, ec], ctx)
            assert [r.ticker for r in acc] == ["GLD", "SLV", "AAPL"]
            assert [r.position_size_pct for r in acc] == pytest.approx([gld_sz, expected_slv, 0.15])
            assert (dec[1].decision, dec[1].reason, dec[2].decision) == ("trimmed", "strategy:commodity_macro", "accepted")

    def test_stage_cohort_enforces_commodity_allowlist_and_drops_weak_cooccurring(self, tmp_path: Path) -> None:
        cohorts = [CohortConfig(f"horizon_3m_size_{sz}", str(tmp_path / "s1" / sz), "3m", sz, use_llm=True, committee_mode="formula") for sz in ("5k", "10k", "50k")]
        sigs = [
            _signal_dict(ticker="GLD", strategy="commodity_macro", direction="long", score=0.80, llm_conviction=0.80, event_id="gld"),
            _signal_dict(ticker="USO", strategy="commodity_macro", direction="long", score=0.80, llm_conviction=0.80, event_id="uso-cm"),
            _signal_dict(ticker="USO", strategy="supply_chain", direction="long", score=0.80, llm_conviction=0.80, event_id="uso-sc"),
            _signal_dict(ticker="UNG", strategy="commodity_macro", direction="long", score=0.85, llm_conviction=0.85, event_id="ung-cm"),
        ]
        runner, state = _seed_runner_for_staging(tmp_path / "a", cohorts, GenerationConfig(), {"3m": (sigs, {"overall_regime": "normal"}, [])}, ["GLD", "USO", "UNG"])
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = _stage_seeded_state(runner, state)
            for sz in ("5k", "10k"):
                recs = {r["ticker"]: r for r in results[f"horizon_3m_size_{sz}"]["recommendations"]}
                assert recs["GLD"]["contributing_strategies"] == ["commodity_macro"] and "UNG" not in recs
                assert recs["USO"]["contributing_strategies"] == ["supply_chain"] and recs["USO"]["confidence"] == pytest.approx(0.68)
            r50 = {r["ticker"]: r for r in results["horizon_3m_size_50k"]["recommendations"]}
            assert set(r50) == {"USO", "UNG"} and r50["USO"]["contributing_strategies"] == ["commodity_macro", "supply_chain"]
            assert sum(r["position_size_pct"] for r in r50.values() if "commodity_macro" in r["contributing_strategies"]) == pytest.approx(SIZE_PROFILES["50k"].max_commodity_allocation_pct)
        finally:
            runner.close()

        # Weak co-occurring signal (0.40 < 0.65) dropped once ineligible commodity_macro is stripped on 5k/10k
        cohorts2 = [CohortConfig(f"horizon_3m_size_{sz}", str(tmp_path / "s2" / sz), "3m", sz, use_llm=True, committee_mode="formula") for sz in ("5k", "10k", "50k")]
        sigs2 = [
            _signal_dict(ticker="USO", strategy="commodity_macro", direction="long", score=0.80, llm_conviction=0.80, event_id="uso-cm"),
            _signal_dict(ticker="USO", strategy="earnings_call", direction="long", score=0.40, llm_conviction=0.40, event_id="uso-ec"),
        ]
        runner2, state2 = _seed_runner_for_staging(tmp_path / "b", cohorts2, GenerationConfig(), {"3m": (sigs2, {"overall_regime": "normal"}, [])}, ["USO"])
        try:
            with patch.object(runner2, "_fetch_enrichment", return_value={}):
                res2 = _stage_seeded_state(runner2, state2)
            for sz in ("5k", "10k"):
                assert res2[f"horizon_3m_size_{sz}"]["recommendations"] == [] and res2[f"horizon_3m_size_{sz}"]["intents_staged"] == []
            assert [r["ticker"] for r in res2["horizon_3m_size_50k"]["recommendations"]] == ["USO"] and len(res2["horizon_3m_size_50k"]["intents_staged"]) == 1
        finally:
            runner2.close()

    def test_readme_schema_counts_source_count_and_active_cli(self, tmp_path: Path) -> None:
        db = GenerationDB.for_state_dir(tmp_path / "schema_check")
        try:
            with db.connect(readonly=True) as conn:
                tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
                views = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")}
        finally:
            db.close()
        assert tables == V3_TABLES and views == V3_VIEWS == {"accounting_state"}
        assert len(SHARED_TABLES) == 12 and len(COHORT_TABLES) == 17 and len(tables) == 29
        readme = README_PATH.read_text(encoding="utf-8")
        assert f"{len(tables)} tables ({len(SHARED_TABLES)} shared + {len(COHORT_TABLES)} cohort) + {len(views)} `accounting_state` VIEW" in readme
        assert "36 total tables" not in readme
        assert "Zero-Yahoo live architecture" in readme
        assert "`AlpacaCorporateActionsSource`" in readme and "Finnhub Profiles + Static ETF Map" in readme
        assert "`yfinance_profile`" not in readme and "`yfinance_actions_benchmarks`" not in readme
        assert all(sub in readme for sub in ("cli start ", "cli run ", "cli status ", "cli report ", "cli check-sources ", "cli retire "))


class TestMatrixConfigAndLayout:
    def test_generation_config_defaults_roundtrip_and_backwards_compat(self) -> None:
        _, loaded, _ = read_generation_config_bytes(GEMINI4_PROFILE)
        default_cfg = GenerationConfig()
        assert default_cfg.risk_gate.long_only is True
        assert loaded.risk_gate.long_only is False
        assert loaded.risk_gate.global_stop_loss_pct == 0.15
        assert loaded.enabled_strategies == ("earnings_call",)
        assert loaded.paper_ledger.slippage_bps == "25"
        assert loaded.paper_ledger.benchmark_symbols == ("SPY", "IWM", "BIL", "VTI", "VT")
        assert GenerationConfig.from_dict(loaded.to_dict()) == loaded
        assert loaded.canonical_json() == GenerationConfig.from_dict(loaded.to_dict()).canonical_json()
        assert default_cfg.usaspending == USASpendingConfig(50_000_000.0, 200, "absolute_legacy", 10_000_000.0, 0.005, 0.05, None, None)

        cap_default = USASpendingConfig(scoring_mode="cap_normalized")
        assert (cap_default.min_fetch_amount, cap_default.min_award_amount) == (1_000_000.0, 1_000_000.0)
        assert USASpendingConfig.from_dict({"scoring_mode": "cap_normalized"}) == cap_default
        assert (USASpendingConfig(scoring_mode="cap_normalized", min_fetch_amount=0.0, min_award_amount=0.0).min_fetch_amount,
                USASpendingConfig.from_dict({"scoring_mode": "cap_normalized", "min_fetch_amount": 5_000_000.0}).min_fetch_amount) == (0.0, 5_000_000.0)
        for null_key in ("min_fetch_amount", "min_award_amount"):
            with pytest.raises(ConfigValidationError):
                USASpendingConfig.from_dict({"scoring_mode": "cap_normalized", null_key: None})

        custom = GenerationConfig(usaspending=USASpendingConfig(1_000_000.0, 400, "cap_normalized", 1_000_000.0, 0.005, 0.05, "/var/tmp/crosswalk.json", "a" * 64))
        assert GenerationConfig.from_dict(custom.to_dict()) == custom and custom.sha256() != default_cfg.sha256()

    @pytest.mark.parametrize("override", [
        {"cohort_layout": "matrix"}, {"isolated_horizon": "3m"}, {"search_mode": "push"},
        {"pull_max_calls": 6}, {"prediction_market_enrichment": False},
        {"usaspending": {"scoring_mode": "fuzzy"}}, {"usaspending": {"min_fetch_amount": -1.0}},
        {"usaspending": {"max_pages": 0}}, {"usaspending": {"max_pages": 1001}},
        {"usaspending": {"min_award_to_mcap": 0.10, "full_score_ratio": 0.05}},
        {"usaspending": {"crosswalk_path": "/var/tmp/crosswalk.json"}},
        {"usaspending": {"crosswalk_sha256": "a" * 64}},
        {"usaspending": {"crosswalk_sha256": "not-a-sha"}},
        {"usaspending": {"unknown_key": 1}},
    ])
    def test_generation_config_rejects_invalid_and_retired_fields(self, override: dict) -> None:
        base = GenerationConfig().to_dict()
        for k, v in override.items():
            base[k] = {**base[k], **v} if isinstance(v, dict) else v
        with pytest.raises(ConfigValidationError):
            GenerationConfig.from_dict(base)

    def test_cohort_config_validation_and_16_matrix_books(self) -> None:
        assert_worktree_import()
        for kwargs in (
            {"allowed_strategies": ()}, {"allowed_strategies": ("earnings_call", "earnings_call")},
            {"allowed_strategies": ("typo_strategy",)}, {"allowed_strategies": "earnings_call"},
            {"committee_mode": "voting"},
        ):
            with pytest.raises(ConfigValidationError):
                CohortConfig("c", "s", "3m", "100k", **kwargs)  # type: ignore[arg-type]
        cohorts = build_cohorts_for_config(GenerationConfig(), "/tmp/state")
        assert len(cohorts) == 16 and all(c.committee_mode == "committee" for c in cohorts)

    def test_enrich_with_llm_snapshots_raw_direction_before_mutation(self, tmp_path: Path) -> None:
        analyzer = SimpleNamespace(analyze_earnings_call=lambda *a, **kw: {"direction": "short", "conviction": 0.91, "rationale": "cut"})
        runner = DailyRunner(build_default_cohorts(tmp_path / "state")[:1], GenerationConfig(), generation_id="gen_test", generation_commit="a" * 40, state_dir=tmp_path / "state", price_source=MagicMock(), analyzer=analyzer, strategies=[])
        try:
            cand = Candidate("AAPL", SESSION.isoformat(), "long", 0.82, metadata={"needs_llm_analysis": True, "analysis_type": "earnings_call", "analysis_text": "weak guide"})
            out = runner._enrich_with_llm([cand], "earnings_call")[0]
            assert (out.direction, out.metadata["raw_direction"]) == ("short", "long")
            assert out.llm_conviction == pytest.approx(0.91) and out.raw_signal_score == pytest.approx(0.82)
        finally:
            runner.close()

    def test_matrix_cache_collapses_to_four_calls_per_session(self, tmp_path: Path) -> None:
        sig = _signal_dict(ticker="AAPL", strategy="govt_contracts", direction="long", score=0.80)
        runner, state = _seed_runner_for_staging(tmp_path, build_default_cohorts(tmp_path / "state", use_llm=False), GenerationConfig(), {h: ([sig], {"overall_regime": "normal"}, []) for h in ("30d", "3m", "6m", "1y")}, ["AAPL"])
        try:
            orig, horizons = PortfolioCommittee.synthesize_horizon, []
            with patch.object(runner, "_fetch_enrichment", return_value={}), patch.object(PortfolioCommittee, "synthesize_horizon", lambda s, *, horizon, **kw: (horizons.append(horizon), orig(s, horizon=horizon, **kw))[1]):
                results = _stage_seeded_state(runner, state)
            assert len(results) == 16 and sorted(horizons) == ["1y", "30d", "3m", "6m"]
        finally:
            runner.close()

    def test_custom_cohorts_separate_raw_push_source_and_ai_pm(self, tmp_path: Path) -> None:
        sd = tmp_path / "state"
        cohorts = [
            CohortConfig("src_earnings_call", str(sd / "ec"), "3m", "100k", allowed_strategies=("earnings_call",), use_llm=True, committee_mode="formula"),
            CohortConfig("src_supply_chain", str(sd / "sc"), "3m", "100k", allowed_strategies=("supply_chain",), use_llm=True, committee_mode="formula"),
            CohortConfig("src_govt_contracts", str(sd / "gc"), "3m", "100k", allowed_strategies=("govt_contracts",), use_llm=False, committee_mode="formula"),
            CohortConfig("rule_baseline", str(sd / "rule"), "3m", "100k", use_llm=False, committee_mode="formula"),
            CohortConfig("push_formula", str(sd / "push"), "3m", "100k", use_llm=True, committee_mode="formula"),
            CohortConfig("full_ai_pm", str(sd / "pm"), "3m", "100k", use_llm=True, committee_mode="committee"),
        ]
        sigs = [
            _signal_dict(ticker="AAPL", strategy="earnings_call", direction="short", score=0.90, raw_signal_score=0.82, llm_conviction=0.90, raw_direction="long", extra_meta={"llm_analysis": {"direction": "short", "conviction": 0.90, "rationale": "cut"}}),
            _signal_dict(ticker="MSFT", strategy="supply_chain", direction="long", score=0.78, raw_signal_score=0.50, llm_conviction=0.78, raw_direction="long", extra_meta={"llm_analysis": {"direction": "long", "conviction": 0.78, "rationale": "demand"}}),
        ]
        runner, state = _seed_runner_for_staging(tmp_path / "custom", cohorts, GenerationConfig(risk_gate=RiskGateSettings(long_only=False)), {"3m": (sigs, {"overall_regime": "normal"}, [])}, ["AAPL", "MSFT"])
        try:
            llm_calls = 0

            def fake_llm(_self, _sigs, *a, **kw):
                nonlocal llm_calls
                llm_calls += 1
                return [TradeRecommendation("MSFT", "long", 0.0, 0.88, "ai pm pick", ["supply_chain"])]

            with patch.object(runner, "_fetch_enrichment", return_value={}), patch.object(PortfolioCommittee, "_llm_synthesize", fake_llm):
                res = _stage_seeded_state(runner, state)
            assert len(res) == 6 and llm_calls == 1
            assert [(r["ticker"], r["direction"]) for r in res["src_earnings_call"]["recommendations"]] == [("AAPL", "short")]
            assert [(r["ticker"], r["direction"]) for r in res["src_supply_chain"]["recommendations"]] == [("MSFT", "long")]
            assert res["src_govt_contracts"]["recommendations"] == []
            assert [(r["ticker"], r["direction"]) for r in res["rule_baseline"]["recommendations"]] == [("AAPL", "long")] and len(res["rule_baseline"]["intents_staged"]) == 1
            assert {(r["ticker"], r["direction"]) for r in res["push_formula"]["recommendations"]} == {("AAPL", "short"), ("MSFT", "long")}
            assert "search_mode" not in res["push_formula"]["committee_decision_status"]
            assert [(r["ticker"], r["direction"]) for r in res["full_ai_pm"]["recommendations"]] == [("MSFT", "long")]
        finally:
            runner.close()


class TestOperationalReportExpectedCohorts:
    def test_parameterized_expected_cohorts_and_tampered_frozen_config(self, tmp_path: Path) -> None:
        state_dir, custom_names, sess, cutoff = tmp_path / "state", ("custom_rule_3m", "custom_ai_3m"), SESSION.isoformat(), session_close(SESSION)
        db = GenerationDB.for_state_dir(state_dir)
        try:
            with db.transaction() as conn:
                conn.execute("INSERT INTO metric_epochs(epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) VALUES ('ep1', 'gen_custom', 1, 'open', ?, NULL, '{}')", (sess,))
            for cid in custom_names:
                l = PortfolioLedger(db, cid, Decimal("100000"))
                try:
                    l.mark(SESSION, {}, "ep1", cutoff); l.record_session_complete(SESSION, cutoff)
                    l.complete_staging(SESSION, "ep1", "foundation-3m", cutoff, lambda: None)
                finally:
                    l.close()
            with db.transaction() as conn:
                for strat in ACTIVE_STRATEGIES:
                    conn.execute("INSERT INTO strategy_health(health_id, epoch_id, session, strategy, status, payload_json) VALUES (?, 'ep1', ?, ?, 'legitimate_no_event', ?)", (f"h:{strat}", sess, strat, json.dumps({"policy_id": "foundation-3m", "evidence": {}})))
        finally:
            db.close()

        db_path = state_dir / GENERATION_DB_FILENAME
        assert session_already_complete(state_dir, sess) is False
        st0 = read_generation_session_status(db_path, "gen_custom")
        assert st0["consecutive_valid_sessions"] == 0 and st0["recent_sessions"][0]["complete"] is False
        rep0 = build_operational_report(tmp_path, "gen_custom", sess, state_dir=state_dir)
        assert len(rep0["cohorts"]) == 16 and rep0["outcome"] == "incomplete"

        assert session_already_complete(state_dir, sess, expected_cohorts=custom_names) is True
        st1 = read_generation_session_status(db_path, "gen_custom", expected_cohorts=custom_names)
        assert st1["consecutive_valid_sessions"] == 1 and st1["recent_sessions"][0]["complete"] is True and st1["recent_sessions"][0]["valid_cohorts"] == 2
        rep1 = build_operational_report(tmp_path, "gen_custom", sess, state_dir=state_dir, expected_cohorts=custom_names)
        assert set(rep1["cohorts"]) == set(custom_names) and rep1["accounting_valid"] is True and rep1["staging_complete"] is True and rep1["outcome"] == "clean"

        cfg_path = state_dir / "generation-config.json"
        cfg_bytes = GenerationConfig().canonical_json().encode("utf-8")
        cfg_path.write_bytes(cfg_bytes + b" ")
        mdir = tmp_path / "data" / "generations"; mdir.mkdir(parents=True, exist_ok=True)
        (mdir / "manifest.json").write_text(json.dumps({"generations": [{"gen_id": "gen_custom", "git_commit": "a" * 40, "state_dir": str(state_dir), "config_file": str(cfg_path), "config_sha256": hashlib.sha256(cfg_bytes).hexdigest()}]}), encoding="utf-8")
        assert {"code": "frozen_profile_invalid"} in build_operational_report(tmp_path, "gen_custom", sess)["diagnostics"]

        for bad in ((), ("a", "a"), "custom_rule_3m"):
            with pytest.raises(ValueError):
                session_already_complete(state_dir, sess, expected_cohorts=bad)  # type: ignore[arg-type]


class TestUSASpendingConfigWiring:
    def test_fetch_usaspending_config_defaults_overrides_mapping_and_errors(self) -> None:
        calls: list[dict] = []

        class S3Source:
            def get_recent_large_contracts(self, min_amount=50_000_000, days_back=30, as_of=None, max_pages=200):
                calls.append({"min_amount": min_amount, "days_back": days_back, "as_of": as_of, "max_pages": max_pages})
                return []

        class LegacyNoMaxPages:
            def get_recent_large_contracts(self, min_amount=100_000_000, days_back=30, as_of=None):
                return []

        reg = SimpleNamespace(get=lambda n: S3Source() if n == "usaspending" else None)
        DataAcquisitionService(GenerationConfig(), registry=reg).fetch_usaspending_data("2026-08-12")
        assert calls[-1] == {"min_amount": 50_000_000.0, "days_back": 30, "as_of": "2026-08-12", "max_pages": 200}

        DataAcquisitionService(GenerationConfig(usaspending=USASpendingConfig(min_fetch_amount=1_500_000.0, max_pages=75)), registry=reg).fetch_usaspending_data("2026-08-12")
        assert calls[-1] == {"min_amount": 1_500_000.0, "days_back": 30, "as_of": "2026-08-12", "max_pages": 75}

        res = DataAcquisitionService({"usaspending": {"scoring_mode": "cap_normalized"}}, registry=reg).fetch_usaspending_data("2026-08-12")
        assert "error" not in res and (calls[-1]["min_amount"], calls[-1]["max_pages"]) == (1_000_000.0, 200)

        for bad_cfg in ({"usaspending": {"min_fetch_amount": None}}, {"usaspending": {"max_pages": True}}, {"usaspending": {"min_fetch_amount": True}}, {"usaspending": {"max_pages": 1001}}, {"usaspending": None}, {"usaspending": "invalid"}):
            calls.clear()
            assert "error" in DataAcquisitionService(bad_cfg, registry=reg).fetch_usaspending_data("2026-08-12") and calls == []

        legacy_reg = SimpleNamespace(get=lambda n: LegacyNoMaxPages() if n == "usaspending" else None)
        assert "error" in DataAcquisitionService(GenerationConfig(), registry=legacy_reg).fetch_usaspending_data("2026-08-12")
        assert "error" in DataAcquisitionService(GenerationConfig(usaspending=USASpendingConfig(max_pages=50)), registry=legacy_reg).fetch_usaspending_data("2026-08-12")


def test_pending_late_signals_retains_llm_neutralized_signal_only_for_rule_baseline(tmp_path: Path) -> None:
    assert_worktree_import(_dp)
    sd, day1, late_iso = tmp_path / "state", SESSION, "2026-08-12T21:30:00+00:00"
    day2 = next_session(day1)
    cohorts = [
        CohortConfig("iso_rule_baseline", str(sd / "rule"), "3m", "100k", use_llm=False, committee_mode="formula"),
        CohortConfig("iso_push_formula", str(sd / "push"), "3m", "100k", use_llm=True, committee_mode="formula"),
        CohortConfig("iso_src_earnings_call", str(sd / "ec"), "3m", "100k", allowed_strategies=("earnings_call",), use_llm=True, committee_mode="formula"),
        CohortConfig("iso_full_ai_pm", str(sd / "pm"), "3m", "100k", use_llm=True, committee_mode="committee"),
    ]
    late_base = {"observed_at": late_iso, "event_at": late_iso, "needs_llm_analysis": True, "analysis_status": "validated"}
    sigs = [
        _signal_dict(ticker="AAPL", strategy="earnings_call", direction="neutral", score=0.20, raw_signal_score=0.78, llm_conviction=0.20, raw_direction="long", event_id="late-aapl", extra_meta={**late_base, "llm_analysis": {"direction": "neutral", "conviction": 0.20, "rationale": "mixed"}}),
        _signal_dict(ticker="MSFT", strategy="earnings_call", direction="long", score=0.82, raw_signal_score=0.20, llm_conviction=0.82, raw_direction="neutral", event_id="late-msft", extra_meta={**late_base, "llm_analysis": {"direction": "long", "conviction": 0.82, "rationale": "beat"}}),
    ]
    runner, st1 = _seed_runner_for_staging(tmp_path / "iso", cohorts, GenerationConfig(), {"3m": (sigs, {"overall_regime": "normal"}, [])}, ["AAPL", "MSFT"])
    try:
        with patch.object(runner, "_fetch_enrichment", return_value={}):
            assert all(r["intents_staged"] == [] for r in _stage_seeded_state(runner, st1).values())

        books, eid = {b.config.name: b for b in runner.cohorts}, st1.epoch_id
        def _elig(book):
            strip = _sc.should_strip_llm_signal(use_llm=book.config.use_llm, committee_mode=book.config.committee_mode)
            short_ok = bool(_book_policy_config(book).short_eligible)
            return [
                dict((ctx or {}).get("signal") or {})
                for _, ctx, _ in book.ledger.read_pending_cutoff_late_signals(eid, book.policy_id, day2)
                if _sc.eligible_for_book([dict((ctx or {}).get("signal") or {})], allowed_strategies=book.config.allowed_strategies, short_allowed=short_ok, profile=book.size_profile, strip_llm_signal=strip)
            ]

        rule_p = _elig(books["iso_rule_baseline"])
        assert [s["ticker"] for s in rule_p] == ["AAPL"] and rule_p[0]["direction"] == "neutral" and rule_p[0]["metadata"]["raw_direction"] == "long"
        for name in ("iso_push_formula", "iso_src_earnings_call", "iso_full_ai_pm"):
            assert [s["ticker"] for s in _elig(books[name])] == ["MSFT"], name

        cutoff2 = session_close(day2)
        for book in runner.cohorts:
            book.marked_account = book.ledger.mark(day2, {}, eid, cutoff2)
            book.ledger.record_session_complete(day2, cutoff2)
        ret_sigs, ret_h = runner._include_retained_late_signals(day2, eid, "3m", [], [])
        st2 = SimpleNamespace(**{**st1.__dict__, "trading_date": day2.isoformat(), "session": day2, "processed_at": cutoff2, "results": {}, "horizon_signals": {"3m": (ret_sigs, {"overall_regime": "normal"}, ret_h)}, "governed_reference_bars": {t: _raw_bar(t, session=day2) for t in ("AAPL", "MSFT")}})
        with patch.object(runner, "_fetch_enrichment", return_value={}), patch.object(PortfolioCommittee, "_llm_synthesize", lambda _s, ss, *a, **kw: [TradeRecommendation(s["ticker"], s["direction"], 0.0, 0.82, "retained", [s["strategy"]]) for s in ss if s.get("direction") in {"long", "short"}]):
            res2 = _stage_seeded_state(runner, st2)
        assert [(r["ticker"], r["direction"]) for r in res2["iso_rule_baseline"]["recommendations"]] == [("AAPL", "long")] and len(res2["iso_rule_baseline"]["intents_staged"]) == 1
        for name in ("iso_push_formula", "iso_src_earnings_call", "iso_full_ai_pm"):
            assert [(r["ticker"], r["direction"]) for r in res2[name]["recommendations"]] == [("MSFT", "long")], name
    finally:
        runner.close()
