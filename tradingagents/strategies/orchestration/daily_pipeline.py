"""Daily multi-cohort execution, screening, candidate validation, and staging pipeline."""
from __future__ import annotations

import json
import logging
import math
import re
import time
import traceback
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable

from tradingagents.strategies.execution.price_source import (
    BarValidationError,
    CandidateBarAttempt,
    CandidateBarResolution,
    GovernedMarketDataError,
)
from tradingagents.strategies.llm_utils import response_memo_scope
from tradingagents.strategies.orchestration.run_outcome import RunOutcome
from tradingagents.strategies.orchestration.source_coverage import (
    aggregate_source_health_failures,
    apply_source_coverage,
)
from tradingagents.strategies.orchestration.trading_calendar import (
    is_session,
    previous_session,
    session_close,
)

logger = logging.getLogger(__name__)

_MAX_GOVERNED_REPORT_ITEMS = 256
_MAX_CANDIDATE_ISSUE_REFERENCES = 256
_MAX_CANDIDATE_ISSUE_COHORTS = 64
_MAX_CANDIDATE_ISSUE_TEXT = 256
_CANDIDATE_ISSUE_REFERENCE_KEYS = frozenset({
    "issue_id", "epoch_id", "session", "dependency_kind",
    "reason_code", "ticker", "affected_cohorts",
})
_CANDIDATE_DEPENDENCY_KINDS = frozenset({"reference_bar", "volatility_history"})
_CANDIDATE_REASON_CODES = frozenset({
    "provider_error", "missing_data", "stale_data", "invalid_data", "insufficient_history",
})
_GOVERNED_FAILURE_KINDS = frozenset({"missing", "incoherent", "invalid", "invalid_benchmark"})
_MARKET_TICKER_RE = re.compile(r"[A-Z0-9][A-Z0-9.^_-]{0,31}")
_COHORT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_EPOCH_ID_RE = re.compile(
    r"(?P<generation>[A-Za-z0-9][A-Za-z0-9_-]{0,127})-(?P<session>[0-9]{4}-[0-9]{2}-[0-9]{2})-[0-9a-f]{16}"
)


def _log_boundary_failure(boundary: str, session: date, error: Exception) -> None:
    """Retain bounded code locations without provider messages or source lines."""
    frames = [
        {"file": frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1][:160],
         "function": frame.f_code.co_name[:160], "line": line}
        for frame, line in traceback.walk_tb(error.__traceback__)
    ][-8:]
    logger.error("%s", json.dumps({
        "event": boundary + "_boundary_failed", "session": session.isoformat(),
        "exception_type": type(error).__name__[:128], "code_frames": frames,
    }))


def qualifying_short_history(
    expected_sessions: tuple[date, ...], observed_sessions: tuple[date, ...]
) -> bool:
    """True when a recent IPO has a clean contiguous suffix shorter than lookback."""
    return (
        bool(observed_sessions)
        and len(observed_sessions) < len(expected_sessions)
        and observed_sessions == expected_sessions[-len(observed_sessions):]
    )


def _short_history_only(references: Iterable[dict[str, object]]) -> bool:
    refs = list(references)
    return bool(refs) and all(
        ref.get("dependency_kind") == "volatility_history"
        and ref.get("reason_code") == "insufficient_history"
        for ref in refs
    )


def _issue_reference(issue: Any, affected_cohorts: Iterable[str]) -> dict[str, object]:
    return {
        "issue_id": str(issue.issue_id),
        "epoch_id": str(issue.epoch_id),
        "session": issue.session.isoformat() if isinstance(issue.session, date) else str(issue.session),
        "dependency_kind": str(issue.dependency_kind),
        "reason_code": str(issue.reason_code),
        "ticker": str(issue.ticker),
        "affected_cohorts": sorted({str(c) for c in affected_cohorts}),
    }


@dataclass
class DailyRunState:
    owner: Any
    trading_date: str
    session: date
    processed_at: datetime
    epoch_id: str | None = None
    results: dict[str, Any] = field(default_factory=dict)
    candidate_issue_references: list[dict[str, object]] = field(default_factory=list)
    candidate_issues_hydrated: bool = False
    governed_summaries_by_cohort: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    completed: list[dict[str, Any]] = field(default_factory=list)
    stage_only: list[dict[str, Any]] = field(default_factory=list)
    execution_needed: list[dict[str, Any]] = field(default_factory=list)
    valid: list[dict[str, Any]] = field(default_factory=list)
    fresh: list[dict[str, Any]] = field(default_factory=list)
    cohort_scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    bundle: Any = None
    outcome_inputs_captured: bool = False
    outcome_price_failures: dict[str, str] = field(default_factory=dict)
    outcome_action_failures: dict[str, str] = field(default_factory=dict)
    first_engine: Any = None
    shared_data: dict[str, Any] = field(default_factory=dict)
    horizon_signals: dict[str, tuple[list[dict], dict, list[Any]]] = field(default_factory=dict)
    governed_reference_bars: dict[str, Any] = field(default_factory=dict)
    candidate_reference_bars: dict[str, Any] = field(default_factory=dict)
    quarantined_tickers: set[str] = field(default_factory=set)
    volatility_quarantines: set[str] = field(default_factory=set)
    uncontained_reference_issue: bool = False
    candidate_bar_quarantines: list[str] = field(default_factory=list)
    shared_volatility_evidence: dict[str, Any] | None = None
    model_deadline: float | None = None
    model_coverage: dict[str, Any] = field(default_factory=lambda: {"complete": True})

    def finalize(self, finalized: dict[str, Any] | None = None) -> dict[str, Any]:
        return finalize_daily_results(self, self.results if finalized is None else finalized)

    def critical_gap(
        self, session: date, processed_at: datetime, results: dict[str, Any], error: Exception, **kwargs: Any
    ) -> dict[str, Any]:
        from .outcome_evidence import capture_outcome_inputs
        capture_outcome_inputs(self)
        return self.finalize(
            self.owner._invalidate_epoch_for_market_data_gap(session, processed_at, results, error, **kwargs)
        )

    def fail_candidates(
        self, reason: str, *, degraded: bool = False, quarantines: object = None
    ) -> dict[str, Any]:
        assign_failures(
            self.results,
            self.valid,
            reason,
            degraded=degraded,
            execution_valid=True,
            staging_valid=False,
            candidate_bar_quarantines=list(self.candidate_bar_quarantines) if quarantines is None else quarantines,
        )
        return self.finalize()


def failure_result(reason: str, **optional: object) -> dict[str, Any]:
    return {"error": True, "invalid_reason": reason, **optional}


def assign_failures(
    results: dict[str, Any], cohorts_or_names: Iterable[object], reason: str, **optional: object
) -> None:
    for item in cohorts_or_names:
        name = item if isinstance(item, str) else item["config"].name
        results[name] = failure_result(reason, **optional)


def filter_horizon_signals(
    horizon_signals: dict[str, tuple[list[dict], dict, list[Any]]], excluded_tickers: set[str]
) -> dict[str, tuple[list[dict], dict, list[Any]]]:
    return {
        horizon: (
            [s for s in signals if str(s.get("ticker", "")).strip().upper() not in excluded_tickers],
            regime,
            health,
        )
        for horizon, (signals, regime, health) in horizon_signals.items()
    }


