"""Tests for nullable signals.reference_close, safe v3 SQLite migration, and traded-intent fail-closed checks."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.execution import (
    CorporateAction,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.trading_calendar import (
    held_session,
    next_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    SCHEMA_VERSION,
    GenerationDB,
)
from tradingagents.strategies.state.ledger.book import (
    resolve_split_adjusted_reference_close,
)
from tradingagents.strategies.state.portfolio_ledger import (
    LedgerConflictError,
    PortfolioLedger,
)
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation


UTC = timezone.utc
MON = date(2026, 3, 30)
TUE = next_session(MON)
CUTOFF = session_close(MON)
DECISION_AT = CUTOFF - timedelta(minutes=15)
OBSERVED_AT = CUTOFF - timedelta(minutes=30)
EVENT_AT = CUTOFF - timedelta(hours=1)
COHORT = "horizon_30d_size_100k"
EPOCH = "epoch_nullable_refclose"
POLICY = "policy_30d"

LEGACY_V3_SIGNALS_DDL = """CREATE TABLE signals__legacy (
    signal_id TEXT PRIMARY KEY,
    epoch_id TEXT NOT NULL,
    policy_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    strategy TEXT NOT NULL,
    ticker TEXT NOT NULL,
    direction TEXT NOT NULL,
    event_at TEXT,
    observed_at TEXT NOT NULL,
    reference_session TEXT NOT NULL,
    reference_close TEXT NOT NULL,
    decision_at TEXT NOT NULL,
    evidence_hash TEXT NOT NULL
)"""

EXPECTED_SIGNAL_COLUMNS = (
    "signal_id",
    "epoch_id",
    "policy_id",
    "event_key",
    "strategy",
    "ticker",
    "direction",
    "event_at",
    "observed_at",
    "reference_session",
    "reference_close",
    "decision_at",
    "evidence_hash",
)


def _signal(
    signal_id: str,
    *,
    ticker: str = "AAPL",
    strategy: str = "earnings_call",
    direction: str = "long",
    reference_close: Decimal | None = Decimal("100.00"),
    event_at: datetime | None = EVENT_AT,
    event_key: str | None = None,
) -> SignalRecord:
    return SignalRecord(
        signal_id=signal_id,
        epoch_id=EPOCH,
        policy_id=POLICY,
        event_key=event_key or f"ev:{signal_id}",
        strategy=strategy,
        ticker=ticker,
        direction=direction,  # type: ignore[arg-type]
        event_at=event_at,
        observed_at=OBSERVED_AT,
        reference_session=MON,
        reference_close=reference_close,
        decision_at=DECISION_AT,
        evidence_hash=f"hash:{signal_id}",
    )


def _downgrade_signals_to_notnull(db_path: Path) -> None:
    """Rewrite a v3 DB's signals table in-place to the legacy NOT NULL reference_close DDL."""
    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        cols = ", ".join(EXPECTED_SIGNAL_COLUMNS)
        conn.execute("DROP TABLE IF EXISTS signals__legacy")
        conn.execute(LEGACY_V3_SIGNALS_DDL)
        conn.execute(
            f"INSERT INTO signals__legacy ({cols}) SELECT {cols} FROM signals"
        )
        conn.execute("DROP TABLE signals")
        conn.execute("ALTER TABLE signals__legacy RENAME TO signals")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_signals_session_strategy "
            "ON signals(reference_session, strategy, ticker)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_signals_epoch_policy "
            "ON signals(epoch_id, policy_id, reference_session)"
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _signals_notnull_flag(conn: sqlite3.Connection) -> int:
    cols = {
        str(row["name"]): int(row["notnull"])
        for row in conn.execute("PRAGMA table_info(signals)").fetchall()
    }
    return cols["reference_close"]


