from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    CohortConfig,
    GenerationConfig,
    SIZE_PROFILES,
    configure_strategies,
)
from tradingagents.strategies.execution import (
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.price_source import AdjustedClose
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.orchestration.daily_pipeline import (
    CohortBook,
    DailyRunner,
    model_sample_incomplete,
)
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.session_executor import (
    PHASES,
    SessionInputBundle,
    SessionExecutor,
)
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)
from tradingagents.strategies.trading_calendar import (
    next_session,
    previous_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)


UTC = timezone.utc
FRIDAY = date(2026, 7, 31)
MONDAY = date(2026, 8, 3)
TUESDAY = date(2026, 8, 4)
PROCESSED = datetime(2026, 8, 3, 22, tzinfo=UTC)


class FakePriceSource:
    def __init__(self, bars=None, actions=None, adjusted=None):
        self.bars = bars or {}
        self.actions = actions or []
        values = adjusted or {"SPY": "650.25", "BIL": "91.10", "VTI": "300", "VT": "130"}
        self.adjusted = {
            (symbol, session): (
                value
                if isinstance(value, AdjustedClose)
                else AdjustedClose(
                    symbol,
                    session,
                    Decimal(str(value)),
                    "fixture-adjusted",
                    datetime.combine(session, datetime.min.time(), tzinfo=UTC).replace(
                        hour=22
                    ),
                )
            )
            for key, value in values.items()
            for symbol, session in [key if isinstance(key, tuple) else (key, MONDAY)]
        }
        self.adjusted = {
            key: replace(value, previous_session=previous_session(value.session), previous_close=value.close)
            for key, value in self.adjusted.items()
        }
        self.raw_requests: list[tuple[tuple[str, ...], date, date, bool]] = []

    def get_daily_bars(
        self, tickers, start_session, end_session_inclusive, adjusted=False
    ):
        self.raw_requests.append(
            (tuple(tickers), start_session, end_session_inclusive, adjusted)
        )
        return {
            key: value
            for key, value in self.bars.items()
            if key[0] in tickers and start_session <= key[1] <= end_session_inclusive
        }

    def get_corporate_actions(self, tickers, session):
        return [
            action
            for action in self.actions
            if action.ticker in tickers and action.session == session
        ]

    def get_total_return_closes(self, symbols, start_session, end_session_inclusive):
        result = {}
        for symbol in symbols:
            current = self.adjusted.get((symbol, end_session_inclusive))
            if current is not None:
                result[(symbol, end_session_inclusive)] = current
                result[(symbol, start_session)] = replace(current, session=start_session, close=current.previous_close)
        return result


def _config(**risk_overrides):
    risk = {
        "long_only": False,
        "min_position_value": 1,
        "max_position_pct": 1.0,
        "max_positions": 8,
        "per_strategy_max": 8,
    }
    risk.update(risk_overrides)
    return {
        "execution": {"mode": "paper"},
        "autoresearch": {
            "total_capital": 1000,
            "risk_gate": risk,
            "short_selling": {"borrow_cost_reject_above": "0.05"},
            "paper_ledger": {
                "slippage_bps": "10",
                "margin_financing_rate": "0",
                "benchmark_symbols": ["SPY", "BIL"],
            },
        },
    }


def _ledger(tmp_path, cash="1000"):
    return PortfolioLedger(tmp_path / "ledger.db", "cohort", Decimal(cash))


def _bar(ticker, session=MONDAY, open_="100", close="101"):
    fetched = datetime.combine(session, datetime.min.time(), tzinfo=UTC).replace(
        hour=22
    )
    return MarketBar(
        ticker,
        session,
        Decimal(open_),
        max(Decimal(open_), Decimal(close)) + Decimal("1"),
        min(Decimal(open_), Decimal(close)) - Decimal("1"),
        Decimal(close),
        "fixture-raw",
        fetched,
        False,
    )


def _sip_bar(*args, **kwargs):
    from dataclasses import replace
    return replace(_bar(*args, **kwargs), source="alpaca-sip-1d-raw")


def test_session_input_bundle_scopes_immutable_governed_evidence():
    shared = SessionInputBundle(
        MONDAY,
        ("AAPL", "MSFT"),
        {
            ("AAPL", MONDAY): _bar("AAPL"),
            ("MSFT", MONDAY): _bar("MSFT"),
        },
        (),
        FakePriceSource().adjusted,
        governed_failure_map={"MSFT": "invalid MSFT/2026-08-03"},
    )

    scoped = shared.for_tickers(("AAPL",))

    assert scoped.governed_failure_map == {}
    with pytest.raises(TypeError):
        shared.governed_failure_map["AAPL"] = "invalid AAPL/2026-08-03"


def test_fetch_input_bundle_uses_governed_coordinator_for_p0_tickers():
    source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})

    with patch(
        "tradingagents.strategies.orchestration.session_executor.resolve_governed_bars",
        return_value={"AAPL": _bar("AAPL")},
    ) as coordinator:
        bundle = SessionExecutor.fetch_input_bundle(
            MONDAY,
            ("AAPL",),
            source,
            governed=True,
            processed_at=PROCESSED,
        )

    coordinator.assert_called_once_with(
        source,
        ("AAPL",),
        MONDAY,
        now=PROCESSED,
    )
    assert source.raw_requests == []
    assert bundle.bars == {("AAPL", MONDAY): _bar("AAPL")}


def test_fetch_input_bundle_normalizes_invalid_benchmark_failure():
    source = FakePriceSource(
        {("AAPL", MONDAY): _bar("AAPL")},
        adjusted={
            ("SPY", MONDAY): AdjustedClose(
                "SPY",
                MONDAY,
                Decimal("650"),
                "fixture-adjusted",
                datetime(2026, 8, 3, 19, tzinfo=UTC),
            ),
            ("BIL", MONDAY): Decimal("91"),
        },
    )

    with (
        patch(
            "tradingagents.strategies.orchestration.session_executor.resolve_governed_bars",
            return_value={"AAPL": _bar("AAPL")},
        ),
        patch(
            "tradingagents.strategies.orchestration.session_executor._utc_now",
            return_value=PROCESSED,
        ),
    ):
        bundle = SessionExecutor.fetch_input_bundle(
            MONDAY,
            ("AAPL",),
            source,
            governed=True,
            processed_at=PROCESSED,
        )

    assert bundle.governed_failure_map == {}
    assert ("SPY", MONDAY) not in bundle.benchmarks
    assert ("BIL", MONDAY) in bundle.benchmarks


def _fetch_with_post_fetch_clock(
    source: FakePriceSource,
    *,
    processed_at: datetime,
    post_fetch_now: datetime,
) -> SessionInputBundle:
    with (
        patch(
            "tradingagents.strategies.orchestration.session_executor.resolve_governed_bars",
            return_value={"AAPL": _bar("AAPL")},
        ),
        patch(
            "tradingagents.strategies.orchestration.session_executor._utc_now",
            return_value=post_fetch_now,
            create=True,
        ),
    ):
        return SessionExecutor.fetch_input_bundle(
            MONDAY,
            ("AAPL",),
            source,
            governed=True,
            processed_at=processed_at,
        )


def test_benchmark_fetched_after_processed_at_uses_post_fetch_clock():
    fetched_at = PROCESSED.replace(second=1)
    source = FakePriceSource(
        adjusted={
            ("SPY", MONDAY): AdjustedClose(
                "SPY", MONDAY, Decimal("650"), "fixture-adjusted", fetched_at
            ),
            ("BIL", MONDAY): AdjustedClose(
                "BIL", MONDAY, Decimal("91"), "fixture-adjusted", fetched_at
            ),
        }
    )

    bundle = _fetch_with_post_fetch_clock(
        source,
        processed_at=PROCESSED,
        post_fetch_now=PROCESSED.replace(second=2),
    )

    assert bundle.governed_failure_map == {}
    assert ("SPY", MONDAY) in bundle.benchmarks


@pytest.mark.parametrize(
    ("age", "invalid"),
    [
        (timedelta(hours=24), False),
        (timedelta(hours=24, microseconds=1), True),
    ],
)
def test_benchmark_freshness_boundary_uses_post_fetch_clock(age, invalid):
    post_fetch_now = datetime(2026, 8, 4, 22, tzinfo=UTC)
    spy_fetched_at = post_fetch_now - age
    source = FakePriceSource(
        adjusted={
            ("SPY", MONDAY): AdjustedClose(
                "SPY", MONDAY, Decimal("650"), "fixture-adjusted", spy_fetched_at
            ),
            ("BIL", MONDAY): AdjustedClose(
                "BIL",
                MONDAY,
                Decimal("91"),
                "fixture-adjusted",
                post_fetch_now,
            ),
        }
    )

    bundle = _fetch_with_post_fetch_clock(
        source,
        processed_at=PROCESSED,
        post_fetch_now=post_fetch_now,
    )

    assert bundle.governed_failure_map == {}
    assert (("SPY", MONDAY) not in bundle.benchmarks) is invalid


@pytest.mark.parametrize(
    ("offset", "invalid"),
    [(timedelta(0), False), (timedelta(microseconds=-1), True)],
)
def test_benchmark_post_close_boundary(offset, invalid):
    fetched_at = session_close(MONDAY) + offset
    source = FakePriceSource(
        adjusted={
            ("SPY", MONDAY): AdjustedClose(
                "SPY", MONDAY, Decimal("650"), "fixture-adjusted", fetched_at
            ),
            ("BIL", MONDAY): Decimal("91"),
        }
    )

    bundle = _fetch_with_post_fetch_clock(
        source,
        processed_at=PROCESSED,
        post_fetch_now=PROCESSED.replace(second=2),
    )

    assert bundle.governed_failure_map == {}
    assert (("SPY", MONDAY) not in bundle.benchmarks) is invalid


def test_benchmark_future_relative_to_post_fetch_clock_is_invalid():
    post_fetch_now = PROCESSED.replace(second=2)
    source = FakePriceSource(
        adjusted={
            ("SPY", MONDAY): AdjustedClose(
                "SPY",
                MONDAY,
                Decimal("650"),
                "fixture-adjusted",
                post_fetch_now.replace(second=3),
            ),
            ("BIL", MONDAY): Decimal("91"),
        }
    )

    bundle = _fetch_with_post_fetch_clock(
        source,
        processed_at=PROCESSED,
        post_fetch_now=post_fetch_now,
    )

    assert bundle.governed_failure_map == {}
    assert ("SPY", MONDAY) not in bundle.benchmarks


def test_probe_fetch_with_governed_flag_controls_coordinator():
    source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})
    with patch(
        "tradingagents.strategies.orchestration.session_executor.resolve_governed_bars",
        return_value={"AAPL": _bar("AAPL")},
    ) as coordinator:
        SessionExecutor.fetch_input_bundle(
            MONDAY,
            ("AAPL",),
            source,
            governed=True,
            processed_at=PROCESSED,
        )
        coordinator.assert_called_once_with(source, ("AAPL",), MONDAY, now=PROCESSED)

        coordinator.reset_mock()
        SessionExecutor.fetch_input_bundle(
            MONDAY,
            ("AAPL",),
            source,
            governed=False,
            processed_at=PROCESSED,
        )
        coordinator.assert_not_called()
        assert len(source.raw_requests) == 1


