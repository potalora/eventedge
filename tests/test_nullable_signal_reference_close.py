"""Tests for nullable signals.reference_close, v2 rejection, and traded-intent fail-closed checks."""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest

from tests.helpers.pipeline_harness import make_market_bar
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.execution import CorporateAction, OrderIntent, SignalRecord
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, SCHEMA_VERSION, GenerationDB
from tradingagents.strategies.state.ledger.book import resolve_split_adjusted_reference_close
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading_calendar import next_session, session_close

MON = date(2026, 3, 30)
TUE = next_session(MON)
CUTOFF = session_close(MON)
DECISION_AT = CUTOFF - timedelta(minutes=15)
OBSERVED_AT = CUTOFF - timedelta(minutes=30)
EVENT_AT = CUTOFF - timedelta(hours=1)
COHORT, EPOCH, POLICY = "horizon_30d_size_100k", "epoch_nullable_refclose", "policy_30d"

LEGACY_SIGNALS_COLS = "signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction, event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash"
LEGACY_V3_SIGNALS_DDL = (
    "CREATE TABLE signals__legacy (signal_id TEXT PRIMARY KEY, epoch_id TEXT NOT NULL, policy_id TEXT NOT NULL, "
    "event_key TEXT NOT NULL, strategy TEXT NOT NULL, ticker TEXT NOT NULL, direction TEXT NOT NULL, event_at TEXT, "
    "observed_at TEXT NOT NULL, reference_session TEXT NOT NULL, reference_close TEXT NOT NULL, decision_at TEXT NOT NULL, evidence_hash TEXT NOT NULL)"
)


def _signal(signal_id: str, *, ticker: str = "AAPL", strategy: str = "earnings_call", direction: str = "long", reference_close: Decimal | None = Decimal("100.00"), event_at: datetime | None = EVENT_AT) -> SignalRecord:
    return SignalRecord(
        signal_id=signal_id, epoch_id=EPOCH, policy_id=POLICY, event_key=f"ev:{signal_id}", strategy=strategy,
        ticker=ticker, direction=direction, event_at=event_at, observed_at=OBSERVED_AT,  # type: ignore[arg-type]
        reference_session=MON, reference_close=reference_close, decision_at=DECISION_AT, evidence_hash=f"hash:{signal_id}",
    )


def _intent(intent_id: str, signal_ids: tuple[str, ...]) -> OrderIntent:
    return OrderIntent(intent_id=intent_id, signal_ids=signal_ids, cohort_id=COHORT, side="buy", requested_qty=10,
                       created_at=DECISION_AT, eligible_session=TUE, price_rule="next_session_open", status="pending", stop_price=None, external_order_id=None)


def _notnull_flag(conn: sqlite3.Connection) -> int:
    return {str(r["name"]): int(r["notnull"]) for r in conn.execute("PRAGMA table_info(signals)").fetchall()}["reference_close"]


def test_fresh_v3_persists_and_reads_null_reference_close_idempotently(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="reference_close must be Decimal"):
        _signal("sig-bad-float", reference_close=100.0)  # type: ignore[arg-type]

    with GenerationDB(tmp_path / GENERATION_DB_FILENAME, shared_connection=True) as db:
        assert db.schema_version() == SCHEMA_VERSION == 3
        with db.connect(readonly=True) as conn:
            assert _notnull_flag(conn) == 0

        with PortfolioLedger(db, COHORT, Decimal("100000")) as ledger:
            null_sig = _signal("sig-null-1", ticker="NVDA", strategy="govt_contracts", direction="neutral", reference_close=None, event_at=None)
            priced_sig = _signal("sig-priced-1", ticker="AAPL", reference_close=Decimal("185.50"))
            payload, ctx = {"status": "non_actionable_journal", "journal_only": True}, {"ticker": "NVDA", "reason": "non_actionable"}

            ledger.record_signal_with_journal(null_sig, payload, DECISION_AT, ctx)
            ledger.record_signal_with_journal(null_sig, payload, DECISION_AT, ctx)
            ledger.record_signal_with_journal(priced_sig, {"status": "timely"}, DECISION_AT, {"ticker": "AAPL"})

            with pytest.raises(LedgerConflictError):
                ledger.record_signal(_signal("sig-null-1", ticker="NVDA", strategy="govt_contracts", direction="neutral", reference_close=Decimal("120.00"), event_at=None))

            assert ledger.signals_by_ids((null_sig.signal_id,)) == (null_sig,)
            assert ledger.signal_observation(null_sig.signal_id) == (null_sig, ctx, payload)
            by_id = {r.signal_id: r for r, _, _ in ledger.read_signal_observations(epoch_id=EPOCH, policy_id=POLICY)}
            assert by_id == {null_sig.signal_id: null_sig, priced_sig.signal_id: priced_sig}
            assert by_id[null_sig.signal_id].reference_close is None and by_id[priced_sig.signal_id].reference_close == Decimal("185.50")
        assert db.check_integrity() is True


