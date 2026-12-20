"""Two-layer daily paper-trading orchestration (``DailyRunner`` + ``SessionExecutor``).

Coordinates the 16-cohort horizon x size matrix over one shared ``GenerationDB``,
one ``DataAcquisitionService``, one thread-safe ``LLMAnalyzer``, and lightweight
``CohortBook`` structs.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
import traceback
from typing import Any

import pandas as pd

from tradingagents.strategies.candidate_parallel import (
    CandidateAnalysisOutcome,
    analyze_candidates,
)
from tradingagents.strategies.config import (
    CohortConfig,
    ConfigValidationError,
    GenerationConfig,
    PortfolioSizeProfile,
    SIZE_PROFILES,
    configure_strategies,
)
from tradingagents.strategies.experiments._common import format_utc_iso
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
)
from tradingagents.strategies.execution import (
    AccountSnapshot,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.price_source import (
    CandidateBarAttempt,
    CandidateBarResolution,
    GovernedMarketDataError,
    LiquidityCheckResult,
    build_price_source,
)
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult, LLMAnalyzer
from tradingagents.strategies.learning.signal_journal import JournalEntry
from tradingagents.strategies.llm_utils import response_memo_scope
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.identity import (
    _stable_id as metric_stable_id,
    signal_id as metric_signal_id,
)
from tradingagents.strategies.metrics.models import (
    VALID_CANDIDATE_REASON_CODES,
    CandidateIssueSeverity,
    StrategyHealthRecord,
    has_blocking_candidate_issues,
    is_blocking_candidate_issue,
    parse_candidate_issue_payload,
    resolve_candidate_issue_severity,
)
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.admission import admit_candidates
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.commodity_macro import _latest_value
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    evaluate_strategy_circuit_breaker,
)
from tradingagents.strategies.orchestration.event_identity import (
    ACTIVE_STRATEGY_NAMES,
    _availability_timestamp,
    canonical_event_key,
    canonical_observation_time,
)
from tradingagents.strategies.orchestration.metric_epoch_context import (
    build_epoch_context,
)
from tradingagents.strategies.orchestration.session_executor import (
    MARKET_DATA_GAP_ERRORS,
    CorporateActionBatchError,
    SessionExecutor,
    SessionInputAcquisitionError,
    ensure_reference_bars,
)
from tradingagents.strategies.orchestration.source_coverage import (
    apply_source_coverage,
)
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    next_session,
    previous_session,
    session_close,
)
from tradingagents.strategies.runtime_deadline import (
    ModelDeadlineExceeded,
    current_model_deadline,
    model_budget,
    model_phase_budget_seconds,
    model_timeout,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger.book import _unpack_signal_context
from tradingagents.strategies.state.ledger.connection import _datetime as _parse_ledger_datetime
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)
from tradingagents.strategies.trading.execution_bridge import (
    ExecutionBridge,
    SubFloorIntentError,
    ZeroShareIntentError,
)
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_annualized_volatility_evidence,
    build_portfolio_risk_context,
)

logger = logging.getLogger(__name__)

OPTIONAL_ENRICHMENT_SOURCES = frozenset({"openbb", "enrichment", "prediction_markets"})
_CANDIDATE_REASON_CODES = VALID_CANDIDATE_REASON_CODES
_MUTABLE_EVIDENCE_KEYS = frozenset(
    {
        "llm_analysis",
        "document_assessment",
        "filing_assessment",
        "model_provenance",
        "llm_conviction",
        "needs_llm_analysis",
        "raw_direction",
    }
)


def _commodity_signal_eligible(
    strategy: str, ticker: str, profile: PortfolioSizeProfile
) -> bool:
    """Enforce ``PortfolioSizeProfile`` commodity eligibility and instrument allowlist."""
    if strategy != "commodity_macro":
        return True
    if not profile.commodity_eligible:
        return False
    allowed = {
        str(sym).strip().upper()
        for sym in profile.commodity_instruments
        if str(sym).strip()
    }
    if not allowed:
        return False
    return ticker.strip().upper() in allowed


def _rec_allowed_for_commodity_profile(
    rec: TradeRecommendation, profile: PortfolioSizeProfile
) -> bool:
    """Drop single-strategy commodity recommendations disallowed by ``profile``."""
    strategies = set(rec.contributing_strategies) | set(rec.strategy_tags)
    if "commodity_macro" not in strategies or len(strategies) > 1:
        return True
    return _commodity_signal_eligible("commodity_macro", rec.ticker, profile)


def _committee_cache_key(
    cfg: CohortConfig,
) -> tuple[str, bool, str, tuple[str, ...] | None]:
    """Build deterministic synthesis cache key (matrix collapses to 1 key/horizon)."""
    allowed = (
        tuple(sorted(cfg.allowed_strategies))
        if cfg.allowed_strategies is not None
        else None
    )
    return (
        cfg.horizon,
        bool(cfg.use_llm),
        cfg.committee_mode,
        allowed,
    )


def _should_strip_llm_signal(
    *, use_llm: bool, committee_mode: str, cohort_layout: str
) -> bool:
    """Return True when LLM enrichment must be stripped for a cohort view."""
    return (not use_llm) and (
        committee_mode == "formula" or cohort_layout == "isolated"
    )


def _project_signal_for_view(
    signal: Mapping[str, Any],
    *,
    strip_llm_signal: bool = False,
) -> dict[str, Any]:
    """Return a signal view without mutating shared signals.

    When ``strip_llm_signal=True`` (``use_llm=False`` in ``formula`` mode or
    ``isolated`` layout), restores pre-LLM ``raw_direction`` + ``raw_signal_score``
    and strips ``llm_conviction`` / ``metadata["llm_analysis"]``.
    """
    if not strip_llm_signal:
        return signal if isinstance(signal, dict) else dict(signal)

    projected = dict(signal)
    raw_meta = signal.get("metadata")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    projected["metadata"] = meta
    raw_dir = meta.get("raw_direction")
    if raw_dir in {"long", "short", "neutral"}:
        projected["direction"] = raw_dir
    raw_score = signal.get("raw_signal_score")
    if raw_score is not None and not isinstance(raw_score, bool):
        try:
            score_val = float(raw_score)
            if math.isfinite(score_val):
                projected["score"] = score_val
        except (TypeError, ValueError):
            pass
    projected["llm_conviction"] = None
    meta.pop("llm_analysis", None)
    return projected


def _causal_market_caps_from_enrichment(
    enrichment: Mapping[str, Any], *, observed_date: str
) -> dict[str, dict[str, Any]]:
    """Extract dated market-cap mappings from enrichment profiles (no undated lookahead)."""
    profiles = enrichment.get("profiles")
    if not isinstance(profiles, Mapping):
        return {}
    caps: dict[str, dict[str, Any]] = {}
    date_keys = ("as_of_date", "as_of", "observed_at")
    for raw_ticker, profile in profiles.items():
        if not isinstance(profile, Mapping):
            continue
        cap_fields = {
            k: profile[k]
            for k in ("pre_session_market_cap", "market_cap")
            if k in profile and profile[k] is not None
        }
        if not cap_fields:
            continue
        dated = {k: profile[k] for k in date_keys if k in profile}
        if not dated:
            dated["as_of_date"] = observed_date
        caps[str(raw_ticker).strip().upper()] = {**cap_fields, **dated}
    return caps


def _signal_dict_from_candidate(candidate: Candidate, strategy_name: str) -> dict[str, Any]:
    return {
        "ticker": candidate.ticker,
        "direction": candidate.direction,
        "score": candidate.score,
        "raw_signal_score": getattr(candidate, "raw_signal_score", candidate.score),
        "llm_conviction": getattr(candidate, "llm_conviction", None),
        "strategy": strategy_name,
        "metadata": candidate.metadata,
        "event_key": candidate.event_key,
        "source_event_keys": candidate.source_event_keys,
        "strategy_tags": candidate.strategy_tags,
        "risk_tags": candidate.risk_tags,
        "journal_only": candidate.journal_only,
    }


_EVENT_DATETIME_KEYS = ("event_at", "published_at", "observed_at")
_EVENT_DATE_ONLY_KEYS = (
    "posted_date",
    "date_filed",
    "release_date",
    "file_date",
    "filing_date",
    "observation_date",
    "window_end",
)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _log_boundary_failure(boundary: str, session: date, error: Exception) -> None:
    """Retain bounded code locations without provider messages or source lines."""
    frames = [
        {
            "file": frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1][:160],
            "function": frame.f_code.co_name[:160],
            "line": line,
        }
        for frame, line in traceback.walk_tb(error.__traceback__)
    ][-8:]
    logger.error(
        "%s",
        json.dumps(
            {
                "event": boundary + "_boundary_failed",
                "session": session.isoformat(),
                "exception_type": type(error).__name__[:128],
                "code_frames": frames,
            }
        ),
    )


def failure_result(reason: str, **optional: object) -> dict[str, Any]:
    return {"error": True, "invalid_reason": reason, **optional}


def qualifying_short_history(
    expected_sessions: tuple[date, ...], observed_sessions: tuple[date, ...]
) -> bool:
    """True when a recent IPO has a clean contiguous suffix shorter than lookback."""
    return (
        bool(observed_sessions)
        and len(observed_sessions) < len(expected_sessions)
        and observed_sessions == expected_sessions[-len(observed_sessions) :]
    )


def _accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _intersect_prior_event_keys(
    prior_timely_by_policy: Mapping[str, set[tuple[str, str]]] | None,
    policy_ids: Collection[str],
    strategy_name: str,
) -> set[str]:
    if not prior_timely_by_policy or not policy_ids:
        return set()
    per_policy = [
        {ek for ek, st in prior_timely_by_policy.get(pid, ()) if st == strategy_name}
        for pid in policy_ids
    ]
    return set.intersection(*per_policy) if per_policy else set()


_OPTIONAL_LLM_ANALYSIS_TYPES = frozenset({"commodity_macro", "ag_weather"})


def _has_optional_deterministic_analysis(metadata: Mapping[str, Any]) -> bool:
    """True when an LLM analysis failure leaves deterministic evidence actionable."""
    return (
        metadata.get("analysis_type") in _OPTIONAL_LLM_ANALYSIS_TYPES
        and metadata.get("deterministic_evidence_complete") is True
    )


def _resolve_signal_event_key(
    strategy: str, ticker: str, metadata: Mapping[str, Any], session: date
) -> str:
    """Honor explicit event keys only for non-active strategies; derive canonical otherwise."""
    explicit = metadata.get("event_key")
    if explicit and strategy not in ACTIVE_STRATEGY_NAMES:
        return str(explicit)
    return str(canonical_event_key(strategy, ticker, metadata, session))


def _issue_reference(issue: Any, affected_cohorts: Iterable[str]) -> dict[str, object]:
    dep_kind = str(issue.dependency_kind)
    reason_code = str(issue.reason_code)
    severity = resolve_candidate_issue_severity(issue)
    return {
        "issue_id": str(issue.issue_id),
        "epoch_id": str(issue.epoch_id),
        "session": issue.session.isoformat() if isinstance(issue.session, date) else str(issue.session),
        "dependency_kind": dep_kind,
        "reason_code": reason_code,
        "severity": severity,
        "ticker": str(issue.ticker),
        "affected_cohorts": sorted({str(c) for c in affected_cohorts}),
    }


def _metadata_timestamp(
    metadata: Mapping[str, Any], key: str, *, allow_date_only: bool
) -> datetime | None:
    """Parse supplied provenance strictly via ``event_identity._availability_timestamp``."""
    if key not in metadata:
        return None
    value = metadata[key]
    if value in (None, ""):
        raise ValueError(f"invalid candidate timestamp {key}")
    return _availability_timestamp(value, date_only=allow_date_only, field=key)


def _signal_observation_times(
    strategy: str, metadata: Mapping[str, Any]
) -> tuple[datetime | None, datetime | None]:
    """Return ``(observed_at, event_at)`` in UTC for causal cutoff filtering."""
    if strategy in ACTIVE_STRATEGY_NAMES:
        observed_at = canonical_observation_time(strategy, metadata)
        return observed_at, observed_at
    event_times = [
        parsed
        for key in _EVENT_DATETIME_KEYS
        if (parsed := _metadata_timestamp(metadata, key, allow_date_only=False)) is not None
    ]
    event_times.extend(
        parsed
        for key in _EVENT_DATE_ONLY_KEYS
        if (parsed := _metadata_timestamp(metadata, key, allow_date_only=True)) is not None
    )
    event_at = max(event_times) if event_times else None
    observed_at = (
        _metadata_timestamp(metadata, "observed_at", allow_date_only=False)
        if "observed_at" in metadata
        else event_at
    )
    return observed_at, event_at


_VOLATILE_COVERAGE_KEYS = frozenset(
    {
        "publication_assessed_at",
        "publication_cutoff",
        "archive_acquired_at",
        "acquired_at",
        "acquisition_started_at",
        "acquisition_completed_at",
        "cache_hit",
    }
)


def _deterministic_source_coverage(coverage: Any) -> Any:
    """Recursively drop wall-clock timestamps & cache status so immutable health survives crash-resume."""
    if isinstance(coverage, Mapping):
        return {
            k: _deterministic_source_coverage(v)
            for k, v in coverage.items()
            if k not in _VOLATILE_COVERAGE_KEYS
        }
    if isinstance(coverage, list):
        return [_deterministic_source_coverage(item) for item in coverage]
    if isinstance(coverage, tuple):
        return tuple(_deterministic_source_coverage(item) for item in coverage)
    return coverage


def _canonical_signal_evidence(value: object) -> object:
    """Normalize heterogeneous metadata without mutable LLM annotations."""
    if isinstance(value, dict):
        return {
            str(key): _canonical_signal_evidence(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in _MUTABLE_EVIDENCE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_signal_evidence(item) for item in value]
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(value).isoformat()
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("signal evidence contains a non-finite float")
        return format(Decimal(str(value)), "f")
    if value is None or isinstance(value, (str, int, bool, Decimal)):
        return value
    return str(value)


_ENRICHMENT_REASON_CODES = frozenset(
    {
        "timeout",
        "transport_error",
        "http_error",
        "invalid_response",
        "provider_error",
        "batch_failure",
    }
)
_BRACKET_REASON_CODE_RE = re.compile(r"\[([a-z_]+)(?:;|])")
_PM_ENRICHMENT_KEYS = frozenset({"by_ticker", "macro", "meta"})


def _pm_error_details(payload: Any) -> tuple[str, dict[str, str]]:
    if not isinstance(payload, Mapping):
        return "invalid_response", {}
    meta = payload.get("meta")
    raw = payload.get("errors") or (meta.get("errors") if isinstance(meta, Mapping) else None)
    errs: dict[str, str] = {}
    entries: list[str] = []
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            key = str(k)
            if key.strip() and v not in (None, ""):
                msg = str(v)
                errs[key] = msg
                entries.append(msg)
    elif isinstance(raw, (list, tuple)):
        for i, item in enumerate(raw):
            if isinstance(item, Mapping):
                venue = str(item.get("venue") or "").strip() or f"venue_{i}"
                msg = str(item.get("reason_code") or item.get("error") or "provider_error")
            elif item not in (None, ""):
                venue = f"venue_{i}"
                msg = str(item)
            else:
                continue
            entries.append(msg)
            errs[venue] = f"{errs[venue]}; {msg}" if venue in errs else msg
    explicit = payload.get("reason_code")
    if isinstance(explicit, str) and explicit in _ENRICHMENT_REASON_CODES:
        return explicit, errs
    if not (_PM_ENRICHMENT_KEYS <= set(payload)) and not errs and "error" not in payload:
        return "invalid_response", errs
    tokens: set[str] = set()
    for v in entries:
        prefix = v.split(":", 1)[0].strip()
        if prefix in _ENRICHMENT_REASON_CODES:
            tokens.add(prefix)
            continue
        matched = [tok for tok in _BRACKET_REASON_CODE_RE.findall(v) if tok in _ENRICHMENT_REASON_CODES]
        if matched:
            tokens.update(matched)
        else:
            tokens.add("provider_error")
    return (next(iter(tokens)) if len(tokens) == 1 else "provider_error"), errs


_CLEAN_RECIPIENT_IDENTITY_STATUSES = frozenset(
    {"native_award_verified", "search_recipient", "missing_native_recipient"}
)


@dataclass(frozen=True)
class _NonActionableClassification:
    reasons: list[str]
    has_blocking: bool
    unreviewed_award_ids: list[str] = field(default_factory=list)
    unreviewed_award_count: int = 0


def _validated_usaspending_coverage(
    usaspending_coverage: Mapping[str, Any] | None,
) -> tuple[int, int] | None:
    """Return ``(unresolved, detail_lookups_skipped)`` or ``None`` if incomplete/malformed."""
    if (
        not isinstance(usaspending_coverage, Mapping)
        or usaspending_coverage.get("complete") is not True
    ):
        return None
    cov_attr = usaspending_coverage.get("issuer_attribution")
    if not isinstance(cov_attr, Mapping):
        return None
    lf = cov_attr.get("lookup_failures")
    attr_complete = cov_attr.get("complete")
    unresolved = cov_attr.get("unresolved")
    if (
        type(lf) is not int
        or lf != 0
        or type(attr_complete) is not bool
        or type(unresolved) is not int
    ):
        return None
    if attr_complete:
        if unresolved != 0:
            return None
    elif unresolved < 1:
        return None
    skipped = 0
    if "detail_lookups_skipped" in cov_attr:
        raw_skipped = cov_attr["detail_lookups_skipped"]
        if type(raw_skipped) is not int or raw_skipped < 0 or raw_skipped > unresolved:
            return None
        skipped = raw_skipped
    return unresolved, skipped


def _is_non_degrading_govt_scope_skip(
    candidate: Any,
    strategy_name: str,
    *,
    validated_coverage: tuple[int, int] | None,
) -> tuple[bool, bool]:
    """Return ``(is_non_degrading, is_unverified_scope_skip)`` for a non-actionable candidate."""
    meta = getattr(candidate, "metadata", None)
    ticker = getattr(candidate, "ticker", None)
    if (
        strategy_name != "govt_contracts"
        or validated_coverage is None
        or not isinstance(meta, Mapping)
        or getattr(candidate, "journal_only", None) is not True
        or not isinstance(ticker, str)
        or ticker != ""
        or meta.get("source") != "usaspending"
        or meta.get("analysis_failure_reason")
    ):
        return False, False
    reason = meta.get("non_actionable_reason")
    attr = meta.get("issuer_attribution")
    if not isinstance(attr, Mapping) or attr.get("verified") is not False:
        return False, False
    unresolved, skipped = validated_coverage
    id_status = meta.get("recipient_identity_status")
    if reason == "verified_no_listed_target":
        cw_version = attr.get("crosswalk_version")
        ok = (
            (id_status is None or id_status in _CLEAN_RECIPIENT_IDENTITY_STATUSES)
            and attr.get("status") == "verified_no_listed_target"
            and attr.get("resolved") is True
            and attr.get("reason") == "verified_no_listed_target"
            and isinstance(cw_version, str)
            and bool(cw_version.strip())
        )
        return ok, False
    if reason == "unverified_recipient_issuer":
        ok = (
            id_status in _CLEAN_RECIPIENT_IDENTITY_STATUSES
            and attr.get("status") == "unresolved"
            and attr.get("resolved") is False
            and attr.get("reason") == "unverified_recipient_issuer"
            and unresolved >= 1
            and skipped < unresolved
        )
        return ok, ok
    return False, False


def _classify_non_actionable_candidates(
    candidates: Iterable[Any],
    strategy_name: str,
    *,
    usaspending_coverage: Mapping[str, Any] | None = None,
) -> _NonActionableClassification:
    """Classify non-actionable screened candidates under fail-closed scope-skip rules."""
    validated_coverage = (
        _validated_usaspending_coverage(usaspending_coverage)
        if strategy_name == "govt_contracts"
        else None
    )
    reasons: set[str] = set()
    has_blocking = False
    unreviewed_award_ids: set[str] = set()
    unreviewed_count = 0
    for candidate in candidates:
        meta = getattr(candidate, "metadata", None)
        reason = meta.get("non_actionable_reason") if isinstance(meta, Mapping) else None
        if not reason:
            continue
        reason_str = str(reason)
        reasons.add(reason_str)
        if not has_blocking:
            non_degrading, is_unverified_skip = _is_non_degrading_govt_scope_skip(
                candidate, strategy_name, validated_coverage=validated_coverage
            )
            if not non_degrading:
                has_blocking = True
            elif is_unverified_skip:
                unreviewed_count += 1
                raw_aid = meta.get("award_id") if isinstance(meta, Mapping) else None
                if isinstance(raw_aid, str) and raw_aid.strip():
                    unreviewed_award_ids.add(raw_aid.strip()[:128])
    if (
        not has_blocking
        and unreviewed_count > 0
        and (
            validated_coverage is None
            or unreviewed_count > validated_coverage[0] - validated_coverage[1]
        )
    ):
        has_blocking = True
    return _NonActionableClassification(
        reasons=sorted(reasons),
        has_blocking=has_blocking,
        unreviewed_award_ids=[] if has_blocking else sorted(unreviewed_award_ids),
        unreviewed_award_count=0 if has_blocking else unreviewed_count,
    )


def _record_non_actionable_evidence(
    evidence: dict[str, Any],
    classification: _NonActionableClassification,
    *,
    actionable_count: int,
    clean_run: bool,
    force_actionable_count: bool = False,
) -> None:
    if classification.reasons:
        evidence["non_actionable_reasons"] = list(classification.reasons)
        evidence["actionable_candidate_count"] = actionable_count
        if (
            clean_run
            and not classification.has_blocking
            and classification.unreviewed_award_count > 0
        ):
            evidence["unreviewed_award_count"] = classification.unreviewed_award_count
            if classification.unreviewed_award_ids:
                evidence["unreviewed_award_ids"] = list(classification.unreviewed_award_ids)
    elif force_actionable_count:
        evidence["actionable_candidate_count"] = actionable_count


def _enrichment_failures(enrichment: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Retain optional failure identities without provider messages or URLs."""
    errors = enrichment.get("errors", {})
    if not isinstance(errors, Mapping):
        return []
    reasons = _ENRICHMENT_REASON_CODES
    single_entry_ops = frozenset(
        {"factors", "ken_french", "openbb", "enrichment", "prediction_markets"}
    )
    operations = (
        "yfinance_profile",
        "finra_short_interest",
        "ken_french",
        "openbb",
        "enrichment",
        "prediction_markets",
        "commodity_futures_curves",
        "factors",
        "profiles",
        "short_interest",
    )
    failures: list[dict[str, Any]] = []
    for operation in operations:
        entries = errors.get(operation)
        if not isinstance(entries, Mapping):
            continue
        is_single = operation in single_entry_ops or (
            any(k in entries for k in ("status", "reason_code", "error"))
            and not any(isinstance(v, Mapping) for v in entries.values())
        )
        items = [(None, entries)] if is_single else list(entries.items())
        for symbol, details in items:
            safe_symbol = (
                symbol
                if isinstance(symbol, str) and re.fullmatch(r"[A-Za-z0-9.^=_-]{1,32}", symbol)
                else "unknown"
            )
            reason = details.get("reason_code") if isinstance(details, Mapping) else None
            failures.append(
                {
                    "operation": operation,
                    "symbol": None if is_single else safe_symbol,
                    "reason_code": reason if isinstance(reason, str) and reason in reasons else "provider_error",
                }
            )
    return sorted(failures, key=lambda item: (item["operation"], item["symbol"] or "", item["reason_code"]))


