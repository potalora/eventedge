"""Pure zero-I/O functional core for daily screening, containment, and staging.

No SQLite, HTTP, filesystem, environment, or wall-clock calls live here.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import math
import re
from typing import Any

import numpy as np
import pandas as pd

from tradingagents.strategies.config import GenerationConfig, PortfolioSizeProfile
from tradingagents.strategies.event_identity import (
    ACTIVE_STRATEGY_NAMES,
    _availability_timestamp,
    canonical_event_key,
    canonical_observation_time,
)
from tradingagents.strategies.metrics.models import (
    CandidateIssueSeverity,
    StrategyHealthRecord,
    resolve_candidate_issue_severity,
)
from tradingagents.strategies.trading.portfolio_policy import (
    build_annualized_volatility_evidence,
)
from tradingagents.strategies.trading_calendar import is_session

OPTIONAL_ENRICHMENT_SOURCES = frozenset({"openbb", "enrichment"})
_OPTIONAL_LLM_TYPES = frozenset({"commodity_macro", "ag_weather"})
_MUTABLE_EVIDENCE_KEYS = frozenset({
    "llm_analysis", "document_assessment", "filing_assessment", "model_provenance",
    "llm_conviction", "needs_llm_analysis", "raw_direction",
})
_VOLATILE_COVERAGE_KEYS = frozenset({
    "publication_assessed_at", "publication_cutoff", "archive_acquired_at",
    "acquired_at", "acquisition_started_at", "acquisition_completed_at", "cache_hit",
})
_EVENT_DATETIME_KEYS = ("event_at", "published_at", "observed_at")
_EVENT_DATE_KEYS = ("posted_date", "date_filed", "release_date", "file_date", "filing_date", "observation_date", "window_end")
_ENRICHMENT_REASONS = frozenset({"timeout", "transport_error", "http_error", "invalid_response", "provider_error", "batch_failure"})
_HEALTHY_STATUSES = frozenset({"signals", "legitimate_no_event"})
_FAILURE_STATUSES = frozenset({"data_failure", "strategy_defect", "missing_health", "unavailable"})
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}")


@dataclass(frozen=True)
class IsolatedCandidateFault:
    """Single non-held candidate fault contained without cross-cohort degradation."""

    ticker: str
    strategy: str
    event_key: str
    dependency_kind: str
    reason_code: str
    detail: str
    severity: CandidateIssueSeverity = "isolated"


@dataclass(frozen=True)
class Tier2ContainmentResult:
    """Deterministic Tier-2 containment classification for one strategy run."""

    actionable: tuple[Any, ...]
    non_actionable: tuple[Any, ...]
    isolated_faults: tuple[IsolatedCandidateFault, ...]
    blocking_provider_errors: dict[str, str]
    non_actionable_reasons: tuple[str, ...]
    unreviewed_award_count: int
    unreviewed_award_ids: tuple[str, ...]
    scope_excluded_count: int
    defect_error: Exception | None = None


def failure_result(reason: str, **optional: object) -> dict[str, Any]:
    return {"error": True, "invalid_reason": reason, **optional}


def count_failed_cohorts(results: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    failed = sorted(
        k for k, v in results.items()
        if isinstance(v, Mapping) and (v.get("error") or v.get("valid") is False or bool(v.get("invalid_reason")))
    )
    return len(failed), len(results), failed


def count_degraded_cohorts(results: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    degraded = sorted(
        k for k, v in results.items()
        if isinstance(v, Mapping) and v.get("degraded") and v.get("execution_valid") is True
    )
    return len(degraded), len(results), degraded


def commodity_signal_eligible(strategy: str, ticker: str, profile: PortfolioSizeProfile) -> bool:
    if strategy != "commodity_macro":
        return True
    if not profile.commodity_eligible:
        return False
    allowed = {str(s).strip().upper() for s in profile.commodity_instruments if str(s).strip()}
    return bool(allowed) and ticker.strip().upper() in allowed


def should_strip_llm_signal(*, use_llm: bool, committee_mode: str) -> bool:
    return (not use_llm) and committee_mode == "formula"


def project_signal_for_view(signal: Mapping[str, Any], *, strip_llm_signal: bool = False) -> dict[str, Any]:
    if not strip_llm_signal:
        return signal if isinstance(signal, dict) else dict(signal)
    out = dict(signal)
    meta = dict(signal["metadata"]) if isinstance(signal.get("metadata"), Mapping) else {}
    out["metadata"] = meta
    if meta.get("raw_direction") in {"long", "short", "neutral"}:
        out["direction"] = meta["raw_direction"]
    raw_score = signal.get("raw_signal_score")
    if raw_score is not None and not isinstance(raw_score, bool):
        try:
            val = float(raw_score)
            if math.isfinite(val):
                out["score"] = val
        except (TypeError, ValueError):
            pass
    out["llm_conviction"] = None
    meta.pop("llm_analysis", None)
    return out


def eligible_for_book(
    signals: Sequence[Mapping[str, Any]],
    *,
    allowed_strategies: Collection[str] | None,
    short_allowed: bool,
    profile: PortfolioSizeProfile,
    consumed_event_keys: Collection[str] = (),
    strip_llm_signal: bool = False,
) -> list[dict[str, Any]]:
    """Single canonical eligibility filter applied before committee synthesis and staging."""
    allowed = frozenset(allowed_strategies) if allowed_strategies is not None else None
    consumed = frozenset(consumed_event_keys) if consumed_event_keys else frozenset()
    out: list[dict[str, Any]] = []
    for sig in signals:
        strat = str(sig.get("strategy", "")).strip()
        ticker = str(sig.get("ticker", "")).strip().upper()
        if allowed is not None and strat not in allowed:
            continue
        view = project_signal_for_view(sig, strip_llm_signal=strip_llm_signal)
        direction = str(view.get("direction", "")).strip()
        event_key = str(view.get("event_key", ""))
        if (
            not view.get("journal_only", False)
            and direction in {"long", "short"}
            and (direction != "short" or short_allowed)
            and (not event_key or event_key not in consumed)
            and commodity_signal_eligible(strat, ticker, profile)
        ):
            out.append(view)
    return out


def signal_dict_from_candidate(c: Any, strategy_name: str) -> dict[str, Any]:
    return {
        "ticker": c.ticker, "direction": c.direction, "score": c.score,
        "raw_signal_score": getattr(c, "raw_signal_score", c.score),
        "llm_conviction": getattr(c, "llm_conviction", None),
        "strategy": strategy_name, "metadata": c.metadata,
        "event_key": c.event_key, "source_event_keys": c.source_event_keys,
        "strategy_tags": c.strategy_tags, "risk_tags": c.risk_tags, "journal_only": c.journal_only,
    }


def causal_market_caps_from_enrichment(enrichment: Mapping[str, Any], *, observed_date: str) -> dict[str, dict[str, Any]]:
    profiles = enrichment.get("profiles")
    if not isinstance(profiles, Mapping):
        return {}
    caps: dict[str, dict[str, Any]] = {}
    for raw_ticker, prof in profiles.items():
        if not isinstance(prof, Mapping):
            continue
        fields = {k: prof[k] for k in ("pre_session_market_cap", "market_cap") if prof.get(k) is not None}
        if fields:
            dated = {k: prof[k] for k in ("as_of_date", "as_of", "observed_at") if k in prof} or {"as_of_date": observed_date}
            caps[str(raw_ticker).strip().upper()] = {**fields, **dated}
    return caps


def intersect_prior_event_keys(
    prior_timely: Mapping[str, set[tuple[str, str]]] | None, policy_ids: Collection[str], strategy: str
) -> set[str]:
    if not prior_timely or not policy_ids:
        return set()
    sets = [{ek for ek, st in prior_timely.get(pid, ()) if st == strategy} for pid in policy_ids]
    return set.intersection(*sets) if sets else set()


def has_optional_deterministic_analysis(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("analysis_type") in _OPTIONAL_LLM_TYPES and metadata.get("deterministic_evidence_complete") is True


def resolve_signal_event_key(strategy: str, ticker: str, metadata: Mapping[str, Any], session: date) -> str:
    explicit = metadata.get("event_key")
    if explicit and strategy not in ACTIVE_STRATEGY_NAMES:
        return str(explicit)
    return str(canonical_event_key(strategy, ticker, metadata, session))


def metadata_timestamp(metadata: Mapping[str, Any], key: str, *, allow_date_only: bool) -> datetime | None:
    if key not in metadata:
        return None
    if metadata[key] in (None, ""):
        raise ValueError(f"invalid candidate timestamp {key}")
    return _availability_timestamp(metadata[key], date_only=allow_date_only, field=key)


def signal_observation_times(strategy: str, metadata: Mapping[str, Any]) -> tuple[datetime | None, datetime | None]:
    if strategy in ACTIVE_STRATEGY_NAMES:
        obs = canonical_observation_time(strategy, metadata)
        return obs, obs
    times = [t for k in _EVENT_DATETIME_KEYS if (t := metadata_timestamp(metadata, k, allow_date_only=False)) is not None]
    times += [t for k in _EVENT_DATE_KEYS if (t := metadata_timestamp(metadata, k, allow_date_only=True)) is not None]
    event_at = max(times) if times else None
    obs_at = metadata_timestamp(metadata, "observed_at", allow_date_only=False) if "observed_at" in metadata else event_at
    return obs_at, event_at


def canonical_signal_evidence(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(k): canonical_signal_evidence(v)
            for k, v in sorted(value.items(), key=lambda p: str(p[0]))
            if str(k) not in _MUTABLE_EVIDENCE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [canonical_signal_evidence(item) for item in value]
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(value).isoformat()
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("signal evidence contains a non-finite float")
        return format(Decimal(str(value)), "f")
    return value if value is None or isinstance(value, (str, int, bool, Decimal)) else str(value)


def validate_phase2_signals(signals: Sequence[Mapping[str, Any]], session: date) -> None:
    """R12: validate ticker, strategy, direction, event_key, and observed_at once at Phase 2 exit."""
    for sig in signals:
        ticker = str(sig.get("ticker", "")).strip().upper()
        strat = str(sig.get("strategy", "")).strip()
        direction = str(sig.get("direction", "")).strip()
        if not ticker or not strat or direction not in {"long", "short", "neutral"}:
            raise ValueError("candidate identity is incomplete")
        meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
        resolve_signal_event_key(strat, ticker, meta, session)
        if signal_observation_times(strat, meta)[0] is None:
            raise ValueError(f"{strat} candidate lacks observation time")
        canonical_signal_evidence({"metadata": dict(meta), "score": sig.get("score", 0), "ticker": ticker, "strategy": strat, "direction": direction})


def partition_signals_by_cutoff(
    signals: Sequence[dict[str, Any]],
    cutoff: datetime,
    book_filters: Sequence[tuple[Collection[str] | None, bool, bool, PortfolioSizeProfile]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition validated signals into timely actionable vs non-actionable/cutoff-late."""
    actionable: list[dict[str, Any]] = []
    non_actionable: list[dict[str, Any]] = []
    for sig in signals:
        strat = str(sig.get("strategy", "")).strip()
        meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
        obs_at, ev_at = signal_observation_times(strat, meta)
        is_late = (obs_at is not None and obs_at > cutoff) or (ev_at is not None and ev_at > cutoff)
        if is_late:
            non_actionable.append(sig)
        elif book_filters:
            is_elig = any(
                eligible_for_book([sig], allowed_strategies=alw, short_allowed=sh, profile=prof, strip_llm_signal=st)
                for alw, sh, st, prof in book_filters
            )
            (actionable if is_elig else non_actionable).append(sig)
        elif sig.get("journal_only", False) or str(sig.get("direction", "")).strip() not in {"long", "short"} or not str(sig.get("ticker", "")).strip():
            non_actionable.append(sig)
        else:
            actionable.append(sig)
    return actionable, non_actionable


