"""End-to-end RealWireReplay -> DataAcquisitionService -> DailyRunner tests for PR B."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timezone
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tests.helpers.pipeline_harness import (
    DEFAULT_TEST_COMMIT as _COMMIT,
    ET,
    after_close,
    alpaca_bar,
    json_resp,
    patch_pipeline_clock,
    patch_usaspending_clock,
    real_price_source,
    register_generation,
    single_day_alpaca_bar_symbols,
    trailing_sessions,
    two_horizon_cohorts,
    yfinance_requested_symbols,
)
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig, RiskGateSettings
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.operational_report import build_operational_report

DAY0, DAY1, DAY2 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)


def _cfg(strategy: str, **extra: Any):
    return replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=(strategy,), paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY", "BIL")), **extra)


def _earning(sym: str, session: date, actual: float, est: float, hour: str = "bmo") -> dict[str, Any]:
    return {"symbol": sym, "date": session.isoformat(), "year": 2026, "quarter": 4, "hour": hour, "epsActual": actual, "epsEstimate": est}


def _make_gemini_responder(prompts_seen: list[str], *, per_ticker_direction: dict[str, tuple[str, float]] | None = None, selected_tickers: list[str] | None = None) -> Any:
    dmap = per_ticker_direction or {}

    def _respond(_model: str, body: dict[str, Any]) -> str:
        prompt = "\n".join(p["text"] for item in body.get("contents", []) for p in item.get("parts", []) if isinstance(p, dict) and isinstance(p.get("text"), str))
        prompts_seen.append(prompt)
        sys_inst = body.get("systemInstruction")
        sys_text = " ".join(str(p.get("text", "")) for p in sys_inst.get("parts", []) if isinstance(p, dict)) if isinstance(sys_inst, dict) else ""
        if "portfolio committee" in f"{sys_text}\n{prompt}".lower() or "contributing_strategies" in f"{sys_text}\n{prompt}".lower():
            tks = selected_tickers if selected_tickers is not None else ["AAPL"]
            return json.dumps([{"ticker": tk, "direction": dmap.get(tk, ("long", 0.80))[0], "confidence": dmap.get(tk, ("long", 0.80))[1], "rationale": f"Verified {tk}.", "contributing_strategies": ["earnings_call"], "regime_alignment": "aligned"} for tk in tks if tk in prompt and dmap.get(tk, ("long", 0.80))[0] in {"long", "short"}])
        for tk, (direction, score) in dmap.items():
            if tk in prompt:
                return json.dumps({"direction": direction, "score": score, "reasoning": f"Evaluated {tk}.", "evidence_claim": f"Observed {tk}."})
        return json.dumps({"direction": "long", "score": 0.80, "reasoning": "Strong revenue beat.", "evidence_claim": "EPS beat and raised guidance."})

    return _respond


def _finnhub_bars_override(replay: RealWireReplay, *, earnings, news_ts, liq_only, liq_sessions, news_calls=None):
    orig_bars = replay._handle_alpaca_bars

    def _http(req: httpx.Request) -> httpx.Response | None:
        host, path, params = req.url.host, req.url.path, req.url.params
        if host == "api.finnhub.io":
            if path.endswith("/calendar/earnings"):
                return json_resp(req, {"earningsCalendar": earnings})
            if path.endswith("/company-news"):
                sym = params.get("symbol", "")
                if news_calls is not None:
                    news_calls.append(sym)
                if sym not in news_ts:
                    return json_resp(req, [])
                return json_resp(req, [{"id": hash(sym) & 0xFFFF, "headline": f"{sym} Q4 earnings", "summary": f"{sym} raised outlook.", "source": "Reuters", "datetime": news_ts[sym], "url": f"https://example.test/{sym.lower()}", "category": "company"}])
            if path.endswith("/stock/peers"):
                return json_resp(req, [])
        if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
            s_d, e_d = params.get("start", "")[:10], params.get("end", params.get("start", ""))[:10]
            syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
            doc = json.loads(orig_bars(req, params).content.decode("utf-8"))
            for tk, px in liq_only.items():
                if tk in syms and s_d < e_d:
                    doc["bars"][tk] = [alpaca_bar(d, close=px, volume=1_000_000) for d in liq_sessions]
                else:
                    doc["bars"].pop(tk, None)
            return json_resp(req, doc)
        return None

    return _http


def _empty_finnhub(req: httpx.Request) -> httpx.Response | None:
    if req.url.host == "api.finnhub.io":
        if req.url.path.endswith("/calendar/earnings"):
            return json_resp(req, {"earningsCalendar": []})
        if req.url.path.endswith(("/company-news", "/stock/peers")):
            return json_resp(req, [])
    return None


def _runner(cohorts, cfg, gen_id, state_dir, now_utc, strategy):
    return DailyRunner(cohorts, cfg, generation_id=gen_id, generation_commit=_COMMIT, state_dir=state_dir, price_source=real_price_source(now_utc), strategies=[strategy])


def _assert_clean(results: dict[str, Any]) -> None:
    assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] and not r["degraded"] for r in results.values())


def test_e2e_carryover_late_lacking_today_sip_and_vol_skips_phase3_and_executes_on_t1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen_id, cfg = "gen-prb-carryover", _cfg("earnings_call")
    state_dir = register_generation(tmp_path, gen_id, cfg, DAY0)
    cohorts = two_horizon_cohorts(state_dir, use_llm=True)
    cohort_names = tuple(c.name for c in cohorts)
    timely_ts = int(datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc).timestamp())
    late_ts = int(datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc).timestamp())

    # Day 0: LATEONLY cutoff-late & lacks today's SIP bar / Yahoo vol -> skips Phase 3A/3B.
    now_d0 = after_close(DAY0)
    patch_pipeline_clock(monkeypatch, now_d0)
    with RealWireReplay(session_date=DAY0.isoformat(), now=now_d0, gemini_responder=_make_gemini_responder([], selected_tickers=["AAPL"])) as replay_d0:
        replay_d0.http_override = _finnhub_bars_override(replay_d0, earnings=[_earning("AAPL", DAY0, 2.45, 2.10, "bmo"), _earning("LATEONLY", DAY0, 3.20, 2.75, "amc")], news_ts={"AAPL": timely_ts, "LATEONLY": late_ts}, liq_only={"LATEONLY": 120.0}, liq_sessions=trailing_sessions(DAY0, 20))
        with _runner(cohorts, cfg, gen_id, state_dir, now_d0, EarningsCallStrategy()) as runner:
            res_d0 = runner.run_daily(DAY0.isoformat())
            _assert_clean(res_d0)
            for row in res_d0.values():
                assert row["candidate_bar_quarantines"] == [] and not row.get("candidate_input_issues")
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert set(by_tkr) == {"AAPL", "LATEONLY"} and by_tkr["AAPL"]["reference_close"] is not None and by_tkr["LATEONLY"]["reference_close"] is None
                assert by_tkr["LATEONLY"]["signal_id"] in row["cutoff_late"] and by_tkr["AAPL"]["signal_id"] not in row["cutoff_late"]
            late_rows = runner.generation_db.shared_connection.execute("SELECT s.reference_close, c.payload_json FROM signals s JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id WHERE s.ticker = 'LATEONLY' AND s.reference_session = ?", (DAY0.isoformat(),)).fetchall()
            assert len(late_rows) == 2 and all(rc is None and json.loads(pj)["journal_payload"]["status"] == "cutoff-late" for rc, pj in late_rows)
        assert "LATEONLY" not in single_day_alpaca_bar_symbols(replay_d0.requests) and "LATEONLY" not in yfinance_requested_symbols(replay_d0.yfinance_calls)

    rep_d0 = build_operational_report(tmp_path, gen_id, DAY0.isoformat(), expected_cohorts=cohort_names)
    assert rep_d0["outcome"] == "clean" and rep_d0["invariant_violations"] == []

    # Day 1: LATEONLY carries over & stages; Day 2: fills at open.
    for sess, selected in ((DAY1, ["LATEONLY"]), (DAY2, [])):
        now = after_close(sess)
        patch_pipeline_clock(monkeypatch, now)
        with RealWireReplay(session_date=sess.isoformat(), now=now, ticker_aliases={"LATEONLY": "LMT"}, gemini_responder=_make_gemini_responder([], selected_tickers=selected), http_override=_empty_finnhub):
            with _runner(cohorts, cfg, gen_id, state_dir, now, EarningsCallStrategy()) as runner:
                res = runner.run_daily(sess.isoformat())
                _assert_clean(res)
                if sess == DAY1:
                    for row in res.values():
                        assert row["cutoff_late"] == [] and [s["ticker"] for s in row["signals"]] == ["LATEONLY"] and row["signals"][0]["reference_close"] is not None
                        assert any(r["ticker"] == "LATEONLY" for r in row["recommendations"]) and row["intents_staged"]
                else:
                    assert all(row["trades_opened"] for row in res.values())
                    for book in runner.cohorts:
                        assert any(f.side == "buy" and f.quantity > 0 for f in book.ledger.read_fills(DAY2, DAY2))
                        assert any(p["ticker"] == "LATEONLY" for p in book.ledger.open_positions())


def test_e2e_neutral_journal_only_and_long_only_short_skip_phase3_and_dedup_day2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen_id, cfg = "gen-prb-nonactionable", _cfg("earnings_call", risk_gate=RiskGateSettings(long_only=True))
    state_dir = register_generation(tmp_path, gen_id, cfg, DAY1)
    cohorts = two_horizon_cohorts(state_dir, use_llm=True)

    class _JournalEarnings(EarningsCallStrategy):
        def screen(self, data: dict, date_str: str, params: dict):
            pop = super().screen(data, date_str, params)
            for c in pop:
                if c.ticker == "JRNL":
                    c.journal_only = True
            return pop

    timely_ts = int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())
    earnings = [_earning("MSFT", DAY1, 3.40, 3.10), _earning("NEUT", DAY1, 1.60, 1.40), _earning("SHRT", DAY1, 0.90, 1.30), _earning("JRNL", DAY1, 2.10, 1.80)]
    per_dir = {"MSFT": ("long", 0.84), "NEUT": ("neutral", 0.45), "SHRT": ("short", 0.82), "JRNL": ("long", 0.72)}
    skipped, news_map = {"NEUT", "SHRT", "JRNL"}, {tk: timely_ts for tk in ("MSFT", "NEUT", "SHRT", "JRNL")}

    # Day 1: MSFT priced & recommended; NEUT/SHRT/JRNL skip Phase 3A/3B with reference_close=None.
    now_d1 = after_close(DAY1)
    patch_pipeline_clock(monkeypatch, now_d1)
    with RealWireReplay(session_date=DAY1.isoformat(), now=now_d1, ticker_aliases={"MSFT": "AAPL"}, gemini_responder=_make_gemini_responder([], per_ticker_direction=per_dir, selected_tickers=["MSFT"])) as r1:
        r1.http_override = _finnhub_bars_override(r1, earnings=earnings, news_ts=news_map, liq_only={tk: 60.0 for tk in skipped}, liq_sessions=trailing_sessions(DAY1, 20))
        with _runner(cohorts, cfg, gen_id, state_dir, now_d1, _JournalEarnings()) as runner:
            res_d1 = runner.run_daily(DAY1.isoformat())
            _assert_clean(res_d1)
            for row in res_d1.values():
                assert row["candidate_bar_quarantines"] == [] and not row.get("candidate_input_issues") and row["cutoff_late"] == []
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert set(by_tkr) == {"MSFT", "NEUT", "SHRT", "JRNL"} and by_tkr["MSFT"]["reference_close"] is not None
                assert all(by_tkr[tk]["reference_close"] is None for tk in skipped) and [r["ticker"] for r in row["recommendations"]] == ["MSFT"]
        assert not (skipped & single_day_alpaca_bar_symbols(r1.requests)) and not (skipped & yfinance_requested_symbols(r1.yfinance_calls))
    rep_d1 = build_operational_report(tmp_path, gen_id, DAY1.isoformat(), expected_cohorts=tuple(c.name for c in cohorts))
    assert rep_d1["outcome"] == "clean" and rep_d1["source_health_failures"] == [] and rep_d1["invariant_violations"] == []

    # Day 2: all 4 dedup as prior_evaluated (0 Finnhub news, 0 LLM prompts).
    now_d2, d2_news, d2_prompts = after_close(DAY2), [], []
    patch_pipeline_clock(monkeypatch, now_d2)
    with RealWireReplay(session_date=DAY2.isoformat(), now=now_d2, ticker_aliases={"MSFT": "AAPL"}, gemini_responder=_make_gemini_responder(d2_prompts, per_ticker_direction=per_dir, selected_tickers=[])) as r2:
        r2.http_override = _finnhub_bars_override(r2, earnings=earnings, news_ts=news_map, liq_only={tk: 60.0 for tk in skipped}, liq_sessions=trailing_sessions(DAY2, 20), news_calls=d2_news)
        with _runner(cohorts, cfg, gen_id, state_dir, now_d2, _JournalEarnings()) as runner:
            res_d2 = runner.run_daily(DAY2.isoformat())
            _assert_clean(res_d2)
            assert all(row["signals"] == [] for row in res_d2.values()) and not (set(news_map) & set(d2_news)) and d2_prompts == []
            health = runner.generation_db.read_strategy_health(runner._epoch_id, session=DAY2)
            assert len(health) == 2
            assert all(rec.status == "legitimate_no_event" and {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]} == {tk: "prior_evaluated" for tk in news_map} for rec in health)


def test_e2e_use_llm_false_isolated_view_projection_keeps_raw_long_actionable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen_id, cfg = "gen-prb-view-proj", _cfg("earnings_call", risk_gate=RiskGateSettings(long_only=True))
    state_dir = register_generation(tmp_path, gen_id, cfg, DAY2)
    cohorts = [
        CohortConfig(name="iso_llm_3m", state_dir=str(state_dir / "iso_llm_3m"), horizon="3m", size_profile="50k", use_llm=True, committee_mode="committee"),
        CohortConfig(name="iso_nollm_3m", state_dir=str(state_dir / "iso_nollm_3m"), horizon="3m", size_profile="50k", use_llm=False, committee_mode="formula"),
    ]
    timely_ts, now_d2 = int(datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc).timestamp()), after_close(DAY2)
    patch_pipeline_clock(monkeypatch, now_d2)

    with RealWireReplay(session_date=DAY2.isoformat(), now=now_d2, ticker_aliases={"MSFT": "LMT"}, gemini_responder=_make_gemini_responder([], per_ticker_direction={"AAPL": ("neutral", 0.45), "MSFT": ("short", 0.80), "ONLYSHRT": ("short", 0.85)}, selected_tickers=[])) as replay:
        replay.http_override = _finnhub_bars_override(replay, earnings=[_earning("AAPL", DAY2, 2.60, 2.10), _earning("MSFT", DAY2, 3.80, 3.10), _earning("ONLYSHRT", DAY2, 0.60, 1.20)], news_ts={"AAPL": timely_ts, "MSFT": timely_ts, "ONLYSHRT": timely_ts}, liq_only={"ONLYSHRT": 55.0}, liq_sessions=trailing_sessions(DAY2, 20))
        with _runner(cohorts, cfg, gen_id, state_dir, now_d2, EarningsCallStrategy()) as runner:
            res = runner.run_daily(DAY2.isoformat())
            _assert_clean(res)
            for row in res.values():
                by_tkr = {s["ticker"]: s for s in row["signals"]}
                assert row["candidate_bar_quarantines"] == [] and set(by_tkr) == {"AAPL", "MSFT", "ONLYSHRT"}
                assert by_tkr["AAPL"]["reference_close"] is not None and by_tkr["MSFT"]["reference_close"] is not None and by_tkr["ONLYSHRT"]["reference_close"] is None
            nollm, llm = res["iso_nollm_3m"], res["iso_llm_3m"]
            assert {r["ticker"] for r in nollm["recommendations"]} == {"AAPL", "MSFT"} and all(r["direction"] == "long" for r in nollm["recommendations"]) and len(nollm["intents_staged"]) == 2
            assert llm["recommendations"] == [] and llm["intents_staged"] == []
        assert "ONLYSHRT" not in single_day_alpaca_bar_symbols(replay.requests) and "ONLYSHRT" not in yfinance_requested_symbols(replay.yfinance_calls)


def test_e2e_single_pass_govt_contracts_cap_norm_prefetch_reuse_and_unreviewed_anomaly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gen_id = "gen-prb-govt-singlepass"
    cfg = _cfg("govt_contracts", blocked_tickers=("GD",), usaspending=replace(DEFAULT_GENERATION_CONFIG.usaspending, scoring_mode="cap_normalized", min_award_amount=10_000_000.0, min_award_to_mcap=0.001, full_score_ratio=0.05))
    state_dir = register_generation(tmp_path, gen_id, cfg, DAY1)
    cohorts = two_horizon_cohorts(state_dir, use_llm=False)
    cohort_names = tuple(c.name for c in cohorts)
    awd = lambda iid, key, aid, name, uei, amt: {"internal_id": iid, "generated_internal_id": key, "Award ID": aid, "Recipient Name": name, "Recipient UEI": uei, "recipient_id": f"hash-{iid}", "Award Amount": amt, "Awarding Agency": "Department of Defense", "Base Obligation Date": "2026-12-04", "Start Date": "2026-12-04", "Last Modified Date": "2026-12-04 12:00:00"}
    awards = [
        awd(991001, "CONT_AWD_PRB_LMT_0001", "PRB-LMT-0001", "LOCKHEED MARTIN CORPORATION", "H7PNSVNN5827", 6_500_000_000.0),
        awd(991002, "CONT_AWD_PRB_GD_0002", "PRB-GD-0002", "GENERAL DYNAMICS CORPORATION", "SMNWM6HN79X5", 3_000_000_000.0),
        awd(991003, "CONT_AWD_PRB_UNV_0003", "PRB-UNV-0003", "ALPHA PRIVATE HOLDINGS GROUP LLC", "ZZZZZZZZZZZZ", 120_000_000.0),
    ]

    def _run_day(session: date):
        now_utc, pf = after_close(session), []
        patch_pipeline_clock(monkeypatch, now_utc)
        patch_usaspending_clock(monkeypatch, datetime.combine(session, time(15, 0), ET).astimezone(timezone.utc))

        def _http(req: httpx.Request) -> httpx.Response | None:
            if req.url.host == "api.finnhub.io" and req.url.path.endswith("/stock/profile2"):
                pf.append(str(req.url.params.get("symbol") or "").strip().upper())
                return None
            if req.url.host == "api.usaspending.gov":
                if req.url.path.endswith("/search/spending_by_award/"):
                    return json_resp(req, {"results": awards, "page_metadata": {"page": 1, "hasNext": False}})
                if "/awards/" in req.url.path:
                    key = req.url.path.rstrip("/").split("/awards/", 1)[1]
                    for row in awards:
                        if row["generated_internal_id"] == key:
                            return json_resp(req, {"id": row["internal_id"], "generated_unique_award_id": key, "piid": row["Award ID"], "recipient": {"recipient_hash": row["recipient_id"], "recipient_name": row["Recipient Name"], "recipient_uei": row["Recipient UEI"], "parent_recipient_name": row["Recipient Name"], "parent_recipient_uei": row["Recipient UEI"]}})
            return None

        with RealWireReplay(session_date=session.isoformat(), now=now_utc, http_override=_http) as replay:
            with _runner(cohorts, cfg, gen_id, state_dir, now_utc, GovtContractsStrategy()) as runner:
                return runner.run_daily(session.isoformat()), runner.generation_db.read_strategy_health(runner._epoch_id, session=session), pf, replay.yfinance_calls

    expected_anomaly = lambda sess: [{"code": "govt_contracts_unreviewed_top_award", "strategy": "govt_contracts", "session": sess.isoformat(), "horizons": ["30d", "3m"], "count": 1, "award_ids": ["PRB-UNV-0003"]}]

    # Day 1: LMT prefetched once via profile2, 0 Yahoo calls; GD blocked; UNV emits quiet anomaly.
    res_d1, health_d1, pf_d1, yf_d1 = _run_day(DAY1)
    _assert_clean(res_d1)
    assert all([s["ticker"] for s in r["signals"]] == ["LMT"] and r["signals"][0]["reference_close"] is not None and r["intents_staged"] for r in res_d1.values())
    assert pf_d1 == ["LMT"] and yf_d1 == [] and len(health_d1) == 2
    for rec in health_d1:
        assert (rec.strategy, rec.status) == ("govt_contracts", "signals") and "cap_normalization_deferred" not in rec.evidence
        assert (rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["excluded_count"]) == (2, 1, 2)
        assert (rec.evidence["actionable_candidate_count"], rec.evidence["unreviewed_award_count"], rec.evidence["unreviewed_award_ids"]) == (1, 1, ["PRB-UNV-0003"])
        assert {r["ticker"] for r in rec.evidence["admission_manifest"]["discovered"]} == {"LMT", "GD"}
        assert {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]} == {"GD": "blocked_ticker"}
    rep_d1 = build_operational_report(tmp_path, gen_id, DAY1.isoformat(), expected_cohorts=cohort_names)
    assert rep_d1["outcome"] == "clean" and rep_d1["input_coverage_valid"] and not rep_d1["performance_claims_withheld"] and rep_d1["source_health_failures"] == [] and rep_d1["invariant_violations"] == [] and rep_d1["quiet_anomalies"] == expected_anomaly(DAY1)

    # Day 2: LMT fills on open; 0 profile fetches & 0 Yahoo calls; prior_evaluated + blocked + unverified scope exclusion.
    res_d2, health_d2, pf_d2, yf_d2 = _run_day(DAY2)
    _assert_clean(res_d2)
    assert all(r["signals"] == [] and r["trades_opened"] for r in res_d2.values()) and pf_d2 == [] and yf_d2 == [] and len(health_d2) == 2
    for rec in health_d2:
        assert (rec.strategy, rec.status, rec.signal_count) == ("govt_contracts", "legitimate_no_event", 0) and "cap_normalization_deferred" not in rec.evidence
        assert (rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["excluded_count"]) == (2, 0, 3)
        assert (rec.evidence["actionable_candidate_count"], rec.evidence["unreviewed_award_count"], rec.evidence["unreviewed_award_ids"]) == (0, 1, ["PRB-UNV-0003"])
        assert rec.evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
        assert {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]} == {"LMT": "prior_evaluated", "GD": "blocked_ticker"}
    rep_d2 = build_operational_report(tmp_path, gen_id, DAY2.isoformat(), expected_cohorts=cohort_names)
    assert rep_d2["outcome"] == "clean" and rep_d2["invariant_violations"] == [] and rep_d2["quiet_anomalies"] == expected_anomaly(DAY2)
