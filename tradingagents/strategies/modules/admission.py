"""Observable, deterministic analysis admission over a discovered candidate set.

Discovery here means the screen's qualifying source-event hypotheses, not every
raw provider row. Provider acquisition windows remain separate evidence.
The manifest is a pre-analysis snapshot and must be saved even at budget zero.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from copy import deepcopy
from datetime import date
import hashlib
import json
import math
from typing import Callable, Iterable

from .base import Candidate


class CandidatePopulation(list[Candidate]):
    """List-compatible admitted candidates with their complete discovery snapshot."""

    def __init__(self, candidates: Iterable[Candidate], admission_manifest: dict):
        super().__init__(candidates)
        self.admission_manifest = deepcopy(admission_manifest)


def _source_identity(strategy: str, candidate: Candidate) -> str:
    if candidate.event_key:
        return candidate.event_key
    from tradingagents.strategies.orchestration.event_identity import canonical_event_key
    try:
        return canonical_event_key(
            strategy,
            candidate.ticker or "UNRESOLVED",
            candidate.metadata,
            date.fromisoformat(candidate.date),
        )
    except ValueError:
        ignored = {
            "llm_analysis", "document_assessment", "filing_assessment",
            "analysis_status", "analysis_failure_reason", "non_actionable_reason",
            "discovery_id", "analysis_admitted",
        }
        source = {k: v for k, v in candidate.metadata.items() if k not in ignored}
        payload = json.dumps([strategy, candidate.ticker, source], sort_keys=True, default=str)
        return "unresolved_source_" + hashlib.sha256(payload.encode()).hexdigest()[:24]


def admit_candidates(
    strategy: str,
    candidates: Iterable[Candidate],
    budget: int | dict[str, int] | None,
    *,
    rank_key: Callable[[Candidate], tuple] | None = None,
    policy: str = "score_desc_ticker_source_identity_v1",
    prior_event_keys: Collection[str] | None = None,
    blocked_tickers: Collection[str] | None = None,
    excluded_tickers: Mapping[str, str] | None = None,
) -> CandidatePopulation:
    """Snapshot every discovered hypothesis, then admit a deterministic budget."""
    limits = budget.values() if isinstance(budget, dict) else (() if budget is None else (budget,))
    if any(type(limit) is not int or limit < 0 for limit in limits):
        raise ValueError("analysis admission budget must be a nonnegative integer")
    prior_set = (
        {str(key) for key in prior_event_keys if key}
        if prior_event_keys
        else frozenset()
    )
    blocked_set = (
        {str(ticker).strip().upper() for ticker in blocked_tickers if str(ticker).strip()}
        if blocked_tickers
        else frozenset()
    )
    excluded_map = (
        {
            str(ticker).strip().upper(): str(reason).strip()
            for ticker, reason in excluded_tickers.items()
            if str(ticker).strip() and str(reason).strip()
        }
        if excluded_tickers
        else {}
    )
    entries = []
    for candidate in candidates:
        source_id = _source_identity(strategy, candidate)
        payload = json.dumps([strategy, source_id, candidate.direction], separators=(",", ":"))
        discovery_id = "discovery_" + hashlib.sha256(payload.encode()).hexdigest()[:24]
        candidate.metadata["discovery_id"] = discovery_id
        valid_score = (
            not isinstance(candidate.score, bool)
            and isinstance(candidate.score, (int, float))
            and math.isfinite(candidate.score)
        )
        row = {
            "discovery_id": discovery_id,
            "event_key": source_id,
            "ticker": candidate.ticker,
            "direction": candidate.direction,
            "score": candidate.score if valid_score else None,
            "journal_only": candidate.journal_only,
        }
        candidate.metadata.pop("analysis_admitted", None)
        if valid_score:
            rank = rank_key(candidate) if rank_key else (-float(candidate.score), candidate.ticker)
            order = (0, *rank, discovery_id)
        else:
            row["invalid_score_value"] = repr(candidate.score)
            order = (1, candidate.ticker, discovery_id, row["invalid_score_value"])
        entries.append((order, candidate, row, valid_score))
    entries.sort(key=lambda entry: entry[0])
    admitted, discovered, excluded, selected = [], [], [], []
    direction_counts: dict[str, int] = {}
    for _, candidate, row, valid_score in entries:
        source_id = row["event_key"]
        norm_ticker = str(candidate.ticker or "").strip().upper()
        limit = budget.get(candidate.direction, 0) if isinstance(budget, dict) else budget
        used = direction_counts.get(candidate.direction, 0) if isinstance(budget, dict) else len(selected)
        if not valid_score:
            reason = "invalid_score"
        elif norm_ticker and norm_ticker in blocked_set:
            reason = "blocked_ticker"
        elif source_id in prior_set:
            reason = "prior_evaluated"
        elif norm_ticker and norm_ticker in excluded_map:
            reason = excluded_map[norm_ticker]
        elif limit is not None and used >= limit:
            reason = "analysis_budget"
        else:
            reason = "admitted"
        snapshot = dict(row, reason=reason)
        discovered.append(snapshot)
        if reason == "admitted":
            candidate.metadata["analysis_admitted"] = True
            selected.append(candidate)
            direction_counts[candidate.direction] = direction_counts.get(candidate.direction, 0) + 1
            admitted.append(snapshot)
        else:
            excluded.append(snapshot)
    manifest = {
        "version": 1,
        "strategy": strategy,
        "budget": budget,
        "population": "screen_qualifying_hypotheses",
        "policy": policy,
        "discovered": discovered,
        "admitted": admitted,
        "excluded": excluded,
    }
    return CandidatePopulation(selected, manifest)