def deterministic_source_coverage(coverage: Any) -> Any:
    if isinstance(coverage, Mapping):
        return {k: deterministic_source_coverage(v) for k, v in coverage.items() if k not in _VOLATILE_COVERAGE_KEYS}
    if isinstance(coverage, list):
        return [deterministic_source_coverage(x) for x in coverage]
    if isinstance(coverage, tuple):
        return tuple(deterministic_source_coverage(x) for x in coverage)
    return coverage


def provider_errors(data: Mapping[str, Any], sources: Iterable[str], *, include_optional: bool = False) -> dict[str, str]:
    errors: dict[str, str] = {}
    for src in sources:
        if src in OPTIONAL_ENRICHMENT_SOURCES and not include_optional:
            continue
        if src not in data:
            errors[str(src)] = "missing from shared data"
        elif not isinstance(data[src], Mapping):
            errors[str(src)] = "invalid shared data payload"
        elif data[src].get("error") not in (None, ""):
            errors[str(src)] = str(data[src]["error"])
    return errors


def _safe_event_key(strategy: str, ticker: str, meta: Mapping[str, Any], session: date, fallback: Any = "") -> str:
    if not ticker:
        return ""
    try:
        return resolve_signal_event_key(strategy, ticker, meta, session)
    except (TypeError, ValueError):
        return str(fallback or "")