def test_direct_execution_does_not_infer_governed_cohort_membership(tmp_path):
    class GovernedCapableSource(FakePriceSource):
        def __init__(self):
            super().__init__({("AAPL", MONDAY): _bar("AAPL")})
            self.governed_calls = []

        def resolve_candidate_daily_bars(self, *args, **kwargs):
            self.governed_calls.append((args, kwargs))
            raise AssertionError("direct execution must not invoke candidate resolution")

    ledger = _ledger(tmp_path)
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    source = GovernedCapableSource()
    try:
        _intent(ledger, "AAPL", "buy", MONDAY, 1)

        result = SessionExecutor(
            ledger, _config(), generation_db=store
        ).execute_open_and_mark(MONDAY, "epoch", source, {}, PROCESSED)

        assert result.valid
        assert source.governed_calls == []
        assert source.raw_requests == [(("AAPL",), MONDAY, MONDAY, False)]
    finally:
        ledger.close()


def test_governed_failure_map_rejects_before_overdue_intent_cancellation(tmp_path):
    ledger = _ledger(tmp_path)
    store_path = tmp_path / "metrics.sqlite3"
    store = GenerationDB(store_path)
    store.initialize()
    try:
        overdue = _intent(ledger, "ESS", "buy", FRIDAY, 1)
        bundle = SessionInputBundle(
            MONDAY,
            ("ESS",),
            {},
            (),
            FakePriceSource().adjusted,
            governed_failure_map={"ESS": f"invalid ESS/{MONDAY}"},
        )

        result = SessionExecutor(
            ledger, _config(), generation_db=store
        ).execute_open_and_mark(MONDAY, "epoch", bundle, {}, PROCESSED)

        assert not result.valid
        assert f"invalid ESS/{MONDAY}" in result.invalid_reason
        assert ledger.intent(overdue.intent_id).status == "pending"
        assert (
            ledger.connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 0
        )
        assert (
            ledger.connection.execute("SELECT COUNT(*) FROM marks").fetchone()[0] == 0
        )
        with sqlite3.connect(store_path) as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 0
            )
        assert not ledger.session_completed(MONDAY)
    finally:
        ledger.close()


def _signal(ticker, reference_session, *, strategy="strategy", direction="long"):
    cutoff = session_close(reference_session)
    signal_id = stable_id(
        "signal", "epoch", strategy, "policy", direction, ticker, reference_session
    )
    return SignalRecord(
        signal_id,
        "epoch",
        "policy",
        f"event-{ticker}-{reference_session}",
        strategy,
        ticker,
        direction,
        cutoff,
        cutoff,
        reference_session,
        Decimal("100"),
        cutoff,
        stable_id("evidence", ticker, reference_session),
    )


def _intent(
    ledger,
    ticker,
    side,
    eligible_session,
    qty,
    *,
    reference_session=FRIDAY,
    strategy="strategy",
):
    signal = _signal(
        ticker,
        reference_session,
        strategy=strategy,
        direction="short" if side in {"short", "cover"} else "long",
    )
    ledger.record_signal(signal)
    intent = OrderIntent(
        stable_id("intent", ledger.cohort_id, ticker, side, eligible_session, qty),
        (signal.signal_id,),
        ledger.cohort_id,
        side,
        qty,
        session_close(reference_session),
        eligible_session,
        "next_session_open",
        "pending",
        None,
        None,
    )
    if side in {"sell", "cover"}:
        direction = "long" if side == "sell" else "short"
        rows = ledger.connection.execute(
            """SELECT lot_id, open_qty FROM lots
               WHERE cohort_id = ? AND ticker = ? AND direction = ? AND open_qty > 0
               ORDER BY opened_session, lot_id""",
            (ledger.cohort_id, ticker, direction),
        ).fetchall()
        rem, allocs = qty, []
        for lid, oq in rows:
            if rem <= 0:
                break
            take = min(rem, int(oq))
            if take > 0:
                allocs.append((str(lid), take))
                rem -= take
        ledger.stage_exit_intent(intent, tuple(allocs))
    else:
        ledger.stage_intent(intent)
    return intent


def _open_long(
    ledger,
    ticker="OLD",
    qty=9,
    *,
    reference=date(2026, 7, 29),
    opened=date(2026, 7, 30),
):
    intent = _intent(ledger, ticker, "buy", opened, qty, reference_session=reference)
    fill = Fill(
        stable_id("fill", intent.intent_id, opened, qty),
        intent.intent_id,
        "buy",
        opened,
        datetime.combine(opened, datetime.min.time(), tzinfo=UTC).replace(
            hour=13, minute=30
        ),
        datetime.combine(opened, datetime.min.time(), tzinfo=UTC).replace(hour=22),
        Decimal("100"),
        Decimal("100"),
        qty,
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
    )
    ledger.apply_fill(intent, fill)
    return intent


def _resting_stop(
    ledger,
    ticker,
    eligible_session,
    qty,
    *,
    reference_session=date(2026, 7, 30),
):
    signal = _signal(ticker, reference_session)
    ledger.record_signal(signal)
    lot = ledger.connection.execute(
        """SELECT lot_id, open_qty FROM lots
           WHERE cohort_id = ? AND ticker = ? AND open_qty >= ?
           ORDER BY opened_session, lot_id LIMIT 1""",
        (ledger.cohort_id, ticker, qty),
    ).fetchone()
    assert lot is not None
    intent = OrderIntent(
        stable_id(
            "resting_stop",
            ledger.cohort_id,
            ticker,
            eligible_session,
            qty,
            reference_session,
        ),
        (signal.signal_id,),
        ledger.cohort_id,
        "sell",
        qty,
        session_close(reference_session),
        eligible_session,
        "resting_stop",
        "pending",
        Decimal("101"),
        None,
    )
    ledger.stage_exit_intent(intent, ((str(lot["lot_id"]), qty),))
    return intent


def test_friday_intent_never_fills_until_exact_monday_open(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        intent = _intent(ledger, "AAPL", "buy", MONDAY, 5)
        friday_source = FakePriceSource(
            adjusted={
                ("SPY", FRIDAY): Decimal("649"),
                ("BIL", FRIDAY): Decimal("91"),
            }
        )
        friday = SessionExecutor(ledger, _config()).execute_open_and_mark(
            FRIDAY, "epoch", friday_source, {}, datetime(2026, 7, 31, 22, tzinfo=UTC)
        )
        assert friday.valid
        assert friday.snapshot is not None
        assert ledger.read_fills(FRIDAY, FRIDAY) == []
        assert ledger.intent(intent.intent_id).status == "pending"

        monday_source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})
        monday = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", monday_source, {}, PROCESSED
        )
        assert monday.valid
        assert monday.snapshot is not None
        fill = ledger.read_fills(MONDAY, MONDAY)[0]
        assert fill.effective_at == datetime(2026, 8, 3, 13, 30, tzinfo=UTC)
        assert fill.reference_price == Decimal("100")
    finally:
        ledger.close()


def test_overdue_next_open_exit_is_cancelled_and_releases_its_lot(tmp_path):
    ledger = _ledger(tmp_path)
    tuesday_processed = datetime(2026, 8, 4, 22, tzinfo=UTC)
    adjusted = {("SPY", TUESDAY): "650", ("BIL", TUESDAY): "91"}
    try:
        _open_long(ledger, "AAPL", 2)
        overdue = _intent(ledger, "AAPL", "sell", MONDAY, 2)
        lot = ledger.open_exit_positions()[0]
        ledger.stage_exit_intent(overdue, ((str(lot["lot_id"]), 2),))

        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            TUESDAY,
            "epoch",
            FakePriceSource(
                {("AAPL", TUESDAY): _bar("AAPL", TUESDAY)}, adjusted=adjusted
            ),
            {},
            tuesday_processed,
        )

        assert result.valid
        assert ledger.intent(overdue.intent_id).status == "cancelled"
        assert ledger.read_fills(TUESDAY, TUESDAY) == []

        replacement = _intent(
            ledger,
            "AAPL",
            "sell",
            next_session(TUESDAY),
            2,
            reference_session=MONDAY,
        )
        ledger.stage_exit_intent(replacement, ((str(lot["lot_id"]), 2),))
        assert ledger.intent(replacement.intent_id).status == "pending"

        replay = SessionExecutor(ledger, _config()).execute_open_and_mark(
            TUESDAY,
            "epoch",
            FakePriceSource(
                {("AAPL", TUESDAY): _bar("AAPL", TUESDAY)}, adjusted=adjusted
            ),
            {},
            tuesday_processed,
        )
        assert replay.valid
        row = ledger.connection.execute(
            "SELECT status, terminal_reason FROM order_intents WHERE intent_id = ?",
            (overdue.intent_id,),
        ).fetchone()
        assert (row["status"], row["terminal_reason"]) == (
            "cancelled",
            "missed exact eligible session",
        )
    finally:
        ledger.close()


def test_exact_xnys_weekend_holiday_and_early_close_transitions():
    assert next_session(FRIDAY) == MONDAY
    assert next_session(date(2026, 7, 2)) == date(2026, 7, 6)
    assert next_session(date(2026, 11, 25)) == date(2026, 11, 27)
    assert session_close(date(2026, 11, 27)) == datetime(2026, 11, 27, 18, tzinfo=UTC)


@pytest.mark.parametrize(
    ("session", "processed_at", "message"),
    [
        (date(2026, 8, 1), PROCESSED, "not an XNYS session"),
        (MONDAY, datetime(2026, 8, 3, 22), "timezone-aware"),
        (
            MONDAY,
            datetime(2026, 8, 3, 19, tzinfo=UTC),
            "precedes the exact XNYS close",
        ),
    ],
)
def test_invalid_session_clocks_fail_before_fetch_or_mutation(
    tmp_path, session, processed_at, message
):
    ledger = _ledger(tmp_path)
    source = FakePriceSource()
    try:
        with (
            patch.object(
                source,
                "get_total_return_closes",
                side_effect=AssertionError("market data fetch must not run"),
            ),
            pytest.raises(ValueError, match=message),
        ):
            SessionExecutor(ledger, _config()).execute_open_and_mark(
                session, "epoch", source, {}, processed_at
            )
        assert (
            ledger.connection.execute("SELECT COUNT(*) FROM session_runs").fetchone()[0]
            == 0
        )
    finally:
        ledger.close()


def test_session_snapshot_rejects_epoch_reinterpretation_without_refetch(tmp_path):
    ledger = _ledger(tmp_path)
    source = FakePriceSource()
    try:
        first = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch-a", source, {}, PROCESSED
        )
        assert first.valid
        with (
            patch.object(
                source,
                "get_total_return_closes",
                side_effect=AssertionError("completed session must not refetch"),
            ),
            pytest.raises(ValueError, match="already belongs to epoch epoch-a"),
        ):
            SessionExecutor(ledger, _config()).execute_open_and_mark(
                MONDAY, "epoch-b", source, {}, PROCESSED
            )
    finally:
        ledger.close()


def test_exits_commit_before_entries_and_release_buying_power(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _open_long(ledger)
        _intent(ledger, "OLD", "sell", MONDAY, 9)
        entry = _intent(ledger, "NEW", "buy", MONDAY, 8)
        source = FakePriceSource(
            {
                ("OLD", MONDAY): _bar("OLD", open_="100", close="100"),
                ("NEW", MONDAY): _bar("NEW", open_="100", close="101"),
            }
        )
        snapshot = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )
        fills = ledger.read_fills(MONDAY, MONDAY)
        execution_order = ledger.connection.execute(
            "SELECT side FROM fills WHERE session = ? ORDER BY rowid",
            (MONDAY.isoformat(),),
        ).fetchall()
        assert snapshot.valid
        assert snapshot.snapshot is not None
        assert [row["side"] for row in execution_order] == ["sell", "buy"]
        assert {fill.side for fill in fills} == {"sell", "buy"}
        assert ledger.intent(entry.intent_id).status == "filled"
    finally:
        ledger.close()


