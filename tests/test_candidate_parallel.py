"""Parallel execution preserves candidate identity, context, and deadline evidence."""
from contextvars import ContextVar
from threading import Barrier, Event, Lock
from types import SimpleNamespace
import time

import pytest

from tradingagents.strategies import candidate_parallel, runtime_deadline
from tradingagents.strategies.candidate_parallel import analyze_candidates
from tradingagents.strategies.data_sources.llm_utils import GeminiClient
from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
from tradingagents.strategies.runtime_deadline import current_model_deadline, model_budget


class LocalAnalyzer:
    pass


def run(candidates, callback, **kw):
    return analyze_candidates(candidates, analyzer=kw.pop("analyzer", LocalAnalyzer()), analyze_one=callback, **kw)


def test_parallel_ordering_context_worker_bounds_serial_and_validation(monkeypatch):
    # Reverse completion preserves input identity & order.
    ev = Event()
    cands = [{"index": i} for i in range(3)]
    def _rev(c, a):
        if c["index"] == 0: assert ev.wait(5)
        else: ev.set()
        c["response_id"] = str(c["index"])
    out = run(cands, _rev, max_workers=2)
    assert [r.candidate for r in out] == cands and all(r.candidate is cands[i] for i, r in enumerate(out))
    assert [r.candidate["response_id"] for r in out] == ["0", "1", "2"] and [r.failure for r in out] == ["", "", ""]

    # ContextVar & deadline inherited without parent mutation.
    marker = ContextVar("parallel_test_marker", default="outside"); marker.set("original")
    parent, dl = LocalAnalyzer(), time.monotonic() + 300
    def _ctx(c, a):
        assert marker.get() == "original" and current_model_deadline() == dl and a is parent
        marker.set(c["id"]); c["provenance"] = {"response_id": c["id"]}
    with model_budget(dl):
        oc = run([{"id": "a"}, {"id": "b"}], _ctx, analyzer=parent, max_workers=2)
    assert [r.candidate["provenance"] for r in oc] == [{"response_id": "a"}, {"response_id": "b"}]
    assert marker.get() == "original" and current_model_deadline() is None

    # Peak worker bound = 3 & all 19 processed; pool max_workers observed; serial default; invalid workers rejected.
    guard, bar = Lock(), Barrier(3)
    counts = {"active": 0, "peak": 0, "calls": 0}
    def _bounded(c, a):
        with guard: counts["active"] += 1; counts["calls"] += 1; counts["peak"] = max(counts["peak"], counts["active"])
        if c < 3: bar.wait(5)
        with guard: counts["active"] -= 1
    assert [r.candidate for r in run(list(range(19)), _bounded, max_workers=3)] == list(range(19)) and counts == {"active": 0, "peak": 3, "calls": 19}

    orig_exec = candidate_parallel.ThreadPoolExecutor
    obs = {"submitted": 0, "max_workers": None}
    class _ObsExec(orig_exec):
        def __init__(self, max_workers=None, **kw): obs["max_workers"] = max_workers; super().__init__(max_workers=max_workers, **kw)
        def submit(self, *a, **kw):
            with guard: obs["submitted"] += 1
            return super().submit(*a, **kw)
    monkeypatch.setattr(candidate_parallel, "ThreadPoolExecutor", _ObsExec)
    assert [r.failure for r in run(list(range(17)), lambda c, a: None, max_workers=3)] == [""] * 17
    assert obs == {"submitted": 17, "max_workers": 3}

    seen_s = []
    assert [r.candidate for r in run([3, 1, 2], lambda c, a: (seen_s.append(c), None)[1], analyzer=parent)] == [3, 1, 2] and seen_s == [3, 1, 2]

    for bad in (0, -1, 65, 1.5, True, "2", None):
        with pytest.raises(ValueError, match="invalid_candidate_workers"):
            run([1], lambda c, a: pytest.fail(), max_workers=bad)


def test_parallel_exceptions_deadlines_and_native_analyzer_provenance(monkeypatch):
    # Exception isolated and redacted; swallowed failures reported explicitly.
    out = run(["first", "bad", "last"], lambda c, a: (_ for _ in ()).throw(RuntimeError("private provider payload")) if c == "bad" else None, max_workers=2)
    assert [(r.candidate, r.failure) for r in out] == [("first", ""), ("bad", "analysis_unavailable"), ("last", "")] and "private" not in repr(out)
    for fail in ("model_deadline_exhausted", "analysis_unavailable", "model_unavailable"):
        assert [r.failure for r in run(["a", "b"], lambda c, a, _f=fail: _f, max_workers=2)] == [fail, fail]

    # Expired budget skips all callbacks.
    with model_budget(time.monotonic() - 1):
        exp = run(list(range(7)), lambda c, a: pytest.fail(), max_workers=3)
    assert [(r.candidate, r.failure) for r in exp] == [(i, "model_deadline_exhausted") for i in range(7)]

    # Mid-batch expiry invalidates running, completed, and queued inputs.
    clock = [0.0]
    with monkeypatch.context() as mp:
        mp.setattr(runtime_deadline, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        seen1 = []
        with model_budget(10):
            o1 = run(list(range(6)), lambda c, a: (seen1.append(c), clock.__setitem__(0, 11.0)), max_workers=1)
        assert seen1 == [0] and [r.failure for r in o1] == ["model_deadline_exhausted"] * 6

        clock[0] = 0.0
        seen2, bar2, adv = [], Barrier(2), Event()
        def _par_exp(c, a):
            seen2.append(c); bar2.wait(5)
            if c == 0: clock[0] = 11.0; adv.set()
            else: assert adv.wait(5)
        with model_budget(10):
            o2 = run(list(range(13)), _par_exp, max_workers=2)
        assert sorted(seen2) == [0, 1] and [r.failure for r in o2] == ["model_deadline_exhausted"] * 13

        clock[0] = 0.0
        with model_budget(10):
            o3 = run([1, 2], lambda c, a: clock.__setitem__(0, 11.0), max_workers=2)
        assert [r.failure for r in o3] == ["model_deadline_exhausted", "model_deadline_exhausted"]

    # Parallel native GeminiClient preserves per-call provenance without shared mutable attributes.
    parent = LLMAnalyzer({"autoresearch": {"autoresearch_model": "gemini-4-hydrogen", "thesis_model": "gemini-4-neon"}})
    assert not any(hasattr(parent, a) for a in ("last_call_provenance", "last_call_failure", "fork_for_parallel"))
    client = GeminiClient(api_key="offline-private", base_url="https://offline.invalid/custom/v1beta")
    parent._client = client
    bar_llm = Barrier(2)
    def _direct(c, *, model, system, prompt, max_tokens, temperature, effort, provenance=None, timeout=120.0, http_client=None):
        assert c is client and 0 < timeout <= 120
        bar_llm.wait(5)
        if provenance is not None: provenance["response_id"] = prompt
        return prompt
    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", _direct)
    try:
        with model_budget(time.monotonic() + 300):
            o_llm = run([{"id": "one"}, {"id": "two"}], lambda c, a: (res := a._call_llm("sys", c["id"]), c.update(text=res.raw_text, provenance=dict(res.provenance))), analyzer=parent, max_workers=2)
        assert [r.candidate["text"] for r in o_llm] == ["one", "two"] and [r.candidate["provenance"]["response_id"] for r in o_llm] == ["one", "two"]
    finally:
        client.close()