_CLEAN_ID_STATUSES = frozenset({"native_award_verified", "search_recipient", "missing_native_recipient"})
_TRANSIENT_PROFILE_ERROR_CODES = frozenset({
    "timeout", "rate_limited", "provider_maintenance", "http_error",
    "network_error", "unavailable", "provider_error", "transport_error", "batch_failure",
})


def _validated_usaspending_coverage(cov: Mapping[str, Any] | None) -> tuple[int, int, int, int] | None:
    """Return ``(unresolved, detail_lookups_skipped, lookup_failures, attempted)`` or ``None``."""
    if not isinstance(cov, Mapping) or cov.get("complete") is not True:
        return None
    attr = cov.get("issuer_attribution")
    if not isinstance(attr, Mapping):
        return None
    lf, ac, unres = attr.get("lookup_failures"), attr.get("complete"), attr.get("unresolved")
    if type(lf) is not int or lf < 0 or type(ac) is not bool or type(unres) is not int or unres < 0:
        return None
    if (ac and unres != 0) or (not ac and unres < 1):
        return None
    skipped = 0
    if "detail_lookups_skipped" in attr:
        rs = attr["detail_lookups_skipped"]
        if type(rs) is not int or rs < 0 or rs > unres:
            return None
        skipped = rs
    if "identity_mismatches" in attr:
        rm = attr["identity_mismatches"]
        if type(rm) is not int or rm != 0:
            return None
    attempted = 0
    if "detail_lookups_performed" in attr:
        ra = attr["detail_lookups_performed"]
        if type(ra) is not int or ra < 0:
            return None
        attempted = ra
    if lf > 0 and (attempted <= 0 or lf >= attempted):
        return None
    return unres, skipped, lf, attempted


