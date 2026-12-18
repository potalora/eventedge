"""End-to-end RealWireReplay -> DataAcquisitionService -> DailyRunner tests for PR B.

Exercises the unmodified production pipeline against captured market tape and
HTTP wires with ZERO direct mocks of ``DataAcquisitionService`` or
``DailyRunner._screen_for_horizon``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timezone
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, GenerationConfig, RiskGateSettings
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
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.trading_calendar import previous_session

_ET = ZoneInfo("America/New_York")
DAY0 = date(2026, 12, 4)
DAY1 = date(2026, 12, 7)
DAY2 = date(2026, 12, 8)
_COMMIT = "b" * 40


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


def _patch_usaspending_clock(monkeypatch: pytest.MonkeyPatch, obs_utc: datetime) -> None:
    class _FixedObs(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return obs_utc if tz is None else obs_utc.astimezone(tz)

    monkeypatch.setattr(usaspending_source, "datetime", _FixedObs)


def _register_generation(
    repo_root: Path,
    gen_id: str,
    cfg: GenerationConfig,
    created_session: date,
) -> Path:
    state_dir = repo_root / "data" / "generations" / gen_id
    state_dir.mkdir(parents=True, exist_ok=True)
    raw_cfg = cfg.canonical_json().encode("utf-8")
    cfg_path = state_dir / "generation-config.json"
    cfg_path.write_bytes(raw_cfg)
    (state_dir.parent / "manifest.json").write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": gen_id,
                        "git_commit": _COMMIT,
                        "git_branch": "main",
                        "worktree_path": "",
                        "state_dir": str(state_dir),
                        "config_file": str(cfg_path),
                        "config_sha256": hashlib.sha256(raw_cfg).hexdigest(),
                        "created_at": f"{created_session.isoformat()}T00:00:00+00:00",
                        "status": "active",
                        "description": f"PR B e2e {gen_id}",
                        "run_history": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return state_dir


def _two_horizon_cohorts(state_dir: Path, *, use_llm: bool) -> list[CohortConfig]:
    return [
        CohortConfig(
            name="horizon_30d_size_50k",
            state_dir=str(state_dir / "horizon_30d_size_50k"),
            horizon="30d",
            size_profile="50k",
            use_llm=use_llm,
        ),
        CohortConfig(
            name="horizon_3m_size_50k",
            state_dir=str(state_dir / "horizon_3m_size_50k"),
            horizon="3m",
            size_profile="50k",
            use_llm=use_llm,
        ),
    ]


def _single_day_alpaca_bar_symbols(requests: list[tuple[str, str]]) -> set[str]:
    requested: set[str] = set()
    for _method, url in requests:
        parsed = urlparse(url)
        if parsed.hostname != "data.alpaca.markets" or parsed.path != "/v2/stocks/bars":
            continue
        qs = parse_qs(parsed.query)
        start_d = (qs.get("start") or [""])[0][:10]
        end_d = (qs.get("end") or [start_d])[0][:10]
        if start_d and start_d == end_d:
            for raw in qs.get("symbols", []):
                requested.update(s.strip().upper() for s in raw.split(",") if s.strip())
    return requested


def _yfinance_requested_symbols(calls: list[dict[str, Any]]) -> set[str]:
    requested: set[str] = set()
    for call in calls:
        for tk in call.get("tickers") or ():
            requested.add(str(tk).strip().upper())
    return requested


def _make_gemini_responder(
    prompts_seen: list[str],
    *,
    per_ticker_direction: dict[str, tuple[str, float]] | None = None,
    selected_tickers: list[str] | None = None,
) -> Any:
    direction_map = per_ticker_direction or {}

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
            tickers = selected_tickers if selected_tickers is not None else ["AAPL"]
            chosen = [tk for tk in tickers if tk in prompt_text]
            return json.dumps(
                [
                    {
                        "ticker": tk,
                        "direction": direction_map.get(tk, ("long", 0.80))[0],
                        "confidence": direction_map.get(tk, ("long", 0.80))[1],
                        "rationale": f"Verified catalyst for {tk}.",
                        "contributing_strategies": ["earnings_call"],
                        "regime_alignment": "aligned",
                    }
                    for tk in chosen
                    if direction_map.get(tk, ("long", 0.80))[0] in {"long", "short"}
                ]
            )
        for tk, (direction, score) in direction_map.items():
            if f"({tk})" in prompt_text or f" {tk} " in prompt_text or f"ticker: {tk}" in prompt_text.lower() or tk in prompt_text:
                return json.dumps(
                    {
                        "direction": direction,
                        "score": score,
                        "reasoning": f"Evaluated earnings release for {tk}.",
                        "evidence_claim": f"Observed reported results for {tk}.",
                    }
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


# ---------------------------------------------------------------------------
# 1. Carryover-late lacking today's SIP bar / Yahoo vol -> skips Phase 3A/3B
#    -> reference_close=None, 0 quarantines, staging_valid=True -> T+1 executes!
# ---------------------------------------------------------------------------


def test_e2e_carryover_late_lacking_today_sip_and_vol_skips_phase3_and_executes_on_t1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen_id = "gen-prb-carryover"
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("earnings_call",),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
        ),
    )
    state_dir = _register_generation(tmp_path, gen_id, cfg, DAY0)
    cohorts = _two_horizon_cohorts(state_dir, use_llm=True)
    cohort_names = tuple(c.name for c in cohorts)

    timely_ts = int(datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc).timestamp())  # 10:00 ET
    late_ts = int(datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc).timestamp())   # 16:30 ET (post-close)
    sessions_20_d0 = _trailing_sessions(DAY0, 20)

    earnings_d0 = [
        {
            "symbol": "AAPL",
            "date": DAY0.isoformat(),
            "year": 2026,
            "quarter": 4,
            "hour": "bmo",
            "epsActual": 2.45,
            "epsEstimate": 2.10,
        },
        {
            "symbol": "LATEONLY",
            "date": DAY0.isoformat(),
            "year": 2026,
            "quarter": 4,
            "hour": "amc",
            "epsActual": 3.20,
            "epsEstimate": 2.75,
        },
    ]

    # --- Day 0 (2026-12-04): LATEONLY is cutoff-late and lacks today's SIP bar & Yahoo vol ---
    now_d0 = _after_close(DAY0)
    _patch_pipeline_clock(monkeypatch, now_d0)
    prompts_d0: list[str] = []
    with RealWireReplay(
        session_date=DAY0.isoformat(),
        now=now_d0,
        gemini_responder=_make_gemini_responder(prompts_d0, selected_tickers=["AAPL"]),
    ) as replay_d0:
        orig_bars = replay_d0._handle_alpaca_bars

        def _http_d0(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(req, {"earningsCalendar": earnings_d0})
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                sym = params.get("symbol", "")
                ts = timely_ts if sym == "AAPL" else late_ts
                return _json_resp(
                    req,
                    [
                        {
                            "id": 301 if sym == "AAPL" else 302,
                            "headline": f"{sym} Q4 earnings beat expectations",
                            "summary": f"{sym} raised full-year outlook.",
                            "source": "Reuters",
                            "datetime": ts,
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
                syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
                resp = orig_bars(req, params)
                doc = json.loads(resp.content.decode("utf-8"))
                # Serve 20-day liquidity bars for LATEONLY, but NO single-day SIP bar on DAY0!
                if "LATEONLY" in syms and start_d < end_d:
                    doc["bars"]["LATEONLY"] = [
                        _alpaca_bar(d, close=120.0, volume=1_000_000) for d in sessions_20_d0
                    ]
                else:
                    doc["bars"].pop("LATEONLY", None)
                return _json_resp(req, doc)
            return None

        replay_d0.http_override = _http_d0
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d0),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res_d0 = runner.run_daily(DAY0.isoformat())
            for name, row in res_d0.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["candidate_bar_quarantines"] == []
                assert not row.get("candidate_input_issues")
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert set(by_tkr) == {"AAPL", "LATEONLY"}
                assert by_tkr["AAPL"]["reference_close"] is not None
                assert by_tkr["LATEONLY"]["reference_close"] is None
                assert by_tkr["LATEONLY"]["signal_id"] in row["cutoff_late"]
                assert by_tkr["AAPL"]["signal_id"] not in row["cutoff_late"]

            # Verify SQLite row directly: reference_close IS NULL & status == "cutoff-late".
            conn = runner.generation_db.shared_connection
            late_rows = conn.execute(
                """SELECT s.reference_close, c.payload_json
                   FROM signals s
                   JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                   WHERE s.ticker = 'LATEONLY' AND s.reference_session = ?""",
                (DAY0.isoformat(),),
            ).fetchall()
            assert len(late_rows) == 2
            for ref_close_val, payload_json in late_rows:
                assert ref_close_val is None
                assert json.loads(payload_json)["journal_payload"]["status"] == "cutoff-late"

        # Phase 3A & 3B NEVER requested LATEONLY on DAY0!
        assert "LATEONLY" not in _single_day_alpaca_bar_symbols(replay_d0.requests)
        assert "LATEONLY" not in _yfinance_requested_symbols(replay_d0.yfinance_calls)

    rep_d0 = build_operational_report(tmp_path, gen_id, DAY0.isoformat(), expected_cohorts=cohort_names)
    assert rep_d0["outcome"] == "clean"
    assert rep_d0["invariant_violations"] == []

    # --- Day 1 (2026-12-07): LATEONLY now has SIP bar & Yahoo vol; carries over & stages cleanly ---
    now_d1 = _after_close(DAY1)
    _patch_pipeline_clock(monkeypatch, now_d1)
    prompts_d1: list[str] = []

    def _empty_finnhub(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.finnhub.io" and req.url.path.endswith("/calendar/earnings"):
            return _json_resp(req, {"earningsCalendar": []})
        if req.url.host == "api.finnhub.io" and req.url.path.endswith("/company-news"):
            return _json_resp(req, [])
        if req.url.host == "api.finnhub.io" and req.url.path.endswith("/stock/peers"):
            return _json_resp(req, [])
        return None

    with RealWireReplay(
        session_date=DAY1.isoformat(),
        now=now_d1,
        ticker_aliases={"LATEONLY": "LMT"},
        gemini_responder=_make_gemini_responder(prompts_d1, selected_tickers=["LATEONLY"]),
        http_override=_empty_finnhub,
    ):
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d1),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            for name, row in res_d1.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["cutoff_late"] == []
                assert [s["ticker"] for s in row["signals"]] == ["LATEONLY"]
                assert row["signals"][0]["reference_close"] is not None
                assert any(r["ticker"] == "LATEONLY" for r in row["recommendations"])
                assert row["intents_staged"]

    # --- Day 2 (2026-12-08): LATEONLY T+1 entry intent fills cleanly at open ---
    now_d2 = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_d2)
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        ticker_aliases={"LATEONLY": "LMT"},
        gemini_responder=_make_gemini_responder([], selected_tickers=[]),
        http_override=_empty_finnhub,
    ):
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d2),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res_d2 = runner.run_daily(DAY2.isoformat())
            for name, row in res_d2.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["trades_opened"], f"{name}: expected LATEONLY fill on T+1 open"
            for book in runner.cohorts:
                fills = book.ledger.read_fills(DAY2, DAY2)
                assert any(f.side == "buy" and f.quantity > 0 for f in fills)
                positions = book.ledger.open_positions()
                assert any(p["ticker"] == "LATEONLY" for p in positions)


# ---------------------------------------------------------------------------
# 2. neutral, journal_only, & globally-long_only short skip Phase 3A/3B,
#    persist reference_close=None, preserve Day-2 prior_evaluated dedup, clean!
# ---------------------------------------------------------------------------


def test_e2e_neutral_journal_only_and_long_only_short_skip_phase3_and_dedup_day2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen_id = "gen-prb-nonactionable"
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("earnings_call",),
        risk_gate=RiskGateSettings(long_only=True),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
        ),
    )
    state_dir = _register_generation(tmp_path, gen_id, cfg, DAY1)
    cohorts = _two_horizon_cohorts(state_dir, use_llm=True)
    cohort_names = tuple(c.name for c in cohorts)

    # Thin subclass that tags JRNL as clean journal_only=True while leaving AAPL/NEUT/SHRT untouched.
    class JournalTaggingEarningsStrategy(EarningsCallStrategy):
        def screen(self, data: dict, date: str, params: dict):
            pop = super().screen(data, date, params)
            for cand in pop:
                if cand.ticker == "JRNL":
                    cand.journal_only = True
            return pop

    timely_ts = int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())
    sessions_20_d1 = _trailing_sessions(DAY1, 20)
    # Use MSFT (aliased to AAPL; outside supply_chain universe) + NEUT/SHRT/JRNL so
    # Day-2 Finnhub /company-news requests drop cleanly to ZERO for all 4 tickers.
    earnings_rows = [
        {"symbol": "MSFT", "date": DAY1.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 3.40, "epsEstimate": 3.10},
        {"symbol": "NEUT", "date": DAY1.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 1.60, "epsEstimate": 1.40},
        {"symbol": "SHRT", "date": DAY1.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 0.90, "epsEstimate": 1.30},
        {"symbol": "JRNL", "date": DAY1.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 2.10, "epsEstimate": 1.80},
    ]
    per_ticker_dir = {
        "MSFT": ("long", 0.84),
        "NEUT": ("neutral", 0.45),
        "SHRT": ("short", 0.82),
        "JRNL": ("long", 0.72),
    }
    skipped_tickers = {"NEUT", "SHRT", "JRNL"}

    def _build_override(
        replay_obj: RealWireReplay, news_calls: list[str], liq_sessions: list[date]
    ) -> Any:
        orig_bars = replay_obj._handle_alpaca_bars

        def _http_override(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(req, {"earningsCalendar": earnings_rows})
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                sym = params.get("symbol", "")
                news_calls.append(sym)
                if sym not in {"MSFT", "NEUT", "SHRT", "JRNL"}:
                    return _json_resp(req, [])
                return _json_resp(
                    req,
                    [
                        {
                            "id": hash(sym) & 0xFFFF,
                            "headline": f"{sym} quarterly earnings report",
                            "summary": f"{sym} released quarterly financials and outlook.",
                            "source": "Reuters",
                            "datetime": timely_ts,
                            "url": f"https://example.test/{sym.lower()}-q4",
                            "category": "company",
                        }
                    ],
                )
            if host == "api.finnhub.io" and path.endswith("/stock/peers"):
                return _json_resp(req, [])
            if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
                start_d = params.get("start", "")[:10]
                end_d = params.get("end", start_d)[:10]
                syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
                resp = orig_bars(req, params)
                doc = json.loads(resp.content.decode("utf-8"))
                # Provide 20-day liquidity bars for NEUT/SHRT/JRNL, but NO single-day SIP bars!
                for tk in skipped_tickers:
                    if tk in syms and start_d < end_d:
                        doc["bars"][tk] = [
                            _alpaca_bar(d, close=60.0, volume=1_000_000) for d in liq_sessions
                        ]
                    else:
                        doc["bars"].pop(tk, None)
                return _json_resp(req, doc)
            return None

        return _http_override

    # --- Day 1 (2026-12-07) ---
    now_d1 = _after_close(DAY1)
    _patch_pipeline_clock(monkeypatch, now_d1)
    d1_news: list[str] = []
    d1_prompts: list[str] = []
    with RealWireReplay(
        session_date=DAY1.isoformat(),
        now=now_d1,
        ticker_aliases={"MSFT": "AAPL"},
        gemini_responder=_make_gemini_responder(
            d1_prompts,
            per_ticker_direction=per_ticker_dir,
            selected_tickers=["MSFT"],
        ),
    ) as replay_d1:
        replay_d1.http_override = _build_override(replay_d1, d1_news, sessions_20_d1)
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d1),
            strategies=[JournalTaggingEarningsStrategy()],
        ) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            for name, row in res_d1.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["candidate_bar_quarantines"] == []
                assert not row.get("candidate_input_issues")
                assert row["cutoff_late"] == []
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert set(by_tkr) == {"MSFT", "NEUT", "SHRT", "JRNL"}
                assert by_tkr["MSFT"]["reference_close"] is not None
                for tk in skipped_tickers:
                    assert by_tkr[tk]["reference_close"] is None, f"{name}/{tk}"
                assert [r["ticker"] for r in row["recommendations"]] == ["MSFT"]

        # ZERO single-day SIP bar requests and ZERO Yahoo vol calls on NEUT, SHRT, JRNL!
        assert not (skipped_tickers & _single_day_alpaca_bar_symbols(replay_d1.requests))
        assert not (skipped_tickers & _yfinance_requested_symbols(replay_d1.yfinance_calls))

    rep_d1 = build_operational_report(tmp_path, gen_id, DAY1.isoformat(), expected_cohorts=cohort_names)
    assert rep_d1["outcome"] == "clean"
    assert rep_d1["source_health_failures"] == []
    assert rep_d1["invariant_violations"] == []

    # --- Day 2 (2026-12-08): All 4 (including reference_close=None rows) dedup as prior_evaluated! ---
    now_d2 = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_d2)
    d2_news: list[str] = []
    d2_prompts: list[str] = []
    sessions_20_d2 = _trailing_sessions(DAY2, 20)
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        ticker_aliases={"MSFT": "AAPL"},
        gemini_responder=_make_gemini_responder(
            d2_prompts,
            per_ticker_direction=per_ticker_dir,
            selected_tickers=[],
        ),
    ) as replay_d2:
        replay_d2.http_override = _build_override(replay_d2, d2_news, sessions_20_d2)
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d2),
            strategies=[JournalTaggingEarningsStrategy()],
        ) as runner:
            res_d2 = runner.run_daily(DAY2.isoformat())
            for name, row in res_d2.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["signals"] == []
            assert not ({"MSFT", "NEUT", "SHRT", "JRNL"} & set(d2_news))
            assert d2_prompts == []

            health_d2 = runner.generation_db.read_strategy_health(runner._epoch_id, session=DAY2)
            assert len(health_d2) == 2
            for rec in health_d2:
                assert rec.status == "legitimate_no_event"
                excl = {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]}
                assert excl == {
                    "MSFT": "prior_evaluated",
                    "NEUT": "prior_evaluated",
                    "SHRT": "prior_evaluated",
                    "JRNL": "prior_evaluated",
                }


# ---------------------------------------------------------------------------
# 3. use_llm=False / isolated view projection: LLM neutral/short with
#    raw_direction=="long" stays actionable for use_llm=False cohort!
# ---------------------------------------------------------------------------


def test_e2e_use_llm_false_isolated_view_projection_keeps_raw_long_actionable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen_id = "gen-prb-view-proj"
    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=("earnings_call",),
        risk_gate=RiskGateSettings(long_only=True),
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger,
            benchmark_symbols=("SPY", "BIL"),
        ),
    )
    state_dir = _register_generation(tmp_path, gen_id, cfg, DAY2)
    cohorts = [
        CohortConfig(
            name="iso_llm_3m",
            state_dir=str(state_dir / "iso_llm_3m"),
            horizon="3m",
            size_profile="50k",
            use_llm=True,
            committee_mode="committee",
        ),
        CohortConfig(
            name="iso_nollm_3m",
            state_dir=str(state_dir / "iso_nollm_3m"),
            horizon="3m",
            size_profile="50k",
            use_llm=False,
            committee_mode="formula",
        ),
    ]

    timely_ts = int(datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc).timestamp())
    sessions_20 = _trailing_sessions(DAY2, 20)
    # AAPL & MSFT have positive EPS surprise (raw_direction == "long"),
    # while Gemini overrides AAPL -> "neutral" and MSFT -> "short".
    # ONLYSHRT has negative EPS surprise (raw_direction == "short") AND Gemini -> "short",
    # so under long_only=True neither cohort can trade it -> skips Phase 3A/3B!
    earnings_rows = [
        {"symbol": "AAPL", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 2.60, "epsEstimate": 2.10},
        {"symbol": "MSFT", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 3.80, "epsEstimate": 3.10},
        {"symbol": "ONLYSHRT", "date": DAY2.isoformat(), "year": 2026, "quarter": 4, "hour": "bmo", "epsActual": 0.60, "epsEstimate": 1.20},
    ]
    per_ticker_dir = {
        "AAPL": ("neutral", 0.45),
        "MSFT": ("short", 0.80),
        "ONLYSHRT": ("short", 0.85),
    }

    now_d2 = _after_close(DAY2)
    _patch_pipeline_clock(monkeypatch, now_d2)
    prompts: list[str] = []
    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        ticker_aliases={"MSFT": "LMT"},
        gemini_responder=_make_gemini_responder(
            prompts,
            per_ticker_direction=per_ticker_dir,
            selected_tickers=[],
        ),
    ) as replay:
        orig_bars = replay._handle_alpaca_bars

        def _http_override(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io" and path.endswith("/calendar/earnings"):
                return _json_resp(req, {"earningsCalendar": earnings_rows})
            if host == "api.finnhub.io" and path.endswith("/company-news"):
                sym = params.get("symbol", "")
                if sym not in {"AAPL", "MSFT", "ONLYSHRT"}:
                    return _json_resp(req, [])
                return _json_resp(
                    req,
                    [
                        {
                            "id": hash(sym) & 0xFFFF,
                            "headline": f"{sym} Q4 earnings results",
                            "summary": f"{sym} reported quarterly results.",
                            "source": "Reuters",
                            "datetime": timely_ts,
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
                syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
                resp = orig_bars(req, params)
                doc = json.loads(resp.content.decode("utf-8"))
                if "ONLYSHRT" in syms and start_d < end_d:
                    doc["bars"]["ONLYSHRT"] = [
                        _alpaca_bar(d, close=55.0, volume=1_000_000) for d in sessions_20
                    ]
                else:
                    doc["bars"].pop("ONLYSHRT", None)
                return _json_resp(req, doc)
            return None

        replay.http_override = _http_override
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d2),
            strategies=[EarningsCallStrategy()],
        ) as runner:
            res = runner.run_daily(DAY2.isoformat())
            for name, row in res.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["candidate_bar_quarantines"] == []
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert set(by_tkr) == {"AAPL", "MSFT", "ONLYSHRT"}
                assert by_tkr["AAPL"]["reference_close"] is not None
                assert by_tkr["MSFT"]["reference_close"] is not None
                assert by_tkr["ONLYSHRT"]["reference_close"] is None

            # use_llm=False isolated cohort restores raw_direction=="long" and trades BOTH AAPL & MSFT!
            nollm = res["iso_nollm_3m"]
            assert {r["ticker"] for r in nollm["recommendations"]} == {"AAPL", "MSFT"}
            assert all(r["direction"] == "long" for r in nollm["recommendations"])
            assert len(nollm["intents_staged"]) == 2

            # use_llm=True cohort sees LLM neutral/short under long_only=True -> abstains cleanly!
            llm = res["iso_llm_3m"]
            assert llm["recommendations"] == []
            assert llm["intents_staged"] == []

        # ONLYSHRT skipped Phase 3A & 3B completely (0 SIP bar & 0 Yahoo vol calls).
        assert "ONLYSHRT" not in _single_day_alpaca_bar_symbols(replay.requests)
        assert "ONLYSHRT" not in _yfinance_requested_symbols(replay.yfinance_calls)


# ---------------------------------------------------------------------------
# 4. Single-pass govt_contracts cap-normalization E2E: blocked & prior-evaluated
#    trigger 0 Yahoo profile fetches; verified prefetches once, reuses in Phase 4,
#    and emits govt_contracts_unreviewed_top_award cleanly!
# ---------------------------------------------------------------------------


def test_e2e_single_pass_govt_contracts_cap_norm_prefetch_reuse_and_unreviewed_anomaly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gen_id = "gen-prb-govt-singlepass"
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
    state_dir = _register_generation(tmp_path, gen_id, cfg, DAY1)
    cohorts = _two_horizon_cohorts(state_dir, use_llm=False)
    cohort_names = tuple(c.name for c in cohorts)

    awards = [
        {
            "internal_id": 991001,
            "generated_internal_id": "CONT_AWD_PRB_LMT_0001",
            "Award ID": "PRB-LMT-0001",
            "Recipient Name": "LOCKHEED MARTIN CORPORATION",
            "Recipient UEI": "H7PNSVNN5827",
            "recipient_id": "lmt-hash-prb-1",
            "Award Amount": 6_500_000_000.0,
            "Awarding Agency": "Department of Defense",
            "Base Obligation Date": "2026-12-04",
            "Start Date": "2026-12-04",
            "Last Modified Date": "2026-12-04 12:00:00",
        },
        {
            "internal_id": 991002,
            "generated_internal_id": "CONT_AWD_PRB_GD_0002",
            "Award ID": "PRB-GD-0002",
            "Recipient Name": "GENERAL DYNAMICS CORPORATION",
            "Recipient UEI": "SMNWM6HN79X5",
            "recipient_id": "gd-hash-prb-2",
            "Award Amount": 3_000_000_000.0,
            "Awarding Agency": "Department of Defense",
            "Base Obligation Date": "2026-12-04",
            "Start Date": "2026-12-04",
            "Last Modified Date": "2026-12-04 12:00:00",
        },
        {
            "internal_id": 991003,
            "generated_internal_id": "CONT_AWD_PRB_UNV_0003",
            "Award ID": "PRB-UNV-0003",
            "Recipient Name": "ALPHA PRIVATE HOLDINGS GROUP LLC",
            "Recipient UEI": "ZZZZZZZZZZZZ",
            "recipient_id": "unv-hash-prb-3",
            "Award Amount": 120_000_000.0,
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

    # --- Day 1 (2026-12-07): LMT prefetched ONCE, reused in Phase 4; GD blocked (0 fetches); UNV emits quiet anomaly ---
    now_d1 = _after_close(DAY1)
    obs_d1 = datetime.combine(DAY1, time(15, 0), _ET).astimezone(timezone.utc)
    _patch_pipeline_clock(monkeypatch, now_d1)
    _patch_usaspending_clock(monkeypatch, obs_d1)
    profile_fetches_d1: list[str] = []

    def _usa_d1_override(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.finnhub.io" and req.url.path.endswith("/stock/profile2"):
            profile_fetches_d1.append(str(req.url.params.get("symbol") or "").strip().upper())
            return None
        return _usa_override(req)

    with RealWireReplay(
        session_date=DAY1.isoformat(),
        now=now_d1,
        http_override=_usa_d1_override,
    ) as replay_d1:
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d1),
            strategies=[GovtContractsStrategy()],
        ) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            for name, row in res_d1.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert [s["ticker"] for s in row["signals"]] == ["LMT"]
                assert row["signals"][0]["reference_close"] is not None
                assert row["intents_staged"]

            # LMT prefetched ONCE via Finnhub /stock/profile2 and reused; GD blocked & 0 Yahoo calls!
            assert profile_fetches_d1 == ["LMT"]
            assert replay_d1.yfinance_calls == []

            health_d1 = runner.generation_db.read_strategy_health(runner._epoch_id, session=DAY1)
            assert len(health_d1) == 2
            for rec in health_d1:
                assert rec.strategy == "govt_contracts"
                assert rec.status == "signals"
                assert "cap_normalization_deferred" not in rec.evidence
                assert rec.evidence["actionable_candidate_count"] == 1
                assert rec.evidence["unreviewed_award_count"] == 1
                assert rec.evidence["unreviewed_award_ids"] == ["PRB-UNV-0003"]
                excl = {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]}
                assert excl == {"GD": "blocked_ticker"}

    rep_d1 = build_operational_report(tmp_path, gen_id, DAY1.isoformat(), expected_cohorts=cohort_names)
    assert rep_d1["outcome"] == "clean"
    assert rep_d1["input_coverage_valid"] is True
    assert rep_d1["source_health_failures"] == []
    assert rep_d1["invariant_violations"] == []
    assert rep_d1["performance_claims_withheld"] is False
    assert rep_d1["quiet_anomalies"] == [
        {
            "code": "govt_contracts_unreviewed_top_award",
            "strategy": "govt_contracts",
            "session": DAY1.isoformat(),
            "horizons": ["30d", "3m"],
            "count": 1,
            "award_ids": ["PRB-UNV-0003"],
        }
    ]

    # --- Day 2 (2026-12-08): LMT prior_evaluated + GD blocked + UNV unverified -> ZERO Yahoo profile fetches! ---
    now_d2 = _after_close(DAY2)
    obs_d2 = datetime.combine(DAY2, time(15, 0), _ET).astimezone(timezone.utc)
    _patch_pipeline_clock(monkeypatch, now_d2)
    _patch_usaspending_clock(monkeypatch, obs_d2)
    profile_fetches_d2: list[str] = []

    def _usa_d2_override(req: httpx.Request) -> httpx.Response | None:
        if req.url.host == "api.finnhub.io" and req.url.path.endswith("/stock/profile2"):
            profile_fetches_d2.append(str(req.url.params.get("symbol") or "").strip().upper())
            return None
        return _usa_override(req)

    with RealWireReplay(
        session_date=DAY2.isoformat(),
        now=now_d2,
        http_override=_usa_d2_override,
    ) as replay_d2:
        with DailyRunner(
            cohorts,
            cfg,
            generation_id=gen_id,
            generation_commit=_COMMIT,
            state_dir=state_dir,
            price_source=_real_price_source(now_d2),
            strategies=[GovtContractsStrategy()],
        ) as runner:
            res_d2 = runner.run_daily(DAY2.isoformat())
            for name, row in res_d2.items():
                assert row["error"] is False, f"{name}: {row}"
                assert row["execution_valid"] is True
                assert row["staging_valid"] is True
                assert row["degraded"] is False
                assert row["signals"] == []
                assert row["trades_opened"], f"{name}: expected Day-1 LMT intent to execute on Day 2"

            # ZERO profile fetches on Day 2 (LMT prior_evaluated, GD blocked, UNV unverified) and 0 Yahoo calls!
            assert profile_fetches_d2 == []
            assert replay_d2.yfinance_calls == []

            health_d2 = runner.generation_db.read_strategy_health(runner._epoch_id, session=DAY2)
            assert len(health_d2) == 2
            for rec in health_d2:
                assert rec.strategy == "govt_contracts"
                assert rec.status == "legitimate_no_event"
                assert "cap_normalization_deferred" not in rec.evidence
                assert rec.evidence["actionable_candidate_count"] == 0
                assert rec.evidence["unreviewed_award_count"] == 1
                assert rec.evidence["unreviewed_award_ids"] == ["PRB-UNV-0003"]
                assert rec.evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
                excl = {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]}
                assert excl == {"LMT": "prior_evaluated", "GD": "blocked_ticker"}

    rep_d2 = build_operational_report(tmp_path, gen_id, DAY2.isoformat(), expected_cohorts=cohort_names)
    assert rep_d2["outcome"] == "clean"
    assert rep_d2["invariant_violations"] == []
    assert rep_d2["quiet_anomalies"] == [
        {
            "code": "govt_contracts_unreviewed_top_award",
            "strategy": "govt_contracts",
            "session": DAY2.isoformat(),
            "horizons": ["30d", "3m"],
            "count": 1,
            "award_ids": ["PRB-UNV-0003"],
        }
    ]
