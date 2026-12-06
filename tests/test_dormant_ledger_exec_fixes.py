"""Behavioral regression tests for dormant ledger and execution bugs (#136).

Covers:
- Bug #2 (P0): Catch-up / post-midnight ET dividend payment-term enrichment
- Bug #3 (P1): Candidate sector preserved during T+1 open execution
- Bug #4 (P1): record_due_outcomes corporate action coverage for unheld / exited signals
- Bug #5 (P1): Overnight split adjustment on pending buy/short entry intents
- Bug #6 (P1): cooling_tickers matches persisted exit_reason == 'stop_loss'
- Bug #11 (P2): bar_max_age_hours propagation across fetch, borrow, bridge, and marks
- Bug #12 (P2): Non-XNYS corporate action date returns validation error, not ValueError
- Bug #14 (P2): Historical replay clock clamp alignment in fetch_input_bundle & ensure_reference_bars
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.execution import (
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.execution.price_source import (
    AdjustedClose,
    AlpacaSIPPriceSource,
    BarValidationError,
    CorporateActionValidationError,
    YahooActionsBenchmarksSource,
)
from tradingagents.strategies.orchestration.session_executor import (
    CorporateActionBatchError,
    SessionExecutor,
    SessionInputBundle,
    ensure_reference_bars,
)
from tradingagents.strategies.orchestration.trading_calendar import (
    next_session,
    previous_session,
    session_close,
    session_open,
)
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
THU = date(2026, 7, 30)
FRI = date(2026, 7, 31)
MON = date(2026, 8, 3)
TUE = date(2026, 8, 4)
DEC_24 = date(2026, 12, 24)
DEC_28 = date(2026, 12, 28)
COHORT = "cohort_test"


def _at(session: date, hours: float = 2.0) -> datetime:
    return session_close(session) + timedelta(hours=hours)


def _bar(
    ticker: str,
    session: date,
    price: str = "100",
    *,
    open_: str | None = None,
    close: str | None = None,
    fetched_at: datetime | None = None,
    source: str = "alpaca-sip-1d-raw",
) -> MarketBar:
    o = Decimal(open_ if open_ is not None else price)
    c = Decimal(close if close is not None else price)
    return MarketBar(
        ticker=ticker,
        session=session,
        open=o,
        high=max(o, c) + Decimal("1"),
        low=min(o, c) - Decimal("1"),
        close=c,
        source=source,
        fetched_at=fetched_at or _at(session),
        adjusted=False,
    )


def _benchmarks(
    session: date,
    *,
    fetched_at: datetime | None = None,
    symbols: tuple[str, ...] = ("SPY", "BIL"),
) -> dict[tuple[str, date], AdjustedClose]:
    prior = previous_session(session)
    stamp = fetched_at or _at(session)
    return {
        (sym, session): AdjustedClose(
            sym, session, Decimal("100"), "fixture-adjusted", stamp, prior, Decimal("100")
        )
        for sym in symbols
    }


def _cfg(
    *,
    capital: float = 10000.0,
    bar_max_age_hours: int | None = None,
    max_open_chase_pct: float = 0.05,
    cooldown_days: int = 0,
    max_position_pct: float = 1.0,
    min_position_value: float = 1.0,
    slippage_bps: str = "0",
    long_only: bool = False,
) -> dict:
    policy_dict = DEFAULT_GENERATION_CONFIG.portfolio_policy.to_dict()
    policy_dict["max_open_chase_pct"] = max_open_chase_pct
    paper_ledger: dict[str, object] = {
        "pricing_version": "raw-alpaca-sip-v1",
        "slippage_bps": slippage_bps,
        "margin_financing_rate": "0",
        "benchmark_symbols": ["SPY", "BIL"],
    }
    if bar_max_age_hours is not None:
        paper_ledger["bar_max_age_hours"] = bar_max_age_hours
    return {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": capital,
            "portfolio_policy": policy_dict,
            "risk_discipline": {"reentry_cooldown_days": cooldown_days},
            "risk_gate": {
                "long_only": long_only,
                "min_position_value": min_position_value,
                "max_position_pct": max_position_pct,
                "max_positions": 8,
                "per_strategy_max": 8,
            },
            "short_selling": {"borrow_cost_reject_above": "0.05"},
            "paper_ledger": paper_ledger,
        },
    }


def _record_signal(
    ledger: PortfolioLedger,
    signal_id: str,
    ticker: str,
    ref_session: date,
    *,
    ref_close: str = "100",
    direction: str = "long",
    strategy: str = "earnings_call",
    epoch_id: str = "epoch",
    event_key: str | None = None,
) -> SignalRecord:
    stamp = session_close(ref_session)
    sig = SignalRecord(
        signal_id=signal_id,
        epoch_id=epoch_id,
        policy_id="policy",
        event_key=event_key or f"ev-{signal_id}",
        strategy=strategy,
        ticker=ticker,
        direction=direction,
        event_at=stamp,
        observed_at=stamp,
        reference_session=ref_session,
        reference_close=Decimal(ref_close),
        decision_at=stamp,
        evidence_hash=f"hash-{signal_id}",
    )
    ledger.record_signal(sig)
    return sig


def _stage_entry(
    ledger: PortfolioLedger,
    key: str,
    ticker: str,
    side: str,
    qty: int,
    ref_session: date,
    due_session: date,
    *,
    ref_close: str = "100",
    strategy: str = "earnings_call",
    meta: dict[str, object] | None = None,
) -> OrderIntent:
    sig = _record_signal(
        ledger,
        f"sig-{key}",
        ticker,
        ref_session,
        ref_close=ref_close,
        direction="short" if side == "short" else "long",
        strategy=strategy,
    )
    intent = OrderIntent(
        intent_id=f"int-{key}",
        signal_ids=(sig.signal_id,),
        cohort_id=ledger.cohort_id,
        side=side,
        requested_qty=qty,
        created_at=sig.decision_at,
        eligible_session=due_session,
        price_rule="next_session_open",
        status="pending",
        stop_price=None,
        external_order_id=None,
    )
    ledger.stage_intent(intent, meta=meta)
    return intent


def _seed_lot(
    ledger: PortfolioLedger,
    key: str,
    ticker: str,
    side: str,
    qty: int,
    *,
    price: str = "100",
    ref_session: date = THU,
    opened_session: date = FRI,
    meta: dict[str, object] | None = None,
    mark: bool = True,
) -> tuple[OrderIntent, str]:
    intent = _stage_entry(
        ledger,
        key,
        ticker,
        side,
        qty,
        ref_session,
        opened_session,
        ref_close=price,
        meta=meta,
    )
    px = Decimal(price)
    fill = Fill(
        fill_id=f"fill-{key}",
        intent_id=intent.intent_id,
        side=side,
        session=opened_session,
        effective_at=session_open(opened_session),
        processed_at=_at(opened_session),
        reference_price=px,
        fill_price=px,
        quantity=qty,
        slippage=Decimal("0"),
        commission=Decimal("0"),
        other_fees=Decimal("0"),
    )
    ledger.apply_fill(
        intent,
        fill,
        borrow_rate=Decimal("0.01") if side == "short" else None,
    )
    if mark:
        ledger.record_marks(
            opened_session,
            {ticker: _bar(ticker, opened_session, price=price)},
            _at(opened_session),
            persist_all=True,
        )
    row = ledger.connection.execute(
        "SELECT lot_id FROM lots WHERE fill_id = ?", (fill.fill_id,)
    ).fetchone()
    assert row is not None
    return intent, str(row["lot_id"])


def _bundle(
    session: date,
    bars: dict[str, MarketBar],
    actions: tuple[CorporateAction, ...] = (),
    *,
    fetched_at: datetime | None = None,
    payment_actions: tuple[CorporateAction, ...] = (),
) -> SessionInputBundle:
    return SessionInputBundle(
        session=session,
        tickers=tuple(sorted(bars)),
        bars={(ticker, session): bar for ticker, bar in bars.items()},
        actions=actions,
        benchmarks=_benchmarks(session, fetched_at=fetched_at),
        payment_actions=payment_actions,
    )


class _SimpleSource:
    def __init__(
        self,
        bars: dict[tuple[str, date], MarketBar] | None = None,
        actions: list[CorporateAction] | None = None,
        benchmarks: dict[tuple[str, date], AdjustedClose] | None = None,
        *,
        enrich_fn=None,
    ) -> None:
        self.bars = dict(bars or {})
        self.actions = list(actions or [])
        self.benchmarks = dict(benchmarks or {})
        self.action_calls: list[tuple[tuple[str, ...], date]] = []
        self._enrich_fn = enrich_fn

    def get_daily_bars(
        self, tickers: list[str], start: date, end: date, adjusted: bool = False
    ) -> dict[tuple[str, date], MarketBar]:
        assert not adjusted
        return {
            key: val
            for key, val in self.bars.items()
            if key[0] in tickers and start <= key[1] <= end
        }

    def get_corporate_actions(
        self, tickers: list[str], session: date
    ) -> list[CorporateAction]:
        self.action_calls.append((tuple(sorted(tickers)), session))
        return [
            a
            for a in self.actions
            if a.ticker in tickers and a.session == session
        ]

    def get_total_return_closes(
        self, symbols: list[str], start: date, end: date
    ) -> dict[tuple[str, date], AdjustedClose]:
        out: dict[tuple[str, date], AdjustedClose] = {}
        for sym in symbols:
            cur = self.benchmarks.get((sym, end))
            if cur is not None:
                out[(sym, end)] = cur
                out[(sym, start)] = replace(
                    cur, session=start, close=cur.previous_close or cur.close
                )
        return out

    def enrich_dividend_payment_terms(self, actions):
        if self._enrich_fn is not None:
            return self._enrich_fn(actions)
        return list(actions)


# ---------------------------------------------------------------------------
# Bug #2 (P0): Catch-up / post-midnight ET dividend payment-term enrichment
# ---------------------------------------------------------------------------


def _alpaca_div_payload(ex_date: date, payable_date: date, rate: float = 1.0) -> dict:
    return {
        "corporate_actions": {
            "cash_dividends": [
                {
                    "id": "alpaca-div-1",
                    "symbol": "AAPL",
                    "ex_date": ex_date.isoformat(),
                    "payable_date": payable_date.isoformat(),
                    "rate": rate,
                    "currency": "USD",
                }
            ]
        },
        "next_page_token": None,
    }


def test_bug2_get_corporate_actions_skips_enrichment_on_catchup_and_post_midnight_et(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    frame = pd.DataFrame(
        {"Dividends": [1.0], "Stock Splits": [0.0]},
        index=pd.to_datetime([DEC_24]),
    )
    payload = _alpaca_div_payload(DEC_24, DEC_28)

    # 1) Catch-up run on Dec 28 for Dec 24 session: skip enrichment without HTTP call.
    catchup_now = datetime(2026, 12, 28, 17, 0, tzinfo=ET).astimezone(UTC)
    fetcher = MagicMock(return_value=payload)
    src = YahooActionsBenchmarksSource(now=lambda: catchup_now, payment_terms_fetcher=fetcher)
    with patch.object(src, "_raw_frame", return_value=(frame, catchup_now)):
        actions = src.get_corporate_actions(["AAPL"], DEC_24)
    assert len(actions) == 1
    assert actions[0].payment_date is None
    assert actions[0].payment_observed_at is None
    assert actions[0].payment_source == ""
    assert actions[0].payment_reference == ""
    assert fetcher.call_count == 0

    # End-to-end P0 on Dec 24 caught up on Dec 28 accrues cleanly without quarantine.
    ledger = PortfolioLedger(tmp_path / "catchup.db", COHORT, Decimal("10000"))
    try:
        dec_23 = previous_session(DEC_24)
        dec_22 = previous_session(dec_23)
        _seed_lot(ledger, "aapl", "AAPL", "buy", 10, ref_session=dec_22, opened_session=dec_23)
        bar = _bar("AAPL", DEC_24, price="99", fetched_at=catchup_now)
        res = SessionExecutor(ledger, _cfg()).execute_open_and_mark(
            DEC_24,
            "epoch",
            _bundle(DEC_24, {"AAPL": bar}, tuple(actions), fetched_at=catchup_now),
            {},
            catchup_now,
        )
        assert res.valid, res.invalid_reason
        assert res.snapshot is not None
        assert res.snapshot.dividend_receivable == Decimal("10")
        assert ledger.connection.execute("SELECT COUNT(*) FROM ticker_quarantines").fetchone()[0] == 0
    finally:
        ledger.close()

    # 2) Post-midnight ET (00:01 ET on Dec 25): skip enrichment.
    post_midnight_et = datetime(2026, 12, 25, 0, 1, tzinfo=ET).astimezone(UTC)
    fetcher_pm = MagicMock(return_value=payload)
    src_pm = YahooActionsBenchmarksSource(now=lambda: post_midnight_et, payment_terms_fetcher=fetcher_pm)
    with patch.object(src_pm, "_raw_frame", return_value=(frame, post_midnight_et)):
        act_pm = src_pm.get_corporate_actions(["AAPL"], DEC_24)[0]
    assert act_pm.payment_date is None
    assert act_pm.payment_observed_at is None
    assert fetcher_pm.call_count == 0

    # 3) Same ET day after UTC midnight (20:00 ET on Dec 24 == 01:00Z on Dec 25): MUST enrich.
    same_et_after_utc_midnight = datetime(2026, 12, 24, 20, 0, tzinfo=ET).astimezone(UTC)
    assert same_et_after_utc_midnight.date() == date(2026, 12, 25)
    fetcher_ok = MagicMock(return_value=payload)
    src_ok = YahooActionsBenchmarksSource(
        now=lambda: same_et_after_utc_midnight, payment_terms_fetcher=fetcher_ok
    )
    with patch.object(src_ok, "_raw_frame", return_value=(frame, same_et_after_utc_midnight)):
        act_ok = src_ok.get_corporate_actions(["AAPL"], DEC_24)[0]
    assert act_ok.payment_date == DEC_28
    assert act_ok.payment_observed_at == same_et_after_utc_midnight
    assert fetcher_ok.call_count == 1

    # 4) Clock crosses midnight ET mid-HTTP-call: post-fetch guard drops payment terms.
    ticks = iter(
        [
            datetime(2026, 12, 24, 23, 59, 59, tzinfo=ET).astimezone(UTC),
            datetime(2026, 12, 25, 0, 0, 1, tzinfo=ET).astimezone(UTC),
        ]
    )
    fetcher_roll = MagicMock(return_value=payload)
    src_roll = YahooActionsBenchmarksSource(
        now=lambda: next(ticks), payment_terms_fetcher=fetcher_roll
    )
    raw_stamp = datetime(2026, 12, 24, 23, 59, 58, tzinfo=ET).astimezone(UTC)
    with patch.object(src_roll, "_raw_frame", return_value=(frame, raw_stamp)):
        act_roll = src_roll.get_corporate_actions(["AAPL"], DEC_24)[0]
    assert fetcher_roll.call_count == 1
    assert act_roll.payment_date is None
    assert act_roll.payment_observed_at is None


def test_bug2_pending_dividend_refresh_skips_late_observation_and_preserves_backdate_guard(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    wed = next_session(TUE)
    thu_next = next_session(wed)

    ledger = PortfolioLedger(tmp_path / "refresh.db", COHORT, Decimal("10000"))
    try:
        _seed_lot(ledger, "aapl", "AAPL", "buy", 10)
        ex_div = CorporateAction(
            "div-mon", "AAPL", MON, "cash_dividend", None, Decimal("1"), "yfinance", _at(MON), True
        )
        ex = SessionExecutor(ledger, _cfg())
        r1 = ex.execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "99")}, (ex_div,)), {}, _at(MON)
        )
        assert r1.valid, r1.invalid_reason
        pending = ledger.pending_dividend_actions()
        assert len(pending) == 1

        # Catch-up run for TUE executed on WED via AlpacaSIPPriceSource wrapping YahooActionsBenchmarksSource.
        fetcher = MagicMock(return_value=_alpaca_div_payload(MON, TUE))
        yahoo = YahooActionsBenchmarksSource(now=lambda: _at(wed), payment_terms_fetcher=fetcher)
        sip_wrapper = AlpacaSIPPriceSource(actions_source=yahoo, now=lambda: _at(wed))
        assert sip_wrapper.enrich_dividend_payment_terms(pending, session=TUE) == list(pending)
        assert fetcher.call_count == 0

        # Catch-up run for TUE executed on WED via 1-arg enrich adapter stamping WED observation.
        late_source = _SimpleSource(
            bars={("AAPL", TUE): _bar("AAPL", TUE, "99", fetched_at=_at(wed))},
            benchmarks=_benchmarks(TUE, fetched_at=_at(wed)),
            enrich_fn=lambda acts: [
                replace(
                    a,
                    payment_date=TUE,
                    payment_source="alpaca-corporate-actions-v1",
                    payment_reference="ref-1",
                    payment_observed_at=_at(wed),
                )
                for a in acts
            ],
        )
        r2 = ex.execute_open_and_mark(TUE, "epoch", late_source, {}, _at(wed))
        assert r2.valid, r2.invalid_reason
        assert len(ledger.pending_dividend_actions()) == 1
        assert ledger.connection.execute("SELECT COUNT(*) FROM ticker_quarantines").fetchone()[0] == 0

        # Same-day run on WED enriches cleanly, then THU settles cash once.
        live_source = _SimpleSource(
            bars={("AAPL", wed): _bar("AAPL", wed, "99", fetched_at=_at(wed))},
            benchmarks=_benchmarks(wed, fetched_at=_at(wed)),
            enrich_fn=lambda acts: [
                replace(
                    a,
                    payment_date=TUE,
                    payment_source="alpaca-corporate-actions-v1",
                    payment_reference="ref-1",
                    payment_observed_at=_at(wed),
                )
                for a in acts
            ],
        )
        r3 = ex.execute_open_and_mark(wed, "epoch", live_source, {}, _at(wed))
        assert r3.valid, r3.invalid_reason
        assert ledger.pending_dividend_actions() == ()

        r4 = ex.execute_open_and_mark(
            thu_next, "epoch", _bundle(thu_next, {"AAPL": _bar("AAPL", thu_next, "99")}), {}, _at(thu_next)
        )
        assert r4.valid and r4.snapshot is not None
        assert r4.snapshot.dividend_cash == Decimal("10")
        assert r4.snapshot.dividend_receivable == Decimal("0")

        # Direct backdate guard in corporate_actions.py:350 remains strictly enforced.
        backdated = replace(
            ex_div,
            action_id="div-backdate-check",
            payment_date=TUE,
            payment_source="alpaca-corporate-actions-v1",
            payment_reference="ref-bad",
            payment_observed_at=_at(wed),
        )
        errs = ledger.corporate_action_batch_errors(TUE, (backdated,), _at(wed), allow_prior=True)
        assert any("invalid dividend payment observation" in e for e in errs)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Bug #3 (P1): Candidate sector preserved during T+1 open execution
# ---------------------------------------------------------------------------


def test_bug3_current_intent_policy_context_injects_candidate_sector(tmp_path: Path) -> None:
    profile = replace(
        SIZE_PROFILES["5k"],
        total_capital=10000,
        max_position_pct=0.25,
        sector_concentration_cap=0.25,
        cash_reserve_pct=0.0,
        max_strategy_exposure_pct=1.0,
        max_event_cluster_exposure_pct=1.0,
    )
    ledger = PortfolioLedger(tmp_path / "sec_ctx.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg(), size_profile=profile)
        tech_intent = _stage_entry(
            ledger, "tech", "AAPL", "buy", 10, FRI, MON, meta={"sector": "Technology"}
        )
        etf_intent = _stage_entry(ledger, "etf", "GLD", "buy", 10, FRI, MON, meta={})
        prices = {"AAPL": Decimal("100"), "GLD": Decimal("100")}

        # Both with and without candidate_ticker explicit kwarg:
        ctx_explicit = ex._current_intent_policy_context(
            MON, tech_intent.intent_id, prices, {}, candidate_ticker="AAPL"
        )
        assert ctx_explicit.sectors["AAPL"] == "Technology"

        ctx_inferred = ex._current_intent_policy_context(
            MON, tech_intent.intent_id, prices, {}
        )
        assert ctx_inferred.sectors["AAPL"] == "Technology"

        ctx_etf = ex._current_intent_policy_context(
            MON, etf_intent.intent_id, prices, {}, candidate_ticker="GLD"
        )
        assert ctx_etf.sectors["GLD"] == "Unknown"

        # Known baseline sector is preserved when staged meta falls back to "Unknown".
        assert ex.portfolio_policy_config is not None
        baseline = PortfolioRiskContext(
            portfolio_value=10000.0,
            cash=10000.0,
            positions=(),
            pending_positions=(),
            sectors={"GLD": "Commodities"},
            annualized_volatility={},
            earnings_dates={},
            short_interest={},
            borrow_available={},
            margin_used=0.0,
            consumed_event_keys=frozenset(),
            config=ex.portfolio_policy_config,
        )
        ctx_preserved = ex._current_intent_policy_context(
            MON, etf_intent.intent_id, prices, {}, baseline, candidate_ticker="GLD"
        )
        assert ctx_preserved.sectors["GLD"] == "Commodities"
    finally:
        ledger.close()


def test_bug3_t1_open_execution_separates_equity_from_unknown_etf_and_caps_same_sector(
    tmp_path: Path,
) -> None:
    profile = replace(
        SIZE_PROFILES["50k"],
        total_capital=10000,
        max_positions=8,
        max_position_pct=0.25,
        sector_concentration_cap=0.25,
        max_strategy_exposure_pct=1.0,
        max_event_cluster_exposure_pct=1.0,
        max_position_risk_contribution_pct=1.0,
        max_short_exposure_pct=0.50,
        max_single_short_pct=0.25,
        max_correlated_shorts=1,
        cash_reserve_pct=0.0,
        margin_cash_buffer_pct=0.0,
    )
    # Part A: Held "Unknown" ETF at 24% must NOT block a 20% Technology equity at T+1 open.
    l1 = PortfolioLedger(tmp_path / "etf_vs_tech.db", COHORT, Decimal("10000"))
    try:
        _seed_lot(l1, "gld", "GLD", "buy", 24, price="100", meta={})
        aapl = _stage_entry(
            l1,
            "aapl",
            "AAPL",
            "buy",
            20,
            FRI,
            MON,
            meta={
                "sector": "Technology",
                "annualized_volatility": {"GLD": 0.15, "AAPL": 0.15},
            },
        )
        res = SessionExecutor(l1, _cfg(), size_profile=profile).execute_open_and_mark(
            MON,
            "epoch",
            _bundle(MON, {"GLD": _bar("GLD", MON, "100"), "AAPL": _bar("AAPL", MON, "100")}),
            {},
            _at(MON),
        )
        assert res.valid, res.invalid_reason
        assert l1.intent(aapl.intent_id).status == "filled"
        assert l1.read_fills(MON, MON)[0].quantity == 20
    finally:
        l1.close()

    # Part B: Held Technology equity (20%) + staged Technology equity (10% = 30% > 25% cap)
    # MUST enforce the Technology sector cap (cannot bypass as "Unknown").
    l2 = PortfolioLedger(tmp_path / "same_sector.db", COHORT, Decimal("10000"))
    try:
        _seed_lot(l2, "msft", "MSFT", "buy", 20, price="100", meta={"sector": "Technology"})
        aapl = _stage_entry(
            l2,
            "aapl",
            "AAPL",
            "buy",
            10,
            FRI,
            MON,
            meta={
                "sector": "Technology",
                "annualized_volatility": {"MSFT": 0.15, "AAPL": 0.15},
            },
        )
        res = SessionExecutor(l2, _cfg(), size_profile=profile).execute_open_and_mark(
            MON,
            "epoch",
            _bundle(MON, {"MSFT": _bar("MSFT", MON, "100"), "AAPL": _bar("AAPL", MON, "100")}),
            {},
            _at(MON),
        )
        assert res.valid, res.invalid_reason
        assert l2.intent(aapl.intent_id).status == "rejected"
        reason_b = l2.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (aapl.intent_id,)
        ).fetchone()[0]
        assert "sector" in reason_b
    finally:
        l2.close()

    # Part C: Held Technology short triggers max_correlated_shorts=1 against another Technology short.
    l3 = PortfolioLedger(tmp_path / "corr_short.db", COHORT, Decimal("10000"))
    try:
        _seed_lot(l3, "msft_s", "MSFT", "short", 10, price="100", meta={"sector": "Technology"})
        aapl_s = _stage_entry(
            l3,
            "aapl_s",
            "AAPL",
            "short",
            5,
            FRI,
            MON,
            meta={
                "sector": "Technology",
                "annualized_volatility": {"MSFT": 0.15, "AAPL": 0.15},
            },
        )
        res = SessionExecutor(l3, _cfg(), size_profile=profile).execute_open_and_mark(
            MON,
            "epoch",
            _bundle(MON, {"MSFT": _bar("MSFT", MON, "100"), "AAPL": _bar("AAPL", MON, "100")}),
            {"MSFT": Decimal("0.01"), "AAPL": Decimal("0.01")},
            _at(MON),
        )
        assert res.valid, res.invalid_reason
        assert l3.intent(aapl_s.intent_id).status == "rejected"
        reason_c = l3.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (aapl_s.intent_id,)
        ).fetchone()[0]
        assert "correlated_short" in reason_c
    finally:
        l3.close()


# ---------------------------------------------------------------------------
# Bug #4 (P1): record_due_outcomes corporate action coverage for unheld/exited
# ---------------------------------------------------------------------------


def _session_chain(start: date, count: int) -> list[date]:
    days = [start]
    for _ in range(count - 1):
        days.append(next_session(days[-1]))
    return days


def test_bug4_record_due_outcomes_fetches_actions_for_unheld_and_exited_signals(
    tmp_path: Path,
) -> None:
    days = _session_chain(FRI, 6)  # days[0]=FRI ref, days[1]=MON entry, days[5]=5d exit
    ledger = PortfolioLedger(tmp_path / "outcomes.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg())
        # Unheld long signal experiencing a 10:1 split on days[3] (100 -> 10.50 => +5% gross return).
        _record_signal(ledger, "sig-split", "SPLT", days[0], ref_close="100", direction="long")
        # Unheld short signal experiencing a $2 cash dividend on days[4] (100 -> 98 => 0% total return).
        _record_signal(ledger, "sig-div", "DIVS", days[0], ref_close="100", direction="short")
        # Held & early-exited long signal: opened days[1], exited days[2], 2:1 split on days[4], exit close $55 => +10%.
        exit_entry, exit_lot = _seed_lot(
            ledger, "exited", "EXIT", "buy", 10, price="100", ref_session=days[0], opened_session=days[1]
        )
        ledger.record_session_complete(days[1], _at(days[1]))
        exit_intent = OrderIntent(
            "int-exit-close",
            exit_entry.signal_ids,
            COHORT,
            "sell",
            10,
            session_close(days[1]),
            days[2],
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_exit_intent(exit_intent, ((exit_lot, 10),))
        ledger.apply_fill(
            exit_intent,
            Fill(
                "fill-exit-close",
                exit_intent.intent_id,
                "sell",
                days[2],
                session_open(days[2]),
                _at(days[2]),
                Decimal("100"),
                Decimal("100"),
                10,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        ledger.record_session_complete(days[2], _at(days[2]))

        bars = {
            ("SPLT", days[1]): _bar("SPLT", days[1], open_="100", close="100"),
            ("SPLT", days[5]): _bar("SPLT", days[5], open_="10.50", close="10.50"),
            ("DIVS", days[1]): _bar("DIVS", days[1], open_="100", close="100"),
            ("DIVS", days[5]): _bar("DIVS", days[5], open_="98", close="98"),
            ("EXIT", days[5]): _bar("EXIT", days[5], open_="55", close="55"),
        }
        actions = [
            CorporateAction(
                "act-splt-10x", "SPLT", days[3], "split", Decimal("10"), None, "yfinance", _at(days[3]), True
            ),
            CorporateAction(
                "act-divs-2", "DIVS", days[4], "cash_dividend", None, Decimal("2"), "yfinance", _at(days[4]), True
            ),
            CorporateAction(
                "act-exit-2x", "EXIT", days[4], "split", Decimal("2"), None, "yfinance", _at(days[4]), True
            ),
        ]
        source = _SimpleSource(bars=bars, actions=actions)
        actions_cache: dict[tuple[str, date], tuple[CorporateAction, ...] | None] = {}
        written = ex.record_due_outcomes(
            days[5],
            "epoch",
            {},
            price_source=source,
            fetched_actions_cache=actions_cache,
        )
        assert written == 3
        by_sig = {o.signal_id: o for o in ex.metric_store.read_outcomes("epoch")}
        assert by_sig["sig-split"].status == "valid"
        assert by_sig["sig-split"].raw_return == Decimal("0.05")
        assert by_sig["sig-div"].status == "valid"
        assert by_sig["sig-div"].signed_return == Decimal("0")
        assert by_sig["sig-exited"].status == "valid"
        assert by_sig["sig-exited"].raw_return == Decimal("0.10")
        # EXIT was held entering days[2] with a valid completed session_run -> skipped redundant fetch on days[2].
        assert (("EXIT",), days[2]) not in source.action_calls
        assert (("EXIT",), days[4]) in source.action_calls

        # Replay with price_source=None performs zero fetches.
        before = len(source.action_calls)
        ex.record_due_outcomes(days[5], "epoch", {}, preserve_existing_valid=True, price_source=None)
        assert len(source.action_calls) == before
    finally:
        ledger.close()


def test_bug4_action_fetch_failures_and_pre_close_mark_invalid_while_db_errors_reraise(
    tmp_path: Path,
) -> None:
    days = _session_chain(FRI, 6)
    ledger = PortfolioLedger(tmp_path / "outcomes_err.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg())
        # Held healthy ticker AAPL across entire window.
        _seed_lot(ledger, "aapl", "AAPL", "buy", 10, price="100", ref_session=days[0], opened_session=days[1])
        ledger.record_session_complete(days[1], _at(days[1]))
        for d in days[2:]:
            ledger.record_marks(d, {"AAPL": _bar("AAPL", d, "105")}, _at(d), persist_all=True)
            ledger.record_session_complete(d, _at(d))

        # Unheld ticker whose intermediate action fetch raises.
        _record_signal(ledger, "sig-fail", "FAIL", days[0])
        # Unheld ticker whose fetched action is pre-close.
        _record_signal(ledger, "sig-pre", "PREC", days[0])
        # Unheld ticker whose fetched action conflicts with persisted action economics.
        _record_signal(ledger, "sig-conf", "CONF", days[0])
        persisted_conf = CorporateAction(
            "conf-act", "CONF", days[2], "split", Decimal("2"), None, "yfinance", _at(days[2]), True
        )
        ledger.apply_corporate_actions(days[2], [persisted_conf], _at(days[2]))

        class _FaultySource(_SimpleSource):
            def get_corporate_actions(self, tickers: list[str], session: date):
                if "FAIL" in tickers and session == days[3]:
                    raise CorporateActionValidationError("provider outage")
                if "PREC" in tickers and session == days[2]:
                    return [
                        CorporateAction(
                            "pre-act",
                            "PREC",
                            days[2],
                            "split",
                            Decimal("2"),
                            None,
                            "yfinance",
                            session_close(days[2]) - timedelta(minutes=1),
                            True,
                        )
                    ]
                if "CONF" in tickers and session == days[2]:
                    return [replace(persisted_conf, ratio=Decimal("3"))]
                return []

        source = _FaultySource(
            bars={
                ("FAIL", days[1]): _bar("FAIL", days[1], "100"),
                ("FAIL", days[5]): _bar("FAIL", days[5], "50"),
                ("PREC", days[1]): _bar("PREC", days[1], "100"),
                ("PREC", days[5]): _bar("PREC", days[5], "50"),
                ("CONF", days[1]): _bar("CONF", days[1], "100"),
                ("CONF", days[5]): _bar("CONF", days[5], "50"),
            }
        )
        ex.record_due_outcomes(days[5], "epoch", {}, price_source=source)
        by_sig = {o.signal_id: o for o in ex.metric_store.read_outcomes("epoch")}
        assert by_sig["sig-aapl"].status == "valid"
        assert by_sig["sig-fail"].status == "invalid"
        assert by_sig["sig-fail"].invalid_reason == "unavailable_actions:CorporateActionValidationError"
        assert by_sig["sig-fail"].raw_return is None
        assert by_sig["sig-pre"].status == "invalid"
        assert by_sig["sig-pre"].invalid_reason == "unavailable_actions:pre_close"
        assert by_sig["sig-conf"].status == "invalid"
        assert by_sig["sig-conf"].invalid_reason == "conflicting_corporate_action"

        # Internal DB errors outside the provider fetch boundary MUST still propagate.
        with (
            patch.object(
                ex, "_has_verified_held_action_coverage", side_effect=sqlite3.OperationalError("db locked")
            ),
            pytest.raises(sqlite3.OperationalError, match="db locked"),
        ):
            ex.record_due_outcomes(days[5], "epoch", {}, price_source=source)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Bug #5 (P1): Overnight split adjustment on pending buy/short entry intents
# ---------------------------------------------------------------------------


def test_bug5_overnight_forward_splits_adjust_pending_buy_qty_and_chase_gate(
    tmp_path: Path,
) -> None:
    # 2:1 forward split: 10 @ $100 -> 20 @ $50 (full $1,000 notional, 0% gap).
    l1 = PortfolioLedger(tmp_path / "fwd2.db", COHORT, Decimal("10000"))
    try:
        buy = _stage_entry(l1, "buy", "AAPL", "buy", 10, FRI, MON, ref_close="100")
        split = CorporateAction("sp-2x", "AAPL", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l1, _cfg(min_position_value=500)).execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "50")}, (split,)), {}, _at(MON)
        )
        assert res.valid, res.invalid_reason
        fills = l1.read_fills(MON, MON)
        assert len(fills) == 1
        assert fills[0].quantity == 20
        assert fills[0].fill_price == Decimal("50")
        assert l1.intent_meta(buy.intent_id)["split_adjustment_ratio"] == "2"
        assert Decimal(str(l1.intent_meta(buy.intent_id)["signal_ref_close"])) == Decimal("50")
    finally:
        l1.close()

    # 2:1 forward split + genuine +10% post-split gap ($55 vs $50 adj ref) -> REJECTED by max_open_chase_pct!
    l2 = PortfolioLedger(tmp_path / "fwd2_gap.db", COHORT, Decimal("10000"))
    try:
        buy = _stage_entry(l2, "buy", "AAPL", "buy", 10, FRI, MON, ref_close="100")
        split = CorporateAction("sp-2x", "AAPL", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l2, _cfg(max_open_chase_pct=0.05)).execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "55")}, (split,)), {}, _at(MON)
        )
        assert res.valid, res.invalid_reason
        assert l2.intent(buy.intent_id).status == "rejected"
        reason = l2.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?", (buy.intent_id,)
        ).fetchone()[0]
        assert "max_open_chase_pct" in reason
    finally:
        l2.close()

    # 10:1 forward split: 10 @ $100 -> 100 @ $10 (clears min_position_value=$500 instead of $100 rejection).
    l3 = PortfolioLedger(tmp_path / "fwd10.db", COHORT, Decimal("10000"))
    try:
        _stage_entry(l3, "buy", "AAPL", "buy", 10, FRI, MON, ref_close="100")
        split = CorporateAction("sp-10x", "AAPL", MON, "split", Decimal("10"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l3, _cfg(min_position_value=500)).execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "10")}, (split,)), {}, _at(MON)
        )
        assert res.valid, res.invalid_reason
        assert l3.read_fills(MON, MON)[0].quantity == 100
    finally:
        l3.close()


def test_bug5_overnight_reverse_split_adjusts_pending_buy_and_short(tmp_path: Path) -> None:
    # 1:2 reverse split on buy: 10 @ $100 -> 5 @ $200 (NO false +100% max_open_chase_pct rejection).
    l_buy = PortfolioLedger(tmp_path / "rev_buy.db", COHORT, Decimal("10000"))
    try:
        _stage_entry(l_buy, "buy", "AAPL", "buy", 10, FRI, MON, ref_close="100")
        rev = CorporateAction("sp-rev", "AAPL", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l_buy, _cfg(max_open_chase_pct=0.05)).execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "200")}, (rev,)), {}, _at(MON)
        )
        assert res.valid, res.invalid_reason
        fills = l_buy.read_fills(MON, MON)
        assert len(fills) == 1 and fills[0].quantity == 5 and fills[0].fill_price == Decimal("200")
    finally:
        l_buy.close()

    # 1:2 reverse split on short: 10 @ $100 -> 5 @ $200 ($1,000, NOT 2x oversized $2,000).
    l_short = PortfolioLedger(tmp_path / "rev_short.db", COHORT, Decimal("10000"))
    try:
        _stage_entry(l_short, "short", "AAPL", "short", 10, FRI, MON, ref_close="100")
        rev = CorporateAction("sp-rev", "AAPL", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l_short, _cfg(max_open_chase_pct=0.05)).execute_open_and_mark(
            MON,
            "epoch",
            _bundle(MON, {"AAPL": _bar("AAPL", MON, "200")}, (rev,)),
            {"AAPL": Decimal("0.01")},
            _at(MON),
        )
        assert res.valid, res.invalid_reason
        fills = l_short.read_fills(MON, MON)
        assert len(fills) == 1 and fills[0].quantity == 5 and fills[0].fill_price == Decimal("200")
    finally:
        l_short.close()

    # 1:2 reverse split on short with genuine -10% adverse gap ($180 vs $200) -> REJECTED!
    l_short_gap = PortfolioLedger(tmp_path / "rev_short_gap.db", COHORT, Decimal("10000"))
    try:
        s_int = _stage_entry(l_short_gap, "short", "AAPL", "short", 10, FRI, MON, ref_close="100")
        rev = CorporateAction("sp-rev", "AAPL", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(l_short_gap, _cfg(max_open_chase_pct=0.05)).execute_open_and_mark(
            MON,
            "epoch",
            _bundle(MON, {"AAPL": _bar("AAPL", MON, "180")}, (rev,)),
            {"AAPL": Decimal("0.01")},
            _at(MON),
        )
        assert res.valid, res.invalid_reason
        assert l_short_gap.intent(s_int.intent_id).status == "rejected"
        short_gap_reason = l_short_gap.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?",
            (s_int.intent_id,),
        ).fetchone()[0]
        assert "max_open_chase_pct" in short_gap_reason
    finally:
        l_short_gap.close()


def test_bug5_exact_decimal_rounding_zero_share_rejection_chained_and_projection(
    tmp_path: Path,
) -> None:
    ledger = PortfolioLedger(tmp_path / "round.db", COHORT, Decimal("50000"))
    try:
        odd = _stage_entry(ledger, "odd", "ODD", "buy", 5, FRI, MON, ref_close="100")
        one = _stage_entry(ledger, "one", "ONE", "buy", 1, FRI, MON, ref_close="100")
        exact = _stage_entry(ledger, "exact", "EXA", "buy", 100, FRI, MON, ref_close="100")
        chain = _stage_entry(ledger, "chain", "CHN", "buy", 10, FRI, TUE, ref_close="100")
        post = _stage_entry(ledger, "post", "ODD", "buy", 5, MON, TUE, ref_close="200")

        actions = [
            CorporateAction("sp-odd", "ODD", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True),
            CorporateAction("sp-one", "ONE", MON, "split", Decimal("0.5"), None, "yfinance", _at(MON), True),
            CorporateAction("sp-exa", "EXA", MON, "split", Decimal("1.15"), None, "yfinance", _at(MON), True),
            CorporateAction("sp-ch1", "CHN", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True),
            CorporateAction("sp-ch2", "CHN", MON, "split", Decimal("3"), None, "yfinance", _at(MON), True),
        ]
        events = ledger.apply_corporate_actions(MON, actions, _at(MON))
        assert events and all(not e.flagged for e in events)

        # Odd 5 * 0.5 = 2.5 -> floor 2 (no batch failure).
        assert ledger.intent(odd.intent_id).requested_qty == 2
        # Post-split staged entry (reference_session == MON == action.session) is untouched!
        assert ledger.intent(post.intent_id).requested_qty == 5
        # 100 * Decimal("1.15") == 115 exact (no float64 114 truncation).
        assert ledger.intent(exact.intent_id).requested_qty == 115
        # 1 * 0.5 -> floor 0 -> rejected cleanly while preserving positive stored requested_qty.
        one_stored = ledger.intent(one.intent_id)
        assert one_stored is not None
        assert one_stored.status == "rejected"
        assert one_stored.requested_qty == 1
        adj_row = ledger.connection.execute(
            "SELECT original_qty, adjusted_qty FROM intent_action_adjustments WHERE intent_id = ?",
            (one.intent_id,),
        ).fetchone()
        assert tuple(adj_row) == (1, 0)
        # Replaying pre-split stage_intent and apply_corporate_actions are both idempotent.
        ledger.stage_intent(odd)
        ledger.stage_intent(one)
        assert ledger.apply_corporate_actions(MON, actions, _at(MON)) == []

        # Chained 2:1 + 3:1 -> 10 * 6 = 60, split_adjustment_ratio = 6, policy projection coherent.
        assert ledger.intent(chain.intent_id).requested_qty == 60
        proj = {
            row["intent_id"]: row
            for row in ledger.policy_pending_entry_projection()
        }
        chn_proj = proj[chain.intent_id]
        assert chn_proj["quantity"] == 60
        assert chn_proj["reference_close"] == Decimal("100") / Decimal("6")
        assert abs(chn_proj["marked_value"] - Decimal("1000")) < Decimal("1e-20")
    finally:
        ledger.close()


def test_bug5_t1_open_trim_uses_split_adjusted_reference_close(tmp_path: Path) -> None:
    profile = replace(
        SIZE_PROFILES["5k"],
        total_capital=10000,
        max_position_pct=0.20,
        sector_concentration_cap=1.0,
        max_strategy_exposure_pct=1.0,
        max_event_cluster_exposure_pct=1.0,
        max_position_risk_contribution_pct=1.0,
        cash_reserve_pct=0.0,
    )
    ledger = PortfolioLedger(tmp_path / "split_trim.db", COHORT, Decimal("10000"))
    try:
        # 20 shares @ $100 = $2,000 (exact 20% cap). 2:1 split -> 40 shares @ $50 adj ref.
        # Opens at $51 (+2% <= 5% max_open_chase_pct) -> $2,040 > $2,000 cap -> trims 40 -> 39!
        buy = _stage_entry(
            ledger,
            "trim",
            "AAPL",
            "buy",
            20,
            FRI,
            MON,
            ref_close="100",
            meta={"sector": "Technology", "annualized_volatility": {"AAPL": 0.15}},
        )
        split = CorporateAction("sp-2x", "AAPL", MON, "split", Decimal("2"), None, "yfinance", _at(MON), True)
        res = SessionExecutor(
            ledger, _cfg(max_position_pct=0.20, max_open_chase_pct=0.05), size_profile=profile
        ).execute_open_and_mark(
            MON, "epoch", _bundle(MON, {"AAPL": _bar("AAPL", MON, "51")}, (split,)), {}, _at(MON)
        )
        assert res.valid, res.invalid_reason
        assert ledger.intent(buy.intent_id).status == "filled"
        assert ledger.read_fills(MON, MON)[0].quantity == 39
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Bug #6 (P1, ledger half): cooling_tickers matches exit_reason == 'stop_loss'
# ---------------------------------------------------------------------------


def test_bug6_cooling_tickers_matches_stop_loss_exit_reason_and_resting_stop(
    tmp_path: Path,
) -> None:
    ledger = PortfolioLedger(tmp_path / "cool.db", COHORT, Decimal("50000"))
    try:
        def _close_position(
            tag: str,
            ticker: str,
            side: str,
            *,
            stop_price: Decimal | None = None,
            meta: dict[str, object] | None = None,
            raw_meta_sql: str | None = None,
        ) -> None:
            entry_side = "buy" if side == "sell" else "short"
            entry, lot_id = _seed_lot(ledger, f"open-{tag}", ticker, entry_side, 10)
            exit_intent = OrderIntent(
                f"exit-{tag}",
                entry.signal_ids,
                COHORT,
                side,
                10,
                session_close(FRI),
                MON,
                "resting_stop" if stop_price is not None else "next_session_open",
                "pending",
                stop_price,
                None,
            )
            ledger.stage_exit_intent(exit_intent, ((lot_id, 10),), meta=meta)
            if raw_meta_sql is not None:
                with ledger.transaction():
                    ledger.connection.execute(
                        "UPDATE order_intents SET meta_json = ? WHERE intent_id = ?",
                        (raw_meta_sql, exit_intent.intent_id),
                    )
            ledger.apply_fill(
                exit_intent,
                Fill(
                    f"fill-exit-{tag}",
                    exit_intent.intent_id,
                    side,
                    MON,
                    session_open(MON),
                    _at(MON),
                    Decimal("90"),
                    Decimal("90"),
                    10,
                    Decimal("0"),
                    Decimal("0"),
                    Decimal("0"),
                ),
            )

        _close_position("sl-long", "SLONG", "sell", meta={"exit_reason": "stop_loss"})
        _close_position("sl-short", "SSHRT", "cover", meta={"exit_reason": "stop_loss"})
        _close_position("sl-sql", "SLSQL", "sell", raw_meta_sql='{"exit_reason":"stop_loss"}')
        _close_position("rest", "RSTOP", "sell", stop_price=Decimal("95"))
        _close_position("time", "TIMEX", "sell", meta={"exit_reason": "time_exit"})
        _close_position("plain", "PLAIN", "sell")
        # Entry intent carrying exit_reason must never trigger cooldown.
        _seed_lot(ledger, "entry-noise", "NOISE", "buy", 5, opened_session=MON, ref_session=FRI, meta={"exit_reason": "stop_loss"})

        cursor = MON
        for _ in range(7):
            assert ledger.cooling_tickers(cursor, 7) == {"SLONG", "SSHRT", "SLSQL", "RSTOP"}
            cursor = next_session(cursor)
        assert ledger.cooling_tickers(cursor, 7) == set()
        assert ledger.cooling_tickers(MON, 0) == set()

        # Corrupt meta_json fails closed with LedgerConflictError instead of silently skipping cooldown.
        from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError

        with ledger.transaction():
            ledger.connection.execute(
                "UPDATE order_intents SET meta_json = '{not-json' WHERE intent_id = 'exit-plain'"
            )
        with pytest.raises(LedgerConflictError, match="corrupt order_intents.meta_json"):
            ledger.cooling_tickers(MON, 7)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Bug #11 (P2): Propagate bar_max_age_hours instead of hardcoding 24h
# ---------------------------------------------------------------------------


def test_bug11_bar_max_age_hours_propagates_across_fetch_borrow_bridge_and_marks(
    tmp_path: Path,
) -> None:
    fetched_48h_ago = _at(MON)
    processed_48h_later = fetched_48h_ago + timedelta(hours=48)

    bar_short = _bar("SHRT", MON, "100", fetched_at=fetched_48h_ago)
    bar_buy = _bar("AAPL", MON, "100", fetched_at=fetched_48h_ago)
    bms = _benchmarks(MON, fetched_at=fetched_48h_ago)
    source = _SimpleSource(
        bars={("SHRT", MON): bar_short, ("AAPL", MON): bar_buy},
        benchmarks=bms,
    )

    with (
        patch(
            "tradingagents.strategies.orchestration.session_executor._utc_now",
            return_value=processed_48h_later,
        ),
        patch(
            "tradingagents.strategies.execution.price_source._utc_now",
            return_value=processed_48h_later,
        ),
    ):
        # Default (omitted -> 24h) fails stale on 48h-old bars and benchmarks.
        default_bundle = SessionExecutor.fetch_input_bundle(
            MON,
            ("AAPL",),
            source,
            metric_store=MagicMock(),
            epoch_id="epoch",
            cohort_ids_by_ticker={"AAPL": (COHORT,)},
            processed_at=processed_48h_later,
            persist=True,
        )
        assert "AAPL" in default_bundle.governed_failure_map
        assert "SPY" in default_bundle.governed_failure_map

        # Configured 72h passes both governed bar and benchmark validation.
        wide_bundle = SessionExecutor.fetch_input_bundle(
            MON,
            ("AAPL", "SHRT"),
            source,
            metric_store=MagicMock(),
            epoch_id="epoch",
            cohort_ids_by_ticker={"AAPL": (COHORT,), "SHRT": (COHORT,)},
            processed_at=processed_48h_later,
            persist=True,
            max_fetch_age=timedelta(hours=72),
        )
        assert wide_bundle.governed_failure_map == {}

    # Full P0 execution with open short (accrue_borrow), pending entry (ExecutionBridge), and record_marks.
    ledger = PortfolioLedger(tmp_path / "age72.db", COHORT, Decimal("10000"))
    try:
        _seed_lot(ledger, "shrt", "SHRT", "short", 5)
        buy = _stage_entry(ledger, "aapl", "AAPL", "buy", 5, FRI, MON)
        res = SessionExecutor(ledger, _cfg(bar_max_age_hours=72)).execute_open_and_mark(
            MON,
            "epoch",
            source,
            {"SHRT": Decimal("0.01")},
            processed_48h_later,
        )
        assert res.valid, res.invalid_reason
        assert ledger.intent(buy.intent_id).status == "filled"
    finally:
        ledger.close()

    # Direct ExecutionBridge enforces configured bar_max_age_hours (both >24h and <24h).
    l2 = PortfolioLedger(tmp_path / "bridge_age.db", COHORT, Decimal("10000"))
    try:
        buy_ok = _stage_entry(l2, "ok", "AAPL", "buy", 2, FRI, MON)
        buy_tight = _stage_entry(l2, "tight", "MSFT", "buy", 2, FRI, MON)
        cost_model = PaperCostModel({"slippage_bps": "0"})
        bridge_72 = ExecutionBridge(_cfg(bar_max_age_hours=72), ledger=l2)
        filled = bridge_72.execute_due_intent(
            buy_ok,
            bar_buy,
            l2.account_state(),
            {"processing_at": processed_48h_later, "opening_prices": {"AAPL": Decimal("100"), "MSFT": Decimal("100")}},
            cost_model,
        )
        assert filled.status == "filled"

        bar_12h = _bar("MSFT", MON, "100", fetched_at=fetched_48h_ago)
        bridge_6 = ExecutionBridge(_cfg(bar_max_age_hours=6), ledger=l2)
        with pytest.raises(BarValidationError, match="stale MSFT"):
            bridge_6.execute_due_intent(
                buy_tight,
                bar_12h,
                l2.account_state(),
                {"processing_at": fetched_48h_ago + timedelta(hours=12), "opening_prices": {"MSFT": Decimal("100")}},
                cost_model,
            )
    finally:
        l2.close()


# ---------------------------------------------------------------------------
# Bug #12 (P2): Non-XNYS corporate action date validation error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("non_session", [date(2026, 12, 25), date(2026, 8, 2)])
def test_bug12_non_xnys_corporate_action_appends_error_instead_of_value_error(
    tmp_path: Path, non_session: date
) -> None:
    run_day = next_session(non_session)
    processed = _at(run_day)
    bad_action = CorporateAction(
        f"act-{non_session.isoformat()}",
        "AAPL",
        non_session,
        "cash_dividend",
        None,
        Decimal("1"),
        "yfinance",
        processed,
        True,
    )
    ledger = PortfolioLedger(tmp_path / "nonsess.db", COHORT, Decimal("10000"))
    try:
        errors = ledger.corporate_action_batch_errors(
            run_day, (bad_action,), processed, allow_prior=True
        )
        assert any("non-session corporate action" in err for err in errors)
        events = ledger.apply_corporate_actions(
            run_day, [bad_action], processed, allow_prior=True
        )
        assert len(events) == 1 and events[0].flagged is True
        assert "non-session corporate action" in events[0].detail
    finally:
        ledger.close()

    with pytest.raises(CorporateActionBatchError, match="non-session corporate action"):
        SessionExecutor._validate_actions(
            (bad_action,), ("AAPL",), non_session, processed, timedelta(hours=24)
        )


# ---------------------------------------------------------------------------
# Bug #14 (P2): Historical replay clock clamp alignment
# ---------------------------------------------------------------------------


def test_bug14_historical_replay_benchmarks_and_reference_bars_respect_processed_at() -> None:
    hist_session = date(2025, 1, 6)
    hist_now = session_close(hist_session) + timedelta(hours=2)
    wall_now = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
    assert wall_now - hist_now > timedelta(days=365)

    hist_bar = _bar("AAPL", hist_session, "100", fetched_at=hist_now)
    hist_bms = _benchmarks(hist_session, fetched_at=hist_now)
    hist_source = _SimpleSource(
        bars={("AAPL", hist_session): hist_bar}, benchmarks=hist_bms
    )

    with (
        patch(
            "tradingagents.strategies.orchestration.session_executor._utc_now",
            return_value=wall_now,
        ),
        patch(
            "tradingagents.strategies.execution.price_source._utc_now",
            return_value=wall_now,
        ),
    ):
        bundle = SessionExecutor.fetch_input_bundle(
            hist_session,
            ("AAPL",),
            hist_source,
            metric_store=MagicMock(),
            epoch_id="epoch",
            cohort_ids_by_ticker={"AAPL": (COHORT,)},
            processed_at=hist_now,
            persist=True,
        )
        assert bundle.governed_failure_map == {}

        # Stale relative to historical processed_at still fails closed.
        stale_bm_source = _SimpleSource(
            bars={("AAPL", hist_session): hist_bar},
            benchmarks=_benchmarks(hist_session, fetched_at=hist_now - timedelta(hours=25)),
        )
        stale_bundle = SessionExecutor.fetch_input_bundle(
            hist_session,
            ("AAPL",),
            stale_bm_source,
            metric_store=MagicMock(),
            epoch_id="epoch",
            cohort_ids_by_ticker={"AAPL": (COHORT,)},
            processed_at=hist_now,
            persist=True,
        )
        assert set(stale_bundle.governed_failure_map) == {"SPY", "BIL"}

        # ensure_reference_bars succeeds for historical processed_at, fails stale/future relative to it.
        resolved = ensure_reference_bars(hist_source, {"AAPL"}, hist_session, hist_now)
        assert resolved == {"AAPL": hist_bar}

        stale_bar_src = _SimpleSource(
            bars={("AAPL", hist_session): replace(hist_bar, fetched_at=hist_now - timedelta(hours=25))}
        )
        with pytest.raises(BarValidationError, match="stale AAPL"):
            ensure_reference_bars(stale_bar_src, {"AAPL"}, hist_session, hist_now)

        future_bar_src = _SimpleSource(
            bars={("AAPL", hist_session): replace(hist_bar, fetched_at=hist_now + timedelta(minutes=5))}
        )
        with pytest.raises(BarValidationError, match="future AAPL"):
            ensure_reference_bars(future_bar_src, {"AAPL"}, hist_session, hist_now)

    # Live ensure_reference_bars: processed_at captured moments before fetch, source stamps utcnow during fetch.
    live_processed_at = datetime.now(UTC) - timedelta(seconds=2)

    class _LiveSource(_SimpleSource):
        def get_daily_bars(self, tickers, start, end, adjusted=False):
            now = datetime.now(UTC)
            return {(t, start): _bar(t, start, "100", fetched_at=now) for t in tickers}

    live_resolved = ensure_reference_bars(_LiveSource(), {"AAPL"}, hist_session, live_processed_at)
    assert "AAPL" in live_resolved


# ---------------------------------------------------------------------------
# EGM #154 follow-ups: #15 calendar cache + Oct 2027 cliff + due_outcome_signals,
# backfilled unheld outcome guard, cached-bar ensure_reference_bars, IntentMeta
# ---------------------------------------------------------------------------


def test_bug15_trading_calendar_lru_cache_and_oct_2027_lookahead_cliff(
    tmp_path: Path,
) -> None:
    from tradingagents.strategies.orchestration import trading_calendar as tc

    for fn in (
        tc.is_session,
        tc.next_session,
        tc.previous_session,
        tc.held_session,
        tc.session_open,
        tc.session_close,
    ):
        assert hasattr(fn, "cache_info")
        assert fn.cache_info().maxsize == 4096

    tc.is_session.cache_clear()
    assert tc.is_session(MON) is True
    assert tc.is_session(MON) is True
    assert tc.is_session.cache_info().hits >= 1

    # Near XNYS last_session (2027-12-03): 30-session forward window exceeds calendar bounds.
    last_cal = tc._XNYS.last_session.date()
    late_session = tc.previous_session(tc.previous_session(last_cal))
    entry_5d = late_session
    for _ in range(4):
        entry_5d = tc.previous_session(entry_5d)
    ref_5d = tc.previous_session(entry_5d)

    ledger = PortfolioLedger(tmp_path / "cliff.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg())
        _record_signal(ledger, "sig-late-5d", "AAPL", ref_5d)
        _record_signal(ledger, "sig-same-day-last", "MSFT", last_cal)

        # Must NOT raise ValueError / RequestedSessionOutOfBounds on late_session or last_cal.
        due = ex.due_outcome_signals(late_session, "epoch")
        assert [(sig.signal_id, win) for sig, win in due] == [("sig-late-5d", 5)]

        plan = ex.outcome_dependency_plan(late_session)
        assert plan["AAPL"] == {"price": True, "actions": True}

        due_last = ex.due_outcome_signals(last_cal, "epoch")
        assert ("sig-late-5d", 5) in [(sig.signal_id, win) for sig, win in due_last]
        assert all(sig.signal_id != "sig-same-day-last" for sig, _ in due_last)
        assert "MSFT" not in ex.outcome_dependency_plan(last_cal)
    finally:
        ledger.close()


def test_bug15_due_outcome_signals_avoids_n_plus_1_and_record_accepts_due_kwarg(
    tmp_path: Path,
) -> None:
    days = _session_chain(FRI, 8)
    ledger = PortfolioLedger(tmp_path / "perf.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg())
        _record_signal(ledger, "sig-old", "OLD", days[0])
        _record_signal(ledger, "sig-due", "DUE", days[1])
        _record_signal(ledger, "sig-immature", "NEW", days[5])

        # Record 5d outcome for sig-old on days[5] so it is already completed on days[6].
        ex.record_due_outcomes(
            days[5],
            "epoch",
            {
                ("OLD", days[1]): _bar("OLD", days[1], "100"),
                ("OLD", days[5]): _bar("OLD", days[5], "102"),
            },
        )

        with patch.object(
            ledger, "signal_observation", wraps=ledger.signal_observation
        ) as obs_spy:
            due = ex.due_outcome_signals(days[6], "epoch")
        assert [(sig.signal_id, win) for sig, win in due] == [("sig-due", 5)]
        # signal_observation invoked ONLY for the 1 due signal, not completed/immature ones.
        assert obs_spy.call_count == 1
        assert obs_spy.call_args.args == ("sig-due",)

        # Passing precomputed due=... avoids a redundant second due_outcome_signals scan.
        with patch.object(
            ex,
            "due_outcome_signals",
            side_effect=AssertionError("should not re-scan when due is supplied"),
        ):
            written = ex.record_due_outcomes(
                days[6],
                "epoch",
                {
                    ("DUE", days[2]): _bar("DUE", days[2], "100"),
                    ("DUE", days[6]): _bar("DUE", days[6], "105"),
                },
                due=due,
            )
        assert written == 1
    finally:
        ledger.close()


def test_backfilled_unheld_outcome_without_held_coverage_marks_invalid(
    tmp_path: Path,
) -> None:
    days = _session_chain(FRI, 7)  # days[5] is 5d exit, days[6] is later backfill run
    ledger = PortfolioLedger(tmp_path / "backfill.db", COHORT, Decimal("10000"))
    try:
        ex = SessionExecutor(ledger, _cfg())
        # Held ticker with verified session_runs across every day in (days[1], days[5]].
        _seed_lot(
            ledger, "held", "HELD", "buy", 10, price="100", ref_session=days[0], opened_session=days[1]
        )
        ledger.record_session_complete(days[1], _at(days[1]))
        for d in days[2:6]:
            ledger.record_marks(d, {"HELD": _bar("HELD", d, "110")}, _at(d), persist_all=True)
            ledger.record_session_complete(d, _at(d))

        # Unheld ticker that happens to have raw entry/exit marks (e.g., 2:1 split inside window).
        _record_signal(ledger, "sig-unheld", "SPLT", days[0], ref_close="100")
        raw_bars = {
            ("SPLT", days[1]): _bar("SPLT", days[1], "100"),
            ("SPLT", days[5]): _bar("SPLT", days[5], "50"),
        }
        source = _SimpleSource()
        written = ex.record_due_outcomes(days[6], "epoch", raw_bars, price_source=source)
        assert written == 2
        assert source.action_calls == []  # allow_fetch=False when exit_session < session
        by_sig = {o.signal_id: o for o in ex.metric_store.read_outcomes("epoch")}
        assert by_sig["sig-held"].status == "valid"
        assert by_sig["sig-held"].raw_return == Decimal("0.1")
        assert by_sig["sig-unheld"].status == "invalid"
        assert by_sig["sig-unheld"].invalid_reason == "unavailable_actions:backfill_unverified"
        assert by_sig["sig-unheld"].raw_return is None
    finally:
        ledger.close()


def test_bug14_ensure_reference_bars_accepts_bar_cached_between_processed_at_and_call() -> None:
    processed_at = _at(MON)
    cached_at = processed_at + timedelta(seconds=1)
    call_now = processed_at + timedelta(seconds=5)
    cached_bar = _bar("AAPL", MON, "100", fetched_at=cached_at)
    future_bar = _bar("AAPL", MON, "100", fetched_at=call_now + timedelta(seconds=1))

    with patch(
        "tradingagents.strategies.orchestration.session_executor._utc_now",
        return_value=call_now,
    ):
        assert ensure_reference_bars(
            _SimpleSource(bars={("AAPL", MON): cached_bar}), {"AAPL"}, MON, processed_at
        ) == {"AAPL": cached_bar}
        with pytest.raises(BarValidationError, match="future AAPL"):
            ensure_reference_bars(
                _SimpleSource(bars={("AAPL", MON): future_bar}), {"AAPL"}, MON, processed_at
            )


def test_intent_meta_contract_canonical_ratio_fail_closed_decode_and_consumed_limit(
    tmp_path: Path,
) -> None:
    import inspect
    from tradingagents.strategies.state.ledger.book import (
        IntentMeta,
        _decode_intent_meta,
        resolve_split_adjusted_reference_close,
    )
    from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError

    expected_keys = {
        "sector",
        "event_key",
        "source_event_keys",
        "strategy_tags",
        "risk_tags",
        "annualized_volatility",
        "exit_reason",
        "signal_ref_close",
        "split_adjustment_ratio",
        "pre_split_exit_lots",
    }
    assert set(IntentMeta.__annotations__) == expected_keys
    assert _decode_intent_meta(None) == {}
    assert _decode_intent_meta("") == {}
    for bad in ("{not-json", "[1, 2]", "123", 42):
        with pytest.raises(LedgerConflictError, match="corrupt order_intents.meta_json"):
            _decode_intent_meta(bad)

    # Canonical ratio takes precedence; legacy signal_ref_close fallback works when ratio absent.
    assert resolve_split_adjusted_reference_close(
        Decimal("100"), {"split_adjustment_ratio": "2", "signal_ref_close": "999"}
    ) == Decimal("50")
    assert resolve_split_adjusted_reference_close(
        Decimal("100"), {"signal_ref_close": "50"}
    ) == Decimal("50")
    with pytest.raises(ValueError, match="split_adjustment_ratio"):
        resolve_split_adjusted_reference_close(Decimal("100"), {"split_adjustment_ratio": "0"})

    # Chained 2:1 then 1:2 normalizes split_adjustment_ratio cleanly to "1" (not "1.0").
    ledger = PortfolioLedger(tmp_path / "canon.db", COHORT, Decimal("10000"))
    try:
        buy = _stage_entry(ledger, "norm", "AAPL", "buy", 10, FRI, MON, ref_close="100")
        ledger.apply_corporate_actions(
            MON,
            [
                CorporateAction("a", "AAPL", MON, "split", Decimal("2.00"), None, "yfinance", _at(MON), True),
                CorporateAction("b", "AAPL", MON, "split", Decimal("0.50"), None, "yfinance", _at(MON), True),
            ],
            _at(MON),
        )
        meta = ledger.intent_meta(buy.intent_id)
        assert meta["split_adjustment_ratio"] == "1"
        assert meta["signal_ref_close"] == "100"

        # Legacy signal_ref_close-only row is respected by policy_pending_entry_projection too.
        legacy = _stage_entry(
            ledger, "legacy", "MSFT", "buy", 20, FRI, TUE, ref_close="100", meta={"signal_ref_close": "50"}
        )
        proj = {r["intent_id"]: r for r in ledger.policy_pending_entry_projection()}
        assert proj[legacy.intent_id]["reference_close"] == Decimal("50")
        assert proj[legacy.intent_id]["marked_value"] == Decimal("1000")

        # consumed_event_keys default limit is raised above 4096 while explicit limit still fails closed.
        assert inspect.signature(ledger.consumed_event_keys).parameters["limit"].default == 65_536
        for i in range(3):
            _seed_lot(ledger, f"ev-{i}", f"T{i}", "buy", 1, mark=False)
        assert len(ledger.consumed_event_keys()) == 3
        with pytest.raises(LedgerConflictError, match="consumed-event projection limit 2"):
            ledger.consumed_event_keys(limit=2)
    finally:
        ledger.close()
