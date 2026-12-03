"""Reviewed native UEIs loaded from ``config/govt_contracts_uei_crosswalk.json``.

This deliberately small crosswalk is a source-coverage limit. Add identifiers
only with primary recipient/issuer evidence; a contractor name is not an ID.
Parent links must come from the *same award's* native detail, not the recipient
profile's potentially multiple historical parents.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Mapping


_CROSSWALK_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "govt_contracts_uei_crosswalk.json"
)
_CROSSWALK: dict[str, Any] = json.loads(_CROSSWALK_PATH.read_text(encoding="utf-8"))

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