def finalize_daily_results(state: DailyRunState, finalized: dict[str, Any]) -> dict[str, Any]:
    """Apply canonical per-cohort finalization, source coverage, and outcome coverage."""
    all_cohort_names = sorted(c["config"].name for c in getattr(state.owner, "cohorts", ()))
    if not state.candidate_issues_hydrated:
        by_id: dict[str, dict[str, Any]] = {}
        for ref in state.candidate_issue_references:
            by_id[str(ref["issue_id"])] = dict(ref)
        for res in finalized.values():
            if not isinstance(res, dict):
                continue
            for ref in res.get("candidate_input_issues") or ():
                if not isinstance(ref, dict) or "issue_id" not in ref:
                    continue
                iid = str(ref["issue_id"])
                if iid in by_id:
                    merged = sorted({*by_id[iid].get("affected_cohorts", ()), *ref.get("affected_cohorts", ())})
                    by_id[iid] = {**by_id[iid], "affected_cohorts": merged}
                else:
                    by_id[iid] = dict(ref)
        metric_store = getattr(state.owner, "_metric_store", None)
        if state.epoch_id is not None and metric_store is not None:
            try:
                persisted_issues = metric_store.read_session_candidate_input_issues(state.epoch_id, state.session)
            except ValueError:
                persisted_issues = ()
            for issue in persisted_issues:
                if issue.dependency_kind == "reference_bar" and "local_proven" not in (issue.detail or ""):
                    state.uncontained_reference_issue = True
                if issue.issue_id not in by_id:
                    by_id[issue.issue_id] = _issue_reference(issue, all_cohort_names)
                elif state.completed:
                    merged = sorted({*by_id[issue.issue_id].get("affected_cohorts", ()), *all_cohort_names})
                    by_id[issue.issue_id] = {**by_id[issue.issue_id], "affected_cohorts": merged}
        state.candidate_issue_references[:] = sorted(
            by_id.values(),
            key=lambda r: (str(r["session"]), str(r["dependency_kind"]), str(r["ticker"]), str(r["issue_id"])),
        )
        state.candidate_issues_hydrated = True

    for name, result in finalized.items():
        if not isinstance(result, dict):
            continue
        result.setdefault("degraded", False)
        result.setdefault("execution_valid", not bool(result.get("error")))
        result.setdefault("staging_valid", not bool(result.get("error")) and not bool(result["degraded"]))
        result.setdefault("candidate_bar_quarantines", [])
        references = [ref for ref in state.candidate_issue_references if name in ref.get("affected_cohorts", ())]
        if references:
            result["candidate_input_issues"] = references
            if not _short_history_only(references):
                result["degraded"] = True
                result["staging_valid"] = False
            result["candidate_bar_quarantines"] = sorted({
                *result["candidate_bar_quarantines"],
                *(
                    str(r["ticker"]) for r in references
                    if r["dependency_kind"] == "reference_bar"
                    and not (result.get("error") and str(r["ticker"]) in state.governed_reference_bars)
                ),
            })

    apply_source_coverage(state, finalized)
    from .outcome_evidence import outcome_coverage
    for cohort in getattr(state.owner, "cohorts", ()):
        if "executor" not in cohort or "ledger" not in cohort:
            continue
        result = finalized.get(cohort["config"].name)
        if not isinstance(result, dict) or state.epoch_id is None:
            continue
        coverage = outcome_coverage(cohort["executor"], state.session)
        result["outcome_coverage_valid"] = coverage["valid"]
        result["outcome_evidence_failures"] = coverage["failures"]
        decision = cohort["ledger"].committee_decision(
            state.session,
            state.epoch_id,
            str(cohort["engine"].ar_config.get("paper_ledger", {}).get(
                "policy_id", "foundation-" + cohort["config"].horizon
            )),
        )
        if decision is not None:
            result["committee_decision_status"] = decision["status"]
            if decision["status"].get("degraded"):
                result["degraded"] = True
        if not coverage["valid"]:
            result["degraded"] = True
    return finalized


_ISSUE_ID_RE = re.compile(r"(?:candidate_input_issue|cissue)_[0-9a-f]{16,64}")


def aggregate_candidate_input_issues(
    results: dict, trading_date: str | None = None
) -> list[dict[str, object]]:
    if not isinstance(results, dict) or len(results) > _MAX_CANDIDATE_ISSUE_COHORTS:
        raise ValueError("candidate input issue reference collection is invalid")
    normalized: dict[str, dict[str, object]] = {}
    for cohort_name, result in sorted(results.items()):
        if not isinstance(result, dict) or not result.get("candidate_input_issues"):
            continue
        refs = result["candidate_input_issues"]
        if not isinstance(refs, (list, tuple)) or len(refs) > _MAX_CANDIDATE_ISSUE_REFERENCES:
            raise ValueError("candidate input issue reference collection is invalid")
        for ref in refs:
            if not isinstance(ref, dict) or not _CANDIDATE_ISSUE_REFERENCE_KEYS.issubset(ref):
                raise ValueError("candidate input issue reference shape is invalid")
            issue_id = ref["issue_id"]
            epoch_id = ref["epoch_id"]
            session_val = ref["session"]
            ticker_val = ref["ticker"]
            if (
                not isinstance(issue_id, str) or not _ISSUE_ID_RE.fullmatch(issue_id)
                or not isinstance(epoch_id, str) or not _EPOCH_ID_RE.fullmatch(epoch_id)
                or not isinstance(ticker_val, str) or not _MARKET_TICKER_RE.fullmatch(ticker_val)
                or not isinstance(session_val, str)
            ):
                raise ValueError("candidate input issue identifier invalid")
            try:
                if date.fromisoformat(session_val).isoformat() != session_val:
                    raise ValueError("candidate input issue session invalid")
            except ValueError:
                raise ValueError("candidate input issue session invalid") from None
            if trading_date is not None and session_val != trading_date:
                raise ValueError("candidate input issue session mismatch")
            if ref["dependency_kind"] not in _CANDIDATE_DEPENDENCY_KINDS:
                raise ValueError("candidate input issue dependency_kind invalid")
            if ref["reason_code"] not in _CANDIDATE_REASON_CODES:
                raise ValueError("candidate input issue reason_code invalid")
            raw_cohorts = ref.get("affected_cohorts", (cohort_name,))
            if not isinstance(raw_cohorts, (list, tuple)) or not raw_cohorts:
                raise ValueError("candidate input issue affected_cohorts invalid")
            if any(not isinstance(c, str) or not _COHORT_ID_RE.fullmatch(c) for c in raw_cohorts):
                raise ValueError("candidate input issue affected_cohorts invalid")
            affected = sorted(set(raw_cohorts))
            if issue_id in normalized:
                merged = sorted(set(normalized[issue_id]["affected_cohorts"]) | set(affected))
                normalized[issue_id]["affected_cohorts"] = merged
            else:
                normalized[issue_id] = {
                    "issue_id": issue_id,
                    "epoch_id": epoch_id,
                    "session": session_val,
                    "dependency_kind": str(ref["dependency_kind"]),
                    "reason_code": str(ref["reason_code"]),
                    "ticker": ticker_val,
                    "affected_cohorts": affected,
                }
    return sorted(
        normalized.values(),
        key=lambda r: (str(r["session"]), str(r["dependency_kind"]), str(r["ticker"]), str(r["issue_id"])),
    )


def canonical_candidate_input_issue_summaries(
    value: object, trading_date: str
) -> list[dict[str, object]]:
    if not isinstance(value, (list, tuple)) or not value or len(value) > _MAX_CANDIDATE_ISSUE_REFERENCES:
        raise ValueError("candidate input issue reference collection is invalid")
    cohort_names: set[str] = set()
    for ref in value:
        if not isinstance(ref, dict) or not isinstance(ref.get("affected_cohorts"), (list, tuple)):
            raise ValueError("candidate input issue reference shape is invalid")
        cohort_names.update(str(c) for c in ref["affected_cohorts"])
    synthetic = {name: {"candidate_input_issues": []} for name in sorted(cohort_names)}
    for ref in value:
        for name in ref["affected_cohorts"]:
            synthetic[str(name)]["candidate_input_issues"].append(ref)
    return aggregate_candidate_input_issues(synthetic, trading_date)


