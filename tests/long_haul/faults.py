"""Declarative fault-injection schedule for long-haul EventEdge soak tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable


VALID_FAULT_KINDS: frozenset[str] = frozenset(
    {
        "tier2_outage",
        "partial_rate_limit",
        "mid_p0_crash",
        "idempotent_replay",
        "late_post_close",
        "missing_candidate_bar",
        "llm_malformed_retry",
    }
)


@dataclass(frozen=True)
class FaultEvent:
    """One declarative fault scheduled at a specific 0-based session index."""

    session_index: int
    kind: str
    target: str = ""
    duration_sessions: int = 1
    detail: str = ""

    def __post_init__(self) -> None:
        if type(self.session_index) is not int or self.session_index < 0:
            raise ValueError(f"session_index must be a non-negative int, got {self.session_index!r}")
        if self.kind not in VALID_FAULT_KINDS:
            raise ValueError(f"unsupported fault kind {self.kind!r}; expected one of {sorted(VALID_FAULT_KINDS)}")
        if type(self.duration_sessions) is not int or self.duration_sessions < 1:
            raise ValueError(f"duration_sessions must be >= 1, got {self.duration_sessions!r}")

    def active_at(self, idx: int) -> bool:
        return self.session_index <= idx < (self.session_index + self.duration_sessions)


@dataclass(frozen=True)
class FaultSchedule:
    """Immutable collection of scheduled faults with session lookup helpers."""

    events: tuple[FaultEvent, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        ordered = tuple(
            sorted(
                self.events,
                key=lambda e: (e.session_index, e.kind, e.target, e.duration_sessions),
            )
        )
        object.__setattr__(self, "events", ordered)

    @classmethod
    def from_events(cls, events: Iterable[FaultEvent]) -> FaultSchedule:
        return cls(tuple(events))

    def active_at(self, session_index: int, *, kind: str | None = None) -> tuple[FaultEvent, ...]:
        return tuple(
            ev
            for ev in self.events
            if ev.active_at(session_index) and (kind is None or ev.kind == kind)
        )

    def is_source_down(self, session_index: int, source: str) -> bool:
        src = source.strip().lower()
        return any(
            ev.active_at(session_index) and ev.kind == "tier2_outage" and ev.target.lower() == src
            for ev in self.events
        )

    def has_rate_limit(self, session_index: int, source: str) -> bool:
        src = source.strip().lower()
        return any(
            ev.active_at(session_index) and ev.kind == "partial_rate_limit" and ev.target.lower() == src
            for ev in self.events
        )

    def has_kind(self, session_index: int, kind: str) -> bool:
        return any(ev.active_at(session_index) and ev.kind == kind for ev in self.events)

    def missing_candidate_tickers(self, session_index: int) -> frozenset[str]:
        return frozenset(
            ev.target.strip().upper()
            for ev in self.events
            if ev.active_at(session_index) and ev.kind == "missing_candidate_bar" and ev.target.strip()
        )


def default_fault_schedule(
    total_sessions: int,
    *,
    include_llm_retry: bool = False,
    include_missing_bar: bool = True,
) -> FaultSchedule:
    """Build a deterministic fault schedule scaled cleanly to ``total_sessions``."""
    if total_sessions < 6:
        return FaultSchedule()

    def _idx(frac: float, lo: int, hi: int) -> int:
        return max(lo, min(hi, int(round((total_sessions - 1) * frac))))

    hi = total_sessions - 2
    events: list[FaultEvent] = [
        # Single Tier-2 source outage (cftc) with clean recovery on the next session
        FaultEvent(
            session_index=_idx(0.20, 2, hi),
            kind="tier2_outage",
            target="cftc",
            duration_sessions=2 if total_sessions >= 40 else 1,
            detail="CFTC COT single-source outage",
        ),
        # Partial provider failure / 429 rate-limit burst on one strategy source
        FaultEvent(
            session_index=_idx(0.35, 3, hi),
            kind="partial_rate_limit",
            target="usaspending",
            duration_sessions=1,
            detail="USASpending HTTP 429 rate-limit burst",
        ),
        # Mid-P0 simulated crash proving SQLite cross-cohort transaction rollback + clean retry
        FaultEvent(
            session_index=_idx(0.50, 4, hi),
            kind="mid_p0_crash",
            target="execute_entries",
            duration_sessions=1,
            detail="Simulated crash mid-P0 execute_entries phase",
        ),
        # Late post-close acquisition (> session_close) verifying carry-forward without lookahead
        FaultEvent(
            session_index=_idx(0.62, 5, hi),
            kind="late_post_close",
            target="earnings_call",
            duration_sessions=1,
            detail="Post-close earnings release carried forward to T+1",
        ),
        # Idempotent replay of an already-completed session (byte-identical DB + -wal SHA-256)
        FaultEvent(
            session_index=_idx(0.75, 5, hi),
            kind="idempotent_replay",
            target="all",
            duration_sessions=1,
            detail="Full-session idempotent replay check",
        ),
    ]
    if include_missing_bar and total_sessions >= 10:
        events.append(
            FaultEvent(
                session_index=_idx(0.42, 3, hi),
                kind="missing_candidate_bar",
                target="QRTN",
                duration_sessions=1,
                detail="Candidate-only ticker missing SIP raw bar -> quarantine",
            )
        )
    if include_llm_retry:
        events.append(
            FaultEvent(
                session_index=_idx(0.28, 2, hi),
                kind="llm_malformed_retry",
                target="gemini",
                duration_sessions=1,
                detail="Transient HTTP 503 + fenced JSON recovery on Gemini 4",
            )
        )
    return FaultSchedule.from_events(events)
