"""Restartable execution-first XNYS session lifecycle."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution import (
    AccountSnapshot,
    BenchmarkObservation,
    CorporateAction,
    MarketBar,
    SignalRecord,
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
from tradingagents.strategies.orchestration.trading_calendar import (
    is_session,
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.metrics.identity import _stable_id as _metric_stable_id
from tradingagents.strategies.metrics.models import OUTCOME_WINDOWS, SignalMetricRecord
from tradingagents.strategies.metrics.epochs import EpochContext, EpochManager
from tradingagents.strategies.metrics.models import MetricEpoch
from tradingagents.strategies.metrics.outcomes import OutcomeCalculator
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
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
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation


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


@lru_cache(maxsize=65536)
def _cached_outcome_id(signal_id: str, holding_sessions: int) -> str:
    return _metric_stable_id("outcome", signal_id, holding_sessions)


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

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_coverage", MappingProxyType({day: tuple(sorted(set(tickers))) for day, tickers in self.action_coverage.items()}))
        object.__setattr__(
            self,
            "governed_failure_map",
            MappingProxyType(dict(sorted(self.governed_failure_map.items()))),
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
        metric_store: MetricStore | None = None,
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
            force_long_only = True if raw_long_only is None else bool(raw_long_only)
            state_dir_raw = ar_cfg.get("state_dir") if isinstance(ar_cfg, Mapping) else None
        else:
            mode = getattr(config, "execution_mode", "paper")
            policy_settings = config.portfolio_policy
            ledger_cfg = config.paper_ledger.to_dict()
            short_cfg = config.short_selling.to_dict()
            risk_gate_obj = getattr(config, "risk_gate", None)
            raw_long_only = getattr(risk_gate_obj, "long_only", None)
            force_long_only = True if raw_long_only is None else bool(raw_long_only)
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
        self.outcome_calculator = OutcomeCalculator()
        state_dir = Path(state_dir_raw) if state_dir_raw else self.ledger.path.parent
        self.metric_store = metric_store or MetricStore(
            self.ledger.db
            if getattr(self.ledger, "db", None) is not None
            else (state_dir / GENERATION_DB_FILENAME)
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

    @staticmethod
    def _same_action_economics(left: CorporateAction, right: CorporateAction) -> bool:
        return (
            left.ticker,
            left.session,
            left.action_type,
            left.ratio,
            left.cash_per_share,
            left.source,
            left.verified,
        ) == (
            right.ticker,
            right.session,
            right.action_type,
            right.ratio,
            right.cash_per_share,
            right.source,
            right.verified,
        )

    def _has_verified_held_action_coverage(
        self, ticker: str, action_session: date
    ) -> bool:
        """Whether a valid completed session run held *ticker* entering *action_session*."""
        session_iso = action_session.isoformat()
        row = self.ledger.connection.execute(
            """SELECT 1
               FROM lots l
               JOIN session_runs sr
                 ON sr.cohort_id = l.cohort_id
                AND sr.session = ?
                AND sr.valid = 1
               WHERE l.ticker = ?
                 AND l.opened_session < ?
                 AND (
                     l.open_qty > 0
                     OR EXISTS (
                         SELECT 1
                         FROM lot_closures c
                         JOIN fills f ON f.fill_id = c.fill_id
                         WHERE c.lot_id = l.lot_id
                           AND f.session >= ?
                     )
                     OR EXISTS (
                         SELECT 1
                         FROM lot_action_applications la
                         JOIN corporate_actions ca ON ca.action_id = la.action_id
                         WHERE la.lot_id = l.lot_id
                           AND ca.action_type = 'split'
                           AND ca.session >= ?
                     )
                 )
               LIMIT 1""",
            (session_iso, ticker, session_iso, session_iso, session_iso),
        ).fetchone()
        return row is not None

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
            raw_vol = meta.get("annualized_volatility")
            if isinstance(raw_vol, Mapping):
                for raw_ticker, val in raw_vol.items():
                    ticker = str(raw_ticker).strip().upper()
                    if ticker:
                        combined[ticker] = float(val)
        return combined

    def ensure_metric_epoch(self, context: EpochContext, session: date) -> MetricEpoch:
        epoch = EpochManager(self.metric_store).ensure_epoch(context, session)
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
            return self.metric_store.invalidate_epoch(
                epoch_id, session, reason, conn=conn
            )
        return EpochManager(self.metric_store).invalidate_current(
            session, reason, conn=conn
        )

    def required_tickers(self, session: date, epoch_id: str) -> tuple[str, ...]:
        """Portfolio-critical dependencies; diagnostic evidence has its own scope."""
        from .market_dependencies import portfolio_tickers
        return portfolio_tickers(self.ledger, session)

    def _window_entry_cutoffs(self, session: date) -> tuple[bool, dict[int, date]]:
        """Map each outcome window to the entry session maturing on *session* (or prior)."""
        cal = self.outcome_calculator.calendar
        on_session = cal.is_session(session)
        anchor = session if on_session else cal.previous_session(session)
        windows = set(OUTCOME_WINDOWS)
        max_window = max(windows)
        cutoffs: dict[int, date] = {}
        cursor = anchor
        for step in range(1, max_window + 1):
            if step in windows:
                cutoffs[step] = cursor
            if step < max_window:
                cursor = cal.previous_session(cursor)
        return on_session, cutoffs

    def outcome_dependency_plan(self, session: date) -> dict[str, dict[str, bool]]:
        plan: dict[str, dict[str, bool]] = {}
        cal = self.outcome_calculator.calendar
        on_session, cutoffs = self._window_entry_cutoffs(session)
        earliest_entry = cutoffs[max(OUTCOME_WINDOWS)]
        earliest_ref = cal.previous_session(earliest_entry)
        exit_entries = set(cutoffs.values()) if on_session else set()
        owned = self.ledger.cohort_signal_ids(end_session=session)
        for signal in self.ledger.read_signals(earliest_ref, session):
            if signal.signal_id not in owned or signal.reference_session >= session:
                continue
            entry = cal.next_session(signal.reference_session)
            if earliest_entry <= entry <= session:
                row = plan.setdefault(signal.ticker, {"price": False, "actions": False})
                row["price"] |= session == entry or entry in exit_entries
                row["actions"] |= session > entry
        return plan

    def _metric_signal(self, signal: SignalRecord) -> SignalMetricRecord:
        from tradingagents.strategies.metrics.populations import signal_eligibility
        observation = self.ledger.signal_observation(signal.signal_id)
        eligibility = signal_eligibility(observation[1], observation[2]) if observation else signal_eligibility(None)
        return SignalMetricRecord(
            event_key=signal.event_key,
            signal_id=signal.signal_id,
            epoch_id=signal.epoch_id,
            policy_id=signal.policy_id,
            strategy=signal.strategy,
            ticker=signal.ticker,
            direction=signal.direction,
            decision_at=signal.decision_at,
            reference_session=signal.reference_session,
            **eligibility,
        )

    def due_outcome_signals(
        self, session: date, epoch_id: str
    ) -> tuple[tuple[SignalMetricRecord, int], ...]:
        """Convert authoritative cohort-owned ledger signals whose exact outcome closes today."""
        _ = epoch_id
        cal = self.outcome_calculator.calendar
        on_session, cutoffs = self._window_entry_cutoffs(session)
        max_ref_session = cutoffs[min(OUTCOME_WINDOWS)] - timedelta(days=1)
        rows = self.ledger.connection.execute(
            """SELECT signal_id, reference_session FROM signals
               WHERE reference_session <= ?
               ORDER BY reference_session, signal_id""",
            (max_ref_session.isoformat(),),
        ).fetchall()
        if not rows:
            return ()
        owned = self.ledger.cohort_signal_ids(end_session=max_ref_session)
        if not owned:
            return ()
        completed = self.metric_store.outcome_ids()
        due_windows_by_signal: list[tuple[str, list[int]]] = []
        window_cutoffs = tuple((window, cutoffs[window]) for window in OUTCOME_WINDOWS)
        for row in rows:
            sig_id = str(row["signal_id"])
            if sig_id not in owned:
                continue
            ref_session = date.fromisoformat(str(row["reference_session"]))
            entry_session = cal.next_session(ref_session)
            sig_windows: list[int] = []
            for window, cutoff in window_cutoffs:
                if on_session and entry_session == cutoff:
                    sig_windows.append(window)
                elif (entry_session < cutoff if on_session else entry_session <= cutoff):
                    if _cached_outcome_id(sig_id, window) not in completed:
                        sig_windows.append(window)
            if sig_windows:
                due_windows_by_signal.append((sig_id, sig_windows))
        if not due_windows_by_signal:
            return ()
        by_id = {
            signal.signal_id: signal
            for signal in self.ledger.signals_by_ids(
                tuple(sig_id for sig_id, _ in due_windows_by_signal)
            )
        }
        due: list[tuple[SignalMetricRecord, int]] = []
        for sig_id, sig_windows in due_windows_by_signal:
            metric_signal = self._metric_signal(by_id[sig_id])
            for window in sig_windows:
                due.append((metric_signal, window))
        return tuple(due)

    def _persisted_corporate_actions(
        self,
        ticker: str,
        after_session: date,
        end_session: date,
    ) -> tuple[CorporateAction, ...]:
        rows = self.ledger.connection.execute(
            """SELECT action_id, ticker, session, action_type, ratio,
                      cash_per_share, payment_date, source, fetched_at, verified
               FROM corporate_actions
               WHERE ticker = ? AND session > ? AND session <= ?
               ORDER BY session, action_id""",
            (ticker, after_session.isoformat(), end_session.isoformat()),
        ).fetchall()
        return tuple(
            CorporateAction(
                action_id=str(row["action_id"]),
                ticker=str(row["ticker"]),
                session=date.fromisoformat(str(row["session"])),
                action_type=str(row["action_type"]),
                ratio=Decimal(str(row["ratio"])) if row["ratio"] is not None else None,
                cash_per_share=(
                    Decimal(str(row["cash_per_share"]))
                    if row["cash_per_share"] is not None
                    else None
                ),
                source=str(row["source"]),
                fetched_at=datetime.fromisoformat(str(row["fetched_at"])),
                verified=bool(row["verified"]),
                payment_date=(
                    date.fromisoformat(str(row["payment_date"]))
                    if row["payment_date"] is not None
                    else None
                ),
            )
            for row in rows
        )

    def record_due_outcomes(
        self,
        session: date,
        epoch_id: str,
        raw_bars: dict[tuple[str, date], MarketBar],
        invalid_reasons: Mapping[str, str] | None = None,
        *,
        preserve_existing_valid: bool = False,
        seen_outcome_ids: set[str] | None = None,
        price_source: PriceSource | None = None,
        current_actions: Iterable[CorporateAction] = (),
        fetched_bars_cache: dict[tuple[str, date], MarketBar | None] | None = None,
        fetched_errors_cache: dict[tuple[str, date], str] | None = None,
        fetched_actions_cache: dict[tuple[str, date], tuple[CorporateAction, ...] | None]
        | None = None,
        fetched_action_errors_cache: dict[tuple[str, date], str] | None = None,
        due: Iterable[tuple[SignalMetricRecord, int]] | None = None,
    ) -> int:
        """Persist due diagnostic outcomes from marks, corporate_actions, raw_bars, and best-effort fetch."""
        written = 0
        forced_reasons = invalid_reasons or {}
        marks_cache: dict[date, dict[str, MarketBar]] = {}
        bars_cache = fetched_bars_cache if fetched_bars_cache is not None else {}
        errors_cache = fetched_errors_cache if fetched_errors_cache is not None else {}
        actions_cache = (
            fetched_actions_cache if fetched_actions_cache is not None else {}
        )
        action_errors_cache = (
            fetched_action_errors_cache
            if fetched_action_errors_cache is not None
            else {}
        )
        held_coverage_cache: dict[tuple[str, date], bool] = {}
        extra_actions = tuple(current_actions)
        due_items = (
            tuple(due)
            if due is not None
            else self.due_outcome_signals(session, epoch_id)
        )
        for signal, window in due_items:
            outcome_id = self.outcome_calculator.outcome_id(signal, window)
            if seen_outcome_ids is not None:
                if outcome_id in seen_outcome_ids:
                    continue
                seen_outcome_ids.add(outcome_id)
            if preserve_existing_valid:
                try:
                    self.metric_store.load_outcome(outcome_id)
                except KeyError:
                    pass
                else:
                    continue
            entry_session = self.outcome_calculator.calendar.next_session(signal.reference_session)
            exit_session = self.outcome_calculator.calendar.held_session(entry_session, window)
            allow_fetch = (
                price_source is not None
                and signal.epoch_id == epoch_id
                and exit_session == session
            )
            bars = dict(raw_bars)
            fetch_reason = ""
            for price_session in (entry_session, exit_session):
                key = (signal.ticker, price_session)
                if key in bars:
                    continue
                session_marks = marks_cache.get(price_session)
                if session_marks is None:
                    session_marks = self.ledger.read_marks(price_session)
                    marks_cache[price_session] = session_marks
                mark_bar = session_marks.get(signal.ticker)
                if mark_bar is not None:
                    bars[key] = mark_bar
                    continue
                if allow_fetch:
                    if key not in bars_cache:
                        try:
                            fetched = price_source.get_daily_bars(
                                [signal.ticker],
                                price_session,
                                price_session,
                                adjusted=False,
                            )
                            candidate = fetched.get(key)
                            if (
                                candidate is not None
                                and candidate.fetched_at >= session_close(price_session)
                            ):
                                bars_cache[key] = candidate
                            else:
                                bars_cache[key] = None
                        except Exception as exc:
                            bars_cache[key] = None
                            errors_cache[key] = f"unavailable_price:{type(exc).__name__}"
                    cached_bar = bars_cache[key]
                    if cached_bar is not None:
                        bars[key] = cached_bar
                    elif not fetch_reason and key in errors_cache:
                        fetch_reason = errors_cache[key]
            actions_by_id: dict[str, CorporateAction] = {
                action.action_id: action
                for action in self._persisted_corporate_actions(
                    signal.ticker, entry_session, exit_session
                )
            }
            for action in extra_actions:
                if (
                    action.ticker == signal.ticker
                    and entry_session < action.session <= exit_session
                ):
                    existing_action = actions_by_id.get(action.action_id)
                    if existing_action is None:
                        actions_by_id[action.action_id] = action
                    elif not self._same_action_economics(existing_action, action):
                        fetch_reason = fetch_reason or "conflicting_corporate_action"
            if (
                not forced_reasons.get(signal.ticker)
                and not fetch_reason
                and (signal.ticker, entry_session) in bars
                and (signal.ticker, exit_session) in bars
            ):
                if allow_fetch:
                    action_session = self.outcome_calculator.calendar.next_session(
                        entry_session
                    )
                    while action_session <= exit_session:
                        act_key = (signal.ticker, action_session)
                        covered = held_coverage_cache.get(act_key)
                        if covered is None:
                            covered = self._has_verified_held_action_coverage(
                                signal.ticker, action_session
                            )
                            held_coverage_cache[act_key] = covered
                        if not covered:
                            if act_key not in actions_cache:
                                try:
                                    fetched_actions = tuple(
                                        price_source.get_corporate_actions(
                                            [signal.ticker], action_session
                                        )
                                    )
                                    cutoff = session_close(action_session)
                                    relevant: list[CorporateAction] = []
                                    bad_reason = ""
                                    for act in fetched_actions:
                                        if (
                                            act.ticker != signal.ticker
                                            or act.session != action_session
                                        ):
                                            continue
                                        if (
                                            act.fetched_at.tzinfo is None
                                            or act.fetched_at.utcoffset() is None
                                        ):
                                            bad_reason = (
                                                "unavailable_actions:naive_timestamp"
                                            )
                                            break
                                        if act.fetched_at < cutoff:
                                            bad_reason = "unavailable_actions:pre_close"
                                            break
                                        relevant.append(act)
                                    if bad_reason:
                                        actions_cache[act_key] = None
                                        action_errors_cache[act_key] = bad_reason
                                    else:
                                        actions_cache[act_key] = tuple(relevant)
                                except Exception as exc:
                                    actions_cache[act_key] = None
                                    action_errors_cache[act_key] = (
                                        f"unavailable_actions:{type(exc).__name__}"
                                    )
                            cached_actions = actions_cache[act_key]
                            if cached_actions is None:
                                fetch_reason = action_errors_cache.get(
                                    act_key, "unavailable_actions"
                                )
                                break
                            for act in cached_actions:
                                existing_action = actions_by_id.get(act.action_id)
                                if existing_action is None:
                                    actions_by_id[act.action_id] = act
                                elif not self._same_action_economics(
                                    existing_action, act
                                ):
                                    fetch_reason = "conflicting_corporate_action"
                                    break
                            if fetch_reason:
                                break
                        action_session = self.outcome_calculator.calendar.next_session(
                            action_session
                        )
                elif exit_session < session:
                    action_session = self.outcome_calculator.calendar.next_session(
                        entry_session
                    )
                    while action_session <= exit_session:
                        act_key = (signal.ticker, action_session)
                        covered = held_coverage_cache.get(act_key)
                        if covered is None:
                            covered = self._has_verified_held_action_coverage(
                                signal.ticker, action_session
                            )
                            held_coverage_cache[act_key] = covered
                        if not covered:
                            fetch_reason = "unavailable_actions:backfill_unverified"
                            break
                        action_session = self.outcome_calculator.calendar.next_session(
                            action_session
                        )
            outcome = self.outcome_calculator.build(
                signal, window, bars, corporate_actions=tuple(actions_by_id.values())
            )
            forced_reason = forced_reasons.get(signal.ticker) or fetch_reason
            if forced_reason and not outcome.invalid_reason.endswith(("entry_bar", "entry_price")):
                outcome = replace(
                    outcome,
                    raw_return=None,
                    signed_return=None,
                    status="invalid",
                    invalid_reason=forced_reason,
                )
            self.metric_store.upsert_outcome(outcome)
            written += 1
        return written

    def record_due_invalid_outcomes(
        self,
        session: date,
        epoch_id: str,
        invalid_reasons: Mapping[str, str],
        *,
        preserve_existing: bool = True,
        seen_outcome_ids: set[str] | None = None,
    ) -> int:
        """Recover due invalid outcomes without current-session market input."""
        return self.record_due_outcomes(
            session,
            epoch_id,
            {},
            invalid_reasons,
            preserve_existing_valid=preserve_existing,
            seen_outcome_ids=seen_outcome_ids,
        )

    def validated_outcome_bars(
        self,
        session: date,
        epoch_id: str,
        raw_bars: Mapping[tuple[str, date], MarketBar],
        validation_at: datetime,
    ) -> tuple[dict[tuple[str, date], MarketBar], dict[str, str]]:
        """Validate only exact due-exit bars without fetching or using a fallback."""
        due_tickers = {
            signal.ticker for signal, _ in self.due_outcome_signals(session, epoch_id)
        }
        valid: dict[tuple[str, date], MarketBar] = {}
        invalid: dict[str, str] = {}
        max_age = self._bar_max_age()
        for ticker in sorted(due_tickers):
            key = (ticker, session)
            bar = raw_bars.get(key)
            if bar is None:
                invalid[ticker] = "missing_exit_bar"
                continue
            if (
                bar.fetched_at.tzinfo is not None
                and bar.fetched_at.utcoffset() is not None
                and validation_at - bar.fetched_at > max_age
            ):
                invalid[ticker] = "stale_exit_bar"
                continue
            try:
                validate_required_bars(
                    {key: bar}, {ticker}, session, validation_at, max_age
                )
                if bar.fetched_at < session_close(session):
                    raise BarValidationError(f"pre-close {ticker}/{session}")
            except (BarValidationError, KeyError, TypeError, ValueError):
                invalid[ticker] = "invalid_exit_bar"
                continue
            valid[key] = bar
        return valid, invalid

    @classmethod
    def fetch_input_bundle(
        cls,
        session: date,
        tickers: tuple[str, ...],
        price_source: PriceSource,
        benchmark_symbols: tuple[str, ...] = ("SPY", "BIL"),
        *,
        metric_store: MetricStore | None = None,
        epoch_id: str | None = None,
        cohort_ids_by_ticker: Mapping[str, tuple[str, ...]] | None = None,
        processed_at: datetime | None = None,
        persist: bool = True,
        continuity_requirements: Mapping[date, tuple[str, ...]] | None = None,
        dividend_actions: tuple[CorporateAction, ...] = (),
        max_fetch_age: timedelta | None = None,
    ) -> SessionInputBundle:
        """Fetch the raw/action/adjusted set once for any number of cohorts."""
        routing_fields = (
            epoch_id is not None,
            cohort_ids_by_ticker is not None,
            processed_at is not None,
        )
        governed_context = all(routing_fields)
        if (
            any(routing_fields) != governed_context
            or (metric_store is not None and not governed_context)
            or (governed_context and persist and metric_store is None)
        ):
            raise ValueError("incomplete governed market-data governance context")
        if governed_context and tickers:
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
        try:
            raw_benchmarks = price_source.get_total_return_closes(
                list(benchmark_symbols), previous_session(session), session
            )
        except (
            SourceFetchError,
            BarValidationError,
            SIPPriceError,
            OSError,
            TimeoutError,
            ConnectionError,
        ) as error:
            raw_benchmarks = None
            benchmarks = {}
            failure_map.update(
                {
                    symbol: f"invalid_benchmark {symbol}/{session.isoformat()}"
                    for symbol in benchmark_symbols
                }
            )
        if raw_benchmarks is not None:
            try:
                benchmarks = paired_adjusted_closes(
                    raw_benchmarks, benchmark_symbols, session,
                )
            except (BarValidationError, ValueError, KeyError) as error:
                if isinstance(error, LedgerConflictError):
                    raise
                benchmarks = {}
                failure_map.update(
                    {
                        symbol: f"invalid_benchmark {symbol}/{session.isoformat()}"
                        for symbol in benchmark_symbols
                    }
                )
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
        for symbol in benchmark_symbols:
            if (symbol, session) not in benchmarks:
                failure_map[symbol] = (
                    f"invalid_benchmark {symbol}/{session.isoformat()}"
                )
                continue
            if benchmark_validation_at is not None:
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
                except (BarValidationError, KeyError, TypeError, ValueError):
                    failure_map[symbol] = (
                        f"invalid_benchmark {symbol}/{session.isoformat()}"
                    )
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
        )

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
        bars, actions, _ = self._validate_bundle(bundle, required, session, processed_at)
        split_ref_prices = {ticker: bar.open for ticker, bar in bars.items()}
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
        try:
            if isinstance(price_source, SessionInputBundle):
                bundle = price_source
            else:
                bundle = self.fetch_input_bundle(
                    session,
                    required,
                    price_source,
                    self.benchmark_symbols,
                    dividend_actions=self.ledger.pending_dividend_actions(),
                    continuity_requirements=self.ledger.inventory_action_requirements(
                        session
                    ),
                    max_fetch_age=self._bar_max_age(),
                )
            bars, actions, benchmarks = self._validate_bundle(
                bundle, required, session, processed_at
            )
            split_ref_prices = {ticker: bar.open for ticker, bar in bars.items()}
            state_errors = self.ledger.corporate_action_batch_errors(
                session,
                actions,
                processed_at,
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
        market_validated_at = processed_at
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
                    session, opening_prices, actions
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
                        processed_at,
                        split_reference_prices=opening_prices,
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
        borrow_available = {
            str(row["ticker"]): borrow_rates.get(str(row["ticker"])) is not None
            for row in pending
            if str(row.get("direction")) == "short"
        }
        if baseline is not None:
            vol_evidence = baseline.annualized_volatility or None
            earnings_dates = baseline.earnings_dates
            short_interest = baseline.short_interest
        else:
            active_tickers = {
                str(row["ticker"]).strip().upper() for row in current + pending
            }
            if candidate_ticker:
                active_tickers.add(str(candidate_ticker).strip().upper())
            vol_map = {
                ticker: value
                for ticker, value in (annualized_volatility_evidence or {}).items()
                if ticker in active_tickers
            }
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
            borrow_available=borrow_available,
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
            recommendation = None
            intent_context = portfolio_context
            if self.policy_enabled and intent.side in {"buy", "short"}:
                if portfolio_context is None and annualized_volatility_evidence is None:
                    raise LedgerConflictError(
                        f"missing execution policy context for {intent.intent_id}"
                    )
                meta = self.ledger.intent_meta(intent.intent_id)
                default_strategies = tuple(sorted({s.strategy for s in signals}))
                strategy_tags = tuple(
                    str(v) for v in (meta.get("strategy_tags") or default_strategies)
                )
                direction = "short" if intent.side == "short" else "long"
                intent_context = self._current_intent_policy_context(
                    session,
                    intent.intent_id,
                    opening_prices,
                    borrow_rates,
                    portfolio_context,
                    annualized_volatility_evidence=annualized_volatility_evidence,
                    candidate_ticker=ticker,
                    candidate_sector=meta.get("sector"),
                )
                intent_context = replace(
                    intent_context,
                    borrow_available={
                        **dict(intent_context.borrow_available),
                        ticker: borrow_rates.get(ticker) is not None,
                    },
                )
                proposed_value = float(
                    Decimal(intent.requested_qty) * bars[ticker].open
                )
                recommendation = TradeRecommendation(
                    ticker=ticker,
                    direction=direction,
                    position_size_pct=(proposed_value / intent_context.portfolio_value),
                    confidence=0.0,
                    rationale="rehydrated intent metadata",
                    contributing_strategies=list(strategy_tags),
                    event_key=str(meta.get("event_key") or signals[0].event_key),
                    source_event_keys=tuple(
                        str(v) for v in (meta.get("source_event_keys") or ())
                    ),
                    strategy_tags=strategy_tags,
                    risk_tags=tuple(str(v) for v in (meta.get("risk_tags") or ())),
                    journal_only=False,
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
                    "recommendation": recommendation,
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
        previous = previous_session(session)
        prior = {row.symbol: row for row in self.ledger.read_benchmark_observations(previous, previous, epoch_id)}
        for symbol in sorted(benchmarks):
            adjusted = benchmarks[symbol]
            if adjusted.previous_session != previous or adjusted.previous_close is None:
                raise ValueError(f"missing same-vintage benchmark pair {symbol}/{session}")
            prior_row = prior.get(symbol)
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
        split_reference_prices: dict[str, Decimal] | None = None,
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
        cache_key = (
            bundle,
            required,
            session,
            processed_at,
            tuple(sorted((day, tuple(ts)) for day, ts in requirements.items())),
            payment_ids,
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
        self._validate_actions(
            actions,
            required,
            session,
            validation_at,
            max_age,
        )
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
            self._validate_actions(historical, tickers, day, validation_at, max_age)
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
        validate_adjusted_closes(
            bundle.benchmarks,
            set(self.benchmark_symbols),
            session,
            validation_at,
            max_age,
        )
        validate_benchmark_pairs(bundle.benchmarks, set(self.benchmark_symbols), session)
        cutoff = session_close(session)
        for ticker in bundle.tickers:
            if bundle.bars[(ticker, session)].fetched_at < cutoff:
                raise BarValidationError(f"pre-close {ticker}/{session}")
        for symbol in self.benchmark_symbols:
            if bundle.benchmarks[(symbol, session)].fetched_at < cutoff:
                raise BarValidationError(f"pre-close {symbol}/{session}")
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
        benchmarks = {
            symbol: bundle.benchmarks[(symbol, session)]
            for symbol in self.benchmark_symbols
        }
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
    def _validate_actions(
        actions: tuple[CorporateAction, ...],
        tickers: tuple[str, ...],
        session: date,
        processed_at: datetime,
        max_age: timedelta,
    ) -> None:
        seen: dict[str, CorporateAction] = {}
        errors: list[str] = []
        session_valid = is_session(session)
        for action in actions:
            if not session_valid:
                errors.append(f"non-session corporate action {action.action_id}")
            if action.action_id in seen and seen[action.action_id] != action:
                errors.append(f"conflicting corporate action {action.action_id}")
            seen[action.action_id] = action
            if action.ticker not in tickers or action.session != session:
                errors.append(f"corporate action scope mismatch {action.action_id}")
            if not action.source.strip():
                errors.append(f"missing source corporate action {action.action_id}")
            if not action.verified:
                errors.append(f"unverified corporate action {action.action_id}")
            if (
                action.fetched_at.tzinfo is None
                or action.fetched_at.utcoffset() is None
            ):
                errors.append(f"naive corporate action {action.action_id}")
            else:
                if action.fetched_at > processed_at:
                    errors.append(f"future corporate action {action.action_id}")
                if session_valid and action.fetched_at < session_close(session):
                    errors.append(f"pre-close corporate action {action.action_id}")
                if processed_at - action.fetched_at > max_age:
                    errors.append(f"stale corporate action {action.action_id}")
            if action.action_type == "split":
                if (
                    action.ratio is None
                    or not action.ratio.is_finite()
                    or action.ratio <= 0
                    or action.cash_per_share is not None
                ):
                    errors.append(f"invalid split {action.action_id}")
            elif action.action_type == "cash_dividend":
                if (
                    action.cash_per_share is None
                    or not action.cash_per_share.is_finite()
                    or action.cash_per_share < 0
                    or action.ratio is not None
                ):
                    errors.append(f"invalid dividend {action.action_id}")
            else:
                errors.append(f"unsupported corporate action {action.action_id}")
            if action.payment_date is not None and (action.action_type != "cash_dividend" or action.payment_date < action.session):
                errors.append(f"invalid dividend payment date {action.action_id}")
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