def aggregate_governed_reporting(results: dict) -> tuple[list[dict[str, object]], dict[str, str]]:
    failures: dict[str, str] = {}
    for cohort_name in sorted(k for k in results if isinstance(k, str)):
        result = results[cohort_name]
        if not isinstance(result, dict):
            continue
        raw_failures = result.get("governed_failure_map", {})
        if isinstance(raw_failures, dict):
            for ticker, failure in list(raw_failures.items())[:_MAX_GOVERNED_REPORT_ITEMS]:
                if isinstance(ticker, str) and isinstance(failure, str) and ticker:
                    failures[ticker] = failure
    return [], failures


def count_failed_cohorts(results: dict) -> tuple[int, int, list[str]]:
    failed = sorted(
        name for name, result in results.items()
        if isinstance(result, dict)
        and (result.get("error") or result.get("valid") is False or bool(result.get("invalid_reason")))
    )
    return len(failed), len(results), failed


def count_degraded_cohorts(results: dict) -> tuple[int, int, list[str]]:
    degraded = sorted(
        name for name, result in results.items()
        if isinstance(result, dict) and result.get("degraded") and result.get("execution_valid") is True
    )
    return len(degraded), len(results), degraded


def partition_daily_replay(state: DailyRunState) -> dict[str, Any] | None:
    """Partition complete replay, stage-only, and fresh execution work."""
    owner, session = state.owner, state.session
    tampered_issues = False
    try:
        existing_issues = (
            owner._metric_store.read_session_candidate_input_issues(state.epoch_id, session)
            if state.epoch_id is not None else ()
        )
    except ValueError as error:
        _log_boundary_failure("partition_daily_replay", session, error)
        existing_issues = ()
        tampered_issues = True
        all_cohorts_for_tamper = sorted(c["config"].name for c in owner.cohorts)
        try:
            with owner._metric_store.db.connect(readonly=True) as conn:
                rows = conn.execute(
                    """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json
                       FROM candidate_input_issues WHERE epoch_id = ? AND session = ?
                       ORDER BY dependency_kind, ticker""",
                    (state.epoch_id, session.isoformat()),
                ).fetchall()
            for r_id, r_ep, r_sess, r_dep, r_tk, r_json in rows:
                try:
                    raw = json.loads(r_json) if r_json else {}
                except ValueError:
                    raw = {}
                r_code = raw.get("reason_code") if isinstance(raw, dict) and raw.get("reason_code") in _CANDIDATE_REASON_CODES else "invalid_data"
                state.candidate_issue_references.append({
                    "issue_id": str(r_id),
                    "epoch_id": str(r_ep),
                    "session": str(r_sess),
                    "dependency_kind": str(r_dep),
                    "reason_code": str(r_code),
                    "ticker": str(r_tk),
                    "affected_cohorts": all_cohorts_for_tamper,
                })
        except Exception:
            pass
    ref_bar_quarantines = sorted(
        issue.ticker for issue in existing_issues if issue.dependency_kind == "reference_bar"
    )
    all_cohort_names = sorted(c["config"].name for c in owner.cohorts)
    non_ipo_issues = [
        issue for issue in existing_issues
        if not (issue.dependency_kind == "volatility_history" and issue.reason_code == "insufficient_history")
    ]
    complete_replays: dict[str, Any] = {}
    for cohort in owner.cohorts:
        name, ledger = cohort["config"].name, cohort["ledger"]
        invalid_reason = ledger.session_failed(session) or ledger.session_invalid_reason(session)
        if invalid_reason:
            state.results[name] = failure_result(invalid_reason)
            continue
        snapshots = ledger.read_snapshots(session, session, epoch_id=state.epoch_id, valid_only=True)
        horizon = cohort["config"].horizon
        policy_id = str(
            cohort["engine"].ar_config.get("paper_ledger", {}).get("policy_id", f"foundation-{horizon}")
        )
        p0_complete = ledger.session_completed(session)
        staging_complete = ledger.staging_completed(session, state.epoch_id, policy_id)
        if len(snapshots) == 1 and p0_complete and staging_complete:
            replay_signals = (
                ledger.read_policy_staging_signals(session, state.epoch_id, policy_id)
                if cohort.get("size_profile") is not None
                and isinstance(cohort["engine"].ar_config.get("portfolio_policy"), dict)
                else ledger.read_signals(session, session, epoch_id=state.epoch_id, policy_id=policy_id)
            )
            state.completed.append(cohort)
            fills = ledger.read_fills(session, session)
            complete_replays[name] = {
                "signals": [signal.__dict__ for signal in replay_signals],
                "recommendations": [],
                "intents_staged": [],
                "cutoff_late": [],
                "regime": {},
                "account": snapshots[0].__dict__,
                "trades_opened": [f.fill_id for f in fills if f.side in {"buy", "short"}],
                "trades_closed": [f.fill_id for f in fills if f.side in {"sell", "cover"}],
                "replayed": True,
                "error": False,
                "degraded": bool(non_ipo_issues),
                "execution_valid": True,
                "staging_valid": not non_ipo_issues,
                "candidate_bar_quarantines": ref_bar_quarantines,
                "governed_bar_recoveries": [],
                "governed_failure_map": {},
                **({"candidate_input_issues": [_issue_reference(i, all_cohort_names) for i in existing_issues]} if existing_issues else {}),
            }
        elif len(snapshots) == 1 and p0_complete:
            cohort["marked_account"] = snapshots[0]
            state.stage_only.append(cohort)
        else:
            state.execution_needed.append(cohort)
            state.fresh.append(cohort)
    state.results.update(complete_replays)
    state.valid.extend(state.stage_only)
    if tampered_issues:
        return state.fail_candidates("candidate reference-bar validation failed", degraded=True)
    return None


