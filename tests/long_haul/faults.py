"""Declarative fault-injection schedule for long-haul EventEdge soak tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import random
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
        "noaa_volatile_retry",
        "post_midnight_catchup",
        "held_delisting",
        "http200_malformed",
        "multiday_event_dedup",
        "candidate_provider_outage",
        "ex_date_reverse_split_catchup",
        "ibkr_borrow_outage",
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
            raise ValueError(f"unsupported fault kind {self.kind!r}")
        if type(self.duration_sessions) is not int or self.duration_sessions < 1:
            raise ValueError(f"duration_sessions must be >= 1, got {self.duration_sessions!r}")

    def active_at(self, idx: int) -> bool:
        return self.session_index <= idx < (self.session_index + self.duration_sessions)


@dataclass(frozen=True)
class FaultSchedule:
    """Immutable collection of scheduled faults with session lookup helpers."""

    events: tuple[FaultEvent, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.events, key=lambda e: (e.session_index, e.kind, e.target, e.duration_sessions)))
        object.__setattr__(self, "events", ordered)

    @classmethod
    def from_events(cls, events: Iterable[FaultEvent]) -> FaultSchedule:
        return cls(tuple(events))

    def active_at(self, session_index: int, *, kind: str | None = None) -> tuple[FaultEvent, ...]:
        return tuple(ev for ev in self.events if ev.active_at(session_index) and (kind is None or ev.kind == kind))

    def is_source_down(self, session_index: int, source: str) -> bool:
        src = source.strip().lower()
        return any(ev.active_at(session_index) and ev.kind == "tier2_outage" and ev.target.lower() == src for ev in self.events)

    def has_rate_limit(self, session_index: int, source: str) -> bool:
        src = source.strip().lower()
        return any(ev.active_at(session_index) and ev.kind == "partial_rate_limit" and ev.target.lower() == src for ev in self.events)

    def has_kind(self, session_index: int, kind: str) -> bool:
        return any(ev.active_at(session_index) and ev.kind == kind for ev in self.events)

    def missing_candidate_tickers(self, session_index: int) -> frozenset[str]:
        return frozenset(
            ev.target.strip().upper()
            for ev in self.events
            if ev.active_at(session_index)
            and ev.kind in {"missing_candidate_bar", "multiday_event_dedup"}
            and ev.target.strip()
        )

    def delisted_held_tickers(self, session_index: int) -> frozenset[str]:
        return frozenset(
            ev.target.strip().upper()
            for ev in self.events
            if ev.active_at(session_index) and ev.kind == "held_delisting" and ev.target.strip()
        )

    def candidate_outage_tickers(self, session_index: int) -> frozenset[str]:
        return frozenset(
            ev.target.strip().upper()
            for ev in self.events
            if ev.active_at(session_index) and ev.kind == "candidate_provider_outage" and ev.target.strip()
        )

    def has_http200_malformed(self, session_index: int, source: str) -> bool:
        src = source.strip().lower()
        return any(
            ev.active_at(session_index) and ev.kind == "http200_malformed" and ev.target.lower() == src
            for ev in self.events
        )


def default_fault_schedule(
    total_sessions: int,
    *,
    seed: int = 2026,
    include_llm_retry: bool = False,
    include_missing_bar: bool = True,
) -> FaultSchedule:
    """Build a seed-randomized, deterministic fault schedule scaled to ``total_sessions``."""
    if total_sessions < 6:
        return FaultSchedule()

    rng = random.Random(seed ^ 0x5F3759DF)
    hi = total_sessions - 2

    def _pick(lo_frac: float, hi_frac: float, lo_floor: int = 2) -> int:
        lo = max(lo_floor, min(hi, int(round((total_sessions - 1) * lo_frac))))
        up = max(lo, min(hi, int(round((total_sessions - 1) * hi_frac))))
        return rng.randint(lo, up)

    events: list[FaultEvent] = [
        FaultEvent(
            session_index=_pick(0.14, 0.24, 2),
            kind="tier2_outage",
            target="cftc",
            duration_sessions=2 if total_sessions >= 40 else 1,
            detail="CFTC COT single-source outage",
        ),
        FaultEvent(
            session_index=_pick(0.30, 0.40, 3),
            kind="partial_rate_limit",
            target="usaspending",
            duration_sessions=1,
            detail="USASpending HTTP 429 rate-limit burst",
        ),
        FaultEvent(
            session_index=_pick(0.46, 0.56, 4),
            kind="mid_p0_crash",
            target="execute_entries",
            duration_sessions=1,
            detail="Simulated crash mid-P0 execute_entries phase",
        ),
        FaultEvent(
            session_index=_pick(0.60, 0.70, 5),
            kind="late_post_close",
            target="earnings_call",
            duration_sessions=1,
            detail="Post-close earnings release carried forward to T+1",
        ),
        FaultEvent(
            session_index=_pick(0.74, 0.86, 5),
            kind="idempotent_replay",
            target="all",
            duration_sessions=1,
            detail="Full-session idempotent replay check",
        ),
    ]
    if include_missing_bar and total_sessions >= 10:
        events.append(
            FaultEvent(
                session_index=_pick(0.42, 0.52, 5 if total_sessions >= 16 else 3),
                kind="missing_candidate_bar",
                target="QRTN",
                duration_sessions=1,
                detail="Candidate-only ticker missing SIP raw bar -> quarantine",
            )
        )
    if total_sessions >= 10:
        events.append(
            FaultEvent(
                session_index=_pick(0.20, 0.28, 2),
                kind="http200_malformed",
                target="cftc",
                duration_sessions=1,
                detail="HTTP 200 HTML payload disguised as CFTC JSON -> Tier-2 isolation",
            )
        )
    if include_missing_bar and total_sessions >= 16:
        events.append(
            FaultEvent(
                session_index=2,
                kind="multiday_event_dedup",
                target="QRTN",
                duration_sessions=2,
                detail="Multi-day skipped_events suppression for fresh + retained cutoff-late signals",
            )
        )
    if total_sessions >= 20:
        events.append(
            FaultEvent(
                session_index=3,
                kind="ex_date_reverse_split_catchup",
                target="AAPL",
                duration_sessions=1,
                detail="Overlapping dividend ex-date + 1:2 reverse split + post-midnight catchup",
            )
        )
    if total_sessions >= 24:
        # Align to idx % 10 == 9 so the outage lands on an active SLV short hold session
        # exercising TX-1 conservative 0.30 fallback borrow accrual & quiet-anomaly emission.
        raw_borrow_idx = _pick(0.35, 0.43, 8)
        snapped_borrow_idx = ((raw_borrow_idx // 10) * 10) + 9
        borrow_idx = max(8, min(hi, snapped_borrow_idx))
        events.append(
            FaultEvent(
                session_index=borrow_idx,
                kind="ibkr_borrow_outage",
                target="ibkr_borrow",
                duration_sessions=1,
                detail="IBKR shortstock FTP outage -> conservative 0.30 fallback borrow & fail-closed new shorts",
            )
        )
    if total_sessions >= 100:
        raw_borrow_idx2 = _pick(0.66, 0.76, 8)
        snapped_borrow_idx2 = ((raw_borrow_idx2 // 10) * 10) + 9
        borrow_idx2 = max(8, min(hi, snapped_borrow_idx2))
        if borrow_idx2 != borrow_idx:
            events.append(
                FaultEvent(
                    session_index=borrow_idx2,
                    kind="ibkr_borrow_outage",
                    target="ibkr_borrow",
                    duration_sessions=1,
                    detail="Second-half IBKR shortstock FTP outage -> fallback 0.30 borrow & recovery",
                )
            )
    if include_llm_retry:
        events.append(
            FaultEvent(
                session_index=_pick(0.24, 0.34, 2),
                kind="llm_malformed_retry",
                target="gemini",
                duration_sessions=1,
                detail="Transient HTTP 503 + fenced JSON recovery on Gemini 4",
            )
        )
    return FaultSchedule.from_events(events)