def _is_clean_govt_scope_candidate(c: Any, validated_cov: tuple[int, int, int, int] | None) -> tuple[bool, bool]:
    """Validate direct non-actionable ``govt_contracts`` candidates fail-closed."""
    meta, ticker = getattr(c, "metadata", None), getattr(c, "ticker", None)
    if (
        validated_cov is None or not isinstance(meta, Mapping)
        or getattr(c, "journal_only", None) is not True
        or not isinstance(ticker, str) or ticker != ""
        or meta.get("source") != "usaspending" or meta.get("analysis_failure_reason")
    ):
        return False, False
    reason, attr = meta.get("non_actionable_reason"), meta.get("issuer_attribution")
    if not isinstance(attr, Mapping) or attr.get("verified") is not False:
        return False, False
    unres, skipped = validated_cov[0], validated_cov[1]
    id_st = meta.get("recipient_identity_status")
    if reason == "verified_no_listed_target":
        cw = attr.get("crosswalk_version")
        ok = (
            (id_st is None or id_st in _CLEAN_ID_STATUSES)
            and attr.get("status") == "verified_no_listed_target"
            and attr.get("resolved") is True and attr.get("reason") == "verified_no_listed_target"
            and isinstance(cw, str) and bool(cw.strip())
        )
        return ok, False
    if reason == "unverified_recipient_issuer":
        ok = (
            id_st in _CLEAN_ID_STATUSES and attr.get("status") == "unresolved"
            and attr.get("resolved") is False and attr.get("reason") == "unverified_recipient_issuer"
            and unres >= 1 and skipped < unres
        )
        return ok, ok
    return False, False


