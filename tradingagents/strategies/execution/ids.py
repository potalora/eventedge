"""Canonical JSON encoding, SHA-256 digests, and deterministic stable IDs."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
from typing import Any


def canonical_json_value(value: Any) -> Any:
    """Normalize supported Python values into a deterministic JSON domain."""
    if is_dataclass(value) and not isinstance(value, type):
        return canonical_json_value(asdict(value))
    if isinstance(value, Mapping):
        return {
            str(key): canonical_json_value(value[key])
            for key in sorted(value, key=lambda item: str(item))
        }
    if isinstance(value, (list, tuple)):
        return [canonical_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [canonical_json_value(item) for item in value]
        return sorted(
            normalized,
            key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ),
        )
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("canonical payload decimals must be finite")
        return format(value, "f")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical payload floats must be finite")
        return value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError(f"Unsupported canonical component: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize *value* as strict sorted compact ASCII JSON."""
    return json.dumps(
        canonical_json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def sha256_canonical(value: Any) -> tuple[str, str]:
    """Return ``(canonical_json_str, sha256_hex)`` for *value*."""
    encoded = canonical_json(value)
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def stable_id(kind: str, *parts: object) -> str:
    if not kind or not kind.replace("_", "").isalnum():
        raise ValueError("kind must be a non-empty alphanumeric label")
    payload = canonical_json(parts).encode("utf-8")
    return f"{kind}_{hashlib.sha256(payload).hexdigest()[:32]}"