def test_legacy_v2_db_opened_writable_or_readonly_raises_without_mutating(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v2.sqlite3"
    with GenerationDB(db_path) as db, PortfolioLedger(db, COHORT, Decimal("100000")) as ledger:
        sig = _signal("sig-traded-1", ticker="AAPL", reference_close=Decimal("150.25"))
        ledger.record_signal_with_journal(sig, {"status": "timely"}, DECISION_AT, {"ticker": "AAPL"})
        ledger.stage_intent(_intent("intent-legacy-1", (sig.signal_id,)), meta={"sector": "Technology"})

    with closing(sqlite3.connect(db_path, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(LEGACY_V3_SIGNALS_DDL)
        conn.execute(f"INSERT INTO signals__legacy ({LEGACY_SIGNALS_COLS}) SELECT {LEGACY_SIGNALS_COLS} FROM signals")
        conn.execute("DROP TABLE signals")
        conn.execute("ALTER TABLE signals__legacy RENAME TO signals")
        conn.execute("DROP VIEW IF EXISTS accounting_state")
        conn.execute("CREATE TABLE accounting_state (cohort_id TEXT PRIMARY KEY, cash TEXT NOT NULL)")
        conn.execute("INSERT INTO accounting_state VALUES (?, '100000')", (COHORT,))
        conn.execute("CREATE TABLE IF NOT EXISTS policy_audit_records (audit_id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS dividend_events (event_id TEXT PRIMARY KEY)")
        conn.execute("UPDATE schema_metadata SET metadata_value = '2' WHERE metadata_key = 'schema_version'")
        conn.execute("COMMIT")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert _notnull_flag(conn) == 1

    before_bytes = db_path.read_bytes()
    for shared in (False, True):
        with pytest.raises(ValueError, match="v3"):
            GenerationDB(db_path, shared_connection=shared)
    with pytest.raises(ValueError, match="schema_version: 2"):
        GenerationDB.open_readonly(db_path)
    assert db_path.read_bytes() == before_bytes


@pytest.mark.parametrize("mode", ("single_null", "mixed_null"))
def test_traded_intents_and_projections_fail_closed_on_null_reference_close(tmp_path: Path, mode: str) -> None:
    for bad_ref in (None, Decimal("0"), Decimal("-5"), Decimal("NaN")):
        with pytest.raises(ValueError, match="invalid reference_close"):
            resolve_split_adjusted_reference_close(bad_ref, {})
        with pytest.raises(ValueError, match="invalid reference_close"):
            resolve_split_adjusted_reference_close(bad_ref, {"signal_ref_close": "50", "split_adjustment_ratio": "2"})

    with GenerationDB(tmp_path / f"{mode}.sqlite3") as db, PortfolioLedger(db, COHORT, Decimal("100000")) as ledger:
        bridge = ExecutionBridge(DEFAULT_GENERATION_CONFIG, ledger=ledger)
        sig_null = _signal("sig-null", strategy="earnings_call", reference_close=None)
        sig_priced = _signal("sig-priced", strategy="supply_chain", reference_close=Decimal("100.00"))
        ledger.record_signal(sig_null)
        ledger.record_signal(sig_priced)
        sigs = (sig_null,) if mode == "single_null" else (sig_priced, sig_null)
        strats = ["earnings_call"] if mode == "single_null" else ["earnings_call", "supply_chain"]

        with pytest.raises(ValueError, match="traded signals require non-null reference_close"):
            bridge.stage_intent(TradeRecommendation("AAPL", "long", 0.10, 0.85, "beat", strats), sigs, ledger.account_state(), DECISION_AT, TUE)
        assert ledger.pending_intents(TUE) == []

        intent = _intent(f"intent-{mode}", tuple(s.signal_id for s in sigs))
        ledger.stage_intent(intent, meta={"sector": "Technology"})
        with pytest.raises(LedgerConflictError):
            ledger.policy_pending_entry_projection()

        tue_close = session_close(TUE)
        opening_bar = make_market_bar("AAPL", TUE, Decimal("102.00"), open_price=Decimal("101.00"), high=Decimal("103.00"), low=Decimal("100.00"), source="alpaca-sip-1d-raw", fetched_at=tue_close + timedelta(minutes=5))
        with pytest.raises(ValueError, match="traded signals require non-null reference_close"):
            bridge.execute_due_intent(intent, opening_bar, ledger.account_state(), {"processing_at": tue_close + timedelta(minutes=10), "opening_prices": {"AAPL": Decimal("101.00")}}, PaperCostModel())
        assert ledger.read_fills() == []

        split = CorporateAction(action_id=f"split-{mode}", ticker="AAPL", session=TUE, action_type="split", ratio=Decimal("2"), cash_per_share=None, source="alpaca-corporate-actions-v1", fetched_at=tue_close, verified=True)
        with pytest.raises(LedgerConflictError, match="null reference_close"):
            ledger.apply_corporate_actions(TUE, [split], tue_close)
        assert ledger.connection.execute("SELECT COUNT(*) FROM intent_action_adjustments").fetchone()[0] == 0
