"""Wave 3 regression tests for ledger, metrics, and execution audit fixes (#113/#114)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock
import sqlite3

import httpx
import pytest

from tradingagents.strategies.execution import (
    BenchmarkObservation,
    CorporateAction,
    Fill,
    MarketBar,
    OrderIntent,
    SignalRecord,
    stable_id,
)
from tradingagents.strategies.execution.alpaca_daily_bar import (
    AlpacaBarFailure,
    AlpacaDailyBarResult,
    AlpacaHistoricalSIPSource,
    SOURCE as SIP_SOURCE,
)
from tradingagents.strategies.execution.price_source import (
    AlpacaSIPPriceSource,
    GovernedMarketDataError,
    SIPPriceError,
    YahooActionsBenchmarksSource,
    resolve_governed_bars,
)
from tradingagents.strategies.metrics.models import (
    CandidateInputIssue,
    MetricEpoch,
    OutcomeRecord,
    StrategyHealthRecord,
)
from tradingagents.strategies.metrics.service import MetricsService
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.orchestration.trading_calendar import (
    next_session,
    session_close,
    session_open,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)

UTC = timezone.utc
FRI = date(2026, 7, 31)
MON = date(2026, 8, 3)
TUE = date(2026, 8, 4)
WED = date(2026, 8, 5)
COHORT = "horizon_30d_size_5k"
COHORT_2 = "horizon_30d_size_10k"


def _sig(
    signal_id: str,
    ticker: str = "AAPL",
    direction: str = "long",
    session: date = FRI,
    epoch_id: str = "epoch-1",
    policy_id: str = "policy-1",
) -> SignalRecord:
    at = session_close(session)
    return SignalRecord(
        signal_id,
        epoch_id,
        policy_id,
        f"ev-{signal_id}",
        "earnings_call",
        ticker,
        direction,
        at,
        at,
        session,
        Decimal("100"),
        at,
        f"hash-{signal_id}",
    )


def _open_lot(
    ledger: PortfolioLedger,
    *,
    tag: str,
    ticker: str = "AAPL",
    side: str = "buy",
    qty: int = 100,
    price: Decimal = Decimal("100"),
    opened_session: date = FRI,
    borrow_rate: Decimal | None = None,
) -> str:
    sig_id = f"sig-{tag}"
    sig = _sig(
        sig_id,
        ticker=ticker,
        direction="long" if side == "buy" else "short",
        session=opened_session,
    )
    ledger.record_signal(sig)
    entry = OrderIntent(
        f"entry-{tag}",
        (sig_id,),
        ledger.cohort_id,
        side,
        qty,
        session_close(opened_session),
        opened_session,
        "next_session_open",
        "pending",
        None,
        None,
    )
    ledger.stage_intent(entry)
    fill_at = session_open(opened_session)
    ledger.apply_fill(
        entry,
        Fill(
            f"fill-{tag}",
            entry.intent_id,
            side,
            opened_session,
            fill_at,
            fill_at,
            price,
            price,
            qty,
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
        ),
        borrow_rate=borrow_rate,
    )
    row = ledger.connection.execute(
        "SELECT lot_id FROM lots WHERE fill_id = ?", (f"fill-{tag}",)
    ).fetchone()
    assert row is not None
    return str(row["lot_id"])


def _stage_exit(
    ledger: PortfolioLedger,
    *,
    tag: str,
    sig_id: str,
    lot_quantities: tuple[tuple[str, int], ...],
    side: str = "sell",
    eligible_session: date = MON,
    stop_price: Decimal | None = None,
) -> OrderIntent:
    qty = sum(q for _, q in lot_quantities)
    intent = OrderIntent(
        f"exit-{tag}",
        (sig_id,),
        ledger.cohort_id,
        side,
        qty,
        session_close(FRI),
        eligible_session,
        "resting_stop" if stop_price is not None else "next_session_open",
        "pending",
        stop_price,
        None,
    )
    ledger.stage_exit_intent(intent, lot_quantities)
    return intent


def _epoch(epoch_id: str = "epoch-1") -> MetricEpoch:
    return MetricEpoch(
        epoch_id=epoch_id,
        generation_id="gen-w3",
        generation_commit="a" * 40,
        behavior_hash="bh",
        config_hash="ch",
        metric_schema_version=2,
        execution_clock_version="1",
        pricing_version="raw-alpaca-sip-v1",
        cost_model_version="1",
        start_session=FRI,
        end_session=None,
        status="open",
        boundary_reason="",
    )


# ---------------------------------------------------------------------------
# Fix 1: Exact Python Decimal scaling for exit_intent_lots on splits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ratio_str", "expected_qty"),
    [
        ("1.15", 115),
        ("0.29", 29),
        ("0.57", 57),
        ("1.14", 114),
    ],
)
def test_split_scales_exit_intent_lots_with_exact_decimal_no_float64_truncation(
    tmp_path, ratio_str: str, expected_qty: int
) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        lot_id = _open_lot(ledger, tag="l1", qty=100, opened_session=FRI)
        exit_intent = _stage_exit(
            ledger,
            tag="e1",
            sig_id="sig-l1",
            lot_quantities=((lot_id, 100),),
            eligible_session=MON,
        )
        split = CorporateAction(
            f"split-{ratio_str}",
            "AAPL",
            MON,
            "split",
            Decimal(ratio_str),
            None,
            "fixture",
            session_close(MON),
            True,
        )
        events = ledger.apply_corporate_actions(MON, [split], session_close(MON))
        assert len(events) == 1 and not events[0].flagged

        lot_row = ledger.connection.execute(
            "SELECT original_qty, open_qty FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        intent_row = ledger.connection.execute(
            "SELECT requested_qty FROM order_intents WHERE intent_id = ?",
            (exit_intent.intent_id,),
        ).fetchone()
        alloc_row = ledger.connection.execute(
            "SELECT quantity FROM exit_intent_lots WHERE intent_id = ? AND lot_id = ?",
            (exit_intent.intent_id, lot_id),
        ).fetchone()
        assert tuple(lot_row) == (expected_qty, expected_qty)
        assert int(intent_row["requested_qty"]) == expected_qty
        assert int(alloc_row["quantity"]) == expected_qty

        # Closing fill must succeed cleanly without ValueError("exit fill does not match owned lot quantity").
        stored = ledger.intent(exit_intent.intent_id)
        assert stored is not None
        ledger.apply_fill(
            stored,
            Fill(
                f"fill-exit-{ratio_str}",
                stored.intent_id,
                "sell",
                MON,
                session_open(MON),
                session_close(MON),
                Decimal("90"),
                Decimal("90"),
                expected_qty,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        assert ledger.open_positions() == []
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Fix 2: prior_split filters pending exit intents to pre-split lots only + integrality
# ---------------------------------------------------------------------------


def test_prior_split_does_not_mutate_post_split_lot_exit_intents_or_stops(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        lot1 = _open_lot(
            ledger, tag="pre", qty=10, price=Decimal("100"), opened_session=FRI
        )
        lot2 = _open_lot(
            ledger, tag="post", qty=20, price=Decimal("50"), opened_session=MON
        )
        exit1 = _stage_exit(
            ledger,
            tag="pre",
            sig_id="sig-pre",
            lot_quantities=((lot1, 10),),
            eligible_session=MON,
            stop_price=Decimal("95"),
        )
        exit2 = _stage_exit(
            ledger,
            tag="post",
            sig_id="sig-post",
            lot_quantities=((lot2, 20),),
            eligible_session=TUE,
            stop_price=Decimal("45"),
        )
        prior_split = CorporateAction(
            "prior-split-2x",
            "AAPL",
            MON,
            "split",
            Decimal("2"),
            None,
            "fixture",
            session_close(TUE),
            True,
        )
        events = ledger.apply_corporate_actions(
            TUE, [prior_split], session_close(TUE), allow_prior=True
        )
        assert len(events) == 1 and not events[0].flagged

        # Pre-split lot1 and its exit intent are scaled 2:1.
        l1 = ledger.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE lot_id = ?", (lot1,)
        ).fetchone()
        assert int(l1["open_qty"]) == 20 and Decimal(l1["entry_price"]) == Decimal("50")
        stored1 = ledger.intent(exit1.intent_id)
        assert stored1 is not None
        assert stored1.requested_qty == 20 and stored1.stop_price == Decimal("47.5")
        alloc1 = ledger.connection.execute(
            "SELECT quantity FROM exit_intent_lots WHERE intent_id = ?", (exit1.intent_id,)
        ).fetchone()
        assert int(alloc1["quantity"]) == 20

        # Post-split lot2 and its exit intent/stop remain completely untouched.
        l2 = ledger.connection.execute(
            "SELECT open_qty, entry_price FROM lots WHERE lot_id = ?", (lot2,)
        ).fetchone()
        assert int(l2["open_qty"]) == 20 and Decimal(l2["entry_price"]) == Decimal("50")
        stored2 = ledger.intent(exit2.intent_id)
        assert stored2 is not None
        assert stored2.requested_qty == 20 and stored2.stop_price == Decimal("45")
        alloc2 = ledger.connection.execute(
            "SELECT quantity FROM exit_intent_lots WHERE intent_id = ?", (exit2.intent_id,)
        ).fetchone()
        assert int(alloc2["quantity"]) == 20
        adj2 = ledger.connection.execute(
            "SELECT COUNT(*) FROM intent_action_adjustments WHERE intent_id = ?",
            (exit2.intent_id,),
        ).fetchone()[0]
        assert adj2 == 0

        # Post-split lot2 exit executes cleanly without mismatch.
        ledger.apply_fill(
            stored2,
            Fill(
                "fill-exit-post",
                stored2.intent_id,
                "sell",
                TUE,
                session_open(TUE),
                session_close(TUE),
                Decimal("45"),
                Decimal("45"),
                20,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        remaining = ledger.open_exit_positions()
        assert len(remaining) == 1 and remaining[0]["lot_id"] == lot1
    finally:
        ledger.close()


def test_prior_split_state_errors_ignores_post_split_odd_qty_and_catches_original_qty_fractional(
    tmp_path,
) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        lot1 = _open_lot(ledger, tag="pre", qty=10, opened_session=FRI)
        lot2 = _open_lot(ledger, tag="post", qty=15, opened_session=MON)
        _stage_exit(
            ledger,
            tag="pre",
            sig_id="sig-pre",
            lot_quantities=((lot1, 10),),
            eligible_session=MON,
        )
        _stage_exit(
            ledger,
            tag="post",
            sig_id="sig-post",
            lot_quantities=((lot2, 15),),
            eligible_session=TUE,
        )
        rev_split = CorporateAction(
            "prior-rev",
            "AAPL",
            MON,
            "split",
            Decimal("0.5"),
            None,
            "fixture",
            session_close(TUE),
            True,
        )
        # Pre-split lot1 is 10 -> 5 (integral). Post-split lot2 (15) must NOT cause a false error!
        errors = ledger.corporate_action_batch_state_errors(
            TUE, (rev_split,), allow_prior=True
        )
        assert errors == ()
    finally:
        ledger.close()

    # Partial close leaving open_qty=10 from original_qty=15 -> 1:2 split makes original_qty=7.5 (fractional!).
    ledger2 = PortfolioLedger(tmp_path / "ledger2.db", COHORT, Decimal("50000"))
    try:
        lot_id = _open_lot(ledger2, tag="partial", qty=15, opened_session=FRI)
        part_exit = _stage_exit(
            ledger2,
            tag="part-close",
            sig_id="sig-partial",
            lot_quantities=((lot_id, 5),),
            eligible_session=MON,
        )
        ledger2.apply_fill(
            part_exit,
            Fill(
                "fill-part",
                part_exit.intent_id,
                "sell",
                MON,
                session_open(MON),
                session_close(MON),
                Decimal("100"),
                Decimal("100"),
                5,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        rev = CorporateAction(
            "rev-partial",
            "AAPL",
            TUE,
            "split",
            Decimal("0.5"),
            None,
            "fixture",
            session_close(TUE),
            True,
        )
        errs = ledger2.corporate_action_batch_state_errors(TUE, (rev,))
        # open_qty=10 * 0.5 = 5 is exact whole shares (no cash-in-lieu needed even though original_qty=15 * 0.5 = 7.5).
        assert errs == ()
        ledger2.apply_corporate_actions(TUE, [rev], session_close(TUE))
        row = ledger2.connection.execute(
            "SELECT original_qty, open_qty FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert (int(row["original_qty"]), int(row["open_qty"])) == (7, 5)
        # Missing cash-in-lieu reference price STILL fails closed when open_qty * ratio is fractional (5 * 0.5 = 2.5).
        rev2 = CorporateAction(
            "rev-partial-2",
            "AAPL",
            TUE,
            "split",
            Decimal("0.5"),
            None,
            "fixture",
            session_close(TUE),
            True,
        )
        errs2 = ledger2.corporate_action_batch_state_errors(TUE, (rev2,))
        assert any("missing cash-in-lieu reference price" in err for err in errs2)
    finally:
        ledger2.close()


# ---------------------------------------------------------------------------
# Fix 3: WAL visibility under immutable=True and no silent schema bypass
# ---------------------------------------------------------------------------


def test_readonly_open_with_immutable_true_sees_uncheckpointed_wal_frames(tmp_path) -> None:
    db_path = tmp_path / "generation.sqlite3"
    db = GenerationDB(db_path, shared_connection=True)
    try:
        assert db.shared_connection is not None
        # Disable autocheckpoint so new writes remain in -wal while writer stays open.
        db.shared_connection.execute("PRAGMA wal_autocheckpoint = 0")
        ledger_a = PortfolioLedger(db, COHORT, Decimal("5000"))
        store = MetricStore(db)
        store.save_epoch(_epoch())
        # Commit cohort B directly into WAL without checkpointing main file.
        ledger_b = PortfolioLedger(db, COHORT_2, Decimal("10000"))
        wal_path = tmp_path / "generation.sqlite3-wal"
        assert wal_path.exists() and wal_path.stat().st_size > 0
        main_before = db_path.read_bytes()

        # Both path-based and GenerationDB-based open_existing(..., immutable=True) must see WAL!
        ro_b = PortfolioLedger.open_existing(db_path, cohort_id=COHORT_2, immutable=True)
        try:
            assert ro_b.opening_cash() == Decimal("10000")
            assert ro_b.account_state().cash == Decimal("10000")
        finally:
            ro_b.close()

        ro_db = GenerationDB.open_readonly(db_path, immutable=True)
        try:
            ro_b2 = PortfolioLedger.open_existing(ro_db, cohort_id=COHORT_2, immutable=True)
            try:
                assert ro_b2.opening_cash() == Decimal("10000")
            finally:
                ro_b2.close()
            ro_store = MetricStore.open_existing(db_path, immutable=True)
            assert ro_store.load_epoch("epoch-1") == _epoch()
        finally:
            ro_db.close()

        # Main DB file bytes untouched by read-only readers.
        assert db_path.read_bytes() == main_before
        ledger_a.close()
        ledger_b.close()
    finally:
        db.close()


def test_open_existing_rejects_incomplete_schema_instead_of_bypassing_with_none(tmp_path) -> None:
    bad_db = tmp_path / "incomplete.sqlite3"
    conn = sqlite3.connect(bad_db)
    conn.execute(
        "CREATE TABLE schema_metadata (metadata_key TEXT PRIMARY KEY, metadata_value TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schema_metadata VALUES ('schema_version', '3')")
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="incomplete"):
        PortfolioLedger.open_existing(bad_db, cohort_id=COHORT)


# ---------------------------------------------------------------------------
# Fix 4: stage_exit_intent supports forward and reverse split-adjusted replay
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("initial_qty", "ratio", "expected_qty"),
    [
        (10, Decimal("2"), 20),       # forward split
        (20, Decimal("0.5"), 10),     # reverse split
    ],
)
def test_stage_exit_intent_replays_after_forward_and_reverse_split(
    tmp_path, initial_qty: int, ratio: Decimal, expected_qty: int
) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        lot_id = _open_lot(ledger, tag="l1", qty=initial_qty, opened_session=FRI)
        exit_intent = _stage_exit(
            ledger,
            tag="e1",
            sig_id="sig-l1",
            lot_quantities=((lot_id, initial_qty),),
            eligible_session=MON,
            stop_price=Decimal("90"),
        )
        split = CorporateAction(
            f"split-{ratio}",
            "AAPL",
            MON,
            "split",
            ratio,
            None,
            "fixture",
            session_close(MON),
            True,
        )
        ledger.apply_corporate_actions(MON, [split], session_close(MON))

        # Replaying pre-split exit intent + pre-split lot allocation must succeed idempotently.
        ledger.stage_exit_intent(exit_intent, ((lot_id, initial_qty),))
        stored = ledger.intent(exit_intent.intent_id)
        assert stored is not None
        assert stored.requested_qty == expected_qty
        alloc = ledger.connection.execute(
            "SELECT quantity FROM exit_intent_lots WHERE intent_id = ? AND lot_id = ?",
            (exit_intent.intent_id, lot_id),
        ).fetchone()
        assert int(alloc["quantity"]) == expected_qty

        # Conflicting lot allocation replay must still raise LedgerConflictError.
        lot2 = _open_lot(ledger, tag="l2", qty=initial_qty, opened_session=FRI)
        with pytest.raises(LedgerConflictError, match="conflicting exit lot ownership"):
            ledger.stage_exit_intent(
                exit_intent, ((lot_id, initial_qty - 2), (lot2, 2))
            )
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Fix 5: _active_p0_session prevents cross-cohort mark lookahead + adjusted = 0
# ---------------------------------------------------------------------------


def test_active_p0_session_prevents_cross_cohort_mark_lookahead_and_filters_adjusted_marks(
    tmp_path,
) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3", shared_connection=True)
    c1 = PortfolioLedger(db, COHORT, Decimal("50000"))
    c2 = PortfolioLedger(db, COHORT_2, Decimal("50000"))
    try:
        _open_lot(c1, tag="c1", qty=10, price=Decimal("100"), opened_session=FRI)
        _open_lot(c2, tag="c2", qty=10, price=Decimal("100"), opened_session=FRI)
        fri_bar = MarketBar(
            "AAPL",
            FRI,
            Decimal("100"),
            Decimal("103"),
            Decimal("99"),
            Decimal("102"),
            SIP_SOURCE,
            session_close(FRI),
            False,
        )
        c1.mark(FRI, {"AAPL": fri_bar}, "epoch-1", session_close(FRI))
        c2.mark(FRI, {"AAPL": fri_bar}, "epoch-1", session_close(FRI))

        # Cohort 1 completes MON and persists MON close mark = 130 into shared marks table.
        mon_bar = MarketBar(
            "AAPL",
            MON,
            Decimal("103"),
            Decimal("131"),
            Decimal("102"),
            Decimal("130"),
            SIP_SOURCE,
            session_close(MON),
            False,
        )
        c1.mark(MON, {"AAPL": mon_bar}, "epoch-1", session_close(MON))
        c1.record_session_complete(MON, session_close(MON))

        # During Cohort 2's active P0 for MON, account_state() MUST NOT look ahead to MON close (130).
        c2._active_p0_session = MON
        acct_p0 = c2.account_state()
        assert acct_p0.long_market_value == Decimal("1020")  # 10 * 102 (FRI close)

        # Also test apply_fill() return during P0 does not leak MON close mark!
        sig_msft = _sig("sig-msft", ticker="MSFT", session=FRI)
        c2.record_signal(sig_msft)
        msft_intent = OrderIntent(
            "intent-msft",
            ("sig-msft",),
            COHORT_2,
            "buy",
            5,
            session_close(FRI),
            MON,
            "next_session_open",
            "pending",
            None,
            None,
        )
        c2.stage_intent(msft_intent)
        post_fill_state = c2.apply_fill(
            msft_intent,
            Fill(
                "fill-msft",
                "intent-msft",
                "buy",
                MON,
                session_open(MON),
                session_open(MON),
                Decimal("200"),
                Decimal("200"),
                5,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        # AAPL valued at FRI close (102 * 10 = 1020), MSFT at open fill price (200 * 5 = 1000).
        assert post_fill_state.long_market_value == Decimal("2020")

        # After P0 ends, Cohort 2 sees MON close mark normally.
        c2._active_p0_session = None
        assert c2.account_state().long_market_value == Decimal("2300")  # 10*130 + 5*200

        # An adjusted=1 mark row must be ignored by both _open_lots and _snapshot_account.
        c2.connection.execute(
            """INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
               VALUES ('adj-tue', 'AAPL', ?, '999', '999', '999', '999', 'bad', ?, 1)""",
            (TUE.isoformat(), session_close(TUE).isoformat()),
        )
        # Account state must ignore adjusted=1 TUE mark and keep raw MON mark (130).
        assert c2.account_state().long_market_value == Decimal("2300")
        with pytest.raises(ValueError, match="missing persisted mark"):
            c2.snapshot_account(TUE, "epoch-1", session_close(TUE))
    finally:
        c1.close()
        c2.close()
        db.close()


# ---------------------------------------------------------------------------
# Fix 6: Shared-table retries allow differing observed_at/fetched_at, reject economic conflict
# ---------------------------------------------------------------------------


def test_shared_tables_allow_later_observation_timestamp_and_reject_economic_conflicts(
    tmp_path,
) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3", shared_connection=True)
    c1 = PortfolioLedger(db, COHORT, Decimal("50000"))
    c2 = PortfolioLedger(db, COHORT_2, Decimal("50000"))
    try:
        t1 = session_close(MON) + timedelta(minutes=20)
        t2 = session_close(MON) + timedelta(minutes=35)
        bar1 = MarketBar(
            "AAPL",
            MON,
            Decimal("100"),
            Decimal("105"),
            Decimal("99"),
            Decimal("104"),
            SIP_SOURCE,
            t1,
            False,
        )
        bar2_same = MarketBar(
            "AAPL",
            MON,
            Decimal("100"),
            Decimal("105"),
            Decimal("99"),
            Decimal("104"),
            SIP_SOURCE,
            t2,
            False,
        )
        c1.record_marks(MON, {"AAPL": bar1}, t1, persist_all=True)
        # Same economic OHLC + source with later fetched_at succeeds and keeps first observed_at.
        c2.record_marks(MON, {"AAPL": bar2_same}, t2, persist_all=True)
        assert c1.read_marks(MON)["AAPL"].fetched_at == t1

        # Differing open/high/low/close MUST fail closed with LedgerConflictError!
        for field, bad_val in (
            ("open", Decimal("101")),
            ("high", Decimal("106")),
            ("low", Decimal("98")),
            ("close", Decimal("103")),
        ):
            kwargs = {
                "open": Decimal("100"),
                "high": Decimal("105"),
                "low": Decimal("99"),
                "close": Decimal("104"),
                field: bad_val,
            }
            bad_bar = MarketBar(
                "AAPL",
                MON,
                kwargs["open"],
                kwargs["high"],
                kwargs["low"],
                kwargs["close"],
                SIP_SOURCE,
                t2,
                False,
            )
            with pytest.raises(LedgerConflictError, match="conflicting marks"):
                c2.record_marks(MON, {"AAPL": bad_bar}, t2, persist_all=True)

        # Shared benchmark_observations: later observed_at succeeds, differing close conflicts.
        obs1 = BenchmarkObservation(
            stable_id("bench", COHORT, "epoch-1", "SPY", MON),
            COHORT,
            "epoch-1",
            MON,
            "SPY",
            Decimal("500"),
            "paired_total_return_index_v2",
            "yfinance-adjusted",
            t1,
            True,
            "",
        )
        obs2 = BenchmarkObservation(
            stable_id("bench", COHORT_2, "epoch-1", "SPY", MON),
            COHORT_2,
            "epoch-1",
            MON,
            "SPY",
            Decimal("500"),
            "paired_total_return_index_v2",
            "yfinance-adjusted",
            t2,
            True,
            "",
        )
        c1.record_benchmark_observation(obs1)
        c2.record_benchmark_observation(obs2)

        bad_obs = BenchmarkObservation(
            stable_id("bench", COHORT_2, "epoch-1", "SPY", MON),
            COHORT_2,
            "epoch-1",
            MON,
            "SPY",
            Decimal("501"),
            "paired_total_return_index_v2",
            "yfinance-adjusted",
            t2,
            True,
            "",
        )
        with pytest.raises(LedgerConflictError, match="conflicting benchmark"):
            c2.record_benchmark_observation(bad_obs)

        # Shared corporate_actions on same session: later fetched_at succeeds across cohorts.
        _open_lot(c1, tag="ca1", qty=10, opened_session=FRI)
        _open_lot(c2, tag="ca2", qty=10, opened_session=FRI)
        act1 = CorporateAction(
            "split-shared", "AAPL", MON, "split", Decimal("2"), None, "fixture", t1, True
        )
        act2 = CorporateAction(
            "split-shared", "AAPL", MON, "split", Decimal("2"), None, "fixture", t2, True
        )
        ev1 = c1.apply_corporate_actions(MON, [act1], t1)
        ev2 = c2.apply_corporate_actions(MON, [act2], t2)
        assert not ev1[0].flagged and not ev2[0].flagged
        assert c2.open_positions()[0]["quantity"] == 20
        assert c2.session_is_valid(MON, "AAPL") is True
    finally:
        c1.close()
        c2.close()
        db.close()


# ---------------------------------------------------------------------------
# Fix 7: MetricStore.open_existing enforces readonly on all 5 write methods + GenerationDB.connect
# ---------------------------------------------------------------------------


def test_metric_store_open_existing_on_writable_db_blocks_all_writes_and_connect_is_readonly(
    tmp_path,
) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3", shared_connection=True)
    try:
        writable = MetricStore(db)
        writable.save_epoch(_epoch("epoch-1"))

        ro_store = MetricStore.open_existing(db, immutable=True)
        assert ro_store.read_only is True
        assert ro_store.load_epoch("epoch-1") == _epoch("epoch-1")

        with pytest.raises(PermissionError, match="readonly"):
            ro_store.save_epoch(_epoch("epoch-2"))
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.close_epoch("epoch-1", MON, "done")
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.invalidate_epoch("epoch-1", MON, "bad")
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.upsert_outcome(
                OutcomeRecord(
                    outcome_id="out-1",
                    signal_id="sig-1",
                    event_key="ev-1",
                    epoch_id="epoch-1",
                    strategy="earnings_call",
                    policy_id="pol-1",
                    ticker="AAPL",
                    direction="long",
                    holding_sessions=1,
                    entry_session=FRI,
                    exit_session=MON,
                    entry_price=Decimal("100"),
                    exit_price=Decimal("105"),
                    raw_return=Decimal("0.05"),
                    signed_return=Decimal("0.05"),
                    status="valid",
                    invalid_reason="",
                )
            )
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.save_strategy_health(
                StrategyHealthRecord(
                    health_id="h-1",
                    epoch_id="epoch-1",
                    session=FRI,
                    policy_id="pol-1",
                    strategy="earnings_call",
                    status="legitimate_no_event",
                    signal_count=0,
                    evidence={},
                )
            )
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.save_candidate_input_issue(
                CandidateInputIssue(
                    issue_id="iss-1",
                    epoch_id="epoch-1",
                    session=FRI,
                    dependency_kind="reference_bar",
                    ticker="AAPL",
                    reason_code="missing_data",
                    created_at=session_close(FRI).isoformat(),
                    detail="",
                )
            )
        with pytest.raises(PermissionError, match="readonly"):
            ro_store.record_candidate_input_issue(
                epoch_id="epoch-1",
                session=FRI,
                dependency_kind="reference_bar",
                ticker="AAPL",
                reason_code="missing_data",
            )
        assert writable.read_candidate_input_issues("epoch-1") == ()

        # GenerationDB.connect(readonly=True) must NOT yield writable shared_connection.
        with db.connect(readonly=True) as ro_conn:
            assert ro_conn is not db.shared_connection
            assert ro_conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                ro_conn.execute(
                    "INSERT INTO schema_metadata VALUES ('bad_key', 'bad_val')"
                )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Fix 8: MetricsService guarded ROLLBACK in finally
# ---------------------------------------------------------------------------


def test_metrics_service_guarded_rollback_does_not_mask_root_exception(
    tmp_path, monkeypatch
) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3")
    ledger = PortfolioLedger(db, COHORT, Decimal("10000"))
    try:
        service = MetricsService(db, {COHORT: ledger})
        service.store.save_epoch(_epoch("epoch-1"))

        def abort_and_fail(**_kwargs):
            # Simulate SQLite auto-aborting the active transaction before raising.
            if ledger.connection.in_transaction:
                ledger.connection.execute("ROLLBACK")
            raise RuntimeError("root_boom_from_inputs")

        monkeypatch.setattr(ledger, "read_snapshots", abort_and_fail)
        with pytest.raises(RuntimeError, match="root_boom_from_inputs"):
            service._inputs(COHORT, "epoch-1")

        def abort_policy_audit(**_kwargs):
            if ledger.connection.in_transaction:
                ledger.connection.execute("ROLLBACK")
            raise sqlite3.OperationalError("root_sql_failure")

        monkeypatch.setattr(ledger, "cohort_signal_ids", abort_policy_audit)
        audit = service._policy_audit_for_cohort(COHORT, "epoch-1")
        assert audit["available"] is False
        assert audit["status"] == "provenance_read_failed"
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Fix 9: resolve_governed_bars respects explicit historical now AND live clocks
# ---------------------------------------------------------------------------


def test_resolve_governed_bars_respects_historical_now_and_live_clock() -> None:
    hist_session = date(2025, 1, 6)
    hist_now = datetime(2025, 1, 6, 22, 0, tzinfo=UTC)
    hist_bar = MarketBar(
        "AAPL",
        hist_session,
        Decimal("100"),
        Decimal("105"),
        Decimal("99"),
        Decimal("104"),
        SIP_SOURCE,
        hist_now,
        False,
    )
    hist_source = Mock(get_daily_bars=Mock(return_value={("AAPL", hist_session): hist_bar}))

    # Explicit past `now` must validate against `now` (not wall-clock UTC!).
    resolved = resolve_governed_bars(hist_source, ["AAPL"], hist_session, now=hist_now)
    assert resolved == {"AAPL": hist_bar}

    # Stale relative to explicit past `now` must still fail.
    stale_bar = MarketBar(
        "AAPL",
        hist_session,
        Decimal("100"),
        Decimal("105"),
        Decimal("99"),
        Decimal("104"),
        SIP_SOURCE,
        hist_now - timedelta(hours=25),
        False,
    )
    stale_source = Mock(get_daily_bars=Mock(return_value={("AAPL", hist_session): stale_bar}))
    with pytest.raises(GovernedMarketDataError) as stale_err:
        resolve_governed_bars(stale_source, ["AAPL"], hist_session, now=hist_now)
    assert "stale AAPL" in stale_err.value.failure_map["AAPL"]

    # Future relative to explicit past `now` must still fail.
    future_bar = MarketBar(
        "AAPL",
        hist_session,
        Decimal("100"),
        Decimal("105"),
        Decimal("99"),
        Decimal("104"),
        SIP_SOURCE,
        hist_now + timedelta(minutes=5),
        False,
    )
    future_source = Mock(get_daily_bars=Mock(return_value={("AAPL", hist_session): future_bar}))
    with pytest.raises(GovernedMarketDataError) as future_err:
        resolve_governed_bars(future_source, ["AAPL"], hist_session, now=hist_now)
    assert "future AAPL" in future_err.value.failure_map["AAPL"]

    # Live session_executor pattern: `now` captured moments before fetch, live source stamps utc now during fetch.
    live_processed_at = datetime.now(timezone.utc) - timedelta(seconds=2)

    def live_get(tickers, start, end, adjusted=False):
        fetched_now = datetime.now(timezone.utc)
        return {
            (tickers[0], start): MarketBar(
                tickers[0],
                start,
                Decimal("100"),
                Decimal("105"),
                Decimal("99"),
                Decimal("104"),
                SIP_SOURCE,
                fetched_now,
                False,
            )
        }

    live_source = Mock(get_daily_bars=live_get)
    live_resolved = resolve_governed_bars(
        live_source, ["AAPL"], hist_session, now=live_processed_at
    )
    assert "AAPL" in live_resolved

    # Omitted now=None also works cleanly for live bars.
    omitted_resolved = resolve_governed_bars(live_source, ["AAPL"], hist_session)
    assert "AAPL" in omitted_resolved


# ---------------------------------------------------------------------------
# Fix 10: Single-ticker SIP transport errors, single _now(), timeout clamp, non-200 attempts=1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exc_cls", [TimeoutError, ConnectionError])
def test_single_ticker_sip_catches_transport_errors_and_calls_now_once(
    exc_cls: type[Exception],
) -> None:
    now_val = datetime(2026, 8, 3, 22, 0, tzinfo=UTC)
    now_calls = 0

    def fake_now() -> datetime:
        nonlocal now_calls
        now_calls += 1
        return now_val

    sip = Mock(
        fetch_daily_bar=Mock(side_effect=exc_cls("network glitch")),
        fetch_daily_bars=Mock(side_effect=AssertionError("single ticker should not batch")),
    )
    source = AlpacaSIPPriceSource(sip_source=sip, now=fake_now)

    res = source.resolve_candidate_daily_bars(
        ["AAPL"], MON, now_val, timedelta(hours=24)
    )
    assert res.bars == {}
    assert res.quarantined_tickers == frozenset({"AAPL"})
    assert len(res.attempts) == 1
    assert "transport_error" in (res.attempts[0].validation_error or "")
    assert now_calls == 1

    now_calls = 0
    with pytest.raises(SIPPriceError) as sip_err:
        source.get_daily_bars(["AAPL"], MON, MON)
    assert sip_err.value.failure_map == {"AAPL": AlpacaBarFailure.TRANSPORT_ERROR}
    assert now_calls == 1


def test_single_ticker_sip_success_invokes_now_once() -> None:
    now_val = datetime(2026, 8, 3, 22, 0, tzinfo=UTC)
    now_calls = 0

    def fake_now() -> datetime:
        nonlocal now_calls
        now_calls += 1
        return now_val

    start = datetime(2026, 8, 3, 4, 0, tzinfo=UTC)
    ok_bar = MarketBar(
        "AAPL",
        MON,
        Decimal("100"),
        Decimal("105"),
        Decimal("99"),
        Decimal("104"),
        SIP_SOURCE,
        now_val,
        False,
    )
    ok_res = AlpacaDailyBarResult(
        ok_bar,
        None,
        request_start=start,
        request_end=now_val - timedelta(minutes=15),
        bar_timestamp=start,
        response_symbol="AAPL",
        row_count=1,
        pagination_complete=True,
    )
    sip = Mock(fetch_daily_bar=Mock(return_value=ok_res))
    source = AlpacaSIPPriceSource(sip_source=sip, now=fake_now)

    bars = source.get_daily_bars(["AAPL"], MON, MON)
    assert bars[("AAPL", MON)] == ok_bar
    assert now_calls == 1

    now_calls = 0
    cand = source.resolve_candidate_daily_bars(["AAPL"], MON, now_val, timedelta(hours=24))
    assert cand.bars[("AAPL", MON)] == ok_bar
    assert now_calls == 1


def test_dividend_payment_terms_clamps_page_timeout_positive(monkeypatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    seen_timeouts: list[float] = []
    # Advance monotonic clock beyond 15s deadline between page 1 and page 2.
    ticks = iter([100.0, 100.0, 125.0])
    monkeypatch.setattr(
        "tradingagents.strategies.execution.price_source.time.monotonic",
        lambda: next(ticks),
    )

    pages = [
        {"corporate_actions": {"cash_dividends": []}, "next_page_token": "p2"},
        {"corporate_actions": {"cash_dividends": []}, "next_page_token": None},
    ]

    def getter(url, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return pages.pop(0)

    src = YahooActionsBenchmarksSource(
        now=lambda: datetime(2026, 8, 3, 22, 0, tzinfo=UTC),
        payment_terms_fetcher=getter,
    )
    div = CorporateAction(
        "div-1", "AAPL", MON, "cash_dividend", None, Decimal("1.00"), "yfinance", session_close(MON), True
    )
    src.enrich_dividend_payment_terms([div])
    assert len(seen_timeouts) == 2
    assert seen_timeouts[0] == 5.0
    assert seen_timeouts[1] == 0.05


def test_alpaca_direct_non_200_http_response_reports_attempts_1(monkeypatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    src = AlpacaHistoricalSIPSource(
        get=lambda url, **kwargs: httpx.Response(403, json={"message": "forbidden"})
    )
    res = src.fetch_daily_bar("AAPL", MON, now=datetime(2026, 8, 3, 22, 0, tzinfo=UTC))
    assert res.failure == AlpacaBarFailure.HTTP_ERROR
    assert res.http_status == 403
    assert res.attempts == 1


# ---------------------------------------------------------------------------
# Fix 11: Nested SAVEPOINT transactions + _invalidate_session fail-closed
# ---------------------------------------------------------------------------


def test_nested_transaction_uses_savepoint_and_rolls_back_caught_inner_writes(tmp_path) -> None:
    db = GenerationDB(tmp_path / "generation.sqlite3", shared_connection=True)
    ledger = PortfolioLedger(db, COHORT, Decimal("10000"))
    try:
        with ledger.transaction():
            ledger._record_signal(_sig("sig-outer", ticker="AAPL"))
            with pytest.raises(RuntimeError, match="inner_fail"):
                with ledger.transaction():
                    ledger._record_signal(_sig("sig-inner", ticker="MSFT"))
                    raise RuntimeError("inner_fail")
        # Outer write committed; inner write rolled back via SAVEPOINT!
        ids = {
            row[0]
            for row in ledger.connection.execute("SELECT signal_id FROM signals").fetchall()
        }
        assert ids == {"sig-outer"}

        # Same SAVEPOINT guarantee on GenerationDB.transaction() with shared_connection=True!
        with db.transaction() as outer_conn:
            outer_conn.execute(
                "INSERT INTO schema_metadata VALUES ('outer_key', 'ok')"
            )
            with pytest.raises(RuntimeError, match="inner_db_fail"):
                with db.transaction() as inner_conn:
                    inner_conn.execute(
                        "INSERT INTO schema_metadata VALUES ('inner_key', 'leaked')"
                    )
                    raise RuntimeError("inner_db_fail")
        keys = {
            row[0]
            for row in db.shared_connection.execute(
                "SELECT metadata_key FROM schema_metadata"
            ).fetchall()
        }
        assert "outer_key" in keys and "inner_key" not in keys
    finally:
        ledger.close()
        db.close()


def test_invalidate_session_fails_closed_on_committed_or_conflicting_reason(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("10000"))
    try:
        # Committed valid=1 session cannot be silently overwritten/ignored by _invalidate_session.
        with ledger.transaction():
            ledger.record_session_complete(FRI, session_close(FRI))
        with pytest.raises(LedgerConflictError, match="conflicting invalid session run"):
            ledger.invalidate_session(FRI, "late error")

        # First invalidation succeeds; exact replay is idempotent; different reason fails closed.
        ledger.invalidate_session(MON, "reason-a")
        ledger.invalidate_session(MON, "reason-a")
        with pytest.raises(LedgerConflictError, match="conflicting invalid session run"):
            ledger.invalidate_session(MON, "reason-b")
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# Fix 12: Full lot close short-circuits released_margin = existing_margin (0 ULP residual)
# ---------------------------------------------------------------------------


def test_full_short_lot_close_leaves_exact_zero_margin_reserved(tmp_path) -> None:
    ledger = PortfolioLedger(tmp_path / "ledger.db", COHORT, Decimal("50000"))
    try:
        lot_id = _open_lot(
            ledger,
            tag="short3",
            side="short",
            qty=3,
            price=Decimal("33.33"),
            opened_session=FRI,
            borrow_rate=Decimal("0.01"),
        )
        # Force a non-terminating repeating-decimal division case (100 / 3) on margin_reserved.
        with ledger.transaction():
            ledger.connection.execute(
                "UPDATE lots SET margin_reserved = '100' WHERE lot_id = ?", (lot_id,)
            )
        exit_intent = _stage_exit(
            ledger,
            tag="cover3",
            sig_id="sig-short3",
            lot_quantities=((lot_id, 3),),
            side="cover",
            eligible_session=MON,
        )
        ledger.apply_fill(
            exit_intent,
            Fill(
                "fill-cover3",
                exit_intent.intent_id,
                "cover",
                MON,
                session_open(MON),
                session_close(MON),
                Decimal("30"),
                Decimal("30"),
                3,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
            ),
        )
        row = ledger.connection.execute(
            "SELECT open_qty, margin_reserved FROM lots WHERE lot_id = ?", (lot_id,)
        ).fetchone()
        assert int(row["open_qty"]) == 0
        assert Decimal(row["margin_reserved"]) == Decimal("0")
    finally:
        ledger.close()
