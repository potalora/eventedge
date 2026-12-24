"""Tests for gen_013 small-portfolio sizing, commodity eligibility, and staging-floor consistency."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import pytest

from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    HORIZON_PARAMS,
    SIZE_PROFILES,
    read_generation_config_bytes,
)
from tradingagents.strategies.execution import MarketBar, SignalRecord, stable_id
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _commodity_signal_eligible,
)
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.trading_calendar import (
    next_session,
    session_close,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import (
    ExecutionBridge,
    SubFloorIntentError,
    ZeroShareIntentError,
)
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_portfolio_risk_context,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"

UTC = timezone.utc
FRIDAY = date(2026, 7, 31)
MONDAY = next_session(FRIDAY)
PROCESSED_FRI = datetime(2026, 7, 31, 22, tzinfo=UTC)
PROCESSED_MON = datetime(2026, 8, 3, 22, tzinfo=UTC)

# Real gen_012 observed prices and 60-session annualized volatilities.
GEN012_OBSERVED_CASES: tuple[dict[str, Any], ...] = (
    {
        "ticker": "CBRL",
        "price": Decimal("67.39"),
        "vol": 0.55,
        "strategy": "earnings_call",
        "sector": "Consumer Cyclical",
    },
    {
        "ticker": "COPX",
        "price": Decimal("61.05"),
        "vol": 0.46,
        "strategy": "commodity_macro",
        "sector": "Basic Materials",
    },
    {
        "ticker": "SLV",
        "price": Decimal("39.35"),
        "vol": 0.46,
        "strategy": "commodity_macro",
        "sector": "Basic Materials",
    },
    {
        "ticker": "GLD",
        "price": Decimal("341.74"),
        "vol": 0.26,
        "strategy": "commodity_macro",
        "sector": "Basic Materials",
    },
    {
        "ticker": "LAKE",
        "price": Decimal("7.29"),
        "vol": 0.645,
        "strategy": "supply_chain",
        "sector": "Industrials",
    },
    {
        "ticker": "PL",
        "price": Decimal("11.85"),
        "vol": 0.822,
        "strategy": "govt_contracts",
        "sector": "Technology",
    },
)

ALL_TIERS: tuple[str, ...] = ("5k", "10k", "50k", "100k")


class _StaticPriceSource:
    """Minimal raw-bar price source for deterministic SessionExecutor execution."""

    def __init__(
        self,
        bars: dict[tuple[str, date], MarketBar],
        processed_at: datetime,
    ) -> None:
        self._bars = bars
        self._processed_at = processed_at

    def get_daily_bars(self, tickers, start_session, end_session_inclusive, adjusted=False):
        _ = adjusted
        return {
            key: value
            for key, value in self._bars.items()
            if key[0] in tickers and start_session <= key[1] <= end_session_inclusive
        }

    def get_corporate_actions(self, tickers, session):
        _ = tickers, session
        return []

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        return {
            (symbol, sess): AdjustedClose(
                symbol, sess, Decimal("100"), "fixture", self._processed_at
            )
            for symbol in symbols
            for sess in (start_session, end_session_inclusive)
        }


def _raw_bar(
    ticker: str,
    session: date,
    price: Decimal,
    *,
    fetched_at: datetime,
) -> MarketBar:
    return MarketBar(
        ticker=ticker,
        session=session,
        open=price,
        high=price,
        low=price,
        close=price,
        source="alpaca-sip-1d-raw",
        fetched_at=fetched_at,
        adjusted=False,
    )


def _signal_record(
    ticker: str,
    strategy: str,
    reference_close: Decimal,
    *,
    suffix: str,
    direction: str = "long",
    reference_session: date = FRIDAY,
) -> SignalRecord:
    cutoff = session_close(reference_session)
    return SignalRecord(
        signal_id=stable_id("signal", ticker, strategy, reference_session, suffix),
        epoch_id="epoch_gen013",
        policy_id="policy_gen013",
        event_key=f"{strategy}:{ticker}:{suffix}",
        strategy=strategy,
        ticker=ticker,
        direction=direction,
        event_at=cutoff,
        observed_at=cutoff,
        reference_session=reference_session,
        reference_close=reference_close,
        decision_at=cutoff,
        evidence_hash=stable_id("evidence", ticker, strategy, suffix),
    )


def _pipeline_signal(
    *,
    ticker: str,
    strategy: str,
    direction: str = "long",
    score: float = 0.80,
    llm_conviction: float = 0.80,
    event_id: str = "ev1",
    session: date = FRIDAY,
) -> dict[str, Any]:
    obs_iso = f"{session.isoformat()}T18:00:00+00:00"
    meta: dict[str, Any] = {
        "observed_at": obs_iso,
        "event_at": obs_iso,
        "event_key": f"{strategy}:{ticker}:{event_id}",
    }
    if strategy == "earnings_call":
        meta.update({"year": 2026, "quarter": 2, "report_date": session.isoformat()})
    elif strategy == "supply_chain":
        meta.update(
            {
                "source": "reuters",
                "published_at": obs_iso,
                "headline": f"{ticker} event {event_id}",
            }
        )
    elif strategy == "commodity_macro":
        commodity_map = {
            "GLD": "gold",
            "SLV": "silver",
            "COPX": "copper",
            "XLE": "crude_oil",
            "PDBC": "crude_oil",
            "USO": "crude_oil",
            "UNG": "nat_gas",
        }
        meta.update(
            {
                "report_id": f"cot-{ticker}-{event_id}",
                "window_end": (session - timedelta(days=3)).isoformat(),
                "commodity": commodity_map.get(ticker, "gold"),
            }
        )
    elif strategy == "govt_contracts":
        meta.update(
            {
                "source": "usaspending",
                "award_key": f"AWD-{ticker}-{event_id}",
                "base_obligation_date": session.isoformat(),
            }
        )
    return {
        "ticker": ticker,
        "strategy": strategy,
        "direction": direction,
        "score": score,
        "raw_signal_score": score,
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
    horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[Any]]],
    reference_prices: dict[str, Decimal],
    vol_evidence: dict[str, float],
    *,
    config: GenerationConfig | None = None,
) -> tuple[DailyRunner, dict[str, Any]]:
    cfg = config or GenerationConfig()
    state_dir = tmp_path / "state"
    bars_map = {
        (ticker, FRIDAY): _raw_bar(ticker, FRIDAY, price, fetched_at=PROCESSED_FRI)
        for ticker, price in reference_prices.items()
    }
    runner = DailyRunner(
        cohorts,
        cfg,
        generation_id="gen_013_test",
        generation_commit="b" * 40,
        state_dir=state_dir,
        price_source=_StaticPriceSource(bars_map, PROCESSED_FRI),
        analyzer=None,
        strategies=[],
    )
    epoch_id = "epoch_gen013"
    runner._epoch_id = epoch_id
    try:
        with runner.generation_db.transaction() as conn:
            conn.execute(
                """INSERT INTO metric_epochs(
                       epoch_id, generation_id, schema_version, status,
                       start_session, end_session, payload_json
                   ) VALUES (?, ?, 1, 'open', ?, NULL, '{}')""",
                (epoch_id, "gen_013_test", FRIDAY.isoformat()),
            )
        cutoff = session_close(FRIDAY)
        for book in runner.cohorts:
            book.marked_account = book.ledger.mark(FRIDAY, {}, epoch_id, cutoff)
            book.ledger.record_session_complete(FRIDAY, cutoff)
    except Exception:
        runner.close()
        raise

    ref_bars = {
        ticker: _raw_bar(ticker, FRIDAY, price, fetched_at=PROCESSED_FRI)
        for ticker, price in reference_prices.items()
    }
    ctx = {
        "session": FRIDAY,
        "epoch_id": epoch_id,
        "horizon_signals": horizon_signals,
        "ref_bars": ref_bars,
        "vol_evidence": dict(vol_evidence),
    }
    return runner, ctx


def _commit_seeded_staging(runner: DailyRunner, ctx: dict[str, Any]) -> dict[str, Any]:
    enrichment, committee_by_book = runner._run_phase4a_enrichment_and_committee(
        ctx["session"], ctx["epoch_id"], ctx["horizon_signals"],
        time.monotonic() + 60.0, {"complete": True}, {}, {},
    )
    return runner._commit_staging_tx2(
        session=ctx["session"], epoch_id=ctx["epoch_id"],
        governed_bars=ctx["ref_bars"], candidate_bars={}, bar_quarantines=[],
        shared_data={}, horizon_signals=ctx["horizon_signals"],
        horizon_non_actionable={}, vol_evidence=ctx["vol_evidence"],
        enrichment=enrichment, committee_by_book=committee_by_book,
        model_coverage={"complete": True}, prior_any={}, prior_timely={},
        pending_issues=[], pending_cohorts={}, pending_skips={},
    )


def _run_end_to_end_pipeline(
    tmp_path: Path,
    tier: str,
    cases: tuple[dict[str, Any], ...],
    *,
    confidence: float,
) -> tuple[list[Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run unmodified PortfolioPolicy -> ExecutionBridge -> SessionExecutor -> PortfolioLedger."""
    profile = SIZE_PROFILES[tier]
    cfg = GenerationConfig().for_size_profile(profile)
    assert cfg.risk_gate.min_position_value == profile.min_position_value

    ledger = PortfolioLedger(
        tmp_path / f"ledger_{tier}.db",
        f"horizon_3m_size_{tier}",
        Decimal(str(profile.total_capital)),
        paper_ledger_config=cfg.paper_ledger,
        short_selling_config=cfg.short_selling,
    )
    try:
        fri_bars = {
            (c["ticker"], FRIDAY): _raw_bar(c["ticker"], FRIDAY, c["price"], fetched_at=PROCESSED_FRI)
            for c in cases
        }
        mon_bars = {
            (c["ticker"], MONDAY): _raw_bar(c["ticker"], MONDAY, c["price"], fetched_at=PROCESSED_MON)
            for c in cases
        }
        executor = SessionExecutor(ledger, cfg, size_profile=profile)
        fri_res = executor.execute_open_and_mark(
            FRIDAY,
            "epoch_gen013",
            _StaticPriceSource(fri_bars, PROCESSED_FRI),
            {},
            PROCESSED_FRI,
        )
        assert fri_res.valid and fri_res.snapshot is not None

        marked_account = ledger.account_state(max_mark_session=FRIDAY)
        policy_cfg = PortfolioPolicyConfig.from_size_profile(
            profile,
            cfg.portfolio_policy,
            margin_requirement=float(Decimal(cfg.paper_ledger.margin_requirement)),
            force_long_only=cfg.risk_gate.long_only,
        )
        vol_map = {c["ticker"]: float(c["vol"]) for c in cases}
        sector_map = {c["ticker"]: str(c["sector"]) for c in cases}
        risk_ctx = build_portfolio_risk_context(
            portfolio_value=float(marked_account.net_equity),
            cash=float(marked_account.cash),
            current_positions=(),
            pending_positions=(),
            annualized_volatility_evidence=vol_map,
            earnings_dates={},
            short_interest={},
            borrow_available={c["ticker"]: True for c in cases},
            margin_used=float(marked_account.margin_used),
            consumed_event_keys=frozenset(),
            config=policy_cfg,
            sectors=sector_map,
            require_borrow=False,
        )

        signals_by_ticker: dict[str, SignalRecord] = {}
        recs: list[TradeRecommendation] = []
        for idx, case in enumerate(cases):
            sig = _signal_record(
                case["ticker"],
                case["strategy"],
                case["price"],
                suffix=f"{tier}-{idx}",
            )
            ledger.record_signal(sig)
            signals_by_ticker[case["ticker"]] = sig
            recs.append(
                TradeRecommendation(
                    ticker=case["ticker"],
                    direction="long",
                    position_size_pct=0.0,
                    confidence=confidence,
                    rationale=f"gen_012 observed sizing check ({case['ticker']})",
                    contributing_strategies=[case["strategy"]],
                    event_key=sig.event_key,
                    source_event_keys=(sig.event_key,),
                    strategy_tags=(case["strategy"],),
                    risk_tags=(f"event:{case['ticker']}",),
                )
            )

        approved, decisions = PortfolioPolicy().evaluate(recs, risk_ctx)
        assert len(approved) == len(cases), (tier, decisions)
        assert all(d.decision in {"accepted", "trimmed"} for d in decisions)

        bridge = ExecutionBridge(cfg, ledger=ledger)
        cutoff = session_close(FRIDAY)
        staged_ids: list[str] = []
        for rec in approved:
            sig = signals_by_ticker[rec.ticker]
            intent = bridge.stage_intent(
                rec,
                (sig,),
                ledger.account_state(max_mark_session=FRIDAY),
                cutoff,
                MONDAY,
                meta={
                    "sector": sector_map[rec.ticker],
                    "event_key": rec.event_key,
                    "source_event_keys": list(rec.source_event_keys),
                    "strategy_tags": list(rec.strategy_tags),
                    "risk_tags": list(rec.risk_tags),
                    "annualized_volatility": dict(vol_map),
                },
            )
            staged_ids.append(intent.intent_id)
        assert len(staged_ids) == len(cases)

        mon_res = executor.execute_open_and_mark(
            MONDAY,
            "epoch_gen013",
            _StaticPriceSource(mon_bars, PROCESSED_MON),
            {},
            PROCESSED_MON,
        )
        assert mon_res.valid and mon_res.snapshot is not None

        fills = ledger.read_fills(MONDAY, MONDAY)
        intent_rows = [
            dict(row)
            for row in ledger.connection.execute(
                "SELECT intent_id, side, requested_qty, status, terminal_reason "
                "FROM order_intents WHERE cohort_id = ? ORDER BY intent_id",
                (ledger.cohort_id,),
            ).fetchall()
        ]
        positions = ledger.open_positions()
        return fills, intent_rows, positions
    finally:
        ledger.close()