def _provider_errors(
    data: Mapping[str, Any], sources: Iterable[str], *, include_optional: bool = False
) -> dict[str, str]:
    """Return required-source failures, optionally including enrichment diagnostics."""
    errors: dict[str, str] = {}
    for source in sources:
        if source in OPTIONAL_ENRICHMENT_SOURCES and not include_optional:
            continue
        if source not in data:
            errors[str(source)] = "missing from shared data"
            continue
        payload = data[source]
        if not isinstance(payload, Mapping):
            errors[str(source)] = "invalid shared data payload"
            continue
        error = payload.get("error")
        if error not in (None, ""):
            errors[str(source)] = str(error)
    return errors


def model_sample_incomplete(signals: Iterable[Mapping[str, Any]], health: Iterable[Any] = ()) -> bool:
    """Coverage survives removal of unresolved/blocked candidates from signals."""
    return any(
        (s.get("metadata") or {}).get("analysis_failure_reason") == "model_deadline_exhausted"
        for s in signals
    ) or any(
        isinstance(record.evidence.get("model_coverage"), dict)
        and record.evidence["model_coverage"].get("complete") is False
        for record in health
    )


def hold_incomplete_model_sample(
    signals: list[dict[str, Any]], health: list[StrategyHealthRecord], *, incomplete: bool = False
) -> tuple[list[dict[str, Any]], list[StrategyHealthRecord]]:
    """Keep admitted evidence but prohibit selection of a timeout-biased sample."""
    if not incomplete and not model_sample_incomplete(signals, health):
        return signals, health
    for signal in signals:
        signal["journal_only"] = True
        signal.setdefault("metadata", {}).update(
            analysis_status="failed",
            analysis_failure_reason="model_deadline_exhausted",
            non_actionable_reason="model_sample_incomplete",
        )
    updated_health = [
        replace(
            record,
            status="data_failure",
            evidence={
                **record.evidence,
                "provider_errors": {
                    **record.evidence.get("provider_errors", {}),
                    "analysis": "model_deadline_exhausted",
                },
                "model_coverage": {"complete": False, "reason": "model_deadline_exhausted"},
                "actionable_candidate_count": 0,
            },
        )
        if record.status != "disabled_by_policy"
        else record
        for record in health
    ]
    return signals, updated_health


def filter_horizon_signals(
    horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]],
    excluded_tickers: set[str],
) -> dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]]:
    return {
        horizon: (
            [s for s in signals if str(s.get("ticker", "")).strip().upper() not in excluded_tickers],
            regime,
            health,
        )
        for horizon, (signals, regime, health) in horizon_signals.items()
    }


def count_failed_cohorts(results: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    failed = sorted(
        name
        for name, result in results.items()
        if isinstance(result, Mapping)
        and (result.get("error") or result.get("valid") is False or bool(result.get("invalid_reason")))
    )
    return len(failed), len(results), failed


def count_degraded_cohorts(results: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    degraded = sorted(
        name
        for name, result in results.items()
        if isinstance(result, Mapping)
        and result.get("degraded")
        and result.get("execution_valid") is True
    )
    return len(degraded), len(results), degraded


def _classify_regime(vix: float | None, credit_bps: float | None, yc_slope: float | None, stressed_vix: float) -> str:
    if any(value is None for value in (vix, credit_bps, yc_slope)):
        return "unknown"
    assert vix is not None and credit_bps is not None and yc_slope is not None
    crisis_signals = int(vix > 35) + int(credit_bps > 600) + int(yc_slope < -0.2)
    if crisis_signals >= 2:
        return "crisis"
    if vix > stressed_vix or credit_bps > 400:
        return "stressed"
    if vix < 15 and credit_bps < 300:
        return "benign"
    return "normal"


def _build_regime_model(data: Mapping[str, Any], config: GenerationConfig) -> dict[str, Any]:
    vix_data = (data.get("yfinance") or {}).get("vix") if isinstance(data.get("yfinance"), Mapping) else None
    vix_level = None
    if vix_data is not None and not vix_data.empty:
        vix_level = float(vix_data["Close"].iloc[-1])

    fred = data.get("fred", {}) if isinstance(data.get("fred"), Mapping) else {}
    hy_level = _latest_value(fred.get("hy_spread", fred.get("BAMLH0A0HYM2")))
    credit_bps = None if hy_level is None else hy_level * 100
    yc_slope = _latest_value(fred.get("yield_curve", fred.get("T10Y2Y")))

    if vix_level is None:
        vix_level = _latest_value(fred.get("VIXCLS"))
    if vix_level is not None and not math.isfinite(vix_level):
        vix_level = None

    stressed_vix = float(config.risk_discipline.regime_vix_stressed)
    overall = _classify_regime(vix_level, credit_bps, yc_slope, stressed_vix)
    return {
        "vix_level": vix_level,
        "vix_regime": (
            "unknown"
            if vix_level is None
            else "crisis"
            if vix_level > 35
            else "elevated"
            if vix_level > stressed_vix
            else "normal"
            if vix_level > 15
            else "low"
        ),
        "credit_spread_bps": credit_bps,
        "credit_regime": (
            "unknown"
            if credit_bps is None
            else "crisis"
            if credit_bps > 600
            else "stressed"
            if credit_bps > 400
            else "normal"
        ),
        "yield_curve_slope": yc_slope,
        "yield_regime": (
            "unknown"
            if yc_slope is None
            else "inverted"
            if yc_slope < -0.2
            else "flat"
            if yc_slope < 0.5
            else "normal"
            if yc_slope < 1.5
            else "steep"
        ),
        "overall_regime": overall,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "thresholds": {
            "vix": {"low": 15, "elevated": stressed_vix, "crisis": 35},
            "credit_bps": {"stressed": 400, "crisis": 600},
            "yield_curve": {"inverted": -0.2, "flat": 0.5, "steep": 1.5},
        },
    }


def _classify_volatility_reason(
    price_cache: Mapping[str, Any], ticker: str, expected_sessions: tuple[date, ...]
) -> str:
    frame = price_cache.get(ticker)
    if not isinstance(frame, pd.DataFrame) or "Close" not in frame.columns or frame.empty:
        return "missing_data"
    observed: list[date] = []
    for idx in frame.index:
        try:
            d = idx.date() if hasattr(idx, "date") else idx
            if isinstance(d, date) and is_session(d):
                observed.append(d)
        except (TypeError, ValueError, OverflowError):
            return "invalid_data"
    closes = frame["Close"]
    if any(
        not isinstance(v, (int, float))
        or isinstance(v, bool)
        or not math.isfinite(float(v))
        or float(v) <= 0
        for v in closes
    ):
        return "invalid_data"
    obs_tuple = tuple(observed)
    if len(set(obs_tuple)) != len(obs_tuple) or any(b <= a for a, b in zip(obs_tuple, obs_tuple[1:])):
        return "invalid_data"
    if len(obs_tuple) < len(expected_sessions):
        if obs_tuple and obs_tuple[-1] < expected_sessions[-1]:
            return "stale_data"
        if qualifying_short_history(expected_sessions, obs_tuple):
            return "insufficient_history"
        return "missing_data"
    if obs_tuple[-len(expected_sessions) :] != expected_sessions:
        return "stale_data" if obs_tuple[-1] < expected_sessions[-1] else "missing_data"
    return "invalid_data"


def _invalid_volatility_tickers(
    price_cache: Mapping[str, Any],
    tickers: Iterable[str],
    *,
    lookback: int,
    floor: float,
    expected_sessions: tuple[date, ...],
) -> list[str]:
    invalid: list[str] = []
    for ticker in sorted(tickers):
        try:
            build_annualized_volatility_evidence(
                price_cache,
                (ticker,),
                lookback_sessions=lookback,
                floor=floor,
                expected_sessions=expected_sessions,
            )
        except (TypeError, ValueError, OverflowError):
            invalid.append(ticker)
    return invalid


def _has_yfinance_price_outage(yf_payload: Any) -> bool:
    """Return True when Yahoo price acquisition suffered a provider-level outage.

    Separates genuine price-feed outages from Tier-2 ``^VIX``-only or isolated
    per-ticker failures recorded in ``yfinance["error"]`` for strategy health.
    Raw/mock payloads without a boolean ``prices_outage`` fail closed on
    truthy ``error``.
    """
    if not isinstance(yf_payload, Mapping):
        return False
    prices_outage = yf_payload.get("prices_outage")
    if isinstance(prices_outage, bool):
        return prices_outage
    return bool(yf_payload.get("error"))


# ---------------------------------------------------------------------------
# Lightweight CohortBook & Run State
# ---------------------------------------------------------------------------


@dataclass
class CohortBook:
    """Lightweight per-cohort handle sharing DB, data acquisition, and analyzer."""

    config: CohortConfig
    size_profile: PortfolioSizeProfile
    cohort_config: GenerationConfig
    ledger: PortfolioLedger
    executor: SessionExecutor
    policy_id: str
    marked_account: AccountSnapshot | None = None


@dataclass
class DailyRunState:
    owner: DailyRunner
    trading_date: str
    session: date
    processed_at: datetime
    epoch_id: str | None = None
    results: dict[str, Any] = field(default_factory=dict)
    candidate_issue_references: list[dict[str, object]] = field(default_factory=list)
    candidate_issues_hydrated: bool = False
    completed: list[CohortBook] = field(default_factory=list)
    stage_only: list[CohortBook] = field(default_factory=list)
    execution_needed: list[CohortBook] = field(default_factory=list)
    valid: list[CohortBook] = field(default_factory=list)
    fresh: list[CohortBook] = field(default_factory=list)
    cohort_scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    bundle: Any = None
    shared_data: dict[str, Any] = field(default_factory=dict)
    horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]] = (
        field(default_factory=dict)
    )
    horizon_non_actionable: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    signals_partitioned: bool = False
    governed_reference_bars: dict[str, Any] = field(default_factory=dict)
    candidate_reference_bars: dict[str, Any] = field(default_factory=dict)
    quarantined_tickers: set[str] = field(default_factory=set)
    volatility_quarantines: set[str] = field(default_factory=set)
    candidate_bar_quarantines: list[str] = field(default_factory=list)
    shared_volatility_evidence: dict[str, float] | None = None
    model_deadline: float | None = None
    model_coverage: dict[str, Any] = field(default_factory=lambda: {"complete": True})
    prefetched_profiles: dict[str, Any] = field(default_factory=dict)
    prefetched_profile_errors: dict[str, Any] = field(default_factory=dict)
    prior_timely_by_policy: dict[str, set[tuple[str, str]]] | None = None
    prior_any_by_policy: dict[str, set[tuple[str, str]]] | None = None
    earnings_liquidity_exclusions: dict[str, str] | None = None

    def assign_failures(
        self, books: Iterable[CohortBook | str], reason: str, **optional: object
    ) -> None:
        for item in books:
            name = item if isinstance(item, str) else item.config.name
            self.results[name] = failure_result(reason, **optional)

    def fail_candidates(
        self, reason: str, *, degraded: bool = False, quarantines: object = None
    ) -> dict[str, Any]:
        self.assign_failures(
            self.valid,
            reason,
            degraded=degraded,
            execution_valid=True,
            staging_valid=False,
            candidate_bar_quarantines=list(self.candidate_bar_quarantines)
            if quarantines is None
            else quarantines,
        )
        return self.owner._finalize_results(self, self.results)

    def critical_gap(
        self,
        session: date,
        processed_at: datetime,
        results: dict[str, Any],
        error: Exception,
        **kwargs: Any,
    ) -> dict[str, Any]:
        invalidated = self.owner._invalidate_epoch_for_market_data_gap(
            session, processed_at, results, error, **kwargs
        )
        return self.owner._finalize_results(self, invalidated)


class _CrossCohortP0Abort(Exception):
    """Internal control-flow signal to roll back a cross-cohort P0 transaction."""


# ---------------------------------------------------------------------------
# Layer 1: DailyRunner
# ---------------------------------------------------------------------------