def classify_tier2_containment(
    *,
    strategy_name: str,
    candidates: Sequence[Any],
    session: date,
    base_provider_errors: Mapping[str, str],
    admission_manifest: Mapping[str, Any] | None = None,
    usaspending_coverage: Mapping[str, Any] | None = None,
    govt_profile_errors: Mapping[str, Any] | None = None,
    analyzer_missing: bool = False,
) -> Tier2ContainmentResult:
    """R5: fail closed on systemic outages; isolate only partial per-candidate faults."""
    blocking: dict[str, str] = dict(base_provider_errors)
    defect_error: Exception | None = None
    reasons: set[str] = set()
    scope_excluded = unreviewed_count = 0
    unreviewed_ids: set[str] = set()
    validated_cov = _validated_usaspending_coverage(usaspending_coverage) if strategy_name == "govt_contracts" else None

    scope_ex = admission_manifest.get("scope_exclusions") if isinstance(admission_manifest, Mapping) else None
    if isinstance(scope_ex, Mapping):
        no_listed = int(scope_ex.get("verified_no_listed_target", 0) or 0)
        unv = int(scope_ex.get("unverified_recipient_issuer", 0) or 0)
        failed_lk = int(scope_ex.get("lookup_failed", 0) or 0)
        conflicting = int(scope_ex.get("conflicting_recipient_issuer", 0) or 0)
        lk_skipped = int(scope_ex.get("lookup_skipped", 0) or 0)
        unk_id = int(scope_ex.get("unknown_identity_status", 0) or 0)
        scope_excluded = no_listed + unv + failed_lk
        for key, cnt in (
            ("verified_no_listed_target", no_listed),
            ("unverified_recipient_issuer", unv),
            ("lookup_failed", failed_lk),
            ("conflicting_recipient_issuer", conflicting),
            ("lookup_skipped", lk_skipped),
            ("unknown_identity_status", unk_id),
        ):
            if cnt > 0:
                reasons.add(key)
        unreviewed_count = unv
        unreviewed_ids = {a.strip()[:128] for a in (scope_ex.get("award_ids") or ()) if isinstance(a, str) and a.strip()}
        if conflicting > 0 or lk_skipped > 0 or unk_id > 0:
            blocking.setdefault("analysis", "required_evidence_unavailable")
        if (no_listed > 0 or unv > 0 or failed_lk > 0) and validated_cov is None:
            blocking.setdefault("analysis", "required_evidence_unavailable")
        elif failed_lk > 0 and validated_cov is not None and failed_lk > validated_cov[2]:
            blocking.setdefault("analysis", "required_evidence_unavailable")
        if unv > 0 and (validated_cov is None or unv > validated_cov[0] - validated_cov[1]):
            blocking.setdefault("analysis", "required_evidence_unavailable")

    if strategy_name == "govt_contracts" and isinstance(usaspending_coverage, Mapping):
        attr = usaspending_coverage.get("issuer_attribution")
        if isinstance(attr, Mapping) and int(attr.get("identity_mismatches", 0) or 0) > 0:
            blocking.setdefault("analysis", "required_evidence_unavailable")

    llm_total = 0
    llm_failed: list[Any] = []
    missing_mcap: list[Any] = []
    other_na: list[Any] = []
    actionable: list[Any] = []
    deadline_hit = False

    for c in candidates:
        meta = c.metadata if isinstance(getattr(c, "metadata", None), Mapping) else {}
        fail_r, na_r = str(meta.get("analysis_failure_reason") or ""), str(meta.get("non_actionable_reason") or "")
        if fail_r.startswith("unsupported_required_analysis:") and defect_error is None:
            defect_error = ValueError("unsupported_required_analysis")
        if fail_r == "model_deadline_exhausted" or na_r == "model_sample_incomplete":
            deadline_hit = True
        if na_r:
            reasons.add(na_r)
        if bool(meta.get("needs_llm_analysis")) and not has_optional_deterministic_analysis(meta):
            llm_total += 1
            if meta.get("analysis_status") == "failed":
                llm_failed.append(c)
                continue
        if getattr(c, "journal_only", None) is True and na_r == "missing_market_cap":
            missing_mcap.append(c)
            continue
        if na_r:
            other_na.append(c)
            if strategy_name == "govt_contracts" and na_r in {"verified_no_listed_target", "unverified_recipient_issuer"}:
                ok, is_unv = _is_clean_govt_scope_candidate(c, validated_cov)
                if not ok:
                    blocking.setdefault("analysis", "required_evidence_unavailable")
                elif is_unv:
                    unreviewed_count += 1
                    if isinstance(aid := meta.get("award_id"), str) and aid.strip():
                        unreviewed_ids.add(aid.strip()[:128])
            else:
                blocking.setdefault("analysis", "required_evidence_unavailable")
            continue
        if getattr(c, "journal_only", False):
            other_na.append(c)
        else:
            actionable.append(c)

    if unreviewed_count > 0 and (validated_cov is None or unreviewed_count > validated_cov[0] - validated_cov[1]):
        blocking.setdefault("analysis", "required_evidence_unavailable")
    if deadline_hit:
        blocking["analysis"] = "model_deadline_exhausted"
    if llm_total > 0 and (analyzer_missing or len(llm_failed) >= llm_total):
        blocking.setdefault("analysis", "required_evidence_unavailable")

    isolated: list[IsolatedCandidateFault] = []
    na_out: list[Any] = list(other_na)

    def _add_fault(c: Any, dep: str, rc: str, detail: str) -> None:
        tkr = str(getattr(c, "ticker", "")).strip().upper()
        if tkr:
            meta = c.metadata if isinstance(c.metadata, Mapping) else {}
            ek = _safe_event_key(strategy_name, tkr, meta, session, getattr(c, "event_key", ""))
            isolated.append(IsolatedCandidateFault(tkr, strategy_name, ek, dep, rc, detail[:160]))

    if missing_mcap:
        prof_err_map: dict[str, str] = {}
        for k, v in (govt_profile_errors or {}).items():
            tk_u = str(k).strip().upper()
            if isinstance(v, Mapping):
                rc = str(v.get("reason_code") or v.get("status") or "provider_error").strip()
            else:
                rc = str(v or "provider_error").strip()
            prof_err_map[tk_u] = rc

        non_causal_hits: list[Any] = []
        transient_hits: list[tuple[Any, str]] = []
        true_missing: list[Any] = []
        for c in missing_mcap:
            tk_u = str(getattr(c, "ticker", "")).strip().upper()
            err_rc = prof_err_map.get(tk_u)
            if err_rc == "non_causal_market_cap":
                non_causal_hits.append(c)
            elif err_rc is not None and (
                err_rc in _TRANSIENT_PROFILE_ERROR_CODES
                or err_rc not in {"not_found", "missing_data", "invalid_data"}
            ):
                transient_hits.append((c, err_rc))
            else:
                true_missing.append(c)

        if non_causal_hits:
            if len(missing_mcap) == len(candidates):
                reasons.add("non_causal_market_cap")
                blocking["market_cap"] = "non_causal_market_cap"
                na_out.extend(non_causal_hits)
            else:
                for c in non_causal_hits:
                    _add_fault(c, "market_cap", "missing_data", "missing_market_cap")
        if transient_hits:
            if len(missing_mcap) == len(candidates):
                blocking.setdefault("yfinance_profile", "unavailable")
                na_out.extend(c for c, _ in transient_hits)
            else:
                for c, err_rc in transient_hits:
                    na_out.append(c)
                    tkr = str(getattr(c, "ticker", "")).strip().upper()
                    if tkr:
                        meta = c.metadata if isinstance(c.metadata, Mapping) else {}
                        ek = _safe_event_key(strategy_name, tkr, meta, session, getattr(c, "event_key", ""))
                        isolated.append(
                            IsolatedCandidateFault(
                                tkr, strategy_name, ek, "market_cap", "provider_error",
                                f"enrichment:{err_rc}"[:160], severity="provider_outage",
                            )
                        )
        if true_missing:
            if blocking:
                na_out.extend(true_missing)
            else:
                for c in true_missing:
                    _add_fault(c, "market_cap", "missing_data", "missing_market_cap")

    if llm_failed:
        if blocking or llm_total == 0 or len(llm_failed) >= llm_total or analyzer_missing or deadline_hit:
            na_out.extend(llm_failed)
        else:
            for c in llm_failed:
                fail_r = str((c.metadata if isinstance(c.metadata, Mapping) else {}).get("analysis_failure_reason") or "invalid_data")
                _add_fault(c, "llm_analysis", "missing_data" if fail_r == "missing_source_text" else "invalid_data", fail_r)

    if blocking:
        unreviewed_count, unreviewed_ids = 0, set()

    return Tier2ContainmentResult(
        tuple(actionable), tuple(na_out), tuple(isolated), blocking,
        tuple(sorted(reasons)), unreviewed_count, tuple(sorted(unreviewed_ids)), scope_excluded, defect_error,
    )