def test_missing_held_mark_invalidates_before_any_economic_mutation(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _open_long(ledger, "HELD", 2)
        entry = _intent(ledger, "NEW", "buy", MONDAY, 2)
        before = ledger.account_state()
        source = FakePriceSource({("NEW", MONDAY): _bar("NEW")})

        snapshot = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )

        assert not snapshot.valid
        assert snapshot.snapshot is None
        assert "missing HELD/2026-08-03" in snapshot.invalid_reason
        assert ledger.account_state() == before
        assert ledger.intent(entry.intent_id).status == "cancelled"
        assert ledger.read_fills(MONDAY, MONDAY) == []
        assert not ledger.session_completed(MONDAY)
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("invalid_action", "expected_error"),
    [
        (
            CorporateAction(
                "bad-unverified",
                "AAPL",
                MONDAY,
                "cash_dividend",
                None,
                Decimal("1"),
                "fixture",
                PROCESSED,
                False,
            ),
            "unverified corporate action bad-unverified",
        ),
        (
            CorporateAction(
                "bad-source",
                "AAPL",
                MONDAY,
                "cash_dividend",
                None,
                Decimal("1"),
                "",
                PROCESSED,
                True,
            ),
            "missing source corporate action bad-source",
        ),
        (
            CorporateAction(
                "bad-scope",
                "MSFT",
                MONDAY,
                "cash_dividend",
                None,
                Decimal("1"),
                "fixture",
                PROCESSED,
                True,
            ),
            "corporate action scope mismatch bad-scope",
        ),
    ],
)
def test_invalid_complete_action_batch_is_rejected_atomically_and_quarantined(
    tmp_path, invalid_action, expected_error
):
    ledger = _ledger(tmp_path)
    try:
        _open_long(ledger, "AAPL", 2)
        due = _intent(ledger, "AAPL", "sell", MONDAY, 2)
        valid = CorporateAction(
            "valid-dividend",
            "AAPL",
            MONDAY,
            "cash_dividend",
            None,
            Decimal("2"),
            "fixture",
            PROCESSED,
            True,
        )
        bundle = SessionInputBundle(
            MONDAY,
            ("AAPL",),
            {("AAPL", MONDAY): _bar("AAPL")},
            (valid, invalid_action),
            FakePriceSource().adjusted,
        )

        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", bundle, {}, PROCESSED
        )

        assert not result.valid
        assert expected_error in result.invalid_reason
        assert ledger.intent(due.intent_id).status == "cancelled"
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM corporate_actions"
            ).fetchone()[0]
            == 0
        )
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM dividend_receivables"
            ).fetchone()[0]
            == 0
        )
        assert not ledger.session_is_valid(TUESDAY, "AAPL")

        next_source = FakePriceSource(
            {("AAPL", TUESDAY): _bar("AAPL", TUESDAY)},
            adjusted={
                ("SPY", TUESDAY): Decimal("651"),
                ("BIL", TUESDAY): Decimal("91.2"),
            },
        )
        next_result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            TUESDAY,
            "epoch",
            next_source,
            {},
            datetime(2026, 8, 4, 22, tzinfo=UTC),
        )
        assert not next_result.valid
        assert "quarantined AAPL" in next_result.invalid_reason
        assert next_source.raw_requests == []
    finally:
        ledger.close()


def test_crash_after_fill_insertion_rolls_back_whole_phase_and_rerun_fills_once(
    tmp_path,
):
    ledger = _ledger(tmp_path)
    try:
        entry = _intent(ledger, "AAPL", "buy", MONDAY, 2)
        source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")})

        def crash_after_mutation(phase):
            if phase == "execute_entries":
                raise RuntimeError("injected crash after fill")

        with pytest.raises(RuntimeError, match="injected crash after fill"):
            SessionExecutor(
                ledger, _config(), after_phase_mutation=crash_after_mutation
            ).execute_open_and_mark(MONDAY, "epoch", source, {}, PROCESSED)

        assert ledger.read_fills(MONDAY, MONDAY) == []
        assert ledger.intent(entry.intent_id).status == "pending"
        assert not ledger.session_completed(MONDAY)

        snapshot = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )
        assert snapshot.valid
        assert len(ledger.read_fills(MONDAY, MONDAY)) == 1
    finally:
        ledger.close()


def test_crash_after_completed_action_phase_resumes_without_duplicate_dividend(
    tmp_path,
):
    ledger = _ledger(tmp_path)
    try:
        _open_long(ledger, "AAPL", 2)
        action = CorporateAction(
            stable_id("action", "AAPL", MONDAY, "dividend"),
            "AAPL",
            MONDAY,
            "cash_dividend",
            None,
            Decimal("1"),
            "fixture",
            PROCESSED,
            True,
        )
        source = FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}, actions=[action])

        def crash_after_commit(phase):
            if phase == "apply_corporate_actions":
                raise RuntimeError("injected crash after commit")

        with pytest.raises(RuntimeError, match="injected crash after commit"):
            SessionExecutor(
                ledger, _config(), after_phase_commit=crash_after_commit
            ).execute_open_and_mark(MONDAY, "epoch", source, {}, PROCESSED)

        # Single-TX ACID P0 rolls back completely on mid-P0 crash.
        assert not ledger.session_completed(MONDAY)
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM dividend_receivables"
            ).fetchone()[0]
            == 0
        )

        snapshot = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )
        assert snapshot.valid
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM dividend_receivables"
            ).fetchone()[0]
            == 1
        )
    finally:
        ledger.close()


def test_mixed_valid_dividend_and_state_invalid_split_rejects_atomically(tmp_path):
    ledger = _ledger(tmp_path, cash="3000")
    try:
        _open_long(
            ledger,
            "AAPL",
            1,
            reference=date(2026, 7, 29),
            opened=date(2026, 7, 30),
        )
        due = _intent(ledger, "AAPL", "buy", MONDAY, 1)
        dividend = CorporateAction(
            "a-dividend-aapl",
            "AAPL",
            MONDAY,
            "cash_dividend",
            None,
            Decimal("10"),
            "fixture-action",
            PROCESSED,
            True,
        )
        # Prior-session fractional split with no persisted FRIDAY mark lacks a cash-in-lieu reference price.
        fractional_split = CorporateAction(
            "z-split-aapl",
            "AAPL",
            FRIDAY,
            "split",
            Decimal("1.5"),
            None,
            "fixture-action",
            PROCESSED,
            True,
        )

        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource(
                {("AAPL", MONDAY): _bar("AAPL")},
                actions=[dividend, fractional_split],
            ),
            {},
            PROCESSED,
        )

        assert not result.valid
        assert "fractional" in result.invalid_reason
        assert not ledger.session_completed(MONDAY)
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM dividend_receivables"
            ).fetchone()[0]
            == 0
        )
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM corporate_actions"
            ).fetchone()[0]
            == 0
        )
        assert ledger.intent(due.intent_id).status == "cancelled"
        assert "invalid corporate action batch" in ledger.session_invalid_reason(
            MONDAY, "AAPL"
        )
    finally:
        ledger.close()


def test_conflicting_action_identity_rejects_before_earlier_sorted_action(tmp_path):
    ledger = _ledger(tmp_path, cash="3000")
    try:
        _open_long(ledger, "AAPL", 2)
        due = _intent(ledger, "AAPL", "sell", MONDAY, 2)
        dividend = CorporateAction(
            "a-dividend",
            "AAPL",
            MONDAY,
            "cash_dividend",
            None,
            Decimal("5"),
            "fixture",
            PROCESSED,
            True,
        )
        first = CorporateAction(
            "z-conflict",
            "AAPL",
            MONDAY,
            "split",
            Decimal("2"),
            None,
            "fixture",
            PROCESSED,
            True,
        )
        second = CorporateAction(
            "z-conflict",
            "AAPL",
            MONDAY,
            "split",
            Decimal("3"),
            None,
            "fixture",
            PROCESSED,
            True,
        )
        bundle = SessionInputBundle(
            MONDAY,
            ("AAPL",),
            {("AAPL", MONDAY): _bar("AAPL")},
            (dividend, first, second),
            FakePriceSource().adjusted,
        )

        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", bundle, {}, PROCESSED
        )

        assert not result.valid
        assert "conflicting corporate action z-conflict" in result.invalid_reason
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM corporate_actions"
            ).fetchone()[0]
            == 0
        )
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM dividend_receivables"
            ).fetchone()[0]
            == 0
        )
        assert ledger.intent(due.intent_id).status == "cancelled"
    finally:
        ledger.close()


def test_benchmarks_are_adjusted_separate_from_raw_marks_and_phases_are_exact(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _open_long(ledger, "SPY", 1)
        source = FakePriceSource(
            {("SPY", MONDAY): _bar("SPY", open_="600", close="601")},
            adjusted={
                ("SPY", MONDAY): Decimal("650.25"),
                ("BIL", MONDAY): Decimal("91.10"),
            },
        )
        snapshot = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )
        observations = ledger.read_benchmark_observations(MONDAY, MONDAY)

        assert snapshot.valid
        assert snapshot.snapshot is not None
        assert [(item.symbol, item.close) for item in observations] == [
            ("BIL", Decimal("100")),
            ("SPY", Decimal("100")),
        ]
        assert all(
            item.return_basis == "paired_total_return_index_v2" for item in observations
        )
        assert observations[1].close != Decimal("601")
        assert snapshot.completed_phases == PHASES
        assert ledger.session_completed(MONDAY)
        assert source.raw_requests == [(("SPY",), MONDAY, MONDAY, False)]
    finally:
        ledger.close()


def test_complete_replay_uses_bound_context_without_any_market_io(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _intent(ledger, "AAPL", "buy", MONDAY, 1)
        first = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}),
            {},
            PROCESSED,
        )
        assert first.valid

        class NoMarketIO:
            def __getattr__(self, name):
                raise AssertionError(f"completed replay attempted market I/O: {name}")

        replay = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", NoMarketIO(), {}, PROCESSED
        )
        assert replay.valid
        assert replay.snapshot == first.snapshot
        assert ledger.session_completed(MONDAY)
    finally:
        ledger.close()


def test_shared_action_batch_isolates_malformed_member_to_affected_cohort(tmp_path):
    (tmp_path / "aapl").mkdir()
    (tmp_path / "msft").mkdir()
    aapl_ledger = _ledger(tmp_path / "aapl", cash="3000")
    msft_ledger = _ledger(tmp_path / "msft", cash="3000")
    try:
        _open_long(aapl_ledger, "AAPL", 1)
        _open_long(msft_ledger, "MSFT", 1)
        actions = (
            CorporateAction(
                "dividend-aapl",
                "AAPL",
                MONDAY,
                "cash_dividend",
                None,
                Decimal("1"),
                "fixture",
                PROCESSED,
                True,
            ),
            CorporateAction(
                "dividend-msft-malformed",
                "MSFT",
                MONDAY,
                "cash_dividend",
                None,
                Decimal("1"),
                "fixture",
                PROCESSED,
                False,
            ),
        )
        shared = SessionInputBundle(
            MONDAY,
            ("AAPL", "MSFT"),
            {
                ("AAPL", MONDAY): _bar("AAPL"),
                ("MSFT", MONDAY): _bar("MSFT"),
            },
            actions,
            FakePriceSource().adjusted,
            action_coverage={FRIDAY: ("AAPL", "MSFT")},
        )
        SessionExecutor.validate_shared_action_response(
            shared.actions, shared.tickers, MONDAY
        )

        aapl = SessionExecutor(aapl_ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", shared.for_tickers(("AAPL",)), {}, PROCESSED
        )
        msft = SessionExecutor(msft_ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", shared.for_tickers(("MSFT",)), {}, PROCESSED
        )

        assert aapl.valid
        assert aapl.snapshot is not None
        assert aapl.snapshot.dividend_cash == 0
        assert aapl.snapshot.dividend_receivable == Decimal("1.0000")
        assert not msft.valid
        assert "unverified" in msft.invalid_reason
        assert not aapl_ledger.session_invalid_reason(MONDAY)
    finally:
        aapl_ledger.close()
        msft_ledger.close()


