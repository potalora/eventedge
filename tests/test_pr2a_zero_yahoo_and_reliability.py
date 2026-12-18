"""Dedicated PR 2A regression tests for Zero-Yahoo and source reliability invariants."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.config import CohortConfig, GenerationConfig, SIZE_PROFILES, USASpendingConfig
from tradingagents.strategies.data_sources.cftc_source import CFTCSource, _report_freshness_scope
from tradingagents.strategies.data_sources.drought_monitor_source import DroughtMonitorSource
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.fred_source import FREDSource
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.execution.models import (
    CorporateAction,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.price_source import (
    AlpacaCorporateActionsSource,
    CorporateActionValidationError,
)
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig
from tradingagents.strategies.trading_calendar import (
    exchange_date,
    next_session,
    previous_session,
    session_close,
    session_open,
)

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


# ---------------------------------------------------------------------------
# R11: AlpacaCorporateActionsSource edge cases (foreign/currency/due_bill/etc.)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"foreign": True}, None),
        ({"foreign": True, "currency": ""}, None),
        ({"currency": "CAD"}, "non-USD cash dividend unsupported"),
        ({"foreign": True, "currency": "CAD"}, "non-USD cash dividend unsupported"),
    ],
)
def test_r11_alpaca_corporate_actions_rejects_foreign_and_non_usd(
    monkeypatch, overrides, match
) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-alpaca-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-alpaca-secret")
    session = date(2026, 8, 10)
    now_utc = session_close(session) + timedelta(minutes=20)
    row = {
        "id": "ca-div-1",
        "symbol": "AAPL",
        "ex_date": session.isoformat(),
        "record_date": (session + timedelta(days=1)).isoformat(),
        "payable_date": (session + timedelta(days=10)).isoformat(),
        "rate": 0.25,
        "foreign": False,
        "currency": "USD",
        **overrides,
    }
    src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(
            200,
            json={
                "corporate_actions": {"cash_dividends": [row]},
                "next_page_token": None,
            },
        ),
    )
    if match is None:
        actions = src.get_corporate_actions(["AAPL"], session)
        assert len(actions) == 1
        assert actions[0].cash_per_share == Decimal("0.25")
        assert actions[0].payment_date == session + timedelta(days=10)
    else:
        with pytest.raises(CorporateActionValidationError, match=match):
            src.get_corporate_actions(["AAPL"], session)


@pytest.mark.parametrize(
    "overrides",
    [
        {"due_bill_redemption_date": "2026-08-12"},
        {"due_bill_on_date": "2026-08-09"},
        {"due_bill_off_date": "2026-08-11"},
        {"sub_type": "return_of_capital"},
        {"payable_date": "2026-08-09"},
    ],
)
def test_r11_alpaca_corporate_actions_withholds_unverified_payment_dates(
    monkeypatch, overrides
) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-alpaca-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-alpaca-secret")
    session = date(2026, 8, 10)
    now_utc = session_close(session) + timedelta(minutes=20)
    base_row = {
        "id": "ca-div-2",
        "symbol": "AAPL",
        "ex_date": session.isoformat(),
        "payable_date": (session + timedelta(days=10)).isoformat(),
        "rate": 0.25,
        "foreign": False,
        "currency": "USD",
        **overrides,
    }
    payload_resp = {
        "corporate_actions": {"cash_dividends": [base_row]},
        "next_page_token": None,
    }
    terms_calls: list[dict] = []

    def _terms_fetcher(_url, *, params=None, headers=None, timeout=None):
        terms_calls.append({"params": params, "timeout": timeout})
        return payload_resp

    src = AlpacaCorporateActionsSource(
        now=lambda: now_utc,
        get=lambda *_a, **_kw: httpx.Response(200, json=payload_resp),
        payment_terms_fetcher=_terms_fetcher,
    )
    actions = src.get_corporate_actions(["AAPL"], session)
    assert len(actions) == 1
    assert actions[0].payment_date is None

    unpaid = replace(actions[0], payment_date=None)
    enriched = src.enrich_dividend_payment_terms([unpaid], session=session)
    assert len(terms_calls) == 1
    assert len(enriched) == 1
    assert enriched[0].payment_date is None


def test_r11_alpaca_corporate_actions_late_cutoff_withholds_payment_date(monkeypatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-alpaca-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-alpaca-secret")
    session = date(2026, 8, 10)
    # Next session open is already reached -> late_payment=True strips payable_date.
    late_now = session_open(next_session(session)) + timedelta(minutes=1)
    row = {
        "id": "ca-div-3",
        "symbol": "AAPL",
        "ex_date": session.isoformat(),
        "payable_date": (session + timedelta(days=10)).isoformat(),
        "rate": 0.25,
        "foreign": False,
        "currency": "USD",
    }
    src = AlpacaCorporateActionsSource(
        now=lambda: late_now,
        get=lambda *_a, **_kw: httpx.Response(
            200,
            json={
                "corporate_actions": {"cash_dividends": [row]},
                "next_page_token": None,
            },
        ),
    )
    actions = src.get_corporate_actions(["AAPL"], session)
    assert len(actions) == 1
    assert actions[0].payment_date is None


# ---------------------------------------------------------------------------
# R3: Scalar candidate_annualized_volatility + legacy dict fallback
# ---------------------------------------------------------------------------


def test_r3_resolve_staged_volatility_reads_scalar_and_legacy_dict(tmp_path: Path) -> None:
    session = date(2026, 8, 10)
    due_session = next_session(session)
    now_utc = session_close(session) + timedelta(minutes=20)
    ledger = PortfolioLedger(tmp_path / "ledger.db", "horizon_30d_size_50k", Decimal("50000"))
    try:
        for ticker, sig_id, intent_id, meta in (
            (
                "AAPL",
                "sig-scalar",
                "int-scalar",
                {"sector": "Technology", "candidate_annualized_volatility": 0.28},
            ),
            (
                "MSFT",
                "sig-legacy",
                "int-legacy",
                {"sector": "Technology", "annualized_volatility": {"MSFT": 0.34}},
            ),
        ):
            ledger.record_signal(
                SignalRecord(
                    signal_id=sig_id,
                    epoch_id="ep1",
                    policy_id="foundation-30d",
                    event_key=f"ek:{ticker}",
                    strategy="earnings_call",
                    ticker=ticker,
                    direction="long",
                    event_at=now_utc,
                    observed_at=now_utc,
                    reference_session=session,
                    reference_close=Decimal("100"),
                    decision_at=now_utc,
                    evidence_hash=f"hash-{ticker}",
                )
            )
            ledger.stage_intent(
                OrderIntent(
                    intent_id=intent_id,
                    signal_ids=(sig_id,),
                    cohort_id="horizon_30d_size_50k",
                    side="buy",
                    requested_qty=10,
                    created_at=now_utc,
                    eligible_session=due_session,
                    price_rule="next_session_open",
                    status="pending",
                    stop_price=None,
                    external_order_id=None,
                ),
                meta=meta,
            )

        executor = SessionExecutor(
            ledger, DEFAULT_GENERATION_CONFIG, size_profile=SIZE_PROFILES["50k"]
        )
        resolved = executor._resolve_staged_volatility_evidence(due_session, "ep1")
        assert resolved == pytest.approx({"AAPL": 0.28, "MSFT": 0.34})
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# R4: _prefetch_govt_market_caps anti-lookahead observed_date bound
# ---------------------------------------------------------------------------


def test_r4_prefetch_govt_market_caps_observed_date_anti_lookahead(tmp_path: Path) -> None:
    session = date(2026, 8, 10)
    prev_day = previous_session(session).isoformat()
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized", min_award_amount=10_000_000.0),
    )
    cohort = CohortConfig("horizon_3m_size_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False)

    class StubEnrichment:
        name = "enrichment"

        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, tickers: list[str]) -> dict[str, object]:
            return {
                "profiles": {
                    tk: {"market_cap": 500_000_000.0, "sector": "Industrials"}
                    for tk in tickers
                }
            }

    from tradingagents.strategies.data_sources.registry import DataSourceRegistry

    contracts = [
        {
            "award_id": "AWD-1",
            "award_key": "k-1",
            "amount": 25_000_000.0,
            "base_obligation_date": session.isoformat(),
            "observed_at": f"{session.isoformat()}T18:00:00Z",
            "award_scope": "new_awards_only",
            "amount_basis": "cumulative_award_obligations",
            "verified": True,
            "ticker": "KTOS",
            "recipient_identity_status": "verified",
        }
    ]
    with patch(
        "tradingagents.strategies.modules.govt_contracts.resolve_govt_contract_issuer",
        return_value={"verified": True, "ticker": "KTOS"},
    ):
        for processed_at, expected_obs in (
            (session_close(session) + timedelta(minutes=20), session.isoformat()),
            (
                session_open(next_session(session)) + timedelta(minutes=5),
                exchange_date(session_open(next_session(session)) + timedelta(minutes=5)).isoformat(),
            ),
        ):
            sub_dir = tmp_path / ("on_time" if expected_obs == session.isoformat() else "late")
            reg = DataSourceRegistry()
            reg.register(StubEnrichment())
            acq = DataAcquisitionService(cfg, registry=reg)
            runner = DailyRunner(
                [replace(cohort, state_dir=str(sub_dir))],
                cfg,
                generation_id="gen_r4",
                generation_commit="a" * 40,
                state_dir=sub_dir,
                data_acquisition=acq,
            )
            try:
                shared_data = {"usaspending": {"data": {"contracts": contracts}}}
                profiles, errs = runner._prefetch_govt_market_caps(
                    session.isoformat(), session, processed_at, shared_data, (), time.monotonic() + 60.0
                )
                if expected_obs == session.isoformat():
                    assert errs == {}
                else:
                    assert errs == {"KTOS": {"status": "non_causal", "reason_code": "non_causal_market_cap"}}
                assert profiles
                mcap_entry = shared_data["market_caps"]["KTOS"]
                assert mcap_entry["as_of_date"] == expected_obs
            finally:
                runner.close()


# ---------------------------------------------------------------------------
# R7: USASpending detail_lookups_skipped > 0 emits explicit partial/provider_error
# ---------------------------------------------------------------------------


def test_r7_fetch_usaspending_detail_lookups_skipped_sets_partial_provider_error() -> None:
    class _ContractList(list):
        def __init__(self, items, coverage):
            super().__init__(items)
            self.coverage = coverage

    contracts = _ContractList(
        [{"award_id": "AWD-1", "amount": 60_000_000.0}],
        coverage={
            "complete": True,
            "issuer_attribution": {
                "detail_lookups_performed": 5,
                "lookup_failures": 0,
                "identity_mismatches": 0,
                "detail_lookups_skipped": 2,
            },
        },
    )

    class CapExceededSource(USASpendingSource):
        def get_recent_large_contracts(self, **_kwargs):
            return contracts

    svc = DataAcquisitionService(
        {},
        registry=SimpleNamespace(get=lambda n: CapExceededSource() if n == "usaspending" else None),
    )
    payload = svc.fetch_usaspending_data("2026-08-10")
    assert payload["error"] == "USASpending recipient identity detail lookup cap exceeded"
    assert payload["_coverage"]["status"] == "partial"
    assert payload["_coverage"]["reason_code"] == "provider_error"
    assert len(payload["data"]["contracts"]) == 1


# ---------------------------------------------------------------------------
# R14 / R15: Drought timeout, FRED <= 5 trailing '.', CFTC Tuesday-holiday Wed
# ---------------------------------------------------------------------------


def test_r14_r15_drought_timeout_fred_trailing_placeholders_and_cftc_holiday_wed(monkeypatch) -> None:
    seen_timeouts: list[object] = []

    def _drought_req(*_args, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        return httpx.Response(
            200,
            json=[
                {"stateAbbreviation": "IA", "statisticFormatID": 2, "mapDate": "2026-08-04", "none": 50.0, "d0": 20.0, "d1": 15.0, "d2": 10.0, "d3": 5.0, "d4": 0.0}
            ],
        )

    dm = DroughtMonitorSource()
    with (
        patch("tradingagents.strategies.data_sources.drought_monitor_source.current_session_date", return_value="2026-08-10"),
        patch("tradingagents.strategies.data_sources.drought_monitor_source.provider_request", side_effect=_drought_req),
    ):
        dm.fetch_drought_severity(["IA"], "2026-08-03", "2026-08-10", vintage_as_of="2026-08-10")
    assert seen_timeouts == [(5.0, 15.0)]
    assert FREDSource._MAX_TRAILING_PLACEHOLDERS == 5

    # FRED: 5 trailing '.' with earlier finite reading -> valid partial trailing placeholder.
    # 6 trailing '.' -> rejected as invalid_response!
    from tradingagents.strategies.data_sources import http_client

    def make_resp(n_trailing: int) -> httpx.Response:
        obs = [{"date": "2026-08-03", "value": "4.25", "realtime_start": "2026-08-10", "realtime_end": "2026-08-10"}]
        for idx in range(n_trailing):
            day = (date(2026, 8, 4) + timedelta(days=idx)).isoformat()
            obs.append({"date": day, "value": ".", "realtime_start": "2026-08-10", "realtime_end": "2026-08-10"})
        return httpx.Response(200, json={"count": len(obs), "offset": 0, "limit": 100000, "observations": obs})

    fred = FREDSource(api_key="fred-test-key")
    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: make_resp(5))
    series_ok = fred.fetch_series("VIXCLS", "2026-08-03", "2026-08-10")
    assert FREDSource._has_explicit_trailing_placeholder(series_ok) is True

    monkeypatch.setattr(http_client, "httpx_request", lambda *_a, **_kw: make_resp(6))
    with pytest.raises(SourceFetchError) as exc_info:
        fred.fetch_series("VIXCLS", "2026-08-03", "2026-08-11")
    assert exc_info.value.reason_code == "invalid_response"

    # CFTC R15: Tuesday-holiday Wednesday report (expected Tuesday 2026-06-30 + 1d = 2026-07-01) accepted,
    # while Thursday (expected Tuesday + 2d = 2026-07-02) is rejected.
    import pandas as pd
    from tradingagents.strategies.data_sources.cftc_source import (
        COL_DATE,
        COL_MARKET,
        COL_MM_LONG,
        COL_MM_SHORT,
        COMMODITY_CODES,
    )

    prior_days = [(date(2026, 6, 30) - timedelta(days=7 * i)).isoformat() for i in range(1, 52)]

    def _cftc_df(latest_day: str) -> pd.DataFrame:
        rows = []
        for market in COMMODITY_CODES.values():
            for idx, day in enumerate([latest_day, *prior_days]):
                rows.append({
                    COL_MARKET: market,
                    COL_DATE: day,
                    COL_MM_LONG: float(1000 + idx),
                    COL_MM_SHORT: 500.0,
                })
        df = pd.DataFrame(rows)
        df.attrs["acquired_at"] = "2026-07-06T22:00:00+00:00"
        return df

    cftc = CFTCSource()
    with (
        patch("tradingagents.strategies.data_sources.cftc_source.acquisition_time", return_value="2026-07-06T22:00:00+00:00"),
        patch("tradingagents.strategies.data_sources.cftc_source.current_session_date", return_value="2026-07-06"),
        patch.object(cftc, "_fetch_raw_report", return_value=_cftc_df("2026-07-01")),
    ):
        wed_res = cftc.fetch({"type": "cot_positioning", "as_of": "2026-07-06", "vintage_as_of": "2026-07-06"})
    assert wed_res["coverage"]["complete"] is True
    assert wed_res["gold"]["observation_date"] == "2026-07-01"

    with (
        patch("tradingagents.strategies.data_sources.cftc_source.acquisition_time", return_value="2026-07-06T22:00:00+00:00"),
        patch("tradingagents.strategies.data_sources.cftc_source.current_session_date", return_value="2026-07-06"),
        patch.object(cftc, "_fetch_raw_report", return_value=_cftc_df("2026-07-02")),
        pytest.raises(SourceFetchError, match="incomplete"),
    ):
        cftc._dispatch_cot_positioning({"as_of": "2026-07-06", "vintage_as_of": "2026-07-06"})


# ---------------------------------------------------------------------------
# CLI 1-shot retry on transient outcome == "incomplete"
# ---------------------------------------------------------------------------


def test_cli_run_retries_once_on_incomplete_and_succeeds(
    tmp_path: Path, monkeypatch, capsys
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
    assert cli.main(["start", "retry test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    session = "2026-10-14"
    attempts = [0]
    sleeps: list[float] = []

    class RetryCompletingRunner:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def run_daily(self, trading_date: str):
            attempts[0] += 1
            staged_limit = 12 if attempts[0] == 1 else 16
            db = GenerationDB(state_dir / GENERATION_DB_FILENAME)
            with db.transaction(immediate=True) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO metric_epochs
                       (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json)
                       VALUES ('ep1', 'gen_001', 2, 'open', ?, NULL, '{}')""",
                    (trading_date,),
                )
                for idx, cid in enumerate(CANONICAL_COHORTS):
                    conn.execute(
                        """INSERT OR REPLACE INTO session_runs
                           (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at)
                           VALUES (?, ?, ?, 1, '', ?, ?)""",
                        (f"sr:{cid}", cid, trading_date, trading_date, trading_date),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO account_snapshots
                           (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash,
                            long_market_value, short_liability, gross_exposure, net_exposure,
                            margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                            slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost,
                            dividend_cash, net_equity, high_water_mark, valid, invalid_reason)
                           VALUES (?, ?, 'ep1', ?, ?, '10000', '0', '0', '0', '0',
                                   '0', '10000', '0', '0', '10000', '0', '0', '0', '0', '0',
                                   '0', '10000', '10000', 1, '')""",
                        (f"snap:{cid}", cid, trading_date, trading_date),
                    )
                    if idx < staged_limit:
                        horizon = cid.split("_")[1]
                        conn.execute(
                            """INSERT OR REPLACE INTO staging_runs
                               (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest)
                               VALUES (?, ?, ?, 'ep1', ?, ?, '')""",
                            (f"st:{cid}", cid, trading_date, f"foundation-{horizon}", trading_date),
                        )
            return {}

    monkeypatch.setattr(cli, "DailyRunner", RetryCompletingRunner)
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))
    rc = cli.main(["run", "--repo-root", str(repo), "--date", session, "--incomplete-retry-delay-s", "0.5"])
    assert rc == 0
    assert attempts[0] == 2
    assert sleeps == [0.5]
