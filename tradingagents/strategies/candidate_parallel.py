"""Bounded parallel candidate dispatch sharing the caller's model deadline & memo."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .runtime_deadline import ModelDeadlineExceeded, model_timeout


@dataclass(frozen=True)
class CandidateAnalysisOutcome:
    candidate: Any
    failure: str = ""


def _analyze_one(candidate: Any, analyzer: Any, callback: Callable) -> CandidateAnalysisOutcome:
    try:
        model_timeout()
        analyzer.last_call_provenance = {}
        analyzer.last_call_failure = ""
        callback(candidate, analyzer)
        model_timeout()
        if analyzer.last_call_failure == "model_deadline_exhausted":
            raise ModelDeadlineExceeded("model_deadline_exhausted")
        if analyzer.last_call_failure in {"model_unavailable", "analysis_unavailable"}:
            return CandidateAnalysisOutcome(candidate, "analysis_unavailable")
        return CandidateAnalysisOutcome(candidate)
    except ModelDeadlineExceeded:
        return CandidateAnalysisOutcome(candidate, "model_deadline_exhausted")
    except Exception:
        return CandidateAnalysisOutcome(candidate, "analysis_unavailable")


def _check_sample_deadline(outcomes: list[CandidateAnalysisOutcome]) -> list[CandidateAnalysisOutcome]:
    try:
        model_timeout()
    except ModelDeadlineExceeded:
        return [CandidateAnalysisOutcome(row.candidate, "model_deadline_exhausted") for row in outcomes]
    return outcomes


def analyze_candidates(
    candidates: Iterable, *, analyzer: Any, analyze_one: Callable, max_workers: int = 1
) -> list[CandidateAnalysisOutcome]:
    """Run a mutating per-candidate callback in up to max_workers threads under the active deadline."""
    if type(max_workers) is not int or not 1 <= max_workers <= 64:
        raise ValueError("invalid_candidate_workers")
    inputs = list(candidates)
    if not inputs:
        return []
    if max_workers == 1:
        return _check_sample_deadline([_analyze_one(c, analyzer, analyze_one) for c in inputs])
    try:
        model_timeout()
    except ModelDeadlineExceeded:
        return [CandidateAnalysisOutcome(c, "model_deadline_exhausted") for c in inputs]

    workers = [analyzer.fork_for_parallel() for _ in range(min(max_workers, len(inputs)))]
    outcomes: list[CandidateAnalysisOutcome | None] = [None] * len(inputs)
    next_index = 0
    with ThreadPoolExecutor(max_workers=len(workers), thread_name_prefix="candidate-analysis") as executor:
        pending: dict = {}
        available = workers[:]
        while next_index < len(inputs) or pending:
            while available and next_index < len(inputs):
                try:
                    model_timeout()
                except ModelDeadlineExceeded:
                    for idx in range(next_index, len(inputs)):
                        outcomes[idx] = CandidateAnalysisOutcome(inputs[idx], "model_deadline_exhausted")
                    next_index = len(inputs)
                    break
                worker = available.pop()
                future = executor.submit(copy_context().run, _analyze_one, inputs[next_index], worker, analyze_one)
                pending[future] = (next_index, worker)
                next_index += 1
            if not pending:
                continue
            try:
                timeout = model_timeout()
            except ModelDeadlineExceeded:
                for idx in range(next_index, len(inputs)):
                    outcomes[idx] = CandidateAnalysisOutcome(inputs[idx], "model_deadline_exhausted")
                next_index = len(inputs)
                timeout = None
            completed, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in completed:
                idx, worker = pending.pop(future)
                outcomes[idx] = future.result()
                available.append(worker)
    assert all(outcome is not None for outcome in outcomes)
    return _check_sample_deadline(outcomes)  # type: ignore[arg-type]