def test_preclose_raw_adjusted_and_action_inputs_fail_before_phases(tmp_path):
    for unsafe in ("raw", "benchmark", "action"):
        case = tmp_path / unsafe
        case.mkdir()
        ledger = _ledger(case)
        try:
            entry = _intent(ledger, "AAPL", "buy", MONDAY, 1)
            bar = _bar("AAPL")
            adjusted = {"SPY": "650", "BIL": "91"}
            actions = []
            if unsafe == "raw":
                bar = MarketBar(
                    **{
                        **bar.__dict__,
                        "fetched_at": datetime(2026, 8, 3, 19, tzinfo=UTC),
                    }
                )
            if unsafe == "benchmark":
                adjusted = {
                    ("SPY", MONDAY): AdjustedClose(
                        "SPY",
                        MONDAY,
                        Decimal("650"),
                        "fixture-adjusted",
                        datetime(2026, 8, 3, 19, tzinfo=UTC),
                    ),
                    ("BIL", MONDAY): AdjustedClose(
                        "BIL", MONDAY, Decimal("91"), "fixture-adjusted", PROCESSED
                    ),
                }
            if unsafe == "action":
                actions = [
                    CorporateAction(
                        "action-preclose",
                        "AAPL",
                        MONDAY,
                        "cash_dividend",
                        None,
                        Decimal("1"),
                        "fixture",
                        datetime(2026, 8, 3, 19, tzinfo=UTC),
                        True,
                    )
                ]
            result = SessionExecutor(ledger, _config()).execute_open_and_mark(
                MONDAY,
                "epoch",
                FakePriceSource(
                    {("AAPL", MONDAY): bar}, actions=actions, adjusted=adjusted
                ),
                {},
                PROCESSED,
            )
            if unsafe == "benchmark":
                assert result.valid
                assert ledger.session_completed(MONDAY)
                observed = {
                    row["symbol"]
                    for row in ledger.connection.execute(
                        "SELECT symbol FROM benchmark_observations WHERE session = ?",
                        (MONDAY.isoformat(),),
                    ).fetchall()
                }
                assert observed == {"BIL"}
            else:
                assert not result.valid
                assert "pre-close" in result.invalid_reason
                assert ledger.intent(entry.intent_id).status == "cancelled"
                assert not ledger.session_completed(MONDAY)
        finally:
            ledger.close()


def test_exit_fill_closes_only_its_durably_owned_lot(tmp_path):
    ledger = _ledger(tmp_path, cash="2000")
    try:
        first = _open_long(ledger, "AAPL", 2)
        second = _open_long(ledger, "AAPL", 3)
        lots = ledger.connection.execute(
            """SELECT l.lot_id, l.open_qty, f.intent_id FROM lots l
               JOIN fills f ON f.fill_id = l.fill_id ORDER BY l.original_qty"""
        ).fetchall()
        owned = next(row for row in lots if row["intent_id"] == second.intent_id)
        second_signal_ids = tuple(
            signal.signal_id for signal in ledger.signals_for_intent(second.intent_id)
        )
        exit_intent = OrderIntent(
            stable_id("owned_exit", owned["lot_id"], MONDAY),
            second_signal_ids,
            ledger.cohort_id,
            "sell",
            3,
            session_close(FRIDAY),
            MONDAY,
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_exit_intent(exit_intent, ((owned["lot_id"], 3),))
        with pytest.raises(ValueError, match="already has a pending exit"):
            ledger.stage_exit_intent(
                OrderIntent(
                    stable_id("other_exit", owned["lot_id"], MONDAY),
                    second_signal_ids,
                    ledger.cohort_id,
                    "sell",
                    1,
                    session_close(FRIDAY),
                    MONDAY,
                    "next_session_open",
                    "pending",
                    None,
                    None,
                ),
                ((owned["lot_id"], 1),),
            )

        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource({("AAPL", MONDAY): _bar("AAPL")}),
            {},
            PROCESSED,
        )
        remaining = ledger.connection.execute(
            "SELECT lot_id, open_qty FROM lots ORDER BY original_qty"
        ).fetchall()
        closure = ledger.connection.execute(
            "SELECT lot_id, quantity FROM lot_closures"
        ).fetchone()
        assert result.valid
        assert [(row["open_qty"]) for row in remaining] == [2, 0]
        assert closure["lot_id"] == owned["lot_id"]
        assert closure["quantity"] == 3
        assert ledger.intent(first.intent_id).status == "filled"
    finally:
        ledger.close()


@pytest.mark.parametrize("price_rule", ["resting_stop", "next_session_open"])
@pytest.mark.parametrize("lot_quantities", [(2,), (1, 2)])
def test_split_scales_every_owned_exit_allocation_and_replays(
    tmp_path, price_rule, lot_quantities
):
    ledger = _ledger(tmp_path, cash="3000")
    try:
        opened = [_open_long(ledger, "AAPL", qty) for qty in lot_quantities]
        lots = ledger.connection.execute(
            "SELECT lot_id, original_qty FROM lots ORDER BY original_qty, lot_id"
        ).fetchall()
        for index, lot in enumerate(lots):
            signal_ids = tuple(
                signal.signal_id
                for signal in ledger.signals_for_intent(opened[index].intent_id)
            )
            stop_price = Decimal("90") if price_rule == "resting_stop" else None
            exit_intent = OrderIntent(
                stable_id("split_exit", lot["lot_id"], price_rule),
                signal_ids,
                ledger.cohort_id,
                "sell",
                int(lot["original_qty"]),
                session_close(FRIDAY),
                MONDAY,
                price_rule,
                "pending",
                stop_price,
                None,
            )
            ledger.stage_exit_intent(
                exit_intent, ((lot["lot_id"], int(lot["original_qty"])),)
            )

        split = CorporateAction(
            "split-aapl-2x",
            "AAPL",
            MONDAY,
            "split",
            Decimal("2"),
            None,
            "fixture-action",
            PROCESSED,
            True,
        )
        bar = _bar("AAPL", open_="44", close="45")
        result = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource({("AAPL", MONDAY): bar}, actions=[split]),
            {},
            PROCESSED,
        )
        allocations = ledger.connection.execute(
            "SELECT quantity FROM exit_intent_lots ORDER BY quantity"
        ).fetchall()
        fills = ledger.read_fills(MONDAY, MONDAY)
        assert result.valid
        assert [row["quantity"] for row in allocations] == sorted(
            qty * 2 for qty in lot_quantities
        )
        assert (
            sum(fill.quantity for fill in fills if fill.side == "sell")
            == sum(lot_quantities) * 2
        )
        assert all(
            row["open_qty"] == 0
            for row in ledger.connection.execute("SELECT open_qty FROM lots")
        )

        replay = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource({("AAPL", MONDAY): bar}, actions=[split]),
            {},
            PROCESSED,
        )
        assert replay.valid
        assert len(ledger.read_fills(MONDAY, MONDAY)) == len(lot_quantities)
    finally:
        ledger.close()


def test_identical_duplicate_three_for_two_split_applies_once_and_replays(tmp_path):
    ledger = _ledger(tmp_path, cash="3000")
    try:
        _open_long(ledger, "AAPL", 2)
        split = CorporateAction(
            "split-aapl-3-for-2-once",
            "AAPL",
            MONDAY,
            "split",
            Decimal("1.5"),
            None,
            "fixture-action",
            PROCESSED,
            True,
        )
        source = FakePriceSource(
            {("AAPL", MONDAY): _bar("AAPL", open_="66", close="67")},
            actions=[split, split],
        )

        first = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )

        assert first.valid
        assert first.snapshot is not None
        lot = ledger.connection.execute(
            "SELECT original_qty, open_qty, entry_price FROM lots"
        ).fetchone()
        assert (lot["original_qty"], lot["open_qty"]) == (3, 3)
        assert Decimal(lot["entry_price"]) == Decimal("100") / Decimal("1.5")
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM corporate_actions"
            ).fetchone()[0]
            == 1
        )
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM lot_action_applications"
            ).fetchone()[0]
            == 1
        )

        replay = SessionExecutor(ledger, _config()).execute_open_and_mark(
            MONDAY, "epoch", source, {}, PROCESSED
        )
        replay_lot = ledger.connection.execute(
            "SELECT original_qty, open_qty, entry_price FROM lots"
        ).fetchone()
        assert replay.valid
        assert replay.snapshot == first.snapshot
        assert tuple(replay_lot) == tuple(lot)
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM lot_action_applications"
            ).fetchone()[0]
            == 1
        )
    finally:
        ledger.close()