class TestGen013SizeProfilesAndDefaults:
    def test_size_profile_floors_and_gemini4_profile_alignment(self) -> None:
        assert SIZE_PROFILES["5k"].min_position_value == 50.0
        assert SIZE_PROFILES["10k"].min_position_value == 100.0
        assert SIZE_PROFILES["50k"].min_position_value == 250.0
        assert SIZE_PROFILES["100k"].min_position_value == 500.0

        assert SIZE_PROFILES["5k"].commodity_eligible is True
        assert SIZE_PROFILES["5k"].max_commodity_allocation_pct == 0.15
        assert SIZE_PROFILES["5k"].commodity_instruments == (
            "GLD",
            "SLV",
            "PDBC",
            "COPX",
            "XLE",
        )
        assert SIZE_PROFILES["10k"].commodity_eligible is True
        assert SIZE_PROFILES["10k"].max_commodity_allocation_pct == 0.10
        assert SIZE_PROFILES["10k"].commodity_instruments == (
            "GLD",
            "SLV",
            "PDBC",
            "COPX",
            "XLE",
        )
        assert HORIZON_PARAMS["30d"]["commodity_eligible"] is False
        assert HORIZON_PARAMS["1y"]["commodity_instruments_override"] == ["GLD", "SLV"]

        _, loaded_profile, _ = read_generation_config_bytes(GEMINI4_PROFILE)
        default_cfg = GenerationConfig()
        assert default_cfg.risk_gate.min_position_value == 50.0
        assert loaded_profile.risk_gate.min_position_value == 50.0
        assert default_cfg.risk_gate.long_only is True
        assert loaded_profile.risk_gate.long_only is False
        assert loaded_profile == replace(
            default_cfg,
            risk_gate=replace(default_cfg.risk_gate, long_only=False),
        )