def _seed_legacy_v3_db(db_path: Path) -> tuple[SignalRecord, SignalRecord, OrderIntent]:
    sig_traded = _signal(
        "sig-traded-1",
        ticker="AAPL",
        reference_close=Decimal("150.25"),
        event_at=EVENT_AT,
    )
    sig_journal = _signal(
        "sig-journal-1",
        ticker="MSFT",
        strategy="weather_ag",
        reference_close=Decimal("320.50"),
        event_at=None,
    )
    with GenerationDB(db_path) as db, PortfolioLedger(
        db, COHORT, Decimal("100000")
    ) as ledger:
        ledger.record_signal_with_journal(
            sig_traded,
            {"status": "timely", "stage": "actionable"},
            DECISION_AT,
            {"ticker": "AAPL", "score": 0.9},
        )
        ledger.record_signal_with_journal(
            sig_journal,
            {"status": "timely", "journal_only": True},
            DECISION_AT,
            {"ticker": "MSFT", "score": 0.4},
        )
        intent = OrderIntent(
            intent_id="intent-legacy-1",
            signal_ids=(sig_traded.signal_id,),
            cohort_id=COHORT,
            side="buy",
            requested_qty=10,
            created_at=DECISION_AT,
            eligible_session=TUE,
            price_rule="next_session_open",
            status="pending",
            stop_price=None,
            external_order_id=None,
        )
        ledger.stage_intent(intent, meta={"sector": "Technology"})

    _downgrade_signals_to_notnull(db_path)
    return sig_traded, sig_journal, intent


def test_fresh_v3_persists_and_reads_null_reference_close_idempotently(
    tmp_path: Path,
) -> None:
    # SignalRecord allows None and still enforces Decimal for non-None values.
    with pytest.raises(TypeError, match="reference_close must be Decimal"):
        _signal("sig-bad-float", reference_close=100.0)  # type: ignore[arg-type]

    db_path = tmp_path / GENERATION_DB_FILENAME
    with GenerationDB(db_path, shared_connection=True) as db:
        assert db.schema_version() == SCHEMA_VERSION == 3
        with db.connect(readonly=True) as conn:
            assert _signals_notnull_flag(conn) == 0

        with PortfolioLedger(db, COHORT, Decimal("100000")) as ledger:
            null_sig = _signal(
                "sig-null-1",
                ticker="NVDA",
                strategy="govt_contracts",
                direction="neutral",
                reference_close=None,
                event_at=None,
            )
            priced_sig = _signal(
                "sig-priced-1",
                ticker="AAPL",
                reference_close=Decimal("185.50"),
            )
            payload = {"status": "non_actionable_journal", "journal_only": True}
            ctx = {"ticker": "NVDA", "reason": "non_actionable"}

            # Idempotent persistence via record_signal_with_journal.
            ledger.record_signal_with_journal(null_sig, payload, DECISION_AT, ctx)
            ledger.record_signal_with_journal(null_sig, payload, DECISION_AT, ctx)
            ledger.record_signal_with_journal(
                priced_sig, {"status": "timely"}, DECISION_AT, {"ticker": "AAPL"}
            )

            # Conflicting reference_close (None vs Decimal) fails closed.
            with pytest.raises(LedgerConflictError):
                ledger.record_signal(
                    _signal(
                        "sig-null-1",
                        ticker="NVDA",
                        strategy="govt_contracts",
                        direction="neutral",
                        reference_close=Decimal("120.00"),
                        event_at=None,
                    )
                )

            fetched = ledger.signals_by_ids((null_sig.signal_id,))
            assert fetched == (null_sig,)
            assert fetched[0].reference_close is None

            obs = ledger.signal_observation(null_sig.signal_id)
            assert obs is not None
            rec, obs_ctx, obs_journal = obs
            assert rec == null_sig
            assert rec.reference_close is None
            assert obs_ctx == ctx
            assert obs_journal == payload

            all_obs = ledger.read_signal_observations(epoch_id=EPOCH, policy_id=POLICY)
            by_id = {r.signal_id: (r, c, j) for r, c, j in all_obs}
            assert set(by_id) == {null_sig.signal_id, priced_sig.signal_id}
            assert by_id[null_sig.signal_id][0].reference_close is None
            assert by_id[priced_sig.signal_id][0].reference_close == Decimal("185.50")

        assert db.check_integrity() is True