def test_split_rejects_fractional_per_lot_allocation_even_when_total_is_integral(
    tmp_path,
):
    ledger = _ledger(tmp_path, cash="3000")
    try:
        first = _open_long(ledger, "AAPL", 2)
        _open_long(
            ledger,
            "AAPL",
            2,
            reference=date(2026, 7, 30),
            opened=FRIDAY,
        )
        lots = ledger.connection.execute(
            "SELECT lot_id FROM lots ORDER BY lot_id"
        ).fetchall()
        signal_ids = tuple(
            signal.signal_id for signal in ledger.signals_for_intent(first.intent_id)
        )
        exit_intent = OrderIntent(
            stable_id("fractional_owned_exit", MONDAY),
            signal_ids,
            ledger.cohort_id,
            "sell",
            2,
            session_close(FRIDAY),
            MONDAY,
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_exit_intent(exit_intent, tuple((row["lot_id"], 1) for row in lots))
        split = CorporateAction(
            "split-aapl-3-for-2",
            "AAPL",
            MONDAY,
            "split",
            Decimal("1.5"),
            None,
            "fixture-action",
            PROCESSED,
            True,
        )

        ledger.apply_corporate_actions(MONDAY, [split], PROCESSED)

        # Open lots scale exactly (2 * 1.5 = 3, zero cash-in-lieu); partial per-lot exit allocations floor cleanly (1 * 1.5 -> 1).
        assert not ledger.session_invalid_reason(MONDAY)
        assert [
            row["open_qty"]
            for row in ledger.connection.execute("SELECT open_qty FROM lots ORDER BY lot_id")
        ] == [3, 3]
        assert ledger.intent(exit_intent.intent_id).requested_qty == 2
        assert [
            row["quantity"]
            for row in ledger.connection.execute(
                "SELECT quantity FROM exit_intent_lots ORDER BY lot_id"
            )
        ] == [1, 1]
    finally:
        ledger.close()


@pytest.mark.parametrize("open_side", ["buy", "short"])
def test_restart_risk_gate_counts_every_open_lot_contributor_membership(
    tmp_path, open_side
):
    path = tmp_path / "ledger.db"
    ledger = PortfolioLedger(path, "cohort", Decimal("5000"))
    opened = date(2026, 7, 30)
    reference = date(2026, 7, 29)
    direction = "short" if open_side == "short" else "long"
    try:
        contributors = tuple(
            _signal("AAPL", reference, strategy=strategy, direction=direction)
            for strategy in ("alpha", "beta")
        )
        for signal in contributors:
            ledger.record_signal(signal)
        intent = OrderIntent(
            stable_id("multi_contributor_intent", open_side),
            tuple(signal.signal_id for signal in contributors),
            ledger.cohort_id,
            open_side,
            2,
            session_close(reference),
            opened,
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_intent(intent)
        ledger.apply_fill(
            intent,
            Fill(
                stable_id("multi_contributor_fill", open_side),
                intent.intent_id,
                open_side,
                opened,
                datetime(2026, 7, 30, 13, 30, tzinfo=UTC),
                datetime(2026, 7, 30, 22, tzinfo=UTC),
                Decimal("100"),
                Decimal("100"),
                2,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
            borrow_rate=Decimal("0.01") if open_side == "short" else None,
        )
    finally:
        ledger.close()

    ledger = PortfolioLedger(path, "cohort", Decimal("5000"))
    try:
        candidate = _intent(
            ledger,
            "MSFT",
            "buy",
            MONDAY,
            2,
            strategy="beta",
        )
        config = _config(per_strategy_max=1)
        result = SessionExecutor(ledger, config).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource(
                {
                    ("AAPL", MONDAY): _bar("AAPL"),
                    ("MSFT", MONDAY): _bar("MSFT"),
                }
            ),
            {"AAPL": Decimal("0.01")},
            PROCESSED,
        )
        assert result.valid
        assert ledger.intent(candidate.intent_id).status == "rejected"
        row = ledger.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?",
            (candidate.intent_id,),
        ).fetchone()
        assert "per_strategy_max: beta" in row["terminal_reason"]
    finally:
        ledger.close()


class _NeverExitStrategy:
    name = "strategy"

    def get_default_params(self, horizon="30d"):
        return {}

    def check_exit(self, **kwargs):
        return False, ""


_UNSET_VOLATILITY = object()


def _to_generation_config(config: GenerationConfig | dict | None) -> GenerationConfig:
    if isinstance(config, GenerationConfig):
        return config
    merged = DEFAULT_GENERATION_CONFIG.to_dict()
    ar = config.get("autoresearch", config) if isinstance(config, dict) else {}
    for key in ("total_capital", "thesis_model", "thesis_effort", "bounded_model", "bounded_effort", "portfolio_committee_model", "portfolio_committee_effort", "enabled_strategies", "blocked_tickers"):
        if key in ar:
            merged[key] = ar[key]
    pt = ar.get("paper_trade", {}) if isinstance(ar.get("paper_trade"), dict) else {}
    if "portfolio_committee_model" in pt:
        merged["portfolio_committee_model"] = pt["portfolio_committee_model"]
    if "portfolio_committee_effort" in pt:
        merged["portfolio_committee_effort"] = pt["portfolio_committee_effort"]
    for sub in ("paper_ledger", "portfolio_policy", "risk_discipline", "short_selling", "risk_gate"):
        if isinstance(ar.get(sub), dict):
            for k, v in ar[sub].items():
                if isinstance(v, str) and k in {
                    "borrow_cost_reject_above",
                    "max_position_pct",
                    "min_position_value",
                    "daily_loss_limit_pct",
                    "max_drawdown_pct",
                    "global_stop_loss_pct",
                }:
                    v = float(v)
                merged[sub][k] = v
    return GenerationConfig.from_dict(merged, allow_legacy_keys=True)


class _StageAdapter:
    """Single-cohort test adapter delegating directly to DailyRunner._stage_cohort/_build_exit_specs."""

    def __init__(self, *, config=None, strategies=None, ledger=None, registry=None):
        self.config = deepcopy(config) if isinstance(config, dict) else config
        self.strategies = list(strategies or [_NeverExitStrategy()])
        self.ledger = ledger
        typed = _to_generation_config(self.config)
        self.data_acquisition = DataAcquisitionService(typed, registry=registry)
        self.ar_config = (
            self.config.setdefault("autoresearch", {})
            if isinstance(self.config, dict)
            else {}
        )

    def _runner_and_book(self, *, size_profile=None, marked_account=None, horizon_override=None):
        typed = _to_generation_config(self.config)
        ar = self.ar_config if isinstance(self.config, dict) else {}
        horizon = str(horizon_override or ar.get("horizon", "30d"))
        pt = ar.get("paper_trade", {}) if isinstance(ar.get("paper_trade"), dict) else {}
        use_llm = bool(pt.get("portfolio_committee_enabled", True))
        configured_policy = str(ar.get("paper_ledger", {}).get("policy_id", "")).strip()
        policy_id = configured_policy or f"foundation-{horizon}"
        profile = size_profile or SIZE_PROFILES["5k"]
        cohort_cfg = typed.with_policy_id(policy_id)
        if size_profile is not None:
            cohort_cfg = cohort_cfg.for_size_profile(profile)
        book = CohortBook(
            config=CohortConfig(
                name=self.ledger.cohort_id,
                state_dir=str(self.ledger.path.parent),
                horizon=horizon,
                size_profile=profile.name,
                use_llm=use_llm,
            ),
            size_profile=profile,
            cohort_config=cohort_cfg,
            ledger=self.ledger,
            executor=SessionExecutor(self.ledger, cohort_cfg, size_profile=profile),
            policy_id=policy_id,
            marked_account=marked_account,
        )
        runner = object.__new__(DailyRunner)
        runner.config = typed
        runner.strategies = list(self.strategies)
        runner.data_acquisition = self.data_acquisition
        runner.cohorts = [book]
        runner._epoch_id = marked_account.epoch_id if marked_account is not None else "epoch"
        runner.generation_db = self.ledger.db
        runner._active_strategy_names = frozenset(s.name for s in runner.strategies)
        runner._disabled_strategies = {}
        return runner, book

    def _build_exit_specs(self, session, cutoff, eligible_session, reference_bars, data, horizon):
        runner, book = self._runner_and_book(horizon_override=horizon)
        return runner._build_exit_specs(
            book, session, cutoff, eligible_session, reference_bars, data, horizon
        )

    def screen_and_stage(
        self,
        trading_date,
        data,
        shared_signals,
        shared_regime,
        enrichment,
        size_profile,
        marked_account,
        *,
        annualized_volatility_evidence=_UNSET_VOLATILITY,
        model_coverage=None,
    ):
        session = date.fromisoformat(trading_date)
        runner, book = self._runner_and_book(
            size_profile=size_profile, marked_account=marked_account
        )
        if annualized_volatility_evidence is _UNSET_VOLATILITY:
            if size_profile is None:
                vol_evidence = {
                    str(s.get("ticker", "")).strip().upper(): 0.25
                    for s in shared_signals
                    if s.get("ticker")
                }
            else:
                vol_evidence = None
        else:
            vol_evidence = annualized_volatility_evidence
        if model_coverage is None:
            incomplete = model_sample_incomplete(shared_signals)
            coverage = (
                {"complete": False, "reason": "model_deadline_exhausted"}
                if incomplete
                else {"complete": True}
            )
        else:
            coverage = dict(model_coverage)
        ref_bars = dict(data.get("_execution_reference_bars") or {})
        existing_decision = book.ledger.committee_decision(
            session, marked_account.epoch_id, book.policy_id
        )
        if book.ledger.staging_completed(
            session, marked_account.epoch_id, book.policy_id
        ):
            replay_signals = book.ledger.read_signals(
                session, session, epoch_id=marked_account.epoch_id, policy_id=book.policy_id
            )
            return {
                "signals": [s.__dict__ for s in replay_signals],
                "recommendations": [],
                "intents_staged": [],
                "cutoff_late": [],
                "regime": dict(shared_regime),
                "account": marked_account.__dict__,
                "replayed": True,
                "committee_decision_status": (existing_decision or {}).get("status", {}),
            }
        if existing_decision is None:
            committee = PortfolioCommittee(book.cohort_config, enabled=book.config.use_llm)
            h_recs = committee.synthesize_horizon(
                horizon=book.config.horizon,
                signals=list(shared_signals),
                regime=dict(shared_regime),
                enrichment=dict(enrichment),
                model_coverage=coverage,
            )
            h_status = dict(
                committee.last_decision_status
                or {
                    "status": "selected" if h_recs else "no_candidates",
                    "model_coverage": dict(coverage),
                    "shared_horizon_synthesis": True,
                }
            )
        else:
            h_recs, h_status = [], {"status": "replayed"}
        prior_any_by_policy, prior_timely_by_policy = book.ledger.read_prior_evaluated_events(
            marked_account.epoch_id, session
        )
        prior_any = prior_any_by_policy.get(book.policy_id, set())
        prior_timely = prior_timely_by_policy.get(book.policy_id, set())
        with book.ledger.transaction():
            records, raw_timely, late_ids = runner._persist_policy_signals_in_tx(
                book.ledger,
                session,
                marked_account.epoch_id,
                book.policy_id,
                session_close(session),
                list(shared_signals),
                (),
                dict(shared_regime),
                ref_bars,
                prior_any,
                prior_timely,
            )
            return runner._stage_cohort_in_tx(
                book,
                session,
                marked_account.epoch_id,
                session_close(session),
                next_session(session),
                list(shared_signals),
                [],
                dict(shared_regime),
                dict(data),
                ref_bars,
                vol_evidence or {},
                {},
                dict(enrichment),
                list(h_recs),
                h_status,
                coverage,
                records,
                raw_timely,
                late_ids,
            )


def _production_finnhub_payload(tmp_path):
    from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry

    published_at = datetime(2026, 7, 31, 19, tzinfo=UTC)
    raw_news = {
        "headline": "Quantum milestone after supply chain disruption closes factory",
        "summary": "PQC deadline and quantum-safe migration after shortage",
        "source": "fixture-wire",
        "datetime": int(published_at.timestamp()),
        "url": "https://example.test/production-news-1",
        "category": "company",
    }
    adapter = FinnhubSource(api_key="fixture-key")
    with patch.object(adapter, "_request_json", return_value=[raw_news]):
        normalized_news = adapter.fetch_company_news(
            "CRWD", "2026-07-24", FRIDAY.isoformat()
        )

    source = MagicMock()
    source.name = "finnhub"
    source.is_available.return_value = True
    source.new_workflow_deadline.return_value = 30.0
    source.fetch_recent_earnings.return_value = [
        {
            "symbol": "AAPL",
            "date": FRIDAY.isoformat(),
            "year": 2026,
            "quarter": 2,
            "epsActual": 2.0,
            "epsEstimate": 1.0,
        }
    ]
    source.fetch_earnings_news.side_effect = lambda *args, **kwargs: [
        dict(item) for item in normalized_news
    ]
    source.fetch_company_news.side_effect = lambda *args, **kwargs: [
        dict(item) for item in normalized_news
    ]
    source.fetch_supply_chains.return_value = {}
    registry = DataSourceRegistry()
    registry.register(source)
    fetch_engine = _StageAdapter(
        config={
            "autoresearch": {
                "state_dir": str(tmp_path / "fetch-state"),
                "total_capital": 1000,
            }
        },
        strategies=[_NeverExitStrategy()],
        registry=registry,
    )
    return fetch_engine.data_acquisition.fetch_finnhub_data(FRIDAY.isoformat()), normalized_news


def _stage_real_strategy_candidate(tmp_path, strategy_name, data):
    from tradingagents.strategies.modules import get_paper_trade_strategies

    strategy = next(
        item for item in get_paper_trade_strategies() if item.name == strategy_name
    )
    candidates = strategy.screen(
        data, FRIDAY.isoformat(), strategy.get_default_params("30d")
    )
    assert candidates, f"production-shaped {strategy_name} data produced no candidate"
    candidate = candidates[0]
    state_dir = str(tmp_path / f"stage-{strategy_name}")
    config = _config()
    config["autoresearch"].update({"state_dir": state_dir, "horizon": "30d"})
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert lifecycle.snapshot is not None
        engine = _StageAdapter(
            config=config,
            strategies=[strategy],
            ledger=ledger,
        )
        shared_signal = {
            "ticker": candidate.ticker,
            "direction": candidate.direction,
            "score": candidate.score,
            "strategy": strategy_name,
            "metadata": candidate.metadata,
            "event_key": candidate.event_key,
            "source_event_keys": candidate.source_event_keys,
            "strategy_tags": candidate.strategy_tags,
            "risk_tags": candidate.risk_tags,
            "journal_only": candidate.journal_only,
        }
        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            return_value=[],
        ):
            result = engine.screen_and_stage(
                FRIDAY.isoformat(),
                {
                    "_execution_reference_bars": {
                        candidate.ticker: _bar(candidate.ticker, FRIDAY)
                    }
                },
                [shared_signal],
                {},
                {},
                None,
                lifecycle.snapshot,
            )
        assert len(result["signals"]) == 1
        assert result["signals"][0]["strategy"] == strategy_name
        return candidate, result
    finally:
        ledger.close()


