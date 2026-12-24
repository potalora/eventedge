"""Thin 5-state Atomic 2-TX daily cohort runner over shared SQLite state.

Lifecycle states across all configured cohorts for a session ``D``:
  1. ``p0_failed``     — metric epoch invalid or any cohort failed P0; fail closed.
  2. ``mixed_partial`` — cohorts disagree on P0 or staging completion; ``LedgerConflictError``.
  3. ``complete``      — all cohorts completed P0 + staging; tamper-check + SQLite replay.
  4. ``unstarted``     — run sacred TX 1 cross-cohort atomic P0, then proceed to (5).
  5. ``p0_committed``  — Phases 2–4A DB-read-only (except terminal silence invalidation),
                         then Atomic TX 2 (12 staging tables + ``staging_runs``) or
                         Protective-Exit Fallback TX (exits & resting stops only, retryable).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import ftplib
import json
import logging
import math
from pathlib import Path
import time
from typing import Any

from tradingagents.strategies.candidate_parallel import CandidateAnalysisOutcome, analyze_candidates
from tradingagents.strategies.config import (
    SIZE_PROFILES,
    CohortConfig,
    GenerationConfig,
    PortfolioSizeProfile,
    configure_strategies,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.ibkr_borrow_source import (
    BorrowSnapshot,
    IBKRBorrowSource,
    borrow_availability_from_snapshot,
    classify_borrow_failure,
    normalize_ibkr_symbol,
)
from tradingagents.strategies.data_sources.llm_utils import response_memo_scope
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
)
from tradingagents.strategies.event_identity import canonical_event_key
from tradingagents.strategies.execution import AccountSnapshot, OrderIntent, SignalRecord, stable_id
from tradingagents.strategies.execution.alpaca_daily_bar import CloseHistoryResult, LiquidityCheckResult
from tradingagents.strategies.execution.price_source import (
    CandidateBarAttempt,
    CandidateBarResolution,
    GovernedMarketDataError,
    build_price_source,
)
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult, LLMAnalyzer
from tradingagents.strategies.learning.signal_journal import JournalEntry
from tradingagents.strategies.metrics.epochs import matches_epoch_context
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.identity import _stable_id as metric_stable_id, signal_id as metric_signal_id
from tradingagents.strategies.metrics.models import (
    VALID_CANDIDATE_REASON_CODES,
    CandidateInputIssue,
    CandidateIssueSeverity,
    StrategyHealthRecord,
    has_blocking_candidate_issues,
    is_blocking_candidate_issue,
)
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.admission import admit_candidates
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.govt_contracts import (
    _MARKET_CAP_DATE_KEYS,
    CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT,
    _mapping_is_causal,
    extract_govt_contract_tickers,
)
from tradingagents.strategies.orchestration import staging_core as _sc
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    evaluate_strategy_circuit_breaker,
)
from tradingagents.strategies.orchestration.metric_epoch_context import build_epoch_context
from tradingagents.strategies.orchestration.session_executor import (
    MARKET_DATA_GAP_ERRORS,
    CorporateActionBatchError,
    SessionExecutor,
    SessionInputAcquisitionError,
    ensure_reference_bars,
)
from tradingagents.strategies.runtime_deadline import (
    ModelDeadlineExceeded,
    current_model_deadline,
    model_budget,
    model_phase_budget_seconds,
    model_timeout,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import (
    ExecutionBridge,
    SubFloorIntentError,
    ZeroShareIntentError,
)
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_annualized_volatility_evidence,
    build_portfolio_risk_context,
)
from tradingagents.strategies.trading_calendar import (
    exchange_date,
    is_session,
    next_session,
    previous_session,
    session_close,
    session_open,
)

logger = logging.getLogger(__name__)

# Pure functional helpers re-exported for test & external caller compatibility.
OPTIONAL_ENRICHMENT_SOURCES = _sc.OPTIONAL_ENRICHMENT_SOURCES
_canonical_signal_evidence = _sc.canonical_signal_evidence
_classify_regime = _sc.classify_regime
_classify_volatility_reason = _sc.classify_volatility_reason
_commodity_signal_eligible = _sc.commodity_signal_eligible
_deterministic_source_coverage = _sc.deterministic_source_coverage
_enrichment_failures = _sc.enrichment_failures
_has_yfinance_price_outage = _sc.has_yfinance_price_outage
_issue_reference = _sc.issue_reference
_metadata_timestamp = _sc.metadata_timestamp
count_degraded_cohorts = _sc.count_degraded_cohorts
count_failed_cohorts = _sc.count_failed_cohorts
failure_result = _sc.failure_result
filter_horizon_signals = _sc.filter_horizon_signals
hold_incomplete_model_sample = _sc.hold_incomplete_model_sample
model_sample_incomplete = _sc.model_sample_incomplete
qualifying_short_history = _sc.qualifying_short_history

_KNOWN_ANALYSIS_ERR_PREFIXES = (
    "invalid_", "missing_", "unsupported_required_analysis:", "analysis_unavailable", "unresolved_issuer",
)


def _build_regime_model(
    data: Mapping[str, Any],
    config: GenerationConfig,
    trading_date: str | date | None = None,
) -> dict[str, Any]:
    return _sc.build_regime_model(
        data,
        config,
        timestamp=datetime.now(timezone.utc).isoformat(),
        trading_date=trading_date,
    )


def _log_boundary_failure(boundary: str, session: date, error: Exception) -> None:
    detail = f"reason_code={error.reason_code}" if isinstance(error, SourceFetchError) else f"error_type={type(error).__name__}"
    logger.warning("Boundary failure in %s for %s: %s", boundary, session, detail)


def _book_policy_config(book: CohortBook) -> PortfolioPolicyConfig:
    raw = book.cohort_config.risk_gate.long_only
    return PortfolioPolicyConfig.from_size_profile(
        book.size_profile,
        book.cohort_config.portfolio_policy,
        margin_requirement=float(book.executor.cost_model.margin_requirement),
        force_long_only=raw is True,
    )


def _bar_signature(bar: Any) -> tuple[Any, ...]:
    return (bar.ticker, bar.session, bar.source, bar.fetched_at, bar.open, bar.high, bar.low, bar.close)


def _make_issue(
    epoch_id: str, session: date, dep_kind: str, ticker: str, reason_code: str,
    created_at: str, *, detail: str = "", severity: CandidateIssueSeverity = "provider_outage",
) -> CandidateInputIssue:
    norm = str(ticker).strip().upper()
    issue_id = stable_id("candidate_input_issue", epoch_id, session.isoformat(), dep_kind, norm)
    return CandidateInputIssue(issue_id, epoch_id, session, dep_kind, norm, reason_code, created_at, detail[:256], severity)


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


class _CrossCohortP0Abort(Exception):
    """Internal control-flow signal to roll back a cross-cohort P0 transaction."""


class _StagingOutageAbort(Exception):
    """Tier-2 staging abort triggering Protective-Exit Fallback TX (no staging_runs)."""

    def __init__(self, reason: str, *, degraded: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.degraded = degraded


class DailyRunner:
    """Context-managed daily runner over 1 shared DB, 1 data service, 1 analyzer, N books."""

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
        borrow_source: Any | None = None,
    ) -> None:
        if not isinstance(config, GenerationConfig):
            raise TypeError("DailyRunner requires a typed GenerationConfig")
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be non-empty text")
        if not isinstance(generation_commit, str) or not generation_commit.strip():
            raise ValueError("generation_commit must be non-empty text")
        if config.execution_mode != "paper":
            raise ValueError("DailyRunner is paper-only")

        self.config = config
        self.state_dir = Path(state_dir)
        raw_strats = list(strategies) if strategies is not None else list(get_paper_trade_strategies())
        self.strategies = configure_strategies(raw_strats, config)
        strat_names = tuple(getattr(s, "name", None) for s in self.strategies)
        if any(not isinstance(n, str) or not n.strip() for n in strat_names):
            raise ValueError("strategy names must be non-empty text")
        if len(set(strat_names)) != len(strat_names):
            raise ValueError("duplicate strategy name")
        self._active_strategy_names: frozenset[str] = frozenset(strat_names)
        self._disabled_strategies: dict[str, str] = {
            s.name: s.retirement_reason for s in self.strategies if getattr(s, "retirement_reason", None)
        }

        cohort_names = [c.name for c in cohort_configs]
        if any(not isinstance(n, str) or not n.strip() for n in cohort_names):
            raise ValueError("cohort names must be non-empty text")
        if len(set(cohort_names)) != len(cohort_names):
            raise ValueError("duplicate cohort name")

        self.generation_db = GenerationDB.for_state_dir(self.state_dir, shared_connection=True)
        self._price_source = price_source or build_price_source(config)
        if data_acquisition is None:
            self.data_acquisition = DataAcquisitionService(config, price_source=self._price_source)
        else:
            self.data_acquisition = data_acquisition
            if getattr(self.data_acquisition, "_price_source", None) is None:
                self.data_acquisition._price_source = self._price_source
        self._analyzer = analyzer if analyzer is not None else (LLMAnalyzer(config) if any(c.use_llm for c in cohort_configs) else None)
        self._borrow_source = borrow_source if borrow_source is not None else IBKRBorrowSource()
        self._session_borrow_cache: tuple[date, BorrowSnapshot | None] | None = None
        self._epoch_id: str | None = None

        self.cohorts: list[CohortBook] = []
        for cfg in cohort_configs:
            for lbl, val in (("horizon", cfg.horizon), ("size_profile", cfg.size_profile)):
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"cohort {lbl} must be non-empty text")
            if not isinstance(cfg.use_llm, bool):
                raise ValueError("cohort use_llm must be boolean")
            profile = SIZE_PROFILES.get(cfg.size_profile)
            if profile is None:
                raise ValueError(f"unknown size profile {cfg.size_profile!r} for cohort {cfg.name}")
            policy_id = self._policy_id_for_horizon(cfg.horizon)
            cohort_cfg = config.for_size_profile(profile).with_policy_id(policy_id)
            ledger = PortfolioLedger(
                self.generation_db, cfg.name, Decimal(str(profile.total_capital)),
                paper_ledger_config=cohort_cfg.paper_ledger, short_selling_config=cohort_cfg.short_selling,
            )
            executor = SessionExecutor(ledger, cohort_cfg, generation_db=self.generation_db, size_profile=profile)
            self.cohorts.append(CohortBook(cfg, profile, cohort_cfg, ledger, executor, policy_id))

        self._metric_epoch_context = build_epoch_context(
            generation_id=generation_id, generation_commit=generation_commit,
            config=config, use_llm=any(c.use_llm for c in cohort_configs),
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
        raise RuntimeError("reset is disabled for ledger-backed generation state; start a fresh generation instead")

    def _policy_id_for_horizon(self, horizon: str) -> str:
        configured = self.config.paper_ledger.policy_id
        if configured:
            base = configured.strip()
            return base if base.endswith(f":{horizon}") else f"{base}:{horizon}"
        return f"foundation-{horizon}"

    def _assert_shared_connection(self) -> None:
        conn = self.generation_db.shared_connection
        if conn is None or not all(b.ledger.connection is conn for b in self.cohorts):
            raise RuntimeError("all cohort ledgers must share GenerationDB.shared_connection")
        if conn.in_transaction:
            raise RuntimeError("shared_connection must be idle before atomic TX")

    def _needed_sources(self) -> set[str]:
        needed: set[str] = {"yfinance", "fred"}
        for s in self.strategies:
            if s.name not in self._disabled_strategies:
                needed.update(s.data_sources)
        return needed

    def _fresh_borrow_now(self, processed_at: datetime | None) -> datetime:
        """Advance live borrow freshness clock past Phases 2–4A while preserving historical test clocks."""
        wall_now = datetime.now(timezone.utc)
        if processed_at is None:
            return wall_now
        max_age = timedelta(hours=float(self.config.paper_ledger.bar_max_age_hours))
        if processed_at <= wall_now and wall_now - processed_at <= max_age:
            return wall_now
        return processed_at

    def _resolve_borrow_snapshot(
        self, session: date, now: datetime | None = None
    ) -> BorrowSnapshot | None:
        """Fetch IBKR short-stock borrow snapshot at most once per daily session (never under SQLite lock)."""
        cached = getattr(self, "_session_borrow_cache", None)
        if cached is not None and cached[0] == session:
            return cached[1]
        borrow_source = getattr(self, "_borrow_source", None)
        if borrow_source is None:
            return None
        obs_now = now if now is not None else datetime.now(timezone.utc)
        try:
            snap = borrow_source.fetch_snapshot(now=obs_now)
        except (SourceFetchError, OSError, ValueError, *ftplib.all_errors) as exc:
            reason = classify_borrow_failure(exc)
            logger.warning(
                "Boundary failure in ibkr_borrow for %s: reason_code=%s error_type=%s",
                session,
                reason,
                type(exc).__name__,
            )
            snap = None
        self._session_borrow_cache = (session, snap)
        return snap

    # ------------------------------------------------------------------
    # Main 5-State Orchestration Entry Point
    # ------------------------------------------------------------------

    def run_daily(self, trading_date: str | None = None) -> dict[str, Any]:
        """Run the 5-state Atomic 2-TX daily pipeline across all configured cohorts."""
        if not trading_date:
            trading_date = exchange_date().isoformat()
        session = date.fromisoformat(trading_date)
        processed_at = datetime.now(timezone.utc)
        if not is_session(session):
            raise ValueError(f"{session} is not an XNYS session")
        delay = getattr(self._price_source, "readiness_delay", timedelta(0))
        if not isinstance(delay, timedelta):
            delay = timedelta(0)
        if processed_at < session_close(session) + delay:
            raise ValueError("daily cohort run cannot precede session close readiness")
        if not self.cohorts:
            return {}

        self._session_borrow_cache = None
        try:
            return self._run_daily_with_cohorts(trading_date, session, processed_at)
        finally:
            self._session_borrow_cache = None

    def _run_daily_with_cohorts(
        self, trading_date: str, session: date, processed_at: datetime
    ) -> dict[str, Any]:
        logger.info("=== DailyRunner session: %s ===", trading_date)
        # ST-M7: Verify mixed_partial & already-completed session epoch conflicts BEFORE
        # calling ensure_metric_epoch (which can close/create metric_epochs rows).
        pre_p0_flags = [b.ledger.session_completed(session) for b in self.cohorts]
        if any(pre_p0_flags) and not all(pre_p0_flags):
            raise LedgerConflictError(f"mixed partial cross-cohort state for session {session}")
        if any(pre_p0_flags):
            existing_epoch = self.generation_db.current_epoch()
            if existing_epoch is not None:
                if not matches_epoch_context(existing_epoch, self._metric_epoch_context):
                    raise LedgerConflictError(
                        f"metric epoch context conflict for already-completed session {session}"
                    )
                if existing_epoch.status != "open" and not (
                    existing_epoch.status == "invalid" and existing_epoch.end_session == session
                ):
                    raise LedgerConflictError(
                        f"cannot reopen {existing_epoch.status} metric epoch for already-completed session {session}"
                    )
        metric_epoch = self.cohorts[0].executor.ensure_metric_epoch(self._metric_epoch_context, session)
        epoch_id = self._epoch_id = metric_epoch.epoch_id

        # State 1: p0_failed
        invalid_by_book = {
            b.config.name: b.ledger.session_failed(session) or b.ledger.session_invalid_reason(session)
            for b in self.cohorts
        }
        if metric_epoch.status == "invalid" or any(invalid_by_book.values()):
            results = {
                b.config.name: failure_result(invalid_by_book[b.config.name] or metric_epoch.boundary_reason)
                for b in self.cohorts
            }
            return self._finalize_projection(session, epoch_id, results)

        # Inspect cross-cohort P0 & staging completion
        p0_flags, staging_flags = [], []
        snaps_by_book: dict[str, AccountSnapshot] = {}
        for book in self.cohorts:
            p0_done = book.ledger.session_completed(session)
            snaps = book.ledger.read_snapshots(session, session, epoch_id=epoch_id, valid_only=True)
            stg_done = book.ledger.staging_completed(session, epoch_id, book.policy_id)
            if p0_done and len(snaps) != 1:
                raise LedgerConflictError(f"cohort {book.config.name} completed P0 without valid snapshot on {session}")
            if stg_done and not p0_done:
                raise LedgerConflictError(f"cohort {book.config.name} staged without P0 completion on {session}")
            if len(snaps) == 1:
                snaps_by_book[book.config.name] = snaps[0]
            p0_flags.append(p0_done)
            staging_flags.append(stg_done)

        # State 2: mixed_partial -> fail closed
        if (any(p0_flags) and not all(p0_flags)) or (any(staging_flags) and not all(staging_flags)):
            raise LedgerConflictError(f"mixed partial cross-cohort state for session {session}")

        # State 3: complete -> tamper-check + idempotent SQLite replay
        if all(p0_flags) and all(staging_flags):
            return self._project_complete_replay(session, epoch_id, snaps_by_book)

        # State 4: unstarted -> Sacred TX 1 (atomic cross-cohort P0)
        bundle, cohort_scopes = None, {}
        if not any(p0_flags):
            p0_failure, bundle, cohort_scopes, processed_at = self._run_p0_tx1(session, epoch_id, processed_at)
            if p0_failure is not None:
                return self._finalize_projection(session, epoch_id, p0_failure)
        else:
            for book in self.cohorts:
                book.marked_account = snaps_by_book[book.config.name]

        # State 5: p0_committed -> Phases 2–4A -> Atomic TX 2 or Protective-Exit Fallback TX
        return self._run_p0_committed(trading_date, session, epoch_id, processed_at, bundle, cohort_scopes)

    def _project_complete_replay(
        self, session: date, epoch_id: str, snaps_by_book: Mapping[str, AccountSnapshot]
    ) -> dict[str, Any]:
        all_names = sorted(b.config.name for b in self.cohorts)
        replayed_regime = self.generation_db.load_regime_snapshot(session) or {}
        issues_valid, raw_refs = self.generation_db.inspect_session_candidate_input_issues(epoch_id, session)
        issue_refs = [{**r, "affected_cohorts": all_names} for r in raw_refs]
        blocking = (not issues_valid) or has_blocking_candidate_issues(issue_refs)
        quarantines = sorted({str(r["ticker"]) for r in issue_refs if r["dependency_kind"] == "reference_bar"})
        results: dict[str, Any] = {}
        for book in self.cohorts:
            name = book.config.name
            sigs = book.ledger.read_signals(session, session, epoch_id=epoch_id, policy_id=book.policy_id)
            fills = book.ledger.read_fills(session, session)
            results[name] = {
                "signals": [s.__dict__ for s in sigs], "recommendations": [], "intents_staged": [],
                "staging_sizing_skips": [], "cutoff_late": [], "regime": dict(replayed_regime),
                "account": snaps_by_book[name].__dict__,
                "trades_opened": [f.fill_id for f in fills if f.side in {"buy", "short"}],
                "trades_closed": [f.fill_id for f in fills if f.side in {"sell", "cover"}],
                "replayed": True, "error": False, "degraded": blocking,
                "execution_valid": True, "staging_valid": not blocking,
                "candidate_bar_quarantines": quarantines, "governed_failure_map": {},
                **({"candidate_input_issues": issue_refs} if issue_refs else {}),
            }
        return self._finalize_projection(session, epoch_id, results, issue_refs=issue_refs)

    # ------------------------------------------------------------------
    # State 4: Sacred TX 1 (Cross-Cohort Atomic P0 Execution)
    # ------------------------------------------------------------------

    def _run_p0_tx1(
        self, session: date, epoch_id: str, processed_at: datetime
    ) -> tuple[dict[str, Any] | None, Any, dict[str, tuple[str, ...]], datetime]:
        results: dict[str, Any] = {}
        benchmarks: set[str] = set()
        cohort_scopes: dict[str, tuple[str, ...]] = {}
        continuity_reqs: dict[date, set[str]] = {}
        pending_divs: dict[str, Any] = {}

        for book in self.cohorts:
            req = set(book.executor.required_tickers(session, epoch_id))
            benchmarks.update(book.executor.benchmark_symbols)
            cohort_scopes[book.config.name] = tuple(sorted(req))
            for act_sess, tickers in book.ledger.inventory_action_requirements(session).items():
                continuity_reqs.setdefault(act_sess, set()).update(tickers)
            for act in book.ledger.pending_dividend_actions():
                pending_divs.setdefault(act.action_id, act)

        def _abort(
            err: Exception, reason: str, *, msg: str | None = None,
            ca_errs: dict[str, Any] | None = None, fmap: dict[str, str] | None = None, bdl: Any = None,
        ) -> tuple[dict[str, Any], Any, dict[str, tuple[str, ...]], datetime]:
            for b in self.cohorts:
                results.setdefault(b.config.name, failure_result(msg or reason))
            inv = self._invalidate_epoch_for_market_data_gap(
                session, processed_at, results, err,
                reason=reason, corporate_action_errors=ca_errs, governed_failure_map=fmap,
            )
            return inv, bdl, cohort_scopes, processed_at

        governed_tickers = tuple(sorted({t for sc in cohort_scopes.values() for t in sc}))
        sorted_benchmarks = tuple(sorted(benchmarks))
        benchmark_anchors: dict[str, date] = {}
        if sorted_benchmarks and self.cohorts:
            prior_obs = self.cohorts[0].ledger.latest_benchmark_observations_before(
                session, epoch_id, sorted_benchmarks
            )
            benchmark_anchors = {sym: obs.session for sym, obs in prior_obs.items()}
        bundle = None
        try:
            bundle = SessionExecutor.fetch_input_bundle(
                session, governed_tickers, self._price_source, sorted_benchmarks,
                governed=True, processed_at=processed_at,
                continuity_requirements={d: tuple(sorted(ts)) for d, ts in continuity_reqs.items()},
                dividend_actions=tuple(pending_divs[k] for k in sorted(pending_divs)),
                max_fetch_age=timedelta(hours=float(self.config.paper_ledger.bar_max_age_hours)),
                benchmark_anchor_sessions=benchmark_anchors or None,
            )
            if bundle.governed_failure_map:
                raise GovernedMarketDataError(bundle.governed_failure_map)
            SessionExecutor.validate_shared_action_response(bundle.actions, bundle.tickers, session)
            processed_at = datetime.now(timezone.utc)
        except GovernedMarketDataError as err:
            _log_boundary_failure("governed_market_data", session, err)
            return _abort(err, "critical_market_data_gap", fmap=dict(err.failure_map))
        except SessionInputAcquisitionError as err:
            return _abort(err, "shared session input fetch failed", fmap=dict(err.bundle.governed_failure_map), bdl=err.bundle)
        except CorporateActionBatchError as err:
            msg = "invalid corporate action batch: " + "; ".join(sorted(set(err.errors)))
            return _abort(err, "critical_market_data_gap", msg=msg, ca_errs={b.config.name: err for b in self.cohorts}, bdl=bundle)
        except MARKET_DATA_GAP_ERRORS as err:
            _log_boundary_failure("shared_session_input", session, err)
            return _abort(err, "shared session input fetch failed")

        # Preflight validation across all cohorts before TX 1
        preflight_gap: Exception | None = None
        ca_errors: dict[str, Any] = {}
        for book in self.cohorts:
            name = book.config.name
            try:
                book.executor.validate_execution_input_bundle(
                    session, epoch_id, bundle.for_tickers(cohort_scopes[name]), processed_at
                )
            except CorporateActionBatchError as err:
                results[name] = failure_result("invalid corporate action batch: " + "; ".join(sorted(set(err.errors))))
                ca_errors[name] = err
                preflight_gap = preflight_gap or err
            except MARKET_DATA_GAP_ERRORS as err:
                _log_boundary_failure("market_data_validation", session, err)
                results[name] = failure_result(f"market data validation failed: {err}")
                preflight_gap = preflight_gap or err
        if preflight_gap is not None:
            return _abort(preflight_gap, "critical_market_data_gap", ca_errs=ca_errors or None, bdl=bundle)

        # Resolve IBKR borrow rates once across cohorts ONLY if open shorts or due short entries exist.
        open_short_by_book: dict[str, set[str]] = {}
        due_short_entry_by_book: dict[str, set[str]] = {}
        short_needed_tickers: set[str] = set()
        for book in self.cohorts:
            name = book.config.name
            open_shorts = {
                str(p["ticker"]).strip().upper()
                for p in book.ledger.open_positions()
                if str(p.get("side", "")).strip() == "short" and str(p.get("ticker", "")).strip()
            }
            due_short_entries: set[str] = set()
            for intent in book.ledger.pending_intents(session):
                if intent.side == "short":
                    for sig in book.ledger.signals_for_intent(intent.intent_id):
                        tk = str(sig.ticker).strip().upper()
                        if tk:
                            due_short_entries.add(tk)
            open_short_by_book[name] = open_shorts
            due_short_entry_by_book[name] = due_short_entries
            short_needed_tickers.update(open_shorts)
            short_needed_tickers.update(due_short_entries)

        borrow_snapshot = (
            self._resolve_borrow_snapshot(session, processed_at)
            if short_needed_tickers
            else None
        )
        borrow_rates_by_book: dict[str, dict[str, Decimal | None]] = {}
        borrow_available_by_book: dict[str, dict[str, bool]] = {}
        for book in self.cohorts:
            name = book.config.name
            open_shorts = open_short_by_book[name]
            due_shorts = due_short_entry_by_book[name]
            needed = open_shorts | due_shorts
            if not needed or borrow_snapshot is None:
                borrow_rates_by_book[name] = {}
                borrow_available_by_book[name] = {tk: False for tk in sorted(due_shorts)} if due_shorts else {}
                continue
            rates: dict[str, Decimal | None] = {}
            for tk in sorted(needed):
                quote = borrow_snapshot.quotes.get(normalize_ibkr_symbol(tk))
                rates[tk] = quote.fee_rate if quote is not None else None
            borrow_rates_by_book[name] = rates
            borrow_available_by_book[name] = (
                borrow_availability_from_snapshot(
                    borrow_snapshot,
                    sorted(due_shorts),
                    max_fee_rate=book.executor.borrow_reject_above,
                )
                if due_shorts
                else {}
            )

        # Atomic TX 1: execute_open_and_mark across all cohorts
        self._assert_shared_connection()
        exec_gap: Exception | None = None
        exec_ca: dict[str, Any] = {}
        abort_reason = "cross-cohort P0 execution aborted"
        valid_snaps: list[tuple[CohortBook, AccountSnapshot]] = []
        try:
            with self.generation_db.transaction(immediate=True):
                for book in self.cohorts:
                    name = book.config.name
                    lc = book.executor.execute_open_and_mark(
                        session,
                        epoch_id,
                        bundle.for_tickers(cohort_scopes[name]),
                        borrow_rates_by_book[name],
                        processed_at,
                        borrow_available=borrow_available_by_book[name],
                    )
                    if not lc.valid or lc.snapshot is None:
                        results[name] = failure_result(lc.invalid_reason)
                        abort_reason = lc.invalid_reason or abort_reason
                        if isinstance(lc.error, MARKET_DATA_GAP_ERRORS):
                            exec_gap = lc.error
                            if isinstance(lc.error, CorporateActionBatchError):
                                exec_ca[name] = lc.error
                        raise _CrossCohortP0Abort()
                    valid_snaps.append((book, lc.snapshot))
        except _CrossCohortP0Abort:
            for book in self.cohorts:
                book.ledger.clear_session_opening_equity(session)
            if exec_gap is not None:
                return _abort(exec_gap, "critical_market_data_gap", ca_errs=exec_ca or None, bdl=bundle)
            self._assert_shared_connection()
            fail_flags: dict[str, Any] = {
                "degraded": False,
                "execution_valid": False,
                "staging_valid": False,
                "candidate_bar_quarantines": [],
                "governed_failure_map": {},
            }
            with self.generation_db.transaction(immediate=True) as conn:
                for book in self.cohorts:
                    if not book.ledger.session_invalid_reason(session):
                        book.ledger.invalidate_session_and_cancel_due(
                            session, abort_reason, processed_at, conn=conn
                        )
                    entry = results.setdefault(book.config.name, failure_result(abort_reason))
                    if isinstance(entry, dict):
                        for k, v in fail_flags.items():
                            entry.setdefault(k, list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
                self.generation_db.invalidate_epoch(epoch_id, session, abort_reason, conn=conn)
            return results, bundle, cohort_scopes, processed_at
        except BaseException:
            for book in self.cohorts:
                book.ledger.clear_session_opening_equity(session)
            raise

        for book, snap in valid_snaps:
            book.marked_account = snap
        return None, bundle, cohort_scopes, processed_at

    def _invalidate_epoch_for_market_data_gap(
        self, session: date, processed_at: datetime, results: dict[str, Any], error: Exception,
        *, reason: str = "critical_market_data_gap",
        corporate_action_errors: dict[str, Any] | None = None,
        governed_failure_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Atomically invalidate uncommitted cohorts and close metric_epochs in one SQLite TX."""
        if not isinstance(error, MARKET_DATA_GAP_ERRORS):
            raise error
        if self._epoch_id is None:
            raise RuntimeError("metric epoch is not initialized")
        epoch_id = self._epoch_id
        fmap = dict(sorted((governed_failure_map or {}).items()))
        fail_flags = dict(degraded=False, execution_valid=False, staging_valid=False, candidate_bar_quarantines=[])

        with self.generation_db.transaction(immediate=True) as conn:
            for book in self.cohorts:
                name, ledger, executor = book.config.name, book.ledger, book.executor
                committed = bool(
                    ledger.session_completed(session)
                    and ledger.read_snapshots(session, session, epoch_id=epoch_id, valid_only=True)
                )
                ca_err = (corporate_action_errors or {}).get(name)
                if ca_err is not None:
                    ledger.reject_corporate_action_batch(
                        session, ca_err.actions, executor.required_tickers(session, epoch_id),
                        ca_err.errors, processed_at, preserve_committed_session=committed, conn=conn,
                    )
                if committed:
                    results.setdefault(name, failure_result(reason or "critical_market_data_gap", **fail_flags))
                    continue
                if not ledger.session_invalid_reason(session):
                    ledger.invalidate_session_and_cancel_due(session, "critical_market_data_gap", processed_at, conn=conn)
                results[name] = failure_result(
                    ledger.session_invalid_reason(session) or reason or "critical_market_data_gap", **fail_flags
                )
            if self.cohorts:
                self.cohorts[0].executor.invalidate_metric_epoch(session, epoch_id=epoch_id, conn=conn)
            else:
                self.generation_db.invalidate_epoch(epoch_id, session, "critical_market_data_gap", conn=conn)

        for res in results.values():
            if isinstance(res, dict):
                for k, v in ({**fail_flags, "governed_failure_map": dict(fmap)}).items():
                    res.setdefault(k, list(v) if isinstance(v, list) else v)
        return results

    # ------------------------------------------------------------------
    # State 5: p0_committed -> Phases 2–4A (Read-Only) -> TX 2 / Fallback TX
    # ------------------------------------------------------------------

    def _run_p0_committed(
        self, trading_date: str, session: date, epoch_id: str, processed_at: datetime,
        bundle: Any, cohort_scopes: Mapping[str, tuple[str, ...]],
    ) -> dict[str, Any]:
        governed_bars = self._load_governed_reference_bars(session, epoch_id, bundle, cohort_scopes)
        all_names = sorted(b.config.name for b in self.cohorts)
        issues_valid, raw_refs = self.generation_db.inspect_session_candidate_input_issues(epoch_id, session)
        existing_refs = [{**r, "affected_cohorts": all_names} for r in raw_refs]

        def _fallback_abort(
            reason: str, *, degraded: bool, refs: list[dict[str, Any]],
            quarantines: Sequence[str] = (), data: Mapping[str, Any] = (),
        ) -> dict[str, Any]:
            self._commit_protective_exits_fallback(session, governed_bars, data if isinstance(data, Mapping) else {})
            res = {
                b.config.name: failure_result(
                    reason, degraded=degraded, execution_valid=True, staging_valid=False,
                    candidate_bar_quarantines=list(quarantines), governed_failure_map={},
                    **({"candidate_input_issues": refs} if refs else {}),
                )
                for b in self.cohorts
            }
            return self._finalize_projection(session, epoch_id, res, issue_refs=refs)

        if not issues_valid:
            return _fallback_abort("candidate reference-bar validation failed", degraded=True, refs=existing_refs)
        for ref in existing_refs:
            if ref["dependency_kind"] == "reference_bar" and ref["ticker"] in governed_bars:
                return _fallback_abort(f"candidate/governed classification conflict: {ref['ticker']}", degraded=False, refs=existing_refs)

        prior_any, prior_timely = self.cohorts[0].ledger.read_prior_evaluated_events(epoch_id, session)
        shared_data: dict[str, Any] = {}
        pending_issues: dict[str, CandidateInputIssue] = {}
        pending_cohorts: dict[str, set[str]] = {}
        pending_skips: dict[str, set[tuple[str, str]]] = {}
        bar_quarantines: set[str] = set()
        issue_stamp = processed_at.isoformat()

        def _stage_issue(
            hsigs: Mapping[str, Any], dep_kind: str, ticker: str, reason_code: str,
            detail: str = "", severity: CandidateIssueSeverity = "provider_outage",
        ) -> None:
            issue = _make_issue(epoch_id, session, dep_kind, ticker, reason_code, issue_stamp, detail=detail, severity=severity)
            existing = pending_issues.get(issue.issue_id)
            if existing is None or (existing.severity != "provider_outage" and issue.severity == "provider_outage"):
                pending_issues[issue.issue_id] = issue
            horizons = {h for h, (sigs, _, _) in hsigs.items() if any(str(s.get("ticker", "")).strip().upper() == issue.ticker for s in sigs)}
            affected = [b.config.name for b in self.cohorts if b.config.horizon in horizons] or all_names
            pending_cohorts.setdefault(issue.issue_id, set()).update(affected)

        def _record_skips(hsigs: Mapping[str, Any], ticker: str) -> None:
            norm = ticker.strip().upper()
            for h, (sigs, _, _) in hsigs.items():
                pid = self._policy_id_for_horizon(h)
                for sig in sigs:
                    if str(sig.get("ticker", "")).strip().upper() == norm:
                        st = str(sig.get("strategy", "")).strip()
                        meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
                        ek = _sc.resolve_signal_event_key(st, norm, meta, session)
                        if ek and st:
                            pending_skips.setdefault(pid, set()).add((ek, st))

        try:
            # Phase 2: fetch, prefilter, screen, LLM enrich, R5 containment, R12 validate, cutoff partition
            phase2 = self._run_phase2_screening(trading_date, session, epoch_id, processed_at, prior_timely)
            shared_data = phase2["shared_data"]
            if phase2["unclassified_silence"]:
                self._commit_protective_exits_fallback(session, governed_bars, shared_data)
                self.generation_db.invalidate_epoch(epoch_id, session, "unclassified_strategy_silence")
                return self._finalize_projection(
                    session,
                    epoch_id,
                    {
                        b.config.name: failure_result(
                            "unclassified_strategy_silence",
                            degraded=False,
                            execution_valid=True,
                            staging_valid=False,
                        )
                        for b in self.cohorts
                    },
                )
            horizon_signals = phase2["horizon_signals"]
            retained_by_horizon = phase2.get("retained_keys_by_horizon", {})
            for h, faults in phase2["isolated_by_horizon"].items():
                pid = self._policy_id_for_horizon(h)
                retained_keys = retained_by_horizon.get(h, frozenset())
                for f in faults:
                    if f.event_key and f.strategy and (f.event_key, f.strategy) in retained_keys:
                        continue
                    _stage_issue(horizon_signals, f.dependency_kind, f.ticker, f.reason_code, f.detail, f.severity)
                    if f.severity == "isolated" and f.event_key and f.strategy:
                        pending_skips.setdefault(pid, set()).add((f.event_key, f.strategy))

            # Phase 3A: candidate reference bars
            cand_bars, ref_q = self._run_phase3a_candidate_bars(
                session, processed_at, governed_bars, horizon_signals, _stage_issue, _record_skips
            )
            bar_quarantines.update(ref_q)
            if ref_q:
                horizon_signals = filter_horizon_signals(horizon_signals, ref_q)

            # Phase 3B: candidate 61d SIP volatility (R3, R9)
            vol_evidence, vol_q = self._run_phase3b_candidate_volatility(
                session, processed_at, shared_data, horizon_signals, _stage_issue, _record_skips
            )
            if vol_q:
                horizon_signals = filter_horizon_signals(horizon_signals, vol_q)
                for tk in vol_q:
                    cand_bars.pop(tk, None)

            # Phase 4A: optional enrichment & pre-filtered committee synthesis
            enrichment, committee_by_book = self._run_phase4a_enrichment_and_committee(
                session, epoch_id, horizon_signals, phase2["model_deadline"],
                phase2["model_coverage"], phase2["profiles"], phase2["profile_errors"],
            )
        except _StagingOutageAbort as abort:
            refs = [_issue_reference(i, pending_cohorts.get(iid, ())) for iid, i in pending_issues.items()]
            return _fallback_abort(
                abort.reason, degraded=abort.degraded or has_blocking_candidate_issues(refs),
                refs=refs, quarantines=sorted(bar_quarantines), data=shared_data,
            )
        except Exception:
            try:
                self._commit_protective_exits_fallback(session, governed_bars, shared_data)
            except Exception as fb_err:
                logger.exception("Best-effort protective-exit fallback failed after Phase 2-4A error: %s", fb_err)
            raise

        # TX 2: atomic cross-cohort commit of all 12 staging tables + staging_runs
        try:
            return self._commit_staging_tx2(
                session=session, epoch_id=epoch_id, governed_bars=governed_bars,
                candidate_bars=cand_bars, bar_quarantines=sorted(bar_quarantines),
                shared_data=shared_data, horizon_signals=horizon_signals,
                horizon_non_actionable=phase2["horizon_non_actionable"],
                vol_evidence=vol_evidence, enrichment=enrichment,
                committee_by_book=committee_by_book, model_coverage=phase2["model_coverage"],
                prior_any=prior_any, prior_timely=prior_timely,
                pending_issues=list(pending_issues.values()), pending_cohorts=pending_cohorts,
                pending_skips=pending_skips, processed_at=processed_at,
            )
        except Exception:
            try:
                self._commit_protective_exits_fallback(session, governed_bars, shared_data)
            except Exception as fb_err:
                logger.exception("Best-effort protective-exit fallback failed after TX 2 rollback: %s", fb_err)
            raise

    def _load_governed_reference_bars(
        self, session: date, epoch_id: str, bundle: Any, cohort_scopes: Mapping[str, tuple[str, ...]]
    ) -> dict[str, Any]:
        governed: dict[str, Any] = {}
        try:
            for book in self.cohorts:
                name = book.config.name
                cbdl = bundle.for_tickers(cohort_scopes[name]) if bundle is not None and name in cohort_scopes else bundle
                bars = (
                    book.executor.validated_execution_reference_bars(session, epoch_id, cbdl)
                    if cbdl is not None
                    else book.executor.validated_execution_reference_bars(session, epoch_id)
                )
                for ticker, bar in bars.items():
                    if ticker in governed and governed[ticker] != bar:
                        raise ValueError(f"conflicting governed execution bar for {ticker}/{session}")
                    governed[ticker] = bar
        except Exception as err:
            _log_boundary_failure("governed_reference_bars", session, err)
            raise
        return governed

    # ------------------------------------------------------------------
    # Phase 2: Shared Tier-2 Fetch, Screening, LLM Enrichment & Validation
    # ------------------------------------------------------------------

    def _run_phase2_screening(
        self, trading_date: str, session: date, epoch_id: str, processed_at: datetime,
        prior_timely: Mapping[str, set[tuple[str, str]]],
    ) -> dict[str, Any]:
        all_pids = {b.policy_id for b in self.cohorts}
        prior_earn = _sc.intersect_prior_event_keys(prior_timely, all_pids, "earnings_call")
        lookback = max(120, 2 * int(self.config.portfolio_policy.volatility_lookback_sessions))
        lookback_start = (datetime.strptime(trading_date, "%Y-%m-%d") - timedelta(days=lookback)).strftime("%Y-%m-%d")

        prefilter_fn = self._build_earnings_liquidity_prefilter(
            trading_date, session, processed_at
        )
        fetch_kwargs: dict[str, Any] = {
            "needed_sources": self._needed_sources(),
            "prior_earnings_event_keys": prior_earn,
            "blocked_tickers": self.config.blocked_tickers,
        }
        if prefilter_fn is not None:
            fetch_kwargs["earnings_liquidity_prefilter"] = prefilter_fn
        shared_data = self.data_acquisition.fetch_all_data(
            lookback_start, trading_date, **fetch_kwargs
        )
        if not isinstance(shared_data, dict):
            raise _StagingOutageAbort("shared_source_bundle_invalid", degraded=False)
        yf_in = shared_data.get("yfinance")
        if isinstance(yf_in, dict) and isinstance(yf_in.get("prices"), dict):
            self.data_acquisition.price_cache.update(yf_in["prices"])

        earn_excl = self._prefilter_earnings_liquidity(trading_date, session, processed_at, shared_data, prior_earn)
        outer = current_model_deadline()
        model_deadline = min(time.monotonic() + model_phase_budget_seconds(self.config), outer if outer is not None else float("inf"))
        prior_govt = _sc.intersect_prior_event_keys(prior_timely, all_pids, "govt_contracts")
        profiles, profile_errors = self._prefetch_govt_market_caps(
            trading_date, session, processed_at, shared_data, prior_govt, model_deadline,
            now_fn=lambda: datetime.now(timezone.utc),
        )

        horizons = tuple(sorted({b.config.horizon for b in self.cohorts}))
        horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]] = {}
        isolated_by_horizon: dict[str, list[_sc.IsolatedCandidateFault]] = {}

        with response_memo_scope():
            for h in horizons:
                h_iso: list[_sc.IsolatedCandidateFault] = []
                with model_budget(model_deadline):
                    sigs, reg, hlth = self._screen_for_horizon(
                        shared_data, trading_date, h,
                        prior_timely_by_policy=prior_timely, earnings_liquidity_exclusions=earn_excl,
                        govt_profile_errors=profile_errors, isolated_faults_out=h_iso,
                    )
                horizon_signals[h] = (sigs, reg, hlth)
                if h_iso:
                    isolated_by_horizon[h] = h_iso

        retained_keys_by_horizon: dict[str, set[tuple[str, str]]] = {}
        for h in horizons:
            sigs, reg, hlth = horizon_signals[h]
            try:
                sigs, hlth = self._include_retained_late_signals(session, epoch_id, h, sigs, hlth)
            except (KeyError, TypeError, ValueError) as exc:
                _log_boundary_failure("retained_late_signals", session, exc)
                raise _StagingOutageAbort("retained_candidate_evidence_invalid") from exc
            horizon_signals[h] = (sigs, reg, hlth)
            ret_keys: set[tuple[str, str]] = set()
            for sig in sigs:
                meta = sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}
                if meta.get("retained_from_signal_id"):
                    st = str(sig.get("strategy", "")).strip()
                    tk = str(sig.get("ticker", "")).strip().upper()
                    if st and tk:
                        try:
                            ek = _sc.resolve_signal_event_key(st, tk, meta, session)
                        except (TypeError, ValueError):
                            ek = str(sig.get("event_key") or "")
                        if ek:
                            ret_keys.add((ek, st))
            if ret_keys:
                retained_keys_by_horizon[h] = ret_keys
                if h in isolated_by_horizon:
                    isolated_by_horizon[h] = [
                        f for f in isolated_by_horizon[h]
                        if not (f.event_key and f.strategy and (f.event_key, f.strategy) in ret_keys)
                    ]
            logger.info("Horizon %s: %d signals", h, len(sigs))

        combined = [s for sigs, _, _ in horizon_signals.values() for s in sigs]
        phase_hlth = [r for _, _, h in horizon_signals.values() for r in h]
        model_coverage: dict[str, Any] = {"complete": True}
        if model_sample_incomplete(combined, phase_hlth):
            model_coverage = {"complete": False, "reason": "model_deadline_exhausted"}
            for h, (sigs, reg, hlth) in list(horizon_signals.items()):
                sigs, hlth = hold_incomplete_model_sample(sigs, hlth, incomplete=True)
                horizon_signals[h] = (sigs, reg, hlth)

        for h, (_, _, hlth) in sorted(horizon_signals.items()):
            pid = self._policy_id_for_horizon(h)
            if not (
                len(hlth) == len(self._active_strategy_names)
                and {r.strategy for r in hlth} == self._active_strategy_names
                and all(r.epoch_id == epoch_id and r.session == session and r.policy_id == pid for r in hlth)
            ):
                return {"shared_data": shared_data, "unclassified_silence": True}

        # R12: validate candidate identities per active strategy; isolate defects into strategy_health.
        for h, (sigs, reg, hlth) in list(horizon_signals.items()):
            defective: dict[str, tuple[str, str]] = {}
            for sig in sigs:
                strat_name = str(sig.get("strategy", "")).strip()
                try:
                    _sc.validate_phase2_signals([sig], session)
                except (TypeError, ValueError) as exc:
                    _log_boundary_failure("phase2_signal_validation", session, exc)
                    if (
                        strat_name in self._active_strategy_names
                        and strat_name not in self._disabled_strategies
                    ):
                        defective.setdefault(strat_name, (type(exc).__name__, str(exc)))
                    else:
                        raise _StagingOutageAbort("candidate identity is incomplete", degraded=False) from exc
            if defective:
                clean_sigs = [s for s in sigs if str(s.get("strategy", "")).strip() not in defective]
                new_hlth: list[StrategyHealthRecord] = []
                for rec in hlth:
                    if rec.strategy in defective:
                        exc_type, exc_msg = defective[rec.strategy]
                        new_hlth.append(
                            replace(
                                rec,
                                status="strategy_defect",
                                signal_count=0,
                                evidence={
                                    **rec.evidence,
                                    "actionable_candidate_count": 0,
                                    "exception_type": exc_type,
                                    "validation_error": exc_msg[:160],
                                },
                            )
                        )
                    else:
                        new_hlth.append(rec)
                horizon_signals[h] = (clean_sigs, reg, new_hlth)
                if h in isolated_by_horizon:
                    isolated_by_horizon[h] = [
                        f for f in isolated_by_horizon[h] if f.strategy not in defective
                    ]

        cutoff = session_close(session)
        horizon_non_actionable: dict[str, list[dict[str, Any]]] = {}
        for h, (sigs, reg, hlth) in list(horizon_signals.items()):
            filters = [
                (
                    b.config.allowed_strategies, bool(_book_policy_config(b).short_eligible),
                    _sc.should_strip_llm_signal(use_llm=b.config.use_llm, committee_mode=b.config.committee_mode),
                    b.size_profile,
                )
                for b in self.cohorts if b.config.horizon == h
            ]
            act, non_act = _sc.partition_signals_by_cutoff(sigs, cutoff, filters)
            horizon_signals[h] = (act, reg, hlth)
            horizon_non_actionable[h] = non_act

        return {
            "shared_data": shared_data, "horizon_signals": horizon_signals,
            "horizon_non_actionable": horizon_non_actionable, "model_deadline": model_deadline,
            "model_coverage": model_coverage, "profiles": profiles, "profile_errors": profile_errors,
            "isolated_by_horizon": isolated_by_horizon,
            "retained_keys_by_horizon": retained_keys_by_horizon,
            "unclassified_silence": False,
        }

    def _build_earnings_liquidity_prefilter(
        self,
        trading_date: str,
        session: date,
        processed_at: datetime,
    ) -> Callable[[Sequence[str]], dict[str, str] | None] | None:
        """Build a single-call SIP liquidity prefilter for upstream Finnhub news budgeting."""
        if (
            "earnings_call" not in self._active_strategy_names
            or "earnings_call" in self._disabled_strategies
        ):
            return None
        fetch_fn = getattr(
            getattr(self, "_price_source", None), "fetch_liquidity_metrics", None
        )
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
                        session,
                        lookback_sessions=20,
                        now=processed_at,
                    )
            except Exception as exc:
                logger.warning(
                    "Alpaca SIP upstream liquidity prefilter error (%s) on %s; "
                    "deferring tradability validation to Phase 3A",
                    type(exc).__name__,
                    trading_date,
                )
                return {}
            if not isinstance(res, LiquidityCheckResult):
                return {}
            if res.provider_outage:
                logger.warning(
                    "Alpaca SIP liquidity pre-filter encountered provider outage on %s; "
                    "deferring tradability validation to Phase 3A",
                    trading_date,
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
                    trading_date,
                )
                return {}

        return _prefilter

    def _prefilter_earnings_liquidity(
        self, trading_date: str, session: date, processed_at: datetime,
        shared_data: Mapping[str, Any], prior_earn_keys: Collection[str],
    ) -> dict[str, str] | None:
        if "earnings_call" not in self._active_strategy_names or "earnings_call" in self._disabled_strategies:
            return None
        finnhub = shared_data.get("finnhub")
        if not isinstance(finnhub, Mapping):
            return {}
        precomputed = finnhub.get("earnings_liquidity_exclusions")
        if isinstance(precomputed, Mapping):
            return {
                str(tk).strip().upper(): str(reason)
                for tk, reason in precomputed.items()
                if str(tk).strip()
            }
        blocked = {str(tk).strip().upper() for tk in self.config.blocked_tickers if str(tk).strip()}
        prior = {str(k) for k in prior_earn_keys if k}
        tickers: set[str] = set()
        for key in ("transcripts", "earnings_calendar", "earnings"):
            entries = finnhub.get(key)
            if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes, Mapping)):
                continue
            for e in entries:
                if not isinstance(e, Mapping):
                    continue
                sym = str(e.get("symbol") or "").strip().upper()
                if not sym or sym in blocked:
                    continue
                yr, qtr = e.get("year"), e.get("quarter")
                if prior and yr not in (None, "") and qtr not in (None, ""):
                    try:
                        if canonical_event_key("earnings_call", sym, {"year": yr, "quarter": qtr}, session) in prior:
                            continue
                    except ValueError:
                        pass
                tickers.add(sym)
        if not tickers:
            return {}
        fetch_fn = getattr(
            getattr(self, "_price_source", None), "fetch_liquidity_metrics", None
        )
        if not callable(fetch_fn):
            return None
        try:
            res = fetch_fn(sorted(tickers), session, lookback_sessions=20, now=processed_at)
        except Exception as exc:
            logger.warning(
                "Alpaca SIP liquidity pre-filter error (%s) on %s; deferring to Phase 3A",
                type(exc).__name__,
                trading_date,
            )
            return {}
        if not isinstance(res, LiquidityCheckResult):
            return None
        if res.provider_outage:
            logger.warning("Alpaca SIP liquidity pre-filter outage on %s; deferring to Phase 3A", trading_date)
            return {}
        return {str(tk).strip().upper(): "illiquid_or_untradable" for tk, m in res.metrics.items() if not m.passes_liquidity_gate()}

    def _prefetch_govt_market_caps(
        self, trading_date: str, session: date, processed_at: datetime,
        shared_data: dict[str, Any], prior_govt_keys: Collection[str], model_deadline: float,
        *, now_fn: Callable[[], datetime] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if (
            "govt_contracts" not in self._active_strategy_names or "govt_contracts" in self._disabled_strategies
            or self.config.usaspending.scoring_mode != "cap_normalized"
            or shared_data.get("market_caps") is not None or _sc.provider_errors(shared_data, ("usaspending",))
        ):
            return {}, {}
        usa_cfg = self.config.usaspending
        usa = shared_data.get("usaspending", {})
        contracts = usa.get("data", {}).get("contracts", []) if isinstance(usa, Mapping) and isinstance(usa.get("data"), Mapping) else []
        if not isinstance(contracts, Iterable) or isinstance(contracts, (str, bytes, Mapping)):
            return {}, {}
        try:
            govt_tickers = extract_govt_contract_tickers(
                contracts, trading_date,
                {
                    "scoring_mode": "cap_normalized",
                    "min_award_amount": float(usa_cfg.min_award_amount) if usa_cfg.min_award_amount is not None else CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT,
                    "crosswalk_path": usa_cfg.crosswalk_path, "crosswalk_sha256": usa_cfg.crosswalk_sha256,
                    "prior_event_keys": prior_govt_keys, "blocked_tickers": self.config.blocked_tickers,
                },
            )
        except Exception:
            return {}, {}
        if not govt_tickers:
            shared_data["market_caps"] = {}
            return {}, {}

        profiles, profile_errors = {}, {}
        src = self.data_acquisition.registry.get("enrichment") or self.data_acquisition.registry.get("openbb")
        fetch_started = time.monotonic()
        if src is not None and src.is_available():
            try:
                with provider_budget("enrichment", model_deadline):
                    batch = src.fetch_profiles(govt_tickers)
                if isinstance(batch, Mapping):
                    profiles.update(batch["profiles"] if isinstance(batch.get("profiles"), Mapping) else {})
                    profile_errors.update(batch["errors"] if isinstance(batch.get("errors"), Mapping) else {})
            except Exception as exc:
                rc = exc.reason_code if isinstance(exc, SourceFetchError) else "provider_error"
                profile_errors = {t: {"status": "unavailable", "reason_code": rc} for t in govt_tickers}
        else:
            profile_errors = {t: {"status": "unavailable", "reason_code": "unavailable"} for t in govt_tickers}

        # R4 / DC-M8: evaluate causality using post-fetch clock (live now_fn when running via
        # run_daily, or deterministic processed_at + elapsed when called directly in tests).
        elapsed_s = max(0.0, time.monotonic() - fetch_started)
        post_fetch_at = (
            max(processed_at, now_fn())
            if now_fn is not None
            else processed_at + timedelta(seconds=elapsed_s)
        )
        obs_date = (
            session.isoformat()
            if post_fetch_at < session_open(next_session(session))
            else exchange_date(post_fetch_at).isoformat()
        )
        mcap_entries = _sc.causal_market_caps_from_enrichment({"profiles": profiles}, observed_date=obs_date)
        for t in govt_tickers:
            tk_u = str(t).strip().upper()
            if tk_u in profile_errors:
                continue
            entry = mcap_entries.get(tk_u)
            if isinstance(entry, Mapping):
                if not _mapping_is_causal(entry, session.isoformat(), _MARKET_CAP_DATE_KEYS):
                    profile_errors[tk_u] = {"status": "non_causal", "reason_code": "non_causal_market_cap"}
            elif obs_date > session.isoformat():
                profile_errors[tk_u] = {"status": "non_causal", "reason_code": "non_causal_market_cap"}
        shared_data["market_caps"] = mcap_entries
        return profiles, profile_errors

    def _screen_for_horizon(
        self, data: Mapping[str, Any], trading_date: str, horizon: str, *,
        prior_timely_by_policy: Mapping[str, set[tuple[str, str]]] | None = None,
        earnings_liquidity_exclusions: Mapping[str, str] | None = None,
        govt_profile_errors: Mapping[str, Any] | None = None,
        isolated_faults_out: list[_sc.IsolatedCandidateFault] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[StrategyHealthRecord]]:
        """Screen all configured strategies for one horizon."""
        if self._epoch_id is None:
            raise RuntimeError("metric epoch must exist before strategy screening")
        policy_id = self._policy_id_for_horizon(horizon)
        h_pids = {b.policy_id for b in getattr(self, "cohorts", ()) if b.config.horizon == horizon}
        session_date = date.fromisoformat(trading_date)
        signal_data = dict(data)
        regime_model = _build_regime_model(signal_data, self.config, trading_date)
        breaker = evaluate_strategy_circuit_breaker(signal_data, self.strategies)
        regime_model["strategy_circuit_breaker"] = breaker

        all_signals: list[dict[str, Any]] = []
        health: list[StrategyHealthRecord] = []

        for strat in self.strategies:
            hid = metric_stable_id("health", self._epoch_id, session_date, policy_id, strat.name)
            if disabled := self._disabled_strategies.get(strat.name):
                health.append(StrategyHealthRecord(
                    hid, self._epoch_id, session_date, policy_id, strat.name, "disabled_by_policy", 0,
                    {"reason": disabled, "data_sources": sorted(strat.data_sources), "candidate_count": 0},
                ))
                continue

            bstate = breaker.get(strat.name, {"available": True, "failed_sources": []})
            if not bstate["available"]:
                failed_srcs = list(bstate.get("failed_sources", []))
                logger.warning("Tier-2 circuit breaker: %s unavailable due to %s", strat.name, failed_srcs)
                health.append(StrategyHealthRecord(
                    hid, self._epoch_id, session_date, policy_id, strat.name, "data_failure", 0,
                    {
                        "tier": "tier2_strategy", "circuit_breaker": "unavailable",
                        "failed_sources": failed_srcs, "provider_errors": _sc.provider_errors(data, strat.data_sources),
                        "data_sources": sorted(strat.data_sources), "candidate_count": 0,
                        "admission_manifest": admit_candidates(strat.name, [], budget=None).admission_manifest,
                    },
                ))
                continue

            try:
                params = dict(strat.get_default_params(horizon=horizon) or {})
                prior_ek = _sc.intersect_prior_event_keys(prior_timely_by_policy, h_pids, strat.name)
                params.update(prior_event_keys=prior_ek, blocked_tickers=self.config.blocked_tickers)
                excl = earnings_liquidity_exclusions if strat.name == "earnings_call" and earnings_liquidity_exclusions is not None else None
                if excl is not None:
                    params["excluded_tickers"] = excl
                if strat.name == "govt_contracts":
                    u = self.config.usaspending
                    if u.crosswalk_path is not None:
                        params.update(crosswalk_path=u.crosswalk_path, crosswalk_sha256=u.crosswalk_sha256)
                    params["min_award_amount"] = u.min_award_amount
                    if u.scoring_mode == "cap_normalized":
                        params.update(scoring_mode="cap_normalized", min_award_to_mcap=u.min_award_to_mcap, full_score_ratio=u.full_score_ratio)
                candidates = strat.screen(signal_data, trading_date, params)
                if not hasattr(candidates, "admission_manifest"):
                    candidates = admit_candidates(
                        strat.name, candidates, budget=None, prior_event_keys=prior_ek,
                        blocked_tickers=self.config.blocked_tickers, excluded_tickers=excl,
                    )
                manifest, error = candidates.admission_manifest, None
            except Exception as exc:
                candidates, manifest, error = [], None, exc
                logger.exception("Strategy %s screen failed", strat.name)

            if candidates:
                candidates = self._enrich_with_llm(candidates, strat.name, regime_context=regime_model)

            usa = data.get("usaspending")
            cont = _sc.classify_tier2_containment(
                strategy_name=strat.name, candidates=candidates, session=session_date,
                base_provider_errors=_sc.provider_errors(data, strat.data_sources),
                admission_manifest=manifest,
                usaspending_coverage=usa.get("coverage") if strat.name == "govt_contracts" and isinstance(usa, Mapping) else None,
                govt_profile_errors=govt_profile_errors, analyzer_missing=self._analyzer is None,
            )
            error = error or cont.defect_error
            if isolated_faults_out is not None and cont.isolated_faults:
                isolated_faults_out.extend(cont.isolated_faults)

            surviving = [*cont.actionable, *cont.non_actionable]
            hrec = classify_strategy_run(
                epoch_id=self._epoch_id, session=session_date, policy_id=policy_id, strategy=strat.name,
                data_sources=tuple(strat.data_sources), candidates=surviving,
                provider_errors=cont.blocking_provider_errors, exception=error, admission_manifest=manifest,
            )
            ev = hrec.evidence
            ev["actionable_candidate_count"] = len(cont.actionable)
            if cont.scope_excluded_count > 0:
                ev["excluded_count"] = int(ev.get("excluded_count", 0)) + cont.scope_excluded_count
            if cont.non_actionable_reasons:
                ev["non_actionable_reasons"] = list(cont.non_actionable_reasons)
            if cont.unreviewed_award_count > 0:
                ev["unreviewed_award_count"] = cont.unreviewed_award_count
                if cont.unreviewed_award_ids:
                    ev["unreviewed_award_ids"] = list(cont.unreviewed_award_ids)
            scov = {
                s: _deterministic_source_coverage(data[s]["coverage"])
                for s in strat.data_sources if isinstance(data.get(s), Mapping) and "coverage" in data[s]
            }
            if scov:
                ev["source_coverage"] = scov
            health.append(hrec)
            all_signals.extend(_sc.signal_dict_from_candidate(c, strat.name) for c in surviving)

        all_signals, health = hold_incomplete_model_sample(all_signals, health)
        blocked = {t.upper() for t in self.config.blocked_tickers}
        deduped = [s for s in all_signals if str(s.get("ticker", "")).strip() and str(s["ticker"]).upper() not in blocked]
        return deduped, regime_model, health

    def _enrich_with_llm(
        self, candidates: list[Candidate], strategy_name: str, regime_context: dict[str, Any] | None = None
    ) -> list[Candidate]:
        if current_model_deadline() is None:
            with model_budget(time.monotonic() + model_phase_budget_seconds(self.config)):
                return self._enrich_with_llm(candidates, strategy_name, regime_context)

        enriched = list(candidates)
        for c in enriched:
            c.metadata.setdefault("raw_direction", c.direction)
        required = [c for c in enriched if c.metadata.get("needs_llm_analysis")]
        try:
            outcomes = analyze_candidates(
                required, analyzer=self._analyzer,
                analyze_one=lambda c, w: self._analyze_candidate(c, strategy_name, regime_context, w),
                max_workers=self.config.candidate_analysis_workers,
            )
        except ValueError:
            outcomes = [CandidateAnalysisOutcome(c, "analysis_unavailable") for c in required]

        for out in outcomes:
            if not out.failure:
                continue
            c = out.candidate
            c.metadata.update(analysis_status="failed", analysis_failure_reason=out.failure)
            if not _sc.has_optional_deterministic_analysis(c.metadata) or out.failure == "model_deadline_exhausted":
                c.journal_only = True
                c.metadata.setdefault("non_actionable_reason", "required_analysis_failed")

        if any(c.metadata.get("analysis_failure_reason") == "model_deadline_exhausted" for c in enriched):
            for c in enriched:
                c.journal_only = True
                c.metadata.update(
                    analysis_status="failed", analysis_failure_reason="model_deadline_exhausted",
                    non_actionable_reason="model_sample_incomplete",
                )
        return enriched

    def _analyze_candidate(
        self, c: Candidate, strategy_name: str, regime_context: dict[str, Any] | None, analyzer: Any
    ) -> str:
        """Analyze one candidate via immutable ``AnalysisResult``."""
        atype = c.metadata.get("analysis_type", "")
        optional = _sc.has_optional_deterministic_analysis(c.metadata)
        try:
            model_timeout()
            if analyzer is None:
                raise ValueError("analysis_unavailable")
            req_fields = {"earnings_call": ("analysis_text", "transcript_text"), "supply_chain": ("headline", "summary")}.get(atype)
            if req_fields and not any(isinstance(c.metadata.get(k), str) and c.metadata[k].strip() for k in req_fields):
                raise ValueError("missing_source_text")
            m = c.metadata
            if atype == "earnings_call":
                raw = analyzer.analyze_earnings_call(m.get("analysis_text", m.get("transcript_text", "")), c.ticker, regime_context=regime_context, text_source=m.get("text_source", "earnings_news"))
            elif atype == "supply_chain":
                raw = analyzer.analyze_supply_chain(m.get("headline", ""), m.get("summary", ""), c.ticker, m.get("affected_peers", []), regime_context=regime_context)
            elif atype == "commodity_macro":
                raw = analyzer.analyze_commodity_macro(ticker=c.ticker, commodity_name=m.get("commodity", ""), cot_context=m.get("cot_evidence", {}), macro_context=m.get("macro_evidence", {}), regime_context=regime_context)
            elif atype == "ag_weather":
                ag_ctx = {k: m.get(k, 0 if k == "drought_score" else {}) for k in ("drought_score", "drought_states", "noaa_data", "usda_data")}
                raw = analyzer.analyze_ag_weather(ticker=c.ticker, commodity_name=m.get("commodity", c.ticker), ag_context=ag_ctx, trailing_return=m.get("trailing_return", 0), hold_days=m.get("hold_days", 21), regime_context=regime_context)
            else:
                raise ValueError(f"unsupported_required_analysis:{atype}")

            model_timeout()
            if isinstance(raw, AnalysisResult):
                if raw.provenance:
                    m["model_provenance"] = dict(raw.provenance)
                if raw.failure == "model_deadline_exhausted":
                    raise ModelDeadlineExceeded("model_deadline_exhausted")
                llm_res = dict(raw.payload) if isinstance(raw.payload, Mapping) else {}
            else:
                llm_res = dict(raw) if isinstance(raw, Mapping) else {}

            score = _sc.validate_llm_payload(llm_res, optional=optional, ticker=c.ticker)
            llm_res["conviction" if "conviction" in llm_res else "score"] = score
            m.setdefault("raw_direction", c.direction)
            c.direction, c.score = llm_res["direction"], score
            c.set_llm_conviction(score) if hasattr(c, "set_llm_conviction") else setattr(c, "llm_conviction", score)
            m.update(llm_analysis=llm_res, analysis_status="validated")
            if m.get("non_actionable_reason") == "missing_source_text":
                m.pop("non_actionable_reason", None)
                c.journal_only = False
            return ""
        except Exception as exc:
            c.metadata["analysis_status"] = "failed"
            reason = (
                "model_deadline_exhausted" if isinstance(exc, ModelDeadlineExceeded)
                else (str(exc) if isinstance(exc, ValueError) and str(exc).startswith(_KNOWN_ANALYSIS_ERR_PREFIXES) else "analysis_unavailable")
            )[:160]
            c.metadata["analysis_failure_reason"] = reason
            if not optional or isinstance(exc, ModelDeadlineExceeded):
                c.journal_only = True
                c.metadata.setdefault("non_actionable_reason", "required_analysis_failed")
            logger.warning("LLM analysis failed for %s/%s: %s", strategy_name, c.ticker, reason)
            return reason

    def _include_retained_late_signals(
        self, session: date, epoch_id: str, horizon: str,
        signals: list[dict[str, Any]], health: list[StrategyHealthRecord],
    ) -> tuple[list[dict[str, Any]], list[StrategyHealthRecord]]:
        cutoff = session_close(session)
        disabled = set(self._disabled_strategies)
        retained: dict[tuple[str, str], dict[str, Any]] = {}
        ident = lambda s: (str(s["strategy"]), _sc.resolve_signal_event_key(str(s["strategy"]), str(s["ticker"]), s.get("metadata", {}), session))
        seen: set[tuple[str, bool]] = set()
        for book in self.cohorts:
            if book.config.horizon != horizon:
                continue
            strip = _sc.should_strip_llm_signal(use_llm=book.config.use_llm, committee_mode=book.config.committee_mode)
            if (book.policy_id, strip) in seen:
                continue
            seen.add((book.policy_id, strip))
            for rec, ctx, _ in book.ledger.read_pending_cutoff_late_signals(epoch_id, book.policy_id, session):
                stored = ctx.get("signal")
                if not isinstance(stored, dict):
                    raise ValueError(f"signal {rec.signal_id} lacks canonical committee context")
                meta = stored.get("metadata", {})
                vdir = str(_sc.project_signal_for_view({**stored, "direction": rec.direction}, strip_llm_signal=True).get("direction", "")).strip() if strip else rec.direction
                if (
                    rec.strategy in disabled or stored.get("journal_only") or vdir not in {"long", "short"}
                    or not isinstance(meta, dict) or meta.get("non_actionable_reason") or rec.observed_at > cutoff
                    or (meta.get("needs_llm_analysis") and meta.get("analysis_status") != "validated" and not meta.get("deterministic_evidence_complete"))
                ):
                    continue
                item = {**stored, "metadata": {**meta, "retained_from_signal_id": rec.signal_id}}
                retained.setdefault(ident(item), item)
        if not retained:
            return signals, health
        combined = [retained[k] for k in sorted(retained)] + [s for s in signals if ident(s) not in retained]
        counts: dict[str, int] = {}
        for strat, _ in retained:
            counts[strat] = counts.get(strat, 0) + 1
        updated = [replace(r, evidence={**r.evidence, "retained_late_candidates": counts[r.strategy]}) if r.strategy in counts else r for r in health]
        return combined, updated

    # ------------------------------------------------------------------
    # Phase 3A & 3B: Candidate Reference Bars & SIP Volatility (DB-Read-Only)
    # ------------------------------------------------------------------

    def _run_phase3a_candidate_bars(
        self, session: date, processed_at: datetime, governed_bars: Mapping[str, Any],
        horizon_signals: Mapping[str, Any], stage_issue: Any, record_skips: Any,
    ) -> tuple[dict[str, Any], set[str]]:
        sig_tickers = {str(s.get("ticker", "")).strip().upper() for sigs, _, _ in horizon_signals.values() for s in sigs if str(s.get("ticker", "")).strip()}
        cand_only = sig_tickers - set(governed_bars)
        if not cand_only:
            return {}, set()
        max_age = timedelta(hours=float(self.config.paper_ledger.bar_max_age_hours))
        cand_bars: dict[str, Any] = {}
        quarantined_out: set[str] = set()
        try:
            resolver = getattr(self._price_source, "resolve_candidate_daily_bars", None)
            if callable(resolver):
                res = resolver(sorted(cand_only), session, processed_at, max_age)
            else:
                strict = ensure_reference_bars(self._price_source, cand_only, session, processed_at, max_age)
                res = CandidateBarResolution(
                    {(t, session): b for t, b in strict.items()},
                    tuple(CandidateBarAttempt(t, session, 1, b.source, b.fetched_at, b.open, b.high, b.low, b.close, None) for t, b in sorted(strict.items())),
                    frozenset(), frozenset(),
                )
            attempts = {a.ticker: a for a in res.attempts}
            bar_tickers: set[str] = set()
            for (tk, b_sess), bar in res.bars.items():
                if tk in governed_bars:
                    raise _StagingOutageAbort(f"candidate/governed classification conflict: {tk}", degraded=False)
                if b_sess != session or bar.ticker != tk or bar.session != session or tk not in cand_only:
                    raise ValueError(f"unexpected candidate bar for {tk}/{b_sess}")
                final = attempts.get(tk)
                if final is None or final.validation_error is not None or _bar_signature(final) != _bar_signature(bar):
                    raise ValueError(f"candidate bar does not match final successful attempt for {tk}")
                bar_tickers.add(tk)
                cand_bars[tk] = bar

            quarantined = set(res.quarantined_tickers)
            if (bar_tickers & quarantined) or not (quarantined <= cand_only) or (bar_tickers | quarantined) != cand_only:
                raise ValueError("contradictory candidate bar resolution")

            local_fail = getattr(res, "local_failures", None) or {}
            has_peer = bool(res.bars) or bool(governed_bars)
            for tk in sorted(quarantined):
                att = attempts.get(tk)
                if att is None or att.validation_error is None:
                    raise ValueError(f"quarantined candidate missing failed attempt for {tk}")
                err_txt, lreason = str(att.validation_error or ""), local_fail.get(tk)
                if lreason in {"missing_data", "stale_data"} and has_peer:
                    rc, det, sev = lreason, f"local_proven:{lreason}", "isolated"
                elif lreason in VALID_CANDIDATE_REASON_CODES:
                    rc, det, sev = lreason, f"local_proven:{lreason}", "provider_outage"
                else:
                    rc = "missing_data" if err_txt.startswith("missing ") else "provider_error" if err_txt.startswith("provider_error ") else "stale_data" if err_txt.startswith(("stale ", "pre-close ")) else "invalid_data"
                    det, sev = err_txt, "provider_outage"
                stage_issue(horizon_signals, "reference_bar", tk, rc, det, sev)
                if sev == "isolated":
                    record_skips(horizon_signals, tk)
                quarantined_out.add(tk)
        except _StagingOutageAbort:
            raise
        except Exception as err:
            _log_boundary_failure("candidate_reference_resolution", session, err)
            raise _StagingOutageAbort("candidate reference-bar validation failed", degraded=True) from err
        return cand_bars, quarantined_out

    def _run_phase3b_candidate_volatility(
        self, session: date, processed_at: datetime, shared_data: Mapping[str, Any],
        horizon_signals: Mapping[str, Any], stage_issue: Any, record_skips: Any,
    ) -> tuple[dict[str, float], set[str]]:
        """R3 + R9: 61d candidate vol via direct Alpaca SIP fetch_close_history(adjustment='split')."""
        price_cache = self.data_acquisition.price_cache
        cand_tickers = {str(s.get("ticker", "")).strip().upper() for sigs, _, _ in horizon_signals.values() for s in sigs if str(s.get("ticker", "")).strip()}
        if not cand_tickers:
            return {}, set()
        lookback = int(self.config.portfolio_policy.volatility_lookback_sessions)
        floor = float(self.config.portfolio_policy.annualized_volatility_floor)
        desc = [previous_session(session)]
        for _ in range(lookback):
            desc.append(previous_session(desc[-1]))
        expected = tuple(reversed(desc))
        inv = lambda ts: _sc.invalid_volatility_tickers(price_cache, ts, lookback=lookback, floor=floor, expected_sessions=expected)

        vol_q: set[str] = set()
        try:
            need = inv(cand_tickers)
            yf_payload = shared_data.get("yfinance") if isinstance(shared_data, Mapping) else None
            fetch_hist = getattr(self._price_source, "fetch_close_history", None)
            sip_missing: set[str] = set()
            sip_ok = False
            if need and callable(fetch_hist):
                for tk in need:
                    price_cache.pop(tk, None)
                res = fetch_hist(sorted(need), expected[0], expected[-1], adjustment="split", now=processed_at)
                if not isinstance(res, CloseHistoryResult) or res.provider_outage:
                    raise RuntimeError("price history provider outage")
                price_cache.update(res.closes)
                sip_missing = {str(t).strip().upper() for t in res.missing}
                sip_ok = True

            to_q = sorted(set(inv(need)) | (sip_missing & set(need)))
            if to_q:
                if not sip_ok and _has_yfinance_price_outage(yf_payload):
                    raise RuntimeError("price history provider outage")
                has_peer = any(not inv([p]) for p in sorted(set(price_cache) - set(to_q)))
                reasons_by_tk = {tk: _classify_volatility_reason(price_cache, tk, expected) for tk in to_q}
                unproven = [
                    tk for tk, rc in reasons_by_tk.items()
                    if rc in {"missing_data", "stale_data", "invalid_data"} and not has_peer
                ]
                if unproven or (not sip_ok and not has_peer):
                    for tk in to_q:
                        stage_issue(
                            horizon_signals,
                            "volatility_history",
                            tk,
                            reasons_by_tk[tk] if reasons_by_tk[tk] in VALID_CANDIDATE_REASON_CODES else "provider_error",
                            "unproven_volatility_miss_without_healthy_peer",
                            "provider_outage",
                        )
                    raise RuntimeError("unproven candidate volatility miss without healthy peer")
                for tk in to_q:
                    stage_issue(horizon_signals, "volatility_history", tk, reasons_by_tk[tk], "", "isolated")
                    record_skips(horizon_signals, tk)
                    vol_q.add(tk)
            return build_annualized_volatility_evidence(price_cache, cand_tickers - vol_q, lookback_sessions=lookback, floor=floor, expected_sessions=expected), vol_q
        except Exception as err:
            _log_boundary_failure("staging_volatility", session, err)
            rc = err.reason_code if isinstance(err, SourceFetchError) else ("invalid_data" if isinstance(err, ValueError) else "provider_error")
            raise _StagingOutageAbort(f"shared staging volatility evidence failed: {rc}", degraded=False) from err

    # ------------------------------------------------------------------
    # Phase 4A: Optional Enrichment & Pre-Filtered Horizon Committee Synthesis
    # ------------------------------------------------------------------

    def _fetch_enrichment(
        self, signals: list[dict[str, Any]], *,
        prefetched_profiles: Mapping[str, Any] | None = None,
        prefetched_profile_errors: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        tickers = sorted({str(s.get("ticker", "")) for s in signals if s.get("ticker")})
        if not tickers:
            return {}
        src = self.data_acquisition.registry.get("enrichment") or self.data_acquisition.registry.get("openbb")
        out: dict[str, Any] = {}
        if src is not None and src.is_available():
            pref, perr = prefetched_profiles or {}, prefetched_profile_errors or {}
            profs = {t: pref[t] for t in tickers if t in pref}
            errs = {t: perr[t] for t in tickers if t in perr}
            rem = [t for t in tickers if t not in profs and t not in errs]
            if rem:
                batch = src.fetch_profiles(rem)
                if isinstance(batch, Mapping):
                    profs.update(batch["profiles"] if isinstance(batch.get("profiles"), Mapping) else {})
                    errs.update(batch["errors"] if isinstance(batch.get("errors"), Mapping) else {})
            if profs:
                out["profiles"] = profs
            if errs:
                out["errors"] = {"yfinance_profile": errs}
        return out

    def _run_phase4a_enrichment_and_committee(
        self, session: date, epoch_id: str, horizon_signals: Mapping[str, Any],
        model_deadline: float, model_coverage: Mapping[str, Any],
        prefetched_profiles: Mapping[str, Any], prefetched_profile_errors: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, tuple[list[TradeRecommendation], dict[str, Any]]]]:
        all_sigs = [s for sigs, _, _ in horizon_signals.values() for s in sigs]
        try:
            with provider_budget("enrichment", model_deadline):
                enrichment = self._fetch_enrichment(
                    all_sigs, prefetched_profiles=prefetched_profiles, prefetched_profile_errors=prefetched_profile_errors
                )
        except SourceFetchError as err:
            enrichment = {"errors": {"openbb": {"reason_code": err.reason_code, "status": "unavailable"}}}
        except Exception as err:
            _log_boundary_failure("decision_enrichment", session, err)
            enrichment = {"errors": {"openbb": {"reason_code": "provider_error", "status": "unavailable"}}}

        books_by_key: dict[tuple[Any, ...], list[CohortBook]] = {}
        key_by_book: dict[str, tuple[Any, ...]] = {}
        for h, (hsigs, _, _) in sorted(horizon_signals.items()):
            hbooks = [b for b in self.cohorts if b.config.horizon == h]
            has_cm = any(str(s.get("strategy", "")) == "commodity_macro" for s in hsigs)
            for b in hbooks:
                alw = tuple(sorted(b.config.allowed_strategies)) if b.config.allowed_strategies is not None else None
                cm = (bool(b.size_profile.commodity_eligible), tuple(sorted(b.size_profile.commodity_instruments))) if has_cm else None
                ckey: tuple[Any, ...] = (h, bool(b.config.use_llm), b.config.committee_mode, alw, cm)
                key_by_book[b.config.name] = ckey
                books_by_key.setdefault(ckey, []).append(b)

        cache: dict[tuple[Any, ...], tuple[list[TradeRecommendation], dict[str, Any]]] = {}
        for ckey in sorted(books_by_key, key=lambda k: (k[0], k[1], k[2], k[3] is not None, k[3] or (), str(k[4]))):
            h, use_llm, mode, alw, _ = ckey
            kbooks = books_by_key[ckey]
            if kbooks and all(b.ledger.committee_decision(session, epoch_id, b.policy_id) is not None for b in kbooks):
                cache[ckey] = ([], {"status": "replayed"})
                continue
            hsigs, hreg, _ = horizon_signals[h]
            projected = _sc.eligible_for_book(
                hsigs, allowed_strategies=alw, short_allowed=any(bool(_book_policy_config(b).short_eligible) for b in kbooks),
                profile=kbooks[0].size_profile, strip_llm_signal=_sc.should_strip_llm_signal(use_llm=use_llm, committee_mode=mode),
            )
            comm = PortfolioCommittee(self.config, enabled=bool(use_llm and mode == "committee"))
            with model_budget(model_deadline):
                hrecs = comm.synthesize_horizon(horizon=h, signals=projected, regime=hreg, enrichment=enrichment, model_coverage=model_coverage)
            hstatus = dict(comm.last_decision_status or {"status": "selected" if hrecs else "no_candidates", "model_coverage": dict(model_coverage), "shared_horizon_synthesis": True})
            if mode != "committee" or alw is not None:
                hstatus["committee_mode"] = mode
                if alw is not None:
                    hstatus["allowed_strategies"] = list(alw)
            cache[ckey] = (list(hrecs), hstatus)
        return enrichment, {name: cache[ckey] for name, ckey in key_by_book.items()}

    # ------------------------------------------------------------------
    # Deterministic Tier-1 Exit Specs & Protective-Exit Fallback TX
    # ------------------------------------------------------------------

    def _build_exit_specs(
        self, book: CohortBook, session: date, cutoff: datetime, eligible_session: date,
        raw_bars: Mapping[str, Any], data: Mapping[str, Any], horizon: str,
        *, exit_reasons: dict[str, str] | None = None,
    ) -> tuple[list[tuple[OrderIntent, tuple[tuple[str, int], ...]]], list[OrderIntent]]:
        """Build deterministic next-open exits or one persistent resting stop per open lot."""
        exit_specs: list[tuple[OrderIntent, tuple[tuple[str, int], ...]]] = []
        cancellations: list[OrderIntent] = []
        long_stop, short_stop = Decimal(str(book.cohort_config.risk_gate.global_stop_loss_pct)), Decimal("0.15")
        data_dict = data if isinstance(data, dict) else dict(data)
        strats_by_name = {s.name: s for s in self.strategies}

        for pos in book.ledger.open_exit_positions():
            ticker = str(pos["ticker"])
            bar = raw_bars.get(ticker)
            if bar is None or bar.session != session or bar.adjusted:
                raise ValueError(f"missing exact exit reference bar for {ticker}/{session}")
            pending = book.ledger.pending_exit_intents(ticker, str(pos["lot_id"]))
            should_exit, exit_reason = False, ""
            for sname in pos["strategies"]:
                strat = strats_by_name.get(sname)
                if strat is None:
                    continue
                should_exit, raw_r = strat.check_exit(
                    ticker=ticker, entry_price=float(pos["entry_price"]), current_price=float(bar.close),
                    holding_days=(session - pos["opened_session"]).days,
                    params=strat.get_default_params(horizon=horizon), data=data_dict, direction=pos["direction"],
                )
                if should_exit:
                    exit_reason = str(raw_r or "").strip().lower()
                    break
            if should_exit:
                cancellations.extend(i for i in pending if i.price_rule == "resting_stop")
                pending = [i for i in pending if i.price_rule != "resting_stop"]
                rule, stop_px = "next_session_open", None
            elif pending:
                continue
            else:
                rule = "resting_stop"
                stop_px = pos["entry_price"] * (Decimal("1") + short_stop if pos["direction"] == "short" else Decimal("1") - long_stop)
            if pending:
                continue
            side = "cover" if pos["direction"] == "short" else "sell"
            sids = tuple(sorted(pos["signal_ids"]))
            iid = stable_id("intent", book.ledger.cohort_id, sids, side, pos["quantity"], cutoff, eligible_session, rule, stop_px, pos["lot_id"])
            intent = OrderIntent(iid, sids, book.ledger.cohort_id, side, int(pos["quantity"]), cutoff, eligible_session, rule, "pending", stop_px, None)
            if should_exit and exit_reason and exit_reasons is not None:
                exit_reasons[iid] = exit_reason
            exit_specs.append((intent, ((str(pos["lot_id"]), int(pos["quantity"])),)))
        return exit_specs, cancellations

    def _commit_protective_exits_fallback(
        self, session: date, governed_bars: Mapping[str, Any], shared_data: Mapping[str, Any]
    ) -> None:
        """Commit deterministic Tier-1 exits & resting stops WITHOUT writing staging_runs."""
        self._assert_shared_connection()
        cutoff, elig = session_close(session), next_session(session)
        with self.generation_db.transaction(immediate=True):
            for book in self.cohorts:
                if not book.ledger.open_exit_positions():
                    continue
                reasons: dict[str, str] = {}
                specs, cancels = self._build_exit_specs(
                    book, session, cutoff, elig, governed_bars, shared_data, book.config.horizon, exit_reasons=reasons
                )
                for c in cancels:
                    book.ledger.cancel_intent(c.intent_id, cutoff, "strategy exit superseded resting stop")
                for intent, lot_qtys in specs:
                    r = reasons.get(intent.intent_id)
                    book.ledger.stage_exit_intent(intent, lot_qtys, meta={"exit_reason": r} if r else None)

    # ------------------------------------------------------------------
    # Atomic TX 2: Commit All 12 Staging Tables + staging_runs
    # ------------------------------------------------------------------

    def _commit_staging_tx2(
        self, *, session: date, epoch_id: str, governed_bars: Mapping[str, Any],
        candidate_bars: Mapping[str, Any], bar_quarantines: list[str], shared_data: Mapping[str, Any],
        horizon_signals: Mapping[str, Any], horizon_non_actionable: Mapping[str, Sequence[dict[str, Any]]],
        vol_evidence: Mapping[str, float], enrichment: Mapping[str, Any],
        committee_by_book: Mapping[str, tuple[list[TradeRecommendation], dict[str, Any]]],
        model_coverage: Mapping[str, Any], prior_any: Mapping[str, set[tuple[str, str]]],
        prior_timely: Mapping[str, set[tuple[str, str]]], pending_issues: Sequence[CandidateInputIssue],
        pending_cohorts: Mapping[str, set[str]], pending_skips: Mapping[str, set[tuple[str, str]]],
        processed_at: datetime | None = None,
    ) -> dict[str, Any]:
        self._assert_shared_connection()
        cutoff, elig = session_close(session), next_session(session)
        borrow_now = self._fresh_borrow_now(processed_at)
        ref_bars = {**governed_bars, **candidate_bars}
        issue_refs = [_issue_reference(i, pending_cohorts.get(i.issue_id, ())) for i in pending_issues]
        blocking = has_blocking_candidate_issues(issue_refs)
        staging_valid = not blocking

        # Pre-resolve session IBKR borrow snapshot strictly BEFORE BEGIN IMMEDIATE,
        # gated strictly on non-frozen short-eligible cohorts with short recommendations.
        need_tx2_borrow = any(
            _book_policy_config(book).short_eligible
            and book.ledger.committee_decision(session, epoch_id, book.policy_id) is None
            and any(r.direction == "short" for r in committee_by_book[book.config.name][0])
            for book in self.cohorts
        )
        borrow_snapshot = (
            self._resolve_borrow_snapshot(session, borrow_now)
            if need_tx2_borrow
            else None
        )

        canonical_regime, canonical_horizon = None, ""
        if horizon_signals:
            sel_h = "3m" if "3m" in horizon_signals else sorted(horizon_signals)[0]
            owners = {b.config.horizon for b in self.cohorts}
            canonical_horizon = "3m" if "3m" in owners else (sorted(owners)[0] if owners else sel_h)
            canonical_regime = horizon_signals[sel_h][1]

        profiles = enrichment.get("profiles", {}) if isinstance(enrichment, Mapping) else {}
        staged_outputs: dict[str, dict[str, Any]] = {}

        with self.generation_db.transaction(immediate=True):
            # 1–3. Shared: strategy_health, candidate_input_issues, skipped_events (isolated only)
            for _, (_, _, hrecs) in sorted(horizon_signals.items()):
                for rec in hrecs:
                    self.generation_db.save_strategy_health(rec)
            for issue in pending_issues:
                self.generation_db.save_candidate_input_issue(issue)
            for pid, events in sorted(pending_skips.items()):
                self.generation_db.save_skipped_events(epoch_id=epoch_id, policy_id=pid, session=session, events=events)

            # 4. Shared: regime_snapshots
            if canonical_regime is not None:
                snap_valid, snap_q = staging_valid, set(bar_quarantines)
                for p in pending_issues:
                    if p.dependency_kind == "reference_bar":
                        snap_q.add(p.ticker)
                    if is_blocking_candidate_issue(p):
                        snap_valid = False
                self.generation_db.save_regime_snapshot(
                    canonical_regime, session=session, epoch_id=epoch_id, horizon=canonical_horizon,
                    execution_valid=True, staging_valid=snap_valid, candidate_bar_quarantines=tuple(sorted(snap_q)),
                )

            # 5. Shared: candidate raw marks
            if candidate_bars:
                self.cohorts[0].ledger.record_candidate_marks(candidate_bars)

            # 6. Policy-shared (once per policy_id): signals & signal_candidate_contexts
            books_by_pid: dict[str, list[CohortBook]] = {}
            for b in self.cohorts:
                books_by_pid.setdefault(b.policy_id, []).append(b)
            policy_state = {}
            for pid, pbooks in sorted(books_by_pid.items()):
                rep = pbooks[0]
                hsigs, hreg, _ = horizon_signals[rep.config.horizon]
                policy_state[pid] = self._persist_policy_signals_in_tx(
                    rep.ledger, session, epoch_id, pid, cutoff, hsigs,
                    horizon_non_actionable.get(rep.config.horizon, ()), hreg, ref_bars,
                    prior_any.get(pid, set()), prior_timely.get(pid, set()),
                )

            # 7. Per-cohort: committee_decisions, exits/stops, entries, staging_runs
            for book in self.cohorts:
                name = book.config.name
                hsigs, hreg, _ = horizon_signals[book.config.horizon]
                recs, raw_timely, late_ids = policy_state[book.policy_id]
                hrecs, hstatus = committee_by_book[name]
                staged_outputs[name] = self._stage_cohort_in_tx(
                    book, session, epoch_id, cutoff, elig, hsigs, horizon_non_actionable.get(book.config.horizon, ()),
                    hreg, shared_data, ref_bars, vol_evidence, profiles, enrichment,
                    hrecs, hstatus, model_coverage, recs, raw_timely, late_ids, borrow_snapshot,
                )

        results: dict[str, Any] = {}
        for book in self.cohorts:
            name = book.config.name
            fills = book.ledger.read_fills(session, session)
            staged = staged_outputs[name]
            staged.update(
                trades_opened=[f.fill_id for f in fills if f.side in {"buy", "short"}],
                trades_closed=[f.fill_id for f in fills if f.side in {"sell", "cover"}],
                error=False, degraded=blocking, execution_valid=True, staging_valid=staging_valid,
                candidate_bar_quarantines=list(bar_quarantines), governed_failure_map={},
            )
            results[name] = staged
        return self._finalize_projection(session, epoch_id, results, issue_refs=issue_refs)

    def _persist_policy_signals_in_tx(
        self, ledger: PortfolioLedger, session: date, epoch_id: str, policy_id: str, cutoff: datetime,
        shared_signals: Sequence[dict[str, Any]], non_actionable_signals: Sequence[dict[str, Any]],
        shared_regime: Mapping[str, Any], reference_bars: Mapping[str, Any],
        prior_any: set[tuple[str, str]], prior_timely: set[tuple[str, str]],
    ) -> tuple[list[SignalRecord], list[tuple[dict[str, Any], SignalRecord]], list[str]]:
        records: list[SignalRecord] = []
        timely: list[tuple[dict[str, Any], SignalRecord]] = []
        late_ids: list[str] = []
        seen_ids: set[str] = set()

        for is_act, sig in (*((True, s) for s in shared_signals), *((False, s) for s in non_actionable_signals)):
            tk, st, dr = str(sig.get("ticker", "")).strip().upper(), str(sig.get("strategy", "")).strip(), str(sig.get("direction", "")).strip()
            bar = reference_bars.get(tk)
            ok_bar = bar is not None and bar.ticker == tk and bar.session == session and not bar.adjusted and bar.fetched_at >= cutoff
            if is_act and not ok_bar:
                raise ValueError(f"missing exact raw reference bar for {tk}/{session}")
            meta = sig.get("metadata") if isinstance(sig.get("metadata"), dict) else {}
            ek = _sc.resolve_signal_event_key(st, tk, meta, session)
            if (ek, st) in prior_timely:
                continue
            sid = metric_signal_id(
                epoch_id, st, policy_id, dr, stable_id("eligible_event", ek, session) if (ek, st) in prior_any else ek
            )
            if sid in seen_ids:
                continue
            seen_ids.add(sid)

            if (existing := ledger.signal_observation(sid)) is not None:
                rec, ctx, jrn = existing
                if rec.reference_session != session:
                    continue
                records.append(rec)
                if str(jrn.get("status", "timely")) == "cutoff-late":
                    late_ids.append(sid)
                elif is_act:
                    stored = ctx.get("signal")
                    if not isinstance(stored, dict):
                        raise ValueError(f"signal {sid} lacks canonical committee context")
                    timely.append(({**stored, "_signal_id": sid, "event_key": rec.event_key}, rec))
                continue

            ev = _canonical_signal_evidence({"metadata": meta, "score": sig.get("score", 0), "ticker": tk, "strategy": st, "direction": dr})
            obs_at, ev_at = _sc.signal_observation_times(st, meta)
            if obs_at is None:
                raise ValueError(f"{st} candidate lacks observation time")
            dec_at = max([cutoff, obs_at] + ([ev_at] if ev_at is not None else []))
            rec = SignalRecord(sid, epoch_id, policy_id, ek, st, tk, dr, ev_at, obs_at, session, bar.close if ok_bar else None, dec_at, stable_id("evidence", ev))
            records.append(rec)
            is_late = obs_at > cutoff or (ev_at is not None and ev_at > cutoff)
            if is_late:
                late_ids.append(sid)
            elif is_act:
                timely.append(({**sig, "ticker": tk, "_signal_id": sid, "event_key": ek}, rec))

            llm = meta.get("llm_analysis")
            jrn_dict = asdict(JournalEntry(
                timestamp=session.isoformat(), strategy=st, ticker=tk, direction=dr,
                score=float(sig.get("score", 0) or 0), signal_id=sid,
                llm_conviction=float(llm.get("conviction", llm.get("score", 0)) or 0) if isinstance(llm, dict) else 0.0,
                regime=(shared_regime or {}).get("overall_regime", ""), traded=False, entry_price=None, metadata={},
                status="cutoff-late" if is_late else "timely",
            ))
            ctx_blob = {"signal": json.loads(json.dumps({**sig, "ticker": tk, "strategy": st, "direction": dr}, sort_keys=True, default=str))}
            ledger.record_signal_with_journal(rec, jrn_dict, dec_at, ctx_blob)
        return records, timely, late_ids

    def _stage_cohort_in_tx(
        self, book: CohortBook, session: date, epoch_id: str, cutoff: datetime, elig: date,
        shared_signals: Sequence[dict[str, Any]], non_actionable_signals: Sequence[dict[str, Any]],
        shared_regime: Mapping[str, Any], shared_data: Mapping[str, Any], reference_bars: Mapping[str, Any],
        vol_evidence: Mapping[str, float], profiles: Mapping[str, Any], enrichment: Mapping[str, Any],
        horizon_recs: Sequence[TradeRecommendation], horizon_status: Mapping[str, Any],
        model_coverage: Mapping[str, Any], records: list[SignalRecord],
        raw_timely: list[tuple[dict[str, Any], SignalRecord]], late_ids: list[str],
        borrow_snapshot: BorrowSnapshot | None = None,
    ) -> dict[str, Any]:
        snap = book.marked_account
        if not isinstance(snap, AccountSnapshot):
            raise TypeError("marked_account must be AccountSnapshot")
        if not snap.valid or snap.session != session or snap.cohort_id != book.ledger.cohort_id:
            raise ValueError("marked_account is not the valid current cohort snapshot")
        acct = book.ledger.account_state(max_mark_session=session)
        if (acct.cash, acct.net_equity, acct.buying_power, acct.high_water_mark) != (snap.cash, snap.net_equity, snap.buying_power, snap.high_water_mark):
            raise ValueError("marked_account does not match authoritative ledger")

        policy_id = book.policy_id
        p_cfg = _book_policy_config(book)
        min_pos_val = Decimal(str(book.cohort_config.risk_gate.min_position_value))
        short_dep = max(book.executor.cost_model.margin_requirement - Decimal("1"), Decimal("0"))
        pending_proj = book.ledger.policy_pending_entry_projection()
        existing_pending_bp = sum(
            (
                abs(Decimal(str(r["marked_value"]))) * short_dep
                if str(r.get("direction")) == "short"
                else abs(Decimal(str(r["marked_value"])))
                for r in pending_proj
            ),
            Decimal("0"),
        )
        sectors = {
            str(s.get("ticker", "")).strip().upper(): str(profiles.get(str(s.get("ticker", "")).strip().upper(), {}).get("sector", "Unknown"))
            for s in shared_signals if s.get("ticker")
        }
        consumed_keys = book.ledger.consumed_event_keys()
        short_ok = bool(p_cfg.short_eligible)
        strip_llm = _sc.should_strip_llm_signal(use_llm=book.config.use_llm, committee_mode=book.config.committee_mode)
        timely: list[tuple[dict[str, Any], SignalRecord]] = []
        for sig, rec in raw_timely:
            if views := _sc.eligible_for_book(
                [sig], allowed_strategies=book.config.allowed_strategies, short_allowed=short_ok,
                profile=book.size_profile, consumed_event_keys=consumed_keys, strip_llm_signal=strip_llm,
            ):
                timely.append((views[0], rec))

        cand_short_tks = {
            str(r.ticker).strip().upper()
            for r in horizon_recs
            if r.direction == "short" and str(r.ticker).strip()
        }
        if short_ok:
            if cand_short_tks:
                borrow_available = borrow_availability_from_snapshot(
                    borrow_snapshot,
                    cand_short_tks,
                    max_fee_rate=book.executor.borrow_reject_above,
                )
            else:
                borrow_available = {}
            require_borrow = True
        else:
            borrow_available = {}
            require_borrow = False

        risk_ctx = build_portfolio_risk_context(
            portfolio_value=float(snap.net_equity), cash=float(snap.cash),
            current_positions=book.ledger.policy_open_lot_projection(session),
            pending_positions=pending_proj,
            price_cache=None, annualized_volatility_evidence=vol_evidence,
            earnings_dates={}, short_interest={}, borrow_available=borrow_available,
            margin_used=float(snap.margin_used), consumed_event_keys=consumed_keys,
            config=p_cfg, sectors=sectors, require_borrow=require_borrow,
            net_equity=acct.net_equity,
            buying_power=acct.buying_power,
            cash_decimal=acct.cash,
            margin_used_decimal=acct.margin_used,
            min_position_value=min_pos_val,
            pending_bp_used=existing_pending_bp,
        )
        cand_tks = {str(s.get("ticker", "")).strip().upper() for s in shared_signals if str(s.get("ticker", "")).strip()}
        if missing_vol := sorted(cand_tks - set(risk_ctx.annualized_volatility)):
            raise ValueError("missing annualized volatility evidence for governed ticker(s): " + ", ".join(missing_vol))

        comm_sigs = [s for s, _ in timely]
        ref_prices: dict[str, Decimal] = {}
        for _, rr in timely:
            if rr.reference_close is not None and rr.ticker not in ref_prices:
                ref_prices[rr.ticker] = rr.reference_close
        incomplete = model_sample_incomplete([*shared_signals, *non_actionable_signals]) or model_coverage.get("complete") is False
        phase_cov: dict[str, Any] = {"complete": not incomplete, **({"reason": "model_deadline_exhausted"} if incomplete else {})}

        frozen = book.ledger.committee_decision(session, epoch_id, policy_id)
        if frozen is None:
            comm = PortfolioCommittee(book.cohort_config, enabled=bool(book.config.use_llm and book.config.committee_mode == "committee"))
            raw_recs = [deepcopy(r) for r in horizon_recs if r.direction != "short" or short_ok]
            elig_recs = comm._finalize_recommendations(raw_recs, comm_sigs) if comm_sigs and raw_recs else []
            policy = PortfolioPolicy()
            recs, p_decs = policy.evaluate(
                elig_recs,
                risk_ctx,
                reference_prices=ref_prices,
                cost_fn=book.executor.cost_model.estimate_entry_cost,
            )
            policy_skips = list(policy.last_sizing_skips)
            staged_cap_notionals = {
                tk: str(sd.max_allowed_notional)
                for tk, sd in policy.last_sizing_decisions.items()
            }
            approved_qtys = {
                tk: int(sd.approved_qty)
                for tk, sd in policy.last_sizing_decisions.items()
            }
            dstat = dict(horizon_status)
            dstat.setdefault("model_coverage", phase_cov)
            dstat.setdefault("shared_horizon_synthesis", True)
            dstat.update(input_count=len(comm_sigs), eligible_count=len(comm_sigs), selected_count=len(recs))
            if dstat.get("status") not in {"failed", "research_hold"}:
                dstat["status"] = "no_candidates" if not comm_sigs else ("selected" if recs else "abstained")
            if failures := _enrichment_failures(enrichment):
                dstat["enrichment_failures"] = failures
            dstat["selected_signal_ids"] = sorted({
                rr.signal_id for vs, rr in timely for rec in recs
                if rr.ticker == rec.ticker and str(vs.get("direction", "")) == rec.direction and rr.strategy in rec.contributing_strategies
            })
            frozen = {
                "status": dstat,
                "recommendations": [asdict(r) for r in recs],
                "policy_decisions": [asdict(d) for d in p_decs],
                "staging_sizing_skips": policy_skips,
                "staged_cap_notionals": staged_cap_notionals,
                "approved_qtys": approved_qtys,
            }
            book.ledger.record_committee_decision(session, epoch_id, policy_id, frozen)
        else:
            recs = [TradeRecommendation(**{k: v for k, v in row.items() if k not in {"vehicle", "option_spec"}}) for row in frozen["recommendations"]]
            dstat = frozen["status"]
            policy_skips = list(frozen.get("staging_sizing_skips", ()))
            staged_cap_notionals = dict(frozen.get("staged_cap_notionals", {}))
            approved_qtys = {str(k): int(v) for k, v in (frozen.get("approved_qtys") or {}).items()}

        bridge = ExecutionBridge(book.cohort_config, ledger=book.ledger)
        rec_specs: list[tuple[TradeRecommendation, tuple[SignalRecord, ...]]] = []
        for rec in recs:
            cset = set(rec.contributing_strategies)
            contribs = tuple(sorted(
                (rr for vs, rr in timely if rr.ticker == rec.ticker and str(vs.get("direction", "")) == rec.direction and rr.strategy in cset),
                key=lambda r: r.signal_id,
            ))
            if contribs:
                rec.contributing_signal_ids = tuple(r.signal_id for r in contribs)
                rec_specs.append((rec, contribs))

        exit_reasons: dict[str, str] = {}
        exit_specs, cancels = self._build_exit_specs(
            book, session, cutoff, elig, reference_bars, shared_data, book.config.horizon, exit_reasons=exit_reasons
        )
        staged_ids: list[str] = []
        skips: list[dict[str, Any]] = list(policy_skips)

        def _persist() -> None:
            for c in cancels:
                book.ledger.cancel_intent(c.intent_id, cutoff, "strategy exit superseded resting stop")
            for intent, lot_qtys in exit_specs:
                er = exit_reasons.get(intent.intent_id)
                book.ledger.stage_exit_intent(intent, lot_qtys, meta={"exit_reason": er} if er else None)
                staged_ids.append(intent.intent_id)
            held = {str(p["ticker"]) for p in book.ledger.open_positions()}
            for rec, contribs in rec_specs:
                if rec.ticker in held or book.ledger.pending_exit_intents(rec.ticker):
                    continue
                cvol = risk_ctx.annualized_volatility.get(rec.ticker.strip().upper())
                stage_cap = staged_cap_notionals.get(rec.ticker)
                meta = {
                    "sector": str(risk_ctx.sectors.get(rec.ticker, "Unknown")),
                    "event_key": rec.event_key, "source_event_keys": list(rec.source_event_keys),
                    "strategy_tags": list(rec.strategy_tags), "risk_tags": list(rec.risk_tags),
                    **({"candidate_annualized_volatility": float(cvol)} if cvol is not None else {}),
                    **({"staged_cap_notional": stage_cap} if stage_cap is not None else {}),
                }
                try:
                    intent = bridge.stage_intent(
                        rec,
                        contribs,
                        book.ledger.account_state(max_mark_session=session),
                        cutoff,
                        elig,
                        meta=meta,
                        approved_qty=approved_qtys.get(rec.ticker),
                    )
                    staged_ids.append(intent.intent_id)
                except (SubFloorIntentError, ZeroShareIntentError) as err:
                    kind = "sub_floor_notional" if isinstance(err, SubFloorIntentError) else "zero_share_truncation"
                    skips.append({
                        "ticker": rec.ticker, "direction": rec.direction, "reason": f"{kind}: {err}",
                        "reference_close": float(contribs[0].reference_close) if contribs[0].reference_close is not None else 0.0,
                        "min_position_value": float(min_pos_val),
                    })

        executed, _ = book.ledger.complete_staging(session, epoch_id, policy_id, cutoff, _persist)
        if not executed:
            staged_ids, skips = [], []
        return {
            "signals": [r.__dict__ for r in records], "recommendations": [r.__dict__ for r, _ in rec_specs],
            "intents_staged": staged_ids, "staging_sizing_skips": skips, "cutoff_late": late_ids,
            "regime": dict(shared_regime), "account": snap.__dict__,
            "replayed": not executed, "committee_decision_status": dstat,
        }

    # ------------------------------------------------------------------
    # SQLite-Derived Post-Commit Result Projection
    # ------------------------------------------------------------------

    def _finalize_projection(
        self, session: date, epoch_id: str | None, finalized: dict[str, Any],
        *, issue_refs: Sequence[dict[str, object]] | None = None,
    ) -> dict[str, Any]:
        all_names = sorted(b.config.name for b in self.cohorts)
        by_id: dict[str, dict[str, Any]] = {str(r["issue_id"]): dict(r) for r in (issue_refs or ())}
        if epoch_id is not None:
            try:
                persisted = self.generation_db.read_session_candidate_input_issues(epoch_id, session)
            except ValueError:
                persisted = ()
            for issue in persisted:
                by_id.setdefault(issue.issue_id, _issue_reference(issue, all_names))

        ordered = sorted(by_id.values(), key=lambda r: (str(r["session"]), str(r["dependency_kind"]), str(r["ticker"]), str(r["issue_id"])))
        for name, res in finalized.items():
            if not isinstance(res, dict):
                continue
            res.setdefault("degraded", False)
            res.setdefault("execution_valid", not bool(res.get("error")))
            res.setdefault("staging_valid", not bool(res.get("error")) and not bool(res["degraded"]))
            res.setdefault("candidate_bar_quarantines", [])
            refs = [r for r in ordered if name in r.get("affected_cohorts", ())]
            if refs:
                res["candidate_input_issues"] = refs
                if has_blocking_candidate_issues(refs):
                    res["degraded"], res["staging_valid"] = True, False
                res["candidate_bar_quarantines"] = sorted({*res["candidate_bar_quarantines"], *(str(r["ticker"]) for r in refs if r["dependency_kind"] == "reference_bar")})

        hrecs = self.generation_db.read_strategy_health(epoch_id, session=session, limit=1000) if epoch_id is not None else ()
        by_policy: dict[str, list[str]] = {}
        for b in self.cohorts:
            if b.config.name in finalized:
                by_policy.setdefault(b.policy_id, []).append(b.config.name)
        _sc.apply_durable_source_coverage(
            hrecs, epoch_id=epoch_id, session=session, active_strategies=self._active_strategy_names,
            disabled_strategies=self._disabled_strategies, cohorts_by_policy=by_policy, results=finalized,
        )
        for b in self.cohorts:
            res = finalized.get(b.config.name)
            if isinstance(res, dict) and epoch_id is not None:
                if (dec := b.ledger.committee_decision(session, epoch_id, b.policy_id)) is not None:
                    st = dec["status"]
                    res["committee_decision_status"] = st
                    if (
                        (isinstance(st, Mapping) and (st.get("status") == "degraded" or bool(st.get("degraded"))))
                        or st == "degraded"
                    ):
                        res["degraded"] = True
        return finalized


__all__ = [
    "OPTIONAL_ENRICHMENT_SOURCES", "CohortBook", "CohortConfig", "DailyRunner",
    "_build_regime_model", "_canonical_signal_evidence", "_classify_regime",
    "_classify_volatility_reason", "_commodity_signal_eligible", "_deterministic_source_coverage",
    "_enrichment_failures", "_has_yfinance_price_outage", "_issue_reference", "_metadata_timestamp",
    "count_degraded_cohorts", "count_failed_cohorts", "failure_result", "filter_horizon_signals",
    "hold_incomplete_model_sample", "model_sample_incomplete", "qualifying_short_history",
]
