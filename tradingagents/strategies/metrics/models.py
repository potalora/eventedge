from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal

Direction = Literal["long", "short", "neutral"]
OutcomeStatus = Literal["pending", "valid", "invalid"]
EpochStatus = Literal["open", "closed", "invalid"]
HealthStatus = Literal[
    "signals", "legitimate_no_event", "data_failure", "strategy_defect", "disabled_by_policy"
]
CandidateIssueSeverity = Literal["isolated", "provider_outage"]

VALID_CANDIDATE_ISSUE_SEVERITIES: frozenset[str] = frozenset(
    {"isolated", "provider_outage"}
)
VALID_CANDIDATE_REASON_CODES: frozenset[str] = frozenset(
    {"provider_error", "missing_data", "stale_data", "invalid_data", "insufficient_history"}
)

METRIC_SCHEMA_VERSION = 2
OUTCOME_WINDOWS = (5, 10, 20, 30)


@dataclass(frozen=True)
class MetricEpoch:
    epoch_id: str
    generation_id: str
    generation_commit: str
    behavior_hash: str
    config_hash: str
    metric_schema_version: int
    execution_clock_version: str
    pricing_version: str
    cost_model_version: str
    start_session: date
    end_session: date | None
    status: EpochStatus
    boundary_reason: str


@dataclass(frozen=True)
class SignalMetricRecord:
    event_key: str
    signal_id: str
    epoch_id: str
    policy_id: str
    strategy: str
    ticker: str
    direction: Direction
    decision_at: datetime
    reference_session: date
    journal_only: bool = False
    analysis_status: str = "not_required"
    analysis_valid: bool = True
    analysis_admitted: bool = True
    non_actionable_reason: str = ""
    discovery_id: str = ""


@dataclass(frozen=True)
class SignalConflict:
    epoch_id: str
    event_key: str
    strategy: str
    policy_id: str
    directions: tuple[str, ...]


@dataclass(frozen=True)
class DeduplicationResult:
    records: tuple[SignalMetricRecord, ...]
    conflicts: tuple[SignalConflict, ...]


@dataclass(frozen=True)
class OutcomeRecord:
    outcome_id: str
    signal_id: str
    event_key: str
    epoch_id: str
    strategy: str
    policy_id: str
    ticker: str
    direction: Direction
    holding_sessions: int
    entry_session: date
    exit_session: date
    entry_price: Decimal | None
    exit_price: Decimal | None
    raw_return: Decimal | None
    signed_return: Decimal | None
    status: OutcomeStatus
    invalid_reason: str
    return_basis: str = "legacy_raw_price_return_v1"
    journal_only: bool = False
    analysis_status: str = "not_required"
    analysis_valid: bool = True
    analysis_admitted: bool = True
    non_actionable_reason: str = ""
    discovery_id: str = ""


@dataclass(frozen=True)
class StrategyHealthRecord:
    health_id: str
    epoch_id: str
    session: date
    policy_id: str
    strategy: str
    status: HealthStatus
    signal_count: int
    evidence: dict[str, object]


@dataclass(frozen=True)
class CandidateInputIssue:
    """Lightweight durable record for a skipped non-held candidate input issue."""

    issue_id: str
    epoch_id: str
    session: date
    dependency_kind: str
    ticker: str
    reason_code: str
    created_at: str
    detail: str = ""
    severity: CandidateIssueSeverity = "provider_outage"


def infer_legacy_candidate_issue_severity(
    dependency_kind: str, reason_code: str
) -> CandidateIssueSeverity:
    """Infer severity for legacy rows/dicts persisted before ``severity`` existed."""
    if dependency_kind == "volatility_history" and reason_code == "insufficient_history":
        return "isolated"
    return "provider_outage"