def _record_due_outcomes(state: DailyRunState, cohorts: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    from .outcome_evidence import capture_outcome_inputs
    capture_outcome_inputs(state)
    seen_outcome_ids: set[str] = set()
    for cohort in cohorts:
        executor = cohort["executor"]
        if not executor.due_outcome_signals(state.session, state.epoch_id):
            continue
        try:
            executor.record_due_outcomes(state.session, state.epoch_id, {}, seen_outcome_ids=seen_outcome_ids)
        except Exception as error:
            _log_boundary_failure("due_outcomes", state.session, error)
            raise
    return None


class _CrossCohortP0Abort(Exception):
    """Internal control-flow signal to roll back a cross-cohort P0 transaction."""


def run_governed_execution(state: DailyRunState) -> dict[str, Any] | None:
    """Fetch, validate, and execute the governed session boundary atomically."""
    from tradingagents.strategies.orchestration.session_executor import (
        MARKET_DATA_GAP_ERRORS,
        CorporateActionBatchError,
        SessionInputAcquisitionError,
        SessionExecutor,
    )

    owner, session = state.owner, state.session
    if state.fresh:
        from .runtime_recovery import require_acquisition_allowed
        require_acquisition_allowed("execution_inputs")
        benchmarks: set[str] = set()
        for cohort in state.fresh:
            name, executor = cohort["config"].name, cohort["executor"]
            required = set(executor.required_tickers(session, state.epoch_id))
            benchmarks.update(executor.benchmark_symbols)
            state.cohort_scopes[name] = tuple(sorted(required | set(executor.benchmark_symbols)))
        governed_tickers = tuple(sorted({t for scope in state.cohort_scopes.values() for t in scope}))
        memberships: dict[str, set[str]] = {}
        for cohort in owner.cohorts:
            name, executor = cohort["config"].name, cohort["executor"]
            required = set(executor.required_tickers(session, state.epoch_id))
            for ticker in sorted((required | set(executor.benchmark_symbols)) & set(governed_tickers)):
                memberships.setdefault(ticker, set()).add(name)
        cohort_ids = {ticker: tuple(sorted(memberships[ticker])) for ticker in governed_tickers}
        continuity_requirements: dict[date, set[str]] = {}
        pending_dividends = {}
        for cohort in state.fresh:
            for action_session, tickers in cohort["ledger"].inventory_action_requirements(session).items():
                continuity_requirements.setdefault(action_session, set()).update(tickers)
            for action in cohort["ledger"].pending_dividend_actions():
                pending_dividends.setdefault(action.action_id, action)
        try:
            state.bundle = SessionExecutor.fetch_input_bundle(
                session,
                governed_tickers,
                owner._price_source,
                tuple(sorted(benchmarks)),
                metric_store=owner._metric_store,
                epoch_id=state.epoch_id,
                cohort_ids_by_ticker=cohort_ids,
                processed_at=state.processed_at,
                persist=True,
                continuity_requirements={d: tuple(sorted(ts)) for d, ts in continuity_requirements.items()},
                dividend_actions=tuple(pending_dividends[k] for k in sorted(pending_dividends)),
            )
            if state.bundle.governed_failure_map:
                raise GovernedMarketDataError(state.bundle.governed_failure_map)
            SessionExecutor.validate_shared_action_response(
                state.bundle.actions, state.bundle.tickers, session
            )
            state.processed_at = datetime.now(timezone.utc)
        except GovernedMarketDataError as error:
            _log_boundary_failure("governed_market_data", session, error)
            state.outcome_price_failures.update(error.failure_map)
            assign_failures(state.results, state.fresh, "critical_market_data_gap")
            return state.critical_gap(
                session, state.processed_at, state.results, error,
                raw_bars={}, reason="critical_market_data_gap",
                governed_failure_map=dict(error.failure_map),
            )
        except SessionInputAcquisitionError as error:
            state.bundle = error.bundle
            state.outcome_price_failures.update(error.bundle.governed_failure_map)
            state.outcome_action_failures.update(error.action_failures)
            reason = "shared session input fetch failed"
            assign_failures(state.results, state.fresh, reason)
            return state.critical_gap(
                session, state.processed_at, state.results, error,
                raw_bars=error.bundle.bars, reason=reason,
                governed_failure_map=dict(error.bundle.governed_failure_map),
            )
        except CorporateActionBatchError as error:
            corporate_errors = {}
            reason = "invalid corporate action batch: " + "; ".join(sorted(set(error.errors)))
            for cohort in state.fresh:
                name = cohort["config"].name
                state.results[name] = failure_result(reason)
                corporate_errors[name] = error
            return state.critical_gap(
                session, state.processed_at, state.results, error,
                raw_bars=state.bundle.bars if state.bundle is not None else {},
                reason="critical_market_data_gap", corporate_action_errors=corporate_errors,
            )
        except MARKET_DATA_GAP_ERRORS as error:
            _log_boundary_failure("shared_session_input", session, error)
            reason = "shared session input fetch failed"
            assign_failures(state.results, state.fresh, reason)
            return state.critical_gap(
                session, state.processed_at, state.results, error, raw_bars={}, reason=reason,
            )
        except Exception as error:
            _log_boundary_failure("shared_session_input", session, error)
            raise

        from .outcome_evidence import capture_outcome_inputs
        capture_outcome_inputs(state)

        preflight_gap_error: Exception | None = None
        corporate_errors = {}
        for cohort in state.fresh:
            name, executor = cohort["config"].name, cohort["executor"]
            governed = tuple(sorted(set(executor.required_tickers(session, state.epoch_id)) | set(executor.benchmark_symbols)))
            try:
                executor.validate_execution_input_bundle(
                    session, state.epoch_id, state.bundle.for_tickers(governed), state.processed_at
                )
            except CorporateActionBatchError as error:
                reason = "invalid corporate action batch: " + "; ".join(sorted(set(error.errors)))
                state.results[name], corporate_errors[name] = failure_result(reason), error
                if preflight_gap_error is None:
                    preflight_gap_error = error
            except MARKET_DATA_GAP_ERRORS as error:
                _log_boundary_failure("market_data_validation", session, error)
                state.results[name] = failure_result(f"market data validation failed: {error}")
                if preflight_gap_error is None:
                    preflight_gap_error = error
        if preflight_gap_error is not None:
            return state.critical_gap(
                session, state.processed_at, state.results, preflight_gap_error,
                raw_bars=state.bundle.bars, reason="critical_market_data_gap",
                corporate_action_errors=corporate_errors,
            )

    early = _record_due_outcomes(state, state.completed)
    if early is not None:
        return early
    if not state.execution_needed and not state.stage_only:
        return state.finalize()

    execution_gap_error: Exception | None = None
    execution_ca_errors: dict[str, Any] = {}
    if state.bundle is not None and state.fresh:
        tx_cm = (
            owner.generation_db.transaction(immediate=True)
            if getattr(owner, "generation_db", None) is not None
            else state.fresh[0]["ledger"].transaction()
        )
        fresh_valid: list[tuple[dict[str, Any], Any]] = []
        try:
            with tx_cm:
                for cohort in state.fresh:
                    name = cohort["config"].name
                    lifecycle = cohort["executor"].execute_open_and_mark(
                        session, state.epoch_id, state.bundle.for_tickers(state.cohort_scopes[name]),
                        {}, state.processed_at,
                    )
                    if not lifecycle.valid or lifecycle.snapshot is None:
                        state.results[name] = failure_result(lifecycle.invalid_reason)
                        if isinstance(lifecycle.error, MARKET_DATA_GAP_ERRORS):
                            execution_gap_error = lifecycle.error
                            if isinstance(lifecycle.error, CorporateActionBatchError):
                                execution_ca_errors[name] = lifecycle.error
                        raise _CrossCohortP0Abort()
                    fresh_valid.append((cohort, lifecycle.snapshot))
        except _CrossCohortP0Abort:
            for cohort in state.fresh:
                cohort["ledger"].clear_session_opening_equity(session)
            if execution_gap_error is not None:
                return state.critical_gap(
                    session, state.processed_at, state.results, execution_gap_error,
                    raw_bars=state.bundle.bars, reason="critical_market_data_gap",
                    corporate_action_errors=execution_ca_errors or None,
                )
            for cohort in state.fresh:
                state.results.setdefault(cohort["config"].name, failure_result("cross-cohort P0 execution aborted"))
            return state.finalize()
        except BaseException:
            for cohort in state.fresh:
                cohort["ledger"].clear_session_opening_equity(session)
            raise
        for cohort, snapshot in fresh_valid:
            cohort["marked_account"] = snapshot
            state.valid.append(cohort)

    if not state.valid:
        return state.finalize()
    return _record_due_outcomes(state, state.valid)


def _include_retained_late_signals(
    state: DailyRunState, horizon: str, signals: list[dict], health: list[Any],
) -> tuple[list[dict], list[Any]]:
    from tradingagents.strategies.orchestration.event_identity import (
        ACTIVE_STRATEGY_NAMES, canonical_event_key,
    )

    def identity(signal: dict) -> tuple[str, str]:
        strategy = signal["strategy"]
        metadata = signal.get("metadata", {})
        key = metadata.get("event_key") if strategy not in ACTIVE_STRATEGY_NAMES else None
        return strategy, str(key or canonical_event_key(strategy, signal["ticker"], metadata, state.session))

    retained: dict[tuple[str, str], dict] = {}
    for cohort in [*state.valid, *state.completed]:
        if cohort["config"].horizon != horizon:
            continue
        for signal in cohort["engine"].pending_late_signals(state.session, state.epoch_id):
            retained.setdefault(identity(signal), signal)
    if not retained:
        return signals, health
    combined = [retained[k] for k in sorted(retained)]
    combined.extend(s for s in signals if identity(s) not in retained)
    counts: dict[str, int] = {}
    for strategy, _ in retained:
        counts[strategy] = counts.get(strategy, 0) + 1
    health = [
        replace(r, evidence={**r.evidence, "retained_late_candidates": counts[r.strategy]})
        if r.strategy in counts else r
        for r in health
    ]
    return combined, health


def _persist_screen_health(state: DailyRunState) -> dict[str, Any] | None:
    owner = state.owner
    for horizon, (_signals, _regime, health) in sorted(state.horizon_signals.items()):
        try:
            ok = owner._persist_horizon_health(health, state.session, owner._policy_id_for_horizon(horizon))
        except ValueError as error:
            if state.completed and "immutable health_id" in str(error):
                tickers = sorted({
                    str(s.get("ticker", "")).strip().upper()
                    for sigs, _, _ in state.horizon_signals.values()
                    for s in sigs
                    if str(s.get("ticker", "")).strip()
                })
                suffix = f": {','.join(tickers)}" if tickers else ""
                return state.fail_candidates(
                    f"deterministic candidate replay identity conflict{suffix}", degraded=False
                )
            raise
        if not ok:
            assign_failures(state.results, state.valid, "unclassified_strategy_silence")
            return state.finalize()
    return None


def _validate_candidate_identities(state: DailyRunState) -> dict[str, Any] | None:
    """Validate candidate signal event_key identity before any candidate-bar I/O."""
    from tradingagents.strategies.orchestration.event_identity import (
        ACTIVE_STRATEGY_NAMES,
        canonical_event_key,
    )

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
            explicit_key = metadata.get("event_key")
            try:
                if explicit_key and strategy not in ACTIVE_STRATEGY_NAMES:
                    event_key = str(explicit_key)
                else:
                    event_key = canonical_event_key(strategy, ticker, metadata, state.session)
            except (TypeError, ValueError):
                return state.fail_candidates("candidate identity is incomplete", degraded=False)
            h_keys.setdefault((strategy, ticker, direction), set()).add(event_key)

    if state.completed and state.epoch_id is not None:
        for cohort in state.completed:
            cohort_horizon = cohort["config"].horizon
            h_keys = screened_by_horizon.get(cohort_horizon)
            if not h_keys:
                continue
            ledger = cohort.get("ledger")
            if ledger is None or not callable(getattr(ledger, "read_signals", None)):
                continue
            persisted = ledger.read_signals(
                start_session=state.session, end_session=state.session, epoch_id=state.epoch_id
            )
            for row in persisted:
                key = (row.strategy, row.ticker, row.direction)
                if key in h_keys and row.event_key not in h_keys[key]:
                    return state.fail_candidates(
                        f"deterministic candidate replay identity conflict: {row.ticker}", degraded=False
                    )
    return None


def run_horizon_screening(state: DailyRunState) -> dict[str, Any] | None:
    """Fetch shared Tier-2 data once, screen each horizon under shared ResponseMemo, and load P0 bars."""
    from tradingagents.strategies.orchestration.multi_strategy_engine import (
        hold_incomplete_model_sample, model_sample_incomplete,
    )
    from tradingagents.strategies.runtime_deadline import (
        current_model_deadline, model_budget, model_phase_budget_seconds,
    )

    owner, session = state.owner, state.session
    state.first_engine = owner.cohorts[0]["engine"]
    lookback_start = (datetime.strptime(state.trading_date, "%Y-%m-%d") - timedelta(days=90)).strftime("%Y-%m-%d")

    from .runtime_recovery import require_acquisition_allowed
    require_acquisition_allowed("shared_sources")
    state.shared_data = state.first_engine._fetch_all_data(lookback_start, state.trading_date)
    if not isinstance(state.shared_data, dict):
        return state.fail_candidates("shared_source_bundle_invalid")
    yfinance_inputs = state.shared_data.get("yfinance")
    shared_prices = yfinance_inputs.get("prices", {}) if isinstance(yfinance_inputs, dict) else {}
    if isinstance(shared_prices, dict):
        state.first_engine.data_acquisition.price_cache.update(shared_prices)

    logger.info("Shared data fetched: %s", list(state.shared_data.keys()))
    allowance = model_phase_budget_seconds(owner._base_config)
    outer_deadline = current_model_deadline()
    state.model_deadline = min(
        time.monotonic() + allowance,
        state.model_deadline if state.model_deadline is not None else float("inf"),
        outer_deadline if outer_deadline is not None else float("inf"),
    )
    horizons = tuple(sorted({c["config"].horizon for c in state.valid}))
    require_acquisition_allowed("screening")
    with response_memo_scope():
        for horizon in horizons:
            with model_budget(state.model_deadline):
                signals, regime, health = owner._screen_for_horizon(
                    state.shared_data, state.trading_date, horizon
                )
            try:
                signals, health = _include_retained_late_signals(state, horizon, signals, health)
            except (KeyError, TypeError, ValueError):
                logger.error("Retained candidate evidence invalid for %s/%s", state.trading_date, horizon)
                return state.fail_candidates("retained_candidate_evidence_invalid")
            state.horizon_signals[horizon] = (signals, regime, health)
            logger.info("Horizon %s: %d signals", horizon, len(signals))

    combined = [s for signals, _, _ in state.horizon_signals.values() for s in signals]
    phase_health = [r for _, _, health in state.horizon_signals.values() for r in health]
    if model_sample_incomplete(combined, phase_health):
        state.model_coverage = {"complete": False, "reason": "model_deadline_exhausted"}
        for horizon, (signals, regime, health) in state.horizon_signals.items():
            _, health = hold_incomplete_model_sample(combined, health, incomplete=True)
            state.horizon_signals[horizon] = (signals, regime, health)

    health_failure = _persist_screen_health(state)
    if health_failure is not None:
        return health_failure

    identity_failure = _validate_candidate_identities(state)
    if identity_failure is not None:
        return identity_failure

    try:
        for cohort in [*state.valid, *state.completed]:
            name = getattr(cohort.get("config"), "name", None)
            cohort_bundle = (
                state.bundle.for_tickers(state.cohort_scopes[name])
                if state.bundle is not None and name in state.cohort_scopes
                else state.bundle
            )
            bars = (
                cohort["executor"].validated_execution_reference_bars(session, state.epoch_id, cohort_bundle)
                if cohort_bundle is not None
                else cohort["executor"].validated_execution_reference_bars(session, state.epoch_id)
            )
            for ticker, bar in bars.items():
                existing = state.governed_reference_bars.get(ticker)
                if existing is not None and existing != bar:
                    raise ValueError(f"conflicting governed execution bar for {ticker}/{session}")
                state.governed_reference_bars[ticker] = bar
    except Exception as error:
        _log_boundary_failure("governed_reference_bars", session, error)
        raise
    return None


def _all_signals(state: DailyRunState) -> list[dict]:
    return [s for signals, _, _ in state.horizon_signals.values() for s in signals]


def _affected_cohorts_for_ticker(state: DailyRunState, ticker: str) -> list[str]:
    horizons = {
        h for h, (sigs, _, _) in state.horizon_signals.items()
        if any(str(s.get("ticker", "")).strip().upper() == ticker for s in sigs)
    }
    cohorts = sorted(c["config"].name for c in state.owner.cohorts if c["config"].horizon in horizons)
    return cohorts or sorted(c["config"].name for c in state.owner.cohorts)


def _record_skipped_candidate(
    state: DailyRunState, *, dependency_kind: str, ticker: str, reason_code: str, detail: str = ""
) -> None:
    issue = state.owner._metric_store.record_candidate_input_issue(
        epoch_id=state.epoch_id,
        session=state.session,
        dependency_kind=dependency_kind,
        ticker=ticker,
        reason_code=reason_code,
        detail=detail,
    )
    affected = _affected_cohorts_for_ticker(state, ticker)
    ref = _issue_reference(issue, affected)
    if not any(r["issue_id"] == ref["issue_id"] for r in state.candidate_issue_references):
        state.candidate_issue_references.append(ref)


def _reuse_persisted_candidate_bars(
    state: DailyRunState, candidate_only: set[str]
) -> set[str]:
    """On partial replay, reuse persisted reference_bar issues and raw marks from DB without I/O."""
    from tradingagents.strategies.execution.models import MarketBar

    unresolved = set(candidate_only)
    if not state.completed or state.epoch_id is None:
        return unresolved
    for issue in state.owner._metric_store.read_session_candidate_input_issues(state.epoch_id, state.session):
        if issue.dependency_kind == "reference_bar" and issue.ticker in unresolved:
            state.quarantined_tickers.add(issue.ticker)
            if not issue.detail or "local_proven" not in issue.detail:
                state.uncontained_reference_issue = True
            ref = _issue_reference(issue, _affected_cohorts_for_ticker(state, issue.ticker))
            if not any(r["issue_id"] == ref["issue_id"] for r in state.candidate_issue_references):
                state.candidate_issue_references.append(ref)
            unresolved.discard(issue.ticker)
    if not unresolved:
        return unresolved
    owner_cache = getattr(state.owner, "_resolved_candidate_bars", None)
    if isinstance(owner_cache, dict):
        for ticker in sorted(unresolved):
            cached_bar = owner_cache.get((state.epoch_id, state.session, ticker))
            if cached_bar is not None:
                state.candidate_reference_bars[ticker] = cached_bar
                unresolved.discard(ticker)
    if not unresolved:
        return unresolved
    for cohort in state.completed:
        ledger = cohort.get("ledger")
        conn = getattr(ledger, "connection", None) or getattr(ledger, "_connection", None)
        if conn is None:
            continue
        for ticker in sorted(unresolved):
            row = conn.execute(
                """SELECT open, high, low, close, source, observed_at, adjusted
                   FROM marks WHERE ticker = ? AND session = ? AND adjusted = 0""",
                (ticker, state.session.isoformat()),
            ).fetchone()
            if row is not None and all(row[i] is not None for i in range(4)):
                state.candidate_reference_bars[ticker] = MarketBar(
                    ticker=ticker,
                    session=state.session,
                    open=Decimal(str(row[0])),
                    high=Decimal(str(row[1])),
                    low=Decimal(str(row[2])),
                    close=Decimal(str(row[3])),
                    source=str(row[4]),
                    fetched_at=datetime.fromisoformat(str(row[5])),
                    adjusted=bool(row[6]),
                )
                unresolved.discard(ticker)
        if not unresolved:
            break
    return unresolved


def run_candidate_reference_validation(state: DailyRunState) -> dict[str, Any] | None:
    """Resolve non-held candidate SIP bars; isolate single-ticker misses cleanly."""
    from tradingagents.strategies.orchestration.session_executor import ensure_reference_bars

    # Detect stored candidate-vs-governed classification conflicts BEFORE subtracting governed tickers,
    # and fail closed cleanly if any persisted candidate_input_issues row has been tampered with.
    try:
        if state.completed and state.epoch_id is not None:
            metric_store = getattr(state.owner, "_metric_store", None)
            if metric_store is not None:
                for issue in metric_store.read_session_candidate_input_issues(state.epoch_id, state.session):
                    if issue.dependency_kind == "reference_bar" and issue.ticker in state.governed_reference_bars:
                        return state.fail_candidates(
                            f"candidate/governed classification conflict: {issue.ticker}", degraded=False
                        )
            owner_cache = getattr(state.owner, "_resolved_candidate_bars", None)
            if isinstance(owner_cache, dict):
                for (eid, sess, tk) in list(owner_cache):
                    if eid == state.epoch_id and sess == state.session and tk in state.governed_reference_bars:
                        return state.fail_candidates(
                            f"candidate/governed classification conflict: {tk}", degraded=False
                        )
    except Exception as error:
        _log_boundary_failure("candidate_reference_resolution", state.session, error)
        return state.fail_candidates("candidate reference-bar validation failed", degraded=True)

    signals = _all_signals(state)
    signal_tickers = {
        str(s.get("ticker", "")).strip().upper() for s in signals if str(s.get("ticker", "")).strip()
    }
    candidate_only = signal_tickers - set(state.governed_reference_bars)
    if not candidate_only:
        return None
    try:
        unresolved = _reuse_persisted_candidate_bars(state, candidate_only)
    except Exception as error:
        _log_boundary_failure("candidate_reference_resolution", state.session, error)
        return state.fail_candidates("candidate reference-bar validation failed", degraded=True)
    if not unresolved:
        if state.quarantined_tickers:
            state.horizon_signals = filter_horizon_signals(state.horizon_signals, state.quarantined_tickers)
        state.candidate_bar_quarantines = sorted(state.quarantined_tickers)
        return None
    from .runtime_recovery import require_acquisition_allowed
    require_acquisition_allowed("candidate_bars")
    max_age = timedelta(
        hours=float(
            state.owner._base_config.get("autoresearch", {})
            .get("paper_ledger", {})
            .get("bar_max_age_hours", 24)
        )
    )
    try:
        resolver = getattr(state.owner._price_source, "resolve_candidate_daily_bars", None)
        if callable(resolver):
            resolution = resolver(sorted(unresolved), state.session, state.processed_at, max_age)
        else:
            strict = ensure_reference_bars(
                state.owner._price_source, unresolved, state.session, state.processed_at, max_age
            )
            resolution = CandidateBarResolution(
                bars={(t, state.session): bar for t, bar in strict.items()},
                attempts=tuple(
                    CandidateBarAttempt(
                        t, state.session, 1, bar.source, bar.fetched_at,
                        bar.open, bar.high, bar.low, bar.close, None,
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
                    f"candidate/governed classification conflict: {ticker}", degraded=False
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
                raise ValueError(f"candidate bar does not match final successful attempt for {ticker}")
            bar_tickers.add(ticker)
        quarantined = set(resolution.quarantined_tickers)
        if (bar_tickers & quarantined) or not (quarantined <= unresolved) or (bar_tickers | quarantined) != unresolved:
            raise ValueError("contradictory candidate bar resolution")
        for ticker in sorted(quarantined):
            final_attempt = attempts_by_ticker.get(ticker)
            if final_attempt is None or final_attempt.validation_error is None:
                raise ValueError(f"quarantined candidate missing failed attempt for {ticker}")
        owner_cache = getattr(state.owner, "_resolved_candidate_bars", None)
        if not isinstance(owner_cache, dict):
            owner_cache = {}
            setattr(state.owner, "_resolved_candidate_bars", owner_cache)
        for (ticker, _bar_session), bar in resolution.bars.items():
            state.candidate_reference_bars[ticker] = bar
            if state.epoch_id is not None:
                owner_cache[(state.epoch_id, state.session, ticker)] = bar
        local_failures = getattr(resolution, "local_failures", None) or {}
        for ticker in sorted(quarantined):
            state.quarantined_tickers.add(ticker)
            attempt = attempts_by_ticker.get(ticker)
            err_text = str(attempt.validation_error or "") if attempt else ""
            local_reason = local_failures.get(ticker)
            if local_reason in _CANDIDATE_REASON_CODES:
                reason_code = local_reason
                detail = f"local_proven:{local_reason}"
            else:
                state.uncontained_reference_issue = True
                if err_text.startswith("missing "):
                    reason_code = "missing_data"
                elif err_text.startswith("provider_error "):
                    reason_code = "provider_error"
                elif err_text.startswith(("stale ", "pre-close ")):
                    reason_code = "stale_data"
                else:
                    reason_code = "invalid_data"
                detail = err_text
            _record_skipped_candidate(
                state, dependency_kind="reference_bar", ticker=ticker,
                reason_code=reason_code, detail=detail,
            )
    except Exception as error:
        _log_boundary_failure("candidate_reference_resolution", state.session, error)
        return state.fail_candidates("candidate reference-bar validation failed", degraded=True)

    if state.quarantined_tickers:
        state.horizon_signals = filter_horizon_signals(state.horizon_signals, state.quarantined_tickers)
    state.candidate_bar_quarantines = sorted(state.quarantined_tickers)
    return None


def _classify_volatility_reason(price_cache: dict[str, Any], ticker: str, expected_sessions: tuple[date, ...]) -> str:
    import pandas as pd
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
    if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)) or float(v) <= 0 for v in closes):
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
    if obs_tuple[-len(expected_sessions):] != expected_sessions:
        return "stale_data" if obs_tuple[-1] < expected_sessions[-1] else "missing_data"
    return "invalid_data"


def _invalid_volatility_tickers(
    price_cache: dict[str, Any], tickers: set[str], *, lookback: int, floor: float, expected_sessions: tuple[date, ...]
) -> list[str]:
    from tradingagents.strategies.trading.portfolio_policy import build_annualized_volatility_evidence
    invalid = []
    for ticker in sorted(tickers):
        try:
            build_annualized_volatility_evidence(
                price_cache, (ticker,), lookback_sessions=lookback, floor=floor, expected_sessions=expected_sessions
            )
        except (TypeError, ValueError, OverflowError):
            invalid.append(ticker)
    return invalid


def run_candidate_volatility_validation(state: DailyRunState) -> dict[str, Any] | None:
    """Resolve portfolio-policy volatility evidence; skip short-history IPOs cleanly."""
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    from tradingagents.strategies.trading.portfolio_policy import build_annualized_volatility_evidence

    settings = state.owner._base_config.get("autoresearch", {}).get("portfolio_policy")
    if not isinstance(settings, dict):
        return None
    price_cache = state.first_engine.data_acquisition.price_cache
    signals = _all_signals(state)
    candidate_tickers = {
        str(s.get("ticker", "")).strip().upper() for s in signals if str(s.get("ticker", "")).strip()
    }
    governed_tickers = set(state.governed_reference_bars)
    lookback = int(settings.get("volatility_lookback_sessions", 60))
    floor = float(settings.get("annualized_volatility_floor", 0.15))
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
        for cohort in state.owner.cohorts:
            governed_tickers.update(
                str(r["ticker"]).strip().upper() for r in cohort["ledger"].policy_open_lot_projection(state.session)
            )
            governed_tickers.update(
                str(r["ticker"]).strip().upper() for r in cohort["ledger"].policy_pending_entry_projection()
            )
        candidate_tickers -= governed_tickers
        from .runtime_recovery import require_acquisition_allowed
        require_acquisition_allowed("staging_volatility")

        governed_refetch = _invalid_volatility_tickers(
            price_cache, governed_tickers, lookback=lookback, floor=floor, expected_sessions=expected_sessions
        )
        if governed_refetch:
            for tk in governed_refetch:
                price_cache.pop(tk, None)
            state.first_engine.data_acquisition.fetch_missing_prices(
                governed_refetch, volatility_start, state.trading_date, strict=True
            )
        governed_evidence = build_annualized_volatility_evidence(
            price_cache, governed_tickers, lookback_sessions=lookback, floor=floor, expected_sessions=expected_sessions
        )

        yf_payload = state.shared_data.get("yfinance") if isinstance(state.shared_data, dict) else None
        if isinstance(yf_payload, dict) and yf_payload.get("error"):
            raise RuntimeError("yahoo provider outage")

        candidate_refetch = _invalid_volatility_tickers(
            price_cache, candidate_tickers, lookback=lookback, floor=floor, expected_sessions=expected_sessions
        )
        fetch_errors: dict[str, str] = {}
        for ticker in candidate_refetch:
            price_cache.pop(ticker, None)
            try:
                state.first_engine.data_acquisition.fetch_missing_prices(
                    [ticker], volatility_start, state.trading_date, strict=True
                )
            except SourceFetchError as exc:
                failed_ops = getattr(exc, "failed_operations", None) or {}
                if exc.reason_code == "invalid_response" and failed_ops.get(ticker) == "invalid_response":
                    fetch_errors[ticker] = "invalid_response"
                else:
                    raise

        still_invalid = set(
            _invalid_volatility_tickers(
                price_cache, set(candidate_refetch) - set(fetch_errors),
                lookback=lookback, floor=floor, expected_sessions=expected_sessions,
            )
        )
        to_quarantine = sorted(set(fetch_errors) | still_invalid)
        if to_quarantine:
            peer_candidates = sorted(set(price_cache) - set(to_quarantine))
            has_healthy_peer = any(
                not _invalid_volatility_tickers(
                    price_cache, [peer], lookback=lookback, floor=floor, expected_sessions=expected_sessions
                )
                for peer in peer_candidates
            )
            if not has_healthy_peer:
                raise RuntimeError("unproven candidate volatility miss without healthy peer")

        for ticker in to_quarantine:
            reason = (
                "invalid_data" if fetch_errors.get(ticker) == "invalid_response"
                else _classify_volatility_reason(price_cache, ticker, expected_sessions)
            )
            _record_skipped_candidate(
                state, dependency_kind="volatility_history", ticker=ticker, reason_code=reason
            )
            state.volatility_quarantines.add(ticker)

        candidate_evidence = build_annualized_volatility_evidence(
            price_cache, candidate_tickers - state.volatility_quarantines,
            lookback_sessions=lookback, floor=floor, expected_sessions=expected_sessions,
        )
        state.shared_volatility_evidence = {**governed_evidence, **candidate_evidence}
    except Exception as error:
        _log_boundary_failure("staging_volatility", state.session, error)
        reason_code = (
            error.reason_code
            if isinstance(error, SourceFetchError)
            else ("invalid_data" if isinstance(error, ValueError) else "provider_error")
        )
        assign_failures(
            state.results, state.valid, f"shared staging volatility evidence failed: {reason_code}",
            degraded=bool(state.candidate_bar_quarantines), execution_valid=True, staging_valid=False,
            candidate_bar_quarantines=state.candidate_bar_quarantines,
        )
        return state.finalize()

    _finish_volatility_validation(state)
    return None


def _finish_volatility_validation(state: DailyRunState) -> None:
    if state.volatility_quarantines:
        state.horizon_signals = filter_horizon_signals(state.horizon_signals, state.volatility_quarantines)
        for ticker in state.volatility_quarantines:
            state.candidate_reference_bars.pop(ticker, None)


def stage_daily_results(state: DailyRunState) -> dict[str, Any]:
    """Persist regime snapshots, enrich once, synthesize per horizon, and stage eligible cohorts."""
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    from tradingagents.strategies.data_sources.request_policy import provider_budget
    from tradingagents.strategies.runtime_deadline import (
        current_model_deadline, model_budget, model_phase_budget_seconds,
    )
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

    all_signals = _all_signals(state)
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
        if (isinstance(yf_payload, dict) and yf_payload.get("error")) or leaked_signal or leaked_scope:
            return state.fail_candidates("unproven candidate exclusion", degraded=False)

    non_ipo_degraded = bool(state.candidate_issue_references) and not _short_history_only(state.candidate_issue_references)
    staging_valid = not non_ipo_degraded and not getattr(state, "uncontained_reference_issue", False)
    snap_staging_valid = staging_valid
    snap_quarantines = set(state.candidate_bar_quarantines)
    metric_store = getattr(state.owner, "_metric_store", None)
    if state.epoch_id is not None and metric_store is not None:
        for persisted_issue in metric_store.read_session_candidate_input_issues(state.epoch_id, state.session):
            if persisted_issue.dependency_kind == "reference_bar":
                snap_quarantines.add(persisted_issue.ticker)
            if not (persisted_issue.dependency_kind == "volatility_history" and persisted_issue.reason_code == "insufficient_history"):
                snap_staging_valid = False

    if state.horizon_signals:
        selected_horizon = "3m" if "3m" in state.horizon_signals else sorted(state.horizon_signals)[0]
        owner_horizons = {c["config"].horizon for c in getattr(state.owner, "cohorts", ())}
        canonical_horizon = "3m" if "3m" in owner_horizons else (sorted(owner_horizons)[0] if owner_horizons else selected_horizon)
        _, regime, _ = state.horizon_signals[selected_horizon]
        state.first_engine.state.save_regime_snapshot(
            regime, session=state.session, epoch_id=state.epoch_id, horizon=canonical_horizon,
            execution_valid=True, staging_valid=snap_staging_valid,
            candidate_bar_quarantines=tuple(sorted(snap_quarantines)),
        )

    allowance = model_phase_budget_seconds(state.owner._base_config)
    outer_deadline = current_model_deadline()
    state.model_deadline = min(
        time.monotonic() + allowance,
        state.model_deadline if state.model_deadline is not None else float("inf"),
        outer_deadline if outer_deadline is not None else float("inf"),
    )

    from .runtime_recovery import require_acquisition_allowed
    require_acquisition_allowed("decision_enrichment")
    try:
        with provider_budget("openbb", state.model_deadline):
            enrichment = state.owner._fetch_openbb_enrichment(all_signals)
    except SourceFetchError as error:
        enrichment = {"errors": {"openbb": {"reason_code": error.reason_code, "status": "unavailable"}}}
    except Exception as error:
        _log_boundary_failure("decision_enrichment", state.session, error)
        enrichment = {"errors": {"openbb": {"reason_code": "provider_error", "status": "unavailable"}}}

    reference_bars = {**state.governed_reference_bars, **state.candidate_reference_bars}
    state.shared_data["_execution_reference_bars"] = reference_bars

    # 1 committee synthesis call per horizon (4/day, not 16/day).
    horizon_committee_cache: dict[str, tuple[list[Any], dict[str, Any]]] = {}
    if hasattr(PortfolioCommittee, "synthesize_horizon"):
        seen_horizons = sorted({c["config"].horizon for c in state.valid})
        for h in seen_horizons:
            h_signals, h_regime, _ = state.horizon_signals[h]
            h_cohorts = [c for c in state.valid if c["config"].horizon == h]
            if h_cohorts and all(
                callable(getattr(c.get("ledger"), "committee_decision", None))
                and c["ledger"].committee_decision(
                    state.session, state.epoch_id,
                    c["engine"].ar_config.get("paper_ledger", {}).get("policy_id")
                    or state.owner._policy_id_for_horizon(h),
                ) is not None
                for c in h_cohorts
            ):
                continue
            h_committee_cfg = state.owner._base_config
            if h_cohorts and all(
                not getattr(c["engine"], "config", {}).get("autoresearch", {}).get("paper_trade", {}).get("portfolio_committee_enabled", True)
                for c in h_cohorts
            ):
                h_committee_cfg = {
                    **state.owner._base_config,
                    "autoresearch": {
                        **state.owner._base_config.get("autoresearch", {}),
                        "paper_trade": {
                            **state.owner._base_config.get("autoresearch", {}).get("paper_trade", {}),
                            "portfolio_committee_enabled": False,
                        },
                    },
                }
            h_committee = PortfolioCommittee(h_committee_cfg)
            with model_budget(state.model_deadline):
                h_recs = h_committee.synthesize_horizon(
                    horizon=h, signals=h_signals, regime=h_regime,
                    enrichment=enrichment, model_coverage=state.model_coverage,
                )
            h_status = dict(
                getattr(h_committee, "last_decision_status", None)
                or {
                    "status": "selected" if h_recs else "no_candidates",
                    "model_coverage": dict(state.model_coverage or {"complete": True}),
                    "shared_horizon_synthesis": True,
                }
            )
            horizon_committee_cache[h] = (list(h_recs), h_status)

    for cohort in state.valid:
        cfg, engine = cohort["config"], cohort["engine"]
        signals, regime, _ = state.horizon_signals[cfg.horizon]
        h_cached = horizon_committee_cache.get(cfg.horizon)
        try:
            with model_budget(state.model_deadline):
                staged = engine.screen_and_stage(
                    trading_date=state.trading_date,
                    data=state.shared_data,
                    shared_signals=signals,
                    shared_regime=regime,
                    enrichment=enrichment,
                    size_profile=cohort.get("size_profile"),
                    marked_account=cohort["marked_account"],
                    annualized_volatility_evidence=state.shared_volatility_evidence,
                    model_coverage=state.model_coverage,
                    horizon_recommendations=h_cached[0] if h_cached is not None else None,
                    horizon_decision_status=h_cached[1] if h_cached is not None else None,
                )
            fills = cohort["ledger"].read_fills(state.session, state.session)
            staged.update(
                trades_opened=[f.fill_id for f in fills if f.side in {"buy", "short"}],
                trades_closed=[f.fill_id for f in fills if f.side in {"sell", "cover"}],
                error=False,
                degraded=non_ipo_degraded,
                execution_valid=True,
                staging_valid=staging_valid,
                candidate_bar_quarantines=state.candidate_bar_quarantines,
                governed_bar_recoveries=[],
                governed_failure_map={},
            )
            state.results[cfg.name] = staged
        except Exception as error:
            logger.error("Cohort %s staging failed", cfg.name, exc_info=True)
            state.results[cfg.name] = failure_result(
                str(error),
                degraded=bool(state.candidate_bar_quarantines),
                execution_valid=True,
                staging_valid=False,
                candidate_bar_quarantines=state.candidate_bar_quarantines,
                governed_bar_recoveries=[],
                governed_failure_map={},
            )
    return state.finalize()


@dataclass(frozen=True)
class DailyRunSummary:
    outcome: str
    total: int
    failed: tuple[str, ...]
    degraded: tuple[str, ...]
    execution_valid: bool
    candidate_bar_quarantines: tuple[str, ...]
    governed_bar_recoveries: tuple[dict[str, object], ...]
    governed_failure_map: dict[str, str]
    candidate_input_issues: tuple[dict[str, object], ...]
    degradation_label: str | None
    input_coverage_valid: bool
    source_health_failures: tuple[dict[str, object], ...]


def summarize_cohort_results(results: dict, trading_date: str | None = None) -> DailyRunSummary:
    issue_results = {
        name: result for name, result in results.items()
        if isinstance(result, dict) and result.get("candidate_input_issues")
    }
    candidate_issues = (
        tuple(aggregate_candidate_input_issues(issue_results, trading_date))
        if issue_results else ()
    )
    source_failures = tuple(aggregate_source_health_failures(results, trading_date))
    coverage_valid = bool(results) and all(
        isinstance(r, dict) and r.get("input_coverage_valid", True) is True
        for r in results.values()
    )
    recoveries, failures = aggregate_governed_reporting(results)
    n_failed, total, failed = count_failed_cohorts(results)
    n_degraded, _, degraded = count_degraded_cohorts(results)
    quarantines = tuple(sorted({
        str(t) for name in degraded for t in results[name].get("candidate_bar_quarantines", [])
    }))
    execution_valid = bool(results) and all(
        isinstance(r, dict) and r.get("execution_valid") is True for r in results.values()
    )
    label = None
    if n_degraded:
        if candidate_issues:
            label = "candidate input issue"
        elif quarantines:
            label = "candidate data quarantined"
        if source_failures:
            label = (label + "; " if label else "") + "source coverage incomplete"
        committees = [r.get("committee_decision_status", {}) for r in results.values() if isinstance(r, dict)]
        if any(
            st.get("degraded") and (
                st.get("status") not in {"selected", "abstained", "no_candidates"}
                or st.get("model_coverage", {}).get("complete") is False
            )
            for st in committees
        ):
            label = (label + "; " if label else "") + "committee decision unavailable"
        if any(st.get("enrichment_failures") for st in committees):
            label = (label + "; " if label else "") + "optional enrichment incomplete"
        if any(r.get("outcome_coverage_valid") is False for r in results.values() if isinstance(r, dict)):
            label = (label + "; " if label else "") + "outcome evidence incomplete"
    outcome = (
        RunOutcome.FAILED.value if n_failed
        else RunOutcome.DEGRADED.value if n_degraded
        else RunOutcome.CLEAN.value
    )
    return DailyRunSummary(
        outcome, total, tuple(failed), tuple(degraded), execution_valid,
        quarantines, tuple(recoveries), failures, candidate_issues,
        label, coverage_valid, source_failures,
    )