class TestGen012ObservedSizingAcrossAllTiers:
    @pytest.mark.parametrize("tier", ALL_TIERS)
    @pytest.mark.parametrize(
        "case",
        GEN012_OBSERVED_CASES,
        ids=[c["ticker"] for c in GEN012_OBSERVED_CASES],
    )
    def test_each_gen012_ticker_fills_without_min_position_rejection_on_real_size_profile(
        self, tmp_path: Path, tier: str, case: dict[str, Any]
    ) -> None:
        fills, intent_rows, positions = _run_end_to_end_pipeline(
            tmp_path, tier, (case,), confidence=0.65
        )
        assert len(fills) == 1
        assert len(intent_rows) == 1
        assert intent_rows[0]["status"] == "filled"
        assert not (intent_rows[0]["terminal_reason"] or "").startswith("min_position_value:")
        assert len(positions) == 1
        assert positions[0]["ticker"] == case["ticker"]
        assert positions[0]["quantity"] >= 1
        filled_notional = Decimal(fills[0].quantity) * case["price"]
        assert filled_notional >= Decimal(str(SIZE_PROFILES[tier].min_position_value))

    @pytest.mark.parametrize("tier", ALL_TIERS)
    def test_concurrent_gen012_multi_order_cohort_batch_100pct_fill_zero_min_value_rejects(
        self, tmp_path: Path, tier: str
    ) -> None:
        # 5 concurrent orders across all 4 strategies + high-vol small-caps & commodity ETFs
        # (fits 5k max_positions=5 and 10k max_commodity_allocation_pct=10% simultaneously).
        batch = tuple(c for c in GEN012_OBSERVED_CASES if c["ticker"] != "GLD")
        fills, intent_rows, positions = _run_end_to_end_pipeline(
            tmp_path, tier, batch, confidence=0.75
        )
        assert len(fills) == len(batch)
        assert all(row["status"] == "filled" for row in intent_rows)
        min_val_rejects = [
            row
            for row in intent_rows
            if (row["terminal_reason"] or "").startswith("min_position_value:")
        ]
        assert min_val_rejects == []
        assert {p["ticker"] for p in positions} == {c["ticker"] for c in batch}

    @pytest.mark.parametrize("tier", ALL_TIERS)
    def test_concurrent_gld_plus_high_vol_equities_100pct_fill_across_all_tiers(
        self, tmp_path: Path, tier: str
    ) -> None:
        # GLD ($341.74/26%) alongside CBRL, LAKE, and PL fills cleanly across all 4 tiers.
        batch = tuple(c for c in GEN012_OBSERVED_CASES if c["ticker"] in {"GLD", "CBRL", "LAKE", "PL"})
        fills, intent_rows, positions = _run_end_to_end_pipeline(
            tmp_path, tier, batch, confidence=0.75
        )
        assert len(fills) == len(batch)
        assert all(row["status"] == "filled" for row in intent_rows)
        assert not any(
            (row["terminal_reason"] or "").startswith("min_position_value:")
            for row in intent_rows
        )
        assert {p["ticker"] for p in positions} == {"GLD", "CBRL", "LAKE", "PL"}


