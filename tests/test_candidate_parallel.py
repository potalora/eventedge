"""Parallel execution preserves candidate identity, context, and deadline evidence."""
from contextvars import ContextVar
from threading import Barrier, Event, Lock
from types import SimpleNamespace
import time

import pytest

from tradingagents.strategies.runtime_deadline import (
    current_model_deadline,
    model_budget,
)


class LocalAnalyzer:
    pass


def run(candidates, callback, **kwargs):
    from tradingagents.strategies.candidate_parallel import analyze_candidates
    return analyze_candidates(candidates, analyzer=kwargs.pop("analyzer", LocalAnalyzer()),
                              analyze_one=callback, **kwargs)


def test_parallel_results_keep_input_identity_despite_reverse_completion():
    first_can_finish = Event()
    candidates = [{"index": i} for i in range(3)]
    def analyze(candidate, analyzer):
        if candidate["index"] == 0:
            assert first_can_finish.wait(5)
        else:
            first_can_finish.set()
        candidate["response_id"] = str(candidate["index"])
    outcomes = run(candidates, analyze, max_workers=2)
    assert [row.candidate for row in outcomes] == candidates
    assert all(row.candidate is candidates[i] for i, row in enumerate(outcomes))
    assert [row.candidate["response_id"] for row in outcomes] == ["0", "1", "2"]
    assert [row.failure for row in outcomes] == ["", "", ""]


def test_context_and_original_deadline_are_inherited_without_parent_mutation():
    marker = ContextVar("parallel_test_marker", default="outside")
    marker.set("original")
    parent = LocalAnalyzer()
    deadline = time.monotonic() + 300
    def analyze(candidate, analyzer):
        assert marker.get() == "original"
        assert current_model_deadline() == deadline
        assert analyzer is parent
        marker.set(candidate["id"])
        candidate["provenance"] = {"response_id": candidate["id"]}
    with model_budget(deadline):
        outcomes = run([{"id": "a"}, {"id": "b"}], analyze, analyzer=parent, max_workers=2)
    assert [row.candidate["provenance"] for row in outcomes] == [{"response_id": "a"}, {"response_id": "b"}]
    assert marker.get() == "original"
    assert current_model_deadline() is None


def test_explicit_worker_bound_and_all_inputs_are_processed():
    guard, barrier = Lock(), Barrier(3)
    counts = {"active": 0, "peak": 0, "calls": 0}
    def analyze(candidate, analyzer):
        with guard:
            counts["active"] += 1
            counts["calls"] += 1
            counts["peak"] = max(counts["peak"], counts["active"])
        if candidate < 3:
            barrier.wait(5)
        with guard:
            counts["active"] -= 1
    outcomes = run(list(range(19)), analyze, max_workers=3)
    assert counts == {"active": 0, "peak": 3, "calls": 19}
    assert [row.candidate for row in outcomes] == list(range(19))


def test_legacy_default_is_serial_and_uses_original_analyzer():
    parent, seen = LocalAnalyzer(), []
    def analyze(candidate, analyzer):
        assert analyzer is parent
        seen.append(candidate)
    assert [row.candidate for row in run([3, 1, 2], analyze, analyzer=parent)] == [3, 1, 2]
    assert seen == [3, 1, 2]


@pytest.mark.parametrize("workers", [0, -1, 65, 1.5, True, "2", None])
def test_invalid_worker_count_fails_before_processing(workers):
    seen = []
    with pytest.raises(ValueError, match="invalid_candidate_workers"):
        run([1], lambda candidate, analyzer: seen.append(candidate), max_workers=workers)
    assert seen == []


def test_callback_exception_retains_failed_input_and_later_inputs():
    def analyze(candidate, analyzer):
        if candidate == "bad":
            raise RuntimeError("private provider payload")
    outcomes = run(["first", "bad", "last"], analyze, max_workers=2)
    assert [(row.candidate, row.failure) for row in outcomes] == [
        ("first", ""), ("bad", "analysis_unavailable"), ("last", "")]
    assert "private" not in repr(outcomes)


def test_expired_budget_retains_every_candidate_without_calling_callback():
    seen = []
    with model_budget(time.monotonic() - 1):
        outcomes = run(list(range(7)), lambda candidate, analyzer: seen.append(candidate), max_workers=3)
    assert seen == []
    assert [(row.candidate, row.failure) for row in outcomes] == [
        (i, "model_deadline_exhausted") for i in range(7)]