class DailyRunner:
    """Context-managed daily runner over 1 shared DB, 1 data service, 1 analyzer, 16 books."""

    def __init__(
        self,
        cohort_configs: list[CohortConfig],
        config: GenerationConfig,
        *,
        generation_id: str,
        generation_commit: str,
        state_dir: str | Path = "data/state",
        price_source: Any | None = None,
        data_acquisition: DataAcquisitionService | None = None,
        strategies: list[Any] | None = None,
        analyzer: Any | None = None,
    ) -> None:
        if not isinstance(config, GenerationConfig):
            raise TypeError("DailyRunner requires a typed GenerationConfig")
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be non-empty text")
        if not isinstance(generation_commit, str) or not generation_commit.strip():
            raise ValueError("generation_commit must be non-empty text")
        if config.execution_mode != "paper":
            raise ValueError("DailyRunner is paper-only")
        if config.search_mode == "pull" or any(cfg.search_mode == "pull" for cfg in cohort_configs):
            raise ConfigValidationError(
                "search_mode='pull' is not supported in live DailyRunner; "
                "benchmark Tier B pull via 'eventedge ablate' first"
            )

        self.config = config
        self.state_dir = Path(state_dir)

        raw_strategies = list(strategies) if strategies is not None else list(get_paper_trade_strategies())
        self.strategies = configure_strategies(raw_strategies, config)
        strategy_names = tuple(getattr(s, "name", None) for s in self.strategies)
        if any(not isinstance(name, str) or not name.strip() for name in strategy_names):
            raise ValueError("strategy names must be non-empty text")
        if len(set(strategy_names)) != len(strategy_names):
            raise ValueError("duplicate strategy name")
        self._active_strategy_names: frozenset[str] = frozenset(strategy_names)
        self._disabled_strategies: dict[str, str] = {
            s.name: s.retirement_reason
            for s in self.strategies
            if getattr(s, "retirement_reason", None)
        }

        cohort_names = [cfg.name for cfg in cohort_configs]
        if any(not isinstance(name, str) or not name.strip() for name in cohort_names):
            raise ValueError("cohort names must be non-empty text")
        if len(set(cohort_names)) != len(cohort_names):
            raise ValueError("duplicate cohort name")

        self.generation_db = GenerationDB.for_state_dir(self.state_dir, shared_connection=True)
        self._metric_store = MetricStore(self.generation_db)
        self.data_acquisition = data_acquisition or DataAcquisitionService(config)
        self._price_source = price_source or build_price_source(config)
        self._analyzer = (
            analyzer
            if analyzer is not None
            else (LLMAnalyzer(config) if any(cfg.use_llm for cfg in cohort_configs) else None)
        )
        self._epoch_id: str | None = None
        self._resolved_candidate_bars: dict[tuple[str, date, str], Any] = {}
        self._active_processed_at: datetime | None = None
        self._prefetched_profiles: dict[str, Any] | None = None
        self._prefetched_profile_errors: dict[str, Any] | None = None

        self.cohorts: list[CohortBook] = []
        for cfg in cohort_configs:
            for label, value in (("horizon", cfg.horizon), ("size_profile", cfg.size_profile)):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"cohort {label} must be non-empty text")
            if not isinstance(cfg.use_llm, bool):
                raise ValueError("cohort use_llm must be boolean")
            profile = SIZE_PROFILES.get(cfg.size_profile)
            if profile is None:
                raise ValueError(f"unknown size profile {cfg.size_profile!r} for cohort {cfg.name}")
            policy_id = self._policy_id_for_horizon(cfg.horizon)
            cohort_cfg = config.for_size_profile(profile).with_policy_id(policy_id)
            ledger = PortfolioLedger(
                self.generation_db,
                cfg.name,
                Decimal(str(profile.total_capital)),
                paper_ledger_config=cohort_cfg.paper_ledger,
                short_selling_config=cohort_cfg.short_selling,
            )
            executor = SessionExecutor(
                ledger,
                cohort_cfg,
                metric_store=self._metric_store,
                size_profile=profile,
            )
            self.cohorts.append(
                CohortBook(
                    config=cfg,
                    size_profile=profile,
                    cohort_config=cohort_cfg,
                    ledger=ledger,
                    executor=executor,
                    policy_id=policy_id,
                )
            )

        self._metric_epoch_context = build_epoch_context(
            generation_id=generation_id,
            generation_commit=generation_commit,
            config=config,
            use_llm=any(cfg.use_llm for cfg in cohort_configs),
        )

        enrichment_source = (
            self.data_acquisition.registry.get("enrichment")
            or self.data_acquisition.registry.get("openbb")
        )
        if enrichment_source is not None and enrichment_source.is_available():
            logger.info("Enrichment source: available — sector enforcement and enrichment active")
        else:
            logger.warning(
                "Enrichment source: UNAVAILABLE — optional enrichment skipped (Tier-2 isolated)"
            )

    def __enter__(self) -> DailyRunner:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        for book in self.cohorts:
            book.ledger.close()
        if self.generation_db is not None:
            self.generation_db.close()

    def reset(self) -> None:
        raise RuntimeError(
            "reset is disabled for ledger-backed generation state; start a fresh generation instead"
        )

    def _policy_id_for_horizon(self, horizon: str) -> str:
        """Always return a horizon-unique policy_id (#78 Blocker #2)."""
        configured = self.config.paper_ledger.policy_id
        if configured:
            base = configured.strip()
            return base if base.endswith(f":{horizon}") else f"{base}:{horizon}"
        return f"foundation-{horizon}"

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def run_daily(self, trading_date: str | None = None) -> dict[str, Any]:
        """Run the 4-phase daily pipeline atomically across all configured cohorts."""
        if not trading_date:
            trading_date = exchange_date().isoformat()
        session = date.fromisoformat(trading_date)
        processed_at = datetime.now(timezone.utc)
        if not is_session(session):
            raise ValueError(f"{session} is not an XNYS session")
        if processed_at < session_close(session):
            raise ValueError("daily cohort run cannot precede the exact XNYS close")

        logger.info("=== DailyRunner session: %s ===", trading_date)
        state = DailyRunState(
            owner=self,
            trading_date=trading_date,
            session=session,
            processed_at=processed_at,
            epoch_id=self._epoch_id,
        )
        if not self.cohorts:
            return state.results

        metric_epoch = self.cohorts[0].executor.ensure_metric_epoch(
            self._metric_epoch_context, session
        )
        self._epoch_id = metric_epoch.epoch_id
        state.epoch_id = self._epoch_id
        if metric_epoch.status == "invalid":
            for book in self.cohorts:
                reason = book.ledger.session_invalid_reason(session)
                state.results[book.config.name] = failure_result(
                    reason or metric_epoch.boundary_reason
                )
            return self._finalize_results(state, state.results)

        for phase in (
            self._partition_replay,
            self._run_governed_execution,
            self._run_horizon_screening,
            self._run_candidate_reference_validation,
            self._run_candidate_volatility_validation,
        ):
            early = phase(state)
            if early is not None:
                return early
        return self._stage_daily_results(state)

    # ------------------------------------------------------------------
    # Phase 1: Replay partition & cross-cohort atomic P0 execution
    # ------------------------------------------------------------------

    def _partition_replay(self, state: DailyRunState) -> dict[str, Any] | None:
        session = state.session
        tampered_issues = False
        all_cohort_names = sorted(b.config.name for b in self.cohorts)
        try:
            existing_issues = (
                self._metric_store.read_session_candidate_input_issues(state.epoch_id, session)
                if state.epoch_id is not None
                else ()
            )
        except ValueError as error:
            _log_boundary_failure("partition_daily_replay", session, error)
            existing_issues = ()
            tampered_issues = True
            try:
                with self._metric_store.db.connect(readonly=True) as conn:
                    rows = conn.execute(
                        """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json
                           FROM candidate_input_issues WHERE epoch_id = ? AND session = ?
                           ORDER BY dependency_kind, ticker""",
                        (state.epoch_id, session.isoformat()),
                    ).fetchall()
                for r_id, r_ep, r_sess, r_dep, r_tk, r_json in rows:
                    _, r_code, _, r_sev, _ = parse_candidate_issue_payload(
                        r_json, str(r_dep), allow_affected_cohorts=False
                    )
                    state.candidate_issue_references.append(
                        {
                            "issue_id": str(r_id),
                            "epoch_id": str(r_ep),
                            "session": str(r_sess),
                            "dependency_kind": str(r_dep),
                            "reason_code": r_code,
                            "severity": r_sev,
                            "ticker": str(r_tk),
                            "affected_cohorts": all_cohort_names,
                        }
                    )
            except Exception:
                pass
        ref_bar_quarantines = sorted(
            issue.ticker for issue in existing_issues if issue.dependency_kind == "reference_bar"
        )
        blocking_issues = [
            issue for issue in existing_issues if is_blocking_candidate_issue(issue)
        ]

        for book in self.cohorts:
            name, ledger = book.config.name, book.ledger
            invalid_reason = ledger.session_failed(session) or ledger.session_invalid_reason(session)
            if invalid_reason:
                state.results[name] = failure_result(invalid_reason)
                continue
            snapshots = ledger.read_snapshots(
                session, session, epoch_id=state.epoch_id, valid_only=True
            )
            p0_complete = ledger.session_completed(session)
            staging_complete = ledger.staging_completed(session, state.epoch_id, book.policy_id)
            if len(snapshots) == 1 and p0_complete and staging_complete:
                replay_signals = ledger.read_signals(
                    session, session, epoch_id=state.epoch_id, policy_id=book.policy_id
                )
                fills = ledger.read_fills(session, session)
                state.completed.append(book)
                state.results[name] = {
                    "signals": [s.__dict__ for s in replay_signals],
                    "recommendations": [],
                    "intents_staged": [],
                    "staging_sizing_skips": [],
                    "cutoff_late": [],
                    "regime": {},
                    "account": snapshots[0].__dict__,
                    "trades_opened": [f.fill_id for f in fills if f.side in {"buy", "short"}],
                    "trades_closed": [f.fill_id for f in fills if f.side in {"sell", "cover"}],
                    "replayed": True,
                    "error": False,
                    "degraded": bool(blocking_issues) or tampered_issues,
                    "execution_valid": True,
                    "staging_valid": not blocking_issues and not tampered_issues,
                    "candidate_bar_quarantines": ref_bar_quarantines,
                    "governed_failure_map": {},
                    **(
                        {
                            "candidate_input_issues": [
                                _issue_reference(i, all_cohort_names) for i in existing_issues
                            ]
                        }
                        if existing_issues
                        else {}
                    ),
                }
            elif len(snapshots) == 1 and p0_complete:
                book.marked_account = snapshots[0]
                state.stage_only.append(book)
            else:
                state.execution_needed.append(book)
                state.fresh.append(book)

        state.valid.extend(state.stage_only)
        if tampered_issues:
            return state.fail_candidates("candidate reference-bar validation failed", degraded=True)
        return None

    def _record_due_outcomes(
        self, state: DailyRunState, books: Iterable[CohortBook]
    ) -> None:
        seen_outcome_ids: set[str] = set()
        fetched_bars_cache: dict[tuple[str, date], Any] = {}
        fetched_errors_cache: dict[tuple[str, date], str] = {}
        fetched_actions_cache: dict[tuple[str, date], Any] = {}
        fetched_action_errors_cache: dict[tuple[str, date], str] = {}
        raw_bars = state.bundle.bars if state.bundle is not None else {}
        current_actions = state.bundle.actions if state.bundle is not None else ()
        replay_without_fetch = state.bundle is None and not state.fresh
        price_source = None if replay_without_fetch else self._price_source
        for book in books:
            due = book.executor.due_outcome_signals(state.session, state.epoch_id)
            if not due:
                continue
            try:
                book.executor.record_due_outcomes(
                    state.session,
                    state.epoch_id,
                    raw_bars,
                    preserve_existing_valid=replay_without_fetch,
                    seen_outcome_ids=seen_outcome_ids,
                    price_source=price_source,
                    current_actions=current_actions,
                    fetched_bars_cache=fetched_bars_cache,
                    fetched_errors_cache=fetched_errors_cache,
                    fetched_actions_cache=fetched_actions_cache,
                    fetched_action_errors_cache=fetched_action_errors_cache,
                    due=due,
                )
            except Exception as error:
                _log_boundary_failure("due_outcomes", state.session, error)
                raise

    def _run_governed_execution(self, state: DailyRunState) -> dict[str, Any] | None:
        session = state.session
        if state.fresh:
            benchmarks: set[str] = set()
            for book in state.fresh:
                required = set(book.executor.required_tickers(session, state.epoch_id))
                benchmarks.update(book.executor.benchmark_symbols)
                state.cohort_scopes[book.config.name] = tuple(
                    sorted(required | set(book.executor.benchmark_symbols))
                )
            governed_tickers = tuple(
                sorted({t for scope in state.cohort_scopes.values() for t in scope})
            )
            memberships: dict[str, set[str]] = {}
            for book in self.cohorts:
                required = set(book.executor.required_tickers(session, state.epoch_id))
                for ticker in sorted(
                    (required | set(book.executor.benchmark_symbols)) & set(governed_tickers)
                ):
                    memberships.setdefault(ticker, set()).add(book.config.name)
            cohort_ids = {t: tuple(sorted(memberships[t])) for t in governed_tickers}
            continuity_requirements: dict[date, set[str]] = {}
            pending_dividends: dict[str, Any] = {}
            for book in state.fresh:
                for action_session, tickers in book.ledger.inventory_action_requirements(session).items():
                    continuity_requirements.setdefault(action_session, set()).update(tickers)
                for action in book.ledger.pending_dividend_actions():
                    pending_dividends.setdefault(action.action_id, action)
            try:
                state.bundle = SessionExecutor.fetch_input_bundle(
                    session,
                    governed_tickers,
                    self._price_source,
                    tuple(sorted(benchmarks)),
                    metric_store=self._metric_store,
                    epoch_id=state.epoch_id,
                    cohort_ids_by_ticker=cohort_ids,
                    processed_at=state.processed_at,
                    persist=True,
                    continuity_requirements={
                        d: tuple(sorted(ts)) for d, ts in continuity_requirements.items()
                    },
                    dividend_actions=tuple(pending_dividends[k] for k in sorted(pending_dividends)),
                    max_fetch_age=timedelta(
                        hours=float(self.config.paper_ledger.bar_max_age_hours)
                    ),
                )
                if state.bundle.governed_failure_map:
                    raise GovernedMarketDataError(state.bundle.governed_failure_map)
                SessionExecutor.validate_shared_action_response(
                    state.bundle.actions, state.bundle.tickers, session
                )
                state.processed_at = datetime.now(timezone.utc)
            except GovernedMarketDataError as error:
                _log_boundary_failure("governed_market_data", session, error)
                state.assign_failures(state.fresh, "critical_market_data_gap")
                return state.critical_gap(
                    session,
                    state.processed_at,
                    state.results,
                    error,
                    raw_bars={},
                    reason="critical_market_data_gap",
                    governed_failure_map=dict(error.failure_map),
                )
            except SessionInputAcquisitionError as error:
                state.bundle = error.bundle
                reason = "shared session input fetch failed"
                state.assign_failures(state.fresh, reason)
                return state.critical_gap(
                    session,
                    state.processed_at,
                    state.results,
                    error,
                    raw_bars=error.bundle.bars,
                    reason=reason,
                    governed_failure_map=dict(error.bundle.governed_failure_map),
                )
            except CorporateActionBatchError as error:
                corporate_errors: dict[str, Any] = {}
                reason = "invalid corporate action batch: " + "; ".join(sorted(set(error.errors)))
                for book in state.fresh:
                    state.results[book.config.name] = failure_result(reason)
                    corporate_errors[book.config.name] = error
                return state.critical_gap(
                    session,
                    state.processed_at,
                    state.results,
                    error,
                    raw_bars=state.bundle.bars if state.bundle is not None else {},
                    reason="critical_market_data_gap",
                    corporate_action_errors=corporate_errors,
                )
            except MARKET_DATA_GAP_ERRORS as error:
                _log_boundary_failure("shared_session_input", session, error)
                reason = "shared session input fetch failed"
                state.assign_failures(state.fresh, reason)
                return state.critical_gap(
                    session, state.processed_at, state.results, error, raw_bars={}, reason=reason
                )
            except Exception as error:
                _log_boundary_failure("shared_session_input", session, error)
                raise

            preflight_gap_error: Exception | None = None
            corporate_errors = {}
            for book in state.fresh:
                name = book.config.name
                governed = tuple(
                    sorted(
                        set(book.executor.required_tickers(session, state.epoch_id))
                        | set(book.executor.benchmark_symbols)
                    )
                )
                try:
                    book.executor.validate_execution_input_bundle(
                        session, state.epoch_id, state.bundle.for_tickers(governed), state.processed_at
                    )
                except CorporateActionBatchError as error:
                    reason = "invalid corporate action batch: " + "; ".join(sorted(set(error.errors)))
                    state.results[name] = failure_result(reason)
                    corporate_errors[name] = error
                    if preflight_gap_error is None:
                        preflight_gap_error = error
                except MARKET_DATA_GAP_ERRORS as error:
                    _log_boundary_failure("market_data_validation", session, error)
                    state.results[name] = failure_result(f"market data validation failed: {error}")
                    if preflight_gap_error is None:
                        preflight_gap_error = error
            if preflight_gap_error is not None:
                return state.critical_gap(
                    session,
                    state.processed_at,
                    state.results,
                    preflight_gap_error,
                    raw_bars=state.bundle.bars,
                    reason="critical_market_data_gap",
                    corporate_action_errors=corporate_errors,
                )

        self._record_due_outcomes(state, state.completed)
        if not state.execution_needed and not state.stage_only:
            return self._finalize_results(state, state.results)

        execution_gap_error: Exception | None = None
        execution_ca_errors: dict[str, Any] = {}
        if state.bundle is not None and state.fresh:
            fresh_valid: list[tuple[CohortBook, AccountSnapshot]] = []
            try:
                with self.generation_db.transaction(immediate=True):
                    for book in state.fresh:
                        name = book.config.name
                        # No live borrow-rate feed is wired; pass {} so new shorts fail closed at T+1 open.
                        lifecycle = book.executor.execute_open_and_mark(
                            session,
                            state.epoch_id,
                            state.bundle.for_tickers(state.cohort_scopes[name]),
                            {},
                            state.processed_at,
                        )
                        if not lifecycle.valid or lifecycle.snapshot is None:
                            state.results[name] = failure_result(lifecycle.invalid_reason)
                            if isinstance(lifecycle.error, MARKET_DATA_GAP_ERRORS):
                                execution_gap_error = lifecycle.error
                                if isinstance(lifecycle.error, CorporateActionBatchError):
                                    execution_ca_errors[name] = lifecycle.error
                            raise _CrossCohortP0Abort()
                        fresh_valid.append((book, lifecycle.snapshot))
            except _CrossCohortP0Abort:
                for book in state.fresh:
                    book.ledger.clear_session_opening_equity(session)
                if execution_gap_error is not None:
                    return state.critical_gap(
                        session,
                        state.processed_at,
                        state.results,
                        execution_gap_error,
                        raw_bars=state.bundle.bars,
                        reason="critical_market_data_gap",
                        corporate_action_errors=execution_ca_errors or None,
                    )
                for book in state.fresh:
                    state.results.setdefault(
                        book.config.name, failure_result("cross-cohort P0 execution aborted")
                    )
                return self._finalize_results(state, state.results)
            except BaseException:
                for book in state.fresh:
                    book.ledger.clear_session_opening_equity(session)
                raise
            for book, snapshot in fresh_valid:
                book.marked_account = snapshot
                state.valid.append(book)

        if not state.valid:
            return self._finalize_results(state, state.results)
        self._record_due_outcomes(state, state.valid)
        return None

    def _invalidate_epoch_for_market_data_gap(
        self,
        session: date,
        processed_at: datetime,
        results: dict[str, Any],
        error: Exception,
        *,
        raw_bars: dict[Any, Any] | None = None,
        reason: str = "critical_market_data_gap",
        corporate_action_errors: dict[str, Any] | None = None,
        governed_failure_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Atomically invalidate uncommitted cohorts and close metric_epochs in one SQLite TX."""
        if not isinstance(error, MARKET_DATA_GAP_ERRORS):
            raise error
        if self._epoch_id is None:
            raise RuntimeError("metric epoch is not initialized")
        epoch_id = self._epoch_id
        bars = raw_bars or {}
        failure_map = dict(sorted((governed_failure_map or {}).items()))

        with self._metric_store.db.transaction(immediate=True) as conn:
            seen_outcome_ids: set[str] = set()
            for book in self.cohorts:
                name, ledger, executor = book.config.name, book.ledger, book.executor
                tx_conn = conn if ledger.path == self._metric_store.path else None
                committed = bool(
                    ledger.session_completed(session)
                    and ledger.read_snapshots(session, session, epoch_id=epoch_id, valid_only=True)
                )
                due = executor.due_outcome_signals(session, epoch_id)
                if due:
                    _, invalid_reasons = executor.validated_outcome_bars(
                        session, epoch_id, bars, processed_at
                    )
                    for signal, _ in due:
                        invalid_reasons.setdefault(signal.ticker, "critical_market_data_gap")
                    executor.record_due_invalid_outcomes(
                        session,
                        epoch_id,
                        invalid_reasons,
                        preserve_existing=True,
                        seen_outcome_ids=seen_outcome_ids,
                    )
                action_error = (corporate_action_errors or {}).get(name)
                if action_error is not None:
                    ledger.reject_corporate_action_batch(
                        session,
                        action_error.actions,
                        executor.required_tickers(session, epoch_id),
                        action_error.errors,
                        processed_at,
                        preserve_committed_session=committed,
                        conn=tx_conn,
                    )
                if committed:
                    results.setdefault(
                        name,
                        failure_result(
                            reason or "critical_market_data_gap",
                            degraded=False,
                            execution_valid=False,
                            staging_valid=False,
                            candidate_bar_quarantines=[],
                        ),
                    )
                    continue
                if not ledger.session_invalid_reason(session):
                    ledger.invalidate_session_and_cancel_due(
                        session, "critical_market_data_gap", processed_at, conn=tx_conn
                    )
                results[name] = failure_result(
                    ledger.session_invalid_reason(session) or reason or "critical_market_data_gap",
                    degraded=False,
                    execution_valid=False,
                    staging_valid=False,
                    candidate_bar_quarantines=[],
                )
            if self.cohorts:
                self.cohorts[0].executor.invalidate_metric_epoch(
                    session, epoch_id=epoch_id, conn=conn
                )
            else:
                self._metric_store.invalidate_epoch(
                    epoch_id, session, "critical_market_data_gap", conn=conn
                )

        for result in results.values():
            if not isinstance(result, dict):
                continue
            result.setdefault("degraded", False)
            result.setdefault("execution_valid", False)
            result.setdefault("staging_valid", False)
            result.setdefault("candidate_bar_quarantines", [])
            result.setdefault("governed_failure_map", dict(failure_map))
        return results

    # ------------------------------------------------------------------
    # Phase 2: Shared Tier-2 data fetch, screening, & thread-safe LLM enrichment
    # ------------------------------------------------------------------

    def _needed_sources(self) -> set[str]:
        needed = {"yfinance", "fred"}
        for strategy in self.strategies:
            if strategy.name not in self._disabled_strategies:
                needed.update(getattr(strategy, "data_sources", ()))
        return needed

    def _screen_for_horizon(
        self,
        data: Mapping[str, Any],
        trading_date: str,
        horizon: str,
        *,
        prior_timely_by_policy: Mapping[str, set[tuple[str, str]]] | None = None,
        earnings_liquidity_exclusions: Mapping[str, str] | None = None,
        govt_profile_errors: Mapping[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]:
        if self._epoch_id is None:
            raise RuntimeError("metric epoch must exist before strategy screening")
        policy_id = self._policy_id_for_horizon(horizon)
        horizon_policy_ids = {
            b.policy_id
            for b in getattr(self, "cohorts", ())
            if b.config.horizon == horizon
        }
        session_date = date.fromisoformat(trading_date)
        signal_data = dict(data)
        regime_model = _build_regime_model(signal_data, self.config)
        circuit_breaker = evaluate_strategy_circuit_breaker(signal_data, self.strategies)
        regime_model["strategy_circuit_breaker"] = circuit_breaker

        all_signals: list[dict[str, Any]] = []
        health: list[StrategyHealthRecord] = []

        for strategy in self.strategies:
            disabled_reason = self._disabled_strategies.get(strategy.name)
            if disabled_reason:
                health.append(
                    StrategyHealthRecord(
                        health_id=metric_stable_id(
                            "health", self._epoch_id, session_date, policy_id, strategy.name
                        ),
                        epoch_id=self._epoch_id,
                        session=session_date,
                        policy_id=policy_id,
                        strategy=strategy.name,
                        status="disabled_by_policy",
                        signal_count=0,
                        evidence={
                            "reason": disabled_reason,
                            "data_sources": sorted(strategy.data_sources),
                            "candidate_count": 0,
                        },
                    )
                )
                continue

            breaker_state = circuit_breaker.get(
                strategy.name, {"available": True, "failed_sources": []}
            )
            if not breaker_state["available"]:
                failed_sources = list(breaker_state.get("failed_sources", []))
                provider_errors = _provider_errors(data, strategy.data_sources)
                logger.warning(
                    "Tier-2 circuit breaker: strategy %s marked unavailable due to failed sources %s",
                    strategy.name,
                    failed_sources,
                )
                health.append(
                    StrategyHealthRecord(
                        health_id=metric_stable_id(
                            "health", self._epoch_id, session_date, policy_id, strategy.name
                        ),
                        epoch_id=self._epoch_id,
                        session=session_date,
                        policy_id=policy_id,
                        strategy=strategy.name,
                        status="data_failure",
                        signal_count=0,
                        evidence={
                            "tier": "tier2_strategy",
                            "circuit_breaker": "unavailable",
                            "failed_sources": failed_sources,
                            "provider_errors": provider_errors,
                            "data_sources": sorted(strategy.data_sources),
                            "candidate_count": 0,
                            "admission_manifest": admit_candidates(
                                strategy.name, [], budget=None
                            ).admission_manifest,
                        },
                    )
                )
                continue

            try:
                params = dict(strategy.get_default_params(horizon=horizon) or {})
                prior_event_keys = _intersect_prior_event_keys(
                    prior_timely_by_policy, horizon_policy_ids, strategy.name
                )
                params["prior_event_keys"] = prior_event_keys
                params["blocked_tickers"] = self.config.blocked_tickers
                excluded_for_strategy = (
                    earnings_liquidity_exclusions
                    if strategy.name == "earnings_call"
                    and earnings_liquidity_exclusions is not None
                    else None
                )
                if excluded_for_strategy is not None:
                    params["excluded_tickers"] = excluded_for_strategy
                if strategy.name == "govt_contracts":
                    usa_cfg = self.config.usaspending
                    if usa_cfg.crosswalk_path is not None:
                        params["crosswalk_path"] = usa_cfg.crosswalk_path
                        params["crosswalk_sha256"] = usa_cfg.crosswalk_sha256
                    params["min_award_amount"] = usa_cfg.min_award_amount
                    if usa_cfg.scoring_mode == "cap_normalized":
                        params.update(
                            scoring_mode="cap_normalized",
                            min_award_to_mcap=usa_cfg.min_award_to_mcap,
                            full_score_ratio=usa_cfg.full_score_ratio,
                        )
                candidates = strategy.screen(signal_data, trading_date, params)
                if not hasattr(candidates, "admission_manifest"):
                    candidates = admit_candidates(
                        strategy.name,
                        candidates,
                        budget=None,
                        prior_event_keys=prior_event_keys,
                        blocked_tickers=self.config.blocked_tickers,
                        excluded_tickers=excluded_for_strategy,
                    )
                admission_manifest = candidates.admission_manifest
                error: Exception | None = None
            except Exception as exc:
                candidates = []
                admission_manifest = None
                error = exc
                logger.exception("Strategy %s screen failed", strategy.name)

            if candidates:
                candidates = self._enrich_with_llm(
                    candidates, strategy.name, regime_context=regime_model
                )

            provider_errors = _provider_errors(data, strategy.data_sources)
            usa_payload = data.get("usaspending")
            usa_cov = (
                usa_payload.get("coverage")
                if strategy.name == "govt_contracts" and isinstance(usa_payload, Mapping)
                else None
            )
            classification = _classify_non_actionable_candidates(
                candidates,
                strategy.name,
                usaspending_coverage=usa_cov,
            )
            if classification.has_blocking:
                provider_errors = dict(provider_errors, analysis="required_evidence_unavailable")
            if (
                strategy.name == "govt_contracts"
                and "missing_market_cap" in classification.reasons
                and govt_profile_errors
            ):
                provider_errors = dict(provider_errors)
                provider_errors.setdefault("yfinance_profile", "unavailable")
            if error is None and any(
                str(c.metadata.get("analysis_failure_reason", "")).startswith(
                    "unsupported_required_analysis:"
                )
                for c in candidates
            ):
                error = ValueError("unsupported_required_analysis")

            health_record = classify_strategy_run(
                epoch_id=self._epoch_id,
                session=session_date,
                policy_id=policy_id,
                strategy=strategy.name,
                data_sources=tuple(strategy.data_sources),
                candidates=candidates,
                provider_errors=provider_errors,
                exception=error,
                admission_manifest=admission_manifest,
            )
            _record_non_actionable_evidence(
                health_record.evidence,
                classification,
                actionable_count=sum(not c.journal_only for c in candidates),
                clean_run=not provider_errors and error is None,
            )
            source_coverage = {
                source: _deterministic_source_coverage(data[source]["coverage"])
                for source in strategy.data_sources
                if isinstance(data.get(source), Mapping) and "coverage" in data[source]
            }
            if source_coverage:
                health_record.evidence["source_coverage"] = source_coverage
            health.append(health_record)

            for c in candidates:
                all_signals.append(_signal_dict_from_candidate(c, strategy.name))

        all_signals, health = hold_incomplete_model_sample(all_signals, health)
        deduped = [s for s in all_signals if str(s.get("ticker", "")).strip()]
        # Intentionally strip blocked_tickers pre-enrichment to skip profile fetches on blocked tickers.
        blocked = {t.upper() for t in self.config.blocked_tickers}
        if blocked:
            before = len(deduped)
            deduped = [s for s in deduped if str(s["ticker"]).upper() not in blocked]
            if len(deduped) < before:
                logger.info("Blocked %d signals for tickers: %s", before - len(deduped), blocked)
        return deduped, regime_model, health

    def _enrich_with_llm(
        self,
        candidates: list[Candidate],
        strategy_name: str,
        regime_context: dict[str, Any] | None = None,
    ) -> list[Candidate]:
        """Run thread-safe parallel LLM analysis over candidates needing analysis."""
        if current_model_deadline() is None:
            allowance = model_phase_budget_seconds(self.config)
            with model_budget(time.monotonic() + allowance):
                return self._enrich_with_llm(candidates, strategy_name, regime_context)

        enriched = list(candidates)
        for c in enriched:
            c.metadata.setdefault("raw_direction", c.direction)
        required = [c for c in enriched if c.metadata.get("needs_llm_analysis")]
        try:
            outcomes = analyze_candidates(
                required,
                analyzer=self._analyzer,
                analyze_one=lambda c, worker: self._analyze_candidate(
                    c, strategy_name, regime_context, worker
                ),
                max_workers=self.config.candidate_analysis_workers,
            )
        except ValueError:
            outcomes = [CandidateAnalysisOutcome(c, "analysis_unavailable") for c in required]

        for outcome in outcomes:
            if not outcome.failure:
                continue
            c = outcome.candidate
            c.metadata.update(analysis_status="failed", analysis_failure_reason=outcome.failure)
            optional = _has_optional_deterministic_analysis(c.metadata)
            if not optional or outcome.failure == "model_deadline_exhausted":
                c.journal_only = True
                c.metadata.setdefault("non_actionable_reason", "required_analysis_failed")

        if any(
            c.metadata.get("analysis_failure_reason") == "model_deadline_exhausted"
            for c in enriched
        ):
            for c in enriched:
                c.journal_only = True
                c.metadata.update(
                    analysis_status="failed",
                    analysis_failure_reason="model_deadline_exhausted",
                    non_actionable_reason="model_sample_incomplete",
                )
        return enriched

    def _analyze_candidate(
        self,
        c: Candidate,
        strategy_name: str,
        regime_context: dict[str, Any] | None,
        analyzer: Any,
    ) -> str:
        """Analyze one candidate via immutable ``AnalysisResult`` (zero analyzer mutation)."""
        analysis_type = c.metadata.get("analysis_type", "")
        optional = _has_optional_deterministic_analysis(c.metadata)
        try:
            model_timeout()
            if analyzer is None:
                raise ValueError("analysis_unavailable")
            required_text_fields = {
                "earnings_call": ("analysis_text", "transcript_text"),
                "supply_chain": ("headline", "summary"),
            }
            fields = required_text_fields.get(analysis_type)
            if fields and not any(
                isinstance(c.metadata.get(key), str) and c.metadata[key].strip() for key in fields
            ):
                raise ValueError("missing_source_text")

            if analysis_type == "earnings_call":
                raw_result = analyzer.analyze_earnings_call(
                    c.metadata.get("analysis_text", c.metadata.get("transcript_text", "")),
                    c.ticker,
                    regime_context=regime_context,
                    text_source=c.metadata.get("text_source", "earnings_news"),
                )
            elif analysis_type == "supply_chain":
                raw_result = analyzer.analyze_supply_chain(
                    c.metadata.get("headline", ""),
                    c.metadata.get("summary", ""),
                    c.ticker,
                    c.metadata.get("affected_peers", []),
                    regime_context=regime_context,
                )
            elif analysis_type == "commodity_macro":
                raw_result = analyzer.analyze_commodity_macro(
                    ticker=c.ticker,
                    commodity_name=c.metadata.get("commodity", ""),
                    cot_context=c.metadata.get("cot_evidence", {}),
                    macro_context=c.metadata.get("macro_evidence", {}),
                    regime_context=regime_context,
                )
            elif analysis_type == "ag_weather":
                raw_result = analyzer.analyze_ag_weather(
                    ticker=c.ticker,
                    commodity_name=c.metadata.get("commodity", c.ticker),
                    ag_context={
                        "drought_score": c.metadata.get("drought_score", 0),
                        "drought_states": c.metadata.get("drought_states", {}),
                        "noaa_data": c.metadata.get("noaa_data", {}),
                        "usda_data": c.metadata.get("usda_data", {}),
                    },
                    trailing_return=c.metadata.get("trailing_return", 0),
                    hold_days=c.metadata.get("hold_days", 21),
                    regime_context=regime_context,
                )
            else:
                raise ValueError(f"unsupported_required_analysis:{analysis_type}")

            model_timeout()
            if isinstance(raw_result, AnalysisResult):
                if raw_result.provenance:
                    c.metadata["model_provenance"] = dict(raw_result.provenance)
                if raw_result.failure == "model_deadline_exhausted":
                    raise ModelDeadlineExceeded("model_deadline_exhausted")
                llm_result = dict(raw_result.payload) if isinstance(raw_result.payload, Mapping) else {}
            elif isinstance(raw_result, Mapping):
                llm_result = dict(raw_result)
            else:
                llm_result = {}

            if not llm_result:
                raise ValueError("analysis_unavailable")
            if llm_result.get("direction") not in {"long", "short", "neutral"}:
                raise ValueError("invalid_direction")
            score_key = "conviction" if "conviction" in llm_result else "score"
            value = llm_result.get(score_key)
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError("invalid_score")
            score = float(value)
            if not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("invalid_score")
            llm_result[score_key] = score
            if not optional and not any(
                isinstance(llm_result.get(key), str) and llm_result[key].strip()
                for key in ("rationale", "reasoning", "evidence_claim")
            ):
                raise ValueError("missing_analysis_explanation")
            for key in (
                "rationale",
                "reasoning",
                "evidence_claim",
                "tone_assessment",
                "primary_impact",
                "duration_estimate",
            ):
                if key in llm_result and not isinstance(llm_result[key], str):
                    raise ValueError(f"invalid_{key}")
            for key in ("red_flags", "guidance_changes"):
                if key in llm_result and (
                    not isinstance(llm_result[key], list)
                    or len(llm_result[key]) > 50
                    or any(not isinstance(item, str) for item in llm_result[key])
                ):
                    raise ValueError(f"invalid_{key}")
            if "secondary_impacts" in llm_result:
                impacts = llm_result["secondary_impacts"]
                if (
                    not isinstance(impacts, list)
                    or len(impacts) > 50
                    or any(
                        not isinstance(item, dict)
                        or not isinstance(item.get("ticker"), str)
                        or not isinstance(item.get("relationship"), str)
                        or not isinstance(item.get("estimated_impact", item.get("impact")), str)
                        for item in impacts
                    )
                ):
                    raise ValueError("invalid_secondary_impacts")
            if not c.ticker:
                raise ValueError("unresolved_issuer")

            c.metadata.setdefault("raw_direction", c.direction)
            c.direction = llm_result["direction"]
            c.score = score
            if hasattr(c, "set_llm_conviction"):
                c.set_llm_conviction(score)
            else:
                c.llm_conviction = score
            c.metadata["llm_analysis"] = llm_result
            c.metadata["analysis_status"] = "validated"
            if c.metadata.get("non_actionable_reason") == "missing_source_text":
                c.metadata.pop("non_actionable_reason", None)
                c.journal_only = False
            return ""
        except Exception as exc:
            c.metadata["analysis_status"] = "failed"
            reason = str(exc)
            if isinstance(exc, ModelDeadlineExceeded):
                reason = "model_deadline_exhausted"
            elif not isinstance(exc, ValueError) or not reason.startswith(
                (
                    "invalid_",
                    "missing_",
                    "unsupported_required_analysis:",
                    "analysis_unavailable",
                    "unresolved_issuer",
                )
            ):
                reason = "analysis_unavailable"
            reason = reason[:160]
            c.metadata["analysis_failure_reason"] = reason
            if not optional or isinstance(exc, ModelDeadlineExceeded):
                c.journal_only = True
                c.metadata.setdefault("non_actionable_reason", "required_analysis_failed")
            logger.warning("LLM analysis failed for %s/%s: %s", strategy_name, c.ticker, reason)
            return reason

    def _pending_late_signals(
        self, book: CohortBook, session: date, epoch_id: str
    ) -> list[dict[str, Any]]:
        cutoff = session_close(session)
        disabled = set(self._disabled_strategies)
        strip_llm = _should_strip_llm_signal(
            use_llm=book.config.use_llm,
            committee_mode=book.config.committee_mode,
            cohort_layout=getattr(self.config, "cohort_layout", "matrix"),
        )
        consumed: set[tuple[str, str]] = set()
        pending: dict[tuple[str, str], dict[str, Any]] = {}
        conn = getattr(book.ledger, "connection", None)
        if conn is not None and book.policy_id is not None:
            session_iso = session.isoformat()
            raw_obs: list[tuple[str, str, str, str, datetime, dict[str, object] | None, dict[str, object] | None]] = []
            for r_sid, r_ek, r_strat, r_dir, r_obs_at, r_ctx_json in conn.execute(
                """SELECT s.signal_id, s.event_key, s.strategy, s.direction, s.observed_at,
                          c.payload_json
                   FROM signals s
                   LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                   WHERE s.epoch_id = ? AND s.policy_id = ? AND s.reference_session < ?
                     AND s.event_key IN (
                         SELECT DISTINCT s2.event_key
                         FROM signals s2
                         JOIN signal_candidate_contexts c2 ON c2.signal_id = s2.signal_id
                         WHERE s2.epoch_id = ? AND s2.policy_id = ? AND s2.reference_session < ?
                           AND (c2.payload_json LIKE '%"cutoff-late"%' OR json_valid(c2.payload_json) = 0)
                     )
                   ORDER BY s.reference_session, s.signal_id""",
                (epoch_id, book.policy_id, session_iso, epoch_id, book.policy_id, session_iso),
            ).fetchall():
                ctx, jrn = _unpack_signal_context(r_ctx_json)
                raw_obs.append(
                    (
                        str(r_sid),
                        str(r_ek),
                        str(r_strat),
                        str(r_dir),
                        _parse_ledger_datetime(str(r_obs_at)),
                        ctx,
                        jrn,
                    )
                )
        else:
            owned_signal_ids = book.ledger.cohort_signal_ids(
                epoch_id=epoch_id, policy_id=book.policy_id, end_session=session
            )
            raw_obs = [
                (
                    rec.signal_id,
                    rec.event_key,
                    rec.strategy,
                    rec.direction,
                    rec.observed_at,
                    ctx,
                    jrn,
                )
                for rec, ctx, jrn in book.ledger.read_signal_observations(
                    end_session=session, epoch_id=epoch_id, policy_id=book.policy_id
                )
                if rec.signal_id in owned_signal_ids and rec.reference_session < session
            ]
        for sig_id, event_key, strategy, direction, observed_at, context, journal in raw_obs:
            identity = (event_key, strategy)
            if context is None or journal is None:
                consumed.add(identity)
                continue
            if journal.get("status", "timely") != "cutoff-late":
                consumed.add(identity)
                continue
            signal = context.get("signal")
            if not isinstance(signal, dict):
                raise ValueError(f"signal {sig_id} lacks canonical committee context")
            metadata = signal.get("metadata", {})
            view_direction = (
                str(
                    _project_signal_for_view(
                        {**signal, "direction": direction},
                        strip_llm_signal=True,
                    ).get("direction", "")
                ).strip()
                if strip_llm
                else direction
            )
            if (
                strategy in disabled
                or signal.get("journal_only")
                or view_direction not in {"long", "short"}
                or not isinstance(metadata, dict)
                or metadata.get("non_actionable_reason")
                or (
                    metadata.get("needs_llm_analysis")
                    and metadata.get("analysis_status") != "validated"
                    and not metadata.get("deterministic_evidence_complete")
                )
                or observed_at > cutoff
            ):
                continue
            if identity not in pending:
                retained = dict(signal)
                retained["metadata"] = {**metadata, "retained_from_signal_id": sig_id}
                pending[identity] = retained
        return [pending[key] for key in sorted(pending) if key not in consumed]

    def _include_retained_late_signals(
        self,
        state: DailyRunState,
        horizon: str,
        signals: list[dict[str, Any]],
        health: list[StrategyHealthRecord],
    ) -> tuple[list[dict[str, Any]], list[StrategyHealthRecord]]:
        def identity(signal: Mapping[str, Any]) -> tuple[str, str]:
            strategy = str(signal["strategy"])
            metadata = signal.get("metadata", {})
            return strategy, _resolve_signal_event_key(
                strategy, str(signal["ticker"]), metadata, state.session
            )

        retained: dict[tuple[str, str], dict[str, Any]] = {}
        assert state.epoch_id is not None
        for book in [*state.valid, *state.completed]:
            if book.config.horizon != horizon:
                continue
            for signal in self._pending_late_signals(book, state.session, state.epoch_id):
                retained.setdefault(identity(signal), signal)
        if not retained:
            return signals, health
        combined = [retained[k] for k in sorted(retained)]
        combined.extend(s for s in signals if identity(s) not in retained)
        counts: dict[str, int] = {}
        for strategy, _ in retained:
            counts[strategy] = counts.get(strategy, 0) + 1
        updated_health = [
            replace(r, evidence={**r.evidence, "retained_late_candidates": counts[r.strategy]})
            if r.strategy in counts
            else r
            for r in health
        ]
        return combined, updated_health

    def _persist_horizon_health(
        self, health: list[StrategyHealthRecord], session: date, policy_id: str
    ) -> bool:
        valid = (
            len(health) == len(self._active_strategy_names)
            and {record.strategy for record in health} == self._active_strategy_names
            and all(record.epoch_id == self._epoch_id for record in health)
            and all(record.session == session for record in health)
            and all(record.policy_id == policy_id for record in health)
        )
        if valid:
            for record in health:
                self._metric_store.save_strategy_health(record)
            return True
        if self._epoch_id is None:
            raise RuntimeError("metric epoch must exist before health validation")
        self._metric_store.invalidate_epoch(
            self._epoch_id, session, "unclassified_strategy_silence"
        )
        return False

    def _validate_candidate_identities(self, state: DailyRunState) -> dict[str, Any] | None:
        """Validate candidate signal event_key identity before any candidate-bar I/O."""
        screened_by_horizon: dict[str, dict[tuple[str, str, str], set[str]]] = {}
        for horizon, (signals, _regime, _health) in state.horizon_signals.items():
            h_keys = screened_by_horizon.setdefault(horizon, {})
            for signal in signals:
                ticker = str(signal.get("ticker", "")).strip().upper()
                strategy = str(signal.get("strategy", "")).strip()
                raw_dir = signal.get("direction")
                direction = str(raw_dir).strip() if raw_dir is not None else ""
                if not ticker or not strategy or (direction and direction not in {"long", "short", "neutral"}):
                    return state.fail_candidates("candidate identity is incomplete", degraded=False)
                metadata = signal.get("metadata") if isinstance(signal.get("metadata"), dict) else {}
                try:
                    event_key = _resolve_signal_event_key(
                        strategy, ticker, metadata, state.session
                    )
                except (TypeError, ValueError):
                    return state.fail_candidates("candidate identity is incomplete", degraded=False)
                h_keys.setdefault((strategy, ticker, direction), set()).add(event_key)

        if state.completed and state.epoch_id is not None:
            for book in state.completed:
                h_keys = screened_by_horizon.get(book.config.horizon)
                if not h_keys:
                    continue
                persisted = book.ledger.read_signals(
                    start_session=state.session, end_session=state.session, epoch_id=state.epoch_id
                )
                for row in persisted:
                    key = (row.strategy, row.ticker, row.direction)
                    if key in h_keys and row.event_key not in h_keys[key]:
                        return state.fail_candidates(
                            f"deterministic candidate replay identity conflict: {row.ticker}",
                            degraded=False,
                        )
        return None

    def _partition_horizon_signals(self, state: DailyRunState) -> None:
        """Partition each horizon into timely actionable vs non-actionable signals before Phase 3."""
        cutoff = session_close(state.session)
        cohort_layout = getattr(self.config, "cohort_layout", "matrix")

        for horizon, (signals, regime, health) in list(state.horizon_signals.items()):
            if model_sample_incomplete(signals, health):
                state.model_coverage = {
                    "complete": False,
                    "reason": "model_deadline_exhausted",
                }
            horizon_books = [b for b in self.cohorts if b.config.horizon == horizon]
            book_specs: list[tuple[frozenset[str] | None, bool, bool, PortfolioSizeProfile]] = []
            for book in horizon_books:
                allowed_set = (
                    frozenset(book.config.allowed_strategies)
                    if book.config.allowed_strategies is not None
                    else None
                )
                raw_long_only = book.cohort_config.risk_gate.long_only
                policy_config = PortfolioPolicyConfig.from_size_profile(
                    book.size_profile,
                    book.cohort_config.portfolio_policy,
                    margin_requirement=float(book.executor.cost_model.margin_requirement),
                    force_long_only=True if raw_long_only is None else bool(raw_long_only),
                )
                strip_llm = _should_strip_llm_signal(
                    use_llm=book.config.use_llm,
                    committee_mode=book.config.committee_mode,
                    cohort_layout=cohort_layout,
                )
                book_specs.append(
                    (
                        allowed_set,
                        bool(policy_config.short_eligible),
                        strip_llm,
                        book.size_profile,
                    )
                )

            actionable: list[dict[str, Any]] = []
            non_actionable: list[dict[str, Any]] = []
            for sig in signals:
                ticker = str(sig.get("ticker", "")).strip().upper()
                strategy = str(sig.get("strategy", "")).strip()
                meta = (
                    sig.get("metadata")
                    if isinstance(sig.get("metadata"), Mapping)
                    else {}
                )
                try:
                    obs_at, ev_at = _signal_observation_times(strategy, meta)
                except (TypeError, ValueError):
                    actionable.append(sig)
                    continue
                if (obs_at is not None and obs_at > cutoff) or (
                    ev_at is not None and ev_at > cutoff
                ):
                    non_actionable.append(sig)
                    continue
                if not book_specs:
                    actionable.append(sig)
                    continue
                is_eligible = False
                for allowed_set, short_eligible, strip_llm, size_profile in book_specs:
                    if allowed_set is not None and strategy not in allowed_set:
                        continue
                    view = _project_signal_for_view(sig, strip_llm_signal=strip_llm)
                    if view.get("journal_only", False):
                        continue
                    view_dir = str(view.get("direction", "")).strip()
                    if view_dir not in {"long", "short"}:
                        continue
                    if view_dir == "short" and not short_eligible:
                        continue
                    if not _commodity_signal_eligible(strategy, ticker, size_profile):
                        continue
                    is_eligible = True
                    break
                if is_eligible:
                    actionable.append(sig)
                else:
                    non_actionable.append(sig)

            state.horizon_signals[horizon] = (actionable, regime, health)
            state.horizon_non_actionable.setdefault(horizon, []).extend(non_actionable)

        state.signals_partitioned = True

    def _load_prior_evaluated_events(
        self,
        state: DailyRunState,
        *,
        epoch_id: str | None = None,
        books: Iterable[CohortBook] | None = None,
    ) -> None:
        """Load prior-session evaluated (event_key, strategy) sets once per session."""
        resolved_epoch = epoch_id if epoch_id is not None else state.epoch_id
        prior_any: dict[str, set[tuple[str, str]]] = {}
        prior_timely: dict[str, set[tuple[str, str]]] = {}
        if resolved_epoch is None:
            state.prior_any_by_policy = prior_any
            state.prior_timely_by_policy = prior_timely
            return

        books_list = list(books) if books is not None else list(getattr(self, "cohorts", ()))
        conn: sqlite3.Connection | None = None
        for book in books_list:
            candidate_conn = getattr(book.ledger, "connection", None)
            if isinstance(candidate_conn, sqlite3.Connection):
                conn = candidate_conn
                break

        if conn is not None:
            session_iso = state.session.isoformat()
            for r_pid, r_ek, r_strat, r_ctx_json in conn.execute(
                """SELECT s.policy_id, s.event_key, s.strategy,
                          CASE WHEN c.payload_json IS NOT NULL
                                AND (c.payload_json LIKE '%"cutoff-late"%'
                                     OR json_valid(c.payload_json) = 0)
                               THEN c.payload_json
                               ELSE NULL
                          END
                   FROM signals s
                   LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                   WHERE s.epoch_id = ? AND s.reference_session < ?""",
                (resolved_epoch, session_iso),
            ).fetchall():
                pid = str(r_pid)
                key = (str(r_ek), str(r_strat))
                prior_any.setdefault(pid, set()).add(key)
                if r_ctx_json is None:
                    prior_timely.setdefault(pid, set()).add(key)
                else:
                    _, jrn = _unpack_signal_context(r_ctx_json)
                    if jrn is None or jrn.get("status", "timely") != "cutoff-late":
                        prior_timely.setdefault(pid, set()).add(key)
        else:
            seen_pids: set[str] = set()
            for book in books_list:
                pid = book.policy_id
                if pid is None or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                reader = getattr(book.ledger, "read_signal_observations", None)
                if not callable(reader):
                    continue
                for row, _ctx, jrn in reader(
                    end_session=state.session, epoch_id=resolved_epoch, policy_id=pid
                ):
                    row_session = (
                        date.fromisoformat(row.reference_session)
                        if isinstance(row.reference_session, str)
                        else row.reference_session
                    )
                    if row_session < state.session:
                        key = (str(row.event_key), str(row.strategy))
                        prior_any.setdefault(pid, set()).add(key)
                        if jrn is None or jrn.get("status", "timely") != "cutoff-late":
                            prior_timely.setdefault(pid, set()).add(key)

        state.prior_any_by_policy = prior_any
        state.prior_timely_by_policy = prior_timely

    def _build_earnings_liquidity_prefilter(
        self,
        state: DailyRunState,
    ) -> Callable[[Sequence[str]], dict[str, str] | None] | None:
        """Build a single-call SIP liquidity prefilter for upstream Finnhub news budgeting."""
        if (
            "earnings_call" not in self._active_strategy_names
            or "earnings_call" in self._disabled_strategies
        ):
            return None
        fetch_fn = getattr(self._price_source, "fetch_liquidity_metrics", None)
        if not callable(fetch_fn):
            return None

        def _prefilter(tickers: Sequence[str]) -> dict[str, str]:
            symbols = sorted({str(tk).strip().upper() for tk in tickers if str(tk).strip()})
            if not symbols:
                return {}
            cap = time.monotonic() + 60.0
            raw_deadline = current_provider_deadline("finnhub")
            alpaca_deadline = (
                min(raw_deadline, cap)
                if raw_deadline is not None and math.isfinite(raw_deadline)
                else cap
            )
            try:
                with provider_budget("alpaca", alpaca_deadline):
                    res = fetch_fn(
                        symbols,
                        state.session,
                        lookback_sessions=20,
                        now=state.processed_at,
                    )
            except Exception as exc:
                logger.warning(
                    "Alpaca SIP upstream liquidity prefilter error (%s) on %s; "
                    "deferring tradability validation to Phase 3A",
                    type(exc).__name__,
                    state.trading_date,
                )
                return {}
            if not isinstance(res, LiquidityCheckResult):
                return {}
            if res.provider_outage:
                logger.warning(
                    "Alpaca SIP liquidity pre-filter encountered provider outage on %s; "
                    "deferring tradability validation to Phase 3A",
                    state.trading_date,
                )
                return {}
            try:
                return {
                    str(tk).strip().upper(): "illiquid_or_untradable"
                    for tk, metrics in res.metrics.items()
                    if not metrics.passes_liquidity_gate()
                }
            except Exception as exc:
                logger.warning(
                    "Alpaca SIP liquidity gate evaluation error (%s) on %s; "
                    "deferring tradability validation to Phase 3A",
                    type(exc).__name__,
                    state.trading_date,
                )
                return {}

        return _prefilter

    def _prefilter_earnings_liquidity(
        self,
        state: DailyRunState,
        prior_earnings_event_keys: Collection[str],
    ) -> None:
        """Batch-check 20-session SIP liquidity/tradability for fresh earnings symbols."""
        if (
            "earnings_call" not in self._active_strategy_names
            or "earnings_call" in self._disabled_strategies
        ):
            state.earnings_liquidity_exclusions = None
            return
        finnhub = (
            state.shared_data.get("finnhub")
            if isinstance(state.shared_data, Mapping)
            else None
        )
        if not isinstance(finnhub, Mapping):
            state.earnings_liquidity_exclusions = {}
            return
        precomputed = finnhub.get("earnings_liquidity_exclusions")
        if isinstance(precomputed, Mapping):
            state.earnings_liquidity_exclusions = {
                str(tk).strip().upper(): str(reason)
                for tk, reason in precomputed.items()
                if str(tk).strip()
            }
            return

        blocked = {
            str(tk).strip().upper()
            for tk in self.config.blocked_tickers
            if str(tk).strip()
        }
        prior_set = {str(k) for k in prior_earnings_event_keys if k}
        tickers: set[str] = set()
        for key in ("transcripts", "earnings_calendar", "earnings"):
            entries = finnhub.get(key)
            if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes, Mapping)):
                continue
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                sym = str(entry.get("symbol") or "").strip().upper()
                if not sym or sym in blocked:
                    continue
                yr = entry.get("year")
                qtr = entry.get("quarter")
                if prior_set and yr not in (None, "") and qtr not in (None, ""):
                    try:
                        ek = canonical_event_key(
                            "earnings_call",
                            sym,
                            {"year": yr, "quarter": qtr},
                            state.session,
                        )
                        if ek in prior_set:
                            continue
                    except ValueError:
                        pass
                tickers.add(sym)

        if not tickers:
            state.earnings_liquidity_exclusions = {}
            return

        fetch_fn = getattr(self._price_source, "fetch_liquidity_metrics", None)
        if not callable(fetch_fn):
            state.earnings_liquidity_exclusions = None
            return

        try:
            res = fetch_fn(
                sorted(tickers),
                state.session,
                lookback_sessions=20,
                now=state.processed_at,
            )
        except Exception as exc:
            logger.warning(
                "Alpaca SIP liquidity pre-filter error (%s) on %s; "
                "deferring tradability validation to Phase 3A",
                type(exc).__name__,
                state.trading_date,
            )
            state.earnings_liquidity_exclusions = {}
            return
        if not isinstance(res, LiquidityCheckResult):
            state.earnings_liquidity_exclusions = None
            return
        if res.provider_outage:
            logger.warning(
                "Alpaca SIP liquidity pre-filter encountered provider outage on %s; "
                "deferring tradability validation to Phase 3A",
                state.trading_date,
            )
            state.earnings_liquidity_exclusions = {}
            return
        state.earnings_liquidity_exclusions = {
            str(tk).strip().upper(): "illiquid_or_untradable"
            for tk, metrics in res.metrics.items()
            if not metrics.passes_liquidity_gate()
        }

    def _prefetch_govt_market_caps(
        self,
        state: DailyRunState,
        prior_govt_event_keys: Collection[str],
    ) -> dict[str, Any]:
        """Prefetch causal market caps once for fresh verified USASpending tickers before screening."""
        if (
            "govt_contracts" not in self._active_strategy_names
            or "govt_contracts" in self._disabled_strategies
        ):
            return {}
        usa_cfg = self.config.usaspending
        if usa_cfg.scoring_mode != "cap_normalized":
            return {}
        if not isinstance(state.shared_data, dict):
            return {}
        if state.shared_data.get("market_caps") is not None:
            return {}
        if _provider_errors(state.shared_data, ("usaspending",)):
            return {}

        from tradingagents.strategies.experiments._common import parse_utc_timestamp
        from tradingagents.strategies.modules.govt_contracts import (
            CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT,
            _resolve_crosswalk,
            resolve_govt_contract_issuer,
        )

        min_award_amount = (
            float(usa_cfg.min_award_amount)
            if usa_cfg.min_award_amount is not None
            else CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT
        )
        blocked = {
            str(tk).strip().upper()
            for tk in self.config.blocked_tickers
            if str(tk).strip()
        }
        prior_set = {str(k) for k in prior_govt_event_keys if k}
        govt_tickers_set: set[str] = set()
        try:
            usaspending = state.shared_data.get("usaspending", {})
            contracts = usaspending.get("data", {}).get("contracts", [])
            if not isinstance(contracts, Iterable) or isinstance(
                contracts, (str, bytes, Mapping)
            ):
                return {}
            contracts_list = list(contracts)
            if contracts_list:
                crosswalk = _resolve_crosswalk(
                    usa_cfg.crosswalk_path,
                    usa_cfg.crosswalk_sha256,
                )
                recent = (state.session - timedelta(days=30)).isoformat()
                for contract in contracts_list:
                    if not isinstance(contract, Mapping):
                        return {}
                    amount = contract.get("amount", 0) or 0
                    award_id = contract.get("award_id", "")
                    base_date = contract.get("base_obligation_date", "")
                    try:
                        raw_observed = contract.get("observed_at")
                        parse_utc_timestamp(raw_observed, field_name="observed_at")
                        valid = (
                            isinstance(raw_observed, str)
                            and contract.get("award_scope") == "new_awards_only"
                            and contract.get("amount_basis")
                            == "cumulative_award_obligations"
                            and bool(contract.get("award_key"))
                            and recent
                            <= date.fromisoformat(base_date).isoformat()
                            <= state.trading_date
                            and not isinstance(amount, bool)
                            and isinstance(amount, (int, float))
                            and math.isfinite(amount)
                        )
                    except (ValueError, TypeError):
                        valid = False
                    if not valid or not award_id or amount < min_award_amount:
                        continue
                    attribution = resolve_govt_contract_issuer(
                        contract, crosswalk=crosswalk
                    )
                    if not attribution.get("verified"):
                        continue
                    ticker = str(attribution.get("ticker") or "").strip().upper()
                    if not ticker or ticker in blocked:
                        continue
                    if prior_set:
                        ek = canonical_event_key(
                            "govt_contracts",
                            ticker,
                            {
                                "source": "usaspending",
                                "award_key": contract["award_key"],
                                "award_id": award_id,
                            },
                            state.session,
                        )
                        if ek in prior_set:
                            continue
                    govt_tickers_set.add(ticker)
        except Exception:
            return {}

        govt_tickers = sorted(govt_tickers_set)
        if not govt_tickers:
            state.shared_data["market_caps"] = {}
            return {}

        pre_enrichment: dict[str, Any] = {}
        profile_errors: dict[str, Any] = {}
        source = (
            self.data_acquisition.registry.get("enrichment")
            or self.data_acquisition.registry.get("openbb")
        )
        if source is not None and source.is_available():
            try:
                if state.model_deadline is not None:
                    with provider_budget("enrichment", state.model_deadline):
                        batch = source.fetch_profiles(govt_tickers)
                else:
                    batch = source.fetch_profiles(govt_tickers)
                if isinstance(batch, Mapping):
                    if isinstance(batch.get("profiles"), Mapping):
                        state.prefetched_profiles.update(batch["profiles"])
                        pre_enrichment["profiles"] = dict(batch["profiles"])
                    if isinstance(batch.get("errors"), Mapping) and batch["errors"]:
                        state.prefetched_profile_errors.update(batch["errors"])
                        profile_errors.update(batch["errors"])
            except Exception as exc:
                reason = (
                    exc.reason_code
                    if isinstance(exc, SourceFetchError)
                    else "provider_error"
                )
                err_map = {
                    t: {"status": "unavailable", "reason_code": reason}
                    for t in govt_tickers
                }
                state.prefetched_profile_errors.update(err_map)
                profile_errors.update(err_map)

        observed_date = exchange_date(state.processed_at).isoformat()
        state.shared_data["market_caps"] = _causal_market_caps_from_enrichment(
            pre_enrichment, observed_date=observed_date
        )
        return profile_errors

    def _run_horizon_screening(self, state: DailyRunState) -> dict[str, Any] | None:
        self._load_prior_evaluated_events(state)
        all_policy_ids = {b.policy_id for b in getattr(self, "cohorts", ())}
        prior_earnings_event_keys = _intersect_prior_event_keys(
            state.prior_timely_by_policy, all_policy_ids, "earnings_call"
        )
        lookback_start = (
            datetime.strptime(state.trading_date, "%Y-%m-%d") - timedelta(days=90)
        ).strftime("%Y-%m-%d")
        fetch_kwargs: dict[str, Any] = {"needed_sources": self._needed_sources()}
        if _accepts_kwarg(
            self.data_acquisition.fetch_all_data, "prior_earnings_event_keys"
        ):
            fetch_kwargs["prior_earnings_event_keys"] = prior_earnings_event_keys
        if _accepts_kwarg(
            self.data_acquisition.fetch_all_data, "earnings_liquidity_prefilter"
        ):
            prefilter_fn = self._build_earnings_liquidity_prefilter(state)
            if prefilter_fn is not None:
                fetch_kwargs["earnings_liquidity_prefilter"] = prefilter_fn
        if _accepts_kwarg(
            self.data_acquisition.fetch_all_data, "blocked_tickers"
        ):
            fetch_kwargs["blocked_tickers"] = self.config.blocked_tickers
        state.shared_data = self.data_acquisition.fetch_all_data(
            lookback_start, state.trading_date, **fetch_kwargs
        )
        if not isinstance(state.shared_data, dict):
            return state.fail_candidates("shared_source_bundle_invalid")
        yf_inputs = state.shared_data.get("yfinance")
        shared_prices = yf_inputs.get("prices", {}) if isinstance(yf_inputs, dict) else {}
        if isinstance(shared_prices, dict):
            self.data_acquisition.price_cache.update(shared_prices)

        self._prefilter_earnings_liquidity(state, prior_earnings_event_keys)

        logger.info("Shared data fetched: %s", list(state.shared_data.keys()))
        allowance = model_phase_budget_seconds(self.config)
        outer_deadline = current_model_deadline()
        state.model_deadline = min(
            time.monotonic() + allowance,
            state.model_deadline if state.model_deadline is not None else float("inf"),
            outer_deadline if outer_deadline is not None else float("inf"),
        )

        prior_govt_event_keys = _intersect_prior_event_keys(
            state.prior_timely_by_policy, all_policy_ids, "govt_contracts"
        )
        govt_profile_errors = self._prefetch_govt_market_caps(
            state, prior_govt_event_keys
        )

        horizons = tuple(sorted({b.config.horizon for b in state.valid}))
        screen_kwargs: dict[str, Any] = {}
        if _accepts_kwarg(self._screen_for_horizon, "prior_timely_by_policy"):
            screen_kwargs["prior_timely_by_policy"] = state.prior_timely_by_policy
        if _accepts_kwarg(self._screen_for_horizon, "earnings_liquidity_exclusions"):
            screen_kwargs["earnings_liquidity_exclusions"] = (
                state.earnings_liquidity_exclusions
            )
        if _accepts_kwarg(self._screen_for_horizon, "govt_profile_errors"):
            screen_kwargs["govt_profile_errors"] = govt_profile_errors
        with response_memo_scope():
            for horizon in horizons:
                with model_budget(state.model_deadline):
                    signals, regime, health = self._screen_for_horizon(
                        state.shared_data, state.trading_date, horizon, **screen_kwargs
                    )
                state.horizon_signals[horizon] = (signals, regime, health)

        for horizon in horizons:
            signals, regime, health = state.horizon_signals[horizon]
            try:
                signals, health = self._include_retained_late_signals(
                    state, horizon, signals, health
                )
            except (KeyError, TypeError, ValueError):
                logger.error(
                    "Retained candidate evidence invalid for %s/%s", state.trading_date, horizon
                )
                return state.fail_candidates("retained_candidate_evidence_invalid")
            state.horizon_signals[horizon] = (signals, regime, health)
            logger.info("Horizon %s: %d signals", horizon, len(signals))

        combined = [s for sigs, _, _ in state.horizon_signals.values() for s in sigs]
        phase_health = [r for _, _, h in state.horizon_signals.values() for r in h]
        if model_sample_incomplete(combined, phase_health):
            state.model_coverage = {"complete": False, "reason": "model_deadline_exhausted"}
            for horizon, (signals, regime, health) in state.horizon_signals.items():
                _, health = hold_incomplete_model_sample(combined, health, incomplete=True)
                state.horizon_signals[horizon] = (signals, regime, health)

        for horizon, (_signals, _regime, health) in sorted(state.horizon_signals.items()):
            try:
                ok = self._persist_horizon_health(
                    health, state.session, self._policy_id_for_horizon(horizon)
                )
            except ValueError as error:
                if "immutable health_id" in str(error):
                    tickers = sorted(
                        {
                            str(s.get("ticker", "")).strip().upper()
                            for sigs, _, _ in state.horizon_signals.values()
                            for s in sigs
                            if str(s.get("ticker", "")).strip()
                        }
                    )
                    suffix = f": {','.join(tickers)}" if tickers else ""
                    return state.fail_candidates(
                        f"deterministic candidate replay identity conflict{suffix}",
                        degraded=False,
                    )
                raise
            if not ok:
                state.assign_failures(state.valid, "unclassified_strategy_silence")
                return self._finalize_results(state, state.results)

        identity_failure = self._validate_candidate_identities(state)
        if identity_failure is not None:
            return identity_failure

        self._partition_horizon_signals(state)

        try:
            for book in [*state.valid, *state.completed]:
                name = book.config.name
                cohort_bundle = (
                    state.bundle.for_tickers(state.cohort_scopes[name])
                    if state.bundle is not None and name in state.cohort_scopes
                    else state.bundle
                )
                bars = (
                    book.executor.validated_execution_reference_bars(
                        state.session, state.epoch_id, cohort_bundle
                    )
                    if cohort_bundle is not None
                    else book.executor.validated_execution_reference_bars(
                        state.session, state.epoch_id
                    )
                )
                for ticker, bar in bars.items():
                    existing = state.governed_reference_bars.get(ticker)
                    if existing is not None and existing != bar:
                        raise ValueError(
                            f"conflicting governed execution bar for {ticker}/{state.session}"
                        )
                    state.governed_reference_bars[ticker] = bar
        except Exception as error:
            _log_boundary_failure("governed_reference_bars", state.session, error)
            raise
        return None

    # ------------------------------------------------------------------
    # Phase 3: Candidate reference bars & volatility validation
    # ------------------------------------------------------------------

    def _affected_cohorts_for_ticker(self, state: DailyRunState, ticker: str) -> list[str]:
        horizons = {
            h
            for h, (sigs, _, _) in state.horizon_signals.items()
            if any(str(s.get("ticker", "")).strip().upper() == ticker for s in sigs)
        }
        cohorts = sorted(b.config.name for b in self.cohorts if b.config.horizon in horizons)
        return cohorts or sorted(b.config.name for b in self.cohorts)

    def _record_skipped_candidate(
        self,
        state: DailyRunState,
        *,
        dependency_kind: str,
        ticker: str,
        reason_code: str,
        detail: str = "",
        severity: CandidateIssueSeverity = "provider_outage",
    ) -> None:
        issue = self._metric_store.record_candidate_input_issue(
            epoch_id=state.epoch_id,
            session=state.session,
            dependency_kind=dependency_kind,
            ticker=ticker,
            reason_code=reason_code,
            detail=detail,
            severity=severity,
        )
        ref = _issue_reference(issue, self._affected_cohorts_for_ticker(state, ticker))
        if not any(r["issue_id"] == ref["issue_id"] for r in state.candidate_issue_references):
            state.candidate_issue_references.append(ref)

    def _reuse_persisted_candidate_bars(
        self, state: DailyRunState, candidate_only: set[str]
    ) -> set[str]:
        """On partial replay, reuse persisted reference_bar issues and raw marks without I/O."""
        unresolved = set(candidate_only)
        if not state.completed or state.epoch_id is None:
            return unresolved
        for issue in self._metric_store.read_session_candidate_input_issues(
            state.epoch_id, state.session
        ):
            if issue.dependency_kind == "reference_bar" and issue.ticker in unresolved:
                state.quarantined_tickers.add(issue.ticker)
                ref = _issue_reference(issue, self._affected_cohorts_for_ticker(state, issue.ticker))
                if not any(r["issue_id"] == ref["issue_id"] for r in state.candidate_issue_references):
                    state.candidate_issue_references.append(ref)
                unresolved.discard(issue.ticker)
        if not unresolved:
            return unresolved
        for ticker in sorted(unresolved):
            cached_bar = self._resolved_candidate_bars.get((state.epoch_id, state.session, ticker))
            if cached_bar is not None:
                state.candidate_reference_bars[ticker] = cached_bar
                unresolved.discard(ticker)
        return unresolved

    def _run_candidate_reference_validation(self, state: DailyRunState) -> dict[str, Any] | None:
        # Detect stored candidate-vs-governed classification conflicts BEFORE subtracting governed tickers,
        # and fail closed cleanly if any persisted candidate_input_issues row was tampered with.
        try:
            if state.completed and state.epoch_id is not None:
                for issue in self._metric_store.read_session_candidate_input_issues(
                    state.epoch_id, state.session
                ):
                    if (
                        issue.dependency_kind == "reference_bar"
                        and issue.ticker in state.governed_reference_bars
                    ):
                        return state.fail_candidates(
                            f"candidate/governed classification conflict: {issue.ticker}",
                            degraded=False,
                        )
                for eid, sess, tk in list(self._resolved_candidate_bars):
                    if (
                        eid == state.epoch_id
                        and sess == state.session
                        and tk in state.governed_reference_bars
                    ):
                        return state.fail_candidates(
                            f"candidate/governed classification conflict: {tk}",
                            degraded=False,
                        )
        except Exception as error:
            _log_boundary_failure("candidate_reference_resolution", state.session, error)
            return state.fail_candidates("candidate reference-bar validation failed", degraded=True)

        signals = [s for sigs, _, _ in state.horizon_signals.values() for s in sigs]
        signal_tickers = {
            str(s.get("ticker", "")).strip().upper()
            for s in signals
            if str(s.get("ticker", "")).strip()
        }
        candidate_only = signal_tickers - set(state.governed_reference_bars)
        if not candidate_only:
            return None

        try:
            unresolved = self._reuse_persisted_candidate_bars(state, candidate_only)
        except Exception as error:
            _log_boundary_failure("candidate_reference_resolution", state.session, error)
            return state.fail_candidates("candidate reference-bar validation failed", degraded=True)
        if not unresolved:
            if state.quarantined_tickers:
                state.horizon_signals = filter_horizon_signals(
                    state.horizon_signals, state.quarantined_tickers
                )
            state.candidate_bar_quarantines = sorted(state.quarantined_tickers)
            return None

        max_age = timedelta(hours=float(self.config.paper_ledger.bar_max_age_hours))
        try:
            resolver = getattr(self._price_source, "resolve_candidate_daily_bars", None)
            if callable(resolver):
                resolution = resolver(
                    sorted(unresolved), state.session, state.processed_at, max_age
                )
            else:
                strict = ensure_reference_bars(
                    self._price_source, unresolved, state.session, state.processed_at, max_age
                )
                resolution = CandidateBarResolution(
                    bars={(t, state.session): bar for t, bar in strict.items()},
                    attempts=tuple(
                        CandidateBarAttempt(
                            t,
                            state.session,
                            1,
                            bar.source,
                            bar.fetched_at,
                            bar.open,
                            bar.high,
                            bar.low,
                            bar.close,
                            None,
                        )
                        for t, bar in sorted(strict.items())
                    ),
                    recovered_tickers=frozenset(),
                    quarantined_tickers=frozenset(),
                )
            attempts_by_ticker: dict[str, CandidateBarAttempt] = {}
            for attempt in resolution.attempts:
                attempts_by_ticker[attempt.ticker] = attempt
            bar_tickers: set[str] = set()
            for (ticker, bar_session), bar in resolution.bars.items():
                if ticker in state.governed_reference_bars:
                    return state.fail_candidates(
                        f"candidate/governed classification conflict: {ticker}",
                        degraded=False,
                    )
                if (
                    bar_session != state.session
                    or bar.ticker != ticker
                    or bar.session != state.session
                    or ticker not in unresolved
                ):
                    raise ValueError(f"unexpected candidate bar for {ticker}/{bar_session}")
                final_attempt = attempts_by_ticker.get(ticker)
                if (
                    final_attempt is None
                    or final_attempt.validation_error is not None
                    or final_attempt.ticker != bar.ticker
                    or final_attempt.session != bar.session
                    or final_attempt.source != bar.source
                    or final_attempt.fetched_at != bar.fetched_at
                    or final_attempt.open != bar.open
                    or final_attempt.high != bar.high
                    or final_attempt.low != bar.low
                    or final_attempt.close != bar.close
                ):
                    raise ValueError(
                        f"candidate bar does not match final successful attempt for {ticker}"
                    )
                bar_tickers.add(ticker)

            quarantined = set(resolution.quarantined_tickers)
            if (
                (bar_tickers & quarantined)
                or not (quarantined <= unresolved)
                or (bar_tickers | quarantined) != unresolved
            ):
                raise ValueError("contradictory candidate bar resolution")
            for ticker in sorted(quarantined):
                final_attempt = attempts_by_ticker.get(ticker)
                if final_attempt is None or final_attempt.validation_error is None:
                    raise ValueError(f"quarantined candidate missing failed attempt for {ticker}")

            for (ticker, _bar_session), bar in resolution.bars.items():
                state.candidate_reference_bars[ticker] = bar
                if state.epoch_id is not None:
                    self._resolved_candidate_bars[(state.epoch_id, state.session, ticker)] = bar

            local_failures = getattr(resolution, "local_failures", None) or {}
            has_sip_peer = bool(resolution.bars) or bool(state.governed_reference_bars)
            for ticker in sorted(quarantined):
                state.quarantined_tickers.add(ticker)
                attempt = attempts_by_ticker.get(ticker)
                err_text = str(attempt.validation_error or "") if attempt else ""
                local_reason = local_failures.get(ticker)
                if local_reason in {"missing_data", "stale_data"} and has_sip_peer:
                    reason_code = local_reason
                    detail = f"local_proven:{local_reason}"
                    severity: CandidateIssueSeverity = "isolated"
                elif local_reason in _CANDIDATE_REASON_CODES:
                    reason_code = local_reason
                    detail = f"local_proven:{local_reason}"
                    severity = "provider_outage"
                else:
                    if err_text.startswith("missing "):
                        reason_code = "missing_data"
                    elif err_text.startswith("provider_error "):
                        reason_code = "provider_error"
                    elif err_text.startswith(("stale ", "pre-close ")):
                        reason_code = "stale_data"
                    else:
                        reason_code = "invalid_data"
                    detail = err_text
                    severity = "provider_outage"
                self._record_skipped_candidate(
                    state,
                    dependency_kind="reference_bar",
                    ticker=ticker,
                    reason_code=reason_code,
                    detail=detail,
                    severity=severity,
                )
        except Exception as error:
            _log_boundary_failure("candidate_reference_resolution", state.session, error)
            return state.fail_candidates("candidate reference-bar validation failed", degraded=True)

        if state.quarantined_tickers:
            state.horizon_signals = filter_horizon_signals(
                state.horizon_signals, state.quarantined_tickers
            )
        state.candidate_bar_quarantines = sorted(state.quarantined_tickers)
        return None

    def _run_candidate_volatility_validation(self, state: DailyRunState) -> dict[str, Any] | None:
        price_cache = self.data_acquisition.price_cache
        signals = [s for sigs, _, _ in state.horizon_signals.values() for s in sigs]
        candidate_tickers = {
            str(s.get("ticker", "")).strip().upper()
            for s in signals
            if str(s.get("ticker", "")).strip()
        }
        governed_tickers = set(state.governed_reference_bars)
        lookback = int(self.config.portfolio_policy.volatility_lookback_sessions)
        floor = float(self.config.portfolio_policy.annualized_volatility_floor)
        descending = [previous_session(state.session)]
        for _ in range(lookback):
            descending.append(previous_session(descending[-1]))
        expected_sessions = tuple(reversed(descending))
        buffer_days = max(120, 2 * lookback)
        volatility_start = min(
            (datetime.strptime(state.trading_date, "%Y-%m-%d") - timedelta(days=buffer_days)).date(),
            expected_sessions[0],
        ).isoformat()

        try:
            for book in self.cohorts:
                governed_tickers.update(
                    str(r["ticker"]).strip().upper()
                    for r in book.ledger.policy_open_lot_projection(state.session)
                )
                governed_tickers.update(
                    str(r["ticker"]).strip().upper()
                    for r in book.ledger.policy_pending_entry_projection()
                )
            candidate_tickers -= governed_tickers

            governed_refetch = _invalid_volatility_tickers(
                price_cache,
                governed_tickers,
                lookback=lookback,
                floor=floor,
                expected_sessions=expected_sessions,
            )
            if governed_refetch:
                for tk in governed_refetch:
                    price_cache.pop(tk, None)
                self.data_acquisition.fetch_missing_prices(
                    governed_refetch, volatility_start, state.trading_date, strict=True
                )
            governed_evidence = build_annualized_volatility_evidence(
                price_cache,
                governed_tickers,
                lookback_sessions=lookback,
                floor=floor,
                expected_sessions=expected_sessions,
            )

            candidate_refetch = _invalid_volatility_tickers(
                price_cache,
                candidate_tickers,
                lookback=lookback,
                floor=floor,
                expected_sessions=expected_sessions,
            )
            yf_payload = (
                state.shared_data.get("yfinance")
                if isinstance(state.shared_data, Mapping)
                else None
            )
            known_failed_core = (
                {
                    str(tk).strip().upper()
                    for tk in (yf_payload.get("prices_failed_tickers") or ())
                    if str(tk).strip()
                }
                if isinstance(yf_payload, Mapping)
                and not _has_yfinance_price_outage(yf_payload)
                else set()
            )
            refetch_fn = self.data_acquisition.fetch_missing_prices
            accepts_canary = _accepts_kwarg(refetch_fn, "canary_ticker")
            canary_ticker: str | None = None
            if accepts_canary and not _has_yfinance_price_outage(yf_payload):
                invalid_set = set(candidate_refetch) | known_failed_core
                canary_order: list[str] = []
                if "SPY" in price_cache and "SPY" not in invalid_set:
                    canary_order.append("SPY")
                canary_order.extend(
                    sorted(set(price_cache) - candidate_tickers - invalid_set - {"SPY"})
                )
                canary_order.extend(
                    sorted((set(price_cache) & candidate_tickers) - invalid_set - {"SPY"})
                )
                for peer in canary_order:
                    if not _invalid_volatility_tickers(
                        price_cache,
                        [peer],
                        lookback=lookback,
                        floor=floor,
                        expected_sessions=expected_sessions,
                    ):
                        canary_ticker = peer
                        break

            fetch_errors: dict[str, str] = {}
            for ticker in candidate_refetch:
                price_cache.pop(ticker, None)
                try:
                    if accepts_canary and canary_ticker is not None and canary_ticker != ticker:
                        refetch_fn(
                            [ticker],
                            volatility_start,
                            state.trading_date,
                            strict=True,
                            canary_ticker=canary_ticker,
                        )
                    else:
                        refetch_fn(
                            [ticker], volatility_start, state.trading_date, strict=True
                        )
                except SourceFetchError as exc:
                    failed_ops = getattr(exc, "failed_operations", None) or {}
                    if exc.reason_code == "invalid_response" and (
                        failed_ops.get(ticker) == "invalid_response"
                        or ticker in known_failed_core
                    ):
                        fetch_errors[ticker] = "invalid_response"
                    else:
                        raise

            still_invalid = set(
                _invalid_volatility_tickers(
                    price_cache,
                    set(candidate_refetch) - set(fetch_errors),
                    lookback=lookback,
                    floor=floor,
                    expected_sessions=expected_sessions,
                )
            )
            to_quarantine = sorted(set(fetch_errors) | still_invalid)
            if to_quarantine:
                if _has_yfinance_price_outage(yf_payload):
                    raise RuntimeError("yahoo provider outage")
                peer_candidates = sorted(
                    set(price_cache) - set(to_quarantine) - known_failed_core
                )
                has_healthy_peer = any(
                    not _invalid_volatility_tickers(
                        price_cache,
                        [peer],
                        lookback=lookback,
                        floor=floor,
                        expected_sessions=expected_sessions,
                    )
                    for peer in peer_candidates
                )
                if not has_healthy_peer:
                    raise RuntimeError("unproven candidate volatility miss without healthy peer")

            for ticker in to_quarantine:
                reason = (
                    "invalid_data"
                    if fetch_errors.get(ticker) == "invalid_response"
                    else _classify_volatility_reason(price_cache, ticker, expected_sessions)
                )
                self._record_skipped_candidate(
                    state,
                    dependency_kind="volatility_history",
                    ticker=ticker,
                    reason_code=reason,
                    severity="isolated",
                )
                state.volatility_quarantines.add(ticker)

            candidate_evidence = build_annualized_volatility_evidence(
                price_cache,
                candidate_tickers - state.volatility_quarantines,
                lookback_sessions=lookback,
                floor=floor,
                expected_sessions=expected_sessions,
            )
            state.shared_volatility_evidence = {**governed_evidence, **candidate_evidence}
        except Exception as error:
            _log_boundary_failure("staging_volatility", state.session, error)
            reason_code = (
                error.reason_code
                if isinstance(error, SourceFetchError)
                else ("invalid_data" if isinstance(error, ValueError) else "provider_error")
            )
            state.assign_failures(
                state.valid,
                f"shared staging volatility evidence failed: {reason_code}",
                degraded=has_blocking_candidate_issues(state.candidate_issue_references),
                execution_valid=True,
                staging_valid=False,
                candidate_bar_quarantines=state.candidate_bar_quarantines,
            )
            return self._finalize_results(state, state.results)

        if state.volatility_quarantines:
            state.horizon_signals = filter_horizon_signals(
                state.horizon_signals, state.volatility_quarantines
            )
            for ticker in state.volatility_quarantines:
                state.candidate_reference_bars.pop(ticker, None)
        return None

    # ------------------------------------------------------------------
    # Phase 4: Enrichment, 1-committee-per-horizon, & per-cohort staging
    # ------------------------------------------------------------------

    def _fetch_enrichment(
        self,
        signals: list[dict[str, Any]],
        *,
        observed_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Fetch optional Tier-2 enrichment (profiles, short interest, Ken French, opt-in PM)."""
        tickers = sorted({str(s.get("ticker", "")) for s in signals if s.get("ticker")})
        enrichment: dict[str, Any] = {}
        if not tickers:
            return enrichment
        source = (
            self.data_acquisition.registry.get("enrichment")
            or self.data_acquisition.registry.get("openbb")
        )
        errors: dict[str, Any] = {}
        if source is not None and source.is_available():
            prefetched = self._prefetched_profiles or {}
            prefetched_errs = self._prefetched_profile_errors or {}
            profiles_out = {t: prefetched[t] for t in tickers if t in prefetched}
            profile_errs: dict[str, Any] = {
                t: prefetched_errs[t] for t in tickers if t in prefetched_errs
            }
            missing_profiles = [
                t for t in tickers if t not in prefetched and t not in prefetched_errs
            ]
            if missing_profiles:
                try:
                    profile_batch = source.fetch_profiles(missing_profiles)
                    if profile_batch.get("profiles"):
                        profiles_out.update(profile_batch["profiles"])
                    if profile_batch.get("errors"):
                        profile_errs.update(profile_batch["errors"])
                except Exception as exc:
                    errors["yfinance_profile"] = {"status": "unavailable", "error": str(exc)}
            if profiles_out:
                enrichment["profiles"] = profiles_out
            if profile_errs and "yfinance_profile" not in errors:
                errors["yfinance_profile"] = profile_errs

            try:
                short_batch = source.fetch_short_interest(tickers)
                if short_batch.get("short_interest"):
                    enrichment["short_interest"] = short_batch["short_interest"]
                if short_batch.get("errors"):
                    errors["finra_short_interest"] = short_batch["errors"]
            except Exception as exc:
                errors["finra_short_interest"] = {"status": "unavailable", "error": str(exc)}

            try:
                factors = source.fetch({"method": "factors_fama_french"})
                if isinstance(factors, dict) and "error" not in factors:
                    enrichment["factors"] = factors.get("factors", {})
                else:
                    errors["ken_french"] = factors
            except Exception as exc:
                errors["ken_french"] = {"status": "unavailable", "error": str(exc)}

        if bool(getattr(self.config, "prediction_market_enrichment", False)):
            pm_source = self.data_acquisition.registry.get("prediction_markets")
            if pm_source is not None and pm_source.is_available():
                try:
                    obs_dt = observed_at if observed_at is not None else self._active_processed_at
                    pm_params: dict[str, Any] = {"method": "enrichment", "tickers": tickers}
                    if obs_dt is not None:
                        pm_params["observed_at"] = format_utc_iso(obs_dt)
                    pm_deadline = current_provider_deadline("enrichment")
                    if pm_deadline is not None:
                        with provider_budget("prediction_markets", pm_deadline):
                            pm_payload = pm_source.fetch(pm_params)
                    else:
                        pm_payload = pm_source.fetch(pm_params)
                    reason, pm_errors = _pm_error_details(pm_payload)
                    valid_shape = isinstance(pm_payload, Mapping) and _PM_ENRICHMENT_KEYS <= set(pm_payload)
                    meta = pm_payload.get("meta") if valid_shape else None
                    raw_venues = meta.get("venues") if isinstance(meta, Mapping) else None
                    venues = {str(v) for v in raw_venues if str(v).strip()} if isinstance(raw_venues, (list, tuple, set, frozenset)) else set()
                    all_failed = (not valid_shape) or ("error" in pm_payload) or (
                        bool(pm_errors) and bool(venues) and set(pm_errors) >= venues
                        and not pm_payload.get("by_ticker") and not pm_payload.get("macro")
                    )
                    if all_failed:
                        errors["prediction_markets"] = {"status": "unavailable", "reason_code": reason, **({"venues": pm_errors} if pm_errors else {})}
                    else:
                        enrichment["prediction_markets"] = dict(pm_payload)
                        if pm_errors:
                            errors["prediction_markets"] = {"status": "degraded", "reason_code": reason, "venues": pm_errors}
                except SourceFetchError as exc:
                    logger.warning("Optional prediction_markets enrichment unavailable: %s", exc)
                    errors["prediction_markets"] = {
                        "status": "unavailable",
                        "reason_code": exc.reason_code,
                    }
                except Exception as exc:
                    logger.warning("Optional prediction_markets enrichment failed: %s", exc)
                    errors["prediction_markets"] = {
                        "status": "unavailable",
                        "reason_code": "provider_error",
                    }

        if errors:
            enrichment["errors"] = errors
        return enrichment

    def _build_exit_specs(
        self,
        book: CohortBook,
        session: date,
        cutoff: datetime,
        eligible_session: date,
        raw_bars: Mapping[str, Any],
        data: dict[str, Any],
        horizon: str,
        *,
        exit_reasons: dict[str, str] | None = None,
    ) -> tuple[list[tuple[OrderIntent, tuple[tuple[str, int], ...]]], list[OrderIntent]]:
        """Build deterministic next-open exits or one persistent resting stop per lot."""
        exit_specs: list[tuple[OrderIntent, tuple[tuple[str, int], ...]]] = []
        cancellations: list[OrderIntent] = []
        long_stop = Decimal(str(book.cohort_config.risk_gate.global_stop_loss_pct))
        short_stop = Decimal("0.15")
        for position in book.ledger.open_exit_positions():
            ticker = str(position["ticker"])
            bar = raw_bars.get(ticker)
            if bar is None or bar.session != session or bar.adjusted:
                raise ValueError(f"missing exact exit reference bar for {ticker}/{session}")
            pending = book.ledger.pending_exit_intents(ticker, str(position["lot_id"]))
            should_exit = False
            exit_reason = ""
            for strategy_name in position["strategies"]:
                strategy = next((s for s in self.strategies if s.name == strategy_name), None)
                if strategy is None:
                    continue
                should_exit, raw_reason = strategy.check_exit(
                    ticker=ticker,
                    entry_price=float(position["entry_price"]),
                    current_price=float(bar.close),
                    holding_days=(session - position["opened_session"]).days,
                    params=strategy.get_default_params(horizon=horizon),
                    data=data,
                    direction=position["direction"],
                )
                if should_exit:
                    exit_reason = str(raw_reason or "").strip().lower()
                    break
            if should_exit:
                cancellations.extend(i for i in pending if i.price_rule == "resting_stop")
                pending = [i for i in pending if i.price_rule != "resting_stop"]
                price_rule = "next_session_open"
                stop_price = None
            elif pending:
                continue
            else:
                price_rule = "resting_stop"
                stop_price = (
                    position["entry_price"] * (Decimal("1") + short_stop)
                    if position["direction"] == "short"
                    else position["entry_price"] * (Decimal("1") - long_stop)
                )
            if pending:
                continue
            side = "cover" if position["direction"] == "short" else "sell"
            signal_ids = tuple(sorted(position["signal_ids"]))
            intent = OrderIntent(
                stable_id(
                    "intent",
                    book.ledger.cohort_id,
                    signal_ids,
                    side,
                    position["quantity"],
                    cutoff,
                    eligible_session,
                    price_rule,
                    stop_price,
                    position["lot_id"],
                ),
                signal_ids,
                book.ledger.cohort_id,
                side,
                int(position["quantity"]),
                cutoff,
                eligible_session,
                price_rule,
                "pending",
                stop_price,
                None,
            )
            if should_exit and exit_reason and exit_reasons is not None:
                exit_reasons[intent.intent_id] = exit_reason
            exit_specs.append((intent, ((str(position["lot_id"]), int(position["quantity"])),)))
        return exit_specs, cancellations

    def _stage_cohort(
        self,
        book: CohortBook,
        state: DailyRunState,
        shared_signals: list[dict[str, Any]],
        shared_regime: dict[str, Any],
        enrichment: dict[str, Any],
        reference_bars: Mapping[str, Any],
        horizon_recommendations: list[TradeRecommendation],
        horizon_decision_status: Mapping[str, Any],
        *,
        non_actionable_signals: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Persist cutoff-safe signals, committee decision, exits, and sized entry intents."""
        session = state.session
        marked_account = book.marked_account
        if not isinstance(marked_account, AccountSnapshot):
            raise TypeError("marked_account must be AccountSnapshot")
        if (
            not marked_account.valid
            or marked_account.session != session
            or marked_account.cohort_id != book.ledger.cohort_id
        ):
            raise ValueError("marked_account is not the valid current cohort snapshot")
        account_state = book.ledger.account_state(max_mark_session=session)
        if (
            account_state.cash != marked_account.cash
            or account_state.net_equity != marked_account.net_equity
            or account_state.buying_power != marked_account.buying_power
            or account_state.high_water_mark != marked_account.high_water_mark
        ):
            raise ValueError("marked_account does not match authoritative ledger")

        epoch_id = marked_account.epoch_id
        policy_id = book.policy_id
        cutoff = session_close(session)
        eligible_session = next_session(session)
        if not book.ledger.session_completed(session):
            raise LedgerConflictError(f"missing completed P0 session for {session}")

        raw_long_only = book.cohort_config.risk_gate.long_only
        policy_config = PortfolioPolicyConfig.from_size_profile(
            book.size_profile,
            book.cohort_config.portfolio_policy,
            margin_requirement=float(book.executor.cost_model.margin_requirement),
            force_long_only=True if raw_long_only is None else bool(raw_long_only),
        )
        if state.shared_volatility_evidence is None:
            raise ValueError("fresh policy staging requires explicit annualized volatility evidence")

        profiles = enrichment.get("profiles", {}) if isinstance(enrichment, Mapping) else {}
        sectors = {
            str(s.get("ticker", "")).strip().upper(): str(
                profiles.get(str(s.get("ticker", "")).strip().upper(), {}).get("sector", "Unknown")
            )
            for s in shared_signals
            if s.get("ticker")
        }
        risk_context = build_portfolio_risk_context(
            portfolio_value=float(marked_account.net_equity),
            cash=float(marked_account.cash),
            current_positions=book.ledger.policy_open_lot_projection(session),
            pending_positions=book.ledger.policy_pending_entry_projection(),
            price_cache=None,
            annualized_volatility_evidence=state.shared_volatility_evidence,
            earnings_dates={},
            short_interest={},
            borrow_available={},
            margin_used=float(marked_account.margin_used),
            consumed_event_keys=book.ledger.consumed_event_keys(),
            config=policy_config,
            sectors=sectors,
            require_borrow=False,
        )
        candidate_tickers = {
            str(s.get("ticker", "")).strip().upper()
            for s in shared_signals
            if str(s.get("ticker", "")).strip()
        }
        missing_candidates = sorted(candidate_tickers - set(risk_context.annualized_volatility))
        if missing_candidates:
            raise ValueError(
                "missing annualized volatility evidence for governed ticker(s): "
                + ", ".join(missing_candidates)
            )

        records: list[SignalRecord] = []
        timely: list[tuple[dict[str, Any], SignalRecord]] = []
        late_ids: list[str] = []
        seen_signal_ids: set[str] = set()
        if state.prior_timely_by_policy is None or state.prior_any_by_policy is None:
            load_books = self.cohorts if book in self.cohorts else (*self.cohorts, book)
            self._load_prior_evaluated_events(state, epoch_id=epoch_id, books=load_books)
        prior_any = (state.prior_any_by_policy or {}).get(policy_id, set())
        prior_timely_set = (state.prior_timely_by_policy or {}).get(policy_id, set())
        non_actionable = (
            state.horizon_non_actionable.get(book.config.horizon, ())
            if non_actionable_signals is None
            else non_actionable_signals
        )

        for is_actionable, signal in (
            *((True, s) for s in shared_signals),
            *((False, s) for s in non_actionable),
        ):
            ticker = str(signal.get("ticker", "")).strip().upper()
            strategy = str(signal.get("strategy", "")).strip()
            direction = str(signal.get("direction", "")).strip()
            if not ticker or not strategy or direction not in {"long", "short", "neutral"}:
                raise ValueError("candidate identity is incomplete")
            bar = reference_bars.get(ticker)
            valid_raw_bar = (
                bar is not None
                and bar.ticker == ticker
                and bar.session == session
                and not bar.adjusted
                and bar.fetched_at >= cutoff
            )
            if is_actionable and not valid_raw_bar:
                raise ValueError(f"missing exact raw reference bar for {ticker}/{session}")
            ref_close = bar.close if valid_raw_bar else None
            metadata = signal.get("metadata") if isinstance(signal.get("metadata"), dict) else {}
            event_key = _resolve_signal_event_key(strategy, ticker, metadata, session)
            sig_id = metric_signal_id(epoch_id, strategy, policy_id, direction, event_key)
            event_pair = (event_key, strategy)
            if event_pair in prior_timely_set:
                continue
            if event_pair in prior_any:
                sig_id = metric_signal_id(
                    epoch_id,
                    strategy,
                    policy_id,
                    direction,
                    stable_id("eligible_event", event_key, session),
                )
            if sig_id in seen_signal_ids:
                continue
            seen_signal_ids.add(sig_id)

            existing_obs = book.ledger.signal_observation(sig_id)
            if existing_obs is not None:
                record, candidate_context, journal_payload = existing_obs
                if record.reference_session != session:
                    continue
                records.append(record)
                status = str(journal_payload.get("status", "timely"))
                if status == "cutoff-late":
                    late_ids.append(sig_id)
                elif is_actionable:
                    stored_signal = candidate_context.get("signal")
                    if not isinstance(stored_signal, dict):
                        raise ValueError(f"signal {sig_id} lacks canonical committee context")
                    enriched = dict(stored_signal)
                    enriched["_signal_id"] = sig_id
                    enriched["event_key"] = record.event_key
                    timely.append((enriched, record))
                continue

            evidence = _canonical_signal_evidence(
                {
                    "metadata": metadata,
                    "score": signal.get("score", 0),
                    "ticker": ticker,
                    "strategy": strategy,
                    "direction": direction,
                }
            )
            observed_at, event_at = _signal_observation_times(strategy, metadata)
            if observed_at is None:
                raise ValueError(f"{strategy} candidate lacks observation time")
            decision_at = max(
                [cutoff, observed_at] + ([event_at] if event_at is not None else [])
            )
            record = SignalRecord(
                sig_id,
                epoch_id,
                policy_id,
                event_key,
                strategy,
                ticker,
                direction,
                event_at,
                observed_at,
                session,
                ref_close,
                decision_at,
                stable_id("evidence", evidence),
            )
            records.append(record)
            is_late = observed_at > cutoff or (event_at is not None and event_at > cutoff)
            if is_late:
                late_ids.append(sig_id)
                status = "cutoff-late"
            else:
                if is_actionable:
                    enriched = dict(signal)
                    enriched["ticker"] = ticker
                    enriched["_signal_id"] = sig_id
                    enriched["event_key"] = event_key
                    timely.append((enriched, record))
                status = "timely"

            llm = metadata.get("llm_analysis")
            journal_payload = asdict(
                JournalEntry(
                    timestamp=record.reference_session.isoformat(),
                    strategy=record.strategy,
                    ticker=record.ticker,
                    direction=record.direction,
                    score=float(signal.get("score", 0) or 0),
                    signal_id=record.signal_id,
                    llm_conviction=(
                        float(llm.get("conviction", llm.get("score", 0)) or 0)
                        if isinstance(llm, dict)
                        else 0.0
                    ),
                    regime=(shared_regime or {}).get("overall_regime", ""),
                    traded=False,
                    entry_price=None,
                    metadata={},
                    status=status,
                )
            )
            book.ledger.record_signal_with_journal(
                record,
                journal_payload,
                record.decision_at,
                {
                    "signal": json.loads(
                        json.dumps(
                            {
                                **signal,
                                "ticker": ticker,
                                "strategy": strategy,
                                "direction": direction,
                            },
                            sort_keys=True,
                            default=str,
                        )
                    )
                },
            )

        consumed = risk_context.consumed_event_keys
        allowed_set = (
            frozenset(book.config.allowed_strategies)
            if book.config.allowed_strategies is not None
            else None
        )
        short_allowed = bool(policy_config.short_eligible)
        strip_llm_signal = _should_strip_llm_signal(
            use_llm=book.config.use_llm,
            committee_mode=book.config.committee_mode,
            cohort_layout=getattr(self.config, "cohort_layout", "matrix"),
        )
        projected_timely: list[tuple[dict[str, Any], SignalRecord]] = []
        for signal, record in timely:
            if allowed_set is not None and record.strategy not in allowed_set:
                continue
            view_signal = _project_signal_for_view(
                signal,
                strip_llm_signal=strip_llm_signal,
            )
            view_direction = str(view_signal.get("direction", "")).strip()
            if (
                not view_signal.get("journal_only", False)
                and view_direction in {"long", "short"}
                and record.event_key not in consumed
                and (view_direction != "short" or short_allowed)
                and _commodity_signal_eligible(
                    record.strategy, record.ticker, book.size_profile
                )
            ):
                projected_timely.append((view_signal, record))
        timely = projected_timely
        committee_signals = [signal for signal, _ in timely]
        incomplete_model_phase = model_sample_incomplete(
            [*shared_signals, *non_actionable]
        ) or (state.model_coverage.get("complete") is False)
        phase_model_coverage: dict[str, Any] = {"complete": not incomplete_model_phase}
        if incomplete_model_phase:
            phase_model_coverage["reason"] = "model_deadline_exhausted"

        frozen_decision = book.ledger.committee_decision(session, epoch_id, policy_id)
        if frozen_decision is None:
            committee = PortfolioCommittee(
                book.cohort_config,
                enabled=bool(
                    book.config.use_llm and book.config.committee_mode == "committee"
                ),
            )
            raw_recs = [
                deepcopy(rec)
                for rec in horizon_recommendations
                if (rec.direction != "short" or short_allowed)
                and _rec_allowed_for_commodity_profile(rec, book.size_profile)
            ]
            stripped_cm_pairs = {
                (rec.ticker, rec.direction)
                for rec in raw_recs
                if "commodity_macro" in (set(rec.contributing_strategies) | set(rec.strategy_tags))
                and not _commodity_signal_eligible("commodity_macro", rec.ticker, book.size_profile)
            }
            eligible_recs = (
                committee._finalize_recommendations(raw_recs, committee_signals)
                if committee_signals and raw_recs
                else []
            )
            if stripped_cm_pairs and eligible_recs:
                re_evaluated: list[TradeRecommendation] = []
                for rec in eligible_recs:
                    if (rec.ticker, rec.direction) not in stripped_cm_pairs:
                        re_evaluated.append(rec)
                        continue
                    t_sigs = [s for s in committee_signals if str(s.get("ticker", "")) == rec.ticker]
                    re_synth = committee._rule_based_synthesize(t_sigs, shared_regime or {}, {})
                    match = next((r for r in re_synth if r.ticker == rec.ticker and r.direction == rec.direction), None)
                    if match is not None:
                        re_evaluated.append(replace(rec, confidence=min(float(rec.confidence), float(match.confidence)), regime_alignment=match.regime_alignment))
                eligible_recs = sorted(re_evaluated, key=lambda r: (-float(r.confidence), r.ticker, r.direction))
            recommendations, policy_decisions = PortfolioPolicy().evaluate(
                eligible_recs, risk_context
            )
            decision_status = dict(horizon_decision_status)
            decision_status.setdefault("model_coverage", phase_model_coverage)
            decision_status.setdefault("shared_horizon_synthesis", True)
            decision_status["input_count"] = len(committee_signals)
            decision_status["eligible_count"] = len(committee_signals)
            decision_status["selected_count"] = len(recommendations)
            if decision_status.get("status") not in {"failed", "research_hold"}:
                if not committee_signals:
                    decision_status["status"] = "no_candidates"
                elif recommendations:
                    decision_status["status"] = "selected"
                else:
                    decision_status["status"] = "abstained"
            failures = _enrichment_failures(enrichment)
            if failures:
                decision_status["enrichment_failures"] = failures
            decision_status["selected_signal_ids"] = sorted(
                {
                    record.signal_id
                    for view_signal, record in timely
                    for rec in recommendations
                    if record.ticker == rec.ticker
                    and str(view_signal.get("direction", "")) == rec.direction
                    and record.strategy in rec.contributing_strategies
                }
            )
            frozen_decision = {
                "status": decision_status,
                "recommendations": [asdict(rec) for rec in recommendations],
                "policy_decisions": [asdict(row) for row in policy_decisions],
            }
            book.ledger.record_committee_decision(session, epoch_id, policy_id, frozen_decision)
        else:
            recommendations = [
                TradeRecommendation(
                    **{k: v for k, v in row.items() if k not in {"vehicle", "option_spec"}}
                )
                for row in frozen_decision["recommendations"]
            ]
            decision_status = frozen_decision["status"]

        bridge = ExecutionBridge(book.cohort_config, ledger=book.ledger)
        rec_specs: list[tuple[TradeRecommendation, tuple[SignalRecord, ...]]] = []
        for rec in recommendations:
            contributors = set(rec.contributing_strategies)
            contributor_records = tuple(
                sorted(
                    (
                        record
                        for view_signal, record in timely
                        if record.ticker == rec.ticker
                        and str(view_signal.get("direction", "")) == rec.direction
                        and record.strategy in contributors
                    ),
                    key=lambda r: r.signal_id,
                )
            )
            if not contributor_records:
                continue
            rec.contributing_signal_ids = tuple(r.signal_id for r in contributor_records)
            rec_specs.append((rec, contributor_records))

        exit_reasons: dict[str, str] = {}
        exit_specs, cancellations = self._build_exit_specs(
            book,
            session,
            cutoff,
            eligible_session,
            reference_bars,
            state.shared_data,
            book.config.horizon,
            exit_reasons=exit_reasons,
        )
        staged_ids: list[str] = []
        staging_sizing_skips: list[dict[str, Any]] = []

        def persist_staging() -> None:
            for intent in cancellations:
                book.ledger.cancel_intent(
                    intent.intent_id, cutoff, "strategy exit superseded resting stop"
                )
            for intent, lot_quantities in exit_specs:
                reason = exit_reasons.get(intent.intent_id)
                if reason:
                    book.ledger.stage_exit_intent(
                        intent, lot_quantities, meta={"exit_reason": reason}
                    )
                else:
                    book.ledger.stage_exit_intent(intent, lot_quantities)
                staged_ids.append(intent.intent_id)
            held = {str(p["ticker"]) for p in book.ledger.open_positions()}
            for rec, contributor_records in rec_specs:
                if rec.ticker in held or book.ledger.pending_exit_intents(rec.ticker):
                    continue
                intent_meta = {
                    "sector": str(risk_context.sectors.get(rec.ticker, "Unknown")),
                    "event_key": rec.event_key,
                    "source_event_keys": list(rec.source_event_keys),
                    "strategy_tags": list(rec.strategy_tags),
                    "risk_tags": list(rec.risk_tags),
                    "annualized_volatility": dict(risk_context.annualized_volatility),
                }
                try:
                    intent = bridge.stage_intent(
                        rec,
                        contributor_records,
                        book.ledger.account_state(max_mark_session=session),
                        cutoff,
                        eligible_session,
                        meta=intent_meta,
                    )
                except (SubFloorIntentError, ZeroShareIntentError) as error:
                    ref_close = (
                        float(contributor_records[0].reference_close)
                        if contributor_records[0].reference_close is not None
                        else 0.0
                    )
                    min_pos_val = float(bridge.risk_gate.config.min_position_value)
                    skip_kind = (
                        "sub_floor_notional"
                        if isinstance(error, SubFloorIntentError)
                        else "zero_share_truncation"
                    )
                    logger.warning(
                        "Skipping %s %s in %s: %s (reference_close=%.2f, min_position_value=%.2f)",
                        rec.ticker,
                        rec.direction,
                        book.config.name,
                        error,
                        ref_close,
                        min_pos_val,
                    )
                    staging_sizing_skips.append(
                        {
                            "ticker": rec.ticker,
                            "direction": rec.direction,
                            "reason": f"{skip_kind}: {error}",
                            "reference_close": ref_close,
                            "min_position_value": min_pos_val,
                        }
                    )
                    continue
                staged_ids.append(intent.intent_id)

        executed, _ = book.ledger.complete_staging(
            session, epoch_id, policy_id, cutoff, persist_staging
        )
        if not executed:
            staged_ids = []
            staging_sizing_skips = []
        return {
            "signals": [r.__dict__ for r in records],
            "recommendations": [rec.__dict__ for rec, _ in rec_specs],
            "intents_staged": staged_ids,
            "staging_sizing_skips": staging_sizing_skips,
            "cutoff_late": late_ids,
            "regime": shared_regime,
            "account": marked_account.__dict__,
            "replayed": not executed,
            "committee_decision_status": decision_status,
        }

    def _stage_daily_results(self, state: DailyRunState) -> dict[str, Any]:
        if not state.signals_partitioned:
            self._partition_horizon_signals(state)
        all_signals = [s for sigs, _, _ in state.horizon_signals.values() for s in sigs]
        if state.volatility_quarantines:
            yf_payload = state.shared_data.get("yfinance") if isinstance(state.shared_data, dict) else None
            leaked_signal = any(
                str(s.get("ticker", "")).strip().upper() in state.volatility_quarantines
                for s in all_signals
            )
            leaked_scope = any(
                str(tk).strip().upper() in state.volatility_quarantines
                for scope in state.cohort_scopes.values()
                for tk in scope
            )
            if _has_yfinance_price_outage(yf_payload) or leaked_signal or leaked_scope:
                return state.fail_candidates("unproven candidate exclusion", degraded=False)

        blocking_degraded = has_blocking_candidate_issues(state.candidate_issue_references)
        staging_valid = not blocking_degraded
        snap_staging_valid = staging_valid
        snap_quarantines = set(state.candidate_bar_quarantines)
        if state.epoch_id is not None:
            for persisted_issue in self._metric_store.read_session_candidate_input_issues(
                state.epoch_id, state.session
            ):
                if persisted_issue.dependency_kind == "reference_bar":
                    snap_quarantines.add(persisted_issue.ticker)
                if is_blocking_candidate_issue(persisted_issue):
                    snap_staging_valid = False

        if state.horizon_signals:
            selected_horizon = (
                "3m" if "3m" in state.horizon_signals else sorted(state.horizon_signals)[0]
            )
            owner_horizons = {b.config.horizon for b in self.cohorts}
            canonical_horizon = (
                "3m"
                if "3m" in owner_horizons
                else (sorted(owner_horizons)[0] if owner_horizons else selected_horizon)
            )
            _, regime, _ = state.horizon_signals[selected_horizon]
            self.generation_db.save_regime_snapshot(
                regime,
                session=state.session,
                epoch_id=state.epoch_id,
                horizon=canonical_horizon,
                execution_valid=True,
                staging_valid=snap_staging_valid,
                candidate_bar_quarantines=tuple(sorted(snap_quarantines)),
            )

        allowance = model_phase_budget_seconds(self.config)
        outer_deadline = current_model_deadline()
        state.model_deadline = min(
            time.monotonic() + allowance,
            state.model_deadline if state.model_deadline is not None else float("inf"),
            outer_deadline if outer_deadline is not None else float("inf"),
        )

        self._active_processed_at = state.processed_at
        self._prefetched_profiles = state.prefetched_profiles
        self._prefetched_profile_errors = state.prefetched_profile_errors
        try:
            with provider_budget("enrichment", state.model_deadline):
                enrichment = self._fetch_enrichment(all_signals)
        except SourceFetchError as error:
            enrichment = {
                "errors": {"openbb": {"reason_code": error.reason_code, "status": "unavailable"}}
            }
        except Exception as error:
            _log_boundary_failure("decision_enrichment", state.session, error)
            enrichment = {
                "errors": {"openbb": {"reason_code": "provider_error", "status": "unavailable"}}
            }
        finally:
            self._active_processed_at = None
            self._prefetched_profiles = None
            self._prefetched_profile_errors = None

        reference_bars = {**state.governed_reference_bars, **state.candidate_reference_bars}

        # Key committee synthesis by (horizon, use_llm, committee_mode, allowed_strategies).
        # Default matrix layout collapses to 1 key per horizon (unchanged 4 calls/day).
        # state.horizon_signals[h] already contains ONLY timely actionable signals from
        # _partition_horizon_signals; non-actionable / cutoff-late rows persist via
        # state.horizon_non_actionable inside _stage_cohort.
        horizon_committee_cache: dict[
            tuple[str, bool, str, tuple[str, ...] | None],
            tuple[list[TradeRecommendation], dict[str, Any]],
        ] = {}

        is_isolated_layout = getattr(self.config, "cohort_layout", "matrix") == "isolated"
        books_by_horizon: dict[str, list[CohortBook]] = {}
        for book in state.valid:
            books_by_horizon.setdefault(book.config.horizon, []).append(book)

        book_cache_keys: dict[str, tuple[str, bool, str, tuple[str, ...] | None]] = {}
        books_by_cache_key: dict[
            tuple[str, bool, str, tuple[str, ...] | None],
            list[CohortBook],
        ] = {}
        for h, h_books in books_by_horizon.items():
            # In default matrix layout where all books on a horizon share standard
            # committee/all-strategies settings, collapse to 1 call per horizon.
            can_collapse_matrix = not is_isolated_layout and all(
                b.config.committee_mode == "committee" and b.config.allowed_strategies is None
                for b in h_books
            )
            if can_collapse_matrix:
                shared_key: tuple[str, bool, str, tuple[str, ...] | None] = (
                    h,
                    any(b.config.use_llm for b in h_books),
                    "committee",
                    None,
                )
                for b in h_books:
                    book_cache_keys[b.config.name] = shared_key
                books_by_cache_key[shared_key] = list(h_books)
            else:
                for b in h_books:
                    key = _committee_cache_key(b.config)
                    book_cache_keys[b.config.name] = key
                    books_by_cache_key.setdefault(key, []).append(b)

        for cache_key in sorted(
            books_by_cache_key,
            key=lambda k: (k[0], k[1], k[2], k[3] is not None, k[3] or ()),
        ):
            h, use_llm, committee_mode, allowed_strategies = cache_key
            key_books = books_by_cache_key[cache_key]
            if key_books and all(
                b.ledger.committee_decision(state.session, state.epoch_id, b.policy_id) is not None
                for b in key_books
            ):
                horizon_committee_cache[cache_key] = ([], {"status": "replayed"})
                continue
            scoped_signals, h_regime, _ = state.horizon_signals[h]
            if allowed_strategies is not None:
                allowed_set = frozenset(allowed_strategies)
                scoped_signals = [
                    sig
                    for sig in scoped_signals
                    if str(sig.get("strategy", "")).strip() in allowed_set
                ]
            strip_llm = _should_strip_llm_signal(
                use_llm=use_llm,
                committee_mode=committee_mode,
                cohort_layout="isolated" if is_isolated_layout else "matrix",
            )
            projected_signals = [
                _project_signal_for_view(sig, strip_llm_signal=strip_llm)
                for sig in scoped_signals
            ]
            h_enabled = bool(use_llm and committee_mode == "committee")
            h_committee = PortfolioCommittee(self.config, enabled=h_enabled)
            with model_budget(state.model_deadline):
                h_recs = h_committee.synthesize_horizon(
                    horizon=h,
                    signals=projected_signals,
                    regime=h_regime,
                    enrichment=enrichment,
                    model_coverage=state.model_coverage,
                )
            h_status = dict(
                h_committee.last_decision_status
                or {
                    "status": "selected" if h_recs else "no_candidates",
                    "model_coverage": dict(state.model_coverage),
                    "shared_horizon_synthesis": True,
                }
            )
            if committee_mode != "committee" or allowed_strategies is not None:
                h_status["committee_mode"] = committee_mode
                h_status["search_mode"] = "push"
                if allowed_strategies is not None:
                    h_status["allowed_strategies"] = list(allowed_strategies)
            horizon_committee_cache[cache_key] = (list(h_recs), h_status)

        for book in state.valid:
            signals, regime, _ = state.horizon_signals[book.config.horizon]
            h_recs, h_status = horizon_committee_cache[book_cache_keys[book.config.name]]
            try:
                with model_budget(state.model_deadline):
                    staged = self._stage_cohort(
                        book,
                        state,
                        signals,
                        regime,
                        enrichment,
                        reference_bars,
                        h_recs,
                        h_status,
                    )
                fills = book.ledger.read_fills(state.session, state.session)
                staged.update(
                    trades_opened=[f.fill_id for f in fills if f.side in {"buy", "short"}],
                    trades_closed=[f.fill_id for f in fills if f.side in {"sell", "cover"}],
                    error=False,
                    degraded=blocking_degraded,
                    execution_valid=True,
                    staging_valid=staging_valid,
                    candidate_bar_quarantines=state.candidate_bar_quarantines,
                    governed_failure_map={},
                )
                state.results[book.config.name] = staged
            except Exception as error:
                logger.error("Cohort %s staging failed", book.config.name, exc_info=True)
                state.results[book.config.name] = failure_result(
                    str(error),
                    degraded=has_blocking_candidate_issues(state.candidate_issue_references),
                    execution_valid=True,
                    staging_valid=False,
                    candidate_bar_quarantines=state.candidate_bar_quarantines,
                    governed_failure_map={},
                )
        return self._finalize_results(state, state.results)

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------

    def _finalize_results(
        self, state: DailyRunState, finalized: dict[str, Any]
    ) -> dict[str, Any]:
        all_cohort_names = sorted(b.config.name for b in self.cohorts)
        if not state.candidate_issues_hydrated:
            by_id: dict[str, dict[str, Any]] = {
                str(ref["issue_id"]): dict(ref) for ref in state.candidate_issue_references
            }
            for res in finalized.values():
                if not isinstance(res, dict):
                    continue
                for ref in res.get("candidate_input_issues") or ():
                    if not isinstance(ref, dict) or "issue_id" not in ref:
                        continue
                    iid = str(ref["issue_id"])
                    if iid in by_id:
                        merged = sorted(
                            {*by_id[iid].get("affected_cohorts", ()), *ref.get("affected_cohorts", ())}
                        )
                        by_id[iid] = {**by_id[iid], "affected_cohorts": merged}
                    else:
                        by_id[iid] = dict(ref)
            if state.epoch_id is not None:
                try:
                    persisted_issues = self._metric_store.read_session_candidate_input_issues(
                        state.epoch_id, state.session
                    )
                except ValueError:
                    persisted_issues = ()
                for issue in persisted_issues:
                    if issue.issue_id not in by_id:
                        by_id[issue.issue_id] = _issue_reference(issue, all_cohort_names)
                    elif state.completed:
                        merged = sorted(
                            {*by_id[issue.issue_id].get("affected_cohorts", ()), *all_cohort_names}
                        )
                        by_id[issue.issue_id] = {
                            **by_id[issue.issue_id],
                            "affected_cohorts": merged,
                        }
            state.candidate_issue_references[:] = sorted(
                by_id.values(),
                key=lambda r: (
                    str(r["session"]),
                    str(r["dependency_kind"]),
                    str(r["ticker"]),
                    str(r["issue_id"]),
                ),
            )
            state.candidate_issues_hydrated = True

        for name, result in finalized.items():
            if not isinstance(result, dict):
                continue
            result.setdefault("degraded", False)
            result.setdefault("execution_valid", not bool(result.get("error")))
            result.setdefault(
                "staging_valid", not bool(result.get("error")) and not bool(result["degraded"])
            )
            result.setdefault("candidate_bar_quarantines", [])
            references = [
                ref
                for ref in state.candidate_issue_references
                if name in ref.get("affected_cohorts", ())
            ]
            if references:
                result["candidate_input_issues"] = references
                if has_blocking_candidate_issues(references):
                    result["degraded"] = True
                    result["staging_valid"] = False
                result["candidate_bar_quarantines"] = sorted(
                    {
                        *result["candidate_bar_quarantines"],
                        *(
                            str(r["ticker"])
                            for r in references
                            if r["dependency_kind"] == "reference_bar"
                            and not (
                                result.get("error")
                                and str(r["ticker"]) in state.governed_reference_bars
                            )
                        ),
                    }
                )

        apply_source_coverage(state, finalized)
        for book in self.cohorts:
            result = finalized.get(book.config.name)
            if not isinstance(result, dict) or state.epoch_id is None:
                continue
            decision = book.ledger.committee_decision(state.session, state.epoch_id, book.policy_id)
            if decision is not None:
                result["committee_decision_status"] = decision["status"]
                if decision["status"].get("degraded"):
                    result["degraded"] = True
        return finalized


__all__ = [
    "OPTIONAL_ENRICHMENT_SOURCES",
    "CohortBook",
    "DailyRunState",
    "DailyRunner",
    "_metadata_timestamp",
    "count_degraded_cohorts",
    "count_failed_cohorts",
    "failure_result",
    "filter_horizon_signals",
    "hold_incomplete_model_sample",
    "model_sample_incomplete",
    "qualifying_short_history",
]