def test_production_finnhub_earnings_normalization_stages_real_candidate(tmp_path):
    payload, _ = _production_finnhub_payload(tmp_path)

    assert payload["transcripts"][0]["published_at"] == "2026-07-31T19:00:00+00:00"
    _stage_real_strategy_candidate(tmp_path, "earnings_call", {"finnhub": payload})


def test_production_finnhub_supply_chain_normalization_stages_real_candidate(
    tmp_path,
):
    payload, normalized_news = _production_finnhub_payload(tmp_path)

    assert normalized_news[0]["published_at"] == "2026-07-31T19:00:00+00:00"
    _stage_real_strategy_candidate(tmp_path, "supply_chain", {"finnhub": payload})


def test_production_usaspending_availability_stages_real_candidate(tmp_path):
    import httpx
    from tradingagents.strategies.data_sources.usaspending_source import (
        USASpendingSource,
    )

    payload = {
        "page_metadata": {"page": 1, "hasNext": False},
        "results": [
            {
                "Award ID": "AWARD-1",
                "generated_internal_id": "CONT_AWARD_1",
                "Base Obligation Date": "2026-07-30",
                "Recipient Name": "Lockheed Martin",
                "Recipient UEI": "H7PNSVNN5827",
                "Award Amount": 50_000_000,
                "Awarding Agency": "DOD",
                "Start Date": "2026-07-01",
                "Last Modified Date": "2026-07-30",
                "Description": "Production contract",
            }
        ],
    }
    source = USASpendingSource()
    with patch(
        "tradingagents.strategies.data_sources.http_client.httpx_request",
        side_effect=lambda *a, **kw: httpx.Response(200, json=payload),
    ):
        contracts = source.search_contracts(
            date_from="2026-07-01", date_to=FRIDAY.isoformat()
        )

    assert contracts[0]["last_modified_date"] == "2026-07-30"
    registry = MagicMock()
    registry.get.side_effect = lambda name: source if name == "usaspending" else None
    source.get_recent_large_contracts = MagicMock(return_value=contracts)
    fetch_engine = _StageAdapter(
        config={"autoresearch": {"state_dir": str(tmp_path / "usa-fetch")}},
        strategies=[_NeverExitStrategy()],
        registry=registry,
    )
    payload = fetch_engine.data_acquisition.fetch_usaspending_data(FRIDAY.isoformat())
    _stage_real_strategy_candidate(tmp_path, "govt_contracts", {"usaspending": payload})


def test_exit_specs_cover_each_lot_once_and_replay_without_duplicates(tmp_path):
    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"]["state_dir"] = state_dir
    config["autoresearch"]["horizon"] = "30d"
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("2000")
    )
    try:
        _open_long(ledger, "AAPL", 2)
        _open_long(ledger, "AAPL", 3)
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        args = (
            FRIDAY,
            session_close(FRIDAY),
            MONDAY,
            {"AAPL": _bar("AAPL", FRIDAY, open_="99", close="100")},
            {},
            "30d",
        )

        specs, cancellations = engine._build_exit_specs(*args)
        assert cancellations == []
        assert len(specs) == 2
        assert sum(intent.requested_qty for intent, _ in specs) == 5
        ownership = [ownership for _, ownership in specs]
        assert len({lot_id for owned in ownership for lot_id, _ in owned}) == 2
        assert sum(quantity for owned in ownership for _, quantity in owned) == 5

        for intent, owned in specs:
            ledger.stage_exit_intent(intent, owned)

        replay_specs, replay_cancellations = engine._build_exit_specs(*args)
        pending = ledger.pending_exit_intents("AAPL")
        durable_ownership = ledger.connection.execute(
            "SELECT lot_id, quantity FROM exit_intent_lots ORDER BY lot_id"
        ).fetchall()
        assert replay_specs == []
        assert replay_cancellations == []
        assert len(pending) == 2
        assert sum(intent.requested_qty for intent in pending) == 5
        assert len({row["lot_id"] for row in durable_ownership}) == 2
        assert sum(row["quantity"] for row in durable_ownership) == 5
    finally:
        ledger.close()


def test_screen_and_stage_persists_all_events_partitions_late_and_replays(tmp_path):
    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"]["state_dir"] = state_dir
    config["autoresearch"]["horizon"] = "30d"
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        friday_source = FakePriceSource(
            adjusted={
                ("SPY", FRIDAY): Decimal("649"),
                ("BIL", FRIDAY): Decimal("91"),
            }
        )
        lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            friday_source,
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert lifecycle.snapshot is not None
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        reference = _bar("AAPL", FRIDAY, open_="99", close="100")
        signals = [
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 2.0,
                "strategy": "strategy",
                "metadata": {
                    "event_key": "timely-event",
                    "observed_at": "2026-07-31T19:30:00+00:00",
                    "llm_analysis": {"conviction": 0.7},
                },
            },
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 2.5,
                "strategy": "strategy",
                "metadata": {
                    "event_key": "second-timely-event",
                    "observed_at": "2026-07-31T19:45:00+00:00",
                },
            },
            {
                "ticker": "AAPL",
                "direction": "long",
                "score": 3.0,
                "strategy": "strategy",
                "metadata": {
                    "event_key": "late-event",
                    "observed_at": "2026-07-31T20:30:00+00:00",
                },
            },
        ]
        recommendation = TradeRecommendation(
            "AAPL", "long", 0.20, 0.8, "test", ["strategy"]
        )
        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            return_value=[recommendation],
        ):
            result = engine.screen_and_stage(
                FRIDAY.isoformat(),
                {"_execution_reference_bars": {"AAPL": reference}},
                signals,
                {"overall_regime": "normal"},
                {},
                None,
                lifecycle.snapshot,
            )

        records = ledger.read_signals(FRIDAY, FRIDAY)
        intents = ledger.pending_intents(MONDAY)
        assert len(records) == 3
        assert len(result["cutoff_late"]) == 1
        assert len(intents) == 1
        timely_signal_ids = {
            record.signal_id
            for record in records
            if record.event_key in {"timely-event", "second-timely-event"}
        }
        assert set(intents[0].signal_ids) == timely_signal_ids
        assert ledger.read_fills() == []

        signals[0]["metadata"]["llm_analysis"] = {"conviction": 0.1}
        replay = engine.screen_and_stage(
            FRIDAY.isoformat(),
            {"_execution_reference_bars": {"AAPL": reference}},
            signals,
            {"overall_regime": "normal"},
            {},
            None,
            lifecycle.snapshot,
        )
        assert replay["replayed"]
        assert len(ledger.read_signals(FRIDAY, FRIDAY)) == 3
        assert len(ledger.pending_intents(MONDAY)) == 1
    finally:
        ledger.close()


def _policy_enabled_staging_fixture(tmp_path):
    state_dir = str(tmp_path / "state")
    config = DEFAULT_GENERATION_CONFIG.to_dict()
    config["state_dir"] = state_dir
    config["horizon"] = "30d"
    config["total_capital"] = 5000
    config["paper_trade"] = {"portfolio_committee_enabled": False}
    profile = SIZE_PROFILES["5k"]
    config["risk_gate"].update(
        {
            "max_positions": profile.max_positions,
            "max_position_pct": profile.max_position_pct,
            "min_position_value": profile.min_position_value,
            "long_only": True,
        }
    )
    wrapped = {"autoresearch": config}
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("5000")
    )
    lifecycle = SessionExecutor(
        ledger, wrapped, size_profile=profile
    ).execute_open_and_mark(
        FRIDAY,
        "epoch",
        FakePriceSource(
            adjusted={
                ("SPY", FRIDAY): Decimal("649"),
                ("BIL", FRIDAY): Decimal("91"),
                ("VTI", FRIDAY): Decimal("299"),
                ("VT", FRIDAY): Decimal("129"),
            }
        ),
        {},
        datetime(2026, 7, 31, 22, tzinfo=UTC),
    )
    assert lifecycle.snapshot is not None
    engine = _StageAdapter(
        config=wrapped,
        strategies=[_NeverExitStrategy()],
        ledger=ledger,
    )
    candidate = {
        "ticker": "AAPL",
        "direction": "long",
        "score": 2.0,
        "strategy": "strategy",
        "event_key": "event-aapl",
        "source_event_keys": ("native-aapl",),
        "strategy_tags": ("strategy",),
        "risk_tags": ("event:aapl",),
        "metadata": {
            "event_key": "event-aapl",
            "observed_at": "2026-07-31T19:30:00+00:00",
        },
    }
    call = {
        "trading_date": FRIDAY.isoformat(),
        "data": {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
        "shared_signals": [candidate],
        "shared_regime": {},
        "enrichment": {"profiles": {"AAPL": {"sector": "Technology"}}},
        "size_profile": profile,
        "marked_account": lifecycle.snapshot,
    }
    return ledger, engine, call


def test_rounded_zero_policy_allocation_does_not_abort_other_staging(tmp_path):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    # The real fallback committee trims AAPL to 0.1, leaving a raw 3e-9
    # strategy allocation for MSFT that rounds to zero at policy precision.
    call["size_profile"] = replace(
        call["size_profile"], max_strategy_exposure_pct=0.100000003
    )
    second = deepcopy(call["shared_signals"][0])
    second.update(
        ticker="MSFT", event_key="event-msft",
        source_event_keys=("native-msft",), risk_tags=("event:msft",),
        metadata={"event_key": "event-msft", "observed_at": "2026-07-31T19:30:00+00:00"},
    )
    call["shared_signals"].append(second)
    call["data"]["_execution_reference_bars"]["MSFT"] = _bar("MSFT", FRIDAY)
    call["enrichment"]["profiles"]["MSFT"] = {"sector": "Technology"}
    call["annualized_volatility_evidence"] = {"AAPL": 0.31, "MSFT": 0.31}

    try:
        before = ledger.account_state()
        result = engine.screen_and_stage(**call)

        assert len(result["intents_staged"]) == 1
        intents = ledger.pending_intents(MONDAY)
        assert len(intents) == 1
        assert intents[0].requested_qty == 4  # $500 approval / $101 reference close.
        assert ledger.signals_for_intent(intents[0].intent_id)[0].ticker == "AAPL"
        decisions = {
            row["ticker"]: row
            for row in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]
        }
        assert decisions["AAPL"]["decision"] == "trimmed"
        assert decisions["AAPL"]["approved_weight"] == 0.1
        assert decisions["MSFT"]["decision"] == "rejected"
        assert decisions["MSFT"]["reason"] == "strategy:strategy"
        assert decisions["MSFT"]["approved_weight"] == 0.0
        assert ledger.account_state() == before
        assert ledger.read_fills() == []
        assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")

        replay = engine.screen_and_stage(**call)
        assert replay["replayed"] is True
        assert ledger.pending_intents(MONDAY) == intents
        assert {
            row["ticker"]: row
            for row in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]
        } == decisions
    finally:
        ledger.close()