def validate_llm_payload(llm_result: Mapping[str, Any], *, optional: bool, ticker: str) -> float:
    """Validate structured LLM response payload and return finite conviction score in [0, 1]."""
    if not llm_result:
        raise ValueError("analysis_unavailable")
    if llm_result.get("direction") not in {"long", "short", "neutral"}:
        raise ValueError("invalid_direction")
    raw = llm_result.get("conviction" if "conviction" in llm_result else "score")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError("invalid_score")
    score = float(raw)
    if not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("invalid_score")
    if not optional and not any(isinstance(llm_result.get(k), str) and llm_result[k].strip() for k in ("rationale", "reasoning", "evidence_claim")):
        raise ValueError("missing_analysis_explanation")
    for k in ("rationale", "reasoning", "evidence_claim", "tone_assessment", "primary_impact", "duration_estimate"):
        if k in llm_result and not isinstance(llm_result[k], str):
            raise ValueError(f"invalid_{k}")
    for k in ("red_flags", "guidance_changes"):
        if k in llm_result and (not isinstance(llm_result[k], list) or len(llm_result[k]) > 50 or any(not isinstance(x, str) for x in llm_result[k])):
            raise ValueError(f"invalid_{k}")
    if "secondary_impacts" in llm_result:
        impacts = llm_result["secondary_impacts"]
        if (
            not isinstance(impacts, list) or len(impacts) > 50
            or any(
                not isinstance(x, dict) or not isinstance(x.get("ticker"), str)
                or not isinstance(x.get("relationship"), str)
                or not isinstance(x.get("estimated_impact", x.get("impact")), str)
                for x in impacts
            )
        ):
            raise ValueError("invalid_secondary_impacts")
    if not ticker:
        raise ValueError("unresolved_issuer")
    return score


def model_sample_incomplete(signals: Iterable[Mapping[str, Any]], health: Iterable[Any] = ()) -> bool:
    return any((s.get("metadata") or {}).get("analysis_failure_reason") == "model_deadline_exhausted" for s in signals) or any(
        isinstance(r.evidence.get("model_coverage"), dict) and r.evidence["model_coverage"].get("complete") is False for r in health
    )


def hold_incomplete_model_sample(
    signals: list[dict[str, Any]], health: list[StrategyHealthRecord], *, incomplete: bool = False
) -> tuple[list[dict[str, Any]], list[StrategyHealthRecord]]:
    if not incomplete and not model_sample_incomplete(signals, health):
        return list(signals), list(health)
    held_signals = [
        {
            **s,
            "journal_only": True,
            "metadata": {
                **(s.get("metadata") if isinstance(s.get("metadata"), Mapping) else {}),
                "analysis_status": "failed",
                "analysis_failure_reason": "model_deadline_exhausted",
                "non_actionable_reason": "model_sample_incomplete",
            },
        }
        for s in signals
    ]
    updated = [
        replace(
            r, status="data_failure",
            evidence={
                **r.evidence,
                "provider_errors": {**r.evidence.get("provider_errors", {}), "analysis": "model_deadline_exhausted"},
                "model_coverage": {"complete": False, "reason": "model_deadline_exhausted"},
                "actionable_candidate_count": 0,
            },
        ) if r.status != "disabled_by_policy" else r
        for r in health
    ]
    return held_signals, updated


def filter_horizon_signals(
    horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]],
    excluded: set[str],
) -> dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]]:
    return {h: ([s for s in sigs if str(s.get("ticker", "")).strip().upper() not in excluded], reg, hlth) for h, (sigs, reg, hlth) in horizon_signals.items()}


def _latest_value(series: Any, *, max_date: date | None = None) -> float | None:
    if series is None:
        return None
    if hasattr(series, "items"):
        obs: list[tuple[int, float]] = []
        for when, raw in series.items():
            if isinstance(raw, (bool, np.bool_)):
                continue
            try:
                ts, num = pd.Timestamp(when), float(raw)
                if pd.isna(ts) or not math.isfinite(num):
                    continue
                norm = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                if max_date is not None and norm.date() > max_date:
                    continue
                obs.append((int(norm.value), num))
            except (ValueError, TypeError):
                continue
        return max(obs, key=lambda item: item[0])[1] if obs else None
    if hasattr(series, "dropna"):
        clean = series.dropna()
        if not clean.empty and not isinstance(clean.iloc[-1], (bool, np.bool_)):
            try:
                val = float(clean.iloc[-1])
                return val if math.isfinite(val) else None
            except (ValueError, TypeError):
                return None
    return None