def parse_candidate_issue_payload(
    payload_json: Any,
    dependency_kind: str,
    *,
    allow_affected_cohorts: bool = False,
) -> tuple[bool, str, str, CandidateIssueSeverity, list[str] | None]:
    """Validate and decode raw ``candidate_input_issues.payload_json`` fail-closed.

    Returns ``(is_valid, reason_code, detail, severity, affected_cohorts)``.
    Any schema violation (corrupt JSON, unknown key, unknown ``reason_code``,
    non-string ``detail``, invalid ``severity``, or malformed ``affected_cohorts``)
    returns ``is_valid=False`` and fails closed with ``severity="provider_outage"``
    and ``affected_cohorts=None``.
    """
    try:
        raw = json.loads(payload_json) if payload_json else {}
    except (ValueError, TypeError):
        raw = None

    allowed_keys = {"reason_code", "detail", "severity"}
    if allow_affected_cohorts:
        allowed_keys.add("affected_cohorts")

    valid_dict = isinstance(raw, dict)
    raw_code = raw.get("reason_code") if valid_dict else None
    code_valid = isinstance(raw_code, str) and raw_code in VALID_CANDIDATE_REASON_CODES
    safe_code = raw_code if code_valid else "invalid_data"
    raw_detail = raw.get("detail", "") if valid_dict else ""
    detail_valid = isinstance(raw_detail, str)
    safe_detail = raw_detail if detail_valid else ""

    sev_present = valid_dict and "severity" in raw
    sev_valid = (
        not sev_present
        or (
            isinstance(raw["severity"], str)
            and raw["severity"] in VALID_CANDIDATE_ISSUE_SEVERITIES
        )
    )

    affected_valid = True
    affected: list[str] | None = None
    if valid_dict and "affected_cohorts" in raw:
        raw_affected = raw["affected_cohorts"]
        if (
            allow_affected_cohorts
            and isinstance(raw_affected, list)
            and all(isinstance(c, str) and bool(c.strip()) for c in raw_affected)
        ):
            affected = sorted(str(c) for c in raw_affected) if raw_affected else None
        else:
            affected_valid = False

    is_valid = (
        valid_dict
        and set(raw) <= allowed_keys
        and code_valid
        and detail_valid
        and sev_valid
        and affected_valid
    )
    if not is_valid:
        return False, safe_code, safe_detail, "provider_outage", None

    severity: CandidateIssueSeverity = (
        raw["severity"]
        if sev_present
        else infer_legacy_candidate_issue_severity(dependency_kind, safe_code)
    )
    return True, safe_code, safe_detail, severity, affected


def resolve_candidate_issue_severity(issue: Any) -> CandidateIssueSeverity:
    """Resolve canonical severity for a candidate input issue (fail-closed on invalid explicit values).

    Valid explicit ``severity`` values return verbatim; invalid explicit values
    fail closed as ``"provider_outage"``. Absent ``severity`` (legacy rows/dicts)
    falls back to ``infer_legacy_candidate_issue_severity``.
    """
    if isinstance(issue, Mapping):
        if "severity" in issue:
            raw_severity = issue["severity"]
            if (
                isinstance(raw_severity, str)
                and raw_severity in VALID_CANDIDATE_ISSUE_SEVERITIES
            ):
                return raw_severity  # type: ignore[return-value]
            return "provider_outage"
        dep_kind = str(issue.get("dependency_kind") or "")
        reason_code = str(issue.get("reason_code") or "")
        return infer_legacy_candidate_issue_severity(dep_kind, reason_code)

    if hasattr(issue, "severity"):
        raw_severity = getattr(issue, "severity")
        if (
            isinstance(raw_severity, str)
            and raw_severity in VALID_CANDIDATE_ISSUE_SEVERITIES
        ):
            return raw_severity  # type: ignore[return-value]
        return "provider_outage"

    dep_kind = str(getattr(issue, "dependency_kind", "") or "")
    reason_code = str(getattr(issue, "reason_code", "") or "")
    return infer_legacy_candidate_issue_severity(dep_kind, reason_code)


def is_blocking_candidate_issue(issue: Any) -> bool:
    """Return True when a candidate input issue blocks clean staging/session health."""
    return resolve_candidate_issue_severity(issue) != "isolated"


def has_blocking_candidate_issues(issues: Iterable[Any]) -> bool:
    """Return True if any candidate input issue in ``issues`` is blocking."""
    return any(is_blocking_candidate_issue(issue) for issue in issues)


@dataclass(frozen=True)
class PortfolioMetrics:
    cohort_id: str
    epoch_id: str
    metric_schema_version: int
    start_session: date
    end_session: date
    valuation_at: datetime
    benchmark_at: datetime
    valid_sessions: int
    total_return: float
    gross_return: float
    matched_benchmark_return: float
    matched_excess_return: float
    annualized_daily_net_sharpe: float | None
    sharpe_return_count: int
    annualized_matched_information_ratio: float | None
    information_ratio_return_count: int
    max_drawdown: float
    long_weight: float
    short_weight: float
    gross_weight: float
    net_weight: float
    cash_weight: float
    cumulative_costs: dict[str, float]
    unique_catalysts: int
    strategy_decisions: int
    fills: int
    closed_trades: int
    missing_mark_count: int
    stale_mark_count: int
    sharpe_unavailable_reason: str | None = None
    information_ratio_unavailable_reason: str | None = None


@dataclass(frozen=True)
class PairedComparison:
    candidate_epoch_id: str
    baseline_epoch_id: str
    common_sessions: tuple[date, ...]
    candidate_return: float
    baseline_return: float
    excess_return: float