@pytest.mark.parametrize("zero_first", [True, False])
@pytest.mark.parametrize("all_zero", [False, True])
def test_zero_share_candidate_is_audited_without_aborting_other_staging(
    tmp_path, zero_first, all_zero
):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    call["annualized_volatility_evidence"] = {"AAPL": 0.31, "MSFT": 0.31}
    second = deepcopy(call["shared_signals"][0])
    second.update(
        ticker="MSFT", event_key="event-msft",
        source_event_keys=("native-msft",), risk_tags=("event:msft",),
        metadata={"event_key": "event-msft", "observed_at": "2026-07-31T19:30:00+00:00"},
    )
    call["shared_signals"].append(second)
    call["data"]["_execution_reference_bars"].update({
        "AAPL": _bar("AAPL", FRIDAY, open_="600", close="600"),
        "MSFT": _bar(
            "MSFT", FRIDAY,
            open_="600" if all_zero else "100",
            close="600" if all_zero else "100",
        ),
    })
    call["enrichment"]["profiles"]["MSFT"] = {"sector": "Technology"}

    def synthesize_horizon(committee, **_kwargs):
        tickers = ("AAPL", "MSFT") if zero_first else ("MSFT", "AAPL")
        return [
            TradeRecommendation(
                ticker, "long", 0.10, 0.8, "test", ["strategy"],
                event_key=f"event-{ticker.lower()}",
                source_event_keys=(f"native-{ticker.lower()}",),
                strategy_tags=("strategy",), risk_tags=(f"event:{ticker.lower()}",),
            ) for ticker in tickers
        ]

    try:
        before = ledger.account_state()
        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            new=synthesize_horizon,
        ):
            result = engine.screen_and_stage(**call)
        assert len(result["intents_staged"]) == (0 if all_zero else 1)
        intents = ledger.pending_intents(MONDAY)
        assert len(intents) == (0 if all_zero else 1)
        if not all_zero:
            assert intents[0].requested_qty == 4
            assert ledger.signals_for_intent(intents[0].intent_id)[0].ticker == "MSFT"
        assert ledger.account_state() == before
        assert ledger.read_fills() == []
        decisions = {
            row["ticker"]: row
            for row in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]
        }
        assert decisions["AAPL"]["decision"] == "rejected"
        assert decisions["MSFT"]["decision"] == ("rejected" if all_zero else "accepted")
        assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
        replay = engine.screen_and_stage(**call)
        assert replay["replayed"] is True
        assert ledger.pending_intents(MONDAY) == intents
        assert {
            row["ticker"]: row
            for row in ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")["policy_decisions"]
        } == decisions
    finally:
        ledger.close()


@pytest.mark.parametrize("evidence_argument", ["omitted", "none"])
def test_fresh_policy_staging_requires_explicit_volatility_evidence(
    tmp_path, evidence_argument
):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    try:
        if evidence_argument == "none":
            call["annualized_volatility_evidence"] = None
        with pytest.raises(ValueError, match="annualized volatility evidence"):
            engine.screen_and_stage(**call)
        assert not ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
    finally:
        ledger.close()


@pytest.mark.parametrize("missing", ["current", "pending", "candidate"])
def test_fresh_policy_staging_requires_complete_volatility_evidence(tmp_path, missing):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    held = {
        "ticker": "HELD",
        "direction": "long",
        "marked_value": Decimal("500"),
        "sector": "Technology",
        "strategy_tags": ("strategy",),
        "risk_tags": ("event:held",),
    }
    pending = {
        **held,
        "ticker": "PENDING",
        "eligible_session": MONDAY,
    }
    current_rows = (held,) if missing == "current" else ()
    pending_rows = (pending,) if missing == "pending" else ()
    evidence = {"AAPL": 0.31, "HELD": 0.32, "PENDING": 0.33}
    evidence.pop(
        {"current": "HELD", "pending": "PENDING", "candidate": "AAPL"}[missing]
    )
    call["annualized_volatility_evidence"] = evidence
    try:
        with (
            patch.object(
                ledger, "policy_open_lot_projection", return_value=current_rows
            ),
            patch.object(
                ledger, "policy_pending_entry_projection", return_value=pending_rows
            ),
        ):
            if missing == "candidate":
                with pytest.raises(ValueError, match="annualized volatility evidence"):
                    engine.screen_and_stage(**call)
                assert not ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
            else:
                engine.screen_and_stage(**call)
                assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
    finally:
        ledger.close()


def test_short_cache_cannot_fabricate_floor_when_staging_evidence_is_absent(
    tmp_path,
):
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    engine.data_acquisition.price_cache["AAPL"] = pd.DataFrame({"Close": [100.0] * 12})
    try:
        with pytest.raises(ValueError, match="annualized volatility evidence"):
            engine.screen_and_stage(**call)
        assert not ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")
    finally:
        ledger.close()


def test_profile_bound_policy_stages_with_provenance_and_revalidates_at_fill(
    tmp_path,
) -> None:
    state_dir = str(tmp_path / "state")
    config = DEFAULT_GENERATION_CONFIG.to_dict()
    config["state_dir"] = state_dir
    config["horizon"] = "30d"
    config["total_capital"] = 5000
    config["paper_trade"] = {"portfolio_committee_enabled": False}
    profile = SIZE_PROFILES["5k"]
    config["risk_gate"].update(
        {
            "max_positions": profile.max_positions,
            "max_position_pct": profile.max_position_pct,
            "min_position_value": profile.min_position_value,
            "long_only": True,
        }
    )
    wrapped = {"autoresearch": config}
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("5000")
    )
    try:
        friday = SessionExecutor(
            ledger, wrapped, size_profile=profile
        ).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                    ("VTI", FRIDAY): Decimal("299"),
                    ("VT", FRIDAY): Decimal("129"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert friday.snapshot is not None
        engine = _StageAdapter(
            config=wrapped,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        candidate = {
            "ticker": "AAPL",
            "direction": "long",
            "score": 2.0,
            "strategy": "strategy",
            "event_key": "event-aapl",
            "source_event_keys": ("native-aapl",),
            "strategy_tags": ("strategy",),
            "risk_tags": ("event:aapl",),
            "metadata": {
                "event_key": "event-aapl",
                "observed_at": "2026-07-31T19:30:00+00:00",
            },
        }

        def committee_output(weight: float):
            def synthesize_horizon(committee, **_kwargs):
                return [
                    TradeRecommendation(
                        "AAPL",
                        "long",
                        weight,
                        0.8,
                        "test",
                        ["strategy"],
                        event_key="event-aapl",
                        source_event_keys=("native-aapl",),
                        strategy_tags=("strategy",),
                        risk_tags=("event:aapl",),
                    )
                ]

            return synthesize_horizon

        with (
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                new=committee_output(0.04),
            ),
            patch.object(
                ledger,
                "stage_intent",
                side_effect=RuntimeError("staging crash"),
            ),
            pytest.raises(RuntimeError, match="staging crash"),
        ):
            engine.screen_and_stage(
                FRIDAY.isoformat(),
                {"_execution_reference_bars": {"AAPL": _sip_bar("AAPL", FRIDAY)}},
                [candidate],
                {},
                {"profiles": {"AAPL": {"sector": "Technology"}}},
                profile,
                friday.snapshot,
                annualized_volatility_evidence={"AAPL": 0.31},
            )
        assert ledger.pending_intents(MONDAY) == []

        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            new=committee_output(0.03),
        ):
            result = engine.screen_and_stage(
                FRIDAY.isoformat(),
                {"_execution_reference_bars": {"AAPL": _sip_bar("AAPL", FRIDAY)}},
                [candidate],
                {},
                {"profiles": {"AAPL": {"sector": "Technology"}}},
                profile,
                friday.snapshot,
                annualized_volatility_evidence={"AAPL": 0.31},
            )
        assert len(result["intents_staged"]) == 1
        decision = ledger.committee_decision(FRIDAY, "epoch", "foundation-30d")
        assert decision is not None
        assert len(decision["policy_decisions"]) == 1
        assert ledger.staging_completed(FRIDAY, "epoch", "foundation-30d")

        replay_engine = _StageAdapter(
            config=deepcopy(wrapped),
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        assert replay_engine.data_acquisition.price_cache == {}
        replay = replay_engine.screen_and_stage(
            FRIDAY.isoformat(),
            {"_execution_reference_bars": {}},
            [],
            {},
            {},
            profile,
            friday.snapshot,
        )
        assert replay["replayed"] is True

        monday = SessionExecutor(
            ledger, wrapped, size_profile=profile
        ).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource(
                {("AAPL", MONDAY): _sip_bar("AAPL", MONDAY)},
                adjusted={
                    ("SPY", MONDAY): Decimal("650"),
                    ("BIL", MONDAY): Decimal("91.1"),
                    ("VTI", MONDAY): Decimal("300"),
                    ("VT", MONDAY): Decimal("130"),
                },
            ),
            {},
            PROCESSED,
        )
        assert monday.valid
        assert ledger.intent(result["intents_staged"][0]).status == "filled"
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("borrow_rate", "expected_status", "expected_reason"),
    (
        (None, "rejected", "portfolio_policy:borrow_unavailable"),
        (Decimal("0.01"), "filled", ""),
    ),
)
def test_short_stages_without_borrow_but_fill_requires_bound_availability(
    tmp_path, borrow_rate, expected_status: str, expected_reason: str
) -> None:
    state_dir = str(tmp_path / expected_status)
    config = DEFAULT_GENERATION_CONFIG.to_dict()
    config["state_dir"] = state_dir
    config["horizon"] = "3m"
    config["total_capital"] = 50_000
    config["paper_trade"] = {"portfolio_committee_enabled": False}
    profile = SIZE_PROFILES["50k"]
    config["risk_gate"].update(
        {
            "max_positions": profile.max_positions,
            "max_position_pct": profile.max_position_pct,
            "min_position_value": profile.min_position_value,
            "long_only": False,
        }
    )
    wrapped = {"autoresearch": config}
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("50000")
    )
    try:
        friday = SessionExecutor(
            ledger, wrapped, size_profile=profile
        ).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                    ("VTI", FRIDAY): Decimal("299"),
                    ("VT", FRIDAY): Decimal("129"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert friday.snapshot is not None
        engine = _StageAdapter(
            config=wrapped,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        staged = engine.screen_and_stage(
            FRIDAY.isoformat(),
            {"_execution_reference_bars": {"MSFT": _sip_bar("MSFT", FRIDAY)}},
            [
                {
                    "ticker": "MSFT",
                    "direction": "short",
                    "score": 2.0,
                    "strategy": "strategy",
                    "event_key": "event-msft-short",
                    "source_event_keys": ("native-msft",),
                    "strategy_tags": ("strategy",),
                    "risk_tags": ("event:msft-short",),
                    "metadata": {
                        "event_key": "event-msft-short",
                        "observed_at": "2026-07-31T19:30:00+00:00",
                        "llm_analysis": {"conviction": 0.9},
                    },
                }
            ],
            {},
            {"profiles": {"MSFT": {"sector": "Technology"}}},
            profile,
            friday.snapshot,
            annualized_volatility_evidence={"MSFT": 0.31},
        )
        assert len(staged["intents_staged"]) == 1
        intent_id = staged["intents_staged"][0]

        result = SessionExecutor(
            ledger, wrapped, size_profile=profile
        ).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource(
                {("MSFT", MONDAY): _sip_bar("MSFT", MONDAY)},
                adjusted={
                    ("SPY", MONDAY): Decimal("650"),
                    ("BIL", MONDAY): Decimal("91.1"),
                    ("VTI", MONDAY): Decimal("300"),
                    ("VT", MONDAY): Decimal("130"),
                },
            ),
            {"MSFT": borrow_rate},
            PROCESSED,
        )
        assert result.valid
        assert ledger.intent(intent_id).status == expected_status
        row = ledger.connection.execute(
            "SELECT terminal_reason FROM order_intents WHERE intent_id = ?",
            (intent_id,),
        ).fetchone()
        if expected_reason:
            assert row["terminal_reason"] == expected_reason
    finally:
        ledger.close()


def test_screen_and_stage_reuses_first_observation_context_across_retry_and_repeat(
    tmp_path,
):
    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"]["state_dir"] = state_dir
    config["autoresearch"]["horizon"] = "30d"
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        friday = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert friday.snapshot is not None
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        first = {
            "ticker": "AAPL",
            "direction": "long",
            "score": 2.0,
            "strategy": "strategy",
            "metadata": {
                "event_key": "immutable-catalyst",
                "observed_at": "2026-07-31T19:30:00+00:00",
                "llm_analysis": {"conviction": 0.7, "rationale": "first"},
            },
        }
        common = {
            "trading_date": FRIDAY.isoformat(),
            "data": {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
            "shared_regime": {},
            "enrichment": {},
            "size_profile": None,
            "marked_account": friday.snapshot,
        }
        with patch.object(
            ledger,
            "record_committee_decision",
            side_effect=RuntimeError("committee crash"),
        ):
            with pytest.raises(RuntimeError, match="committee crash"):
                engine.screen_and_stage(shared_signals=[first], **common)

        changed = json.loads(json.dumps(first))
        changed["score"] = 9.0
        changed["metadata"]["llm_analysis"] = {
            "conviction": 0.1,
            "rationale": "changed",
        }
        first_recommendation = TradeRecommendation(
            "AAPL", "long", 0.20, 0.8, "first", ["strategy"]
        )
        with (
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                return_value=[first_recommendation],
            ),
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee._finalize_recommendations",
                return_value=[first_recommendation],
            ) as committee,
        ):
            retry = engine.screen_and_stage(shared_signals=[changed], **common)

        # Atomic TX 2 rolled back `first` cleanly on committee crash; retry records `changed`.
        committee_signal = committee.call_args.args[1][0]
        assert committee_signal["score"] == 9.0
        assert committee_signal["metadata"]["llm_analysis"]["conviction"] == 0.1
        assert len(retry["signals"]) == 1
        observation = ledger.signal_observation(retry["signals"][0]["signal_id"])
        assert observation is not None
        assert observation[2]["score"] == 9.0
        assert observation[2]["llm_conviction"] == 0.1
        assert len(retry["intents_staged"]) == 1
        first_intent_id = retry["intents_staged"][0]

        monday = SessionExecutor(ledger, config).execute_open_and_mark(
            MONDAY,
            "epoch",
            FakePriceSource(
                {("AAPL", MONDAY): _bar("AAPL", MONDAY)},
                adjusted={
                    ("SPY", MONDAY): Decimal("650"),
                    ("BIL", MONDAY): Decimal("91.1"),
                },
            ),
            {},
            PROCESSED,
        )
        assert monday.snapshot is not None
        repeat = json.loads(json.dumps(changed))
        repeat["metadata"]["observed_at"] = "2026-08-03T19:30:00+00:00"
        distinct = json.loads(json.dumps(repeat))
        distinct["ticker"] = "MSFT"
        distinct["metadata"]["event_key"] = "distinct-catalyst"
        distinct_recommendation = TradeRecommendation(
            "MSFT", "long", 0.20, 0.8, "distinct", ["strategy"]
        )
        with (
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                return_value=[distinct_recommendation],
            ),
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee._finalize_recommendations",
                return_value=[distinct_recommendation],
            ) as later_committee,
        ):
            later = engine.screen_and_stage(
                trading_date=MONDAY.isoformat(),
                data={
                    "_execution_reference_bars": {
                        "AAPL": _bar("AAPL", MONDAY),
                        "MSFT": _bar("MSFT", MONDAY),
                    }
                },
                shared_signals=[repeat, distinct],
                shared_regime={},
                enrichment={},
                size_profile=None,
                marked_account=monday.snapshot,
            )

        assert [
            item["ticker"] for item in later_committee.call_args.args[1]
        ] == ["MSFT"]
        later_entries = [
            intent_id
            for intent_id in later["intents_staged"]
            if ledger.intent(intent_id).side == "buy"
        ]
        assert len(later_entries) == 1
        assert later_entries[0] != first_intent_id
        assert {
            signal.ticker for signal in ledger.signals_for_intent(later_entries[0])
        } == {"MSFT"}
        assert ledger.intent(first_intent_id).status == "filled"
        aapl_buys = ledger.connection.execute(
            """SELECT i.intent_id FROM order_intents i
               JOIN intent_signals isg ON isg.intent_id = i.intent_id
               JOIN signals s ON s.signal_id = isg.signal_id
               WHERE i.side = 'buy' AND s.ticker = 'AAPL'"""
        ).fetchall()
        assert [row["intent_id"] for row in aapl_buys] == [first_intent_id]
        assert len(ledger.read_signals()) == 2
        original = ledger.signal_observation(retry["signals"][0]["signal_id"])
        assert original is not None
        assert original[0].reference_session == FRIDAY
        assert original[2]["score"] == 9.0
    finally:
        ledger.close()


