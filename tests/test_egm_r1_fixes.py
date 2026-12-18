"""Targeted regression tests for EGM Execution Assessment Round 1 Blockers & Majors.

Covers all 12 Round-1 Blockers + key Majors against real observable production behavior:
- DC-B1: USD foreign=True dividends allowed vs non-USD rejected (get + enrich)
- DC-B2: Same-day regular + special USD dividend aggregation (get + enrich)
- DC-B3: G3 skipped benchmark session chains cleanly from last_session without 100.00 reset
- DC-B4: EnrichmentSource.fetch_profile Finnhub deadline >= 75s
- DC-B5: Unrelated future ex_date=None row skipped; due_bill_redemption_date honored
- DC-M6/M7/M8/M9/M10: USASpending 1/2 partial isolation; non-USD/blank-industry profile normalization;
  post-open non_causal_market_cap fail-closed; CLI 1-shot retry single run_history write;
  1/3 reverse split on partially closed lot passes check_session_invariants
- ST-B1: Empty HTTP 200 SIP without healthy peer -> outage; partial Finnhub profile timeout -> outage
- ST-B2: unclassified_strategy_silence commits protective stops, outcome="failed",
  EpochManager boundary_reason="prior_epoch_invalid"
- ST-B3: govt_contracts systemic conflicting_recipient_issuer/lookup_skipped fails closed even when budget=3 full
- ST-B4: TX 1 ticker_quarantines abort durably invalidates session, cancels due intents, outcome="failed"
- IR-B1/B2/B3 + IR-M1/M2: multi-order tight-BP BUY approved_qty parity; short stage_intent BP/0.50;
  PaperCostModel.estimate_entry_cost exact Decimal parity on px=33.34 qty=1; buy cash_reserve no double-count;
  T+1 open trim directional adverse_gap_pct allows favorable -8% gap-down on equity drop
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.conftest import deny_live_sockets
from tests.long_haul import (
    DEFAULT_START_DATE,
    FaultSchedule,
    SyntheticMarket,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualPriceSource,
    build_soak_generation_config,
)
from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    USASpendingConfig,
    build_cohorts_for_config,
)
from tradingagents.strategies.data_sources.enrichment_source import (
    EnrichmentSource,
    _normalize_profile,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
)
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.models import (
    CorporateAction,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    AlpacaCorporateActionsSource,
    CorporateActionValidationError,
    paired_adjusted_closes,
)
from tradingagents.strategies.metrics.epochs import EpochManager
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    load_govt_contracts_crosswalk,
)
from tradingagents.strategies.orchestration import staging_core as _sc
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _StagingOutageAbort,
)
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import (
    GENERATION_DB_FILENAME,
    GenerationManager,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    check_session_invariants,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_portfolio_risk_context,
)
from tradingagents.strategies.trading_calendar import (
    next_session,
    previous_session,
    session_close,
    session_open,
)

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _alpaca_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-alpaca-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-alpaca-secret")


def _mk_bar(ticker: str, session: date, px: str, fetched_at: datetime) -> MarketBar:
    p = Decimal(px)
    return MarketBar(ticker, session, p, p, p, p, "fixture", fetched_at, False)


# ---------------------------------------------------------------------------
# DC-B1: USD foreign=True cash dividends allowed vs non-USD rejected
# ---------------------------------------------------------------------------


def test_dc_b1_foreign_usd_dividend_allowed_non_usd_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _alpaca_env(monkeypatch)
    session = date(2026, 8, 10)
    pay = session + timedelta(days=14)
    now_utc = session_close(session) + timedelta(minutes=20)
    usd_foreign_row = {
        "id": "ca-tsm-usd",
        "symbol": "TSM",
        "ex_date": session.isoformat(),
        "payable_date": pay.isoformat(),
        "rate": 0.62,
        "foreign": True,
        "currency": "USD",
    }
    envelope = {"corporate_actions": {"cash_dividends": [usd_foreign_row]}, "next_page_token": None}
    src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=envelope),
        payment_terms_fetcher=lambda *_a, **_kw: envelope,
    )
    actions = src.get_corporate_actions(["tsm"], session)
    assert len(actions) == 1
    assert actions[0].ticker == "TSM"
    assert actions[0].cash_per_share == Decimal("0.62")
    assert actions[0].payment_date == pay

    unpaid = replace(actions[0], payment_date=None, payment_source="", payment_reference="", payment_observed_at=None)
    enriched = src.enrich_dividend_payment_terms([unpaid], session=session)
    assert len(enriched) == 1 and enriched[0].payment_date == pay

    # Non-USD foreign dividend still fails closed in get_corporate_actions and is ignored in enrichment.
    non_usd_row = {**usd_foreign_row, "id": "ca-tsm-twd", "currency": "TWD"}
    bad_env = {"corporate_actions": {"cash_dividends": [non_usd_row]}, "next_page_token": None}
    bad_src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=bad_env),
        payment_terms_fetcher=lambda *_a, **_kw: bad_env,
    )
    with pytest.raises(CorporateActionValidationError, match="non-USD cash dividend unsupported"):
        bad_src.get_corporate_actions(["TSM"], session)
    assert bad_src.enrich_dividend_payment_terms([unpaid], session=session)[0].payment_date is None


# ---------------------------------------------------------------------------
# DC-B2: Same-day regular + special USD dividends aggregated (get + enrich)
# ---------------------------------------------------------------------------


def test_dc_b2_same_day_regular_and_special_usd_dividends_aggregated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _alpaca_env(monkeypatch)
    session = date(2026, 8, 10)
    pay = session + timedelta(days=12)
    now_utc = session_close(session) + timedelta(minutes=20)
    regular = {
        "id": "ca-reg",
        "symbol": "COST",
        "ex_date": session.isoformat(),
        "payable_date": pay.isoformat(),
        "rate": 1.16,
        "special": False,
        "foreign": False,
        "currency": "USD",
    }
    special = {
        "id": "ca-spec",
        "symbol": "COST",
        "ex_date": session.isoformat(),
        "payable_date": pay.isoformat(),
        "rate": 15.00,
        "special": True,
        "foreign": False,
        "currency": "USD",
    }
    env_same = {"corporate_actions": {"cash_dividends": [regular, special]}, "next_page_token": None}
    src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=env_same),
        payment_terms_fetcher=lambda *_a, **_kw: env_same,
    )
    actions = src.get_corporate_actions(["COST"], session)
    assert len(actions) == 1
    assert actions[0].cash_per_share == Decimal("16.16")
    assert actions[0].payment_date == pay

    unpaid = replace(actions[0], payment_date=None, payment_source="", payment_reference="", payment_observed_at=None)
    enriched = src.enrich_dividend_payment_terms([unpaid], session=session)
    assert len(enriched) == 1 and enriched[0].payment_date == pay

    # Ambiguous payable_dates across regular & special -> rate still aggregated, payment_date withheld.
    special_diff_pay = {**special, "payable_date": (pay + timedelta(days=3)).isoformat()}
    env_diff = {"corporate_actions": {"cash_dividends": [regular, special_diff_pay]}, "next_page_token": None}
    src_diff = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=env_diff),
        payment_terms_fetcher=lambda *_a, **_kw: env_diff,
    )
    act_diff = src_diff.get_corporate_actions(["COST"], session)
    assert len(act_diff) == 1
    assert act_diff[0].cash_per_share == Decimal("16.16")
    assert act_diff[0].payment_date is None
    assert src_diff.enrich_dividend_payment_terms([unpaid], session=session)[0].payment_date is None


# ---------------------------------------------------------------------------
# DC-B3: G3 skipped benchmark session chains cleanly without resetting to 100.00
# ---------------------------------------------------------------------------


def test_dc_b3_skipped_benchmark_session_chains_without_reset_to_100(tmp_path: Path) -> None:
    s0 = date(2026, 8, 3)
    s_prev = previous_session(s0)
    s1 = next_session(s0)
    s2 = next_session(s1)
    bench_closes = {
        ("SPY", s_prev): Decimal("500"),
        ("SPY", s0): Decimal("500"),
        ("SPY", s1): Decimal("510"),
        ("SPY", s2): Decimal("550"),  # +10% from s0 -> index should chain 100 -> 110!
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

    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY",)),
    )
    ledger = PortfolioLedger(tmp_path / "bench.sqlite3", "horizon_30d_size_50k", Decimal("50000"))
    try:
        ex = SessionExecutor(ledger, cfg)
        # s0: seeds SPY benchmark at index 100.00
        r0 = ex.execute_open_and_mark(s0, "ep-b3", _BenchSource(set()), {}, session_close(s0) + timedelta(minutes=20))
        assert r0.valid
        obs0 = ledger.latest_benchmark_observations_before(s1, "ep-b3", ("SPY",))
        assert obs0["SPY"].session == s0 and obs0["SPY"].close == Decimal("100.00")

        # s1: benchmark fetch fails -> G3 skips benchmark observation while P0 succeeds
        r1 = ex.execute_open_and_mark(s1, "ep-b3", _BenchSource({s1}), {}, session_close(s1) + timedelta(minutes=20))
        assert r1.valid
        # Anchor before s2 is STILL s0 (s1 had no observation)
        obs_before_s2 = ledger.latest_benchmark_observations_before(s2, "ep-b3", ("SPY",))
        assert obs_before_s2["SPY"].session == s0

        # s2: chains from s0 (last_session) -> s2 in one same-vintage fetch: 100 * 550 / 500 = 110.00!
        r2 = ex.execute_open_and_mark(s2, "ep-b3", _BenchSource(set()), {}, session_close(s2) + timedelta(minutes=20))
        assert r2.valid
        obs_after_s2 = ledger.latest_benchmark_observations_before(next_session(s2), "ep-b3", ("SPY",))
        assert obs_after_s2["SPY"].session == s2
        assert obs_after_s2["SPY"].close == Decimal("110.0000")
        assert obs_after_s2["SPY"].valid is True
        # Confirm paired_adjusted_closes honored prior_sessions={SPY: s0}
        assert (s0, s2) in fetch_ranges
        pairs = paired_adjusted_closes(
            {k: AdjustedClose(k[0], k[1], v, "alpaca", session_close(s2), "all") for k, v in bench_closes.items()},
            ("SPY",),
            s2,
            prior_sessions={"SPY": s0},
        )
        assert ("SPY", s2) in pairs
        assert pairs[("SPY", s2)].previous_session == s0 and pairs[("SPY", s2)].previous_close == Decimal("500")
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# DC-B4: EnrichmentSource.fetch_profile Finnhub deadline >= 75s
# ---------------------------------------------------------------------------


def test_dc_b4_enrichment_finnhub_deadline_at_least_75s(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_remaining: list[float] = []

    def _fake_request(provider, method, url, **kwargs):
        dl = current_provider_deadline("finnhub")
        assert dl is not None
        seen_remaining.append(dl - time.monotonic())
        return httpx.Response(
            200,
            json={"ticker": "AAPL", "name": "Apple Inc.", "finnhubIndustry": "Technology", "marketCapitalization": 3000000, "currency": "USD"},
        )

    monkeypatch.setattr("tradingagents.strategies.data_sources.enrichment_source.provider_request", _fake_request)
    src = EnrichmentSource(api_key="fh-test-key")
    # Without outer budget -> >= 70s remaining (75.0s default)
    prof = src.fetch_profile("AAPL")
    assert prof["market_cap"] == pytest.approx(3.0e12)
    assert seen_remaining[-1] >= 70.0

    # With wide outer finnhub budget (180s) -> subbudget is 75s (still >= 70s)
    with provider_budget("finnhub", time.monotonic() + 180.0):
        src.fetch_profile("AAPL")
    assert 70.0 <= seen_remaining[-1] <= 76.0

    # With tighter outer enrichment budget (12s) -> capped cleanly by tighter outer deadline
    with provider_budget("enrichment", time.monotonic() + 12.0):
        src.fetch_profile("AAPL")
    assert seen_remaining[-1] <= 12.5


# ---------------------------------------------------------------------------
# DC-B5: Future row ex_date=None on process_date != session skipped; due_bill_redemption_date honored
# ---------------------------------------------------------------------------


def test_dc_b5_future_none_ex_date_skipped_and_due_bill_redemption_honored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _alpaca_env(monkeypatch)
    session = date(2026, 8, 10)
    now_utc = session_close(session) + timedelta(minutes=20)
    future_pending = {
        "id": "ca-future-null-ex",
        "symbol": "AAPL",
        "ex_date": None,
        "process_date": (session + timedelta(days=5)).isoformat(),
        "payable_date": (session + timedelta(days=15)).isoformat(),
        "rate": 0.25,
        "currency": "USD",
    }
    today_due_bill = {
        "id": "ca-today-duebill",
        "symbol": "AAPL",
        "ex_date": session.isoformat(),
        "process_date": session.isoformat(),
        "payable_date": (session + timedelta(days=10)).isoformat(),
        "due_bill_redemption_date": (session + timedelta(days=2)).isoformat(),
        "rate": 0.50,
        "currency": "USD",
    }
    env = {"corporate_actions": {"cash_dividends": [future_pending, today_due_bill]}, "next_page_token": None}
    src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=env),
        payment_terms_fetcher=lambda *_a, **_kw: env,
    )
    actions = src.get_corporate_actions(["AAPL"], session)
    assert len(actions) == 1
    assert actions[0].cash_per_share == Decimal("0.50")
    assert actions[0].payment_date is None

    # Same-session ex_date=None (process_date == session) still fails closed!
    bad_today = {**future_pending, "process_date": session.isoformat()}
    bad_src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(
            200, json={"corporate_actions": {"cash_dividends": [bad_today]}, "next_page_token": None}
        ),
    )
    with pytest.raises(CorporateActionValidationError, match="ex_date"):
        bad_src.get_corporate_actions(["AAPL"], session)


# ---------------------------------------------------------------------------
# DC-M6/M7/M8/M9/M10: USASpending 1/2, profile normalization, non_causal cap,
# CLI 1-shot retry run_history once, and 1/3 reverse split invariants
# ---------------------------------------------------------------------------


def test_dc_m6_usaspending_partial_lookup_failure_isolated_in_both_layers() -> None:
    class _CList(list):
        def __init__(self, items, coverage):
            super().__init__(items)
            self.coverage = coverage

    partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            "complete": False,
            "unresolved": 1,
            "lookup_failures": 1,
            "detail_lookups_performed": 2,
            "identity_mismatches": 0,
            "detail_lookups_skipped": 0,
        },
    }
    all_failed_cov = {
        **partial_cov,
        "issuer_attribution": {**partial_cov["issuer_attribution"], "lookup_failures": 2, "unresolved": 2},
    }

    class _StubUSA(USASpendingSource):
        def __init__(self, cov):
            super().__init__()
            self._cov = cov

        def get_recent_large_contracts(self, **_kw):
            return _CList([{"award_id": "A1", "amount": 50_000_000.0}], self._cov)

    svc_partial = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: _StubUSA(partial_cov) if n == "usaspending" else None))
    p_ok = svc_partial.fetch_usaspending_data("2026-08-10")
    assert "error" not in p_ok and p_ok["coverage"]["issuer_attribution"]["lookup_failures"] == 1

    res_partial = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=[],
        session=date(2026, 8, 10),
        base_provider_errors={},
        admission_manifest={"scope_exclusions": {"lookup_failed": 1}},
        usaspending_coverage=partial_cov,
    )
    assert res_partial.blocking_provider_errors == {}
    assert "lookup_failed" in res_partial.non_actionable_reasons

    # 2/2 all-failed fails closed in BOTH DataAcquisitionService and staging_core
    svc_fail = DataAcquisitionService({}, registry=SimpleNamespace(get=lambda n: _StubUSA(all_failed_cov) if n == "usaspending" else None))
    p_fail = svc_fail.fetch_usaspending_data("2026-08-10")
    assert p_fail.get("error") and p_fail["_coverage"]["status"] == "partial"

    res_fail = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=[],
        session=date(2026, 8, 10),
        base_provider_errors={},
        admission_manifest={"scope_exclusions": {"lookup_failed": 2}},
        usaspending_coverage=all_failed_cov,
    )
    assert res_fail.blocking_provider_errors == {"analysis": "required_evidence_unavailable"}


def test_dc_m7_normalize_profile_non_usd_mcap_none_and_blank_industry_keeps_usd_mcap() -> None:
    fx = _normalize_profile(
        "TSM",
        {"ticker": "TSM", "name": "TSMC", "finnhubIndustry": "Semiconductors", "marketCapitalization": 25000000, "currency": "TWD"},
    )
    assert fx["market_cap"] is None and fx["sector"] == "Semiconductors"

    blank_ind = _normalize_profile(
        "KTOS",
        {"ticker": "KTOS", "name": "Kratos Defense", "finnhubIndustry": "", "marketCapitalization": 5000, "currency": "USD"},
    )
    assert blank_ind["market_cap"] == pytest.approx(5.0e9)
    assert blank_ind["sector"] == "Unknown" and blank_ind["industry"] == ""


def test_dc_m8_post_open_non_causal_market_cap_fails_closed_not_skipped(tmp_path: Path) -> None:
    session = date(2026, 8, 10)
    late_now = session_open(next_session(session)) + timedelta(minutes=10)
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized", min_award_amount=10_000_000.0),
    )
    uei, meta = next(iter(load_govt_contracts_crosswalk()["verified_uei_issuers"].items()))
    tk = meta["ticker"]
    contracts = [
        {
            "award_id": "AWD-M8",
            "award_key": "k-m8",
            "amount": 50_000_000.0,
            "base_obligation_date": session.isoformat(),
            "observed_at": f"{session.isoformat()}T18:00:00Z",
            "award_scope": "new_awards_only",
            "amount_basis": "cumulative_award_obligations",
            "recipient_name": meta["issuer_name"],
            "recipient_uei": uei,
            "recipient_identity_status": "native_award_verified",
        }
    ]

    class _StubEnr:
        name = "enrichment"
        def is_available(self) -> bool: return True
        def fetch_profiles(self, tickers):
            return {"profiles": {t: {"market_cap": 500_000_000.0, "sector": "Industrials"} for t in tickers}}

    reg = DataSourceRegistry()
    reg.register(_StubEnr())
    runner = DailyRunner(
        [CohortConfig("horizon_3m_size_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False)],
        cfg,
        generation_id="gen_m8",
        generation_commit="a" * 40,
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(cfg, registry=reg),
        strategies=[GovtContractsStrategy()],
    )
    try:
        runner._epoch_id = "ep-m8"
        shared = {"usaspending": {"data": {"contracts": contracts}}}
        _, errs = runner._prefetch_govt_market_caps(
            session.isoformat(), session, late_now, shared, (), time.monotonic() + 60.0
        )
        assert errs == {tk: {"status": "non_causal", "reason_code": "non_causal_market_cap"}}
        iso: list[Any] = []
        sigs, _, health = runner._screen_for_horizon(
            shared, session.isoformat(), "3m", govt_profile_errors=errs, isolated_faults_out=iso
        )
        assert all(s["journal_only"] is True for s in sigs) and iso == []
        assert health[0].status == "data_failure"
        assert health[0].evidence["provider_errors"] == {"market_cap": "non_causal_market_cap"}
    finally:
        runner.close()


def test_dc_m9_cli_retry_writes_run_history_once_with_retried_flag_and_300s_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "m9 retry test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    attempts, sleeps = [0], []

    class _RetryRunner:
        def __init__(self, *_a, **_kw) -> None: pass
        def __enter__(self): return self
        def __exit__(self, *_a): pass
        def run_daily(self, trading_date: str):
            attempts[0] += 1
            staged_limit = 10 if attempts[0] == 1 else 16
            db = GenerationDB(state_dir / GENERATION_DB_FILENAME)
            with db.transaction(immediate=True) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) "
                    "VALUES ('ep1', 'gen_001', 3, 'open', ?, NULL, '{}')",
                    (trading_date,),
                )
                for idx, cid in enumerate(CANONICAL_COHORTS):
                    conn.execute(
                        "INSERT OR REPLACE INTO session_runs (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at) "
                        "VALUES (?, ?, ?, 1, '', ?, ?)",
                        (f"sr:{cid}", cid, trading_date, trading_date, trading_date),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO account_snapshots "
                        "(snapshot_id, cohort_id, epoch_id, session, valuation_at, cash, long_market_value, short_liability, "
                        "gross_exposure, net_exposure, margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity, "
                        "slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost, dividend_cash, net_equity, "
                        "high_water_mark, valid, invalid_reason) "
                        "VALUES (?, ?, 'ep1', ?, ?, '10000', '0', '0', '0', '0', '0', '10000', '0', '0', '10000', "
                        "'0', '0', '0', '0', '0', '0', '10000', '10000', 1, '')",
                        (f"snap:{cid}", cid, trading_date, trading_date),
                    )
                    if idx < staged_limit:
                        h = cid.split("_")[1]
                        conn.execute(
                            "INSERT OR REPLACE INTO staging_runs (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest) "
                            "VALUES (?, ?, ?, 'ep1', ?, ?, '')",
                            (f"st:{cid}", cid, trading_date, f"foundation-{h}", trading_date),
                        )
            return {}

    monkeypatch.setattr(cli, "DailyRunner", _RetryRunner)
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))
    rc = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14", "--incomplete-retry-delay-s", "999"])
    assert rc == 0 and attempts[0] == 2
    assert sleeps == [300.0]
    updated = GenerationManager(repo).get_generation("gen_001")
    assert updated is not None and len(updated.run_history) == 1
    assert updated.run_history[0]["retried"] is True


def test_dc_m10_one_third_reverse_split_partially_closed_lot_zero_invariant_violations(tmp_path: Path) -> None:
    s0 = date(2026, 8, 3)
    s1 = next_session(s0)
    s2 = next_session(s1)
    db_path = tmp_path / GENERATION_DB_FILENAME
    cohort_id = "horizon_30d_size_50k"
    ledger = PortfolioLedger(db_path, cohort_id, Decimal("50000"))
    try:
        with ledger.db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) "
                "VALUES ('ep-m10', 'gen_m10', 3, 'open', ?, NULL, '{}')",
                (s0.isoformat(),),
            )
        # Day 0: buy 10 shares at $30 -> sell 4 shares at $30 (partially closed lot: open_qty=6, initial_qty=10)
        zero_cost = PaperCostModel({"slippage_bps": 0, "commission_per_fill": 0, "other_fee_per_fill": 0})
        bridge = ExecutionBridge(
            {"execution": {"mode": "paper"}, "autoresearch": {"total_capital": 50000, "risk_gate": {"min_position_value": 1, "max_position_pct": 1.0}}},
            ledger=ledger,
        )
        sig = SignalRecord(
            "sig-1", "ep-m10", "foundation-30d", "ek-1", "earnings_call", "RVSP", "long",
            session_close(s0) - timedelta(days=3), session_close(s0) - timedelta(days=3), previous_session(s0), Decimal("30"), session_close(s0) - timedelta(days=3), "ev-1",
        )
        ledger.record_signal(sig)
        buy_i = OrderIntent("int-buy", ("sig-1",), cohort_id, "buy", 10, sig.decision_at, s0, "next_session_open", "pending", None, None)
        ledger.stage_intent(buy_i)
        assert bridge.execute_due_intent(buy_i, _mk_bar("RVSP", s0, "30", session_close(s0) + timedelta(minutes=20)), ledger.account_state(), {"processing_at": session_close(s0) + timedelta(minutes=25)}, zero_cost).status == "filled"
        lot_id = str(ledger.connection.execute("SELECT lot_id FROM lots WHERE open_qty > 0").fetchone()[0])
        sell_i = OrderIntent("int-sell", ("sig-1",), cohort_id, "sell", 4, session_close(s0), s1, "next_session_open", "pending", None, None)
        ledger.stage_exit_intent(sell_i, ((lot_id, 4),))
        assert bridge.execute_due_intent(sell_i, _mk_bar("RVSP", s1, "30", session_close(s1) + timedelta(minutes=20)), ledger.account_state(), {"processing_at": session_close(s1) + timedelta(minutes=25)}, zero_cost).status == "filled"

        # Day 2: 1-for-3 reverse split (ratio = 1/3) on remaining 6 open shares -> 2 open shares @ $90!
        split_ratio = Decimal("1") / Decimal("3")
        split_act = CorporateAction("ca-rev3", "RVSP", s2, "split", split_ratio, None, "alpaca", session_close(s2), True)
        ledger.apply_corporate_actions(s2, [split_act], session_close(s2))
        ledger.record_marks(s2, {"RVSP": _mk_bar("RVSP", s2, "90", session_close(s2))}, session_close(s2), persist_all=True)
        ledger.snapshot_account(s2, "ep-m10", session_close(s2))
        ledger.record_session_complete(s2, session_close(s2))

        with ledger.db.connect(readonly=True) as ro_conn:
            violations = check_session_invariants(
                ro_conn, session=s2.isoformat(), epoch_id="ep-m10", cohorts=[cohort_id], strict_ledger=True
            )
        assert violations == [], f"Unexpected 1/3 reverse split violations: {violations}"
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# ST-B1: Empty HTTP 200 SIP without healthy peer & partial Finnhub timeout -> provider_outage
# ---------------------------------------------------------------------------


def test_st_b1_empty_sip_without_peer_and_partial_profile_timeout_are_outages(tmp_path: Path) -> None:
    session = date(2026, 8, 10)
    # 1) Empty HTTP 200 SIP (provider_outage=False, closes={}, no valid peer) -> _StagingOutageAbort, NOT skipped_events!
    runner = DailyRunner(
        [CohortConfig("horizon_3m_size_50k", str(tmp_path / "sip"), "3m", "50k", use_llm=False)],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_stb1",
        generation_commit="a" * 40,
        state_dir=tmp_path / "sip",
        price_source=SimpleNamespace(
            fetch_close_history=lambda tks, *_a, **_kw: CloseHistoryResult(closes={}, missing=tuple(tks), provider_outage=False)
        ),
        strategies=[],
    )
    try:
        skipped: list[Any] = []
        with pytest.raises(_StagingOutageAbort):
            runner._run_phase3b_candidate_volatility(
                session,
                session_close(session) + timedelta(minutes=20),
                {"yfinance": {"prices": {}}},
                {"3m": ([{"ticker": "UI", "strategy": "earnings_call", "metadata": {"year": 2026, "quarter": 2}}], {}, ())},
                lambda *_a, **_kw: None,
                lambda tk: skipped.append(tk),
            )
        assert skipped == []
    finally:
        runner.close()

    # 2) Partial Finnhub/enrichment profile timeout -> severity="provider_outage", NOT isolated/skipped_events!
    cw = load_govt_contracts_crosswalk()["verified_uei_issuers"]
    pairs: list[tuple[str, dict[str, Any]]] = []
    seen_tk: set[str] = set()
    for uei, meta in cw.items():
        if meta["ticker"] not in seen_tk:
            seen_tk.add(meta["ticker"])
            pairs.append((uei, meta))
        if len(pairs) == 2:
            break
    (uei1, meta1), (uei2, meta2) = pairs
    tk1, tk2 = meta1["ticker"], meta2["ticker"]
    contracts = [
        {
            "award_id": f"AWD-TO-{i}", "award_key": f"k-to-{i}", "amount": 60_000_000.0,
            "base_obligation_date": session.isoformat(), "observed_at": f"{session.isoformat()}T14:00:00Z",
            "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
            "recipient_name": m["issuer_name"], "recipient_uei": u, "recipient_identity_status": "native_award_verified",
        }
        for i, (u, m) in enumerate(((uei1, meta1), (uei2, meta2)))
    ]
    pop = GovtContractsStrategy().screen(
        {
            "usaspending": {"data": {"contracts": contracts}},
            "market_caps": {tk1: {"market_cap": 1_000_000_000.0, "as_of_date": session.isoformat()}},
        },
        session.isoformat(),
        {"scoring_mode": "cap_normalized", "analysis_budget": 3},
    )
    cont = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=pop,
        session=session,
        base_provider_errors={},
        admission_manifest=pop.admission_manifest,
        govt_profile_errors={tk2: {"status": "unavailable", "reason_code": "timeout"}},
    )
    assert any(
        f.ticker == tk2 and f.severity == "provider_outage" and f.reason_code == "provider_error" and "timeout" in f.detail
        for f in cont.isolated_faults
    )
    assert not any(f.ticker == tk2 and f.severity == "isolated" for f in cont.isolated_faults)


# ---------------------------------------------------------------------------
# ST-B2: unclassified_strategy_silence commits stops, outcome="failed",
# and EpochManager sets boundary_reason="prior_epoch_invalid"
# ---------------------------------------------------------------------------


def test_st_b2_unclassified_strategy_silence_stops_failed_report_and_epoch_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = SyntheticMarket.generate(seed=2026, session_count=4, start_date=DEFAULT_START_DATE)
    gen_cfg = build_soak_generation_config("matrix")
    cfg_path = tmp_path / "gen-config.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")
    clock = VirtualClock()
    clock.advance_to_session(market.sessions[0])
    with clock.patch():
        gen_info = GenerationManager(tmp_path).start_generation(
            "st-b2 silence test", config_file=cfg_path, git_commit="b" * 40, git_branch="test"
        )
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME
    cohorts = build_cohorts_for_config(gen_cfg, state_dir=state_dir, use_llm=False)[:2]
    sched = FaultSchedule()
    ps = VirtualPriceSource(market, clock, sched)
    da = VirtualDataAcquisition(gen_cfg, market, clock, sched, use_llm=False, price_source=ps)
    runner = DailyRunner(
        cohorts, gen_cfg, generation_id=gen_info.gen_id, generation_commit=gen_info.git_commit,
        state_dir=state_dir, price_source=ps, data_acquisition=da,
    )
    try:
        with clock.patch():
            # Day 0 + Day 1: open a real position so protective stops are needed on Day 2
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[0].isoformat()).values())
            clock.advance_to_session(market.sessions[1])
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[1].isoformat()).values())

            # Day 2: trigger unclassified_strategy_silence while all held open lots drop -7%
            day2 = market.sessions[2]
            clock.advance_to_session(day2)
            open_tickers = {
                str(pos["ticker"]) for book in runner.cohorts for pos in book.ledger.open_positions()
            }
            assert open_tickers, "Expected at least one open position by Day 2"
            for tk in open_tickers:
                bar = market.bars[(tk, day2)]
                dip = (bar.open * Decimal("0.92")).quantize(Decimal("0.01"))
                market.bars[(tk, day2)] = replace(bar, close=dip, low=min(bar.low, dip), adj_close=dip)

            orig_p2 = runner._run_phase2_screening
            monkeypatch.setattr(
                runner,
                "_run_phase2_screening",
                lambda *a, **kw: {**orig_p2(*a, **kw), "unclassified_silence": True},
            )
            res2 = runner.run_daily(day2.isoformat())
            assert all(r["execution_valid"] is True and r["staging_valid"] is False for r in res2.values())

            # Protective stops committed, epoch invalidated, operational_report derives outcome="failed"
            epoch = runner.generation_db.load_epoch(runner._epoch_id)
            assert epoch is not None and epoch.status == "invalid" and epoch.end_session == day2
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                exits = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE eligible_session = ? AND side = 'sell' AND status = 'pending'",
                        (market.sessions[3].isoformat(),),
                    ).fetchone()[0]
                )
                assert exits >= len(cohorts)
            finally:
                conn.close()

            rep = build_operational_report(
                tmp_path, gen_info.gen_id, day2.isoformat(), expected_cohorts=tuple(c.name for c in cohorts)
            )
            assert rep["outcome"] == "failed"

            # Next EpochManager.ensure_epoch with unchanged context sets boundary_reason="prior_epoch_invalid"
            mgr = EpochManager(runner.generation_db)
            next_ep = mgr.ensure_epoch(runner._metric_epoch_context, market.sessions[3])
            assert next_ep.epoch_id != epoch.epoch_id
            assert next_ep.status == "open"
            assert next_ep.boundary_reason == "prior_epoch_invalid"
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# ST-B3: govt_contracts systemic conflicting_recipient_issuer / lookup_skipped
# fails closed even when >= 3 listed awards fill budget=3
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kind", ["conflicting_recipient_issuer", "lookup_skipped"])
def test_st_b3_govt_contracts_systemic_fault_fails_closed_when_budget_3_full(
    tmp_path: Path, bad_kind: str
) -> None:
    session = date(2026, 8, 10)
    cw = load_govt_contracts_crosswalk()["verified_uei_issuers"]
    seen_tk: set[str] = set()
    listed_rows: list[dict[str, Any]] = []
    caps: dict[str, dict[str, Any]] = {}
    for uei, meta in cw.items():
        if meta["ticker"] in seen_tk:
            continue
        seen_tk.add(meta["ticker"])
        idx = len(listed_rows)
        listed_rows.append(
            {
                "award_id": f"AWD-LIST-{idx}",
                "award_key": f"k-list-{idx}",
                "amount": float(100_000_000 - idx * 5_000_000),
                "base_obligation_date": session.isoformat(),
                "observed_at": f"{session.isoformat()}T14:00:00Z",
                "award_scope": "new_awards_only",
                "amount_basis": "cumulative_award_obligations",
                "recipient_name": meta["issuer_name"],
                "recipient_uei": uei,
                "recipient_identity_status": "native_award_verified",
            }
        )
        caps[meta["ticker"]] = {"market_cap": 1_000_000_000.0, "as_of_date": session.isoformat()}
        if len(listed_rows) == 4:
            break

    # Add a smaller award with a systemic fault that falls BELOW the top-3 budget cutoff!
    if bad_kind == "conflicting_recipient_issuer":
        bad_row = {
            **listed_rows[0],
            "award_id": "AWD-BAD-CONF",
            "award_key": "k-bad-conf",
            "amount": 20_000_000.0,
            "parent_recipient_uei": listed_rows[1]["recipient_uei"],
        }
        cov = {
            "mode": "exhaustive_window",
            "complete": True,
            "issuer_attribution": {"complete": False, "unresolved": 1, "lookup_failures": 0},
        }
    else:
        bad_row = {
            **listed_rows[0],
            "award_id": "AWD-BAD-SKIP",
            "award_key": "k-bad-skip",
            "amount": 20_000_000.0,
            "recipient_uei": "ZZZZZZZZZZZZ",
            "recipient_name": "SKIPPED CONTRACTOR LLC",
            "recipient_identity_status": "lookup_skipped",
        }
        cov = {
            "mode": "exhaustive_window",
            "complete": True,
            "issuer_attribution": {"complete": False, "unresolved": 1, "lookup_failures": 0, "detail_lookups_skipped": 1},
        }

    all_rows = [*listed_rows, bad_row]
    strat = GovtContractsStrategy()
    pop = strat.screen(
        {"usaspending": {"data": {"contracts": all_rows}, "coverage": cov}, "market_caps": caps},
        session.isoformat(),
        {"scoring_mode": "cap_normalized", "analysis_budget": 3},
    )
    assert pop.admission_manifest["scope_exclusions"][bad_kind] == 1
    cont = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=pop,
        session=session,
        base_provider_errors={},
        admission_manifest=pop.admission_manifest,
        usaspending_coverage=cov,
    )
    assert cont.blocking_provider_errors == {"analysis": "required_evidence_unavailable"}


# ---------------------------------------------------------------------------
# ST-B4: TX 1 ticker_quarantines abort durably invalidates session, cancels due intents, outcome="failed"
# ---------------------------------------------------------------------------


def test_st_b4_tx1_ticker_quarantine_abort_invalidates_cancels_due_and_fails_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = SyntheticMarket.generate(seed=2026, session_count=3, start_date=DEFAULT_START_DATE)
    gen_cfg = build_soak_generation_config("matrix")
    cfg_path = tmp_path / "gen-config.json"
    cfg_path.write_text(gen_cfg.canonical_json() + "\n", encoding="utf-8")
    clock = VirtualClock()
    clock.advance_to_session(market.sessions[0])
    with clock.patch():
        gen_info = GenerationManager(tmp_path).start_generation(
            "st-b4 tx1 abort test", config_file=cfg_path, git_commit="c" * 40, git_branch="test"
        )
    state_dir = Path(gen_info.state_dir)
    db_path = state_dir / GENERATION_DB_FILENAME
    cohorts = build_cohorts_for_config(gen_cfg, state_dir=state_dir, use_llm=False)[:2]
    sched = FaultSchedule()
    ps = VirtualPriceSource(market, clock, sched)
    da = VirtualDataAcquisition(gen_cfg, market, clock, sched, use_llm=False, price_source=ps)
    runner = DailyRunner(
        cohorts, gen_cfg, generation_id=gen_info.gen_id, generation_commit=gen_info.git_commit,
        state_dir=state_dir, price_source=ps, data_acquisition=da,
    )
    try:
        with clock.patch():
            # Day 0: stage a due intent for Day 1
            assert all(r["staging_valid"] for r in runner.run_daily(market.sessions[0].isoformat()).values())
            day1 = market.sessions[1]
            clock.advance_to_session(day1)

            # Force a non-market-data TX 1 abort (ticker_quarantines failure) on second cohort
            target_book = runner.cohorts[1]
            monkeypatch.setattr(
                target_book.executor,
                "execute_open_and_mark",
                lambda *_a, **_kw: SimpleNamespace(
                    valid=False,
                    snapshot=None,
                    invalid_reason="ticker_quarantines: non-recoverable P0 quarantine",
                    error=RuntimeError("ticker_quarantines"),
                ),
            )
            res1 = runner.run_daily(day1.isoformat())
            assert all(r["execution_valid"] is False and r["staging_valid"] is False for r in res1.values())

            epoch = runner.generation_db.load_epoch(runner._epoch_id)
            assert epoch is not None and epoch.status == "invalid"
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                pending_due = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM order_intents WHERE eligible_session = ? AND status = 'pending'",
                        (day1.isoformat(),),
                    ).fetchone()[0]
                )
                assert pending_due == 0, "All due intents for Day 1 must be cancelled on TX 1 abort"
                invalid_runs = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM session_runs WHERE session = ? AND valid = 0",
                        (day1.isoformat(),),
                    ).fetchone()[0]
                )
                assert invalid_runs == len(cohorts)
            finally:
                conn.close()

            rep = build_operational_report(
                tmp_path, gen_info.gen_id, day1.isoformat(), expected_cohorts=tuple(c.name for c in cohorts)
            )
            assert rep["outcome"] == "failed"
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# IR-B1 / IR-B2 / IR-B3 / IR-M1 / IR-M2: Sizing, Short BP, Exact-Cent Cost Parity,
# Cash Reserve, and Directional T+1 Open Trim Gap
# ---------------------------------------------------------------------------


def test_ir_b1_b2_b3_m1_m2_sizing_short_bp_cost_parity_reserve_and_gap(tmp_path: Path) -> None:
    friday, monday = date(2026, 7, 31), date(2026, 8, 3)
    dec_at = session_close(friday)
    exec_at = session_close(monday) + timedelta(minutes=20)
    cost_model = PaperCostModel()

    # --- IR-B3: exact Decimal parity on px=33.34, qty=1 (zero negative buying_power!) ---
    px = Decimal("33.34")
    est = cost_model.estimate_entry_cost(1, px, "buy")
    expected_fill = px * (Decimal("1") + cost_model.slippage_bps / Decimal("10000"))
    assert est == abs(expected_fill - px) * 1

    l_b3 = PortfolioLedger(tmp_path / "b3.db", "c_b3", px + est)
    try:
        sig = SignalRecord("s-b3", "ep", "pol", "ek-b3", "earnings_call", "TINY", "long", dec_at, dec_at, friday, px, dec_at, "ev-b3")
        l_b3.record_signal(sig)
        bridge_b3 = ExecutionBridge({"execution": {"mode": "paper"}, "autoresearch": {"total_capital": float(px + est), "risk_gate": {"min_position_value": 1, "max_position_pct": 1.0}}}, ledger=l_b3)
        intent_b3 = bridge_b3.stage_intent(
            TradeRecommendation("TINY", "long", 1.0, 0.9, "exact", ["earnings_call"]),
            (sig,),
            l_b3.account_state(),
            dec_at,
            monday,
            approved_qty=1,
        )
        fill_res = bridge_b3.execute_due_intent(intent_b3, _mk_bar("TINY", monday, "33.34", exec_at), l_b3.account_state(), {"processing_at": exec_at}, cost_model)
        assert fill_res.status == "filled"
        acct_after = l_b3.account_state()
        assert acct_after.cash >= Decimal("0") and acct_after.buying_power >= Decimal("0")
        assert acct_after.buying_power == Decimal("0")
    finally:
        l_b3.close()

    # --- IR-B1: multi-order tight-BP BUY never over-stages above staged_cap_notional ---
    p_cfg = PortfolioPolicyConfig(
        profile_name="10k", version="portfolio_policy_v1",
        max_positions=8, max_position_pct=0.25, max_sector_exposure_pct=1.0,
        max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0,
        short_eligible=False, max_short_exposure_pct=0.0, max_single_short_pct=0.0,
        max_correlated_shorts=0, cash_reserve_pct=0.0, margin_cash_buffer_pct=0.0,
        volatility_lookback_sessions=60, annualized_volatility_floor=0.15, max_open_chase_pct=0.05,
    )
    policy = PortfolioPolicy()
    recs = [
        TradeRecommendation("AAA", "long", 0.25, 0.9, "r1", ["earnings_call"]),
        TradeRecommendation("BBB", "long", 0.25, 0.9, "r2", ["earnings_call"]),
    ]
    ctx_tight = build_portfolio_risk_context(
        portfolio_value=10000.0, cash=3000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"AAA": 0.15, "BBB": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=p_cfg, require_borrow=False,
        net_equity=Decimal("10000"), buying_power=Decimal("3000"), cash_decimal=Decimal("3000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    approved_recs, decisions = policy.evaluate(
        recs,
        ctx_tight,
        reference_prices={"AAA": Decimal("250"), "BBB": Decimal("250")},
        cost_fn=cost_model.estimate_entry_cost,
    )
    assert len(approved_recs) == 2 and len(decisions) == 2
    sd_a = policy.last_sizing_decisions["AAA"]
    sd_b = policy.last_sizing_decisions["BBB"]
    assert sd_a.approved_qty == 9  # 9 * 250 = 2250 fits; 10 * 250 + slippage exceeds 2500 max_position_pct
    assert sd_b.approved_qty == 2  # remaining BP ~747 -> 2 * 250 = 500 fits; 3 * 250 = 750 > remaining BP
    assert sd_a.approved_qty * Decimal("250") + sd_b.approved_qty * Decimal("250") <= Decimal("3000")

    l_b1 = PortfolioLedger(tmp_path / "b1.db", "c_b1", Decimal("10000"))
    try:
        s_a = SignalRecord("s-a", "ep", "pol", "ek-a", "earnings_call", "AAA", "long", dec_at, dec_at, friday, Decimal("250"), dec_at, "ev-a")
        l_b1.record_signal(s_a)
        bridge_b1 = ExecutionBridge({"execution": {"mode": "paper"}, "autoresearch": {"total_capital": 10000, "risk_gate": {"min_position_value": 100, "max_position_pct": 0.25}}}, ledger=l_b1)
        staged_a = bridge_b1.stage_intent(
            TradeRecommendation("AAA", "long", decisions[0].approved_weight, 0.9, "r1", ["earnings_call"]),
            (s_a,),
            l_b1.account_state(),
            dec_at,
            monday,
            meta={"staged_cap_notional": str(sd_a.max_allowed_notional)},
            approved_qty=sd_a.approved_qty,
        )
        assert staged_a.requested_qty == sd_a.approved_qty
        assert Decimal(staged_a.requested_qty) * Decimal("250") <= sd_a.max_allowed_notional
    finally:
        l_b1.close()

    # --- IR-B2: short stage_intent without approved_qty caps at buying_power / 0.50 ---
    l_b2 = PortfolioLedger(tmp_path / "b2.db", "c_b2", Decimal("10000"))
    try:
        zero_cost = PaperCostModel({"slippage_bps": 0, "commission_per_fill": 0, "other_fee_per_fill": 0})
        bridge_b2 = ExecutionBridge({"execution": {"mode": "paper"}, "autoresearch": {"total_capital": 10000, "risk_gate": {"long_only": False, "min_position_value": 100, "max_position_pct": 0.95}}}, ledger=l_b2)
        # Buy $9,000 of SPY on Friday open -> authoritative net_equity=$10,000, buying_power=$1,000!
        s_hold = SignalRecord("s-hold", "ep", "pol", "ek-hold", "earnings_call", "SPY", "long", dec_at - timedelta(days=2), dec_at - timedelta(days=2), previous_session(friday), Decimal("100"), dec_at - timedelta(days=2), "ev-hold")
        l_b2.record_signal(s_hold)
        hold_i = OrderIntent("int-hold", ("s-hold",), "c_b2", "buy", 90, s_hold.decision_at, friday, "next_session_open", "pending", None, None)
        l_b2.stage_intent(hold_i)
        assert bridge_b2.execute_due_intent(hold_i, _mk_bar("SPY", friday, "100", dec_at + timedelta(minutes=5)), l_b2.account_state(), {"processing_at": dec_at + timedelta(minutes=10)}, zero_cost).status == "filled"
        l_b2.record_marks(friday, {"SPY": _mk_bar("SPY", friday, "100", dec_at + timedelta(minutes=5))}, dec_at + timedelta(minutes=5), persist_all=True)

        s_sh = SignalRecord("s-sh", "ep", "pol", "ek-sh", "supply_chain", "MSFT", "short", dec_at, dec_at, friday, Decimal("100"), dec_at, "ev-sh")
        l_b2.record_signal(s_sh)
        acct_b2 = l_b2.account_state(max_mark_session=friday)
        assert acct_b2.net_equity == Decimal("10000") and acct_b2.buying_power == Decimal("1000")
        # Tight buying_power=1000 with 50% short deposit -> max short notional = 1000 / 0.50 = 2000 -> 20 shares!
        sh_intent = bridge_b2.stage_intent(
            TradeRecommendation("MSFT", "short", 0.30, 0.85, "short", ["supply_chain"]),
            (s_sh,),
            acct_b2,
            dec_at,
            monday,
        )
        assert sh_intent.requested_qty == 20
        assert Decimal(l_b2.intent_meta(sh_intent.intent_id)["staged_cap_notional"]) == Decimal("2000")
    finally:
        l_b2.close()

    # --- IR-M1: buy cash_reserve doesn't double-count entry_cost ---
    cfg_m1 = replace(p_cfg, max_position_pct=0.50, cash_reserve_pct=0.80)
    pol_m1 = PortfolioPolicy()
    # Equity=10000, cash=10000, reserve=8000 -> 2000 free cash.
    # 10 shares @ $199.80 = $1998.00 + 10 bps slippage ($1.998) = $1999.998 <= $2000!
    # Before IR-M1, double-counting entry_cost pushed 1998 + 2*1.998 = 2001.996 > 2000 and trimmed to 9!
    ctx_m1 = build_portfolio_risk_context(
        portfolio_value=10000.0, cash=10000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"CCC": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=cfg_m1, require_borrow=False,
        net_equity=Decimal("10000"), buying_power=Decimal("10000"), cash_decimal=Decimal("10000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    sd_m1 = pol_m1.size_order(
        TradeRecommendation("CCC", "long", 0.20, 0.9, "r", ["earnings_call"]),
        ctx_m1,
        Decimal("199.80"),
        cost_fn=cost_model.estimate_entry_cost,
    )
    assert sd_m1.approved_qty == 10

    # --- IR-M2: T+1 open trim allows favorable -8% gap-down on equity drop, rejects adverse +8% gap-up ---
    cfg_m2 = replace(p_cfg, max_position_pct=0.20, max_open_chase_pct=0.05)
    pol_m2 = PortfolioPolicy()
    # Overnight equity dropped from $10,000 -> $9,000 (max 20% = $1,800).
    # Staged 20 shares @ $100 (staged_cap_notional=$2,000).
    # Favorable -8% gap-down -> open=$92: 20 * 92 = $1,840 > $1,800 -> trims cleanly to 19 shares!
    ctx_m2 = build_portfolio_risk_context(
        portfolio_value=9000.0, cash=9000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"DDD": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=cfg_m2, require_borrow=False,
        net_equity=Decimal("9000"), buying_power=Decimal("9000"), cash_decimal=Decimal("9000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    fav_gap = pol_m2.size_order(
        TradeRecommendation("DDD", "long", 0.20, 0.9, "r", ["earnings_call"]),
        ctx_m2,
        Decimal("92"),
        cost_fn=cost_model.estimate_entry_cost,
        max_qty=20,
        staged_notional=Decimal("1840"),
        adverse_gap_pct=-0.08,
        abs_gap_pct=0.08,
        staged_cap_notional=Decimal("2000"),
    )
    assert fav_gap.approved_qty == 19 and fav_gap.trimmed_at_open is True and not fav_gap.hard_rejected

    # Adverse +8% gap-up -> open=$108: exceeds max_open_chase_pct=5% -> hard rejects!
    adv_gap = pol_m2.size_order(
        TradeRecommendation("DDD", "long", 0.20, 0.9, "r", ["earnings_call"]),
        ctx_m2,
        Decimal("108"),
        cost_fn=cost_model.estimate_entry_cost,
        max_qty=20,
        staged_notional=Decimal("2160"),
        adverse_gap_pct=0.08,
        abs_gap_pct=0.08,
        staged_cap_notional=Decimal("2000"),
    )
    assert adv_gap.approved_qty == 0 and adv_gap.hard_rejected is True and "max_open_chase_pct" in adv_gap.reason