class TestSmallBookCommodityEligibility:
    def test_5k_and_10k_commodity_etfs_across_horizons_and_uso_ung_exclusions(self) -> None:
        strategy = CommodityMacroStrategy()
        allowed_small = ("GLD", "SLV", "PDBC", "COPX", "XLE")
        excluded_small = ("USO", "UNG")

        # 30d horizon remains non-commodity across all tiers
        params_30d = strategy.get_default_params("30d")
        assert params_30d["commodity_eligible"] is False
        assert params_30d["eligible_instruments"] == []
        assert (
            strategy.screen(
                {
                    "cftc": {
                        "gold": {
                            "percentile": 0.95,
                            "direction_signal": "long",
                            "report_id": "r1",
                            "window_end": "2026-07-28",
                        }
                    },
                    "fred": {},
                },
                "2026-07-31",
                params_30d,
            )
            == []
        )

        # 3m & 6m: GLD/SLV/PDBC/COPX/XLE eligible on 5k & 10k; USO/UNG excluded on 5k & 10k
        for horizon in ("3m", "6m"):
            params = strategy.get_default_params(horizon)
            assert params["commodity_eligible"] is True
            eligible_set = set(params["eligible_instruments"])
            for tier in ("5k", "10k"):
                profile = SIZE_PROFILES[tier]
                for ticker in allowed_small:
                    assert ticker in eligible_set
                    assert _commodity_signal_eligible("commodity_macro", ticker, profile) is True
                for ticker in excluded_small:
                    assert ticker in eligible_set
                    assert _commodity_signal_eligible("commodity_macro", ticker, profile) is False
            for tier in ("50k", "100k"):
                profile = SIZE_PROFILES[tier]
                for ticker in excluded_small:
                    assert _commodity_signal_eligible("commodity_macro", ticker, profile) is True

        # 1y horizon narrows to GLD/SLV (both eligible on 5k & 10k; others excluded by 1y override)
        params_1y = strategy.get_default_params("1y")
        assert params_1y["commodity_eligible"] is True
        assert params_1y["eligible_instruments"] == ["GLD", "SLV"]
        for excluded_1y in ("PDBC", "COPX", "XLE", "USO", "UNG"):
            assert excluded_1y not in params_1y["eligible_instruments"]
        for tier in ("5k", "10k"):
            for ticker in ("GLD", "SLV"):
                assert _commodity_signal_eligible("commodity_macro", ticker, SIZE_PROFILES[tier]) is True

    def test_daily_runner_stages_5k_and_10k_commodity_allowlist_and_blocks_uso_ung(
        self, tmp_path: Path
    ) -> None:
        cohorts = [
            CohortConfig(
                name=f"horizon_3m_size_{tier}",
                state_dir=str(tmp_path / "state" / tier),
                horizon="3m",
                size_profile=tier,
                use_llm=False,
                committee_mode="formula",
            )
            for tier in ("5k", "10k", "50k")
        ]
        # Include 5k/10k-allowed commodity ETFs plus USO/UNG (excluded on 5k/10k, allowed on 50k).
        prices = {
            "GLD": Decimal("341.74"),
            "SLV": Decimal("39.35"),
            "COPX": Decimal("61.05"),
            "XLE": Decimal("90.00"),
            "PDBC": Decimal("14.00"),
            "USO": Decimal("72.00"),
            "UNG": Decimal("15.00"),
        }
        vols = {
            "GLD": 0.26,
            "SLV": 0.46,
            "COPX": 0.46,
            "XLE": 0.30,
            "PDBC": 0.25,
            "USO": 0.35,
            "UNG": 0.65,
        }
        # Test each allowed ETF on 5k & 10k alongside USO/UNG rejection.
        signals = [
            _pipeline_signal(ticker="COPX", strategy="commodity_macro", score=0.82, llm_conviction=0.82, event_id="copx"),
            _pipeline_signal(ticker="XLE", strategy="commodity_macro", score=0.81, llm_conviction=0.81, event_id="xle"),
            _pipeline_signal(ticker="USO", strategy="commodity_macro", score=0.95, llm_conviction=0.95, event_id="uso"),
            _pipeline_signal(ticker="UNG", strategy="commodity_macro", score=0.94, llm_conviction=0.94, event_id="ung"),
        ]
        runner, state = _seed_runner_for_staging(
            tmp_path,
            cohorts,
            {"3m": (signals, {"overall_regime": "normal"}, [])},
            prices,
            vols,
        )
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = _commit_seeded_staging(runner, state)

            for tier in ("5k", "10k"):
                res = results[f"horizon_3m_size_{tier}"]
                rec_tickers = {r["ticker"] for r in res["recommendations"]}
                assert "COPX" in rec_tickers
                assert "XLE" in rec_tickers
                assert "USO" not in rec_tickers
                assert "UNG" not in rec_tickers
                assert len(res["intents_staged"]) == 2
                assert res["staging_sizing_skips"] == []

            res_50k = results["horizon_3m_size_50k"]
            rec_tickers_50k = {r["ticker"] for r in res_50k["recommendations"]}
            assert "USO" in rec_tickers_50k
            assert "UNG" in rec_tickers_50k
        finally:
            runner.close()

    @pytest.mark.parametrize("ticker", ("GLD", "SLV", "PDBC", "COPX", "XLE"))
    def test_daily_runner_stages_each_allowed_commodity_etf_on_5k_and_10k(
        self, tmp_path: Path, ticker: str
    ) -> None:
        cohorts = [
            CohortConfig(
                name=f"horizon_3m_size_{tier}",
                state_dir=str(tmp_path / "state" / tier),
                horizon="3m",
                size_profile=tier,
                use_llm=False,
                committee_mode="formula",
            )
            for tier in ("5k", "10k")
        ]
        prices = {
            "GLD": Decimal("341.74"),
            "SLV": Decimal("39.35"),
            "PDBC": Decimal("14.00"),
            "COPX": Decimal("61.05"),
            "XLE": Decimal("90.00"),
        }
        vols = {
            "GLD": 0.26,
            "SLV": 0.46,
            "PDBC": 0.25,
            "COPX": 0.46,
            "XLE": 0.30,
        }
        signals = [
            _pipeline_signal(
                ticker=ticker,
                strategy="commodity_macro",
                score=0.82,
                llm_conviction=0.82,
                event_id=f"ev-{ticker.lower()}",
            )
        ]
        runner, state = _seed_runner_for_staging(
            tmp_path,
            cohorts,
            {"3m": (signals, {"overall_regime": "normal"}, [])},
            {ticker: prices[ticker]},
            {ticker: vols[ticker]},
        )
        try:
            with patch.object(runner, "_fetch_enrichment", return_value={}):
                results = _commit_seeded_staging(runner, state)
            for tier in ("5k", "10k"):
                res = results[f"horizon_3m_size_{tier}"]
                assert [r["ticker"] for r in res["recommendations"]] == [ticker]
                assert len(res["intents_staged"]) == 1
                assert res["staging_sizing_skips"] == []
        finally:
            runner.close()


