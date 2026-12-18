"""Native transports and aggregate analysis must fit one wall-clock budget."""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import CohortConfig
from tradingagents.strategies.data_sources import http_client
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.fred_source import FREDSource
from tradingagents.strategies.data_sources.llm_utils import GeminiClient, GeminiTransportError, call_analysis_model
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.data_sources.request_policy import provider_budget
from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
from tradingagents.strategies.metrics.models import StrategyHealthRecord
from tradingagents.strategies.modules.admission import admit_candidates
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration import daily_pipeline
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, hold_incomplete_model_sample
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded, ModelTransportError, current_model_deadline, model_budget
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee


@contextmanager
def _http_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def stalled_server():
    started, release = threading.Event(), threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            started.set()
            release.wait(timeout=15)
        do_POST = do_GET
    with _http_server(Handler) as server:
        server.started, server.release = started, release
        try:
            yield server
        finally:
            release.set()


def _runner(tmp_path, *, cohorts=(), config=DEFAULT_GENERATION_CONFIG, analyzer=None, price_source=None):
    return DailyRunner(
        list(cohorts), config, generation_id="gen_test", generation_commit="test-commit", state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(config, registry=DataSourceRegistry()),
        analyzer=analyzer, price_source=price_source, strategies=[],
    )


