"""Unit & transport tests for Gemini 4 native :generateContent, memo, and credential guards."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from tradingagents.strategies.config import GenerationConfig, missing_gemini_credentials
from tradingagents.strategies.data_sources import llm_utils
from tradingagents.strategies.data_sources.llm_utils import (
    GEMINI_DEFAULT_BASE_URL,
    GEMINI_DEFAULT_MAX_OUTPUT_TOKENS,
    GeminiClient,
    GeminiTransportError,
    ResponseMemo,
    _call_gemini_direct,
    call_analysis_model,
    current_response_memo,
    is_gemini_model,
    model_provider,
    response_memo_scope,
)
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult, LLMAnalyzer
from tradingagents.strategies.runtime_deadline import (
    ModelDeadlineExceeded,
    ModelTransportError,
    extract_error_metadata,
    model_budget,
    validate_error_metadata,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

GEMINI4_PROFILE = Path(__file__).resolve().parents[1] / "config" / "profiles" / "gemini4-clean.json"


def _resp(status: int, body: bytes | dict, headers: dict[str, str] | None = None) -> httpx.Response:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
    return httpx.Response(status, headers={"content-type": "application/json", **(headers or {})}, content=raw)


def _fake_http(status: int, body: bytes | dict, headers: dict[str, str] | None = None, captured: dict | None = None):
    class _H:
        def post(self, url, *, headers: dict, json: dict):
            if captured is not None:
                captured.update(url=url, headers=headers, body=json)
            return _resp(status, body, headers=resp_headers)

    resp_headers = headers
    return _H()


def _local_server(do_post):
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            do_post(self)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th


def test_provider_routing_env_redaction_and_thinking_level_guards(monkeypatch) -> None:
    assert is_gemini_model("gemini-4-neon") and is_gemini_model("gemini-4-hydrogen")
    assert not is_gemini_model("gpt-6.2-sol") and not is_gemini_model("gemini_4_neon")
    assert model_provider("gemini-4-neon") == "gemini"
    for bad in ("gpt-6.2-sol", "claude-sonnet-4-6", "gemini_4_neon", "", None):
        with pytest.raises(ValueError, match="Unsupported model provider"):
            model_provider(bad)  # type: ignore[arg-type]

    secret = "AIzaSySecretKey1234567890"
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ValueError, match="Missing GEMINI_API_KEY"):
        GeminiClient.from_env()
    monkeypatch.setenv("GOOGLE_API_KEY", f"  {secret}  ")
    monkeypatch.setenv("GEMINI_BASE_URL", " https://custom.gemini.invalid/v1beta/// ")
    cli_env = GeminiClient.from_env()
    assert cli_env.api_key == secret and cli_env.base_url == "https://custom.gemini.invalid/v1beta"
    assert secret not in repr(cli_env) and "custom.gemini.invalid" not in repr(cli_env)
    cli_env.close()
    monkeypatch.setenv("GEMINI_API_KEY", "primary-key-9999")
    monkeypatch.delenv("GEMINI_BASE_URL", raising=False)
    assert GeminiClient.from_env().api_key == "primary-key-9999" and GeminiClient.from_env().base_url == GEMINI_DEFAULT_BASE_URL

    for m, eff, exp in (("gemini-4-neon", "low", "low"), ("gemini-4-neon", "max", "xhigh"),
                        ("gemini-4-hydrogen", "xhigh", "xhigh"), ("gemini-4-pro", "high", "high")):
        assert llm_utils._gemini_thinking_level(m, eff) == exp

    called: list = []
    monkeypatch.setattr(llm_utils, "_call_gemini_direct", lambda *a, **kw: called.append(a))
    g = GeminiClient(api_key="AIzaSyOfflineTestKey12345")
    for m, bad_eff in (("gemini-4-neon", "none"), ("gemini-4-neon", ""), ("gemini-4-neon", None), ("gemini-4-pro", "xhigh"), ("gemini-4-flash", "xhigh")):
        with pytest.raises(ValueError, match="Gemini"):
            call_analysis_model(g, model=m, system="s", prompt="p", max_tokens=100, temperature=0.0, effort=bad_eff)
    for cl, m in ((g, "gpt-6.2-sol"), (SimpleNamespace(api_key="x"), "gemini-4-neon")):
        with pytest.raises(ValueError):
            call_analysis_model(cl, model=m, system="s", prompt="p", max_tokens=100, temperature=0.0, effort="high")
    assert called == []


def test_wire_contract_thought_filtering_and_pinned_identity() -> None:
    cap: dict = {}
    client = GeminiClient(api_key="AIzaSyWireSecret123456789")
    prov: dict = {}
    text = _call_gemini_direct(
        client, model="gemini-4-neon", system="Be concise", prompt="Analyze AAPL",
        max_tokens=1024, temperature=0.7, effort="max", provenance=prov,
        http_client=_fake_http(200, {
            "responseId": "r1", "modelVersion": "gemini-4-neon",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "hidden"}, {"text": '  {"direction": "long"}  '}]}}],
        }, captured=cap),
    )
    assert text == '{"direction": "long"}'
    assert cap["url"] == f"{GEMINI_DEFAULT_BASE_URL}/models/gemini-4-neon:generateContent" and "?" not in cap["url"]
    assert cap["headers"]["x-goog-api-key"] == "AIzaSyWireSecret123456789"
    assert cap["body"]["generationConfig"] == {"maxOutputTokens": GEMINI_DEFAULT_MAX_OUTPUT_TOKENS, "thinkingConfig": {"thinkingLevel": "xhigh"}}
    assert prov["identity_status"] == "unpinned" and prov["returned_revision"] is None

    prov_pin: dict = {}
    _call_gemini_direct(
        client, model="gemini-4-neon", system="", prompt="p", max_tokens=70000, temperature=0.0, effort="high",
        provenance=prov_pin, http_client=_fake_http(200, {"responseId": "r2", "modelVersion": "gemini-4-neon-001", "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}]}),
    )
    assert prov_pin["identity_status"] == "pinned" and prov_pin["returned_revision"] == "gemini-4-neon-001" and prov_pin["effective_output_limit"] == 70000


@pytest.mark.parametrize("payload,expected_code", [
    ({"promptFeedback": {"blockReason": "SAFETY"}}, "response_refused"),
    ({"candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": "p"}]}}]}, "response_refused"),
    ({"candidates": [{"finishReason": "PROHIBITED_CONTENT", "content": {"parts": [{"text": "p"}]}}]}, "response_refused"),
    ({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "p"}]}}]}, "stream_incomplete"),
    ({"candidates": [{"finishReason": "OTHER", "content": {"parts": [{"text": "p"}]}}]}, "provider_error"),
    ({"candidates": [{"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "only"}]}}]}, "response_empty"),
    ({"candidates": [{"finishReason": "STOP", "content": {"parts": []}}]}, "response_empty"),
])
def test_gemini_refusal_finish_reason_and_empty_visible_text(payload, expected_code) -> None:
    client = GeminiClient(api_key="AIzaSyOfflineTestKey12345")
    with pytest.raises(GeminiTransportError) as caught:
        _call_gemini_direct(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=100, temperature=0.0, effort="high", http_client=_fake_http(200, payload))
    assert caught.value.code == expected_code
    assert validate_error_metadata(extract_error_metadata(caught.value)) == {"error_code": expected_code}


@pytest.mark.parametrize("status,raw,hdrs,expected", [
    (400, b'{"error":{}}', {}, "invalid_request"),
    (401, b'{"error":{}}', {}, "auth_denied"),
    (403, b'{"error":{}}', {}, "auth_denied"),
    (404, b'{"error":{}}', {}, "model_unavailable"),
    (429, b'{"error":{}}', {"Retry-After": "4.5"}, "rate_limit_exceeded"),
    (500, b"<html>500</html>", {}, "provider_error"),
    (503, b"<html>Unavailable</html>", {"Retry-After": "2"}, "provider_error"),
    (302, b"", {"Location": "https://evil.invalid"}, "provider_error"),
    (200, b"<html>not json</html>", {}, "stream_invalid"),
])
def test_gemini_http_errors_and_sanitization(status, raw, hdrs, expected) -> None:
    secret = "AIzaSySensitiveKey987654321"
    with pytest.raises(GeminiTransportError) as caught:
        _call_gemini_direct(GeminiClient(api_key=secret), model="gemini-4-neon", system="s", prompt="p", max_tokens=100, temperature=0.0, effort="high", http_client=_fake_http(status, raw, hdrs))
    meta = extract_error_metadata(caught.value)
    assert caught.value.code == expected and validate_error_metadata(meta) == meta
    if "Retry-After" in hdrs:
        assert meta["retry_after_seconds"] == float(hdrs["Retry-After"])
    err = ModelTransportError("provider_error", status, error_metadata=meta)
    assert secret not in str(err) and "Unavailable" not in str(err)


def test_local_http_roundtrip_429_and_deadline_kill() -> None:
    secret = "AIzaSyWorkerRoundtripSecret12345"
    mode = {"kind": "ok"}
    started, release = threading.Event(), threading.Event()

    def _post(h: BaseHTTPRequestHandler):
        if mode["kind"] == "stall":
            started.set()
            release.wait(timeout=10)
            return
        h.rfile.read(int(h.headers["Content-Length"]))
        if mode["kind"] == "429":
            body = b'{"error":{"message":"private quota detail"}}'
            h.send_response(429)
            h.send_header("Retry-After", "7")
        else:
            body = json.dumps({"responseId": "rw", "modelVersion": "gemini-4-neon-002", "candidates": [{"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "t"}, {"text": '{"direction":"long"}'}]}}]}).encode()
            h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv, th = _local_server(_post)
    try:
        client = GeminiClient(api_key=secret, base_url=f"http://127.0.0.1:{srv.server_port}/v1beta")
        prov: dict = {}
        with model_budget(time.monotonic() + 10):
            assert call_analysis_model(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=512, temperature=0.0, effort="high", provenance=prov) == '{"direction":"long"}'
        assert prov["identity_status"] == "pinned" and secret not in json.dumps(prov)

        mode["kind"] = "429"
        with model_budget(time.monotonic() + 10), pytest.raises(ModelTransportError) as e429:
            call_analysis_model(client, model="gemini-4-hydrogen", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high", max_retries=1)
        assert e429.value.error_metadata == {"error_code": "rate_limit_exceeded", "retry_after_seconds": 7.0}
        assert secret not in str(e429.value) and "private quota detail" not in str(e429.value)

        mode["kind"] = "stall"
        t0 = time.monotonic()
        with model_budget(t0 + 1.5), pytest.raises(ModelDeadlineExceeded):
            call_analysis_model(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=100, temperature=0.0, effort="high")
        assert started.is_set() and time.monotonic() - t0 < 3.0
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2)


def test_response_memo_analyzer_routing_committee_503_and_cred_matrix(monkeypatch) -> None:
    assert current_response_memo() is None
    with response_memo_scope() as memo:
        assert isinstance(memo, ResponseMemo)
        k = ("gemini-4-neon", "high", "sys", "prompt")
        memo.put(k, '{"direction":"long"}', {"billing_mode": "api"})
        hit = memo.get(k)
        assert hit == ('{"direction":"long"}', {"billing_mode": "api"})
        hit[1]["billing_mode"] = "tampered"
        assert memo.get(k)[1]["billing_mode"] == "api"
    assert current_response_memo() is None

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyAnalyzerKey12345678")
    parent = LLMAnalyzer({"autoresearch": {"bounded_model": "gemini-4-hydrogen", "thesis_model": "gemini-4-neon"}})
    assert isinstance(parent._get_client(), GeminiClient) and not hasattr(parent, "fork_for_parallel")
    seen: list = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", lambda c, **kw: (seen.append((type(c).__name__, kw["model"])), "{}")[1])
        assert isinstance(parent._call_llm("s", "u", role="bounded"), AnalysisResult)
        assert isinstance(parent._call_llm("s", "u", role="thesis"), AnalysisResult)
    assert seen == [("GeminiClient", "gemini-4-hydrogen"), ("GeminiClient", "gemini-4-neon")]

    committee = PortfolioCommittee({"autoresearch": {"paper_trade": {"portfolio_committee_model": "gemini-4-neon"}}})
    attempts: list[str] = []

    def flaky(_c, **kw):
        attempts.append(kw["model"])
        if len(attempts) == 1:
            raise GeminiTransportError("provider_error", status_code=503)
        return "[]"

    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", flaky)
    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils.model_backoff", lambda _d: None)
    assert committee._call_llm(system="s", prompt="p") == "[]" and attempts == ["gemini-4-neon", "gemini-4-neon"]


def test_r3_m2_gemini_mid_stream_read_error_retries_and_recovers(monkeypatch) -> None:
    """R3-M2: mid-stream httpx.ReadError inside read_bounded_response re-raises httpx.ReadError so call_analysis_model retries."""
    class _BrokenOnceStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"candidates":'
            raise httpx.ReadError("connection reset mid-stream")

    ok_body = json.dumps({
        "responseId": "r3-m2",
        "modelVersion": "gemini-4-neon-002",
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"direction":"long"}'}]}}],
    }).encode("utf-8")
    calls = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=_BrokenOnceStream(), request=req)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=ok_body, request=req)

    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils.model_backoff", lambda _d: None)
    with httpx.Client(transport=httpx.MockTransport(_handler), follow_redirects=False) as http_cli:
        monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils.get_http_client", lambda: http_cli)
        client = GeminiClient(api_key="AIzaSyRetryTestKey12345")
        with model_budget(time.monotonic() + 10):
            text = call_analysis_model(client, model="gemini-4-neon", system="s", prompt="p", max_tokens=256, temperature=0.0, effort="high", max_retries=2)
    assert text == '{"direction":"long"}' and calls == 2

    profile = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    assert missing_gemini_credentials(profile, {}) is True
    assert missing_gemini_credentials(profile, {"GEMINI_API_KEY": "   "}) is True
    assert missing_gemini_credentials(profile, {"GOOGLE_API_KEY": "AIzaSyValidKey"}) is False
    assert missing_gemini_credentials(GenerationConfig(), {}) is True
    assert missing_gemini_credentials(None, {}) is False