def classify_regime(vix: float | None, credit_bps: float | None, yc_slope: float | None, stressed_vix: float) -> str:
    if vix is None or credit_bps is None or yc_slope is None:
        return "unknown"
    if int(vix > 35) + int(credit_bps > 600) + int(yc_slope < -0.2) >= 2:
        return "crisis"
    if vix > stressed_vix or credit_bps > 400:
        return "stressed"
    return "benign" if (vix < 15 and credit_bps < 300) else "normal"


def build_regime_model(
    data: Mapping[str, Any],
    config: GenerationConfig,
    *,
    timestamp: str = "",
    trading_date: str | date | None = None,
) -> dict[str, Any]:
    max_date: date | None = None
    if isinstance(trading_date, datetime):
        max_date = trading_date.date()
    elif isinstance(trading_date, date):
        max_date = trading_date
    elif isinstance(trading_date, str) and trading_date.strip():
        max_date = date.fromisoformat(trading_date.strip()[:10])
    yf = data.get("yfinance") if isinstance(data.get("yfinance"), Mapping) else {}
    vix_df = yf.get("vix")
    fred = data.get("fred", {}) if isinstance(data.get("fred"), Mapping) else {}
    vix = (
        _latest_value(vix_df["Close"], max_date=max_date)
        if isinstance(vix_df, pd.DataFrame) and not vix_df.empty and "Close" in vix_df.columns
        else None
    )
    if vix is None:
        vix = _latest_value(fred.get("VIXCLS"), max_date=max_date)
    hy = _latest_value(fred.get("hy_spread", fred.get("BAMLH0A0HYM2")), max_date=max_date)
    credit_bps = None if hy is None else hy * 100
    yc = _latest_value(fred.get("yield_curve", fred.get("T10Y2Y")), max_date=max_date)
    stressed = float(config.risk_discipline.regime_vix_stressed)
    return {
        "vix_level": vix,
        "vix_regime": "unknown" if vix is None else "crisis" if vix > 35 else "elevated" if vix > stressed else "normal" if vix > 15 else "low",
        "credit_spread_bps": credit_bps,
        "credit_regime": "unknown" if credit_bps is None else "crisis" if credit_bps > 600 else "stressed" if credit_bps > 400 else "normal",
        "yield_curve_slope": yc,
        "yield_regime": "unknown" if yc is None else "inverted" if yc < -0.2 else "flat" if yc < 0.5 else "normal" if yc < 1.5 else "steep",
        "overall_regime": classify_regime(vix, credit_bps, yc, stressed),
        "timestamp": timestamp,
        "thresholds": {"vix": {"low": 15, "elevated": stressed, "crisis": 35}, "credit_bps": {"stressed": 400, "crisis": 600}, "yield_curve": {"inverted": -0.2, "flat": 0.5, "steep": 1.5}},
    }


def qualifying_short_history(expected: tuple[date, ...], observed: tuple[date, ...]) -> bool:
    return bool(observed) and len(observed) < len(expected) and observed == expected[-len(observed):]


def classify_volatility_reason(price_cache: Mapping[str, Any], ticker: str, expected_sessions: tuple[date, ...]) -> str:
    frame = price_cache.get(ticker)
    if not isinstance(frame, pd.DataFrame) or "Close" not in frame.columns or frame.empty:
        return "missing_data"
    obs: list[date] = []
    pos_idx: list[int] = []
    cutoff = expected_sessions[-1]
    for pos, idx in enumerate(frame.index):
        try:
            d = idx.date() if hasattr(idx, "date") else idx
            if isinstance(d, date) and is_session(d) and d <= cutoff:
                obs.append(d)
                pos_idx.append(pos)
        except (TypeError, ValueError, OverflowError):
            return "invalid_data"
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)) or float(v) <= 0 for v in frame["Close"].iloc[pos_idx]):
        return "invalid_data"
    obs_t = tuple(obs)
    if len(set(obs_t)) != len(obs_t) or any(b <= a for a, b in zip(obs_t, obs_t[1:])):
        return "invalid_data"
    if len(obs_t) < len(expected_sessions):
        if obs_t and obs_t[-1] < cutoff:
            return "stale_data"
        return "insufficient_history" if qualifying_short_history(expected_sessions, obs_t) else "missing_data"
    if obs_t[-len(expected_sessions):] != expected_sessions:
        return "stale_data" if obs_t[-1] < cutoff else "missing_data"
    return "invalid_data"


def invalid_volatility_tickers(
    price_cache: Mapping[str, Any], tickers: Iterable[str], *, lookback: int, floor: float, expected_sessions: tuple[date, ...]
) -> list[str]:
    bad: list[str] = []
    for t in sorted(tickers):
        try:
            build_annualized_volatility_evidence(price_cache, (t,), lookback_sessions=lookback, floor=floor, expected_sessions=expected_sessions)
        except (TypeError, ValueError, OverflowError):
            bad.append(t)
    return bad