def test_legacy_v2_db_opened_writable_raises_value_error_without_mutating_signals(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_v2.sqlite3"
    _seed_legacy_v3_db(db_path)

    # Convert to authentic legacy v2 metadata + v2 required tables while keeping signals.reference_close NOT NULL.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute("DROP VIEW IF EXISTS accounting_state")
            conn.execute(
                "CREATE TABLE accounting_state (cohort_id TEXT PRIMARY KEY, cash TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO accounting_state VALUES (?, '100000')", (COHORT,))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS policy_audit_records (audit_id TEXT PRIMARY KEY)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dividend_events (event_id TEXT PRIMARY KEY)"
            )
            conn.execute(
                "UPDATE schema_metadata SET metadata_value = '2' WHERE metadata_key = 'schema_version'"
            )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert _signals_notnull_flag(conn) == 1

    before_bytes = db_path.read_bytes()

    for shared_connection in (False, True):
        with pytest.raises(ValueError, match="v3"):
            GenerationDB(db_path, shared_connection=shared_connection)

    assert db_path.read_bytes() == before_bytes
    with pytest.raises(ValueError, match="schema_version: 2"):
        GenerationDB.open_readonly(db_path)
    assert db_path.read_bytes() == before_bytes


def test_traded_intents_and_projections_fail_closed_on_null_reference_close(
    tmp_path: Path,
) -> None:
    # 1. resolve_split_adjusted_reference_close rejects None (even with legacy metadata) & non-positive values.
    for bad_ref in (None, Decimal("0"), Decimal("-5"), Decimal("NaN")):
        with pytest.raises(ValueError, match="invalid reference_close"):
            resolve_split_adjusted_reference_close(bad_ref, {})
        with pytest.raises(ValueError, match="invalid reference_close"):
            resolve_split_adjusted_reference_close(
                bad_ref, {"signal_ref_close": "50", "split_adjustment_ratio": "2"}
            )

    db_path = tmp_path / "fail_closed.sqlite3"
    with GenerationDB(db_path) as db, PortfolioLedger(
        db, COHORT, Decimal("100000")
    ) as ledger:
        bridge = ExecutionBridge(DEFAULT_GENERATION_CONFIG, ledger=ledger)

        sig_null = _signal(
            "sig-null-traded",
            ticker="AAPL",
            strategy="earnings_call",
            reference_close=None,
        )
        sig_priced = _signal(
            "sig-priced-traded",
            ticker="AAPL",
            strategy="supply_chain",
            reference_close=Decimal("100.00"),
        )
        ledger.record_signal(sig_null)
        ledger.record_signal(sig_priced)

        # 2. ExecutionBridge.stage_intent fails closed for single null signal AND mixed null + priced signals.
        rec_single = TradeRecommendation(
            "AAPL", "long", 0.10, 0.85, "beat", ["earnings_call"]
        )
        with pytest.raises(
            ValueError, match="traded signals require non-null reference_close"
        ):
            bridge.stage_intent(
                rec_single, (sig_null,), ledger.account_state(), DECISION_AT, TUE
            )

        rec_mixed = TradeRecommendation(
            "AAPL", "long", 0.10, 0.85, "beat", ["earnings_call", "supply_chain"]
        )
        with pytest.raises(
            ValueError, match="traded signals require non-null reference_close"
        ):
            bridge.stage_intent(
                rec_mixed,
                (sig_priced, sig_null),
                ledger.account_state(),
                DECISION_AT,
                TUE,
            )
        assert ledger.pending_intents(TUE) == []

        # 3. Directly persisted pending intent referencing a null signal fails closed across
        #    policy_pending_entry_projection, execute_due_intent, and corporate_actions split!
        null_intent = OrderIntent(
            intent_id="intent-null-ref",
            signal_ids=(sig_null.signal_id,),
            cohort_id=COHORT,
            side="buy",
            requested_qty=10,
            created_at=DECISION_AT,
            eligible_session=TUE,
            price_rule="next_session_open",
            status="pending",
            stop_price=None,
            external_order_id=None,
        )
        ledger.stage_intent(null_intent, meta={"sector": "Technology"})

        with pytest.raises(LedgerConflictError, match="invalid reference_close"):
            ledger.policy_pending_entry_projection()

        tue_close = session_close(TUE)
        opening_bar = MarketBar(
            ticker="AAPL",
            session=TUE,
            open=Decimal("101.00"),
            high=Decimal("103.00"),
            low=Decimal("100.00"),
            close=Decimal("102.00"),
            source="alpaca-sip-1d-raw",
            fetched_at=tue_close + timedelta(minutes=5),
            adjusted=False,
        )
        with pytest.raises(
            ValueError, match="traded signals require non-null reference_close"
        ):
            bridge.execute_due_intent(
                null_intent,
                opening_bar,
                ledger.account_state(),
                {
                    "processing_at": tue_close + timedelta(minutes=10),
                    "opening_prices": {"AAPL": Decimal("101.00")},
                },
                PaperCostModel(),
            )
        assert ledger.read_fills() == []

        split_action = CorporateAction(
            action_id="split-aapl-2for1",
            ticker="AAPL",
            session=TUE,
            action_type="split",
            ratio=Decimal("2"),
            cash_per_share=None,
            source="alpaca-corporate-actions-v1",
            fetched_at=tue_close,
            verified=True,
        )
        with pytest.raises(LedgerConflictError, match="null reference_close"):
            ledger.apply_corporate_actions(TUE, [split_action], tue_close)
        # Split transaction rolled back completely.
        assert (
            ledger.connection.execute(
                "SELECT COUNT(*) FROM intent_action_adjustments"
            ).fetchone()[0]
            == 0
        )

    # 4. Also verify mixed-signal pending intent (non-null first, null second) fails closed in
    #    execute_due_intent, policy_pending_entry_projection, and corporate_actions!
    db_mixed_path = tmp_path / "fail_closed_mixed.sqlite3"
    with GenerationDB(db_mixed_path) as db, PortfolioLedger(
        db, COHORT, Decimal("100000")
    ) as ledger:
        bridge = ExecutionBridge(DEFAULT_GENERATION_CONFIG, ledger=ledger)
        sig_a = _signal(
            "sig-a-priced",
            ticker="AAPL",
            strategy="earnings_call",
            reference_close=Decimal("100.00"),
        )
        sig_b = _signal(
            "sig-b-null",
            ticker="AAPL",
            strategy="supply_chain",
            reference_close=None,
        )
        ledger.record_signal(sig_a)
        ledger.record_signal(sig_b)
        mixed_intent = OrderIntent(
            intent_id="intent-mixed-ref",
            signal_ids=(sig_a.signal_id, sig_b.signal_id),
            cohort_id=COHORT,
            side="buy",
            requested_qty=10,
            created_at=DECISION_AT,
            eligible_session=TUE,
            price_rule="next_session_open",
            status="pending",
            stop_price=None,
            external_order_id=None,
        )
        ledger.stage_intent(mixed_intent, meta={"sector": "Technology"})

        with pytest.raises(LedgerConflictError):
            ledger.policy_pending_entry_projection()

        tue_close = session_close(TUE)
        opening_bar = MarketBar(
            ticker="AAPL",
            session=TUE,
            open=Decimal("101.00"),
            high=Decimal("103.00"),
            low=Decimal("100.00"),
            close=Decimal("102.00"),
            source="alpaca-sip-1d-raw",
            fetched_at=tue_close + timedelta(minutes=5),
            adjusted=False,
        )
        with pytest.raises(
            ValueError, match="traded signals require non-null reference_close"
        ):
            bridge.execute_due_intent(
                mixed_intent,
                opening_bar,
                ledger.account_state(),
                {
                    "processing_at": tue_close + timedelta(minutes=10),
                    "opening_prices": {"AAPL": Decimal("101.00")},
                },
                PaperCostModel(),
            )

        split_action = CorporateAction(
            action_id="split-aapl-mixed-2for1",
            ticker="AAPL",
            session=TUE,
            action_type="split",
            ratio=Decimal("2"),
            cash_per_share=None,
            source="alpaca-corporate-actions-v1",
            fetched_at=tue_close,
            verified=True,
        )
        with pytest.raises(LedgerConflictError, match="null reference_close"):
            ledger.apply_corporate_actions(TUE, [split_action], tue_close)


def test_outcome_calculator_scores_cleanly_when_signal_reference_close_is_none(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "outcomes_null_refclose.sqlite3"
    with GenerationDB(db_path) as db, PortfolioLedger(
        db, COHORT, Decimal("100000")
    ) as ledger:
        sig = _signal(
            "sig-outcome-null",
            ticker="NVDA",
            strategy="govt_contracts",
            direction="long",
            reference_close=None,
        )
        ledger.record_signal_with_journal(
            sig,
            {"status": "non_actionable_journal"},
            DECISION_AT,
            {
                "signal": {
                    "ticker": "NVDA",
                    "journal_only": True,
                    "metadata": {"non_actionable_reason": "non_actionable_journal"},
                }
            },
        )
        obs = ledger.signal_observation(sig.signal_id)
        assert obs is not None
        stored_sig, candidate_ctx, journal_payload = obs
        assert stored_sig.reference_close is None
