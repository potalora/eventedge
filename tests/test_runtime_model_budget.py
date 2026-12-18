"""Native transports and aggregate analysis must fit one wall-clock budget."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tradingagents.strategies.data_sources.llm_utils import call_analysis_model


@pytest.fixture
def stalled_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.server.started.set()
            self.server.release.wait(timeout=15)

        def do_POST(self):
            self.do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.started = threading.Event()
    server.release = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize('linger_after_gather', [False, True])
def test_fred_native_transport_does_not_hold_subprocess_after_gather(stalled_server, linger_after_gather):
    import os
    import select

    script = '''
import sys, threading, time
from tradingagents.strategies.data_sources.fred_source import FREDSource
from tradingagents.strategies.data_sources.request_policy import provider_budget
from tradingagents.strategies.orchestration.data_acquisition import _gather_with_timeout
source=FREDSource(api_key="offline")
source._base_url=%r
print("ready",flush=True)
assert sys.stdin.readline() == "go\\n"
start=time.monotonic()
def fetch():
 with provider_budget("fred",time.monotonic()+1,max_attempts=1):
  return source.fetch_series("UNRATE","2026-10-01","2026-10-06")
result=_gather_with_timeout({"fred":(fetch,())},1.2)
assert "error" in result["fred"]
if sys.argv[1] == "linger":
 threading.Thread(target=threading.Event().wait,daemon=False,
                  name="synthetic-post-gather-linger").start()
print("gathered",time.monotonic()-start,flush=True)
''' % (f"http://127.0.0.1:{stalled_server.server_port}")
    mode = "linger" if linger_after_gather else "natural-exit"
    child = subprocess.Popen([sys.executable, "-c", script, mode], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        # Bound cold startup separately. The child waits for GO after imports,
        # so the existing 2.5s guard still covers gather plus natural teardown.
        ready, _, _ = select.select([child.stdout], [], [], 10)
        assert ready, "cold child startup did not become ready"
        assert os.read(child.stdout.fileno(), 6) == b"ready\n"
        started = time.monotonic()
        if linger_after_gather:
            with pytest.raises(subprocess.TimeoutExpired) as error:
                child.communicate(input=b"go\n", timeout=2.5)
            assert b"gathered " in (error.value.stdout or b"")
            assert child.poll() is None, "lingering child must not count as natural exit"
        else:
            stdout, stderr = child.communicate(input=b"go\n", timeout=2.5)
            assert child.returncode == 0, stderr
            assert stdout.startswith(b"gathered ")
            assert time.monotonic() - started < 2.5
        assert stalled_server.started.is_set(), "must exercise the real FRED HTTP boundary"
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


def test_real_responses_transport_is_killed_at_total_deadline(stalled_server):
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient
    from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded, model_budget

    client = GeminiClient(api_key="offline", base_url=f"http://127.0.0.1:{stalled_server.server_port}/v1beta")
    started = time.monotonic()
    with model_budget(started + 1.5), pytest.raises(ModelDeadlineExceeded):
        call_analysis_model(client, model="gemini-4-neon", system="sys", prompt="hi", max_tokens=30, temperature=0, effort="high")
    assert stalled_server.started.is_set(), "must exercise the real Gemini HTTP boundary"
    assert time.monotonic() - started < 3


def test_model_provenance_marks_returned_alias_without_revision_unpinned():
    import httpx
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient
    client = GeminiClient(api_key="offline")
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "responseId": "response-1",
                "modelVersion": "gemini-4-hydrogen",
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}],
            },
            request=req,
        )
    )
    provenance = {}
    with httpx.Client(transport=transport, follow_redirects=False) as http:
        assert call_analysis_model(
            client, model="gemini-4-hydrogen", system="s", prompt="p",
            max_tokens=10, temperature=0, effort="high", provenance=provenance, http_client=http,
        ) == "{}"
    assert provenance == {
        "configured_model": "gemini-4-hydrogen",
        "returned_model": "gemini-4-hydrogen",
        "returned_revision": None,
        "identity_status": "unpinned",
        "response_id": "response-1",
        "reasoning_effort": "high",
        "billing_mode": "api",
        "effective_output_limit": 65535,
    }


def test_expired_budget_skips_every_remaining_required_candidate_and_optional_fallback(tmp_path):
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.modules.base import Candidate
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.runtime_deadline import model_budget

    def unexpected(*args, **kwargs):
        pytest.fail("No model call may start after aggregate budget exhaustion")
    engine = DailyRunner(
        [],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_test",
        generation_commit="test-commit",
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=DataSourceRegistry()),
        analyzer=SimpleNamespace(analyze_supply_chain=unexpected, analyze_commodity_macro=unexpected),
        strategies=[],
    )
    try:
        candidates = [Candidate(ticker="DAL", date="2026-10-09", direction="long", score=.7, metadata={"needs_llm_analysis": True, "analysis_type": kind, "headline": "Factory closes", "deterministic_evidence_complete": True}) for kind in ("supply_chain", "commodity_macro")]
        with model_budget(time.monotonic() - 1):
            enriched = engine._enrich_with_llm(candidates, "supply_chain")
        assert len(enriched) == 2
        assert all(c.journal_only for c in enriched)
        assert all(c.metadata["analysis_failure_reason"] == "model_deadline_exhausted" for c in enriched)
    finally:
        engine.close()


def test_committee_deadline_holds_cash_without_rule_selection(monkeypatch):
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.runtime_deadline import model_budget
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG)
    monkeypatch.setattr(committee, "_get_client", lambda: SimpleNamespace())
    with model_budget(time.monotonic() - 1):
        recs = committee.synthesize_horizon("30d", [{"ticker": "DAL", "direction": "long", "score": 2.1, "strategy": "supply_chain"}])
    assert recs == []
    assert committee.last_decision_status["degraded"] is True
    assert committee.last_decision_status["reason"] == "model_deadline_exhausted"


def test_analyzer_selects_role_without_mutating_configured_models(monkeypatch):
    from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
    analyzer = LLMAnalyzer({"autoresearch": {"autoresearch_model": "gemini-4-hydrogen", "llm_effort": "high", "thesis_model": "gemini-4-neon", "thesis_effort": "high"}})
    seen = []
    monkeypatch.setattr(analyzer, "_get_client", lambda: SimpleNamespace())
    def call(client, **kwargs):
        seen.append((kwargs["model"], kwargs["effort"]))
        return '{"direction":"neutral","score":0.2}'
    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", call)
    analyzer.analyze_supply_chain("Fuel shock", "Summary", "DAL", ["UAL"])
    analyzer.analyze_commodity_macro("GLD", "gold", {}, {})
    assert seen == [("gemini-4-neon", "high"), ("gemini-4-hydrogen", "high")]
    assert analyzer._model_name == "gemini-4-hydrogen"


def test_deadline_invalidates_completed_prefix_of_candidate_sample(tmp_path, monkeypatch):
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.modules.base import Candidate
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.runtime_deadline import model_budget
    now = [100.0]
    monkeypatch.setattr("tradingagents.strategies.runtime_deadline.time.monotonic", lambda: now[0])
    calls = []
    def analyze(*args, **kwargs):
        calls.append(args)
        now[0] += 2
        return {"direction": "long", "conviction": .8, "rationale": "Retained disruption"}
    engine = DailyRunner(
        [],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_test",
        generation_commit="test-commit",
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=DataSourceRegistry()),
        analyzer=SimpleNamespace(analyze_supply_chain=analyze),
        strategies=[],
    )
    try:
        candidates = [Candidate(ticker=ticker, date="2026-10-09", direction="long", score=.5,
                      metadata={"needs_llm_analysis": True, "analysis_type": "supply_chain", "headline": "Plant closes"}) for ticker in ("DAL", "UAL")]
        with model_budget(103):
            result = engine._enrich_with_llm(candidates, "supply_chain")
        assert len(calls) == 2
        assert all(c.journal_only for c in result)
        assert all(c.metadata["analysis_failure_reason"] == "model_deadline_exhausted" for c in result)
    finally:
        engine.close()


def test_rate_limit_backoff_cannot_exceed_shared_deadline(monkeypatch):
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient, GeminiTransportError
    from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded, model_budget
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
    committee = PortfolioCommittee({})
    monkeypatch.setattr(committee, "_get_client", lambda: GeminiClient(api_key="offline"))
    def reject(*args, **kwargs):
        raise GeminiTransportError("rate_limit_exceeded", status_code=429)
    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", reject)
    started = time.monotonic()
    with model_budget(started + .2), pytest.raises(ModelDeadlineExceeded):
        committee._call_llm(system="s", prompt="p")
    assert time.monotonic() - started < .15


def test_native_responses_success_preserves_public_identity_and_client_headers():
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient
    from tradingagents.strategies.runtime_deadline import model_budget
    observed = {}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            observed["headers"] = {key.lower(): value for key, value in self.headers.items()}
            observed["request"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({
                "responseId": "resp_local",
                "modelVersion": "gemini-4-neon-007",
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1",0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provenance = {}
    try:
        client = GeminiClient(api_key="offline-private", base_url=f"http://127.0.0.1:{server.server_port}/v1beta")
        with model_budget(time.monotonic()+5):
            text = call_analysis_model(client, model="gemini-4-neon", system="sys", prompt="hi", max_tokens=10, temperature=0, effort="high", provenance=provenance)
        assert text == "{}"
        assert observed["headers"]["x-goog-api-key"] == "offline-private"
        assert observed["request"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
        assert provenance["returned_revision"] == "gemini-4-neon-007"
        assert provenance["identity_status"] == "pinned"
        assert "offline-private" not in json.dumps(provenance)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_fred_rest_contract_preserves_vintage_and_missing_marker(monkeypatch):
    import httpx
    from tradingagents.strategies.data_sources import http_client
    from tradingagents.strategies.data_sources.fred_source import FREDSource
    observed = {}
    def transport(method, url, **options):
        observed.update(options)
        return httpx.Response(200, json={
            "count":3,"offset":0,"limit":100000,"observations":[
            {"date":"2026-10-01","value":"4.0","realtime_start":"2026-10-07","realtime_end":"2026-10-07"},
            {"date":"2026-10-02","value":".","realtime_start":"2026-10-07","realtime_end":"2026-10-07"},
            {"date":"2026-10-05","value":"5.0","realtime_start":"2026-10-07","realtime_end":"2026-10-07"}]})
    monkeypatch.setattr(http_client, "httpx_request", transport)
    result = FREDSource(api_key="private-test-key").fetch_series("UNRATE", "2026-10-01", "2026-10-06", as_of="2026-10-07")
    assert result.iloc[0] == 4 and result.iloc[2] == 5
    assert result.isna().iloc[1]
    assert observed["params"]["realtime_start"] == observed["params"]["realtime_end"] == "2026-10-07"
    assert observed["params"]["file_type"] == "json"
    assert 0 < observed["timeout"] <= 15


def test_standalone_screen_installs_one_aggregate_budget_for_all_strategies(tmp_path, monkeypatch):
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.orchestration import daily_pipeline
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.runtime_deadline import current_model_deadline, model_budget
    engine = DailyRunner(
        [],
        DEFAULT_GENERATION_CONFIG,
        generation_id="gen_test",
        generation_commit="test-commit",
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=DataSourceRegistry()),
        strategies=[],
    )
    try:
        engine._epoch_id = "fixture"
        seen = []
        def screen(*args):
            seen.append(current_model_deadline())
            return []
        engine.strategies = [SimpleNamespace(name=name, data_sources=[], get_default_params=lambda **kwargs: {}, screen=screen) for name in ("supply_chain", "litigation")]
        engine._active_strategy_names = frozenset({"supply_chain", "litigation"})
        monkeypatch.setattr(daily_pipeline, "_build_regime_model", lambda *_a: {})
        with model_budget(time.monotonic() + 60):
            engine._screen_for_horizon({}, "2026-10-09", "30d")
        assert seen[0] is not None and seen[0] == seen[1]
        assert current_model_deadline() is None
    finally:
        engine.close()


def test_native_fred_trickle_body_is_killed_by_wall_clock_deadline():
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    from tradingagents.strategies.data_sources.fred_source import FREDSource
    from tradingagents.strategies.data_sources.request_policy import provider_budget
    started = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "10000")
            self.end_headers()
            started.set()
            try:
                for _ in range(100):
                    self.wfile.write(b" " * 100)
                    self.wfile.flush()
                    time.sleep(.03)  # Always faster than the socket inactivity timeout.
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    source = FREDSource(api_key="offline")
    source._base_url = f"http://127.0.0.1:{server.server_port}"
    began = time.monotonic()
    try:
        with provider_budget("fred", began + .7, max_attempts=1), pytest.raises(SourceFetchError) as exc:
            source.fetch_series("UNRATE", "2026-10-01", "2026-10-06")
        assert exc.value.reason_code == "timeout"
        assert started.is_set()
        assert time.monotonic() - began < 1.5
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_native_sdk_retries_are_disabled_even_when_parent_client_enables_them():
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient
    from tradingagents.strategies.runtime_deadline import ModelTransportError, model_budget
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            calls.append(1)
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"error":{"message":"private-provider-body","type":"rate_limit_error"}}'
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = GeminiClient(api_key="offline", base_url=f"http://127.0.0.1:{server.server_port}/v1beta")
        with model_budget(time.monotonic()+5), pytest.raises(ModelTransportError) as exc:
            call_analysis_model(client, model="gemini-4-hydrogen", system="s", prompt="p", max_tokens=10, temperature=0, effort="high", max_retries=1)
        assert calls == [1]
        assert exc.value.status_code == 429
        assert "private-provider-body" not in str(exc.value)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_timeout_coverage_propagates_to_full_horizon_and_committee_status():
    from datetime import date
    from tradingagents.strategies.metrics.models import StrategyHealthRecord
    from tradingagents.strategies.orchestration.daily_pipeline import hold_incomplete_model_sample
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
    signals = [{"ticker":"DAL", "metadata":{"analysis_status":"validated"}},
               {"ticker":"UAL", "metadata":{"analysis_status":"failed","analysis_failure_reason":"model_deadline_exhausted"}}]
    health = [StrategyHealthRecord("health_fixture", "epoch_fixture", date(2026,10,9), "policy_fixture", "supply_chain", "signals", 2, {"candidate_count":2})]
    held, degraded = hold_incomplete_model_sample(signals, health)
    assert len(held) == 2 and all(s["journal_only"] for s in held)
    assert degraded[0].status == "data_failure"
    assert degraded[0].evidence["model_coverage"] == {"complete":False,"reason":"model_deadline_exhausted"}
    committee = PortfolioCommittee({})
    assert committee.synthesize_horizon("30d", held) == []
    assert committee.last_decision_status["status"] == "failed"
    assert committee.last_decision_status["reason"] == "model_deadline_exhausted"


def test_committee_failed_later_call_cannot_reuse_previous_response_identity(monkeypatch):
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
    committee = PortfolioCommittee({})
    def first(*args, **kwargs):
        committee.last_call_provenance = {"configured_model":committee._model_name,"returned_model":"previous-model","returned_revision":None,"identity_status":"unpinned","response_id":"previous-response"}
        return []
    signal = {"ticker":"DAL", "direction":"long", "score":2.1,"strategy":"supply_chain"}
    monkeypatch.setattr(committee, "_llm_synthesize", first)
    committee.synthesize_horizon("30d", [signal])
    monkeypatch.setattr(committee, "_llm_synthesize", lambda *a, **kw: None)
    committee.synthesize_horizon("30d", [signal])
    assert committee.last_decision_status["model_provenance"]["returned_model"] is None
    assert committee.last_decision_status["model_provenance"]["response_id"] is None


@pytest.mark.parametrize("filtered_kind", ["unresolved", "post_llm_blocked", "blocked_pre_llm"])
def test_filtered_timeout_horizon_holds_earlier_and_retained_late_samples(tmp_path, monkeypatch, filtered_kind):
    from dataclasses import replace
    from datetime import date, datetime, timezone
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.config import CohortConfig
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry
    from tradingagents.strategies.metrics.models import StrategyHealthRecord
    from tradingagents.strategies.modules.admission import admit_candidates
    from tradingagents.strategies.modules.base import Candidate
    from tradingagents.strategies.orchestration import daily_pipeline
    from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
    from tradingagents.strategies.runtime_deadline import model_budget
    session = date(2026, 10, 9)
    config = replace(DEFAULT_GENERATION_CONFIG, blocked_tickers=("BLOCKED",))
    cohorts = [
        CohortConfig(name="cohort_3m", state_dir=str(tmp_path / "cohort_3m"), horizon="3m", size_profile="5k", use_llm=False),
        CohortConfig(name="cohort_30d", state_dir=str(tmp_path / "cohort_30d"), horizon="30d", size_profile="5k", use_llm=False),
    ]
    engine = DailyRunner(
        cohorts,
        config,
        generation_id="gen_test",
        generation_commit="test-commit",
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(config, registry=DataSourceRegistry()),
        price_source=SimpleNamespace(),
        strategies=[],
    )
    try:
        engine._epoch_id = "epoch"
        candidate = Candidate(ticker="" if filtered_kind == "unresolved" else "BLOCKED", date=str(session), direction="long", score=.5,
                              metadata={"needs_llm_analysis":True,"analysis_type":"litigation","case_name":"Retained case"})
        if filtered_kind == "post_llm_blocked":
            screen_fn = lambda *a: admit_candidates("litigation", [candidate], budget=None)
        else:
            screen_fn = lambda *a: [candidate]
        engine.strategies = [SimpleNamespace(name="litigation",data_sources=[],get_default_params=lambda **kw:{},screen=screen_fn)]
        engine._active_strategy_names = frozenset({"litigation"})
        monkeypatch.setattr(daily_pipeline, "_build_regime_model", lambda *_a: {})
        with model_budget(time.monotonic()-1):
            failed = engine._screen_for_horizon({}, str(session), "30d")
        assert failed[0] == []
        if filtered_kind == "blocked_pre_llm":
            # Blocked tickers are excluded in admit_candidates BEFORE LLM enrichment (zero budget spent).
            ev = failed[2][0].evidence
            assert ev["discovered_count"] == 1
            assert ev["admitted_count"] == 0
            assert ev["excluded_count"] == 1
            assert ev["admission_manifest"]["excluded"][0]["reason"] == "blocked_ticker"
            assert "model_coverage" not in ev
            return
        assert failed[2][0].evidence["model_coverage"]["complete"] is False
        earlier = {
            "ticker": "DAL", "strategy": "fixture_strategy", "direction": "long",
            "journal_only": False,
            "metadata": {"event_key": "earlier", "analysis_status": "validated", "observed_at": f"{session}T20:00:00+00:00"},
        }
        retained = {
            "ticker": "UAL", "strategy": "fixture_strategy", "direction": "long",
            "journal_only": False,
            "metadata": {"event_key": "retained", "analysis_status": "validated", "retained_from_signal_id": "previous", "observed_at": f"{session}T20:00:00+00:00"},
        }
        early_health = [StrategyHealthRecord("h3m","epoch",session,"p3m","fixture_strategy","signals",1,{})]
        engine._active_strategy_names = frozenset({"fixture_strategy"})
        monkeypatch.setattr(engine.data_acquisition, "fetch_all_data", lambda *a, **kw: {})
        monkeypatch.setattr(
            engine,
            "_screen_for_horizon",
            lambda data, dt, horizon, **_kw: ([earlier], {}, [replace(early_health[0], policy_id=engine._policy_id_for_horizon("3m"))])
            if horizon == "3m"
            else ([], {}, [StrategyHealthRecord(f"h{horizon}", "epoch", session, engine._policy_id_for_horizon(horizon), "fixture_strategy", "data_failure", 0, failed[2][0].evidence)]),
        )
        monkeypatch.setattr(
            engine,
            "_include_retained_late_signals",
            lambda _s, _e, h, sigs, hlth: (list(sigs) + ([retained] if h == "3m" else []), hlth),
        )
        phase2 = engine._run_phase2_screening(str(session), session, "epoch", datetime.now(timezone.utc), {})
        assert phase2["unclassified_silence"] is False
        assert phase2["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
        assert all(not signals for signals, _, _ in phase2["horizon_signals"].values())
        all_signals = [s for signals in phase2["horizon_non_actionable"].values() for s in signals]
        assert {s["ticker"] for s in all_signals} == {"DAL", "UAL"}
        assert all(s["journal_only"] for s in all_signals)
        assert all(s["metadata"]["analysis_failure_reason"] == "model_deadline_exhausted" for s in all_signals)
        assert all(row.status == "data_failure" for _, _, health in phase2["horizon_signals"].values() for row in health)
    finally:
        engine.close()
