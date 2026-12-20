"""Targeted regression tests for Wave 4 audit fixes (#127, #128, #129)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.execution.models import MarketBar
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    CorporateActionValidationError,
    YahooActionsBenchmarksSource,
)
from tradingagents.strategies.metrics.epochs import EpochContext, EpochManager
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.earnings_call import (
    EarningsCallStrategy,
    _liquidity_metric,
)
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.operational_report import (
    EXPECTED_COHORTS,
    build_operational_report,
)
from tradingagents.strategies.orchestration.session_executor import (
    SessionExecutor,
    SessionInputAcquisitionError,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

from test_shared_policy_volatility_evidence import SESSION, _history, _run_staging_matrix


_AS_OF = datetime(2026, 7, 31, 22, 0, tzinfo=timezone.utc)
_PRICE_SESSION = date(2026, 7, 31)


# ---------------------------------------------------------------------------
# 1. [BUG-MEDIUM] #128 item 1 — llm_conviction / "score" alignment
# ---------------------------------------------------------------------------


def test_analyze_candidate_populates_llm_conviction_for_score_and_conviction_payloads():
    runner = object.__new__(DailyRunner)

    cm_cand = Candidate(
        ticker="USO",
        date="2026-07-31",
        direction="short",
        score=0.45,
        metadata={
            "analysis_type": "commodity_macro",
            "deterministic_evidence_complete": True,
            "commodity": "WTI Crude",
            "cot_percentile": 92.0,
            "eia_signal": "bearish",
            "price_trend": "down",
        },
    )
    analyzer = SimpleNamespace(
        analyze_commodity_macro=lambda *args, **kwargs: {
            "direction": "short",
            "score": 0.78,
            "rationale": "Crowded long positioning with rising inventories.",
        },
        analyze_earnings_call=lambda *args, **kwargs: {
            "direction": "long",
            "conviction": 0.84,
            "rationale": "Strong revenue beat and raised guidance.",
        },
    )

    err = runner._analyze_candidate(cm_cand, "commodity_macro", None, analyzer)
    assert err == ""
    assert cm_cand.llm_conviction == pytest.approx(0.78)
    assert cm_cand.raw_signal_score == pytest.approx(0.45)
    assert cm_cand.score == pytest.approx(0.78)
    assert cm_cand.metadata["analysis_status"] == "validated"

    ec_cand = Candidate(
        ticker="AAPL",
        date="2026-07-31",
        direction="long",
        score=0.55,
        metadata={
            "analysis_type": "earnings_call",
            "analysis_text": "Apple beat revenue and raised guidance.",
        },
    )
    err2 = runner._analyze_candidate(ec_cand, "earnings_call", None, analyzer)
    assert err2 == ""
    assert ec_cand.llm_conviction == pytest.approx(0.84)
    assert ec_cand.raw_signal_score == pytest.approx(0.55)


def test_portfolio_committee_falls_back_to_llm_analysis_score_and_passes_short_gate():
    signal = {
        "ticker": "USO",
        "direction": "short",
        "score": 0.72,
        "raw_signal_score": 0.45,
        "llm_conviction": None,
        "strategy": "commodity_macro",
        "metadata": {
            "llm_analysis": {
                "direction": "short",
                "score": 0.72,
                "rationale": "Crowded speculator long positioning.",
            }
        },
    }

    assert PortfolioCommittee._signal_conviction(signal) == pytest.approx(0.72)
    assert PortfolioCommittee._short_passes_gate([signal]) is True

    cleaned = PortfolioCommittee._clean_signal_for_prompt(signal)
    assert cleaned["llm_conviction"] == pytest.approx(0.72)

    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    recs = committee.synthesize_horizon(
        "30d", [signal], strategy_confidence={"commodity_macro": 1.0}
    )
    assert any(r.ticker == "USO" and r.direction == "short" for r in recs)


def test_portfolio_committee_conviction_precedence_and_strict_validation():
    # "conviction" takes precedence over "score" when both are present.
    both_valid = {
        "ticker": "USO",
        "direction": "short",
        "strategy": "commodity_macro",
        "metadata": {"llm_analysis": {"conviction": 0.35, "score": 0.90}},
    }
    assert PortfolioCommittee._signal_conviction(both_valid) == pytest.approx(0.35)
    assert PortfolioCommittee._short_passes_gate([both_valid]) is False

    # Invalid/bool "conviction" does not silently fall through to "score".
    bad_conv_with_score = {
        "ticker": "USO",
        "direction": "short",
        "strategy": "commodity_macro",
        "metadata": {"llm_analysis": {"conviction": True, "score": 0.90}},
    }
    assert PortfolioCommittee._signal_conviction(bad_conv_with_score) == 0.0
    assert PortfolioCommittee._clean_signal_for_prompt(bad_conv_with_score)["llm_conviction"] is None

    # Bool / non-finite "score" rejected cleanly.
    for bad in (True, False, float("nan"), float("inf"), "not-a-number"):
        sig = {
            "ticker": "USO",
            "direction": "short",
            "strategy": "commodity_macro",
            "metadata": {"llm_analysis": {"score": bad}},
        }
        assert PortfolioCommittee._signal_conviction(sig) == 0.0
        assert PortfolioCommittee._clean_signal_for_prompt(sig)["llm_conviction"] is None

    # Raw quantitative score without LLM analysis still never counts as conviction.
    raw_only = {
        "ticker": "USO",
        "direction": "short",
        "score": 0.95,
        "strategy": "commodity_macro",
        "metadata": {},
    }
    assert PortfolioCommittee._signal_conviction(raw_only) == 0.0
    assert PortfolioCommittee._short_passes_gate([raw_only]) is False
    assert PortfolioCommittee._clean_signal_for_prompt(raw_only)["llm_conviction"] is None


# ---------------------------------------------------------------------------
# 2. [BUG-MEDIUM] #128 item 2 — Tier-2 isolation on yfinance["error"]
# ---------------------------------------------------------------------------


def _run_vix_error_case(tmp_path, monkeypatch, *, healthy_candidate: bool):
    original = DailyRunner._run_candidate_volatility_validation

    def validate(self, state):
        state.shared_data["yfinance"]["error"] = "Yahoo VIX history failed: provider_error"
        return original(self, state)

    monkeypatch.setattr(DailyRunner, "_run_candidate_volatility_validation", validate)
    staged: dict = {}
    histories = {
        "NCL": _history(0.033),
        "UI": _history(0.031) if healthy_candidate else _history(0.031).iloc[:0],
    }
    owner, results, calls = _run_staging_matrix(
        tmp_path,
        monkeypatch,
        histories,
        signal_tickers=("UI", "NCL"),
        open_tickers=(),
        pending_tickers=(),
        stage_observations=staged,
    )
    return owner, results, calls, staged


def test_yfinance_vix_error_with_empty_quarantine_does_not_abort_cohorts(tmp_path, monkeypatch):
    owner, results, _calls, staged = _run_vix_error_case(
        tmp_path, monkeypatch, healthy_candidate=True
    )
    try:
        assert len(staged) == 16
        assert all(not row["error"] and row["staging_valid"] for row in results.values())
        assert not owner._metric_store.read_candidate_input_issues(owner._epoch_id, SESSION)
    finally:
        owner.close()


def test_yfinance_error_with_nonempty_quarantine_still_fails_closed(tmp_path, monkeypatch):
    owner, results, _calls, staged = _run_vix_error_case(
        tmp_path, monkeypatch, healthy_candidate=False
    )
    try:
        assert not staged
        assert all(row["error"] and not row["staging_valid"] for row in results.values())
        assert not owner._metric_store.read_candidate_input_issues(owner._epoch_id, SESSION)
    finally:
        owner.close()


# ---------------------------------------------------------------------------
# 3. [BUG-MEDIUM] #129 item 1 — get_corporate_actions & fetch_input_bundle
# ---------------------------------------------------------------------------


class _HybridSource:
    """Minimal PriceSource pairing deterministic SIP bars with real YahooActionsBenchmarksSource."""

    def __init__(self, actions_source: YahooActionsBenchmarksSource) -> None:
        self._actions_source = actions_source

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, *, adjusted=False):
        return {
            (ticker, _PRICE_SESSION): MarketBar(
                ticker=ticker,
                session=_PRICE_SESSION,
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                source="alpaca-sip-v2",
                fetched_at=_AS_OF,
                adjusted=False,
            )
            for ticker in tickers
        }

    def get_corporate_actions(self, tickers, session):
        return self._actions_source.get_corporate_actions(tickers, session)

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        return {
            (sym, day): AdjustedClose(sym, day, Decimal("500"), "yfinance-adjusted", _AS_OF)
            for sym in symbols
            for day in (start_session, end_session_inclusive)
        }


@pytest.mark.parametrize(
    "frame_factory",
    [
        lambda: pd.DataFrame(),
        lambda: pd.DataFrame(
            columns=pd.MultiIndex.from_product([["Stock Splits", "Dividends"], ["AAPL"]]),
            index=pd.DatetimeIndex([]),
        ),
        lambda: pd.DataFrame(
            [[0.0, 0.0]],
            index=pd.DatetimeIndex(["2026-07-30"]),
            columns=pd.MultiIndex.from_product([["Stock Splits", "Dividends"], ["AAPL"]]),
        ),
        lambda: pd.DataFrame(
            [[0.0, 0.0], [0.0, 0.25]],
            index=pd.DatetimeIndex(["2026-07-31", "2026-07-31"]),
            columns=pd.MultiIndex.from_product([["Stock Splits", "Dividends"], ["AAPL"]]),
        ),
        lambda: pd.DataFrame(
            [[0.0, 0.0], [0.0, 0.25]],
            index=pd.DatetimeIndex(
                ["2026-07-31 00:00:00-04:00", "2026-07-31 09:30:00-04:00"]
            ),
            columns=pd.MultiIndex.from_product([["Stock Splits", "Dividends"], ["AAPL"]]),
        ),
    ],
    ids=[
        "empty_flat",
        "empty_multiindex",
        "missing_session_row",
        "duplicate_identical_session_rows",
        "duplicate_tz_session_rows",
    ],
)
@patch("tradingagents.strategies.execution.price_source.yf.download")
def test_get_corporate_actions_invalid_frames_raise_validation_error_and_wrap_in_bundle(
    mock_download, frame_factory
):
    mock_download.return_value = frame_factory()
    actions_source = YahooActionsBenchmarksSource(now=lambda: _AS_OF)

    with pytest.raises(CorporateActionValidationError):
        actions_source.get_corporate_actions(["AAPL"], _PRICE_SESSION)

    # Fresh source (bypass cache) tested end-to-end through SessionExecutor.fetch_input_bundle.
    hybrid = _HybridSource(YahooActionsBenchmarksSource(now=lambda: _AS_OF))
    with pytest.raises(SessionInputAcquisitionError) as exc_info:
        SessionExecutor.fetch_input_bundle(_PRICE_SESSION, ("AAPL",), hybrid)
    assert isinstance(exc_info.value.__cause__, CorporateActionValidationError)
    assert exc_info.value.action_failures == {"AAPL": "CorporateActionValidationError"}


@patch("tradingagents.strategies.execution.price_source.yf.download")
def test_get_corporate_actions_matches_tz_aware_datetime_index_end_to_end(mock_download):
    columns = pd.MultiIndex.from_product([["Stock Splits", "Dividends"], ["AAPL"]])
    mock_download.return_value = pd.DataFrame(
        [[2.0, 0.25]],
        index=pd.DatetimeIndex(["2026-07-31 00:00:00-04:00"]),
        columns=columns,
    )
    hybrid = _HybridSource(YahooActionsBenchmarksSource(now=lambda: _AS_OF))
    bundle = SessionExecutor.fetch_input_bundle(_PRICE_SESSION, ("AAPL",), hybrid)

    assert [(a.action_type, a.ratio, a.cash_per_share) for a in bundle.actions] == [
        ("split", Decimal("2.0"), None),
        ("cash_dividend", None, Decimal("0.25")),
    ]


@patch("tradingagents.strategies.execution.price_source.yf.download")
def test_get_corporate_actions_rejects_duplicate_columns(mock_download):
    columns = pd.MultiIndex.from_tuples(
        [("Stock Splits", "AAPL"), ("Stock Splits", "AAPL"), ("Dividends", "AAPL")]
    )
    mock_download.return_value = pd.DataFrame(
        [[0.0, 2.0, 0.0]],
        index=pd.DatetimeIndex(["2026-07-31"]),
        columns=columns,
    )
    with pytest.raises(CorporateActionValidationError, match="ambiguous duplicate action column"):
        YahooActionsBenchmarksSource(now=lambda: _AS_OF).get_corporate_actions(
            ["AAPL"], _PRICE_SESSION
        )


# ---------------------------------------------------------------------------
# 4. 6 [MINOR] defensive fixes
# ---------------------------------------------------------------------------


def test_epoch_invalidate_current_sees_uncommitted_epoch_on_shared_conn_and_preserves_readonly(
    tmp_path,
):
    db = GenerationDB(tmp_path / GENERATION_DB_FILENAME, shared_connection=True)
    db.initialize()
    try:
        store = MetricStore(db)
        manager = EpochManager(store)
        ctx = EpochContext(
            generation_id="gen_w4",
            generation_commit="a" * 40,
            behavior_hash="beh",
            config_hash="cfg",
            execution_clock_version="next_open_v1",
            pricing_version="alpaca_sip_raw_v1",
            cost_model_version="paper_cost_v1",
        )
        session = date(2026, 8, 3)

        with db.transaction(immediate=True) as conn:
            created = manager.ensure_epoch(ctx, session)
            invalidated = manager.invalidate_current(session, "missing_mark", conn=conn)
            assert invalidated.epoch_id == created.epoch_id
            assert invalidated.status == "invalid"
            assert invalidated.boundary_reason == "missing_mark"

        ro_store = MetricStore.open_existing(db.path)
        assert ro_store.read_only is True
        loaded = ro_store.current_epoch()
        assert loaded is not None
        assert loaded.status == "invalid"
        # Standalone readonly MetricStore still enforces PermissionError on writes.
        open_epoch = manager.ensure_epoch(ctx, date(2026, 8, 4))
        assert ro_store.current_epoch() == open_epoch
        with pytest.raises(PermissionError):
            EpochManager(ro_store).invalidate_current(date(2026, 8, 4), "other")
    finally:
        db.close()


def test_save_regime_snapshot_replays_tuples_decimals_and_dates_idempotently(tmp_path):
    db = GenerationDB.for_state_dir(tmp_path)
    snapshot = {
        "overall_regime": "risk_on",
        "vix_close": Decimal("16.25"),
        "observed_date": date(2026, 8, 3),
        "tags": ("calm", "low_vol"),
        "timestamp": "2026-08-03T20:00:00+00:00",
    }
    gov = dict(
        session=date(2026, 8, 3),
        epoch_id="gen_w4-2026-08-03-abcd",
        horizon="3m",
        execution_valid=True,
    )
    db.save_regime_snapshot(snapshot, staging_valid=False, **gov)
    # Identical payload with a different timestamp replays cleanly.
    db.save_regime_snapshot(
        {**snapshot, "timestamp": "2026-08-03T20:05:00+00:00"},
        staging_valid=False,
        **gov,
    )

    # Promotion from degraded to clean still fails closed.
    with pytest.raises(ValueError, match="cannot be promoted"):
        db.save_regime_snapshot(snapshot, staging_valid=True, **gov)

    # Unequal payload still fails closed.
    with pytest.raises(ValueError, match="unequal payload"):
        db.save_regime_snapshot(
            {**snapshot, "overall_regime": "crisis"}, staging_valid=False, **gov
        )


def test_operational_report_includes_rejected_and_expired_order_intent_buckets(tmp_path):
    state = tmp_path / "data" / "generations" / "gen_w4"
    state.mkdir(parents=True)
    session = "2026-10-06"
    manifest = {
        "generations": [
            {
                "gen_id": "gen_w4",
                "git_commit": "a" * 40,
                "git_branch": "main",
                "worktree_path": "",
                "state_dir": str(state),
                "created_at": f"{session}T00:00:00+00:00",
                "status": "active",
                "description": "w4 report test",
                "run_history": [],
            }
        ]
    }
    (state.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()

    cohort = EXPECTED_COHORTS[0]
    other_cohort = EXPECTED_COHORTS[1]
    with sqlite3.connect(db_path) as conn:
        for idx, status in enumerate(("pending", "filled", "cancelled", "rejected", "expired")):
            conn.execute(
                """INSERT INTO order_intents (
                       intent_id, cohort_id, side, requested_qty, created_at,
                       eligible_session, price_rule, status
                   ) VALUES (?, ?, 'buy', 10, ?, ?, 'next_session_open', ?)""",
                (f"i-{idx}", cohort, f"{session}T15:00:00+00:00", session, status),
            )

    report = build_operational_report(tmp_path, "gen_w4", session)
    assert report["cohorts"][cohort]["order_intents"] == {
        "pending": 1,
        "filled": 1,
        "cancelled": 1,
        "rejected": 1,
        "expired": 1,
        "total": 5,
    }
    assert report["cohorts"][other_cohort]["order_intents"] == {
        "pending": 0,
        "filled": 0,
        "cancelled": 0,
        "rejected": 0,
        "expired": 0,
        "total": 0,
    }


def test_parse_llm_response_rejects_non_string_regime_alignment():
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)

    for bad_align in (None, 123, ["aligned"], {"label": "aligned"}):
        raw = json.dumps(
            [
                {
                    "ticker": "AAPL",
                    "direction": "long",
                    "confidence": 0.8,
                    "rationale": "Strong beat",
                    "contributing_strategies": ["earnings_call"],
                    "regime_alignment": bad_align,
                }
            ]
        )
        assert committee._parse_llm_response(raw) is None

    # Omitted regime_alignment defaults cleanly to "neutral".
    ok_raw = json.dumps(
        [
            {
                "ticker": "AAPL",
                "direction": "long",
                "confidence": 0.8,
                "rationale": "Strong beat",
                "contributing_strategies": ["earnings_call"],
            }
        ]
    )
    parsed = committee._parse_llm_response(ok_raw)
    assert parsed is not None and len(parsed) == 1
    assert parsed[0].regime_alignment == "neutral"


def test_earnings_call_preserves_finnhub_revenue_liquidity_metadata_and_ranks_ties():
    assert _liquidity_metric({"revenue_estimate": 5_000_000.0}) == 5_000_000.0

    strat = EarningsCallStrategy()
    # Two rows with identical EPS surprise (+20%); rank must follow revenueActual/revenue_estimate.
    low_rev = {
        "symbol": "AAAA",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "epsActual": 1.20,
        "epsEstimate": 1.00,
        "revenue_estimate": 100_000_000.0,
        "avgVolume": 200_000.0,
    }
    high_rev = {
        "symbol": "ZZZZ",
        "date": "2026-10-15",
        "year": 2026,
        "quarter": 3,
        "epsActual": 1.20,
        "epsEstimate": 1.00,
        "revenueActual": 5_000_000_000.0,
        "marketCap": 250_000_000_000.0,
    }
    admitted = strat.screen(
        {"finnhub": {"earnings_calendar": [low_rev, high_rev]}},
        "2026-10-15",
        {"analysis_budget": 2},
    )
    assert [c.ticker for c in admitted] == ["ZZZZ", "AAAA"]
    assert admitted[0].metadata["revenueActual"] == 5_000_000_000.0
    assert admitted[0].metadata["marketCap"] == 250_000_000_000.0
    assert admitted[1].metadata["revenue_estimate"] == 100_000_000.0
    assert admitted[1].metadata["avgVolume"] == 200_000.0


def test_earnings_call_check_exit_guards_nonpositive_entry_price():
    strat = EarningsCallStrategy()
    assert strat.check_exit("AAPL", 0.0, 100.0, 5, {}, {}) == (False, "")
    assert strat.check_exit("AAPL", -10.0, 100.0, 5, {}, {}) == (False, "")
    assert strat.check_exit("AAPL", 0.0, 100.0, 20, {}, {}) == (True, "hold_period")
    assert strat.check_exit("AAPL", 100.0, 94.0, 5, {}, {}, direction="long") == (
        False,
        "",
    )
    assert strat.check_exit("AAPL", 100.0, 87.0, 5, {}, {}, direction="long") == (
        True,
        "stop_loss",
    )
