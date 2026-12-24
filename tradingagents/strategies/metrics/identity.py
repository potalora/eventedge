from __future__ import annotations

import hashlib
import json
from datetime import datetime

from .models import Direction


def _stable_id(kind: str, *parts: object) -> str:
    payload = json.dumps(
        [kind, *parts], sort_keys=True, separators=(",", ":"), default=str
    )
    return f"{kind}_{hashlib.sha256(payload.encode()).hexdigest()[:24]}"


def event_key(
    source: str,
    source_event_id: str,
    ticker: str,
    event_at: datetime | None,
    evidence_hash: str,
) -> str:
    normalized_source_event_id = source_event_id.strip()
    if not normalized_source_event_id:
        raise ValueError("source_event_id is required")
    return _stable_id(
        "event",
        source.strip().lower(),
        normalized_source_event_id,
        ticker.strip().upper(),
        event_at.isoformat() if event_at else "",
        evidence_hash,
    )


def signal_id(
    epoch_id: str,
    strategy: str,
    policy_id: str,
    direction: Direction,
    event_key_value: str,
) -> str:
    return _stable_id(
        "signal", epoch_id, strategy, policy_id, direction, event_key_value
    )