def test_late_callback_result_and_queued_work_fail_without_prefix(monkeypatch):
    from tradingagents.strategies import runtime_deadline
    clock, seen = [0.0], []
    monkeypatch.setattr(runtime_deadline, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    def analyze(candidate, analyzer):
        seen.append(candidate)
        clock[0] = 11.0
    with model_budget(10):
        outcomes = run(list(range(6)), analyze, max_workers=1)
    assert seen == [0]
    assert [row.failure for row in outcomes] == ["model_deadline_exhausted"] * 6


def test_swallowed_individual_transport_timeout_is_an_explicit_failure():
    def analyze(candidate, analyzer):
        return "model_deadline_exhausted"
    outcomes = run(["a", "b", "c"], analyze, max_workers=2)
    assert [row.failure for row in outcomes] == ["model_deadline_exhausted"] * 3


def test_parallel_native_transport_keeps_exact_client_settings_and_provenance(monkeypatch):
    from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
    from tradingagents.strategies.data_sources.llm_utils import GeminiClient

    parent = LLMAnalyzer({"autoresearch": {"autoresearch_model": "gemini-4-hydrogen", "thesis_model": "gemini-4-neon"}})
    assert not hasattr(parent, "last_call_provenance")
    assert not hasattr(parent, "last_call_failure")
    assert not hasattr(parent, "fork_for_parallel")
    client = GeminiClient(api_key="offline-private", base_url="https://offline.invalid/custom/v1beta")
    parent._client = client
    barrier = Barrier(2)

    def direct(c, *, model, system, prompt, max_tokens, temperature, effort, provenance=None, timeout=120.0, http_client=None):
        assert c is client
        assert 0 < timeout <= 120
        barrier.wait(5)
        if provenance is not None:
            provenance["response_id"] = prompt
        return prompt

    monkeypatch.setattr("tradingagents.strategies.data_sources.llm_utils._call_gemini_direct", direct)

    def analyze(candidate, analyzer):
        result = analyzer._call_llm("same system", candidate["id"])
        candidate["text"] = result.raw_text
        candidate["provenance"] = dict(result.provenance)

    try:
        with model_budget(time.monotonic() + 300):
            outcomes = run([{"id": "one"}, {"id": "two"}], analyze, analyzer=parent, max_workers=2)
        assert [row.candidate["text"] for row in outcomes] == ["one", "two"]
        assert [row.candidate["provenance"]["response_id"] for row in outcomes] == ["one", "two"]
    finally:
        client.close()


@pytest.mark.parametrize("failure", ["analysis_unavailable", "model_unavailable"])
def test_swallowed_model_failure_is_not_reported_as_success(failure):
    def analyze(candidate, analyzer):
        return failure
    outcomes = run([1, 2], analyze, max_workers=2)
    assert [row.failure for row in outcomes] == [failure, failure]


def test_parallel_deadline_accounts_for_running_and_never_dispatched_inputs(monkeypatch):
    from tradingagents.strategies import runtime_deadline
    clock, seen = [0.0], []
    barrier, advanced = Barrier(2), Event()
    monkeypatch.setattr(runtime_deadline, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    def analyze(candidate, analyzer):
        seen.append(candidate)
        barrier.wait(5)
        if candidate == 0:
            clock[0] = 11.0
            advanced.set()
        else:
            assert advanced.wait(5)
    with model_budget(10):
        outcomes = run(list(range(13)), analyze, max_workers=2)
    assert sorted(seen) == [0, 1]
    assert [row.candidate for row in outcomes] == list(range(13))
    assert [row.failure for row in outcomes] == ["model_deadline_exhausted"] * 13


def test_collection_after_deadline_cannot_return_previously_completed_success(monkeypatch):
    from tradingagents.strategies import runtime_deadline
    clock = [0.0]
    monkeypatch.setattr(runtime_deadline, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    def analyze(candidate, analyzer):
        clock[0] = 11.0
    with model_budget(10):
        outcomes = run([1, 2], analyze, max_workers=2)
    assert [row.failure for row in outcomes] == ["model_deadline_exhausted", "model_deadline_exhausted"]


def test_bounded_pool_processes_all_inputs_within_worker_cap(monkeypatch):
    from tradingagents.strategies import candidate_parallel
    original_executor = candidate_parallel.ThreadPoolExecutor
    counts = {"submitted": 0, "max_workers": None}
    lock = Lock()
    class ObservedExecutor(original_executor):
        def __init__(self, max_workers=None, **kwargs):
            counts["max_workers"] = max_workers
            super().__init__(max_workers=max_workers, **kwargs)
        def submit(self, *args, **kwargs):
            with lock:
                counts["submitted"] += 1
            return super().submit(*args, **kwargs)
    monkeypatch.setattr(candidate_parallel, "ThreadPoolExecutor", ObservedExecutor)
    outcomes = run(list(range(17)), lambda candidate, analyzer: None, max_workers=3)
    assert counts["max_workers"] == 3
    assert counts["submitted"] == 17
    assert [row.failure for row in outcomes] == [""] * 17
