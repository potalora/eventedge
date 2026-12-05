"""Bounded parallel candidate dispatch via stdlib ``ThreadPoolExecutor``."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .runtime_deadline import ModelDeadlineExceeded, model_timeout


@dataclass(frozen=True)
class CandidateAnalysisOutcome:
    candidate: Any
    failure: str = ""


def _analyze_one(
    candidate: Any, analyzer: Any, callback: Callable[[Any, Any], str | None]
) -> CandidateAnalysisOutcome:
    try:
        model_timeout()
        failure = callback(candidate, analyzer)
        model_timeout()
        if failure == "model_deadline_exhausted":
            return CandidateAnalysisOutcome(candidate, "model_deadline_exhausted")
        if failure:
            return CandidateAnalysisOutcome(candidate, str(failure))
        return CandidateAnalysisOutcome(candidate)
    except ModelDeadlineExceeded:
        return CandidateAnalysisOutcome(candidate, "model_deadline_exhausted")
    except Exception:
        return CandidateAnalysisOutcome(candidate, "analysis_unavailable")


def _check_sample_deadline(
    outcomes: list[CandidateAnalysisOutcome],
) -> list[CandidateAnalysisOutcome]:
    try:
        model_timeout()
    except ModelDeadlineExceeded:
        return [
            CandidateAnalysisOutcome(row.candidate, "model_deadline_exhausted")
            for row in outcomes
        ]
    return outcomes


def analyze_candidates(
    candidates: Iterable[Any],
    *,
    analyzer: Any,
    analyze_one: Callable[[Any, Any], str | None],
    max_workers: int = 1,
) -> list[CandidateAnalysisOutcome]:
    """Run a per-candidate callback in up to ``max_workers`` threads under the active deadline.

    ``analyzer`` is shared directly across worker threads (thread-safe ``LLMAnalyzer``).
    """
    if type(max_workers) is not int or not 1 <= max_workers <= 64:
        raise ValueError("invalid_candidate_workers")
    inputs = list(candidates)
    if not inputs:
        return []
    if max_workers == 1:
        return _check_sample_deadline(
            [_analyze_one(c, analyzer, analyze_one) for c in inputs]
        )
    try:
        model_timeout()
    except ModelDeadlineExceeded:
        return [
            CandidateAnalysisOutcome(c, "model_deadline_exhausted") for c in inputs
        ]

    worker_count = min(max_workers, len(inputs))
    with ThreadPoolExecutor(
        max_workers=worker_count, thread_name_prefix="candidate-analysis"
    ) as executor:
        futures = [
            executor.submit(copy_context().run, _analyze_one, c, analyzer, analyze_one)
            for c in inputs
        ]
        outcomes = [future.result() for future in futures]
    return _check_sample_deadline(outcomes)