class TestStagingFloorConsistencyAndSiblingSurvival:
    @pytest.mark.parametrize("tier", ALL_TIERS)
    def test_stage_intent_raises_sub_floor_error_subclass_of_zero_share(
        self, tmp_path: Path, tier: str
    ) -> None:
        profile = SIZE_PROFILES[tier]
        cfg = GenerationConfig().for_size_profile(profile)
        ledger = PortfolioLedger(
            tmp_path / f"subfloor_{tier}.db",
            f"horizon_3m_size_{tier}",
            Decimal(str(profile.total_capital)),
            paper_ledger_config=cfg.paper_ledger,
            short_selling_config=cfg.short_selling,
        )
        try:
            # Choose a price and weight that yields 1 share strictly below profile.min_position_value.
            floor = Decimal(str(profile.min_position_value))
            sub_price = floor - Decimal("10.00")
            assert sub_price > 0
            sig = _signal_record("SUBF", "supply_chain", sub_price, suffix=f"sub-{tier}")
            ledger.record_signal(sig)

            # Target notional = floor - $5 -> int((floor - 5) / (floor - 10)) == 1 share (< floor).
            pct = float((floor - Decimal("5.00")) / Decimal(str(profile.total_capital)))
            rec = TradeRecommendation(
                ticker="SUBF",
                direction="long",
                position_size_pct=pct,
                confidence=0.80,
                rationale="sub-floor test",
                contributing_strategies=["supply_chain"],
                event_key=sig.event_key,
            )
            bridge = ExecutionBridge(cfg, ledger=ledger)
            before = ledger.account_state()
            with pytest.raises(SubFloorIntentError) as exc_info:
                bridge.stage_intent(rec, (sig,), before, sig.decision_at, MONDAY)

            err = exc_info.value
            assert isinstance(err, ZeroShareIntentError)
            assert f"{sub_price:.2f}" in str(err)
            assert f"{floor:.2f}" in str(err)
            assert ledger.pending_intents(MONDAY) == []
            assert ledger.account_state() == before
        finally:
            ledger.close()

    def test_stage_intent_5k_exact_floor_passes_and_600_ticker_raises_zero_share(
        self, tmp_path: Path
    ) -> None:
        profile = SIZE_PROFILES["5k"]
        cfg = GenerationConfig().for_size_profile(profile)
        ledger = PortfolioLedger(
            tmp_path / "boundary_5k.db",
            "horizon_3m_size_5k",
            Decimal(str(profile.total_capital)),
            paper_ledger_config=cfg.paper_ledger,
            short_selling_config=cfg.short_selling,
        )
        try:
            bridge = ExecutionBridge(cfg, ledger=ledger)

            # Exact $50.00 floor boundary passes cleanly (1 share @ $50.00 == $50.00).
            ok_sig = _signal_record("EXACT", "supply_chain", Decimal("50.00"), suffix="exact")
            ledger.record_signal(ok_sig)
            ok_rec = TradeRecommendation(
                ticker="EXACT",
                direction="long",
                position_size_pct=0.01,  # $50.00 on $5,000
                confidence=0.80,
                rationale="exact floor",
                contributing_strategies=["supply_chain"],
                event_key=ok_sig.event_key,
            )
            intent = bridge.stage_intent(
                ok_rec, (ok_sig,), ledger.account_state(), ok_sig.decision_at, MONDAY
            )
            assert intent.requested_qty == 1

            # $600 ticker with 10% ($500) allocation truncates to 0 shares -> ZeroShareIntentError
            # (strictly NOT SubFloorIntentError).
            hi_sig = _signal_record("HIGHP", "earnings_call", Decimal("600.00"), suffix="highp")
            ledger.record_signal(hi_sig)
            hi_rec = TradeRecommendation(
                ticker="HIGHP",
                direction="long",
                position_size_pct=0.10,
                confidence=0.80,
                rationale="zero share",
                contributing_strategies=["earnings_call"],
                event_key=hi_sig.event_key,
            )
            with pytest.raises(ZeroShareIntentError) as exc_info:
                bridge.stage_intent(
                    hi_rec, (hi_sig,), ledger.account_state(), hi_sig.decision_at, MONDAY
                )
            assert not isinstance(exc_info.value, SubFloorIntentError)
            assert "zero shares" in str(exc_info.value)
        finally:
            ledger.close()

    def test_cohort_staging_records_sub_floor_and_zero_share_skips_while_staging_siblings(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        cohorts = [
            CohortConfig(
                name="horizon_3m_size_5k",
                state_dir=str(tmp_path / "state" / "5k"),
                horizon="3m",
                size_profile="5k",
                use_llm=False,
                committee_mode="formula",
            )
        ]
        prices = {
            "SUBF": Decimal("39.35"),
            "HIGHP": Decimal("600.00"),
            "CBRL": Decimal("67.39"),
        }
        vols = {
            # High vol (180%) @ 0.65 conf on $5k -> target $67.71 -> 1 whole share @ $39.35 < $50 floor.
            "SUBF": 1.80,
            # 30% vol @ 0.80 conf on $5k -> target $500 -> 0 whole shares @ $600 -> ZeroShareIntentError.
            "HIGHP": 0.30,
            # Real gen_012 CBRL (55% vol) @ 0.80 conf on $5k -> target $272.73 -> 4 shares = $269.56.
            "CBRL": 0.55,
        }
        signals = [
            _pipeline_signal(ticker="SUBF", strategy="supply_chain", score=0.80, llm_conviction=0.80, event_id="subf"),
            _pipeline_signal(ticker="HIGHP", strategy="earnings_call", score=0.80, llm_conviction=0.80, event_id="highp"),
            _pipeline_signal(ticker="CBRL", strategy="govt_contracts", score=0.80, llm_conviction=0.80, event_id="cbrl"),
        ]
        runner, state = _seed_runner_for_staging(
            tmp_path,
            cohorts,
            {"3m": (signals, {"overall_regime": "normal"}, [])},
            prices,
            vols,
        )

        # All three go through unmodified PortfolioPolicy inverse-vol sizing (position_size_pct=0.0):
        # - SUBF: 180% vol @ 0.65 conf -> $67.71 -> 1 share @ $39.35 < $50 floor -> SubFloorIntentError
        # - HIGHP: 30% vol @ 0.80 conf -> $500 -> 0 shares @ $600 -> ZeroShareIntentError
        # - CBRL: 55% vol @ 0.80 conf -> $272.73 -> 4 shares @ $67.39 = $269.56 -> stages cleanly!
        def _fake_synthesize_horizon(self, **_kwargs):
            return [
                TradeRecommendation(
                    ticker="SUBF",
                    direction="long",
                    position_size_pct=0.0,
                    confidence=0.65,
                    rationale="sub-floor candidate",
                    contributing_strategies=["supply_chain"],
                    event_key="supply_chain:SUBF:subf",
                    source_event_keys=("supply_chain:SUBF:subf",),
                    strategy_tags=("supply_chain",),
                ),
                TradeRecommendation(
                    ticker="HIGHP",
                    direction="long",
                    position_size_pct=0.0,
                    confidence=0.80,
                    rationale="zero-share candidate",
                    contributing_strategies=["earnings_call"],
                    event_key="earnings_call:HIGHP:highp",
                    source_event_keys=("earnings_call:HIGHP:highp",),
                    strategy_tags=("earnings_call",),
                ),
                TradeRecommendation(
                    ticker="CBRL",
                    direction="long",
                    position_size_pct=0.0,
                    confidence=0.80,
                    rationale="healthy sibling",
                    contributing_strategies=["govt_contracts"],
                    event_key="govt_contracts:CBRL:cbrl",
                    source_event_keys=("govt_contracts:CBRL:cbrl",),
                    strategy_tags=("govt_contracts",),
                ),
            ]

        try:
            with (
                caplog.at_level(
                    logging.WARNING,
                    logger="tradingagents.strategies.orchestration.daily_pipeline",
                ),
                patch.object(runner, "_fetch_enrichment", return_value={}),
                patch(
                    "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                    new=_fake_synthesize_horizon,
                ),
            ):
                results = _commit_seeded_staging(runner, state)

            res = results["horizon_3m_size_5k"]
            assert res["error"] is False
            assert len(res["intents_staged"]) == 1

            book = runner.cohorts[0]
            pending = book.ledger.pending_intents(MONDAY)
            assert len(pending) == 1
            assert book.ledger.signals_for_intent(pending[0].intent_id)[0].ticker == "CBRL"
            assert pending[0].requested_qty == 4

            skips = {row["ticker"]: row for row in res["staging_sizing_skips"]}
            assert set(skips) == {"SUBF", "HIGHP"}
            assert skips["SUBF"]["direction"] == "long"
            assert skips["SUBF"]["reference_close"] == pytest.approx(39.35)
            assert skips["SUBF"]["min_position_value"] == pytest.approx(50.0)
            assert "sub_floor" in skips["SUBF"]["reason"]

            assert skips["HIGHP"]["direction"] == "long"
            assert skips["HIGHP"]["reference_close"] == pytest.approx(600.0)
            assert skips["HIGHP"]["min_position_value"] == pytest.approx(50.0)
            assert "zero_share" in skips["HIGHP"]["reason"]

            # Sub-floor / zero-share rejections reclaim slots inside committee_decisions.policy_decisions.
            frozen = book.ledger.committee_decision(FRIDAY, runner._epoch_id, book.policy_id)
            assert frozen is not None
            decision_by_ticker = {row["ticker"]: row for row in frozen["policy_decisions"]}
            assert set(decision_by_ticker) == {"SUBF", "HIGHP", "CBRL"}
            assert decision_by_ticker["SUBF"]["decision"] == "rejected"
            assert decision_by_ticker["HIGHP"]["decision"] == "rejected"
            assert decision_by_ticker["CBRL"]["decision"] in {"accepted", "trimmed"}

            # Sibling CBRL executes cleanly at T+1 open with zero rejections.
            mon_bars = {
                ("CBRL", MONDAY): _raw_bar("CBRL", MONDAY, Decimal("67.39"), fetched_at=PROCESSED_MON),
            }
            exec_res = book.executor.execute_open_and_mark(
                MONDAY,
                runner._epoch_id,
                _StaticPriceSource(mon_bars, PROCESSED_MON),
                {},
                PROCESSED_MON,
            )
            assert exec_res.valid
            fills = book.ledger.read_fills(MONDAY, MONDAY)
            assert len(fills) == 1
            assert fills[0].quantity == 4
        finally:
            runner.close()

    def test_subfloor_top_candidate_does_not_consume_max_positions_slot(self) -> None:
        from dataclasses import replace

        from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
        from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
        from tradingagents.strategies.trading.portfolio_policy import (
            PortfolioPolicy,
            PortfolioPolicyConfig,
            PortfolioRiskContext,
        )

        profile = SIZE_PROFILES["5k"]
        cfg = replace(
            PortfolioPolicyConfig.from_size_profile(profile, DEFAULT_GENERATION_CONFIG.portfolio_policy),
            max_positions=1,
        )
        ctx = PortfolioRiskContext(
            portfolio_value=5_000.0,
            cash=5_000.0,
            positions=(),
            pending_positions=(),
            sectors={"HIGHP": "Technology", "CBRL": "Consumer"},
            annualized_volatility={"HIGHP": 0.25, "CBRL": 0.25},
            earnings_dates={},
            short_interest={},
            borrow_available={},
            margin_used=0.0,
            consumed_event_keys=frozenset(),
            config=cfg,
            net_equity=Decimal("5000"),
            buying_power=Decimal("5000"),
            min_position_value=Decimal("50"),
        )
        recs = [
            TradeRecommendation("HIGHP", "long", 0.10, 0.95, "top-price", ["earnings_call"]),
            TradeRecommendation("CBRL", "long", 0.10, 0.80, "affordable", ["earnings_call"]),
        ]
        policy = PortfolioPolicy()
        accepted, decisions = policy.evaluate(
            recs,
            ctx,
            reference_prices={"HIGHP": Decimal("600"), "CBRL": Decimal("50")},
        )
        assert [r.ticker for r in accepted] == ["CBRL"]
        by_tk = {d.ticker: d for d in decisions}
        assert by_tk["HIGHP"].decision == "rejected"
        assert "zero_share_truncation" in by_tk["HIGHP"].reason
        assert by_tk["CBRL"].decision == "accepted"
        assert [row["ticker"] for row in policy.last_sizing_skips] == ["HIGHP"]