@pytest.mark.parametrize("linger_after_gather", [False, True])
def test_fred_native_transport_does_not_hold_subprocess_after_gather(stalled_server, linger_after_gather):
    script = (
        'import sys, threading, time\n'
        'from tradingagents.strategies.data_sources.fred_source import FREDSource\n'
        'from tradingagents.strategies.data_sources.request_policy import provider_budget\n'
        'from tradingagents.strategies.orchestration.data_acquisition import _gather_with_timeout\n'
        f'source=FREDSource(api_key="offline"); source._base_url="http://127.0.0.1:{stalled_server.server_port}"\n'
        'print("ready",flush=True); assert sys.stdin.readline()=="go\\n"; start=time.monotonic()\n'
        'def fetch():\n'
        ' with provider_budget("fred",time.monotonic()+1,max_attempts=1):\n'
        '  return source.fetch_series("UNRATE","2026-10-01","2026-10-06")\n'
        'result=_gather_with_timeout({"fred":(fetch,())},1.2); assert "error" in result["fred"]\n'
        'if sys.argv[1]=="linger": threading.Thread(target=threading.Event().wait,daemon=False,name="linger").start()\n'
        'print("gathered",time.monotonic()-start,flush=True)\n'
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, "linger" if linger_after_gather else "natural-exit"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        ready, _, _ = select.select([child.stdout], [], [], 10)
        assert ready and os.read(child.stdout.fileno(), 6) == b"ready\n"
        started = time.monotonic()
        if linger_after_gather:
            with pytest.raises(subprocess.TimeoutExpired) as err:
                child.communicate(input=b"go\n", timeout=2.5)
            assert b"gathered " in (err.value.stdout or b"") and child.poll() is None
        else:
            stdout, stderr = child.communicate(input=b"go\n", timeout=2.5)
            assert child.returncode == 0, stderr
            assert stdout.startswith(b"gathered ") and time.monotonic() - started < 2.5
        assert stalled_server.started.is_set()
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


def test_real_responses_transport_deadline_and_trickle_body_kill(stalled_server):
    client = GeminiClient(api_key="offline", base_url=f"http://127.0.0.1:{stalled_server.server_port}/v1beta")
    started = time.monotonic()
    with model_budget(started + 1.5), pytest.raises(ModelDeadlineExceeded):
        call_analysis_model(client, model="gemini-4-neon", system="sys", prompt="hi", max_tokens=30, temperature=0, effort="high")
    assert stalled_server.started.is_set() and time.monotonic() - started < 3

    trickle_started = threading.Event()
    class TrickleHandler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", "10000"); self.end_headers()
            trickle_started.set()
            try:
                for _ in range(100):
                    self.wfile.write(b" " * 100); self.wfile.flush(); time.sleep(0.03)
            except (BrokenPipeError, ConnectionResetError):
                pass
    with _http_server(TrickleHandler) as srv:
        src = FREDSource(api_key="offline")
        src._base_url = f"http://127.0.0.1:{srv.server_port}"
        began = time.monotonic()
        with provider_budget("fred", began + 0.7, max_attempts=1), pytest.raises(SourceFetchError) as exc:
            src.fetch_series("UNRATE", "2026-10-01", "2026-10-06")
        assert exc.value.reason_code == "timeout" and trickle_started.is_set() and time.monotonic() - began < 1.5


def test_model_provenance_native_headers_and_disabled_sdk_retries(monkeypatch):
    # Unpinned alias provenance via MockTransport.
    client = GeminiClient(api_key="offline")
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, json={"responseId": "response-1", "modelVersion": "gemini-4-hydrogen", "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}]}, request=req
    ))
    prov: dict[str, object] = {}
    with httpx.Client(transport=transport, follow_redirects=False) as http:
        assert call_analysis_model(client, model="gemini-4-hydrogen", system="s", prompt="p", max_tokens=10, temperature=0, effort="high", provenance=prov, http_client=http) == "{}"
    assert prov == {
        "configured_model": "gemini-4-hydrogen", "returned_model": "gemini-4-hydrogen", "returned_revision": None,
        "identity_status": "unpinned", "response_id": "response-1", "reasoning_effort": "high",
        "billing_mode": "api", "effective_output_limit": 65535,
    }

    # Pinned revision, headers, and zero key leakage over real HTTP.
    observed: dict[str, object] = {}
    class OkHandler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            observed["headers"] = {k.lower(): v for k, v in self.headers.items()}
            observed["request"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({"responseId": "resp_local", "modelVersion": "gemini-4-neon-007", "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    with _http_server(OkHandler) as srv:
        prov2: dict[str, object] = {}
        c2 = GeminiClient(api_key="offline-private", base_url=f"http://127.0.0.1:{srv.server_port}/v1beta")
        with model_budget(time.monotonic() + 5):
            assert call_analysis_model(c2, model="gemini-4-neon", system="sys", prompt="hi", max_tokens=10, temperature=0, effort="high", provenance=prov2) == "{}"
        assert observed["headers"]["x-goog-api-key"] == "offline-private"
        assert observed["request"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
        assert prov2["returned_revision"] == "gemini-4-neon-007" and prov2["identity_status"] == "pinned"
        assert "offline-private" not in json.dumps(prov2)

    # SDK retries disabled and provider body not leaked on 429.
    calls: list[int] = []
    class RateLimitHandler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(1); self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"error":{"message":"private-provider-body","type":"rate_limit_error"}}'
            self.send_response(429); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    with _http_server(RateLimitHandler) as srv:
        c3 = GeminiClient(api_key="offline", base_url=f"http://127.0.0.1:{srv.server_port}/v1beta")
        with model_budget(time.monotonic() + 5), pytest.raises(ModelTransportError) as exc:
            call_analysis_model(c3, model="gemini-4-hydrogen", system="s", prompt="p", max_tokens=10, temperature=0, effort="high", max_retries=1)
        assert calls == [1] and exc.value.status_code == 429 and "private-provider-body" not in str(exc.value)

    # FRED REST contract preserves vintage and missing marker.
    fred_obs: dict[str, object] = {}
    def _fred_transport(method, url, **opts):
        fred_obs.update(opts)
        return httpx.Response(200, json={"count": 3, "offset": 0, "limit": 100000, "observations": [
            {"date": "2026-10-01", "value": "4.0", "realtime_start": "2026-10-07", "realtime_end": "2026-10-07"},
            {"date": "2026-10-02", "value": ".", "realtime_start": "2026-10-07", "realtime_end": "2026-10-07"},
            {"date": "2026-10-05", "value": "5.0", "realtime_start": "2026-10-07", "realtime_end": "2026-10-07"},
        ]})
    monkeypatch.setattr(http_client, "httpx_request", _fred_transport)
    res = FREDSource(api_key="private-test-key").fetch_series("UNRATE", "2026-10-01", "2026-10-06", as_of="2026-10-07")
    assert res.iloc[0] == 4 and res.isna().iloc[1] and res.iloc[2] == 5
    assert fred_obs["params"]["realtime_start"] == fred_obs["params"]["realtime_end"] == "2026-10-07"
    assert fred_obs["params"]["file_type"] == "json" and 0 < fred_obs["timeout"] <= 15


def test_enrichment_budget_invalidation_committee_and_analyzer_roles(tmp_path, monkeypatch):
    # Expired budget skips every candidate without calling analyzer.
    def unexpected(*a, **kw): pytest.fail("No model call may start after aggregate budget exhaustion")
    eng = _runner(tmp_path / "r1", analyzer=SimpleNamespace(analyze_supply_chain=unexpected, analyze_commodity_macro=unexpected))
    try:
        cands = [Candidate(ticker="DAL", date="2026-10-09", direction="long", score=0.7, metadata={"needs_llm_analysis": True, "analysis_type": k, "headline": "Factory closes", "deterministic_evidence_complete": True}) for k in ("supply_chain", "commodity_macro")]
        with model_budget(time.monotonic() - 1):
            enriched = eng._enrich_with_llm(cands, "supply_chain")
        assert len(enriched) == 2 and all(c.journal_only and c.metadata["analysis_failure_reason"] == "model_deadline_exhausted" for c in enriched)
    finally:
        eng.close()

    # Mid-batch expiry invalidates already-completed prefix too.
    now = [100.0]
    monkeypatch.setattr("tradingagents.strategies.runtime_deadline.time.monotonic", lambda: now[0])
    calls: list[tuple] = []
    def analyze(*a, **kw):
        calls.append(a); now[0] += 2
        return {"direction": "long", "conviction": 0.8, "rationale": "Retained disruption"}
    eng2 = _runner(tmp_path / "r2", analyzer=SimpleNamespace(analyze_supply_chain=analyze))
    try:
        cands2 = [Candidate(ticker=t, date="2026-10-09", direction="long", score=0.5, metadata={"needs_llm_analysis": True, "analysis_type": "supply_chain", "headline": "Plant closes"}) for t in ("DAL", "UAL")]
        with model_budget(103):
            res2 = eng2._enrich_with_llm(cands2, "supply_chain")
        assert len(calls) == 2 and all(c.journal_only and c.metadata["analysis_failure_reason"] == "model_deadline_exhausted" for c in res2)
    finally:
        eng2.close()
    monkeypatch.undo()

    # Committee deadline holds cash, backoff cannot exceed deadline, failed later call clears provenance.
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG)
    monkeypatch.setattr(committee, "_get_client", lambda: GeminiClient(api_key="offline"))
    with model_budget(time.monotonic() - 1):
        assert committee.synthesize_horizon("30d", [{"ticker": "DAL", "direction": "long", "score": 2.1, "strategy": "supply_chain"}]) == []
    assert committee.last_decision_status["degraded"] is True and committee.last_decision_status["reason"] == "model_deadline_exhausted"

    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", lambda *a, **kw: (_ for _ in ()).throw(GeminiTransportError("rate_limit_exceeded", status_code=429)))
    started = time.monotonic()
    with model_budget(started + 0.2), pytest.raises(ModelDeadlineExceeded):
        committee._call_llm(system="s", prompt="p")
    assert time.monotonic() - started < 0.15

    sig = {"ticker": "DAL", "direction": "long", "score": 2.1, "strategy": "supply_chain"}
    def first(*a, **kw):
        committee.last_call_provenance = {"configured_model": committee._model_name, "returned_model": "prev", "returned_revision": None, "identity_status": "unpinned", "response_id": "prev-id"}
        return []
    monkeypatch.setattr(committee, "_llm_synthesize", first); committee.synthesize_horizon("30d", [sig])
    monkeypatch.setattr(committee, "_llm_synthesize", lambda *a, **kw: None); committee.synthesize_horizon("30d", [sig])
    assert committee.last_decision_status["model_provenance"]["returned_model"] is None and committee.last_decision_status["model_provenance"]["response_id"] is None

    # Analyzer role selection without mutating configured model.
    analyzer = LLMAnalyzer({"autoresearch": {"autoresearch_model": "gemini-4-hydrogen", "llm_effort": "high", "thesis_model": "gemini-4-neon", "thesis_effort": "high"}})
    seen_roles: list[tuple[str, str]] = []
    monkeypatch.setattr(analyzer, "_get_client", lambda: SimpleNamespace())
    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", lambda c, **kw: (seen_roles.append((kw["model"], kw["effort"])), '{"direction":"neutral","score":0.2}')[1])
    analyzer.analyze_supply_chain("Fuel shock", "Summary", "DAL", ["UAL"])
    analyzer.analyze_commodity_macro("GLD", "gold", {}, {})
    assert seen_roles == [("gemini-4-neon", "high"), ("gemini-4-hydrogen", "high")] and analyzer._model_name == "gemini-4-hydrogen"

    # Timeout coverage propagates to full horizon and committee status.
    held, degraded = hold_incomplete_model_sample(
        [{"ticker": "DAL", "metadata": {"analysis_status": "validated"}}, {"ticker": "UAL", "metadata": {"analysis_status": "failed", "analysis_failure_reason": "model_deadline_exhausted"}}],
        [StrategyHealthRecord("h", "e", date(2026, 10, 9), "p", "supply_chain", "signals", 2, {"candidate_count": 2})],
    )
    assert len(held) == 2 and all(s["journal_only"] for s in held)
    assert degraded[0].status == "data_failure" and degraded[0].evidence["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
    c_fresh = PortfolioCommittee({})
    assert c_fresh.synthesize_horizon("30d", held) == []
    assert c_fresh.last_decision_status["status"] == "failed" and c_fresh.last_decision_status["reason"] == "model_deadline_exhausted"


def test_standalone_screen_shares_one_budget_and_filtered_timeout_holds_samples(tmp_path, monkeypatch):
    eng = _runner(tmp_path / "standalone")
    try:
        eng._epoch_id = "fixture"
        seen: list[float | None] = []
        eng.strategies = [SimpleNamespace(name=n, data_sources=[], get_default_params=lambda **kw: {}, screen=lambda *a: (seen.append(current_model_deadline()), [])[1]) for n in ("supply_chain", "litigation")]
        eng._active_strategy_names = frozenset({"supply_chain", "litigation"})
        monkeypatch.setattr(daily_pipeline, "_build_regime_model", lambda *_a: {})
        with model_budget(time.monotonic() + 60):
            eng._screen_for_horizon({}, "2026-10-09", "30d")
        assert seen[0] is not None and seen[0] == seen[1] and current_model_deadline() is None
    finally:
        eng.close()


@pytest.mark.parametrize("filtered_kind", ["unresolved", "post_llm_blocked", "blocked_pre_llm"])
def test_filtered_timeout_horizon_holds_earlier_and_retained_late_samples(tmp_path, monkeypatch, filtered_kind):
    session = date(2026, 10, 9)
    cfg = replace(DEFAULT_GENERATION_CONFIG, blocked_tickers=("BLOCKED",))
    cohorts = [CohortConfig(name=f"c_{h}", state_dir=str(tmp_path / f"c_{h}"), horizon=h, size_profile="5k", use_llm=False) for h in ("3m", "30d")]
    eng = _runner(tmp_path / "phase2", cohorts=cohorts, config=cfg, price_source=SimpleNamespace())
    try:
        eng._epoch_id = "epoch"
        cand = Candidate(ticker="" if filtered_kind == "unresolved" else "BLOCKED", date=str(session), direction="long", score=0.5, metadata={"needs_llm_analysis": True, "analysis_type": "litigation", "case_name": "Retained case"})
        screen_fn = (lambda *a: admit_candidates("litigation", [cand], budget=None)) if filtered_kind == "post_llm_blocked" else (lambda *a: [cand])
        eng.strategies = [SimpleNamespace(name="litigation", data_sources=[], get_default_params=lambda **kw: {}, screen=screen_fn)]
        eng._active_strategy_names = frozenset({"litigation"})
        monkeypatch.setattr(daily_pipeline, "_build_regime_model", lambda *_a: {})
        with model_budget(time.monotonic() - 1):
            failed = eng._screen_for_horizon({}, str(session), "30d")
        assert failed[0] == []
        if filtered_kind == "blocked_pre_llm":
            ev = failed[2][0].evidence
            assert ev["discovered_count"] == 1 and ev["admitted_count"] == 0 and ev["excluded_count"] == 1
            assert ev["admission_manifest"]["excluded"][0]["reason"] == "blocked_ticker" and "model_coverage" not in ev
            return
        assert failed[2][0].evidence["model_coverage"]["complete"] is False
        now = [100.0]
        monkeypatch.setattr("tradingagents.strategies.runtime_deadline.time.monotonic", lambda: now[0])
        earlier = Candidate(ticker="DAL", date=str(session), direction="long", score=0.5, event_key="earlier", metadata={"event_key": "earlier", "analysis_status": "validated", "observed_at": f"{session}T20:00:00+00:00"})
        retained = {"ticker": "UAL", "strategy": "litigation", "direction": "long", "journal_only": False, "metadata": {"event_key": "retained", "analysis_status": "validated", "retained_from_signal_id": "previous", "observed_at": f"{session}T20:00:00+00:00"}}
        def _phase2_screen(_data, _dt, params):
            if params.get("horizon") == "3m":
                return [earlier]
            now[0] += 10_000.0
            return screen_fn()
        eng.strategies = [SimpleNamespace(name="litigation", data_sources=[], get_default_params=lambda **kw: {"horizon": kw.get("horizon")}, screen=_phase2_screen)]
        monkeypatch.setattr(eng, "_include_retained_late_signals", lambda _s, _e, h, sigs, hlth: (list(sigs) + ([retained] if h == "3m" else []), hlth))
        phase2 = eng._run_phase2_screening(str(session), session, "epoch", datetime.now(timezone.utc), {})
        assert phase2["unclassified_silence"] is False and phase2["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
        assert all(not sigs for sigs, _, _ in phase2["horizon_signals"].values())
        all_sigs = [s for sigs in phase2["horizon_non_actionable"].values() for s in sigs]
        assert {s["ticker"] for s in all_sigs} == {"DAL", "UAL"}
        assert all(s["journal_only"] and s["metadata"]["analysis_failure_reason"] == "model_deadline_exhausted" for s in all_sigs)
        assert all(row.status == "data_failure" for _, _, hlth in phase2["horizon_signals"].values() for row in hlth)
    finally:
        eng.close()
