"""End-to-end RealWireReplay -> DataAcquisitionService -> DailyRunner tests for PR A."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.fixtures.real_payloads.replay import RealWireReplay
from tests.helpers.pipeline_harness import (
    after_close,
    alpaca_bar,
    json_resp,
    make_gemini_responder,
    patch_pipeline_clock,
    real_price_source,
    trailing_sessions,
    two_horizon_cohorts,
)
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.modules.commodity_macro import CommodityMacroStrategy
from tradingagents.strategies.modules.earnings_call import EarningsCallStrategy
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, _issue_reference

DAY1, DAY2, _COMMIT = date(2026, 12, 7), date(2026, 12, 8), "pra-e2e-commit"


def _cfg(strategy: str):
    return replace(
        DEFAULT_GENERATION_CONFIG,
        enabled_strategies=(strategy,),
        paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, benchmark_symbols=("SPY", "BIL")),
    )


def _earning(sym: str, session: date, actual: float, est: float, hour: str = "bmo") -> dict[str, Any]:
    return {"symbol": sym, "date": session.isoformat(), "year": 2026, "quarter": 4, "hour": hour, "epsActual": actual, "epsEstimate": est}


def _news(sym: str, ts: int, nid: int | None = None) -> list[dict[str, Any]]:
    return [{"id": nid if nid is not None else (hash(sym) & 0xFFFF), "headline": f"{sym} Q4 earnings beat expectations", "summary": f"{sym} posted strong revenue and raised guidance.", "source": "Reuters", "datetime": ts, "url": f"https://example.test/{sym.lower()}", "category": "company"}]


def _assert_clean(results: dict[str, Any]) -> None:
    assert len(results) == 2
    assert all(not r["error"] and r["execution_valid"] and r["staging_valid"] and not r["degraded"] for r in results.values())


def test_e2e_sip_liquidity_prefilter_excludes_absent_and_penny_pre_llm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now_utc = after_close(DAY2)
    patch_pipeline_clock(monkeypatch, now_utc)
    sessions_20, prompts, liq_calls = trailing_sessions(DAY2, 20), [], []
    pub_ts = int(datetime(2026, 12, 8, 14, 30, tzinfo=timezone.utc).timestamp())
    earnings = [_earning("PFX", DAY2, 0.90, 0.20), _earning("PENNY", DAY2, 0.80, 0.20), _earning("AAPL", DAY2, 2.40, 2.10), _earning("MSFT", DAY2, 3.50, 3.10)]

    with RealWireReplay(session_date=DAY2.isoformat(), now=now_utc, ticker_aliases={"MSFT": "AAPL"}, gemini_responder=make_gemini_responder(prompts, selected_tickers=["AAPL", "MSFT"])) as replay:
        orig_bars = replay._handle_alpaca_bars

        def _http(req: httpx.Request) -> httpx.Response | None:
            host, path, params = req.url.host, req.url.path, req.url.params
            if host == "api.finnhub.io":
                if path.endswith("/calendar/earnings"):
                    return json_resp(req, {"earningsCalendar": earnings})
                if path.endswith("/company-news"):
                    return json_resp(req, _news(params.get("symbol", ""), pub_ts))
                if path.endswith("/stock/peers"):
                    return json_resp(req, [])
            if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
                s_d, e_d = params.get("start", "")[:10], params.get("end", params.get("start", ""))[:10]
                syms = [s.strip() for s in params.get("symbols", "").split(",") if s.strip()]
                if s_d < e_d and (params.get("adjustment") or "raw").lower() == "raw":
                    liq_calls.append(syms)
                doc = json.loads(orig_bars(req, params).content.decode("utf-8"))
                doc["bars"].pop("PFX", None)
                if "PENNY" in syms:
                    doc["bars"]["PENNY"] = [alpaca_bar(d, close=2.50, volume=800_000) for d in (sessions_20 if s_d < e_d else [DAY2])]
                return json_resp(req, doc)
            return None

        replay.http_override = _http
        with DailyRunner(two_horizon_cohorts(tmp_path, use_llm=True), _cfg("earnings_call"), generation_id="gen-pra-liq", generation_commit=_COMMIT, state_dir=tmp_path, price_source=real_price_source(now_utc), strategies=[EarningsCallStrategy()]) as runner:
            results = runner.run_daily(DAY2.isoformat())
            assert len(liq_calls) == 1 and set(liq_calls[0]) == {"AAPL", "MSFT", "PENNY", "PFX"}
            _assert_clean(results)
            assert all(not r.get("candidate_input_issues") and {s["ticker"] for s in r["signals"]} == {"AAPL", "MSFT"} for r in results.values())
            assert prompts and all("PFX" not in p and "PENNY" not in p for p in prompts) and any("AAPL" in p for p in prompts) and any("MSFT" in p for p in prompts)
            health = runner.generation_db.read_strategy_health(runner._epoch_id, session=DAY2)
            assert len(health) == 2
            for rec in health:
                assert (rec.strategy, rec.status) == ("earnings_call", "signals")
                assert (rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["excluded_count"]) == (4, 2, 2)
                m = rec.evidence["admission_manifest"]
                assert {r["ticker"]: r["reason"] for r in m["excluded"]} == {"PFX": "illiquid_or_untradable", "PENNY": "illiquid_or_untradable"}
                assert {r["ticker"] for r in m["admitted"]} == {"AAPL", "MSFT"}


def test_e2e_sip_liquidity_prefilter_outage_defers_without_dropping_valid_stocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now_utc = after_close(DAY2)
    patch_pipeline_clock(monkeypatch, now_utc)
    pub_ts = int(datetime(2026, 12, 8, 14, 30, tzinfo=timezone.utc).timestamp())

    def _http(req: httpx.Request) -> httpx.Response | None:
        host, path, params = req.url.host, req.url.path, req.url.params
        if host == "api.finnhub.io":
            if path.endswith("/calendar/earnings"):
                return json_resp(req, {"earningsCalendar": [_earning("AAPL", DAY2, 2.40, 2.10)]})
            if path.endswith("/company-news"):
                return json_resp(req, _news("AAPL", pub_ts, nid=101))
            if path.endswith("/stock/peers"):
                return json_resp(req, [])
        if host == "data.alpaca.markets" and path == "/v2/stocks/bars":
            if params.get("start", "")[:10] < params.get("end", params.get("start", ""))[:10] and (params.get("adjustment") or "raw").lower() == "raw":
                return json_resp(req, {"message": "upstream outage"}, status=500)
        return None

    with RealWireReplay(session_date=DAY2.isoformat(), now=now_utc, gemini_responder=make_gemini_responder([], selected_tickers=["AAPL"]), http_override=_http):
        with DailyRunner(two_horizon_cohorts(tmp_path, use_llm=True), _cfg("earnings_call"), generation_id="gen-pra-outage", generation_commit=_COMMIT, state_dir=tmp_path, price_source=real_price_source(now_utc), strategies=[EarningsCallStrategy()]) as runner:
            results = runner.run_daily(DAY2.isoformat())
            _assert_clean(results)
            assert all({s["ticker"] for s in r["signals"]} == {"AAPL"} for r in results.values())


def test_e2e_multi_session_upstream_dedup_carryover_and_partial_replay_determinism(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timely_ts = int(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc).timestamp())
    late_ts = int(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc).timestamp())
    earnings, cfg = [_earning("MSFT", DAY1, 3.60, 3.10, "bmo"), _earning("GD", DAY1, 4.20, 3.70, "amc")], _cfg("earnings_call")

    def _run_day(session: date, selected: list[str], news: list[str], prompts: list[str], fail_3m: bool = False):
        now_utc = after_close(session)
        patch_pipeline_clock(monkeypatch, now_utc)

        def _http(req: httpx.Request) -> httpx.Response | None:
            if req.url.host != "api.finnhub.io":
                return None
            if req.url.path.endswith("/calendar/earnings"):
                return json_resp(req, {"earningsCalendar": earnings})
            if req.url.path.endswith("/company-news"):
                sym = req.url.params.get("symbol", "")
                news.append(sym)
                return json_resp(req, _news(sym, timely_ts if sym == "MSFT" else late_ts, nid=201 if sym == "MSFT" else 202) if sym in {"MSFT", "GD"} else [])
            if req.url.path.endswith("/stock/peers"):
                return json_resp(req, [])
            return None

        with RealWireReplay(session_date=session.isoformat(), now=now_utc, ticker_aliases={"MSFT": "AAPL", "GD": "LMT"}, gemini_responder=make_gemini_responder(prompts, selected_tickers=selected), http_override=_http):
            with DailyRunner(two_horizon_cohorts(tmp_path, use_llm=True), cfg, generation_id="gen-pra-dedup", generation_commit=_COMMIT, state_dir=tmp_path, price_source=real_price_source(now_utc), strategies=[EarningsCallStrategy()]) as runner:
                if fail_3m:
                    orig, tripped = runner._stage_cohort_in_tx, [False]
                    def _fail(book, *a, **kw):
                        if book.config.horizon == "3m" and not tripped[0]:
                            tripped[0] = True
                            raise RuntimeError("simulated transient 3m staging crash")
                        return orig(book, *a, **kw)
                    monkeypatch.setattr(runner, "_stage_cohort_in_tx", _fail)
                    with pytest.raises(RuntimeError, match="simulated transient 3m staging crash"):
                        runner.run_daily(session.isoformat())
                    assert runner.generation_db.read_strategy_health(runner._epoch_id, session=session) == ()
                    assert all(not b.ledger.staging_completed(session, runner._epoch_id, b.policy_id) for b in runner.cohorts)
                    return None, ()
                return runner.run_daily(session.isoformat()), runner.generation_db.read_strategy_health(runner._epoch_id, session=session)

    d1_news: list[str] = []
    res_d1, _ = _run_day(DAY1, ["MSFT"], d1_news, [])
    assert {"MSFT", "GD"} <= set(d1_news)
    _assert_clean(res_d1)
    for row in res_d1.values():
        by_tkr = {s["ticker"]: s["signal_id"] for s in row["signals"]}
        assert set(by_tkr) == {"MSFT", "GD"} and by_tkr["MSFT"] not in row["cutoff_late"] and by_tkr["GD"] in row["cutoff_late"]

    d2_news, d2_prompts = [], []
    _run_day(DAY2, ["GD"], d2_news, d2_prompts, fail_3m=True)
    assert "MSFT" not in d2_news and "GD" in d2_news and all("MSFT" not in p for p in d2_prompts)

    d2r_news, d2r_prompts = [], []
    res_d2, health_d2 = _run_day(DAY2, ["GD"], d2r_news, d2r_prompts)
    assert "MSFT" not in d2r_news and all("MSFT" not in p for p in d2r_prompts)
    _assert_clean(res_d2)
    assert all([s["ticker"] for s in r["signals"]] == ["GD"] and r["replayed"] is False for r in res_d2.values())
    by_pol = {rec.policy_id: rec for rec in health_d2}
    assert set(by_pol) == {"foundation-30d", "foundation-3m"}
    for rec in by_pol.values():
        assert rec.evidence["discovered_count"] == 2
        assert {r["ticker"]: r["reason"] for r in rec.evidence["admission_manifest"]["excluded"]} == {"MSFT": "prior_evaluated"}
        assert rec.evidence["source_coverage"]["finnhub"]["earnings_news_skipped_prior"] == 1


@pytest.mark.parametrize("tampered_payload", [{"reason_code": "insufficient_history", "extra": "tamper"}, {"reason_code": "insufficient_history", "severity": "bogus"}, {"reason_code": "bogus_code", "severity": "isolated"}])
def test_tampered_isolated_candidate_issue_fails_closed_on_completed_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tampered_payload: dict[str, Any]) -> None:
    bad_obj = SimpleNamespace(issue_id="candidate_input_issue_" + "a" * 32, epoch_id="epoch-1", session=DAY1, dependency_kind="volatility_history", reason_code="insufficient_history", severity="bogus", ticker="IPO")
    assert _issue_reference(bad_obj, ["c1"])["severity"] == "provider_outage"

    now_d1 = after_close(DAY1)
    patch_pipeline_clock(monkeypatch, now_d1)
    with RealWireReplay(session_date=DAY1.isoformat(), now=now_d1):
        with DailyRunner(two_horizon_cohorts(tmp_path, use_llm=False), replace(DEFAULT_GENERATION_CONFIG, enabled_strategies=("commodity_macro",)), generation_id="gen-pra-tamper", generation_commit=_COMMIT, state_dir=tmp_path, price_source=real_price_source(now_d1), strategies=[CommodityMacroStrategy()]) as runner:
            assert all(not r["error"] and r["staging_valid"] for r in runner.run_daily(DAY1.isoformat()).values())
            with runner.generation_db.transaction(immediate=True) as conn:
                conn.execute("INSERT INTO candidate_input_issues (issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             ("candidate_input_issue_" + "b" * 32, runner._epoch_id, DAY1.isoformat(), "volatility_history", "IPO", json.dumps(tampered_payload), now_d1.isoformat()))
            replay_res = runner.run_daily(DAY1.isoformat())
            assert len(replay_res) == 2
            for row in replay_res.values():
                assert not row["staging_valid"] and row["degraded"]
                ipo = [i for i in (row.get("candidate_input_issues") or []) if i["ticker"] == "IPO"]
                assert len(ipo) == 1 and ipo[0]["severity"] == "provider_outage"
