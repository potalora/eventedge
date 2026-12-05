"""Exact-session strategy coverage, independent of portfolio accounting."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import re
from typing import Any

_HEALTHY = frozenset({"signals", "legitimate_no_event"})
_DISABLED = "disabled_by_policy"
_FAILURES = frozenset({"data_failure", "strategy_defect", "missing_health", "unavailable"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}")


def _safe_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def canonical_source_scope_limits(value: object) -> dict[str, dict]:
    """Allowlisted public scope facts, never provider prose or raw payloads."""
    if not isinstance(value, Mapping) or not set(value) <= {"usaspending"}:
        raise ValueError("source scope limits are invalid")
    output = {}
    fields = {"policy", "scope_sha256", "counts", "attribution_complete", "coverage_basis"}
    for provider, row in value.items():
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("source scope fields are invalid")
        if not isinstance(row["scope_sha256"], str) or re.fullmatch("[a-f0-9]{64}", row["scope_sha256"]) is None:
            raise ValueError("source scope digest is invalid")
        counts = row["counts"]
        if (
            row["policy"] != "verified_listed_targets_v1"
            or row["coverage_basis"] != "verified_listed_targets"
            or not isinstance(counts, dict)
            or set(counts) != {"verified_listed_target", "verified_no_listed_target", "unresolved"}
            or any(type(n) is not int or not 0 <= n <= 2**63 - 1 for n in counts.values())
            or type(row["attribution_complete"]) is not bool
            or row["attribution_complete"] is not (counts["unresolved"] == 0)
        ):
            raise ValueError("source scope attribution is contradictory")
        output[provider] = deepcopy(row)
    return dict(sorted(output.items()))


def source_scope_limits_from_health(records) -> dict[str, dict]:
    combined = {}
    for record in records:
        evidence = record.get("evidence", {}) if isinstance(record, Mapping) else record.evidence
        if "source_scope_limits" not in evidence:
            continue
        scoped = canonical_source_scope_limits(evidence["source_scope_limits"])
        sources = evidence.get("data_sources")
        errors = evidence.get("provider_errors", {})
        status = record.get("status") if isinstance(record, Mapping) else record.status
        if (
            not isinstance(sources, (list, tuple))
            or any(not isinstance(source, str) for source in sources)
            or not isinstance(errors, Mapping)
            or status == _DISABLED
            or any(provider not in sources or provider in errors for provider in scoped)
        ):
            raise ValueError("source scope limits lack matching source provenance")
        for provider, summary in scoped.items():
            if provider in combined and combined[provider] != summary:
                raise ValueError("source scope limits conflict across durable health")
            combined[provider] = summary
    return dict(sorted(combined.items()))


def apply_source_coverage(state: Any, results: dict[str, Any]) -> None:
    """Read durable health, including on a fully completed same-session resume."""
    owner = state.owner
    strategies = getattr(owner, "_active_strategy_names", None)
    if strategies is None:
        return
    records = (
        ()
        if state.epoch_id is None
        else owner._metric_store.read_strategy_health(
            state.epoch_id, session=state.session, limit=1000
        )
    )
    disabled = getattr(owner, "_disabled_strategies", {})
    by_scope: dict[tuple[str, str], Any] = {}
    for record in records:
        key = (record.policy_id, record.strategy)
        if (
            record.epoch_id != state.epoch_id
            or record.session != state.session
            or key in by_scope
            or record.status not in _HEALTHY | (_FAILURES - {"missing_health"}) | {_DISABLED}
        ):
            raise ValueError("source coverage durable health is invalid")
        if record.status == _DISABLED and (
            disabled.get(record.strategy) != record.evidence.get("reason")
            or record.strategy not in disabled
            or record.signal_count != 0
        ):
            raise ValueError("disabled strategy health does not match configured policy")
        if record.strategy in disabled and record.status != _DISABLED:
            raise ValueError("disabled strategy health is missing its policy exclusion")
        by_scope[key] = record

    cohorts_by_policy: dict[str, list[str]] = {}
    for book in owner.cohorts:
        name = book.config.name
        if name in results:
            cohorts_by_policy.setdefault(book.policy_id, []).append(name)

    for policy, names in sorted(cohorts_by_policy.items()):
        scope_limits = source_scope_limits_from_health(
            record for (bound_policy, _), record in by_scope.items() if bound_policy == policy
        )
        references = []
        for strategy in sorted(strategies):
            record = by_scope.get((policy, strategy))
            if record is not None and record.status in _HEALTHY | {_DISABLED}:
                continue
            if state.epoch_id is None:
                continue
            missing_id = hashlib.sha256(
                json.dumps([state.epoch_id, str(state.session), policy, strategy]).encode()
            ).hexdigest()[:32]
            errors = record.evidence.get("provider_errors", {}) if record else {}
            references.append(
                {
                    "health_id": record.health_id if record else "missing_health_" + missing_id,
                    "epoch_id": state.epoch_id,
                    "session": state.session.isoformat(),
                    "policy_id": policy,
                    "strategy": strategy,
                    "status": record.status if record else "missing_health",
                    "sources": sorted(source for source in errors if _safe_id(source))
                    if isinstance(errors, Mapping)
                    else [],
                    "affected_cohorts": sorted(names),
                }
            )
        for name in names:
            result = results[name]
            if not isinstance(result, dict):
                continue
            if (
                "source_scope_limits" in result
                and canonical_source_scope_limits(result["source_scope_limits"]) != scope_limits
            ):
                raise ValueError("source scope limits differ from durable health")
            if scope_limits:
                result["source_scope_limits"] = deepcopy(scope_limits)
            result["input_coverage_valid"] = state.epoch_id is not None and not references
            result["source_health_failures"] = references
            if disabled:
                result["disabled_strategies"] = dict(sorted(disabled.items()))
            if references and result.get("execution_valid") is True:
                result["degraded"] = True

    for result in results.values():
        if isinstance(result, dict):
            result.setdefault("input_coverage_valid", False)
            result.setdefault("source_health_failures", [])
