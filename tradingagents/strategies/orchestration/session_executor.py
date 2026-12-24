"""Restartable execution-first XNYS session lifecycle."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution import (
    AccountSnapshot,
    BenchmarkObservation,
    CorporateAction,
    MarketBar,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    BarValidationError,
    CorporateActionValidationError,
    GovernedMarketDataError,
    PriceSource,
    SIPPriceError,
    SIP_PRICING_VERSION,
    _accepts_session_kwarg,
    _is_late_payment_observation,
    paired_adjusted_closes,
    resolve_governed_bars,
    validate_adjusted_closes,
    validate_benchmark_pairs,
    validate_required_bars,
)
from tradingagents.strategies.trading_calendar import (
    is_session,
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.metrics.epochs import EpochContext, EpochManager
from tradingagents.strategies.metrics.models import MetricEpoch
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)
from tradingagents.strategies.state.ledger.corporate_actions import (
    validate_corporate_actions_structural,
)
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicyConfig,
    PortfolioRiskContext,
    build_portfolio_risk_context,
)

logger = logging.getLogger(__name__)


PHASES = (
    "validate_market_data",
    "accrue_borrow",
    "accrue_financing",
    "apply_corporate_actions",
    "execute_exits",
    "execute_entries",
    "execute_intraday_stops",
    "mark_positions",
    "record_benchmarks",
    "snapshot_account",
)

_SIDE_PRIORITY = {"sell": 0, "cover": 0, "buy": 1, "short": 1}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class SessionInputBundle:
    """One shared immutable fetch bundle for a session."""

    session: date
    tickers: tuple[str, ...]
    bars: dict[tuple[str, date], MarketBar]
    actions: tuple[CorporateAction, ...]
    benchmarks: dict[tuple[str, date], AdjustedClose]
    governed_failure_map: Mapping[str, str] = field(default_factory=dict)
    continuity_actions: tuple[CorporateAction, ...] = ()
    action_coverage: Mapping[date, tuple[str, ...]] = field(default_factory=dict)
    payment_actions: tuple[CorporateAction, ...] = ()
    continuity_bars: Mapping[tuple[str, date], MarketBar] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_coverage", MappingProxyType({day: tuple(sorted(set(tickers))) for day, tickers in self.action_coverage.items()}))
        object.__setattr__(
            self,
            "governed_failure_map",
            MappingProxyType(dict(sorted(self.governed_failure_map.items()))),
        )
        object.__setattr__(
            self,
            "continuity_bars",
            MappingProxyType(dict(self.continuity_bars)),
        )

    def for_tickers(self, tickers: tuple[str, ...]) -> SessionInputBundle:
        """Return a cohort-scoped view of one validated shared response."""
        selected = tuple(sorted(set(tickers)))
        if not set(selected).issubset(self.tickers):
            raise ValueError("cohort ticker scope is outside the shared input bundle")
        return SessionInputBundle(
            session=self.session,
            tickers=selected,
            bars={key: value for key, value in self.bars.items() if key[0] in selected},
            actions=tuple(
                action for action in self.actions if action.ticker in selected
            ),
            benchmarks=self.benchmarks,
            payment_actions=self.payment_actions,
            continuity_actions=tuple(a for a in self.continuity_actions if a.ticker in selected),
            action_coverage={day: tuple(t for t in tickers if t in selected) for day, tickers in self.action_coverage.items()},
            governed_failure_map={
                ticker: reason
                for ticker, reason in self.governed_failure_map.items()
                if ticker in selected
            },
            continuity_bars={
                key: value
                for key, value in self.continuity_bars.items()
                if key[0] in selected
            },
        )


@dataclass(frozen=True)
class SessionExecutionResult:
    """Typed valid/invalid outcome; invalid sessions never fabricate a snapshot."""

    session: date
    valid: bool
    snapshot: AccountSnapshot | None
    invalid_reason: str
    completed_phases: tuple[str, ...]
    error: Exception | None = None


class CorporateActionBatchError(ValueError):
    """The complete provider action response failed validation."""

    def __init__(
        self, actions: tuple[CorporateAction, ...], errors: tuple[str, ...]
    ) -> None:
        self.actions = actions
        self.errors = errors
        super().__init__("; ".join(errors))


class SessionInputAcquisitionError(RuntimeError):
    """Keep accepted raw acquisition when a later action request fails."""

    def __init__(self, bundle: SessionInputBundle, action_failures: dict[str, str], error: Exception):
        self.bundle = bundle
        self.action_failures = action_failures
        super().__init__(str(error))


MARKET_DATA_GAP_ERRORS: tuple[type[Exception], ...] = (
    GovernedMarketDataError,
    SessionInputAcquisitionError,
    CorporateActionBatchError,
    BarValidationError,
    CorporateActionValidationError,
    SIPPriceError,
)


class SessionExecutor:
    """Run exact daily economics before any new signal is staged."""

    def __init__(
        self,
        ledger: PortfolioLedger,
        config: Any,
        *,
        size_profile: object | None = None,
        generation_db: GenerationDB | None = None,
        after_phase_mutation: Callable[[str], None] | None = None,
        after_phase_commit: Callable[[str], None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.config = config
        self.size_profile = size_profile
        if isinstance(config, Mapping):
            mode = config.get("execution", {}).get("mode", "paper")
            ar_cfg = config.get("autoresearch", config)
            policy_settings = ar_cfg.get("portfolio_policy") if isinstance(ar_cfg, Mapping) else None
            ledger_cfg = ar_cfg.get("paper_ledger", {}) if isinstance(ar_cfg, Mapping) else {}
            short_cfg = ar_cfg.get("short_selling", {}) if isinstance(ar_cfg, Mapping) else {}
            risk_gate_cfg = ar_cfg.get("risk_gate", {}) if isinstance(ar_cfg, Mapping) else {}
            raw_long_only = (
                risk_gate_cfg.get("long_only")
                if isinstance(risk_gate_cfg, Mapping)
                else None
            )
            force_long_only = raw_long_only is True
            state_dir_raw = ar_cfg.get("state_dir") if isinstance(ar_cfg, Mapping) else None
        else:
            mode = getattr(config, "execution_mode", "paper")
            policy_settings = config.portfolio_policy
            ledger_cfg = config.paper_ledger.to_dict()
            short_cfg = config.short_selling.to_dict()
            risk_gate_obj = getattr(config, "risk_gate", None)
            raw_long_only = getattr(risk_gate_obj, "long_only", None)
            force_long_only = raw_long_only is True
            state_dir_raw = None

        if mode != "paper":
            raise ValueError("EventEdge cohort execution must remain paper-only")
        self.ledger_config = ledger_cfg
        self.pricing_version = self.ledger_config.get("pricing_version")
        if self.pricing_version not in {None, SIP_PRICING_VERSION}:
            raise ValueError("unsupported pricing_version")
        self.benchmark_symbols = tuple(
            self.ledger_config.get("benchmark_symbols", ("SPY", "BIL"))
        )
        if not self.benchmark_symbols or len(set(self.benchmark_symbols)) != len(
            self.benchmark_symbols
        ):
            raise ValueError("benchmark_symbols must be unique and non-empty")
        self.cost_model = PaperCostModel(self.ledger_config)
        self.policy_enabled = size_profile is not None and policy_settings is not None
        self.portfolio_policy_config = (
            PortfolioPolicyConfig.from_size_profile(
                size_profile,
                policy_settings,
                margin_requirement=float(self.cost_model.margin_requirement),
                force_long_only=force_long_only,
            )
            if self.policy_enabled
            else None
        )
        self.borrow_reject_above = PaperCostModel._configured_decimal(
            short_cfg,
            "borrow_cost_reject_above",
            "0.05",
        )
        state_dir = Path(state_dir_raw) if state_dir_raw else self.ledger.path.parent
        self.generation_db = generation_db or (
            self.ledger.db
            if getattr(self.ledger, "db", None) is not None
            else GenerationDB(state_dir / GENERATION_DB_FILENAME)
        )
        self._after_phase_mutation = after_phase_mutation or (lambda phase: None)
        self._after_phase_commit = after_phase_commit or (lambda phase: None)
        self._validated_bundle_cache: tuple[
            tuple[object, ...],
            tuple[
                dict[str, MarketBar],
                tuple[CorporateAction, ...],
                dict[str, AdjustedClose],
            ],
        ] | None = None

    def _bar_max_age(self) -> timedelta:
        return timedelta(hours=float(self.ledger_config.get("bar_max_age_hours", 24)))

    def _resolve_staged_volatility_evidence(
        self, session: date, epoch_id: str
    ) -> dict[str, float]:
        """Read staged annualized volatility directly from due ``order_intents.meta_json``."""
        _ = epoch_id
        if self.portfolio_policy_config is None:
            return {}
        combined: dict[str, float] = {}
        for intent in self.ledger.pending_intents(session):
            if intent.side not in {"buy", "short"}:
                continue
            meta = self.ledger.intent_meta(intent.intent_id)
            scalar = meta.get("candidate_annualized_volatility")
            if scalar is not None and not isinstance(scalar, bool):
                signals = self.ledger.signals_for_intent(intent.intent_id)
                tickers = {
                    str(s.ticker).strip().upper()
                    for s in signals
                    if str(s.ticker).strip()
                }
                if len(tickers) == 1:
                    combined[next(iter(tickers))] = float(scalar)
                    continue
            raw_vol = meta.get("annualized_volatility")
            if isinstance(raw_vol, Mapping):
                for raw_ticker, val in raw_vol.items():
                    ticker = str(raw_ticker).strip().upper()
                    if ticker:
                        combined[ticker] = float(val)
        return combined

    def ensure_metric_epoch(self, context: EpochContext, session: date) -> MetricEpoch:
        epoch = EpochManager(self.generation_db).ensure_epoch(context, session)
        if epoch.status == "invalid" and epoch.end_session == session:
            return epoch
        if epoch.status != "open" or epoch.end_session is not None:
            raise RuntimeError("metric epoch is not open")
        return epoch

    def invalidate_metric_epoch(
        self,
        session: date,
        reason: str = "critical_market_data_gap",
        *,
        epoch_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> MetricEpoch:
        if reason != "critical_market_data_gap":
            raise ValueError("metric epoch invalidation reason must be stable")
        if epoch_id is not None:
            return self.generation_db.invalidate_epoch(
                epoch_id, session, reason, conn=conn
            )
        return EpochManager(self.generation_db).invalidate_current(
            session, reason, conn=conn
        )

    def required_tickers(self, session: date, epoch_id: str) -> tuple[str, ...]:
        """Portfolio-critical dependencies; diagnostic evidence has its own scope."""
        tickers = {str(p["ticker"]) for p in self.ledger.open_positions()}
        for intent in self.ledger.pending_intents(session):
            prov = {s.ticker for s in self.ledger.signals_for_intent(intent.intent_id)}
            if len(prov) != 1:
                raise ValueError(f"intent {intent.intent_id} has ambiguous ticker provenance")
            tickers.update(prov)
        return tuple(sorted(tickers))

    @classmethod
    def fetch_input_bundle(
        cls,
        session: date,
        tickers: tuple[str, ...],
        price_source: PriceSource,
        benchmark_symbols: tuple[str, ...] = ("SPY", "BIL"),
        *,
        governed: bool = False,
        processed_at: datetime | None = None,
        continuity_requirements: Mapping[date, tuple[str, ...]] | None = None,
        dividend_actions: tuple[CorporateAction, ...] = (),
        max_fetch_age: timedelta | None = None,
        benchmark_anchor_sessions: Mapping[str, date] | None = None,
    ) -> SessionInputBundle:
        """Fetch raw bars, corporate actions, and decoupled diagnostic benchmarks once."""
        if governed and tickers:
            try:
                if max_fetch_age is not None:
                    resolved_bars = resolve_governed_bars(
                        price_source,
                        tickers,
                        session,
                        now=processed_at,
                        max_age=max_fetch_age,
                    )
                else:
                    resolved_bars = resolve_governed_bars(
                        price_source, tickers, session, now=processed_at
                    )
                bars = {(ticker, session): bar for ticker, bar in resolved_bars.items()}
                failure_map = {}
            except GovernedMarketDataError as exc:
                bars = {}
                failure_map = dict(exc.failure_map)
        else:
            bars = (
                price_source.get_daily_bars(
                    list(tickers), session, session, adjusted=False
                )
                if tickers
                else {}
            )
            failure_map = {}
        actions = ()
        continuity_actions = []
        action_coverage = {}
        continuity_bars: dict[tuple[str, date], MarketBar] = {}
        current_actions_accepted = False
        sorted_continuity = sorted((continuity_requirements or {}).items())
        for day, held_tickers in sorted_continuity:
            if day >= session or not set(held_tickers).issubset(tickers):
                raise ValueError("invalid inventory continuity request")
        try:
            actions = (
                tuple(price_source.get_corporate_actions(list(tickers), session))
                if tickers else ()
            )
            current_actions_accepted = True
            for day, held_tickers in sorted_continuity:
                continuity_actions.extend(price_source.get_corporate_actions(list(held_tickers), day))
                action_coverage[day] = tuple(held_tickers)
            # DC-M4: fetch raw split-session bars for any skipped-session continuity splits
            # so fractional reverse splits have an exact post-split CIL reference price.
            continuity_split_days: dict[date, set[str]] = {}
            for act in continuity_actions:
                if act.action_type == "split" and act.session < session:
                    continuity_split_days.setdefault(act.session, set()).add(act.ticker)
            for split_day, split_tickers in sorted(continuity_split_days.items()):
                day_bars = price_source.get_daily_bars(
                    sorted(split_tickers), split_day, split_day, adjusted=False
                )
                for tk in sorted(split_tickers):
                    bar = day_bars.get((tk, split_day))
                    if (
                        bar is not None
                        and not bar.adjusted
                        and bar.ticker == tk
                        and bar.session == split_day
                        and bar.open.is_finite()
                        and bar.open > 0
                    ):
                        continuity_bars[(tk, split_day)] = bar
        except (
            SourceFetchError,
            BarValidationError,
            CorporateActionValidationError,
            SIPPriceError,
            OSError,
            TimeoutError,
            ConnectionError,
        ) as error:
            partial = SessionInputBundle(
                session, tuple(sorted(tickers)), bars, actions, {}, failure_map,
            )
            action_failures = {} if current_actions_accepted else {
                ticker: type(error).__name__ for ticker in tickers
            }
            raise SessionInputAcquisitionError(partial, action_failures, error) from error
        benchmarks: dict[tuple[str, date], AdjustedClose] = {}
        raw_benchmarks: dict[tuple[str, date], AdjustedClose] | None = None
        default_anchor = previous_session(session)
        resolved_anchors = {
            symbol: (
                benchmark_anchor_sessions[symbol]
                if benchmark_anchor_sessions is not None
                and symbol in benchmark_anchor_sessions
                and benchmark_anchor_sessions[symbol] < session
                else default_anchor
            )
            for symbol in benchmark_symbols
        }
        if benchmark_symbols:
            bench_start = min(resolved_anchors.values(), default=default_anchor)
            try:
                raw_benchmarks = price_source.get_total_return_closes(
                    list(benchmark_symbols), bench_start, session
                )
            except LedgerConflictError:
                raise
            except (
                SourceFetchError,
                BarValidationError,
                SIPPriceError,
                OSError,
                TimeoutError,
                ConnectionError,
                ValueError,
            ) as error:
                logger.warning(
                    "Benchmark total-return fetch failed for %s (%s); skipping benchmark observations",
                    session,
                    error,
                )
                raw_benchmarks = None
        if raw_benchmarks is not None:
            for symbol in benchmark_symbols:
                try:
                    paired = paired_adjusted_closes(
                        raw_benchmarks,
                        (symbol,),
                        session,
                        prior_sessions=resolved_anchors,
                    )
                except LedgerConflictError:
                    raise
                except (BarValidationError, ValueError, KeyError) as error:
                    logger.warning(
                        "Skipping unpaired benchmark %s/%s: %s",
                        symbol,
                        session,
                        error,
                    )
                    continue
                benchmarks.update(paired)
        effective_max_age = (
            max_fetch_age if max_fetch_age is not None else timedelta(hours=24)
        )
        if processed_at is None:
            benchmark_validation_at = None
        elif processed_at.tzinfo is not None and processed_at.utcoffset() is not None:
            after_fetch = _utc_now()
            benchmark_validation_at = (
                after_fetch
                if processed_at <= after_fetch
                and after_fetch - processed_at <= effective_max_age
                else processed_at
            )
        else:
            benchmark_validation_at = processed_at
        if benchmark_validation_at is not None:
            for symbol in list(benchmark_symbols):
                if (symbol, session) not in benchmarks:
                    continue
                try:
                    validate_adjusted_closes(
                        {(symbol, session): benchmarks[(symbol, session)]},
                        {symbol},
                        session,
                        benchmark_validation_at,
                        effective_max_age,
                    )
                    if benchmarks[(symbol, session)].fetched_at < session_close(
                        session
                    ):
                        raise BarValidationError(f"pre-close {symbol}/{session}")
                except (BarValidationError, KeyError, TypeError, ValueError) as error:
                    logger.warning(
                        "Skipping invalid benchmark %s/%s: %s",
                        symbol,
                        session,
                        error,
                    )
                    benchmarks.pop((symbol, session), None)
        enrich = getattr(price_source, "enrich_dividend_payment_terms", None)
        if enrich and dividend_actions:
            refreshed = (
                enrich(dividend_actions, session=session)
                if _accepts_session_kwarg(enrich)
                else enrich(dividend_actions)
            )
            payment_actions = tuple(
                a
                for a in refreshed
                if a.payment_date is not None
                and not _is_late_payment_observation(a.payment_observed_at, session)
            )
        else:
            payment_actions = ()
        return SessionInputBundle(
            session,
            tuple(sorted(tickers)),
            bars,
            actions,
            benchmarks,
            failure_map,
            tuple(continuity_actions),
            action_coverage,
            payment_actions,
            continuity_bars,
        )

    @staticmethod
    def _split_reference_prices(
        bars: Mapping[str, MarketBar],
        bundle: SessionInputBundle,
    ) -> dict[str | tuple[str, date], Decimal]:
        prices: dict[str | tuple[str, date], Decimal] = {
            ticker: bar.open for ticker, bar in bars.items()
        }
        for (tk, bar_day), bar in bundle.continuity_bars.items():
            if (
                bar_day < bundle.session
                and bar.ticker == tk
                and not bar.adjusted
                and bar.session == bar_day
                and bar.open.is_finite()
                and bar.open > 0
            ):
                prices[(tk, bar_day)] = bar.open
        return prices

    def validate_execution_input_bundle(
        self,
        session: date,
        epoch_id: str,
        bundle: SessionInputBundle,
        processed_at: datetime,
    ) -> None:
        """Preflight a fresh cohort bundle without mutating its P0 ledger."""
        self._validate_clock(session, epoch_id, processed_at)
        required = self.required_tickers(session, epoch_id)
        bars, actions, _ = self._validate_bundle(
            bundle, required, session, processed_at, epoch_id=epoch_id
        )
        split_ref_prices = self._split_reference_prices(bars, bundle)
        state_errors = self.ledger.corporate_action_batch_errors(
            session,
            actions,
            processed_at,
            allow_prior=True,
            split_reference_prices=split_ref_prices,
        )
        if state_errors:
            raise CorporateActionBatchError(actions, state_errors)

    def validated_execution_reference_bars(
        self,
        session: date,
        epoch_id: str,
        bundle: SessionInputBundle | None = None,
    ) -> dict[str, MarketBar]:
        """Expose only exact-session bars already committed by completed P0."""
        snapshots = self.ledger.read_snapshots(
            session, session, epoch_id=epoch_id, valid_only=True
        )
        if len(snapshots) != 1 or not self.ledger.session_completed(session):
            raise ValueError("execution reference bars require completed valid P0")
        if bundle is not None:
            return {
                ticker: bundle.bars[(ticker, session)]
                for ticker in bundle.tickers
                if (ticker, session) in bundle.bars
            }
        return self.ledger.read_marks(session)

    def execute_open_and_mark(
        self,
        session: date,
        epoch_id: str,
        price_source: PriceSource | SessionInputBundle,
        borrow_rates: dict[str, Decimal | None],
        processed_at: datetime,
        *,
        borrow_available: Mapping[str, bool] | None = None,
    ) -> SessionExecutionResult:
        """Execute all causal P0 steps atomically in one SQLite transaction."""
        self._validate_clock(session, epoch_id, processed_at)
        existing = self.ledger.read_snapshots(session, session)
        if existing and existing[0].epoch_id != epoch_id:
            raise ValueError(
                f"session {session} already belongs to epoch {existing[0].epoch_id}"
            )
        if self.ledger.session_completed(session) and len(existing) == 1 and existing[0].valid:
            return SessionExecutionResult(session, True, existing[0], "", PHASES)
        failed_reason = (
            self.ledger.session_failed(session)
            or self.ledger.session_invalid_reason(session)
        )
        if failed_reason:
            return SessionExecutionResult(session, False, None, failed_reason, ())

        required = self.required_tickers(session, epoch_id)
        for ticker in required:
            quarantine_reason = self.ledger.session_invalid_reason(session, ticker)
            if quarantine_reason:
                reason = f"quarantined {ticker}: {quarantine_reason}"
                if not self.ledger.connection.in_transaction:
                    self.ledger.invalidate_session_and_cancel_due(
                        session, reason, processed_at
                    )
                return SessionExecutionResult(session, False, None, reason, ())

        annualized_volatility_evidence: dict[str, float] = {}
        if self.portfolio_policy_config is not None:
            annualized_volatility_evidence = self._resolve_staged_volatility_evidence(
                session, epoch_id
            )

        in_outer_tx = self.ledger.connection.in_transaction
        validation_at = processed_at
        try:
            if isinstance(price_source, SessionInputBundle):
                bundle = price_source
            else:
                prior_bench = self.ledger.latest_benchmark_observations_before(
                    session, epoch_id, self.benchmark_symbols
                )
                bundle = self.fetch_input_bundle(
                    session,
                    required,
                    price_source,
                    self.benchmark_symbols,
                    processed_at=processed_at,
                    dividend_actions=self.ledger.pending_dividend_actions(),
                    continuity_requirements=self.ledger.inventory_action_requirements(
                        session
                    ),
                    max_fetch_age=self._bar_max_age(),
                    benchmark_anchor_sessions={
                        sym: row.session for sym, row in prior_bench.items()
                    },
                )
                after_fetch = _utc_now()
                if (
                    processed_at <= after_fetch
                    and after_fetch - processed_at <= self._bar_max_age()
                ):
                    validation_at = after_fetch
            bars, actions, benchmarks = self._validate_bundle(
                bundle, required, session, validation_at, epoch_id=epoch_id
            )
            split_ref_prices = self._split_reference_prices(bars, bundle)
            state_errors = self.ledger.corporate_action_batch_errors(
                session,
                actions,
                validation_at,
                allow_prior=True,
                split_reference_prices=split_ref_prices,
            )
            if state_errors:
                raise CorporateActionBatchError(actions, state_errors)
        except CorporateActionBatchError as error:
            if not in_outer_tx:
                reason = self.ledger.reject_corporate_action_batch(
                    session,
                    error.actions,
                    required,
                    error.errors,
                    processed_at,
                )
            else:
                reason = "invalid corporate action batch: " + "; ".join(
                    sorted(set(error.errors))
                )
            return SessionExecutionResult(session, False, None, reason, (), error=error)
        except GovernedMarketDataError as error:
            reason = "market data validation failed: " + "; ".join(
                error.failure_map.values()
            )
            if not in_outer_tx:
                self.ledger.invalidate_session_and_cancel_due(
                    session, reason, processed_at
                )
            return SessionExecutionResult(session, False, None, reason, (), error=error)
        except (
            SessionInputAcquisitionError,
            BarValidationError,
            CorporateActionValidationError,
            SIPPriceError,
        ) as error:
            reason = f"market data validation failed: {error}"
            if not in_outer_tx:
                self.ledger.invalidate_session_and_cancel_due(
                    session, reason, processed_at
                )
            return SessionExecutionResult(session, False, None, reason, (), error=error)

        bridge = ExecutionBridge(self.config, ledger=self.ledger)
        opening_prices = {ticker: bar.open for ticker, bar in bars.items()}
        market_validated_at = validation_at
        completed: list[str] = []

        def _run_step(phase: str, operation: Callable[[], object]) -> object:
            value = operation()
            self._after_phase_mutation(phase)
            completed.append(phase)
            self._after_phase_commit(phase)
            return value

        with self.ledger.transaction():
            self.ledger._active_p0_session = session
            try:
                self.ledger.cancel_overdue_next_open_intents(
                    session, session_open(session)
                )
                self.ledger.bind_session_opening_equity(
                    session,
                    opening_prices,
                    actions,
                    split_reference_prices=split_ref_prices,
                )
                _run_step("validate_market_data", lambda: None)
                _run_step(
                    "accrue_borrow",
                    lambda: self.ledger.accrue_borrow(
                        session,
                        bars,
                        borrow_rates,
                        processed_at,
                        carried_calendar=True,
                        validated_at=market_validated_at,
                        max_fetch_age=self._bar_max_age(),
                    ),
                )
                _run_step(
                    "accrue_financing",
                    lambda: self.ledger.accrue_financing(
                        session,
                        self.cost_model.margin_financing_rate,
                        processed_at,
                        carried_calendar=True,
                    ),
                )
                _run_step(
                    "apply_corporate_actions",
                    lambda: self._apply_inventory_actions(
                        session,
                        actions,
                        market_validated_at,
                        split_reference_prices=split_ref_prices,
                    ),
                )
                _run_step(
                    "execute_exits",
                    lambda: self._execute_intents(
                        session,
                        {"sell", "cover"},
                        bridge,
                        bars,
                        opening_prices,
                        borrow_rates,
                        processed_at,
                        market_validated_at,
                    ),
                )
                _run_step(
                    "execute_entries",
                    lambda: self._execute_entry_intents(
                        session,
                        epoch_id,
                        bridge,
                        bars,
                        opening_prices,
                        borrow_rates,
                        processed_at,
                        market_validated_at,
                        annualized_volatility_evidence,
                        borrow_available=borrow_available,
                    ),
                )
                _run_step(
                    "execute_intraday_stops",
                    lambda: self._execute_intents(
                        session,
                        {"sell", "cover"},
                        bridge,
                        bars,
                        opening_prices,
                        borrow_rates,
                        processed_at,
                        market_validated_at,
                        intraday=True,
                    ),
                )
                _run_step(
                    "mark_positions",
                    lambda: self.ledger.record_marks(
                        session,
                        bars,
                        processed_at,
                        validated_at=market_validated_at,
                        persist_all=True,
                        max_fetch_age=self._bar_max_age(),
                    ),
                )
                _run_step(
                    "record_benchmarks",
                    lambda: self._record_benchmarks(session, epoch_id, benchmarks),
                )

                def snapshot_operation() -> AccountSnapshot:
                    snap = self.ledger.snapshot_account(session, epoch_id, processed_at)
                    if not snap.valid:
                        raise ValueError(snap.invalid_reason or "invalid account snapshot")
                    self.ledger.record_session_complete(session, processed_at)
                    return snap

                snapshot = _run_step("snapshot_account", snapshot_operation)
                assert isinstance(snapshot, AccountSnapshot)
            except BaseException:
                self.ledger.clear_session_opening_equity(session)
                raise
            finally:
                self.ledger._active_p0_session = None

        return SessionExecutionResult(session, True, snapshot, "", tuple(completed))

    def _execute_entry_intents(
        self,
        session: date,
        epoch_id: str,
        bridge: ExecutionBridge,
        bars: dict[str, MarketBar],
        opening_prices: dict[str, Decimal],
        borrow_rates: dict[str, Decimal | None],
        processed_at: datetime,
        market_validated_at: datetime,
        annualized_volatility_evidence: Mapping[str, float],
        *,
        borrow_available: Mapping[str, bool] | None = None,
    ) -> None:
        """Execute due entry intents, rebuilding exact prospective policy state per intent."""
        _ = epoch_id
        self._execute_intents(
            session,
            {"buy", "short"},
            bridge,
            bars,
            opening_prices,
            borrow_rates,
            processed_at,
            market_validated_at,
            annualized_volatility_evidence=annualized_volatility_evidence,
            borrow_available=borrow_available,
        )

    @staticmethod
    def _policy_pending_with_execution_prices(
        session: date,
        pending: tuple[dict[str, object], ...],
        opening_prices: Mapping[str, Decimal],
    ) -> tuple[dict[str, object], ...]:
        """Use bound raw opens for due reservations; future entries retain D-close."""
        priced: list[dict[str, object]] = []
        for row in pending:
            item = dict(row)
            if item["eligible_session"] == session:
                ticker = str(item["ticker"])
                opening_price = opening_prices.get(ticker)
                if (
                    not isinstance(opening_price, Decimal)
                    or not opening_price.is_finite()
                    or opening_price <= 0
                ):
                    raise LedgerConflictError(
                        f"missing bound opening price for due policy entry {ticker}"
                    )
                item["marked_value"] = Decimal(int(item["quantity"])) * opening_price
            priced.append(item)
        return tuple(priced)

    def _current_intent_policy_context(
        self,
        session: date,
        intent_id: str,
        opening_prices: Mapping[str, Decimal],
        borrow_rates: Mapping[str, Decimal | None],
        baseline: PortfolioRiskContext | None = None,
        *,
        annualized_volatility_evidence: Mapping[str, float] | None = None,
        candidate_ticker: str | None = None,
        candidate_sector: object | None = None,
        borrow_available: Mapping[str, bool] | None = None,
    ) -> PortfolioRiskContext:
        """Rebuild the prospective view after each prior fill/rejection."""
        if self.portfolio_policy_config is None:
            raise LedgerConflictError("portfolio policy config is unavailable")
        current = self.ledger.policy_open_lot_projection(session, prices=opening_prices)
        pending = self._policy_pending_with_execution_prices(
            session,
            self.ledger.policy_pending_entry_projection(exclude_intent_id=intent_id),
            opening_prices,
        )
        account = self.ledger.account_state(opening_prices)
        sectors = dict(baseline.sectors) if baseline is not None else {}
        sectors.update(
            {
                str(row["ticker"]): str(row.get("sector", "Unknown"))
                for row in current + pending
            }
        )
        resolved_ticker = candidate_ticker
        if resolved_ticker is None:
            intent_signals = self.ledger.signals_for_intent(intent_id)
            signal_tickers = {sig.ticker for sig in intent_signals}
            if len(signal_tickers) == 1:
                resolved_ticker = next(iter(signal_tickers))
        if resolved_ticker:
            raw_sector = (
                candidate_sector
                if candidate_sector is not None
                else self.ledger.intent_meta(intent_id).get("sector")
            )
            meta_sector = str(raw_sector).strip() if raw_sector is not None else ""
            existing_sector = sectors.get(resolved_ticker)
            if meta_sector and (
                meta_sector.lower() != "unknown" or not existing_sector
            ):
                sectors[resolved_ticker] = meta_sector
            else:
                sectors[resolved_ticker] = existing_sector or "Unknown"
        resolved_borrow_available = {
            str(row["ticker"]): (
                bool(borrow_available.get(str(row["ticker"]), False))
                if borrow_available is not None
                else borrow_rates.get(str(row["ticker"])) is not None
            )
            for row in pending
            if str(row.get("direction")) == "short"
        }
        if baseline is not None:
            vol_evidence = baseline.annualized_volatility or None
            earnings_dates = baseline.earnings_dates
            short_interest = baseline.short_interest
        else:
            vol_map: dict[str, float] = {}
            if annualized_volatility_evidence:
                active_tickers = {
                    str(row["ticker"]).strip().upper() for row in current + pending
                }
                if resolved_ticker:
                    active_tickers.add(str(resolved_ticker).strip().upper())
                for ticker, value in annualized_volatility_evidence.items():
                    canon = str(ticker).strip().upper()
                    if canon in active_tickers:
                        vol_map[canon] = float(value)
            if resolved_ticker:
                canon_cand = str(resolved_ticker).strip().upper()
                if canon_cand not in vol_map:
                    meta = self.ledger.intent_meta(intent_id)
                    scalar = meta.get("candidate_annualized_volatility")
                    if scalar is not None and not isinstance(scalar, bool):
                        vol_map[canon_cand] = float(scalar)
                    elif isinstance(meta.get("annualized_volatility"), Mapping):
                        for raw_tk, raw_val in meta["annualized_volatility"].items():
                            if str(raw_tk).strip().upper() == canon_cand:
                                vol_map[canon_cand] = float(raw_val)
            vol_evidence = vol_map or None
            earnings_dates = {}
            short_interest = {}
        return build_portfolio_risk_context(
            portfolio_value=float(account.net_equity),
            cash=float(account.cash),
            current_positions=current,
            pending_positions=pending,
            price_cache=None,
            annualized_volatility_evidence=vol_evidence,
            earnings_dates=earnings_dates,
            short_interest=short_interest,
            borrow_available=resolved_borrow_available,
            margin_used=float(account.margin_used),
            consumed_event_keys=self.ledger.consumed_event_keys(),
            config=self.portfolio_policy_config,
            sectors=sectors,
        )

    def _execute_intents(
        self,
        session: date,
        sides: set[str],
        bridge: ExecutionBridge,
        bars: dict[str, MarketBar],
        opening_prices: dict[str, Decimal],
        borrow_rates: dict[str, Decimal | None],
        processed_at: datetime,
        market_validated_at: datetime,
        *,
        portfolio_context: PortfolioRiskContext | None = None,
        annualized_volatility_evidence: Mapping[str, float] | None = None,
        borrow_available: Mapping[str, bool] | None = None,
        intraday: bool = False,
    ) -> None:
        intents = sorted(
            (
                intent
                for intent in self.ledger.pending_intents(session)
                if intent.side in sides
            ),
            key=lambda intent: (
                _SIDE_PRIORITY[intent.side],
                intent.created_at,
                intent.intent_id,
            ),
        )
        for intent in intents:
            signals = self.ledger.signals_for_intent(intent.intent_id)
            tickers = {signal.ticker for signal in signals}
            if len(tickers) != 1:
                raise ValueError(f"ambiguous ticker for intent {intent.intent_id}")
            ticker = next(iter(tickers))
            if intent.side in {"sell", "cover"}:
                gap = intent.price_rule != "resting_stop" or (
                    intent.stop_price is not None and (
                        (intent.side == "sell" and bars[ticker].open <= intent.stop_price)
                        or (intent.side == "cover" and bars[ticker].open >= intent.stop_price)
                    )
                )
                if intraday == gap:
                    continue
            intent_context = portfolio_context
            if self.policy_enabled and intent.side in {"buy", "short"}:
                if portfolio_context is None and annualized_volatility_evidence is None:
                    raise LedgerConflictError(
                        f"missing execution policy context for {intent.intent_id}"
                    )
                meta = self.ledger.intent_meta(intent.intent_id)
                ticker_borrow_avail = (
                    bool(borrow_available.get(ticker, False))
                    if borrow_available is not None
                    else borrow_rates.get(ticker) is not None
                )
                intent_context = self._current_intent_policy_context(
                    session,
                    intent.intent_id,
                    opening_prices,
                    borrow_rates,
                    portfolio_context,
                    annualized_volatility_evidence=annualized_volatility_evidence,
                    candidate_ticker=ticker,
                    candidate_sector=meta.get("sector"),
                    borrow_available=borrow_available,
                )
                intent_context = replace(
                    intent_context,
                    borrow_available={
                        **dict(intent_context.borrow_available),
                        ticker: ticker_borrow_avail,
                    },
                )
            bridge.execute_due_intent(
                intent,
                bars[ticker],
                self.ledger.account_state(opening_prices),
                {
                    "processing_at": processed_at,
                    "bar_validation_at": market_validated_at,
                    "bar_max_age": self._bar_max_age(),
                    "opening_prices": opening_prices,
                    "intraday": intraday,
                    "borrow_rate": borrow_rates.get(ticker),
                    **(
                        {"borrow_available": bool(borrow_available.get(ticker, False))}
                        if borrow_available is not None
                        else {}
                    ),
                    "open_trades": [
                        {
                            "ticker": position["ticker"],
                            "strategies": tuple(position["strategies"]),
                            "strategy": (
                                position["strategies"][0]
                                if position["strategies"]
                                else ""
                            ),
                        }
                        for position in self.ledger.open_exit_positions()
                    ],
                    "portfolio_context": intent_context,
                },
                self.cost_model,
            )

    def _record_benchmarks(
        self,
        session: date,
        epoch_id: str,
        benchmarks: dict[str, AdjustedClose],
    ) -> None:
        default_prior = previous_session(session)
        prior = self.ledger.latest_benchmark_observations_before(
            session, epoch_id, tuple(benchmarks)
        )
        for symbol in sorted(benchmarks):
            adjusted = benchmarks[symbol]
            prior_row = prior.get(symbol)
            expected_prior = prior_row.session if prior_row is not None else default_prior
            if adjusted.previous_session != expected_prior or adjusted.previous_close is None:
                raise ValueError(f"missing same-vintage benchmark pair {symbol}/{session}")
            if prior_row is not None and prior_row.return_basis != "paired_total_return_index_v2":
                raise ValueError("legacy_unpaired_benchmark_basis: start a new metric epoch")
            index = (prior_row.close * adjusted.close / adjusted.previous_close) if prior_row else Decimal(100)
            self.ledger.record_benchmark_observation(
                BenchmarkObservation(
                    stable_id(
                        "benchmark",
                        epoch_id,
                        session,
                        symbol,
                    ),
                    self.ledger.cohort_id,
                    epoch_id,
                    session,
                    symbol,
                    index,
                    "paired_total_return_index_v2",
                    adjusted.source,
                    adjusted.fetched_at,
                    True,
                    "",
                )
            )

    def _apply_inventory_actions(
        self,
        session: date,
        actions: tuple[CorporateAction, ...],
        processed_at: datetime,
        *,
        split_reference_prices: Mapping[str | tuple[str, date], Decimal] | None = None,
    ) -> None:
        events = self.ledger.apply_corporate_actions(
            session,
            list(actions),
            processed_at,
            allow_prior=True,
            split_reference_prices=split_reference_prices,
        )
        if any(event.flagged for event in events):
            raise ValueError("inventory action application failed")
        self.ledger.settle_dividends(session, processed_at)

    def _validate_bundle(
        self,
        bundle: SessionInputBundle,
        required: tuple[str, ...],
        session: date,
        processed_at: datetime,
        *,
        epoch_id: str | None = None,
    ) -> tuple[
        dict[str, MarketBar],
        tuple[CorporateAction, ...],
        dict[str, AdjustedClose],
    ]:
        requirements = self.ledger.inventory_action_requirements(session)
        payment_ids = frozenset(
            str(row[0])
            for row in self.ledger.connection.execute(
                """SELECT DISTINCT action_id
                   FROM dividend_receivables
                   WHERE cohort_id = ? AND settled_session IS NULL""",
                (self.ledger.cohort_id,),
            )
        )
        prior_bench_anchors = (
            {
                sym: row.session
                for sym, row in self.ledger.latest_benchmark_observations_before(
                    session, epoch_id, self.benchmark_symbols
                ).items()
            }
            if epoch_id is not None
            else {}
        )
        cache_key = (
            bundle,
            required,
            session,
            processed_at,
            tuple(sorted((day, tuple(ts)) for day, ts in requirements.items())),
            payment_ids,
            tuple(sorted(prior_bench_anchors.items())),
        )
        cached = self._validated_bundle_cache
        if cached is not None and cached[0] == cache_key:
            cached_bars, cached_actions, cached_benchmarks = cached[1]
            return dict(cached_bars), cached_actions, dict(cached_benchmarks)
        if bundle.session != session:
            raise BarValidationError("input bundle session mismatch")
        if bundle.governed_failure_map:
            raise GovernedMarketDataError(bundle.governed_failure_map)
        if not set(required).issubset(bundle.tickers):
            raise BarValidationError("input bundle does not cover every required ticker")
        max_age = self._bar_max_age()
        validation_at = processed_at
        self.validate_shared_action_response(bundle.actions, bundle.tickers, session)
        actions = tuple(
            action for action in bundle.actions if action.ticker in set(required)
        )
        action_errors = validate_corporate_actions_structural(
            session, actions, validation_at, allowed_tickers=required, max_age=max_age
        )
        if action_errors:
            raise CorporateActionBatchError(actions, action_errors)
        for day, tickers in requirements.items():
            if not set(tickers).issubset(bundle.action_coverage.get(day, ())):
                raise CorporateActionValidationError(
                    f"missing inventory action continuity {day}/{','.join(tickers)}"
                )
        for day, tickers in bundle.action_coverage.items():
            if day >= session or not set(tickers).issubset(bundle.tickers):
                raise CorporateActionValidationError(
                    "inventory action coverage scope mismatch"
                )
            historical = tuple(a for a in bundle.continuity_actions if a.session == day)
            hist_errors = validate_corporate_actions_structural(
                day, historical, validation_at, allowed_tickers=tickers, max_age=max_age
            )
            if hist_errors:
                raise CorporateActionBatchError(historical, hist_errors)
        if any(a.session not in bundle.action_coverage for a in bundle.continuity_actions):
            raise CorporateActionValidationError("uncovered inventory corporate action")
        actions += tuple(a for a in bundle.continuity_actions if a.ticker in requirements.get(a.session, ()))
        # Payment-only refreshes belong strictly to this cohort's unsettled
        # dividend receivables and never recreate entitlements in another cohort.
        payment_actions = tuple(a for a in bundle.payment_actions if a.action_id in payment_ids)
        for action in payment_actions:
            if action.session >= session or action.payment_observed_at is None:
                raise CorporateActionValidationError(
                    "invalid late dividend payment observation"
                )
        # Ledger validation verifies economic identity and the independent terms clock.
        errors = self.ledger.corporate_action_batch_errors(session, payment_actions, validation_at, allow_prior=True)
        if errors:
            raise CorporateActionBatchError(payment_actions, errors)
        by_id = {a.action_id: a for a in actions}
        by_id.update({a.action_id: a for a in payment_actions})
        actions = tuple(by_id.values())
        actions = tuple(sorted(actions, key=lambda a: (a.session, a.action_type != "split", a.ticker, a.action_id)))
        validate_required_bars(
            bundle.bars, set(bundle.tickers), session, validation_at, max_age
        )
        cutoff = session_close(session)
        for ticker in bundle.tickers:
            if bundle.bars[(ticker, session)].fetched_at < cutoff:
                raise BarValidationError(f"pre-close {ticker}/{session}")
        bars = {ticker: bundle.bars[(ticker, session)] for ticker in bundle.tickers}
        if self.pricing_version == SIP_PRICING_VERSION:
            from tradingagents.strategies.execution.alpaca_daily_bar import (
                HISTORICAL_DELAY,
                SOURCE,
            )

            if any(
                bar.source != SOURCE
                or bar.adjusted
                or bar.fetched_at < cutoff + HISTORICAL_DELAY
                for bar in bars.values()
            ):
                raise BarValidationError("primary SIP price policy provenance conflict")
        for (tk, bar_day), cbar in bundle.continuity_bars.items():
            if bar_day >= session or cbar.ticker != tk or tk not in bundle.action_coverage.get(bar_day, ()):
                raise BarValidationError(f"invalid continuity bar scope {tk}/{bar_day}")
            validate_required_bars({(tk, bar_day): cbar}, {tk}, bar_day, validation_at, max_age)
            day_cutoff = session_close(bar_day)
            if cbar.fetched_at < day_cutoff:
                raise BarValidationError(f"pre-close {tk}/{bar_day}")
            if self.pricing_version == SIP_PRICING_VERSION:
                from tradingagents.strategies.execution.alpaca_daily_bar import (
                    HISTORICAL_DELAY,
                    SOURCE,
                )

                if (
                    cbar.source != SOURCE
                    or cbar.adjusted
                    or cbar.fetched_at < day_cutoff + HISTORICAL_DELAY
                ):
                    raise BarValidationError("primary SIP price policy provenance conflict")
        # Diagnostic benchmarks are decoupled from Tier-1 P0 epoch-invalidation:
        # validate each present symbol independently and skip missing/invalid ones.
        benchmarks: dict[str, AdjustedClose] = {}
        for symbol in self.benchmark_symbols:
            obs = bundle.benchmarks.get((symbol, session))
            if obs is None:
                logger.warning(
                    "Benchmark observation missing for %s/%s; continuing without aborting P0",
                    symbol,
                    session,
                )
                continue
            try:
                single = {(symbol, session): obs}
                validate_adjusted_closes(single, {symbol}, session, validation_at, max_age)
                validate_benchmark_pairs(
                    single,
                    {symbol},
                    session,
                    prior_sessions=prior_bench_anchors or None,
                )
                if obs.fetched_at < cutoff:
                    raise BarValidationError(f"pre-close {symbol}/{session}")
                benchmarks[symbol] = obs
            except (BarValidationError, KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Skipping invalid benchmark observation %s/%s: %s",
                    symbol,
                    session,
                    exc,
                )
        self._validated_bundle_cache = (cache_key, (dict(bars), actions, dict(benchmarks)))
        return bars, actions, benchmarks

    @staticmethod
    def validate_shared_action_response(
        actions: tuple[CorporateAction, ...],
        shared_tickers: tuple[str, ...],
        session: date,
    ) -> None:
        """Validate only response-wide identity and scope invariants."""
        seen: dict[str, CorporateAction] = {}
        errors: list[str] = []
        allowed = set(shared_tickers)
        for action in actions:
            if action.action_id in seen and seen[action.action_id] != action:
                errors.append(f"conflicting corporate action {action.action_id}")
            seen[action.action_id] = action
            if action.ticker not in allowed or action.session != session:
                errors.append(f"corporate action scope mismatch {action.action_id}")
        if errors:
            raise CorporateActionBatchError(actions, tuple(sorted(set(errors))))

    @staticmethod
    def _validate_clock(session: date, epoch_id: str, processed_at: datetime) -> None:
        if not is_session(session):
            raise ValueError(f"{session} is not an XNYS session")
        if not epoch_id:
            raise ValueError("epoch_id is required")
        if processed_at.tzinfo is None or processed_at.utcoffset() is None:
            raise ValueError("processed_at must be timezone-aware")
        if processed_at < session_close(session):
            raise ValueError("processed_at precedes the exact XNYS close")


def ensure_reference_bars(
    price_source: PriceSource,
    tickers: set[str],
    session: date,
    processed_at: datetime,
    max_age: timedelta = timedelta(hours=24),
) -> dict[str, MarketBar]:
    """Bulk fetch and validate exact-D raw closes for new candidate identities."""
    if not tickers:
        return {}
    bars = price_source.get_daily_bars(
        sorted(tickers), session, session, adjusted=False
    )
    after_fetch = _utc_now()
    if (
        processed_at.tzinfo is not None
        and processed_at.utcoffset() is not None
        and processed_at <= after_fetch
        and after_fetch - processed_at <= max_age
        and bars
        and all(
            bar.fetched_at.tzinfo is not None
            and bar.fetched_at.utcoffset() is not None
            and processed_at <= bar.fetched_at <= after_fetch
            for bar in bars.values()
        )
    ):
        validation_at = after_fetch
    else:
        validation_at = processed_at
    validate_required_bars(bars, tickers, session, validation_at, max_age)
    cutoff = session_close(session)
    for ticker in sorted(tickers):
        if bars[(ticker, session)].fetched_at < cutoff:
            raise BarValidationError(f"pre-close {ticker}/{session}")
    return {ticker: bars[(ticker, session)] for ticker in sorted(tickers)}
