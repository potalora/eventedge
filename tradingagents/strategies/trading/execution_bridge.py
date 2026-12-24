"""Cutoff-safe recommendation staging and authoritative paper execution."""

from __future__ import annotations

from collections import defaultdict
import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from tradingagents.strategies.execution import (
    AccountState,
    FillResult,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import validate_required_bars
from tradingagents.strategies.execution.stop_execution import stop_reference
from tradingagents.strategies.state.ledger.book import (
    IntentMeta,
    resolve_split_adjusted_reference_close,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)
from tradingagents.strategies.trading_calendar import (
    next_session,
    session_close,
    session_open,
)


logger = logging.getLogger(__name__)


class ZeroShareIntentError(ValueError):
    """A valid approved allocation cannot fund one whole reference-price share."""


class SubFloorIntentError(ZeroShareIntentError):
    """A whole-share allocation falls below the configured min_position_value floor."""


def _trade_strategies(trade: Mapping[str, Any]) -> tuple[str, ...]:
    raw = trade.get("strategies")
    if isinstance(raw, (list, tuple, set, frozenset)):
        vals = tuple(str(s) for s in raw if str(s))
        if vals:
            return vals
    single = str(trade.get("strategy", "") or "")
    return (single,) if single else ()


class ExecutionBridge:
    """Persist orders before prices exist, then execute through one paper ledger."""

    def __init__(
        self,
        config: Any,
        *,
        ledger: PortfolioLedger,
    ) -> None:
        self.config = config
        if isinstance(config, Mapping):
            mode = config.get("execution", {}).get("mode", "paper")
            ar = config.get("autoresearch", config)
            ar_map = ar if isinstance(ar, Mapping) else {}
            short_cfg = ar_map.get("short_selling", {}) if isinstance(ar_map.get("short_selling"), Mapping) else {}
            rd_cfg = ar_map.get("risk_discipline", {}) if isinstance(ar_map.get("risk_discipline"), Mapping) else {}
            pp_cfg = ar_map.get("portfolio_policy", {}) if isinstance(ar_map.get("portfolio_policy"), Mapping) else {}
            pl_cfg = ar_map.get("paper_ledger", {}) if isinstance(ar_map.get("paper_ledger"), Mapping) else {}
            rg_cfg = ar_map.get("risk_gate", {}) if isinstance(ar_map.get("risk_gate"), Mapping) else {}
            raw_borrow = short_cfg.get("borrow_cost_reject_above", "0.05")
            self._reentry_cooldown_days = int(rd_cfg.get("reentry_cooldown_days", 0))
            self._max_open_chase_pct = float(pp_cfg.get("max_open_chase_pct", 0.05))
            raw_bar_max_age = pl_cfg.get("bar_max_age_hours", 24)
            self._min_position_value = Decimal(str(rg_cfg.get("min_position_value", 100.0)))
            self._per_strategy_max = int(rg_cfg.get("per_strategy_max", 3))
            self._daily_loss_limit_pct = float(rg_cfg.get("daily_loss_limit_pct", 0.03))
            self._max_drawdown_pct = float(rg_cfg.get("max_drawdown_pct", 0.15))
            raw_long_only = rg_cfg.get("long_only", None)
            self._margin_requirement = PaperCostModel(pl_cfg).margin_requirement
        else:
            mode = getattr(config, "execution_mode", "paper")
            raw_borrow = config.short_selling.borrow_cost_reject_above
            self._reentry_cooldown_days = int(config.risk_discipline.reentry_cooldown_days)
            self._max_open_chase_pct = float(config.portfolio_policy.max_open_chase_pct)
            paper_ledger_obj = getattr(config, "paper_ledger", None)
            raw_bar_max_age = getattr(paper_ledger_obj, "bar_max_age_hours", 24)
            rg = config.risk_gate
            self._min_position_value = Decimal(str(rg.min_position_value))
            self._per_strategy_max = int(rg.per_strategy_max)
            self._daily_loss_limit_pct = float(rg.daily_loss_limit_pct)
            self._max_drawdown_pct = float(rg.max_drawdown_pct)
            raw_long_only = rg.long_only
            if paper_ledger_obj is not None and (
                isinstance(paper_ledger_obj, Mapping) or hasattr(paper_ledger_obj, "to_dict")
            ):
                self._margin_requirement = PaperCostModel(paper_ledger_obj).margin_requirement
            else:
                raw_mr = getattr(paper_ledger_obj, "margin_requirement", None)
                self._margin_requirement = (
                    PaperCostModel({"margin_requirement": raw_mr}).margin_requirement
                    if raw_mr is not None
                    else PaperCostModel().margin_requirement
                )

        if mode != "paper":
            raise ValueError("EventEdge cohort execution must remain paper-only")
        if raw_bar_max_age is None:
            raw_bar_max_age = 24
        if isinstance(raw_bar_max_age, bool):
            raise ValueError("invalid bar_max_age_hours")
        try:
            bar_max_age_hours = float(raw_bar_max_age)
            bar_max_age_dec = Decimal(str(bar_max_age_hours))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise ValueError("invalid bar_max_age_hours") from error
        if not bar_max_age_dec.is_finite() or bar_max_age_hours <= 0:
            raise ValueError("invalid bar_max_age_hours")
        self._bar_max_age = timedelta(hours=bar_max_age_hours)
        self._force_long_only = raw_long_only is True
        self.ledger = ledger
        self.last_open_trim: dict[str, Any] | None = None
        try:
            self._borrow_reject_above = Decimal(str(raw_borrow))
        except (InvalidOperation, ValueError) as error:
            raise ValueError("invalid borrow_cost_reject_above") from error
        if not self._borrow_reject_above.is_finite() or self._borrow_reject_above < 0:
            raise ValueError("invalid borrow_cost_reject_above")

    def stage_intent(
        self,
        recommendation: TradeRecommendation,
        signal_records: tuple[SignalRecord, ...],
        marked_account: AccountState,
        decision_at: datetime,
        eligible_session: date,
        *,
        meta: IntentMeta | Mapping[str, object] | None = None,
        approved_qty: int | None = None,
    ) -> OrderIntent:
        """Persist a deterministic next-open intent without mutating accounting."""
        self._require_aware(decision_at, "decision_at")
        if not signal_records:
            raise ValueError("at least one persisted signal is required")
        if marked_account != self.ledger.account_state(
            max_mark_session=signal_records[0].reference_session
        ):
            raise ValueError("marked_account does not match authoritative ledger")
        if marked_account.cohort_id != self.ledger.cohort_id:
            raise ValueError("marked_account cohort does not match ledger")

        signals = tuple(sorted(signal_records, key=lambda signal: signal.signal_id))
        signal_ids = tuple(signal.signal_id for signal in signals)
        if self.ledger.signals_by_ids(signal_ids) != signals:
            raise ValueError("all intent signals must already be persisted exactly")
        if len({signal.epoch_id for signal in signals}) != 1:
            raise ValueError("intent signals must share one epoch")
        if len({signal.policy_id for signal in signals}) != 1:
            raise ValueError("intent signals must share one policy")
        if len({signal.ticker for signal in signals}) != 1:
            raise ValueError("intent signals must share one ticker")
        if len({signal.reference_session for signal in signals}) != 1:
            raise ValueError("intent signals must share one reference session")
        if any(signal.reference_close is None for signal in signals):
            raise ValueError("traded signals require non-null reference_close")
        if len({signal.reference_close for signal in signals}) != 1:
            raise ValueError("intent signals must share one reference close")
        if recommendation.ticker != signals[0].ticker:
            raise ValueError("recommendation ticker does not match signals")
        if recommendation.direction not in {"long", "short"}:
            raise ValueError("recommendation direction must be long or short")
        contributors = recommendation.contributing_strategies
        if len(contributors) != len(set(contributors)) or set(contributors) != {
            signal.strategy for signal in signals
        }:
            raise ValueError(
                "recommendation contributing strategies do not match signals"
            )

        reference_session = signals[0].reference_session
        cutoff = session_close(reference_session)
        if decision_at > cutoff:
            raise ValueError("intent decision is after the session cutoff")
        for signal in signals:
            self._require_aware(signal.observed_at, "signal observed_at")
            self._require_aware(signal.decision_at, "signal decision_at")
            if signal.event_at is not None:
                self._require_aware(signal.event_at, "signal event_at")
            timestamps = [signal.observed_at, signal.decision_at]
            if signal.event_at is not None:
                timestamps.append(signal.event_at)
            if any(timestamp > cutoff for timestamp in timestamps):
                raise ValueError("signal information is after the session cutoff")
            if signal.observed_at > signal.decision_at:
                raise ValueError("signal observed_at is after signal decision_at")
            if signal.decision_at > decision_at:
                raise ValueError("signal decision_at is after intent decision_at")
        if decision_at < max(signal.decision_at for signal in signals):
            raise ValueError("decision_at precedes signal decision")
        if eligible_session != next_session(reference_session):
            raise ValueError("eligible_session is not the next XNYS session")

        try:
            approved_pct = Decimal(str(recommendation.position_size_pct))
        except (InvalidOperation, ValueError) as error:
            raise ValueError("invalid approved position percentage") from error
        reference_price = signals[0].reference_close
        if (
            not approved_pct.is_finite()
            or approved_pct <= 0
            or approved_pct > 1
            or reference_price is None
            or not reference_price.is_finite()
            or reference_price <= 0
        ):
            raise ValueError("invalid intent sizing inputs")
        side = "short" if recommendation.direction == "short" else "buy"
        short_deposit = max(self._margin_requirement - Decimal("1"), Decimal("0"))
        target_alloc = marked_account.net_equity * approved_pct
        if side == "short":
            if short_deposit > 0:
                bp_cap = marked_account.buying_power / short_deposit
            else:
                bp_cap = target_alloc if marked_account.buying_power >= 0 else Decimal("0")
        else:
            bp_cap = marked_account.buying_power
        allocation = min(target_alloc, bp_cap)
        if approved_qty is not None:
            if type(approved_qty) is not int:
                raise ValueError("approved_qty must be an int")
            if approved_qty <= 0:
                raise ZeroShareIntentError("approved recommendation sizes to zero shares")
            requested_qty = approved_qty
        else:
            requested_qty = int(allocation / reference_price)
            if requested_qty <= 0:
                raise ZeroShareIntentError("approved recommendation sizes to zero shares")
        staged_notional = Decimal(requested_qty) * reference_price
        if self._min_position_value > 0 and staged_notional < self._min_position_value:
            raise SubFloorIntentError(
                f"min_position_value: staged notional ${staged_notional:.2f} "
                f"< floor ${self._min_position_value:.2f}"
            )
        intent = OrderIntent(
            stable_id(
                "intent",
                self.ledger.cohort_id,
                signal_ids,
                side,
                requested_qty,
                decision_at,
                eligible_session,
                "next_session_open",
            ),
            signal_ids,
            self.ledger.cohort_id,
            side,
            requested_qty,
            decision_at,
            eligible_session,
            "next_session_open",
            "pending",
            None,
            None,
        )
        intent_meta: dict[str, object] = {
            "event_key": recommendation.event_key or signals[0].event_key,
            "source_event_keys": list(recommendation.source_event_keys),
            "strategy_tags": list(
                recommendation.strategy_tags
                or tuple(sorted({s.strategy for s in signals}))
            ),
            "risk_tags": list(recommendation.risk_tags),
            "sector": "Unknown",
        }
        if meta:
            intent_meta.update(meta)
        intent_meta.setdefault(
            "staged_cap_notional", str(max(Decimal("0"), allocation))
        )
        self.ledger.stage_intent(intent, meta=intent_meta)
        return intent

    def execute_due_intent(
        self,
        intent: OrderIntent,
        opening_bar: MarketBar,
        marked_account: AccountState,
        risk_context: dict,
        cost_model: PaperCostModel,
    ) -> FillResult:
        """Risk-check and atomically fill one due intent from an exact raw bar."""
        stored = self.ledger.intent(intent.intent_id)
        if stored is None:
            raise ValueError(f"unknown order intent {intent.intent_id}")
        if stored.status != "pending":
            raise ValueError(f"intent is already terminal: {stored.status}")
        if stored != intent:
            raise ValueError("supplied intent does not match persisted intent")
        admission_prices = (
            risk_context.get("opening_prices")
            if self.ledger.in_session_execution(opening_bar.session)
            else None
        )
        if marked_account != self.ledger.account_state(
            admission_prices,
            max_mark_session=opening_bar.session,
            include_max_mark_session=False,
        ):
            raise ValueError("marked_account does not match authoritative ledger")

        signals = self.ledger.signals_for_intent(intent.intent_id)
        tickers = {signal.ticker for signal in signals}
        if len(tickers) != 1 or opening_bar.ticker not in tickers:
            raise ValueError("opening bar ticker does not match intent provenance")
        if intent.price_rule == "next_session_open":
            if opening_bar.session != intent.eligible_session:
                raise ValueError("opening bar does not match eligible session")
        elif (
            intent.price_rule == "resting_stop"
            and opening_bar.session < intent.eligible_session
        ):
            raise ValueError("opening bar precedes resting-stop eligible session")
        if opening_bar.adjusted:
            raise ValueError("execution requires a raw unadjusted bar")
        self._require_aware(opening_bar.fetched_at, "opening_bar.fetched_at")
        processing_at = risk_context.get("processing_at")
        if not isinstance(processing_at, datetime):
            raise ValueError("risk_context processing_at is required")
        self._require_aware(processing_at, "risk_context processing_at")
        bar_validation_at = risk_context.get("bar_validation_at", processing_at)
        if not isinstance(bar_validation_at, datetime):
            raise ValueError("risk_context bar_validation_at must be a datetime")
        self._require_aware(bar_validation_at, "risk_context bar_validation_at")
        max_fetch_age = risk_context.get("bar_max_age", self._bar_max_age)
        if not isinstance(max_fetch_age, timedelta) or max_fetch_age <= timedelta(0):
            raise ValueError("risk_context bar_max_age must be a positive timedelta")
        validate_required_bars(
            {(opening_bar.ticker, opening_bar.session): opening_bar},
            {opening_bar.ticker},
            opening_bar.session,
            bar_validation_at,
            max_fetch_age,
        )
        if opening_bar.fetched_at < session_close(opening_bar.session):
            raise ValueError("execution bar was fetched before session close")
        effective_at = session_open(opening_bar.session)
        if intent.created_at >= effective_at:
            raise ValueError("intent did not exist before the execution price")

        reference_price = stop_reference(intent, opening_bar)
        if reference_price is None:
            return FillResult("pending", None, "resting stop not triggered")

        if risk_context.get("intraday"):
            effective_at = session_close(opening_bar.session)
        self.last_open_trim = None
        trimmed_at_open = False
        direction = "short" if intent.side == "short" else "long"

        if intent.side in {"buy", "short"}:
            borrow_rate = risk_context.get("borrow_rate")
            opening_prices = risk_context.get("opening_prices", {})
            if not isinstance(opening_prices, dict):
                raise ValueError("risk_context opening_prices must be a mapping")
            short_margin_deposit = max(
                cost_model.margin_requirement - Decimal("1"), Decimal("0")
            )
            pending_bp_used = Decimal("0")
            prior_strategy_counts: defaultdict[str, int] = defaultdict(int)
            for trade in risk_context.get("open_trades") or ():
                for strat in set(_trade_strategies(trade)):
                    prior_strategy_counts[strat] += 1
            for pending in self.ledger.pending_intents(opening_bar.session):
                if pending.side not in {"buy", "short"}:
                    continue
                if pending.intent_id == intent.intent_id:
                    break
                pending_signals = self.ledger.signals_for_intent(pending.intent_id)
                pending_tickers = {s.ticker for s in pending_signals}
                if len(pending_tickers) != 1:
                    raise ValueError("pending intent has ambiguous ticker provenance")
                pending_ticker = next(iter(pending_tickers))
                pending_price = opening_prices.get(pending_ticker)
                if not isinstance(pending_price, Decimal):
                    raise ValueError(
                        f"missing Decimal opening price for pending {pending_ticker}"
                    )
                if not pending_price.is_finite() or pending_price <= 0:
                    raise ValueError(
                        f"invalid opening price for pending {pending_ticker}"
                    )
                pending_value = Decimal(pending.requested_qty) * pending_price
                pending_bp_used += (
                    pending_value * short_margin_deposit
                    if pending.side == "short"
                    else pending_value
                )
                for strat in {s.strategy for s in pending_signals}:
                    prior_strategy_counts[strat] += 1

            if any(signal.reference_close is None for signal in signals):
                raise ValueError("traded signals require non-null reference_close")
            intent_meta = self.ledger.intent_meta(intent.intent_id)
            signal_ref_close = resolve_split_adjusted_reference_close(
                signals[0].reference_close,
                intent_meta,
            )
            if signal_ref_close > 0:
                adverse_chase_pct = float(
                    (reference_price - signal_ref_close) / signal_ref_close
                    if intent.side == "buy"
                    else (signal_ref_close - reference_price) / signal_ref_close
                )
                abs_gap_pct = float(
                    abs(reference_price - signal_ref_close) / signal_ref_close
                )
            else:
                adverse_chase_pct = 0.0
                abs_gap_pct = 0.0

            raw_stage_cap = intent_meta.get("staged_cap_notional")
            if raw_stage_cap is not None:
                if isinstance(raw_stage_cap, bool):
                    raise ValueError("invalid staged_cap_notional")
                try:
                    staged_cap_notional = Decimal(str(raw_stage_cap))
                except (InvalidOperation, ValueError) as error:
                    raise ValueError("invalid staged_cap_notional") from error
                if not staged_cap_notional.is_finite() or staged_cap_notional < 0:
                    raise ValueError("invalid staged_cap_notional")
            else:
                staged_cap_notional = None
            base_rec: TradeRecommendation | None = risk_context.get("recommendation")
            if base_rec is None:
                default_strats = tuple(sorted({s.strategy for s in signals}))
                strat_tags = tuple(
                    str(v) for v in (intent_meta.get("strategy_tags") or default_strats)
                )
                base_rec = TradeRecommendation(
                    ticker=opening_bar.ticker,
                    direction=direction,
                    position_size_pct=0.0,
                    confidence=0.0,
                    rationale="intent_execution",
                    contributing_strategies=list(strat_tags),
                    event_key=str(intent_meta.get("event_key") or signals[0].event_key),
                    source_event_keys=tuple(
                        str(v) for v in (intent_meta.get("source_event_keys") or ())
                    ),
                    strategy_tags=strat_tags,
                    risk_tags=tuple(str(v) for v in (intent_meta.get("risk_tags") or ())),
                    journal_only=False,
                )

            opening_equity = self.ledger.opening_equity(
                opening_bar.session, opening_prices
            )
            session_realized_net = self.ledger.session_realized_net(opening_bar.session)
            cooling = frozenset(
                self.ledger.cooling_tickers(
                    opening_bar.session, self._reentry_cooldown_days
                )
            )
            base_ctx: PortfolioRiskContext | None = risk_context.get("portfolio_context")
            if base_ctx is not None:
                sizing_ctx = replace(
                    base_ctx,
                    config=replace(
                        base_ctx.config,
                        margin_requirement=float(cost_model.margin_requirement),
                    ),
                    policy_enabled=True,
                    net_equity=marked_account.net_equity,
                    buying_power=marked_account.buying_power,
                    cash_decimal=marked_account.cash,
                    margin_used_decimal=marked_account.margin_used,
                    per_strategy_max=self._per_strategy_max,
                    min_position_value=self._min_position_value,
                    daily_loss_limit_pct=self._daily_loss_limit_pct,
                    daily_loss_equity=opening_equity,
                    session_realized_net=session_realized_net,
                    max_drawdown_pct=self._max_drawdown_pct,
                    high_water_mark=marked_account.high_water_mark,
                    cooling_tickers=cooling,
                    pending_bp_used=pending_bp_used,
                )
            else:
                minimal_cfg = PortfolioPolicyConfig(
                    profile_name="disabled",
                    version="disabled",
                    max_positions=0,
                    max_position_pct=1.0,
                    max_sector_exposure_pct=1.0,
                    max_strategy_exposure_pct=1.0,
                    max_event_cluster_exposure_pct=1.0,
                    short_eligible=not self._force_long_only,
                    max_short_exposure_pct=1.0,
                    max_single_short_pct=1.0,
                    max_correlated_shorts=0,
                    cash_reserve_pct=0.0,
                    margin_cash_buffer_pct=0.0,
                    volatility_lookback_sessions=60,
                    annualized_volatility_floor=0.15,
                    max_open_chase_pct=self._max_open_chase_pct,
                    margin_requirement=float(cost_model.margin_requirement),
                )
                sizing_ctx = PortfolioRiskContext(
                    portfolio_value=(
                        float(marked_account.net_equity)
                        if marked_account.net_equity.is_finite()
                        and marked_account.net_equity > 0
                        else 1.0
                    ),
                    cash=(
                        float(marked_account.cash)
                        if marked_account.cash.is_finite()
                        else 0.0
                    ),
                    positions=(),
                    pending_positions=(),
                    sectors={},
                    annualized_volatility={},
                    earnings_dates={},
                    short_interest={},
                    borrow_available={},
                    margin_used=(
                        float(marked_account.margin_used)
                        if marked_account.margin_used.is_finite()
                        else 0.0
                    ),
                    consumed_event_keys=frozenset(),
                    config=minimal_cfg,
                    require_borrow=False,
                    policy_enabled=False,
                    net_equity=marked_account.net_equity,
                    buying_power=marked_account.buying_power,
                    cash_decimal=marked_account.cash,
                    margin_used_decimal=marked_account.margin_used,
                    per_strategy_max=self._per_strategy_max,
                    min_position_value=self._min_position_value,
                    daily_loss_limit_pct=self._daily_loss_limit_pct,
                    daily_loss_equity=opening_equity,
                    session_realized_net=session_realized_net,
                    max_drawdown_pct=self._max_drawdown_pct,
                    high_water_mark=marked_account.high_water_mark,
                    cooling_tickers=cooling,
                    pending_bp_used=pending_bp_used,
                )

            decision = PortfolioPolicy().size_order(
                base_rec,
                sizing_ctx,
                reference_price,
                cost_fn=cost_model.estimate_entry_cost,
                max_qty=intent.requested_qty,
                staged_notional=(
                    signal_ref_close * intent.requested_qty
                    if intent.price_rule == "next_session_open" and signal_ref_close > 0
                    else None
                ),
                adverse_gap_pct=(
                    adverse_chase_pct
                    if intent.price_rule == "next_session_open"
                    else None
                ),
                staged_cap_notional=staged_cap_notional,
                prior_strategy_counts=prior_strategy_counts,
            )
            if decision.approved_qty <= 0:
                return self._reject(intent, processing_at, decision.reason)
            if intent.side == "short":
                if risk_context.get("borrow_available") is False:
                    return self._reject(intent, processing_at, "borrow_unavailable")
                try:
                    cost_model.validate_new_short_borrow_rate(
                        borrow_rate, self._borrow_reject_above
                    )
                except (TypeError, ValueError) as error:
                    return self._reject(intent, processing_at, str(error))
            if decision.trimmed_at_open:
                fill = cost_model.fill(
                    intent,
                    reference_price,
                    effective_at,
                    processing_at,
                    quantity=decision.approved_qty,
                )
                trimmed_at_open = True
                self.last_open_trim = {
                    "intent_id": intent.intent_id,
                    "ticker": opening_bar.ticker,
                    "requested_qty": intent.requested_qty,
                    "filled_qty": fill.quantity,
                    "trimmed_at_open": True,
                    "overnight_gap_pct": abs_gap_pct,
                    "original_reason": decision.reason or "costed_notional_cap",
                }
                logger.info(
                    "Trimmed T+1 open entry %s %s: requested=%d filled=%d gap=%.2f%%",
                    opening_bar.ticker,
                    intent.side,
                    intent.requested_qty,
                    fill.quantity,
                    abs_gap_pct * 100.0,
                )
            else:
                fill = cost_model.fill(
                    intent, reference_price, effective_at, processing_at
                )
        else:
            borrow_rate = None
            fill = cost_model.fill(intent, reference_price, effective_at, processing_at)

        self.ledger.apply_fill(intent, fill, borrow_rate=borrow_rate)
        persisted = [
            item
            for item in self.ledger.read_fills(opening_bar.session, opening_bar.session)
            if item.fill_id == fill.fill_id
        ]
        if persisted != [fill]:
            raise RuntimeError("authoritative fill persistence failed")
        if trimmed_at_open:
            return FillResult(
                "filled",
                fill,
                f"trimmed_at_open:requested={intent.requested_qty},filled={fill.quantity}",
                trimmed_at_open=True,
                requested_qty=intent.requested_qty,
            )
        return FillResult("filled", fill, "")

    def _reject(
        self, intent: OrderIntent, occurred_at: datetime, reason: str
    ) -> FillResult:
        self.ledger.reject_intent(intent.intent_id, occurred_at, reason)
        return FillResult("rejected", None, reason)

    @staticmethod
    def _require_aware(value: datetime, label: str) -> None:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{label} must be timezone-aware")
