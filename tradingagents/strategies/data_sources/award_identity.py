"""Reviewed native UEIs loaded from ``config/govt_contracts_uei_crosswalk.json``.

This deliberately small crosswalk is a source-coverage limit. Add identifiers
only with primary recipient/issuer evidence; a contractor name is not an ID.
Parent links must come from the *same award's* native detail, not the recipient
profile's potentially multiple historical parents.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping


DEFAULT_CROSSWALK_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "govt_contracts_uei_crosswalk.json"
)
_CROSSWALK_PATH = DEFAULT_CROSSWALK_PATH
CROSSWALK_SHA256 = "05cfc4ea0171d0cfce439c45724105130e016bfd2bc3c1b356d2021edb26cbc8"


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant in crosswalk: {token}")


def canonical_crosswalk_sha256(doc: Mapping[str, Any]) -> str:
    payload = json.dumps(
        doc, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@lru_cache(maxsize=4)
def _load_crosswalk_cached(path_str: str, expected_sha256: str | None) -> dict[str, Any]:
    raw = json.loads(
        Path(path_str).read_text(encoding="utf-8"),
        parse_constant=_reject_json_constant,
    )
    if not isinstance(raw, dict):
        raise ValueError("govt_contracts crosswalk must be a JSON object")
    required = {
        "version",
        "verified_uei_issuers",
        "verified_uei_no_listed_target",
        "verified_legal_name_issuers",
    }
    missing = required - set(raw)
    if missing:
        raise ValueError(
            f"govt_contracts crosswalk missing required sections: {sorted(missing)}"
        )
    for section in (
        "verified_uei_issuers",
        "verified_uei_no_listed_target",
        "verified_legal_name_issuers",
    ):
        if not isinstance(raw[section], dict):
            raise ValueError(
                f"govt_contracts crosswalk section {section!r} must be an object"
            )
    actual_sha = canonical_crosswalk_sha256(raw)
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise ValueError(
            f"govt_contracts crosswalk SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    return {**raw, "_crosswalk_sha256": actual_sha}


def load_verified_crosswalk(
    path: Path | str | None = None,
    *,
    expected_sha256: str | None = CROSSWALK_SHA256,
) -> dict[str, Any]:
    """Load and SHA-256-verify the externalized government contractor crosswalk."""
    target = Path(path) if path is not None else DEFAULT_CROSSWALK_PATH
    return _load_crosswalk_cached(str(target.resolve()), expected_sha256)


_CROSSWALK: dict[str, Any] = load_verified_crosswalk(_CROSSWALK_PATH)

CROSSWALK_VERSION: str = str(
    _CROSSWALK.get("base_crosswalk_version") or _CROSSWALK["version"]
)
VERIFIED_UEI_ISSUERS: dict[str, dict[str, Any]] = _CROSSWALK["verified_uei_issuers"]
VERIFIED_UEI_NO_LISTED_TARGET: dict[str, dict[str, Any]] = _CROSSWALK[
    "verified_uei_no_listed_target"
]


def native_uei(value: object) -> str:
    """UEIs are twelve uppercase alphanumeric characters, with no coercion."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z0-9]{12}", value) else ""


def resolve_award_issuer(
    contract: Mapping[str, Any],
    *,
    verified_uei_issuers: Mapping[str, Mapping[str, Any]] | None = None,
    verified_uei_no_listed_target: Mapping[str, Mapping[str, Any]] | None = None,
    crosswalk_version: str | None = None,
) -> dict[str, Any]:
    """Resolve only native identifiers; never trust a supplied ticker/flag."""
    issuers = (
        VERIFIED_UEI_ISSUERS if verified_uei_issuers is None else verified_uei_issuers
    )
    no_listed = (
        VERIFIED_UEI_NO_LISTED_TARGET
        if verified_uei_no_listed_target is None
        else verified_uei_no_listed_target
    )
    version = CROSSWALK_VERSION if crosswalk_version is None else crosswalk_version
    recipient = native_uei(contract.get("recipient_uei"))
    parent = (
        native_uei(contract.get("parent_recipient_uei"))
        if contract.get("recipient_identity_status") == "native_award_verified"
        else ""
    )

    def reviewed(uei: str) -> dict[str, Any] | None:
        if uei in issuers:
            return {**issuers[uei], "status": "verified_listed_target"}
        if uei in no_listed:
            return {
                **no_listed[uei],
                "status": "verified_no_listed_target",
                "ticker": "",
                "cik": "",
            }
        return None

    direct, ultimate = reviewed(recipient), reviewed(parent)
    if direct and ultimate and (
        direct["status"] != ultimate["status"]
        or (direct["status"] == "verified_listed_target" and direct["cik"] != ultimate["cik"])
        or (
            direct["status"] == "verified_no_listed_target"
            and direct["ultimate_owner"] != ultimate["ultimate_owner"]
        )
    ):
        return {
            "verified": False,
            "resolved": False,
            "status": "unresolved",
            "reason": "conflicting_recipient_issuer",
        }
    identity = direct or ultimate
    if not identity:
        return {
            "verified": False,
            "resolved": False,
            "status": "unresolved",
            "reason": "unverified_recipient_issuer",
        }
    return {
        **identity,
        "provenance": list(identity["provenance"]),
        "verified": identity["status"] == "verified_listed_target",
        "resolved": True,
        **(
            {"reason": "verified_no_listed_target"}
            if identity["status"] == "verified_no_listed_target"
            else {}
        ),
        "matched_uei": recipient if direct else parent,
        "relationship": "recipient" if direct else "parent",
        "crosswalk_version": version,
        "reviewed_on": identity["reviewed_on"],
        "temporal_scope": "prospective_current_ownership",
        "relationship_source": contract.get("recipient_identity_source", ""),
    }
