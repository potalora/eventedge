"""End-to-end RealWireReplay -> DataAcquisitionService -> DailyRunner tests for PR A.

Exercises the unmodified production pipeline against captured market tape and
HTTP wires with ZERO direct mocks of ``DataAcquisitionService`` or
``DailyRunner._screen_for_horizon``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timezone
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig
from tradingagents.strategies.data_sources import usaspending_source
from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
from tradingagents.strategies.execution.price_source import (
    AlpacaCorporateActionsSource,
    AlpacaSIPPriceSource,
)
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.trading_calendar import previous_session

_ET = ZoneInfo("America/New_York")
DAY1 = date(2026, 12, 7)
DAY2 = date(2026, 12, 8)


def _after_close(session: date) -> datetime:
    return datetime.combine(session, time(17, 0), _ET).astimezone(timezone.utc)


def _json_resp(req: httpx.Request, payload: Any, *, status: int = 200) -> httpx.Response:
    body = json.dumps(payload).encode("utf-8")
    return httpx.Response(
        status,
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        content=body,
        request=req,
    )


def _trailing_sessions(end_session: date, count: int) -> list[date]:
    days = [end_session]
    cur = end_session
    for _ in range(count - 1):
        cur = previous_session(cur)
        days.append(cur)
    return sorted(days)


def _alpaca_bar(session: date, *, close: float, volume: int, trades: int = 500) -> dict[str, Any]:
    stamp = datetime.combine(session, time.min, _ET).astimezone(timezone.utc)
    return {
        "t": stamp.isoformat().replace("+00:00", "Z"),
        "o": close,
        "h": round(close * 1.02, 4),
        "l": round(close * 0.98, 4),
        "c": close,
        "v": volume,
        "n": trades,
    }


def _real_price_source(now_utc: datetime) -> AlpacaSIPPriceSource:
    return AlpacaSIPPriceSource(
        sip_source=AlpacaHistoricalSIPSource(),
        actions_source=AlpacaCorporateActionsSource(now=lambda: now_utc),
        now=lambda: now_utc,
    )


def _patch_pipeline_clock(monkeypatch: pytest.MonkeyPatch, now_utc: datetime) -> None:
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now_utc if tz is None else now_utc.astimezone(tz)

    monkeypatch.setattr(daily_pipeline, "datetime", _FixedDateTime)


def _make_gemini_responder(
    prompts_seen: list[str],
    *,
    selected_tickers: list[str] | None = None,
) -> Any:
    def _respond(_model: str, body: dict[str, Any]) -> str:
        prompt_parts: list[str] = []
        for item in body.get("contents", []):
            for part in item.get("parts", []):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    prompt_parts.append(part["text"])
        prompt_text = "\n".join(prompt_parts)
        prompts_seen.append(prompt_text)

        sys_text = ""
        sys_inst = body.get("systemInstruction")
        if isinstance(sys_inst, dict):
            sys_text = " ".join(
                str(p.get("text", ""))
                for p in sys_inst.get("parts", [])
                if isinstance(p, dict)
            )
        combined = f"{sys_text}\n{prompt_text}".lower()
        if "portfolio committee" in combined or "contributing_strategies" in combined:
            tickers = selected_tickers or ["AAPL", "MSFT"]
            chosen = [tk for tk in tickers if tk in prompt_text]
            return json.dumps(
                [
                    {
                        "ticker": tk,
                        "direction": "long",
                        "confidence": 0.78,
                        "rationale": f"Verified liquid catalyst for {tk}.",
                        "contributing_strategies": ["earnings_call"],
                        "regime_alignment": "aligned",
                    }
                    for tk in chosen
                ]
            )
        return json.dumps(
            {
                "direction": "long",
                "score": 0.80,
                "reasoning": "Strong revenue beat and raised full-year guidance.",
                "evidence_claim": "Quarterly EPS beat estimates and management raised guidance.",
            }
        )

    return _respond


def _two_horizon_cohorts(tmp_path: Path, *, use_llm: bool) -> list[CohortConfig]:
    return [
        CohortConfig(
            name="horizon_30d_size_50k",
            state_dir=str(tmp_path / "horizon_30d_size_50k"),
            horizon="30d",
            size_profile="50k",
            use_llm=use_llm,
        ),
        CohortConfig(
            name="horizon_3m_size_50k",
            state_dir=str(tmp_path / "horizon_3m_size_50k"),
            horizon="3m",
            size_profile="50k",
            use_llm=use_llm,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Batched 20-Session SIP Liquidity Pre-Filter (Pre-LLM)
# ---------------------------------------------------------------------------


def test_e2e_sip_liquidity_prefilter_excludes_absent_and_penny_pre_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_utc = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_utc)
    sessions_20 = _trailing_sessions(DAY2, 20)
    gemini_prompts: list[str] = []
    liquidity_bar_calls: list[list[str]] = []

    pub_ts = int(datetime(2026, 12, 8, 14, 30, tzinfo=timezone.utc).timestamp())
    earnings_rows = [
        {"symbol": "PFX", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 0.90, "epsEstimate": 0.20},
        {"symbol": "PENNY", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 0.80, "epsEstimate": 0.20},
        {"symbol": "AAPL", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 2.40, "epsEstimate": 2.10},
        {"symbol": "MSFT", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 3.50, "epsEstimate": 3.10},
    ]

    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_utc,
        ticker_aliases={"MSFT": "AAPL"},
        gemini_responder=_make_gemini_responder(gemini_prompts, selected_tickers=["AAPL", "MSFT"]),
    ) as replay:
        orig_alpaca_bars = replay._handle_alpaca_bars

        def _http_override(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(req, {"earningsCalendar": earnings_rows})
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                sym = params.get("symbol", "")
                return _json_resp(
                    req,
                    [
                        {
                            "id": hash(sym) & 0xFFFF,
                            "headline": f"{sym} quarterly earnings beat expectations",
                            "summary": f"{sym} posted strong revenue and raised guidance.",
                            "source": "Reuters",
                            "datetime": pub_ts,
                            "url": f"https://example.test/{sym.lower()}",
                            "category": "company",
                        }
                    ],
                )
            if host == "api.finnhub.io" and path.endswith("/stock/peers"):
                return _json_resp(req, [])
            if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
                start_d = params.get("start", "")[:10]
                end_d = params.get("end", start_d)[:10]
                adj = (params.get("adjustment") or "raw").lower()
                syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
                if start_d < end_d and adj == "raw":
                    liquidity_bar_calls.append(syms)
                resp = orig_alpaca_bars(req, params)
                doc = json.loads(resp.content.decode("utf-8"))
                # PFX stays absent from Alpaca SIP; PENNY trades at $2.50 (< $5 floor).
                doc["bars"].pop("PFX", None)
                if "PENNY" in syms:
                    if start_d < end_d:
                        doc["bars"]["PENNY"] = [_alpaca_bar(d, close=2.50, volume=800_000) for d in sessions_20]
                    else:
                        doc["bars"]["PENNY"] = [_alpaca_bar(DAY2, close=2.50, volume=800_000)]
                return _json_resp(req, doc)
            return None

        replay.http_override = _http_override

        cfg = replace(
            DEFAULT_GENERATION_CONFIG,
            enabled_strategies=("earnings_call",),
            paper_ledger=replace(
                DEFAULT_GENERATION_CONFIG.paper_ledger,
                benchmark_symbols=("SPY", "BIL"),
            ),
        )
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=True),
            cfg,
            generation_id="gen-pra-e2e-liq",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_utc),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            results = runner.run_daily(DAY2.isoformat())

            assert len(liquidity_bar_calls) == 1
            assert set(liquidity_bar_calls[0]) == {"AAPL", "MSFT", "PENNY", "PFX"}

            assert len(results) == 2
            for row in results.values():
                assert row["error"] is False
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert not row.get("candidate_input_issues")
                staged_tickers = {s["ticker"] for s in row["signals"]}
                assert staged_tickers == {"AAPL", "MSFT"}

            # Neither PFX nor PENNY ever reached Gemini LLM analysis or committee.
            assert gemini_prompts
            assert all("PFX" not in p and "PENNY" not in p for p in gemini_prompts)
            assert any("AAPL" in p for p in gemini_prompts)
            assert any("MSFT" in p for p in gemini_prompts)

            health = runner._metric_store.read_strategy_health(
                runner._epoch_id, session=DAY2
            )
            assert len(health) == 2
            for rec in health:
                assert rec.strategy == "earnings_call"
                assert rec.status == "signals"
                assert rec.evidence["discovered_count"] == 4
                assert rec.evidence["admitted_count"] == 2
                assert rec.evidence["excluded_count"] == 2
                manifest = rec.evidence["admission_manifest"]
                excl_reasons = {row["ticker"]: row["reason"] for row in manifest["excluded"]}
                assert excl_reasons == {
                    "PFX": "illiquid_or_untradable",
                    "PENNY": "illiquid_or_untradable",
                }
                admitted_tickers = {row["ticker"] for row in manifest["admitted"]}
                assert admitted_tickers == {"AAPL", "MSFT"}


def test_e2e_sip_liquidity_prefilter_outage_defers_without_dropping_valid_stocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_utc = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_utc)
    gemini_prompts: list[str] = []
    pub_ts = int(datetime(2026, 12, 8, 14, 30, tzinfo=timezone.utc).timestamp())

    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_utc,
        gemini_responder=_make_gemini_responder(gemini_prompts, selected_tickers=["AAPL"]),
    ) as replay:
        def _http_override(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(
                    req,
                    {
                        "earningsCalendar": [
                            {
                                "symbol": "AAPL",
                                "date": DAY2.isoformat(),
                                "year": 2026,
                                "quarter": 4,
                                "hour": "bmo",
                                "epsActual": 2.40,
                                "epsEstimate": 2.10,
                            }
                        ]
                    },
                )
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                return _json_resp(
                    req,
                    [
                        {
                            "id": 101,
                            "headline": "AAPL quarterly earnings beat expectations",
                            "summary": "Apple posted strong revenue and raised guidance.",
                            "source": "Reuters",
                            "datetime": pub_ts,
                            "url": "https://example.test/aapl",
                            "category": "company",
                        }
                    ],
                )
            if host == "api.finnhub.io" and path.endswith("/stock/peers"):
                return _json_resp(req, [])
            if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
                start_d = params.get("start", "")[:10]
                end_d = params.get("end", start_d)[:10]
                if start_d < end_d and (params.get("adjustment") or "raw").lower() == "raw":
                    return _json_resp(req, {"message": "upstream outage"}, status=500)
            return None

        replay.http_override = _http_override

        cfg = replace(
            DEFAULT_GENERATION_CONFIG,
            enabled_strategies=("earnings_call",),
            paper_ledger=replace(
                DEFAULT_GENERATION_CONFIG.paper_ledger,
                benchmark_symbols=("SPY", "BIL"),
            ),
        )
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=True),
            cfg,
            generation_id="gen-pra-e2e-outage",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_utc),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            results = runner.run_daily(DAY2.isoformat())
            for row in results.values():
                assert row["error"] is False
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert {s["ticker"] for s in row["signals"]} == {"AAPL"}


# ---------------------------------------------------------------------------
# 2. Multi-Session Upstream Dedup, Cutoff-Late Carryover & Partial Replay
# ---------------------------------------------------------------------------


def test_e2e_multi_session_upstream_dedup_carryover_and_partial_replay_determinism(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timely_ts = int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())  # 10:00 ET (before 16:00 ET)
    late_ts = int(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc).timestamp())  # 16:30 ET (after 16:00 ET)

    # MSFT (timely Day 1) and GD (cutoff-late Day 1): neither is in the supply_chain universe,
    # so Day-2 Finnhub /company-news HTTP requests for MSFT drop cleanly to ZERO!
    earnings_rows = [
        {
            "symbol": "MSFT",
            "date": DAY1.isoformat(),
            "year": 2026,
            "quarter": 4,
            "hour": "bmo",
            "epsActual": 3.60,
            "epsEstimate": 3.10,
        },
        {
            "symbol": "GD",
            "date": DAY1.isoformat(),
            "year": 2026,
            "quarter": 4,
            "hour": "amc",
            "epsActual": 4.20,
            "epsEstimate": 3.70,
        },
    ]

    def _build_override(news_calls: list[str]) -> Any:
        def _http_override(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(req, {"earningsCalendar": earnings_rows})
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                sym = params.get("symbol", "")
                news_calls.append(sym)
                if sym not in {"MSFT", "GD"}:
                    return _json_resp(req, [])
                ts = timely_ts if sym == "MSFT" else late_ts
                return _json_resp(
                    req,
                    [
                        {
                            "id": 201 if sym == "MSFT" else 202,
                            "headline": f"{sym} Q4 results exceed outlook",
                            "summary": f"{sym} raised full-year guidance.",
                            "source": "Reuters",
                            "datetime": ts,
                            "url": f"https://example.test/{sym.lower()}-q4",
                            "category": "company",
                        }
                    ],
                )
            if host == "api.finnhub.io" and path.endswith("/stock/peers"):
                return _json_resp(req, [])
            return None

        return _http_override

    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("earnings_call",),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
        ),
    )

    # --- Day 1 (2026-12-07): MSFT timely, GD cutoff-late ---
    day1_news: list[str] = []
    day1_prompts: list[str] = []
    now_d1 = _after_close(DAY1)
    _patch_pipeline_clock(monkeypatch, now_d1)
    with RealWireReplay(
        session_date=DAY1.isoformat(),
        now=now_d1,
        ticker_aliases={"MSFT": "AAPL", "GD": "LMT"},
        gemini_responder=_make_gemini_responder(day1_prompts, selected_tickers=["MSFT"]),
        http_override=_build_override(day1_news),
    ):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=True),
            cfg,
            generation_id="gen-pra-e2e-dedup",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d1),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            assert {"MSFT", "GD"} <= set(day1_news)
            for name, row in res_d1.items():
                assert row["error"] is False
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                late_ids = set(row["cutoff_late"])
                by_ticker = {s["ticker"]: s["signal_id"] for s in row["signals"]}
                assert set(by_ticker) == {"MSFT", "GD"}
                assert by_ticker["MSFT"] not in late_ids, f"{name}: MSFT must be timely on Day 1"
                assert by_ticker["GD"] in late_ids, f"{name}: GD must be cutoff-late on Day 1"

    # --- Day 2 (2026-12-08) Run 1: 30d completes, 3m fails staging once ---
    day2_news_run1: list[str] = []
    day2_prompts_run1: list[str] = []
    now_d2 = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_d2)
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        ticker_aliases={"MSFT": "AAPL", "GD": "LMT"},
        gemini_responder=_make_gemini_responder(day2_prompts_run1, selected_tickers=["GD"]),
        http_override=_build_override(day2_news_run1),
    ):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=True),
            cfg,
            generation_id="gen-pra-e2e-dedup",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d2),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            orig_stage = runner._stage_cohort
            failed_3m_once = False

            def _fail_3m_once(book, state, *args, **kwargs):
                nonlocal failed_3m_once
                if book.config.horizon == "3m" and not failed_3m_once:
                    failed_3m_once = True
                    raise RuntimeError("simulated transient 3m staging crash")
                return orig_stage(book, state, *args, **kwargs)

            monkeypatch.setattr(runner, "_stage_cohort", _fail_3m_once)
            res_d2_partial = runner.run_daily(DAY2.isoformat())

            # Day-1 timely MSFT skipped upstream in Finnhub news AND pre-LLM!
            assert "MSFT" not in day2_news_run1
            assert "GD" in day2_news_run1
            assert all("MSFT" not in p for p in day2_prompts_run1)

            assert res_d2_partial["horizon_30d_size_50k"]["error"] is False
            assert res_d2_partial["horizon_30d_size_50k"]["staging_valid"] is True
            assert res_d2_partial["horizon_30d_size_50k"]["degraded"] is False
            assert res_d2_partial["horizon_3m_size_50k"]["error"] is True

            # GD cutoff-late carryover reached Day 2 timely staging in 30d!
            d2_30d_sigs = res_d2_partial["horizon_30d_size_50k"]["signals"]
            assert [s["ticker"] for s in d2_30d_sigs] == ["GD"]
            assert not res_d2_partial["horizon_30d_size_50k"]["cutoff_late"]

            health_d2_before = {
                rec.policy_id: rec
                for rec in runner._metric_store.read_strategy_health(
                    runner._epoch_id, session=DAY2
                )
            }
            for rec in health_d2_before.values():
                assert rec.evidence["discovered_count"] == 2
                excl = {row["ticker"]: row["reason"] for row in rec.evidence["admission_manifest"]["excluded"]}
                assert excl == {"MSFT": "prior_evaluated"}
                assert rec.evidence["source_coverage"]["finnhub"]["earnings_news_skipped_prior"] == 1

    # --- Day 2 (2026-12-08) Partial Replay: 30d already completed, 3m resumes ---
    day2_news_replay: list[str] = []
    day2_prompts_replay: list[str] = []
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        ticker_aliases={"MSFT": "AAPL", "GD": "LMT"},
        gemini_responder=_make_gemini_responder(day2_prompts_replay, selected_tickers=["GD"]),
        http_override=_build_override(day2_news_replay),
    ):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=True),
            cfg,
            generation_id="gen-pra-e2e-dedup",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d2),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res_d2_replay = runner.run_daily(DAY2.isoformat())

            # Partial replay must NOT trigger immutable health_id conflict or re-fetch MSFT!
            assert "MSFT" not in day2_news_replay
            assert all("MSFT" not in p for p in day2_prompts_replay)
            for name, row in res_d2_replay.items():
                assert row["error"] is False, f"{name} failed on partial replay: {row}"
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert [s["ticker"] for s in row["signals"]] == ["GD"]
            assert res_d2_replay["horizon_30d_size_50k"]["replayed"] is True
            assert res_d2_replay["horizon_3m_size_50k"]["replayed"] is False

            health_d2_after = {
                rec.policy_id: rec
                for rec in runner._metric_store.read_strategy_health(
                    runner._epoch_id, session=DAY2
                )
            }
            assert set(health_d2_after) == set(health_d2_before)
            for pid, rec in health_d2_after.items():
                assert rec.evidence["admission_manifest"] == health_d2_before[pid].evidence["admission_manifest"]
                assert rec.evidence["source_coverage"] == health_d2_before[pid].evidence["source_coverage"]


# ---------------------------------------------------------------------------
# 3. Deferred govt_contracts Cap-Norm Manifest Preservation (Prior & Blocked)
# ---------------------------------------------------------------------------


def test_e2e_deferred_govt_contracts_preserves_prior_and_blocked_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    awards = [
        {
            "internal_id": 990001,
            "generated_internal_id": "CONT_AWD_E2E_LMT_0001",
            "Award ID": "E2E-LMT-0001",
            "Recipient Name": "LOCKHEED MARTIN CORPORATION",
            "Recipient UEI": "H7PNSVNN5827",
            "recipient_id": "lmt-hash-1",
            "Award Amount": 2_500_000_000.0,
            "Awarding Agency": "Department of Defense",
            "Base Obligation Date": "2026-12-04",
            "Start Date": "2026-12-04",
            "Last Modified Date": "2026-12-04 12:00:00",
        },
        {
            "internal_id": 990002,
            "generated_internal_id": "CONT_AWD_E2E_GD_0002",
            "Award ID": "E2E-GD-0002",
            "Recipient Name": "GENERAL DYNAMICS CORPORATION",
            "Recipient UEI": "SMNWM6HN79X5",
            "recipient_id": "gd-hash-2",
            "Award Amount": 3_000_000_000.0,
            "Awarding Agency": "Department of Defense",
            "Base Obligation Date": "2026-12-04",
            "Start Date": "2026-12-04",
            "Last Modified Date": "2026-12-04 12:00:00",
        },
    ]

    def _usa_override(req: httpx.Request) -> httpx.Response | None:
        host, path = req.url.host, req.url.path
        if host == "api.usaspending.gov" and path.endswith("/search/spending_by_award/"):
            return _json_resp(
                req,
                {"results": awards, "page_metadata": {"page": 1, "hasNext": False}},
            )
        if host == "api.usaspending.gov" and "/awards/" in path:
            award_key = path.rstrip("/").split("/awards/", 1)[1]
            for row in awards:
                if row["generated_internal_id"] == award_key:
                    return _json_resp(
                        req,
                        {
                            "id": row["internal_id"],
                            "generated_unique_award_id": award_key,
                            "piid": row["Award ID"],
                            "recipient": {
                                "recipient_hash": row["recipient_id"],
                                "recipient_name": row["Recipient Name"],
                                "recipient_uei": row["Recipient UEI"],
                                "parent_recipient_name": row["Recipient Name"],
                                "parent_recipient_uei": row["Recipient UEI"],
                            },
                        },
                    )
        return None

    # GD is intentionally NOT in yfinance_ticker_info_equity_etf.json; if blocked_tickers
    # failed to exclude GD pre-profile-fetch, RealWireReplay._yf_get_info would raise KeyError!
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("govt_contracts",),
        blocked_tickers=("GD",),
        usaspending=replace(
            DEFAULT_GENERATION_CONFIG.usaspending,
            scoring_mode="cap_normalized",
            min_award_amount=10_000_000.0,
            min_award_to_mcap=0.001,
            full_score_ratio=0.05,
        ),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
        ),
    )

    # --- Day 1 (2026-12-07): LMT admitted after deferred cap-norm; GD blocked pre-profile-fetch ---
    now_d1 = _after_close(DAY1)
    _patch_pipeline_clock(monkeypatch, now_d1)
    obs_d1 = datetime.combine(DAY1, time(15, 0), _ET).astimezone(timezone.utc)

    class _ObsD1(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return obs_d1 if tz is None else obs_d1.astimezone(tz)

    monkeypatch.setattr(usaspending_source, "datetime", _ObsD1)
    with RealWireReplay(
        session_date=DAY1.isoformat(),
        now=now_d1,
        http_override=_usa_override,
    ):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=False),
            cfg,
            generation_id="gen-pra-e2e-govt",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d1),
            strategies=[GovtContractsStrategy()],
        ) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            for row in res_d1.values():
                assert row["error"] is False
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert [s["ticker"] for s in row["signals"]] == ["LMT"]

            health_d1 = runner._metric_store.read_strategy_health(
                runner._epoch_id, session=DAY1
            )
            assert len(health_d1) == 2
            for rec in health_d1:
                assert rec.strategy == "govt_contracts"
                assert rec.status == "signals"
                assert "cap_normalization_deferred" not in rec.evidence
                assert rec.evidence["discovered_count"] == 2
                assert rec.evidence["admitted_count"] == 1
                assert rec.evidence["excluded_count"] == 1
                manifest = rec.evidence["admission_manifest"]
                assert {r["ticker"] for r in manifest["discovered"]} == {"LMT", "GD"}
                assert {r["ticker"]: r["reason"] for r in manifest["excluded"]} == {
                    "GD": "blocked_ticker"
                }

    # --- Day 2 (2026-12-08): LMT prior_evaluated + GD blocked_ticker -> discovered_count still 2! ---
    now_d2 = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_d2)
    obs_d2 = datetime.combine(DAY2, time(15, 0), _ET).astimezone(timezone.utc)

    class _ObsD2(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return obs_d2 if tz is None else obs_d2.astimezone(tz)

    monkeypatch.setattr(usaspending_source, "datetime", _ObsD2)
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        http_override=_usa_override,
    ):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=False),
            cfg,
            generation_id="gen-pra-e2e-govt",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d2),
            strategies=[GovtContractsStrategy()],
        ) as runner:
            res_d2 = runner.run_daily(DAY2.isoformat())
            for row in res_d2.values():
                assert row["error"] is False
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["signals"] == []

            health_d2 = runner._metric_store.read_strategy_health(
                runner._epoch_id, session=DAY2
            )
            assert len(health_d2) == 2
            for rec in health_d2:
                assert rec.strategy == "govt_contracts"
                assert rec.status == "legitimate_no_event"
                assert rec.signal_count == 0
                assert "cap_normalization_deferred" not in rec.evidence
                assert rec.evidence["discovered_count"] == 2
                assert rec.evidence["admitted_count"] == 0
                assert rec.evidence["excluded_count"] == 2
                manifest = rec.evidence["admission_manifest"]
                assert {r["ticker"] for r in manifest["discovered"]} == {"LMT", "GD"}
                assert {r["ticker"]: r["reason"] for r in manifest["excluded"]} == {
                    "LMT": "prior_evaluated",
                    "GD": "blocked_ticker",
                }


@pytest.mark.parametrize(
    "tampered_payload",
    [
        {"reason_code": "insufficient_history", "extra": "tamper"},
        {"reason_code": "insufficient_history", "severity": "bogus"},
        {"reason_code": "bogus_code", "severity": "isolated"},
    ],
)
def test_tampered_isolated_candidate_issue_fails_closed_on_completed_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tampered_payload: dict[str, Any],
) -> None:
    """Tampered volatility_history/insufficient_history must never fail open to isolated on replay."""
    from types import SimpleNamespace
    from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
    from tradingagents.strategies.orchestration.daily_pipeline import _issue_reference

    # Direct _issue_reference guard: explicit invalid severity fails closed as provider_outage.
    bad_obj = SimpleNamespace(
        issue_id="candidate_input_issue_" + "a" * 32,
        epoch_id="epoch-1",
        session=DAY1,
        dependency_kind="volatility_history",
        reason_code="insufficient_history",
        severity="bogus",
        ticker="IPO",
    )
    assert _issue_reference(bad_obj, ["c1"])["severity"] == "provider_outage"

    now_d1 = _after_close(DAY1)
    _patch_pipeline_clock(monkeypatch, now_d1)
    cfg = replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=("commodity_macro",))
    with RealWireReplay(session_date=DAY1.isoformat(), now=now_d1):
        with DailyRunner(
            _two_horizon_cohorts(tmp_path, use_llm=False),
            cfg,
            generation_id="gen-pra-tamper",
            generation_commit="pra-e2e-commit",
            state_dir=tmp_path,
            price_source=_real_price_source(now_d1),
            strategies=[CommodityMacroStrategy()],
        ) as runner:
            res = runner.run_daily(DAY1.isoformat())
            assert all(not r["error"] and r["staging_valid"] for r in res.values())
            assert runner._epoch_id is not None

            # Insert a tampered volatility_history/insufficient_history row directly in SQLite.
            with runner._metric_store.db.transaction(immediate=True) as conn:
                conn.execute(
                    """INSERT INTO candidate_input_issues (
                           issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "candidate_input_issue_" + "b" * 32,
                        runner._epoch_id,
                        DAY1.isoformat(),
                        "volatility_history",
                        "IPO",
                        json.dumps(tampered_payload),
                        now_d1.isoformat(),
                    ),
                )

            # Replaying the completed session must fail closed (staging_valid=False, severity=provider_outage).
            replay_res = runner.run_daily(DAY1.isoformat())
            assert len(replay_res) == 2
            for row in replay_res.values():
                assert row["staging_valid"] is False
                assert row["degraded"] is True
                issues = row.get("candidate_input_issues") or []
                ipo_issues = [i for i in issues if i["ticker"] == "IPO"]
                assert len(ipo_issues) == 1
                assert ipo_issues[0]["severity"] == "provider_outage"