def test_active_strategy_ignores_caller_event_key_and_requires_source_timing(tmp_path):
    from tradingagents.strategies.event_identity import (
        canonical_event_key,
    )

    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"]["state_dir"] = state_dir
    config["autoresearch"]["horizon"] = "30d"
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        assert lifecycle.snapshot is not None
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        metadata = {
            "year": 2026,
            "quarter": 2,
            "published_at": "2026-07-31T19:00:00+00:00",
            "event_key": "caller-controlled-bypass",
        }
        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            return_value=[],
        ):
            result = engine.screen_and_stage(
                trading_date=FRIDAY.isoformat(),
                data={"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
                shared_signals=[
                    {
                        "ticker": "AAPL",
                        "direction": "long",
                        "score": 1.0,
                        "strategy": "earnings_call",
                        "metadata": metadata,
                    }
                ],
                shared_regime={},
                enrichment={},
                size_profile=None,
                marked_account=lifecycle.snapshot,
            )

        assert result["signals"][0]["event_key"] == canonical_event_key(
            "earnings_call", "AAPL", metadata, FRIDAY
        )
        assert result["signals"][0]["event_key"] != "caller-controlled-bypass"
    finally:
        ledger.close()


@pytest.mark.parametrize(
    "metadata",
    [
        {"event_key": "event", "observed_at": "2026-07-31T19:00:00"},
        {"event_key": "event", "observed_at": "not-a-time"},
        {"event_key": "event", "event_at": "2026-07-31T19:00:00"},
        {"event_key": "event", "published_at": "not-a-time"},
    ],
)
def test_supplied_invalid_or_naive_candidate_timestamp_fails_closed(tmp_path, metadata):
    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"].update({"state_dir": state_dir, "horizon": "30d"})
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        signal = {
            "ticker": "AAPL",
            "direction": "long",
            "score": 1.0,
            "strategy": "strategy",
            "metadata": metadata,
        }
        with (
            patch(
                "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
                return_value=[],
            ),
            pytest.raises(ValueError, match="timestamp"),
        ):
            engine.screen_and_stage(
                FRIDAY.isoformat(),
                {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
                [signal],
                {},
                {},
                None,
                lifecycle.snapshot,
            )
        assert ledger.read_signals(FRIDAY, FRIDAY) == []
    finally:
        ledger.close()


def test_date_only_event_uses_end_of_date_and_is_same_session_cutoff_late(tmp_path):
    state_dir = str(tmp_path / "state")
    config = _config()
    config["autoresearch"].update({"state_dir": state_dir, "horizon": "30d"})
    ledger = PortfolioLedger(
        Path(state_dir) / "portfolio.db", "cohort", Decimal("1000")
    )
    try:
        lifecycle = SessionExecutor(ledger, config).execute_open_and_mark(
            FRIDAY,
            "epoch",
            FakePriceSource(
                adjusted={
                    ("SPY", FRIDAY): Decimal("649"),
                    ("BIL", FRIDAY): Decimal("91"),
                }
            ),
            {},
            datetime(2026, 7, 31, 22, tzinfo=UTC),
        )
        engine = _StageAdapter(
            config=config,
            strategies=[_NeverExitStrategy()],
            ledger=ledger,
        )
        with patch(
            "tradingagents.strategies.trading.portfolio_committee.PortfolioCommittee.synthesize_horizon",
            return_value=[],
        ):
            result = engine.screen_and_stage(
                FRIDAY.isoformat(),
                {"_execution_reference_bars": {"AAPL": _bar("AAPL", FRIDAY)}},
                [
                    {
                        "ticker": "AAPL",
                        "direction": "long",
                        "score": 1.0,
                        "strategy": "strategy",
                        "metadata": {
                            "event_key": "filing-date-event",
                            "file_date": FRIDAY.isoformat(),
                        },
                    }
                ],
                {},
                {},
                None,
                lifecycle.snapshot,
            )
        record = ledger.read_signals(FRIDAY, FRIDAY)[0]
        assert result["cutoff_late"] == [record.signal_id]
        assert record.event_at == datetime(2026, 7, 31, 23, 59, 59, 999999, UTC)
        assert ledger.pending_intents(MONDAY) == []
    finally:
        ledger.close()


@pytest.mark.parametrize("empty_signals", [False, True])
def test_timeout_held_policy_stage_persists_failed_committee_coverage_and_replay(tmp_path, monkeypatch, empty_signals):
    """Policy eligibility must not erase failed analysis when it removes every signal."""
    from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee
    ledger, engine, call = _policy_enabled_staging_fixture(tmp_path)
    engine.config["autoresearch"]["paper_trade"]["portfolio_committee_enabled"] = True
    call["annualized_volatility_evidence"] = {"AAPL":.31}
    signal = call["shared_signals"][0]
    signal["journal_only"] = True
    signal["metadata"].update(analysis_status="failed", analysis_failure_reason="model_deadline_exhausted",non_actionable_reason="model_sample_incomplete")
    if empty_signals:
        call["shared_signals"] = []
        call["model_coverage"] = {"complete":False,"reason":"model_deadline_exhausted"}
    def forbidden(*args, **kwargs):
        pytest.fail("Timeout-held policy staging must not call a model")
    monkeypatch.setattr(PortfolioCommittee,"_get_client",forbidden)
    try:
        result = engine.screen_and_stage(**call)
        status = result["committee_decision_status"]
        assert status["status"] == "failed"
        assert status["degraded"] is True
        assert status["reason"] == "model_deadline_exhausted"
        assert status["eligible_count"] == 0
        assert status["model_coverage"] == {"complete":False,"reason":"model_deadline_exhausted"}
        assert result["intents_staged"] == []
        accepted = ledger.committee_decision(FRIDAY,"epoch","foundation-30d")
        assert accepted["status"] == status
        replay = engine.screen_and_stage(**call)
        assert replay["replayed"] is True
        assert replay["committee_decision_status"] == status
        assert ledger.committee_decision(FRIDAY,"epoch","foundation-30d") == accepted
        assert ledger.pending_intents(MONDAY) == []
    finally:
        ledger.close()
