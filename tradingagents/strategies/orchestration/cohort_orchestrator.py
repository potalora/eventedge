"""Parallel paper portfolio runner for a 16-cohort horizon x size matrix.

Runs paper portfolios across 4 investment horizons x 4 portfolio sizes
with shared data fetching.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tradingagents.strategies.orchestration.daily_pipeline import (
    aggregate_candidate_input_issues,  # noqa: F401
    aggregate_governed_reporting,  # noqa: F401
    failure_result,
    canonical_candidate_input_issue_summaries,  # noqa: F401
    count_degraded_cohorts,  # noqa: F401
    count_failed_cohorts,  # noqa: F401
)
from tradingagents.strategies.orchestration.learning_policy import LearningPolicy

if TYPE_CHECKING:
    from tradingagents.strategies.metrics.models import (
        StrategyHealthRecord,
    )

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Lookup tables
# ---------------------------------------------------------------------------


@dataclass
class PortfolioSizeProfile:
    """Position-sizing and concentration parameters for a portfolio tier."""

    name: str  # "5k", "10k", "50k", "100k"
    total_capital: float  # e.g. 5000.0
    max_position_pct: float  # max single-position weight
    min_position_value: float  # floor for position value
    max_positions: int  # max concurrent positions
    sector_concentration_cap: float  # max weight in one sector
    cash_reserve_pct: float  # cash held back from allocation

    # Short selling eligibility
    short_eligible: bool = False
    max_short_exposure_pct: float = 0.0  # max total short exposure as % of capital
    max_single_short_pct: float = 0.05  # max single short position as % of capital
    margin_cash_buffer_pct: float = 0.0  # cash buffer required for margin
    max_correlated_shorts: int = 0  # max simultaneous correlated short positions

    # Options eligibility
    options_eligible: list[str] = field(default_factory=list)  # e.g. ["covered_call"]
    max_options_premium_pct: float = 0.0  # max options premium spend as % of capital

    # Commodity eligibility
    commodity_eligible: bool = False
    max_commodity_allocation_pct: float = 0.0
    commodity_instruments: list[str] = field(default_factory=list)

    # Portfolio-policy limits
    max_strategy_exposure_pct: float = 1.0
    max_event_cluster_exposure_pct: float = 1.0
    max_position_risk_contribution_pct: float = 1.0
    risk_contribution_min_positions: int = 4


SIZE_PROFILES: dict[str, PortfolioSizeProfile] = {
    "5k": PortfolioSizeProfile(
        name="5k",
        total_capital=5_000.0,
        max_position_pct=0.25,
        min_position_value=100.0,
        max_positions=5,
        sector_concentration_cap=0.50,
        cash_reserve_pct=0.10,
        max_strategy_exposure_pct=0.50,
        max_event_cluster_exposure_pct=0.25,
        max_position_risk_contribution_pct=0.40,
        risk_contribution_min_positions=4,
    ),
    "10k": PortfolioSizeProfile(
        name="10k",
        total_capital=10_000.0,
        max_position_pct=0.20,
        min_position_value=250.0,
        max_positions=8,
        sector_concentration_cap=0.40,
        cash_reserve_pct=0.10,
        max_strategy_exposure_pct=0.40,
        max_event_cluster_exposure_pct=0.20,
        max_position_risk_contribution_pct=0.35,
        risk_contribution_min_positions=4,
        # Options: covered calls only, no short selling
        options_eligible=["covered_call"],
        max_options_premium_pct=0.05,
        # Commodities
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=["GLD", "SLV", "PDBC"],
    ),
    "50k": PortfolioSizeProfile(
        name="50k",
        total_capital=50_000.0,
        max_position_pct=0.10,
        min_position_value=1_000.0,
        max_positions=15,
        sector_concentration_cap=0.30,
        cash_reserve_pct=0.15,
        max_strategy_exposure_pct=0.25,
        max_event_cluster_exposure_pct=0.15,
        max_position_risk_contribution_pct=0.30,
        risk_contribution_min_positions=4,
        # Short selling eligible
        short_eligible=True,
        max_short_exposure_pct=0.15,
        max_single_short_pct=0.05,
        margin_cash_buffer_pct=0.20,
        max_correlated_shorts=2,
        # Options: covered calls
        options_eligible=["covered_call"],
        max_options_premium_pct=0.05,
        # Commodities
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=["GLD", "SLV", "PDBC", "COPX", "XLE", "USO", "UNG"],
    ),
    "100k": PortfolioSizeProfile(
        name="100k",
        total_capital=100_000.0,
        max_position_pct=0.08,
        min_position_value=2_000.0,
        max_positions=20,
        sector_concentration_cap=0.25,
        cash_reserve_pct=0.15,
        max_strategy_exposure_pct=0.20,
        max_event_cluster_exposure_pct=0.10,
        max_position_risk_contribution_pct=0.25,
        risk_contribution_min_positions=4,
        # Short selling eligible
        short_eligible=True,
        max_short_exposure_pct=0.20,
        max_single_short_pct=0.05,
        margin_cash_buffer_pct=0.15,
        max_correlated_shorts=4,
        # Options: covered calls
        options_eligible=["covered_call"],
        max_options_premium_pct=0.08,
        # Commodities
        commodity_eligible=True,
        max_commodity_allocation_pct=0.10,
        commodity_instruments=["GLD", "SLV", "PDBC", "COPX", "XLE", "USO", "UNG"],
    ),
}

HORIZON_PARAMS: dict[str, dict] = {
    "30d": {
        "hold_days_default": 25,
        "hold_days_range": (20, 45),
        "signal_decay_window": (5, 10),
        "commodity_eligible": False,
    },
    "3m": {
        "hold_days_default": 90,
        "hold_days_range": (60, 120),
        "signal_decay_window": (15, 30),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (7, 21),
    },
    "6m": {
        "hold_days_default": 180,
        "hold_days_range": (120, 210),
        "signal_decay_window": (30, 60),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (14, 45),
    },
    "1y": {
        "hold_days_default": 300,
        "hold_days_range": (250, 365),
        "signal_decay_window": (60, 120),
        "commodity_eligible": True,
        "commodity_signal_decay_window": (30, 90),
        "commodity_instruments_override": ["GLD", "SLV"],
    },
}


# ---------------------------------------------------------------------------
# Cohort configuration
# ---------------------------------------------------------------------------


@dataclass
class CohortConfig:
    """Configuration for a single cohort."""

    name: str  # "horizon_30d_size_5k"
    state_dir: str  # Unique per cohort
    horizon: str  # "30d", "3m", "6m", "1y"
    size_profile: str  # "5k", "10k", "50k", "100k"
    use_llm: bool = True
    learning_policy: LearningPolicy = field(default_factory=LearningPolicy)


class CohortOrchestrator:
    """Run paper portfolios in parallel with shared data fetch."""

    def __init__(
        self,
        cohort_configs: list[CohortConfig],
        base_config: dict,
        *,
        generation_id: str,
        generation_commit: str,
        price_source: Any | None = None,
    ):
        """
        Args:
            cohort_configs: List of CohortConfig (one per cohort).
            base_config: Base config dict (DEFAULT_CONFIG with env vars applied).
                         Per-cohort state_dir overrides are applied automatically.
        """
        from tradingagents.strategies.orchestration.multi_strategy_engine import (
            MultiStrategyEngine,
        )
        from tradingagents.strategies.orchestration.session_executor import (
            SessionExecutor,
        )
        from tradingagents.strategies.execution.price_source import build_price_source
        from tradingagents.strategies.metrics.store import MetricStore
        from tradingagents.strategies.orchestration.metric_epoch_context import (
            CohortSemanticPolicy,
            build_epoch_context,
        )
        from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
        from tradingagents.strategies.state.state import StateManager
        from tradingagents.strategies.modules import get_paper_trade_strategies

        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ValueError("generation_id must be non-empty text")
        if not isinstance(generation_commit, str) or not generation_commit.strip():
            raise ValueError("generation_commit must be non-empty text")
        model_keys = (
            "llm_provider",
            "deep_think_llm",
            "quick_think_llm",
            "cache_model",
            "live_model",
            "strategist_model",
            "cro_model",
            "autoresearch_model",
        )
        ar_config = base_config.get("autoresearch", {})
        models = {
            key: (base_config.get(key) if index < 3 else ar_config.get(key))
            for index, key in enumerate(model_keys)
        }
        models["llm_effort"] = ar_config.get("llm_effort", "medium")
        models["portfolio_committee_model"] = ar_config.get("paper_trade", {}).get(
            "portfolio_committee_model", ar_config.get("autoresearch_model")
        )
        models["portfolio_committee_effort"] = ar_config.get("paper_trade", {}).get(
            "portfolio_committee_effort", models["llm_effort"]
        )
        models["thesis_model"] = ar_config.get("thesis_model", ar_config.get("autoresearch_model"))
        models["thesis_effort"] = ar_config.get("thesis_effort", models["llm_effort"])
        billing_mode = ar_config.get("llm_billing_mode", "api")
        if billing_mode not in {"api", "chatgpt_plan"}:
            raise ValueError("invalid llm billing mode")
        if billing_mode == "chatgpt_plan":
            models["llm_billing_mode"] = billing_mode
        for key, value in models.items():
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"model {key} must be non-empty text")

        self.cohorts: list[dict[str, Any]] = []
        if base_config.get("execution", {}).get("mode", "paper") != "paper":
            raise ValueError("CohortOrchestrator is paper-only")
        strategies = list(get_paper_trade_strategies())
        from .operating_contract import configure_strategies as stabilization_strategies
        strategies = stabilization_strategies(strategies, ar_config, full_config=base_config)
        strategy_names = tuple(
            getattr(strategy, "name", None) for strategy in strategies
        )
        if any(
            not isinstance(name, str) or not name.strip() for name in strategy_names
        ):
            raise ValueError("strategy names must be non-empty text")
        if len(set(strategy_names)) != len(strategy_names):
            raise ValueError("duplicate strategy name")
        self._active_strategy_names = frozenset(strategy_names)
        self._disabled_strategies = {
            strategy.name: strategy.retirement_reason
            for strategy in strategies if getattr(strategy, "retirement_reason", None)
        }
        self._disabled_strategies.update(ar_config.get("disabled_strategies", {}))
        if not set(self._disabled_strategies).issubset(self._active_strategy_names) or any(
            not isinstance(reason, str) or not reason for reason in self._disabled_strategies.values()
        ):
            raise ValueError("invalid disabled strategy policy")
        cohort_names = [cfg.name for cfg in cohort_configs]
        if any(not isinstance(name, str) or not name.strip() for name in cohort_names):
            raise ValueError("cohort names must be non-empty text")
        if len(set(cohort_names)) != len(cohort_names):
            raise ValueError("duplicate cohort name")
        for cfg in cohort_configs:
            if type(cfg.learning_policy) is not LearningPolicy:
                raise ValueError(
                    "cohort learning_policy must be exactly LearningPolicy"
                )
            if cfg.learning_policy.mode != "disabled":
                raise ValueError("cohort learning_policy mode must be disabled")
        configured_policy_id = (
            base_config.get("autoresearch", {}).get("paper_ledger", {}).get("policy_id")
        )
        policy_ids: dict[str, str] = {}
        for cfg in cohort_configs:
            for label, value in (
                ("horizon", cfg.horizon),
                ("size_profile", cfg.size_profile),
            ):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"cohort {label} must be non-empty text")
            if not isinstance(cfg.use_llm, bool):
                raise ValueError("cohort use_llm must be boolean")
            if configured_policy_id is not None:
                if not isinstance(configured_policy_id, str) or not configured_policy_id.strip():
                    raise ValueError("policy_id must be non-empty text")
                base_policy_id = configured_policy_id.strip()
                policy_id = (
                    base_policy_id
                    if base_policy_id.endswith(f":{cfg.horizon}")
                    else f"{base_policy_id}:{cfg.horizon}"
                )
            else:
                policy_id = f"foundation-{cfg.horizon}"
            policy_ids[cfg.name] = policy_id
        from tradingagents.strategies.orchestration.data_acquisition import (
            DataAcquisitionService,
        )
        from tradingagents.strategies.state.generation_db import GenerationDB
        import inspect

        base_state_dir = Path(
            base_config.get("autoresearch", {}).get("state_dir", "data/state")
        )
        self.generation_db: GenerationDB = GenerationDB.for_state_dir(
            base_state_dir, shared_connection=True
        )
        # Single shared Tier-2 DataAcquisitionService instantiated ONCE per run (not 16x).
        self.data_acquisition = DataAcquisitionService(base_config)

        metric_store = MetricStore(self.generation_db)
        self._metric_store = metric_store
        state_accepts_db = "db" in inspect.signature(StateManager.__init__).parameters

        for cfg in cohort_configs:
            cohort_config = copy.deepcopy(base_config)
            cohort_config.setdefault("autoresearch", {})["state_dir"] = cfg.state_dir
            cohort_config["autoresearch"]["horizon"] = cfg.horizon
            cohort_config["autoresearch"].setdefault("paper_ledger", {})[
                "policy_id"
            ] = policy_ids[cfg.name]
            profile = SIZE_PROFILES.get(cfg.size_profile)
            if profile is None:
                raise ValueError(
                    f"unknown size profile {cfg.size_profile!r} for cohort {cfg.name}"
                )
            cohort_config.setdefault("autoresearch", {})["total_capital"] = (
                profile.total_capital
            )
            risk = cohort_config["autoresearch"].setdefault("risk_gate", {})
            risk.update(
                {
                    "max_positions": profile.max_positions,
                    "max_position_pct": profile.max_position_pct,
                    "min_position_value": profile.min_position_value,
                    "cash_reserve_pct": profile.cash_reserve_pct,
                    "long_only": not profile.short_eligible,
                }
            )

            ledger = PortfolioLedger(
                self.generation_db,
                cfg.name,
                Decimal(str(profile.total_capital)),
                paper_ledger_config=cohort_config["autoresearch"].get("paper_ledger"),
                short_selling_config=cohort_config["autoresearch"].get("short_selling"),
            )

            state = (
                StateManager(cfg.state_dir, db=self.generation_db)
                if state_accepts_db
                else StateManager(cfg.state_dir)
            )
            engine = MultiStrategyEngine(
                config=cohort_config,
                strategies=strategies,
                state_manager=state,
                use_llm=cfg.use_llm,
                ledger=ledger,
                data_acquisition=self.data_acquisition,
            )
            executor = SessionExecutor(
                ledger,
                cohort_config,
                metric_store=metric_store,
                size_profile=profile,
            )
            self.cohorts.append(
                {
                    "config": cfg,
                    "engine": engine,
                    "state": state,
                    "size_profile": profile,
                    "ledger": ledger,
                    "executor": executor,
                }
            )

        cohort_policies = tuple(
            CohortSemanticPolicy(
                name=cohort["config"].name,
                horizon=cohort["config"].horizon,
                size_profile=cohort["config"].size_profile,
                policy_id=policy_ids[cohort["config"].name],
                use_llm=cohort["config"].use_llm,
                learning_mode=cohort["config"].learning_policy.mode,
                execution_policy=cohort["executor"].semantic_policy_document(),
            )
            for cohort in self.cohorts
        )
        self._metric_epoch_context = build_epoch_context(
            generation_id=generation_id,
            generation_commit=generation_commit,
            models=models,
            strategies=strategy_names,
            cohort_policies=cohort_policies,
            disabled_strategies=self._disabled_strategies,
        )

        self._base_config = base_config
        self._price_source = price_source or build_price_source(base_config)
        self._epoch_id: str | None = None

        # Optional enrichment availability check (supports new `enrichment` or legacy `openbb`)
        first_engine = self.cohorts[0]["engine"] if self.cohorts else None
        enrichment_source = (
            (first_engine.registry.get("enrichment") or first_engine.registry.get("openbb"))
            if first_engine
            else None
        )
        if enrichment_source is not None and enrichment_source.is_available():
            self.openbb_degraded = False
            logger.info("Enrichment source: available — sector enforcement and enrichment active")
        else:
            self.openbb_degraded = True
            logger.warning(
                "Enrichment source: UNAVAILABLE — optional enrichment skipped (Tier-2 isolated)"
            )

    def close(self) -> None:
        """Close the shared SQLite connection and cohort ledger handles."""
        for cohort in self.cohorts:
            cohort["ledger"].close()
        if self.generation_db is not None:
            self.generation_db.close()

    def _policy_id_for_horizon(self, horizon: str) -> str:
        configured_policy_id = (
            self._base_config.get("autoresearch", {})
            .get("paper_ledger", {})
            .get("policy_id")
        )
        if configured_policy_id:
            base_policy_id = str(configured_policy_id).strip()
            return (
                base_policy_id
                if base_policy_id.endswith(f":{horizon}")
                else f"{base_policy_id}:{horizon}"
            )
        return f"foundation-{horizon}"

    def _screen_for_horizon(
        self,
        data: dict,
        trading_date: str,
        horizon: str,
    ) -> tuple[list[dict], dict, list[StrategyHealthRecord]]:
        """Screen all strategies with horizon-specific params."""
        first_engine = self.cohorts[0]["engine"]
        policy_id = self._policy_id_for_horizon(horizon)
        if self._epoch_id is None:
            raise RuntimeError("metric epoch must exist before strategy screening")
        return first_engine.screen_and_enrich(
            trading_date,
            data,
            horizon=horizon,
            epoch_id=self._epoch_id,
            policy_id=policy_id,
        )

    def _persist_horizon_health(
        self,
        health: list[StrategyHealthRecord],
        session: date,
        policy_id: str,
    ) -> bool:
        """Persist one shared horizon's evidence and enforce full coverage."""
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
        from tradingagents.strategies.orchestration.session_executor import (
            MARKET_DATA_GAP_ERRORS,
        )

        if not isinstance(error, MARKET_DATA_GAP_ERRORS):
            raise error
        if self._epoch_id is None:
            raise RuntimeError("metric epoch is not initialized")
        epoch_id = self._epoch_id
        bars = raw_bars or {}
        failure_map = dict(sorted((governed_failure_map or {}).items()))

        with self._metric_store.db.transaction(immediate=True) as conn:
            for cohort in self.cohorts:
                name = cohort["config"].name
                ledger = cohort["ledger"]
                executor = cohort["executor"]
                same_db = ledger.path == self._metric_store.path
                tx_conn = conn if same_db else None
                committed = bool(
                    ledger.session_completed(session)
                    and ledger.read_snapshots(
                        session, session, epoch_id=epoch_id, valid_only=True
                    )
                )
                due = executor.due_outcome_signals(session, epoch_id)
                if due:
                    _, invalid_reasons = executor.validated_outcome_bars(
                        session, epoch_id, bars, processed_at
                    )
                    for signal, _ in due:
                        invalid_reasons.setdefault(
                            signal.ticker, "critical_market_data_gap"
                        )
                    executor.record_due_invalid_outcomes(
                        session,
                        epoch_id,
                        invalid_reasons,
                        preserve_existing=True,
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
                        session,
                        "critical_market_data_gap",
                        processed_at,
                        conn=tx_conn,
                    )
                results[name] = failure_result(
                    ledger.session_invalid_reason(session)
                    or reason
                    or "critical_market_data_gap",
                    degraded=False,
                    execution_valid=False,
                    staging_valid=False,
                    candidate_bar_quarantines=[],
                )
            if self.cohorts:
                self.cohorts[0]["executor"].invalidate_metric_epoch(
                    session,
                    epoch_id=epoch_id,
                    conn=conn,
                )
            else:
                self._metric_store.invalidate_epoch(
                    epoch_id,
                    session,
                    "critical_market_data_gap",
                    conn=conn,
                )

        for result in results.values():
            if not isinstance(result, dict):
                continue
            result.setdefault("degraded", False)
            result.setdefault("execution_valid", False)
            result.setdefault("staging_valid", False)
            result.setdefault("candidate_bar_quarantines", [])
            result.setdefault("governed_failure_map", dict(failure_map))
            result.setdefault("governed_bar_recoveries", [])
        return results

    def run_daily(self, trading_date: str | None = None) -> dict[str, Any]:
        """Coordinate the ordered, behavior-preserving daily pipeline phases."""
        from tradingagents.strategies.orchestration.daily_pipeline import (
            DailyRunState,
            partition_daily_replay,
            run_candidate_reference_validation,
            run_candidate_volatility_validation,
            run_governed_execution,
            run_horizon_screening,
            stage_daily_results,
        )
        from tradingagents.strategies.orchestration.trading_calendar import (
            is_session,
            session_close,
        )

        if not trading_date:
            from tradingagents.strategies.orchestration.trading_calendar import exchange_date

            trading_date = exchange_date().isoformat()
        session = date.fromisoformat(trading_date)
        processed_at = datetime.now(timezone.utc)
        if not is_session(session):
            raise ValueError(f"{session} is not an XNYS session")
        if processed_at < session_close(session):
            raise ValueError("daily cohort run cannot precede the exact XNYS close")

        logger.info("=== Cohort daily run: %s ===", trading_date)
        state = DailyRunState(
            owner=self,
            trading_date=trading_date,
            session=session,
            processed_at=processed_at,
            epoch_id=self._epoch_id,
        )
        results = state.results

        # The historical empty-roster result intentionally bypasses finalization.
        if not self.cohorts:
            return results

        metric_epoch = self.cohorts[0]["executor"].ensure_metric_epoch(
            self._metric_epoch_context,
            session,
        )
        self._epoch_id = metric_epoch.epoch_id
        state.epoch_id = self._epoch_id
        if metric_epoch.status == "invalid":
            for cohort in self.cohorts:
                reason = cohort["ledger"].session_invalid_reason(session)
                results[cohort["config"].name] = failure_result(
                    reason or metric_epoch.boundary_reason
                )
            return state.finalize()

        phases = (
            partition_daily_replay,
            run_governed_execution,
            run_horizon_screening,
            run_candidate_reference_validation,
            run_candidate_volatility_validation,
        )
        for phase in phases:
            phase_result = phase(state)
            if phase_result is not None:
                return phase_result
        return stage_daily_results(state)

    def _fetch_openbb_enrichment(self, signals: list[dict]) -> dict:
        """Fetch optional Tier-2 enrichment (profiles, short interest, Ken French factors).

        Under Tier-2 fault isolation, failures in any optional enrichment are
        recorded in ``errors`` and never abort cohort execution or staging.
        """
        tickers = sorted({s.get("ticker", "") for s in signals if s.get("ticker")})
        enrichment: dict[str, Any] = {}
        if not tickers:
            return enrichment

        first_engine = self.cohorts[0]["engine"]
        registry = getattr(first_engine, "registry", None)
        openbb_source = (
            (registry.get("enrichment") or registry.get("openbb"))
            if registry is not None
            else None
        )
        if openbb_source is None or not openbb_source.is_available():
            return enrichment

        errors: dict[str, Any] = {}
        try:
            profile_batch = openbb_source.fetch_profiles(tickers)
            profiles = profile_batch.get("profiles", {})
            if profile_batch.get("errors"):
                errors["yfinance_profile"] = profile_batch["errors"]
            if profiles:
                enrichment["profiles"] = profiles
        except Exception as exc:
            errors["yfinance_profile"] = {"status": "unavailable", "error": str(exc)}

        try:
            short_batch = openbb_source.fetch_short_interest(tickers)
            if short_batch.get("short_interest"):
                enrichment["short_interest"] = short_batch["short_interest"]
            if short_batch.get("errors"):
                errors["finra_short_interest"] = short_batch["errors"]
            if "acquisition" in short_batch:
                enrichment["short_interest_acquisition"] = short_batch["acquisition"]
        except Exception as exc:
            errors["finra_short_interest"] = {"status": "unavailable", "error": str(exc)}

        try:
            factors = openbb_source.fetch({"method": "factors_fama_french"})
            if isinstance(factors, dict) and "error" not in factors:
                enrichment["factors"] = factors.get("factors", {})
            else:
                errors["ken_french"] = factors
        except Exception as exc:
            errors["ken_french"] = {"status": "unavailable", "error": str(exc)}

        if errors:
            enrichment["errors"] = errors
        return enrichment

    def reset(self) -> None:
        """Refuse destructive reset once portfolio ledgers are authoritative."""
        raise RuntimeError(
            "reset is disabled for ledger-backed generation state; "
            "start a fresh generation instead"
        )


def build_default_cohorts(base_config: dict) -> list[CohortConfig]:
    """Build the 16-cohort horizon x size matrix.

    Produces one cohort for each combination of 4 horizons x 4 portfolio sizes.
    All cohorts use the fail-closed production learning policy.
    """
    from tradingagents.strategies.orchestration._io import COHORT_HORIZONS, COHORT_SIZES

    base_state_dir = base_config.get("autoresearch", {}).get("state_dir", "data/state")
    cohorts: list[CohortConfig] = []
    for h in COHORT_HORIZONS:
        for s in COHORT_SIZES:
            name = f"horizon_{h}_size_{s}"
            cohorts.append(
                CohortConfig(
                    name=name,
                    state_dir=f"{base_state_dir}/{name}",
                    horizon=h,
                    size_profile=s,
                )
            )
    return cohorts