def has_yfinance_price_outage(yf_payload: Any) -> bool:
    if not isinstance(yf_payload, Mapping):
        return False
    flag = yf_payload.get("prices_outage")
    return flag if isinstance(flag, bool) else bool(yf_payload.get("error"))


def enrichment_failures(enrichment: Mapping[str, Any]) -> list[dict[str, Any]]:
    errors = enrichment.get("errors", {})
    if not isinstance(errors, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for op in ("yfinance_profile", "openbb", "enrichment", "commodity_futures_curves", "profiles"):
        entries = errors.get(op)
        if not isinstance(entries, Mapping):
            continue
        is_single = op in OPTIONAL_ENRICHMENT_SOURCES or (
            any(k in entries for k in ("status", "reason_code", "error")) and not any(isinstance(v, Mapping) for v in entries.values())
        )
        for sym, det in ([(None, entries)] if is_single else list(entries.items())):
            safe = sym if isinstance(sym, str) and re.fullmatch(r"[A-Za-z0-9.^=_-]{1,32}", sym) else "unknown"
            rc = det.get("reason_code") if isinstance(det, Mapping) else None
            out.append({"operation": op, "symbol": None if is_single else safe, "reason_code": rc if isinstance(rc, str) and rc in _ENRICHMENT_REASONS else "provider_error"})
    return sorted(out, key=lambda x: (x["operation"], x["symbol"] or "", x["reason_code"]))


def issue_reference(issue: Any, affected_cohorts: Iterable[str]) -> dict[str, object]:
    return {
        "issue_id": str(issue.issue_id), "epoch_id": str(issue.epoch_id),
        "session": issue.session.isoformat() if isinstance(issue.session, date) else str(issue.session),
        "dependency_kind": str(issue.dependency_kind), "reason_code": str(issue.reason_code),
        "severity": resolve_candidate_issue_severity(issue), "ticker": str(issue.ticker),
        "affected_cohorts": sorted({str(c) for c in affected_cohorts}),
    }


def apply_durable_source_coverage(
    health_records: Sequence[StrategyHealthRecord],
    *,
    epoch_id: str | None,
    session: date,
    active_strategies: Collection[str],
    disabled_strategies: Mapping[str, str],
    cohorts_by_policy: Mapping[str, Sequence[str]],
    results: dict[str, Any],
) -> None:
    """Attach canonical source-coverage fields onto per-cohort result dicts."""
    by_scope: dict[tuple[str, str], StrategyHealthRecord] = {}
    allowed = _HEALTHY_STATUSES | (_FAILURE_STATUSES - {"missing_health"}) | {"disabled_by_policy"}
    for rec in health_records:
        key = (rec.policy_id, rec.strategy)
        if rec.epoch_id != epoch_id or rec.session != session or key in by_scope or rec.status not in allowed:
            raise ValueError("source coverage durable health is invalid")
        if rec.status == "disabled_by_policy" and (
            disabled_strategies.get(rec.strategy) != rec.evidence.get("reason") or rec.strategy not in disabled_strategies or rec.signal_count != 0
        ):
            raise ValueError("disabled strategy health does not match configured policy")
        if rec.strategy in disabled_strategies and rec.status != "disabled_by_policy":
            raise ValueError("disabled strategy health is missing its policy exclusion")
        by_scope[key] = rec

    for policy, names in sorted(cohorts_by_policy.items()):
        persisted_refs: list[dict[str, Any]] = []
        all_refs: list[dict[str, Any]] = []
        for strat in sorted(active_strategies):
            rec = by_scope.get((policy, strat))
            if (rec is not None and rec.status in _HEALTHY_STATUSES | {"disabled_by_policy"}) or epoch_id is None:
                continue
            mid = hashlib.sha256(json.dumps([epoch_id, str(session), policy, strat]).encode()).hexdigest()[:32]
            errs = rec.evidence.get("provider_errors", {}) if rec else {}
            entry = {
                "health_id": rec.health_id if rec else "missing_health_" + mid,
                "epoch_id": epoch_id, "session": session.isoformat(), "policy_id": policy, "strategy": strat,
                "status": rec.status if rec else "missing_health",
                "sources": sorted(s for s in errs if isinstance(s, str) and _SAFE_ID_RE.fullmatch(s)) if isinstance(errs, Mapping) else [],
                "affected_cohorts": sorted(names),
            }
            all_refs.append(entry)
            if rec is not None:
                persisted_refs.append(entry)
        for name in names:
            res = results.get(name)
            if isinstance(res, dict):
                if disabled_strategies:
                    res["disabled_strategies"] = dict(sorted(disabled_strategies.items()))
                if res.get("staging_valid") is False:
                    res["input_coverage_valid"] = False
                    res["source_health_failures"] = list(persisted_refs)
                else:
                    res["input_coverage_valid"] = epoch_id is not None and not all_refs
                    res["source_health_failures"] = list(all_refs)
                    if all_refs and res.get("execution_valid") is True:
                        res["degraded"] = True

    for res in results.values():
        if isinstance(res, dict):
            res.setdefault("input_coverage_valid", False)
            res.setdefault("source_health_failures", [])
