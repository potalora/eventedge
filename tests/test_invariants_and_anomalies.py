"""Behavioral tests for Tier-1 canonical oracle invariants, quiet anomalies, and pipeline fixes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

import pytest

from tradingagents.strategies.config import CohortConfig, GenerationConfig, RiskDisciplineConfig
from tradingagents.strategies.execution import Fill, MarketBar, OrderIntent, SignalRecord
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    _deterministic_source_coverage,
)
from tradingagents.strategies.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.operational_report import (
    EXPECTED_COHORTS,
    build_operational_report,
    check_session_invariants,
    detect_quiet_anomalies,
    history_entry_from_report,
    parse_cohort_size_tier,
    render_operational_report,
    write_operational_report,
)
from tradingagents.strategies.trading_calendar import next_session
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB

GEN_ID = "gen_inv"
COMMIT = "f" * 40
EPOCH = f"{GEN_ID}-2026-10-01-" + "a" * 16
COHORTS = ("horizon_30d_size_5k", "horizon_30d_size_50k")
STRATEGIES = tuple(sorted(ACTIVE_STRATEGY_NAMES))


def _insert(conn: sqlite3.Connection, table: str, **values: Any) -> None:
    for col in conn.execute(f"PRAGMA table_info({table})"):
        if col[3] and col[4] is None and col[1] not in values:
            values[col[1]] = 0 if "INT" in str(col[2]).upper() else "0"
    cols = ",".join(values)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


def _xnys_sessions(start: str, count: int) -> list[str]:
    cur = date.fromisoformat(start)
    out = [cur.isoformat()]
    while len(out) < count:
        cur = next_session(cur)
        out.append(cur.isoformat())
    return out


def _seed_db(
    tmp_path: Path,
    sessions: list[str],
    *,
    cohorts: tuple[str, ...] = COHORTS,
    strategies: tuple[str, ...] = STRATEGIES,
    health_overrides: dict[tuple[str, str], dict[str, Any]] | None = None,
    reentry_cooldown_days: int | None = None,
    opening_cash: str = "10000",
    with_cash_events: bool = True,
) -> tuple[Path, Path]:
    state = tmp_path / "data" / "generations" / GEN_ID
    state.mkdir(parents=True, exist_ok=True)
    gen_entry: dict[str, Any] = {
        "gen_id": GEN_ID,
        "git_commit": COMMIT,
        "git_branch": "main",
        "worktree_path": "",
        "state_dir": str(state),
        "created_at": f"{sessions[0]}T00:00:00+00:00",
        "status": "active",
        "description": "invariant test",
        "run_history": [],
    }
    if reentry_cooldown_days is not None:
        cfg = GenerationConfig(
            enabled_strategies=strategies,
            risk_discipline=RiskDisciplineConfig(reentry_cooldown_days=reentry_cooldown_days),
        )
        raw = cfg.canonical_json().encode("utf-8")
        cfg_path = state / "generation-config.json"
        cfg_path.write_bytes(raw)
        gen_entry.update(config_file=str(cfg_path), config_sha256=hashlib.sha256(raw).hexdigest())
    (state.parent / "manifest.json").write_text(json.dumps({"generations": [gen_entry]}), encoding="utf-8")
    db_path = state / GENERATION_DB_FILENAME
    GenerationDB(db_path).initialize()
    overrides = health_overrides or {}
    with sqlite3.connect(db_path) as conn:
        _insert(conn, "metric_epochs", epoch_id=EPOCH, generation_id=GEN_ID, schema_version=3, status="open", start_session=sessions[0], payload_json=json.dumps({"epoch_id": EPOCH, "status": "open"}))
        if with_cash_events:
            for c in cohorts:
                _insert(conn, "cash_events", cash_event_id=f"open:{c}", cohort_id=c, session=None, event_type="opening", amount=opening_cash, effective_at=f"{sessions[0]}T00:00:00+00:00", detail="open")
        for sess in sessions:
            for c in cohorts:
                _insert(conn, "session_runs", session_run_id=f"sr:{c}:{sess}", cohort_id=c, session=sess, valid=1, invalid_reason="", started_at=f"{sess}T20:00:00+00:00", completed_at=f"{sess}T20:05:00+00:00")
                _insert(conn, "account_snapshots", snapshot_id=f"snap:{c}:{sess}", cohort_id=c, epoch_id=EPOCH, session=sess, valid=1, invalid_reason="", cash=opening_cash, long_market_value="0", short_liability="0", dividend_receivable="0", dividend_cash="0", realized_pnl="0", unrealized_pnl="0", slippage_cost="0", commission_cost="0", other_fees="0", borrow_cost="0", financing_cost="0", gross_equity=opening_cash, net_equity=opening_cash, high_water_mark=opening_cash)
                _insert(conn, "staging_runs", staging_run_id=f"st:{c}:{sess}", cohort_id=c, session=sess, epoch_id=EPOCH, policy_id="foundation-30d", completed_at=f"{sess}T20:10:00+00:00")
            for strat in strategies:
                ov = overrides.get((sess, strat), {})
                st = str(ov.get("status", "legitimate_no_event"))
                cnt = int(ov.get("signal_count", 1 if st == "signals" else 0))
                payload = {"health_id": f"h:{sess}:foundation-30d:{strat}", "epoch_id": EPOCH, "session": sess, "policy_id": "foundation-30d", "strategy": strat, "status": st, "signal_count": cnt, "evidence": dict(ov.get("evidence", {"data_sources": ["yfinance"]}))}
                _insert(conn, "strategy_health", health_id=payload["health_id"], epoch_id=EPOCH, session=sess, strategy=strat, status=st, payload_json=json.dumps(payload))
    return tmp_path, db_path


def _add_mark(conn: sqlite3.Connection, ticker: str, session: str, close: str = "100", *, open_: str | None = "100", mark_id: str | None = None) -> None:
    _insert(conn, "marks", mark_id=mark_id or f"m:{ticker}:{session}", ticker=ticker, session=session, open=open_, high=None, low=None, close=close, source="alpaca", observed_at=f"{session}T20:00:00+00:00", adjusted=0)


def _add_entry(
    conn: sqlite3.Connection,
    *,
    cohort: str,
    session: str,
    idx: str,
    ticker: str = "AAPL",
    direction: str = "long",
    event_key: str = "ev-1",
    original_qty: int = 10,
    open_qty: int = 10,
    price: str = "100",
    signal_id: str | None = None,
    intent_id: str | None = None,
    fill_id: str | None = None,
    create_signal: bool = True,
    create_fill: bool = True,
    slippage: str = "0",
    commission: str = "0",
    other_fees: str = "0",
) -> tuple[str, str, str, str]:
    sid, iid, fid, lid = signal_id or f"sig:{idx}", intent_id or f"int:{idx}", fill_id or f"fill:{idx}", f"lot:{idx}"
    side = "short" if direction == "short" else "buy"
    if create_signal:
        _insert(conn, "signals", signal_id=sid, epoch_id=EPOCH, policy_id="foundation-30d", event_key=event_key, strategy="earnings_call", ticker=ticker, direction=direction, observed_at=f"{session}T15:00:00+00:00", reference_session=session, reference_close=price, decision_at=f"{session}T20:00:00+00:00", evidence_hash=f"eh:{idx}")
    if create_fill:
        _insert(conn, "order_intents", intent_id=iid, cohort_id=cohort, side=side, requested_qty=original_qty, created_at=f"{session}T20:00:00+00:00", eligible_session=session, price_rule="next_session_open", status="filled")
        _insert(conn, "intent_signals", cohort_id=cohort, intent_id=iid, signal_id=sid, signal_order=0)
        _insert(conn, "fills", fill_id=fid, cohort_id=cohort, intent_id=iid, side=side, session=session, quantity=original_qty, reference_price=price, fill_price=price, slippage=slippage, commission=commission, other_fees=other_fees)
    _insert(conn, "lots", lot_id=lid, fill_id=fid, cohort_id=cohort, ticker=ticker, direction=direction, opened_session=session, entry_price=price, original_qty=original_qty, open_qty=open_qty, margin_reserved="0")
    return sid, iid, fid, lid


def _link_exit(
    conn: sqlite3.Connection,
    *,
    cohort: str,
    lot_id: str,
    intent_id: str,
    qty: int,
    side: str = "sell",
    price_rule: str = "resting_stop",
    stop_price: str | None = "90",
    status: str = "pending",
    created_at: str = "2026-10-05T20:00:00+00:00",
    eligible_session: str = "2026-10-06",
    terminal_at: str | None = None,
    meta: dict[str, Any] | None = None,
    signal_id: str | None = None,
) -> None:
    _insert(conn, "order_intents", intent_id=intent_id, cohort_id=cohort, side=side, requested_qty=qty, created_at=created_at, eligible_session=eligible_session, price_rule=price_rule, status=status, stop_price=stop_price if price_rule == "resting_stop" else None, terminal_at=terminal_at, meta_json=json.dumps(meta, sort_keys=True, separators=(",", ":")) if meta else "{}")
    if signal_id is not None:
        _insert(conn, "intent_signals", cohort_id=cohort, intent_id=intent_id, signal_id=signal_id, signal_order=0)
    _insert(conn, "exit_intent_lots", intent_id=intent_id, lot_id=lot_id, quantity=qty)


# ---------------------------------------------------------------------------
# 1. Cross-table canonical oracle & fail-closed outcome contract
# ---------------------------------------------------------------------------


def test_clean_full_ledger_session_reconciles_cross_table_without_mutation(tmp_path: Path) -> None:
    sess = "2026-10-05"
    repo, db_path = _seed_db(tmp_path, [sess])
    c0, c1 = COHORTS
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "AAPL", sess, "105.00", open_=None)
        _add_mark(conn, "MSFT", sess, "200.00")
        sig_id, _, _, lot_l = _add_entry(conn, cohort=c0, session=sess, idx="c0-l", ticker="AAPL", event_key="ev-shared", original_qty=10, open_qty=10, slippage="1.25", commission="0.50", other_fees="0.25")
        _link_exit(conn, cohort=c0, lot_id=lot_l, intent_id="ex:c0-l", qty=10, side="sell", price_rule="resting_stop", stop_price="92")
        # Same event_key across a DIFFERENT cohort is valid.
        _, _, _, lot_c1 = _add_entry(conn, cohort=c1, session=sess, idx="c1-l", ticker="AAPL", event_key="ev-shared", original_qty=10, open_qty=10, signal_id=sig_id, create_signal=False)
        _link_exit(conn, cohort=c1, lot_id=lot_c1, intent_id="ex:c1-l", qty=10, side="sell", price_rule="next_session_open")
        conn.execute("UPDATE account_snapshots SET cash='9000', long_market_value='1050.00', net_equity='10050.00', gross_equity='10050.00', high_water_mark='10050.00' WHERE cohort_id=?", (c1,))
        _insert(conn, "cash_events", cash_event_id="ce:c1-buy", cohort_id=c1, session=sess, event_type="fill", amount="-1000", effective_at=sess, detail="buy")

        _, _, _, lot_s = _add_entry(conn, cohort=c0, session=sess, idx="c0-s", ticker="MSFT", direction="short", event_key="ev-short", original_qty=2, open_qty=2, price="200")
        _link_exit(conn, cohort=c0, lot_id=lot_s, intent_id="ex:c0-s", qty=2, side="cover", price_rule="resting_stop", stop_price="230")

        # Closed lot reusing entry signal_id + dividends + borrow + financing.
        csig, _, _, lot_cl = _add_entry(conn, cohort=c0, session=sess, idx="c0-cl", ticker="NVDA", event_key="ev-cl", original_qty=5, open_qty=0)
        _insert(conn, "order_intents", intent_id="ex:cl", cohort_id=c0, side="sell", requested_qty=5, created_at=f"{sess}T14:00:00+00:00", eligible_session=sess, price_rule="next_session_open", status="filled")
        _insert(conn, "intent_signals", cohort_id=c0, intent_id="ex:cl", signal_id=csig, signal_order=0)
        _insert(conn, "fills", fill_id="f:cl", cohort_id=c0, intent_id="ex:cl", side="sell", session=sess, quantity=5)
        _insert(conn, "lot_closures", closure_id="cl:1", cohort_id=c0, lot_id=lot_cl, fill_id="f:cl", quantity=5, realized_pnl="40.00")
        _insert(conn, "corporate_actions", action_id="ca:div", ticker="AAPL", session=sess, action_type="dividend", cash_per_share="1.25", source="yahoo", fetched_at=f"{sess}T20:00:00+00:00", verified=1)
        _insert(conn, "dividend_receivables", receivable_id="dr:1", cohort_id=c0, action_id="ca:div", lot_id=lot_l, session=sess, direction="long", amount="12.50", settled_session=None)
        _insert(conn, "borrow_accruals", accrual_id="ba:1", cohort_id=c0, lot_id=lot_s, session=sess, amount="3.00", annual_rate="0.02", flagged=0)
        _insert(conn, "financing_accruals", accrual_id="fa:1", cohort_id=c0, session=sess, amount="1.00", annual_rate="0.05", flagged=0)
        _insert(conn, "cash_events", cash_event_id="ce:div", cohort_id=c0, session=sess, event_type="dividend", amount="8.00", effective_at=sess, detail="div")
        _insert(conn, "cash_events", cash_event_id="ce:net", cohort_id=c0, session=sess, event_type="fill", amount="-564.00", effective_at=sess, detail="net")
        # cash = 10000 + 8 - 564 = 9444; lmv = 10*105 = 1050; short = 2*200 = 400; div_recv = 12.50
        # net_equity = 9444 + 1050 - 400 + 12.50 = 10106.50; cum_costs = 1.25+0.50+0.25+3+1 = 6.00; gross = 10112.50
        conn.execute(
            """UPDATE account_snapshots
               SET cash='9444.00', long_market_value='1050.00', short_liability='400.00',
                   dividend_receivable='12.50', dividend_cash='8.00', realized_pnl='40.00',
                   slippage_cost='1.25', commission_cost='0.50', other_fees='0.25',
                   borrow_cost='3.00', financing_cost='1.00',
                   net_equity='10106.50', gross_equity='10112.50', high_water_mark='10106.50'
               WHERE cohort_id=?""",
            (c0,),
        )

    before = db_path.read_bytes()
    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "clean"
    assert rep["performance_claims_withheld"] is False
    assert rep["invariant_violations"] == []
    assert rep["quiet_anomalies"] == []
    assert history_entry_from_report(rep, elapsed_s=1.0)["success"] is True
    md = render_operational_report(rep)
    assert "## Invariant violations" not in md and "## Quiet anomalies" not in md
    assert db_path.read_bytes() == before


@pytest.mark.parametrize(
    ("sql", "expected_reason"),
    [
        ("UPDATE account_snapshots SET net_equity='10000.0001' WHERE cohort_id='horizon_30d_size_5k'", "net_equity_mismatch"),
        ("UPDATE account_snapshots SET cash='10005', net_equity='10005', gross_equity='10005', high_water_mark='10005' WHERE cohort_id='horizon_30d_size_5k'", "cash_events_mismatch"),
        ("UPDATE account_snapshots SET dividend_cash='5' WHERE cohort_id='horizon_30d_size_5k'", "dividend_cash_mismatch"),
        ("UPDATE account_snapshots SET dividend_receivable='5', net_equity='10005', gross_equity='10005', high_water_mark='10005' WHERE cohort_id='horizon_30d_size_5k'", "dividend_receivable_mismatch"),
        ("UPDATE account_snapshots SET realized_pnl='12' WHERE cohort_id='horizon_30d_size_5k'", "realized_pnl_mismatch"),
        ("UPDATE account_snapshots SET slippage_cost='1', gross_equity='10001' WHERE cohort_id='horizon_30d_size_5k'", "slippage_cost_mismatch"),
        ("UPDATE account_snapshots SET borrow_cost='2', gross_equity='10002' WHERE cohort_id='horizon_30d_size_5k'", "borrow_cost_mismatch"),
        ("UPDATE account_snapshots SET financing_cost='3', gross_equity='10003' WHERE cohort_id='horizon_30d_size_5k'", "financing_cost_mismatch"),
        ("UPDATE account_snapshots SET high_water_mark='9999' WHERE cohort_id='horizon_30d_size_5k'", "high_water_mark_below_net_equity"),
        ("UPDATE account_snapshots SET long_market_value='500', net_equity='10500', gross_equity='10500', high_water_mark='10500' WHERE cohort_id='horizon_30d_size_5k'", "long_market_value_mismatch"),
        ("UPDATE account_snapshots SET net_equity='NaN' WHERE cohort_id='horizon_30d_size_5k'", "non_finite_or_invalid_decimal"),
    ],
)
def test_cross_table_reconciliation_mismatch_fails_closed(tmp_path: Path, sql: str, expected_reason: str) -> None:
    sess = "2026-10-05"
    repo, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        conn.execute(sql)

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "failed"
    assert rep["performance_claims_withheld"] is True
    assert any(v["code"] == "equity_conservation" and v["reason"] == expected_reason for v in rep["invariant_violations"])
    assert {"code": "tier1_invariant_violation", "scope": "equity_conservation"} in rep["diagnostics"]
    hist = history_entry_from_report(rep, elapsed_s=0.5)
    assert hist["outcome"] == "failed" and hist["success"] is False and hist["execution_valid"] is False
    assert "tier1 invariant violation" in hist["error"]
    assert "## Invariant violations" in render_operational_report(rep)
    json.dumps(rep, sort_keys=True, allow_nan=False)
    # Standalone re-check against final report is strictly idempotent (works with default tuple row_factory).
    with sqlite3.connect(db_path) as raw_conn:
        assert check_session_invariants(raw_conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, report=rep) == rep["invariant_violations"]


def test_strict_ledger_rejects_empty_cash_events(tmp_path: Path) -> None:
    sess = "2026-10-05"
    repo, db_path = _seed_db(tmp_path, [sess], with_cash_events=False)
    assert build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)["outcome"] == "clean"
    with sqlite3.connect(db_path) as conn:
        v = check_session_invariants(conn, session=sess, epoch_id=EPOCH, cohorts=COHORTS, strict_ledger=True)
    assert any(row["reason"] == "cash_events_mismatch" for row in v)


def test_lot_quantities_enforce_exact_split_adjusted_closure_conservation(tmp_path: Path) -> None:
    s1, s2 = "2026-10-05", "2026-10-06"
    repo, db_path = _seed_db(tmp_path, [s1, s2])
    c0 = COHORTS[0]
    with sqlite3.connect(db_path) as conn:
        for tkr in ("NEG", "OVER", "CLBAD", "SPLTOK", "SPLTBAD"):
            _add_mark(conn, tkr, s2, "100")
        _add_entry(conn, cohort=c0, session=s2, idx="neg", ticker="NEG", event_key="e1", original_qty=10, open_qty=-1)
        _add_entry(conn, cohort=c0, session=s2, idx="over", ticker="OVER", event_key="e2", original_qty=5, open_qty=7)
        _, _, _, clbad = _add_entry(conn, cohort=c0, session=s2, idx="clbad", ticker="CLBAD", event_key="e3", original_qty=10, open_qty=2)
        _insert(conn, "lot_closures", closure_id="c:clbad", cohort_id=c0, lot_id=clbad, fill_id="fill:clbad", quantity=10, realized_pnl="0")

        # Pre-split closure of 4 on s1, then 2:1 split on s2 -> original=20, scaled closed=8; open=12 valid, open=11 corrupt!
        for idx, tkr, ek, open_q in (("spltok", "SPLTOK", "e4", 12), ("spltbad", "SPLTBAD", "e5", 11)):
            _, _, fid, lid = _add_entry(conn, cohort=c0, session=s1, idx=idx, ticker=tkr, event_key=ek, original_qty=20, open_qty=open_q)
            _insert(conn, "lot_closures", closure_id=f"c:{idx}", cohort_id=c0, lot_id=lid, fill_id=fid, quantity=4, realized_pnl="0")
            _insert(conn, "corporate_actions", action_id=f"ca:{idx}", ticker=tkr, session=s2, action_type="split", ratio="2", source="alpaca", fetched_at=f"{s2}T12:00:00+00:00", verified=1)
            _insert(conn, "lot_action_applications", application_id=f"app:{idx}", action_id=f"ca:{idx}", lot_id=lid, applied_at=f"{s2}T12:00:00+00:00", detail="2:1")

    with sqlite3.connect(db_path) as conn:
        found = {(v["lot_id"], v["reason"]) for v in check_session_invariants(conn, session=s2, epoch_id=EPOCH, cohorts=COHORTS) if v["code"] == "lot_quantity_invalid"}
    assert found == {
        ("lot:neg", "negative_open_qty"),
        ("lot:over", "open_qty_exceeds_original_qty"),
        ("lot:clbad", "closed_lot_nonzero_open_qty"),
        ("lot:spltbad", "lot_closure_quantity_mismatch"),
    }


def test_unprotected_open_lot_requires_exact_sum_valid_rule_positive_stop_and_latest_scope(tmp_path: Path) -> None:
    s1, s2 = "2026-10-05", "2026-10-06"
    repo, db_path = _seed_db(tmp_path, [s1, s2])
    c0, c1 = COHORTS
    with sqlite3.connect(db_path) as conn:
        for tkr in ("PART", "ZEROSTOP", "BADRULE", "SPLITEX", "UNSTAGED"):
            _add_mark(conn, tkr, s1, "100")
            _add_mark(conn, tkr, s2, "100")
        # 1/100 partial exit coverage -> violation!
        _, _, _, l_part = _add_entry(conn, cohort=c0, session=s1, idx="part", ticker="PART", event_key="e1", original_qty=100, open_qty=100)
        _link_exit(conn, cohort=c0, lot_id=l_part, intent_id="ex:part", qty=1, stop_price="90")
        # resting_stop with stop_price == 0 -> violation!
        _, _, _, l_zs = _add_entry(conn, cohort=c0, session=s1, idx="zs", ticker="ZEROSTOP", event_key="e2", original_qty=10, open_qty=10)
        _link_exit(conn, cohort=c0, lot_id=l_zs, intent_id="ex:zs", qty=10, stop_price="0")
        # invalid price_rule -> violation!
        _, _, _, l_br = _add_entry(conn, cohort=c0, session=s1, idx="br", ticker="BADRULE", event_key="e3", original_qty=10, open_qty=10)
        _link_exit(conn, cohort=c0, lot_id=l_br, intent_id="ex:br", qty=10, price_rule="market_on_close")
        # two pending exits summing to 100 (60 + 40) -> valid!
        _, _, _, l_ok = _add_entry(conn, cohort=c0, session=s1, idx="ok", ticker="SPLITEX", event_key="e4", original_qty=100, open_qty=100)
        _link_exit(conn, cohort=c0, lot_id=l_ok, intent_id="ex:ok1", qty=60, stop_price="92")
        _link_exit(conn, cohort=c0, lot_id=l_ok, intent_id="ex:ok2", qty=40, price_rule="next_session_open")
        # unstaged cohort on s2 -> skipped!
        conn.execute("DELETE FROM staging_runs WHERE cohort_id=? AND session=?", (c1, s2))
        _add_entry(conn, cohort=c1, session=s2, idx="unst", ticker="UNSTAGED", event_key="e5", original_qty=5, open_qty=5)

    # Historical re-render of s1 (< max_session s2) MUST NOT mis-audit live mutable lots.open_qty!
    rep_s1 = build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS)
    assert [v for v in rep_s1["invariant_violations"] if v["code"] == "unprotected_open_lot"] == []
    assert [v for v in rep_s1["invariant_violations"] if v.get("field") == "long_market_value"] == []

    # Latest session s2 catches partial 1/100, stop_price=0, and invalid price_rule; allows 60+40 and unstaged c1.
    with sqlite3.connect(db_path) as conn:
        unprot = {
            (v["lot_id"], v["covered_qty"])
            for v in check_session_invariants(conn, session=s2, epoch_id=EPOCH, cohorts=COHORTS)
            if v["code"] == "unprotected_open_lot"
        }
    assert unprot == {("lot:part", 1), ("lot:zs", 0), ("lot:br", 0)}


def test_invalid_mark_price_rejects_zero_negative_nan_and_inf(tmp_path: Path) -> None:
    sess = "2026-10-05"
    repo, db_path = _seed_db(tmp_path, [sess])
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "ZEROX", sess, "0.00", open_="10", mark_id="m0")
        _add_mark(conn, "NEGX", sess, "-1", open_="0", mark_id="m1")
        _add_mark(conn, "NANX", sess, "NaN", open_="Infinity", mark_id="m2")
        _add_mark(conn, "PAST", "2026-10-02", "0", open_="-5", mark_id="m3")
    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == "failed"
    assert {(v["ticker"], v["field"], v["reason"]) for v in rep["invariant_violations"] if v["code"] == "invalid_mark_price"} == {
        ("ZEROX", "close", "non_positive_price"),
        ("NEGX", "open", "non_positive_price"),
        ("NEGX", "close", "non_positive_price"),
        ("NANX", "open", "non_finite_or_invalid"),
        ("NANX", "close", "non_finite_or_invalid"),
    }


def test_generation_wide_duplicate_event_key_and_xnys_stoploss_cooldown(tmp_path: Path) -> None:
    # Span across Thanksgiving (2026-11-26 XNYS holiday!) to prove XNYS trading-session cooldown, not calendar days.
    sessions = _xnys_sessions("2026-11-20", 10)  # s[0]=Nov20, s[6]=Dec1 (11 calendar days, 7th XNYS session!), s[7]=Dec2 (8th!)
    s_old = "2026-09-01"
    repo, db_path = _seed_db(tmp_path, [s_old, *sessions], reentry_cooldown_days=7)
    c0, c1 = COHORTS
    assert (date.fromisoformat(sessions[6]) - date.fromisoformat(sessions[0])).days > 7

    with sqlite3.connect(db_path) as conn:
        # Generation-wide duplicate consumed event_key > 60 days apart -> caught!
        _add_entry(conn, cohort=c0, session=s_old, idx="dup1", ticker="DUP", event_key="ev-dup", original_qty=5, open_qty=0)
        _insert(conn, "lot_closures", closure_id="cl:d1", cohort_id=c0, lot_id="lot:dup1", fill_id="fill:dup1", quantity=5, realized_pnl="0")
        _add_entry(conn, cohort=c0, session=sessions[0], idx="dup2", ticker="DUP", event_key="ev-dup", original_qty=5, open_qty=0)
        _insert(conn, "lot_closures", closure_id="cl:d2", cohort_id=c0, lot_id="lot:dup2", fill_id="fill:dup2", quantity=5, realized_pnl="0")
        # Single entry intent split into 2 lots -> NOT duplicate.
        ss, ii, ff, _ = _add_entry(conn, cohort=c1, session=sessions[0], idx="sp1", ticker="SP", event_key="ev-sp", original_qty=5, open_qty=0)
        _insert(conn, "lot_closures", closure_id="cl:sp1", cohort_id=c1, lot_id="lot:sp1", fill_id=ff, quantity=5, realized_pnl="0")
        _add_entry(conn, cohort=c1, session=sessions[0], idx="sp2", ticker="SP", event_key="ev-sp", original_qty=5, open_qty=0, signal_id=ss, intent_id=ii, fill_id=ff, create_signal=False, create_fill=False)
        _insert(conn, "lot_closures", closure_id="cl:sp2", cohort_id=c1, lot_id="lot:sp2", fill_id=ff, quantity=5, realized_pnl="0")

        # 3 exits on sessions[0]: resting_stop (RSTP), check_exit stop_loss (CSLP), and hold_period (HOLD).
        for tkr, rule, meta in (
            ("RSTP", "resting_stop", None),
            ("CSLP", "next_session_open", {"exit_reason": "stop_loss"}),
            ("HOLD", "next_session_open", {"exit_reason": "hold_period"}),
        ):
            sig, _, _, lid = _add_entry(conn, cohort=c1, session=s_old, idx=f"o-{tkr}", ticker=tkr, event_key=f"ev-o-{tkr}", original_qty=5, open_qty=0)
            _link_exit(conn, cohort=c1, lot_id=lid, intent_id=f"sx:{tkr}", qty=5, price_rule=rule, stop_price="90", status="filled", created_at=f"{s_old}T20:00:00+00:00", eligible_session=sessions[0], terminal_at=f"{sessions[0]}T14:30:00+00:00", meta=meta, signal_id=sig)
            _insert(conn, "fills", fill_id=f"sf:{tkr}", cohort_id=c1, intent_id=f"sx:{tkr}", side="sell", session=sessions[0], quantity=5)
            _insert(conn, "lot_closures", closure_id=f"scl:{tkr}", cohort_id=c1, lot_id=lid, fill_id=f"sf:{tkr}", quantity=5, realized_pnl="0")
            # Re-enter on sessions[6] (7th XNYS session inclusive -> RSTP & CSLP violate, HOLD clean!).
            _, _, ef6, el6 = _add_entry(conn, cohort=c1, session=sessions[6], idx=f"r6-{tkr}", ticker=tkr, event_key=f"ev-r6-{tkr}", original_qty=5, open_qty=0)
            _insert(conn, "lot_closures", closure_id=f"cl6:{tkr}", cohort_id=c1, lot_id=el6, fill_id=ef6, quantity=5, realized_pnl="0")
            # Re-enter on sessions[7] (8th XNYS session -> ALL clean!).
            _, _, ef7, el7 = _add_entry(conn, cohort=c1, session=sessions[7], idx=f"r7-{tkr}", ticker=tkr, event_key=f"ev-r7-{tkr}", original_qty=5, open_qty=0)
            _insert(conn, "lot_closures", closure_id=f"cl7:{tkr}", cohort_id=c1, lot_id=el7, fill_id=ef7, quantity=5, realized_pnl="0")

    rep_6 = build_operational_report(repo, GEN_ID, sessions[6], expected_cohorts=COHORTS)
    assert rep_6["outcome"] == "failed"
    assert [v["event_key"] for v in rep_6["invariant_violations"] if v["code"] == "duplicate_consumed_event_key"] == ["ev-dup"]
    assert sorted(v["ticker"] for v in rep_6["invariant_violations"] if v["code"] == "reentry_cooldown_violation") == ["CSLP", "RSTP"]

    rep_7 = build_operational_report(repo, GEN_ID, sessions[7], expected_cohorts=COHORTS)
    assert [v for v in rep_7["invariant_violations"] if v["code"] == "reentry_cooldown_violation"] == []


# ---------------------------------------------------------------------------
# 2. Quiet-anomaly detectors (parametrized exact n-1 vs n boundaries)
# ---------------------------------------------------------------------------


def test_quiet_anomaly_zero_signal_streak_boundary_off_season_and_reset(tmp_path: Path) -> None:
    sessions = _xnys_sessions("2026-01-05", 6)
    overrides: dict[tuple[str, str], dict[str, Any]] = {}
    for s in sessions:
        overrides[(s, "weather_ag")] = {"evidence": {"source_coverage": {"noaa": {"complete": True, "off_season_skipped": True}}}}
        overrides[(s, "supply_chain")] = {"evidence": {"source_coverage": {"usda": {"complete": True, "crops": {"CORN": {"off_season_skipped": True}, "SOYBEANS": {"off_season_skipped": True}}}}}}
        overrides[(s, "commodity_macro")] = {"evidence": {"source_coverage": {"usda": {"complete": True, "crops": {"CORN": {"off_season_skipped": True}, "WHEAT": {"off_season_skipped": False}}}}}}
        overrides[(s, "govt_contracts")] = {"status": "disabled_by_policy", "evidence": {"reason": "retired"}}
    repo, db_path = _seed_db(tmp_path, sessions, health_overrides=overrides)

    assert build_operational_report(repo, GEN_ID, sessions[3], expected_cohorts=COHORTS)["quiet_anomalies"] == []
    rep_5 = build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)
    assert rep_5["outcome"] == "clean" and rep_5["performance_claims_withheld"] is False
    assert [(a["strategy"], a["streak_sessions"]) for a in rep_5["quiet_anomalies"]] == [("commodity_macro", 5), ("earnings_call", 5)]
    assert "## Quiet anomalies" in render_operational_report(rep_5)

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE session_runs SET valid=0 WHERE session=? AND cohort_id=?", (sessions[2], COHORTS[0]))
    assert build_operational_report(repo, GEN_ID, sessions[4], expected_cohorts=COHORTS)["quiet_anomalies"] == []


@pytest.mark.parametrize(
    ("mode", "statuses_or_days", "expected_codes"),
    [
        ("zero_fill", 9, []),
        ("zero_fill", 10, ["portfolio_zero_fill_streak"]),
        ("zero_fill_with_fill", 10, []),
        ("rejection", ["rejected"] * 3 + ["pending"] * 2, []),
        ("rejection", ["rejected", "rejected", "filled", "filled"], []),
        ("rejection", ["rejected", "rejected", "rejected", "filled"], ["intent_rejection_spike"]),
        ("rejection", ["rejected"] * 3 + ["filled", "expired"], []),
        ("rejection", ["rejected"] * 4 + ["filled"], ["intent_rejection_spike"]),
        ("degraded_health", 2, []),
        ("degraded_health", 3, ["degraded_session_streak"]),
        ("degraded_mixed_committee_and_issue", 3, ["degraded_session_streak"]),
        ("degraded_ipo_only", 3, []),
    ],
)
def test_quiet_anomalies_parametrized_boundaries(tmp_path: Path, mode: str, statuses_or_days: Any, expected_codes: list[str]) -> None:
    if mode.startswith("zero_fill"):
        sessions = _xnys_sessions("2026-09-01", int(statuses_or_days))
        overrides = {(s, st): {"status": "signals", "signal_count": 1} for s in sessions for st in STRATEGIES}
        repo, db_path = _seed_db(tmp_path, sessions, health_overrides=overrides)
        if mode == "zero_fill_with_fill":
            with sqlite3.connect(db_path) as conn:
                _insert(conn, "order_intents", intent_id="i0", cohort_id=COHORTS[0], side="buy", requested_qty=1, created_at=f"{sessions[0]}T20:00:00+00:00", eligible_session=sessions[0], price_rule="next_session_open", status="filled")
                _insert(conn, "fills", fill_id="f0", cohort_id=COHORTS[0], intent_id="i0", side="buy", session=sessions[0], quantity=1)
        rep = build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS)
        assert rep["outcome"] == "clean" and rep["performance_claims_withheld"] is False
    elif mode == "rejection":
        sess = "2026-10-05"
        repo, db_path = _seed_db(tmp_path, [sess])
        with sqlite3.connect(db_path) as conn:
            for i, st in enumerate(statuses_or_days):
                _insert(conn, "order_intents", intent_id=f"i-{i}", cohort_id=COHORTS[i % 2], side="buy", requested_qty=5, created_at=f"{sess}T14:00:00+00:00", eligible_session=sess, price_rule="next_session_open", status=st)
        rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
        assert rep["outcome"] == "clean"
    else:
        sessions = _xnys_sessions("2026-10-05", int(statuses_or_days))
        overrides = {(s, st): {"status": "signals", "signal_count": 1} for s in sessions for st in STRATEGIES}
        if mode == "degraded_health":
            for s in sessions:
                overrides[(s, "earnings_call")] = {"status": "data_failure", "signal_count": 0}
        elif mode == "degraded_mixed_committee_and_issue":
            overrides[(sessions[0], "supply_chain")] = {"status": "strategy_defect", "signal_count": 0}
        repo, db_path = _seed_db(tmp_path, sessions, health_overrides=overrides)
        with sqlite3.connect(db_path) as conn:
            if mode == "degraded_mixed_committee_and_issue":
                _insert(conn, "candidate_input_issues", issue_id="iss-1", epoch_id=EPOCH, session=sessions[1], dependency_kind="reference_bar", ticker="NVDA", payload_json=json.dumps({"reason_code": "invalid_data"}), created_at=sessions[1])
                _insert(conn, "committee_decisions", cohort_id=COHORTS[0], session=sessions[2], epoch_id=EPOCH, policy_id="foundation-30d", payload_json=json.dumps({"status": {"degraded": True}}), payload_sha256="0" * 64, created_at=sessions[2])
            elif mode == "degraded_ipo_only":
                for i, s in enumerate(sessions):
                    _insert(conn, "candidate_input_issues", issue_id=f"ipo-{i}", epoch_id=EPOCH, session=s, dependency_kind="volatility_history", ticker="UI", payload_json=json.dumps({"reason_code": "insufficient_history"}), created_at=s)
        rep = build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS)
        if mode == "degraded_mixed_committee_and_issue":
            assert rep["quiet_anomalies"][0]["causes"] == ["candidate_input_issues", "committee_degraded", "strategy_health"]
    assert [a["code"] for a in rep["quiet_anomalies"]] == expected_codes


# ---------------------------------------------------------------------------
# 3. Historical re-render (#10), determinism, and dormant fixes (#1, #6)
# ---------------------------------------------------------------------------


def test_historical_rerender_preserves_next_session_open_and_carried_resting_stops(tmp_path: Path) -> None:
    s1, s2, s3 = "2026-10-05", "2026-10-06", "2026-10-07"
    repo, db_path = _seed_db(tmp_path, [s1, s2, s3])
    c0 = COHORTS[0]
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "AAA", s1, "100")
        _add_mark(conn, "BBB", s1, "100")
        _add_mark(conn, "BBB", s2, "100")
        # 1) Carried resting_stop from s1 filled on s2.
        _, _, _, l_fill = _add_entry(conn, cohort=c0, session=s1, idx="rf", ticker="AAA", event_key="ev-rf", original_qty=5, open_qty=0)
        _link_exit(conn, cohort=c0, lot_id=l_fill, intent_id="rs-fill", qty=5, status="filled", created_at=f"{s1}T20:00:00+00:00", eligible_session=s1, terminal_at=f"{s2}T14:30:00+00:00")
        _insert(conn, "fills", fill_id="f-rs", cohort_id=c0, intent_id="rs-fill", side="sell", session=s2, quantity=5)
        _insert(conn, "lot_closures", closure_id="cl-rs", cohort_id=c0, lot_id=l_fill, fill_id="f-rs", quantity=5, realized_pnl="0")
        # 2) Carried resting_stop from s1 cancelled at 20:30 EDT on s2 (00:30 UTC on s3!).
        _, _, _, l_canc = _add_entry(conn, cohort=c0, session=s1, idx="rc", ticker="BBB", event_key="ev-rc", original_qty=5, open_qty=5)
        _link_exit(conn, cohort=c0, lot_id=l_canc, intent_id="rs-canc", qty=5, status="cancelled", created_at=f"{s1}T20:00:00+00:00", eligible_session=s1, terminal_at="2026-10-07T00:30:00+00:00")
        # 3) next_session_open entry staged on s1 for s2, later filled on s2 -> MUST stay "pending" when re-rendering s1!
        _insert(conn, "order_intents", intent_id="nso-t1", cohort_id=c0, side="buy", requested_qty=5, created_at=f"{s1}T20:00:00+00:00", eligible_session=s2, price_rule="next_session_open", status="filled", terminal_at=f"{s2}T14:30:00+00:00")
        _insert(conn, "fills", fill_id="f-nso", cohort_id=c0, intent_id="nso-t1", side="buy", session=s2, quantity=5)
        # 4) next_session_open entry staged on s1 for s2, cancelled on s2 -> also "pending" on s1!
        _insert(conn, "order_intents", intent_id="nso-c", cohort_id=c0, side="buy", requested_qty=5, created_at=f"{s1}T20:00:00+00:00", eligible_session=s2, price_rule="next_session_open", status="cancelled", terminal_at=f"{s2}T14:30:00+00:00")

    rep_s1 = build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS)
    assert rep_s1["cohorts"][c0]["order_intents"]["pending"] == 4  # 2 resting stops + 2 next_session_open T+1!
    assert rep_s1["cohorts"][c0]["order_intents"]["filled"] == 2

    rep_s2 = build_operational_report(repo, GEN_ID, s2, expected_cohorts=COHORTS)
    assert rep_s2["cohorts"][c0]["order_intents"]["filled"] == 2     # rs-fill + nso-t1
    assert rep_s2["cohorts"][c0]["order_intents"]["cancelled"] == 2  # rs-canc (20:30 EDT) + nso-c
    assert rep_s2["cohorts"][c0]["order_intents"]["pending"] == 0

    rep_s3 = build_operational_report(repo, GEN_ID, s3, expected_cohorts=COHORTS)
    assert rep_s3["cohorts"][c0]["order_intents"]["filled"] == 0
    assert rep_s3["cohorts"][c0]["order_intents"]["cancelled"] == 0


def test_report_json_and_md_are_byte_identical_without_volatile_timestamps(tmp_path: Path) -> None:
    sessions = _xnys_sessions("2026-09-01", 10)
    repo, db_path = _seed_db(tmp_path, sessions)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE account_snapshots SET net_equity='9999' WHERE cohort_id=? AND session=?", (COHORTS[0], sessions[-1]))
    pa = write_operational_report(build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS), tmp_path / "a")
    pb = write_operational_report(build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS), tmp_path / "b")
    assert pa["json"].read_bytes() == pb["json"].read_bytes()
    assert pa["markdown"].read_bytes() == pb["markdown"].read_bytes()
    data = json.loads(pa["json"].read_text(encoding="utf-8"))
    assert data["outcome"] == "failed" and data["invariant_violations"] and data["quiet_anomalies"]
    assert all(not (k.endswith("_at") or k == "timestamp") for item in (*data["invariant_violations"], *data["quiet_anomalies"]) for k in item)


def test_deterministic_source_coverage_strips_nested_noaa_volatile_fields_for_replay(tmp_path: Path) -> None:
    base = {"kind": "station_daily_csv", "bytes": 16073, "sha256": "abc123", "integrity_complete": True, "rows": 420}
    cov_miss = {"complete": True, "publication_assessed_at": "2027-04-02T22:00:01+00:00", "files": [{**base, "acquired_at": "t1", "acquisition_started_at": "t0", "acquisition_completed_at": "t1", "cache_hit": "miss"}]}
    cov_daily = {"complete": True, "files": [{**base, "acquired_at": "t2", "cache_hit": "daily"}]}
    assert _deterministic_source_coverage(cov_miss) == _deterministic_source_coverage(cov_daily) == {"complete": True, "files": [base]}
    assert cov_miss["files"][0]["cache_hit"] == "miss"

    db = GenerationDB(tmp_path / GENERATION_DB_FILENAME)
    db.initialize()
    try:
        for cov in (cov_miss, cov_daily):
            rec = classify_strategy_run(epoch_id=EPOCH, session=date(2027, 4, 2), policy_id="foundation-30d", strategy="weather_ag", data_sources=("noaa",), candidates=[], provider_errors={}, exception=None)
            rec.evidence["source_coverage"] = {"noaa": _deterministic_source_coverage(cov)}
            db.save_strategy_health(rec)
    finally:
        db.close()


def test_stage_cohort_persists_lowercase_exit_reason_in_order_intents_meta_json(tmp_path: Path) -> None:
    session = date(2026, 10, 5)
    cutoff = datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc)

    class _Stub:
        data_sources: tuple[str, ...] = ()

        def __init__(self, name: str, reason: str | None) -> None:
            self.name, self._reason = name, reason

        def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
            return {}

        def check_exit(self, **kwargs: Any) -> tuple[bool, str]:
            return (False, "") if self._reason is None else (True, self._reason)

    runner = DailyRunner(
        [CohortConfig("horizon_30d_size_50k", str(tmp_path / "c"), "30d", "50k", use_llm=False, committee_mode="formula")],
        GenerationConfig(enabled_strategies=("earnings_call", "weather_ag", "supply_chain")),
        generation_id=GEN_ID,
        generation_commit=COMMIT,
        state_dir=tmp_path / "state",
        strategies=[_Stub("earnings_call", " STOP_LOSS "), _Stub("weather_ag", "hold_period"), _Stub("supply_chain", None)],
    )
    try:
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, session)
        runner._epoch_id = epoch.epoch_id
        for idx, (strat, tkr) in enumerate((("earnings_call", "AAA"), ("weather_ag", "BBB"), ("supply_chain", "CCC"))):
            sig = SignalRecord(f"s-{idx}", epoch.epoch_id, book.policy_id, f"e-{idx}", strat, tkr, "long", cutoff, cutoff, date(2026, 10, 2), Decimal("100"), cutoff, f"h-{idx}")
            book.ledger.record_signal(sig)
            buy = OrderIntent(f"b-{idx}", (sig.signal_id,), book.ledger.cohort_id, "buy", 5, cutoff, session, "next_session_open", "pending", None, None)
            book.ledger.stage_intent(buy)
            book.ledger.apply_fill(buy, Fill(f"f-{idx}", buy.intent_id, "buy", session, cutoff, cutoff, Decimal("100"), Decimal("100"), 5, Decimal("0"), Decimal("0"), Decimal("0")))
        bars = {t: MarketBar(t, session, Decimal("94"), Decimal("100"), Decimal("93"), Decimal("94"), "fixture", cutoff, False) for t in ("AAA", "BBB", "CCC")}
        book.marked_account = book.ledger.mark(session, bars, epoch.epoch_id, cutoff)
        book.ledger.connection.execute("INSERT INTO session_runs VALUES ('sr1', ?, ?, 1, '', ?, ?)", (book.ledger.cohort_id, session.isoformat(), cutoff.isoformat(), cutoff.isoformat()))
        with runner.generation_db.transaction(immediate=True):
            runner._stage_cohort_in_tx(
                book, session, epoch.epoch_id, cutoff, next_session(session),
                [], [], {"overall_regime": "normal"}, {}, bars, {"AAA": 0.2, "BBB": 0.2, "CCC": 0.2},
                {}, {}, [], {"status": "no_candidates"}, {"complete": True}, [], [], [],
            )
        rows = {str(r[0]): (str(r[1]), r[2]) for r in book.ledger.connection.execute("SELECT s.ticker, i.price_rule, json_extract(i.meta_json, '$.exit_reason') FROM order_intents i JOIN intent_signals isg ON isg.intent_id=i.intent_id JOIN signals s ON s.signal_id=isg.signal_id WHERE i.side='sell'")}
        assert rows == {"AAA": ("next_session_open", "stop_loss"), "BBB": ("next_session_open", "hold_period"), "CCC": ("resting_stop", None)}
    finally:
        runner.close()


def test_v3_reentry_cooldown_and_non_positive_lot_qty_invariants(tmp_path: Path) -> None:
    """Verify check_session_invariants catches reentry_cooldown_violation and non_positive_original_qty on v3 DB."""
    s1, s2 = _xnys_sessions("2026-10-05", 2)
    repo, db_path = _seed_db(tmp_path, [s1, s2])
    c0 = COHORTS[0]
    with sqlite3.connect(db_path) as conn:
        _insert(conn, "signals", signal_id="s-stop", ticker="NVDA", event_key="ev-stop", reference_session=s1)
        _insert(conn, "signals", signal_id="s-re", ticker="NVDA", event_key="ev-re", reference_session=s2)
        _insert(conn, "order_intents", intent_id="i-stop", cohort_id=c0, side="sell", requested_qty=5, created_at=f"{s1}T20:00:00+00:00", eligible_session=s1, price_rule="resting_stop", status="filled", stop_price="95")
        _insert(conn, "intent_signals", intent_id="i-stop", cohort_id=c0, signal_id="s-stop")
        _insert(conn, "fills", fill_id="f-stop", cohort_id=c0, intent_id="i-stop", side="sell", session=s1, quantity=5)
        _insert(conn, "order_intents", intent_id="i-re", cohort_id=c0, side="buy", requested_qty=5, created_at=f"{s2}T14:00:00+00:00", eligible_session=s2, price_rule="next_session_open", status="filled")
        _insert(conn, "intent_signals", intent_id="i-re", cohort_id=c0, signal_id="s-re")
        _insert(conn, "fills", fill_id="f-re", cohort_id=c0, intent_id="i-re", side="buy", session=s2, quantity=5)
        # Verify original_qty == 0 is rejected by check_session_invariants.
        _insert(conn, "lots", lot_id="lot-zero", cohort_id=c0, ticker="AAPL", direction="long", opened_session=s2, original_qty=0, open_qty=0)

    rep = build_operational_report(repo, GEN_ID, s2, expected_cohorts=COHORTS)
    codes = {v["code"] for v in rep["invariant_violations"]}
    assert "reentry_cooldown_violation" in codes
    assert "lot_quantity_invalid" in codes
    assert any(v.get("reason") == "non_positive_original_qty" for v in rep["invariant_violations"])
    assert rep["outcome"] == "failed"
    assert rep["cohorts"][c0]["order_intents"]["filled"] == 1
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        assert isinstance(detect_quiet_anomalies(conn, session=s2, epoch_id=EPOCH, cohorts=COHORTS), list)


# ---------------------------------------------------------------------------
# 4. Quiet anomaly: govt_contracts_unreviewed_top_award (Sibling A policy)
# ---------------------------------------------------------------------------


def test_quiet_anomaly_govt_contracts_unreviewed_top_award_informational_and_clean(
    tmp_path: Path,
) -> None:
    s1, s2 = _xnys_sessions("2026-10-05", 2)
    overrides = {
        (s1, "govt_contracts"): {
            "status": "signals",
            "signal_count": 2,
            "evidence": {
                "data_sources": ["usaspending"],
                "non_actionable_reasons": ["unverified_recipient_issuer", "verified_no_listed_target"],
                "actionable_candidate_count": 1,
                "unreviewed_award_count": 1,
                "unreviewed_award_ids": ["70B01C27F00000215"],
            },
        },
        (s2, "govt_contracts"): {
            "status": "signals",
            "signal_count": 1,
            "evidence": {
                "data_sources": ["usaspending"],
                "non_actionable_reasons": ["verified_no_listed_target"],
                "actionable_candidate_count": 1,
            },
        },
    }
    repo, db_path = _seed_db(tmp_path, [s1, s2], health_overrides=overrides)
    # Add a second horizon row on s1 (same award) + a different epoch row that must not leak.
    with sqlite3.connect(db_path) as conn:
        extra_payload = {
            "health_id": f"h:{s1}:custom:6m:govt_contracts",
            "epoch_id": EPOCH,
            "session": s1,
            "policy_id": "custom:6m",
            "strategy": "govt_contracts",
            "status": "signals",
            "signal_count": 2,
            "evidence": {
                "data_sources": ["usaspending"],
                "non_actionable_reasons": ["unverified_recipient_issuer"],
                "actionable_candidate_count": 1,
                "unreviewed_award_count": 1,
                "unreviewed_award_ids": ["70B01C27F00000215"],
            },
        }
        _insert(
            conn,
            "strategy_health",
            health_id=extra_payload["health_id"],
            epoch_id=EPOCH,
            session=s1,
            strategy="govt_contracts",
            status="signals",
            payload_json=json.dumps(extra_payload),
        )
        other_epoch = {
            "health_id": f"h:{s2}:foundation-3m:govt_contracts:other",
            "epoch_id": "other-epoch-id",
            "session": s2,
            "policy_id": "foundation-3m",
            "strategy": "govt_contracts",
            "status": "signals",
            "signal_count": 1,
            "evidence": {
                "data_sources": ["usaspending"],
                "non_actionable_reasons": ["unverified_recipient_issuer"],
                "unreviewed_award_count": 1,
                "unreviewed_award_ids": ["OTHER-EPOCH-AWARD"],
            },
        }
        _insert(
            conn,
            "strategy_health",
            health_id=other_epoch["health_id"],
            epoch_id="other-epoch-id",
            session=s2,
            strategy="govt_contracts",
            status="signals",
            payload_json=json.dumps(other_epoch),
        )

    rep_s1 = build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS)
    assert rep_s1["outcome"] == "clean"
    assert rep_s1["input_coverage_valid"] is True
    assert rep_s1["source_health_failures"] == []
    assert rep_s1["invariant_violations"] == []
    assert rep_s1["performance_claims_withheld"] is False
    assert history_entry_from_report(rep_s1, elapsed_s=1.0)["success"] is True
    assert rep_s1["quiet_anomalies"] == [
        {
            "code": "govt_contracts_unreviewed_top_award",
            "strategy": "govt_contracts",
            "session": s1,
            "horizons": ["30d", "6m"],
            "count": 1,
            "award_ids": ["70B01C27F00000215"],
        }
    ]
    md = render_operational_report(rep_s1)
    assert "## Quiet anomalies" in md
    assert "govt_contracts_unreviewed_top_award" in md
    assert "70B01C27F00000215" in md
    # Purely deterministic output without volatile timestamps.
    pa = write_operational_report(rep_s1, tmp_path / "out_a")
    pb = write_operational_report(build_operational_report(repo, GEN_ID, s1, expected_cohorts=COHORTS), tmp_path / "out_b")
    assert pa["json"].read_bytes() == pb["json"].read_bytes()
    assert pa["markdown"].read_bytes() == pb["markdown"].read_bytes()
    assert all(not (k.endswith("_at") or k == "timestamp") for item in rep_s1["quiet_anomalies"] for k in item)

    # s2 has only verified_no_listed_target in EPOCH (s1 and other-epoch must not leak).
    rep_s2 = build_operational_report(repo, GEN_ID, s2, expected_cohorts=COHORTS)
    assert rep_s2["outcome"] == "clean"
    assert rep_s2["quiet_anomalies"] == []


@pytest.mark.parametrize(
    ("label", "status", "evidence", "expected_outcome", "expect_anomaly", "expected_count", "expected_award_ids"),
    [
        (
            "minimal_signals_without_award_ids",
            "signals",
            {"data_sources": ["usaspending"], "non_actionable_reasons": ["unverified_recipient_issuer"]},
            "clean",
            True,
            1,
            None,
        ),
        (
            "legitimate_no_event_with_unverified_reason",
            "legitimate_no_event",
            {"data_sources": ["usaspending"], "non_actionable_reasons": ["unverified_recipient_issuer"], "unreviewed_award_ids": ["UNV-A", "UNV-B"]},
            "clean",
            True,
            2,
            ["UNV-A", "UNV-B"],
        ),
        (
            "data_failure_must_not_emit_quiet_anomaly",
            "data_failure",
            {
                "data_sources": ["usaspending"],
                "provider_errors": {"analysis": "required_evidence_unavailable"},
                "non_actionable_reasons": ["unverified_recipient_issuer"],
                "unreviewed_award_ids": ["UNV-FAIL"],
            },
            "degraded",
            False,
            0,
            None,
        ),
        (
            "disabled_by_policy_must_not_emit",
            "disabled_by_policy",
            {"reason": "retired", "non_actionable_reasons": ["unverified_recipient_issuer"]},
            "clean",
            False,
            0,
            None,
        ),
        (
            "verified_no_listed_target_only_must_not_emit",
            "signals",
            {"data_sources": ["usaspending"], "non_actionable_reasons": ["verified_no_listed_target"]},
            "clean",
            False,
            0,
            None,
        ),
    ],
)
def test_quiet_anomaly_govt_contracts_unreviewed_top_award_boundaries(
    tmp_path: Path,
    label: str,
    status: str,
    evidence: dict[str, Any],
    expected_outcome: str,
    expect_anomaly: bool,
    expected_count: int,
    expected_award_ids: list[str] | None,
) -> None:
    sess = "2026-10-05"
    repo, _ = _seed_db(
        tmp_path / label,
        [sess],
        health_overrides={(sess, "govt_contracts"): {"status": status, "signal_count": 1 if status == "signals" else 0, "evidence": evidence}},
    )
    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep["outcome"] == expected_outcome, label
    assert rep["invariant_violations"] == [], label
    matches = [a for a in rep["quiet_anomalies"] if a["code"] == "govt_contracts_unreviewed_top_award"]
    if not expect_anomaly:
        assert matches == [], label
    else:
        assert len(matches) == 1, label
        assert matches[0]["count"] == expected_count
        assert matches[0]["horizons"] == ["30d"]
        assert matches[0].get("award_ids") == expected_award_ids


def test_end_to_end_daily_runner_govt_contracts_clean_unverified_to_operational_report(
    tmp_path: Path,
) -> None:
    """End-to-end: DailyRunner single-pass cap-norm -> SQLite strategy_health -> build_operational_report."""
    from types import SimpleNamespace
    from tradingagents.strategies.config import USASpendingConfig
    from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
    from tradingagents.strategies.trading_calendar import session_close

    sess = date(2026, 10, 9)
    sess_str = sess.isoformat()
    state_dir = tmp_path / "data" / "generations" / GEN_ID
    state_dir.mkdir(parents=True, exist_ok=True)
    cohort = CohortConfig("horizon_3m_size_100k", str(state_dir / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )
    raw_cfg = cfg.canonical_json().encode("utf-8")
    cfg_path = state_dir / "generation-config.json"
    cfg_path.write_bytes(raw_cfg)
    (state_dir.parent / "manifest.json").write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": GEN_ID,
                        "git_commit": COMMIT,
                        "git_branch": "main",
                        "worktree_path": "",
                        "state_dir": str(state_dir),
                        "config_file": str(cfg_path),
                        "config_sha256": hashlib.sha256(raw_cfg).hexdigest(),
                        "created_at": f"{sess_str}T00:00:00+00:00",
                        "status": "active",
                        "description": "e2e unverified scope skip",
                        "run_history": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": {"BA": {"market_cap": 1_000_000_000.0, "as_of_date": sess_str}}}

    verified_contract = {
        "award_id": "FA868227C0011",
        "award_key": "KEY-BA-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": sess_str,
        "observed_at": f"{sess_str}T14:00:00Z",
        "recipient_name": "THE BOEING COMPANY",
        "recipient_uei": "WZWRLY4G3PL8",
        "recipient_identity_status": "search_recipient",
        "amount": 40_000_000.0,
    }
    unverified_contract = {
        "award_id": "70B01C27F00000215",
        "award_key": "KEY-ALPHA-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": sess_str,
        "observed_at": f"{sess_str}T14:00:00Z",
        "recipient_name": "ALPHA PRIVATE HOLDINGS GROUP LLC",
        "recipient_uei": "ZZZZZZZZZZZZ",
        "recipient_identity_status": "native_award_verified",
        "amount": 120_000_000.0,
    }
    usa_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            "complete": False,
            "lookup_failures": 0,
            "verified": 1,
            "verified_no_listed_target": 0,
            "resolved": 1,
            "unresolved": 1,
            "crosswalk_version": "reviewed_2026-10-22",
        },
    }

    runner = DailyRunner(
        [cohort],
        cfg,
        generation_id=GEN_ID,
        generation_commit=COMMIT,
        state_dir=state_dir,
        strategies=[GovtContractsStrategy()],
    )
    try:
        runner.data_acquisition.registry = SimpleNamespace(
            get=lambda n: StaticProfiles() if n == "enrichment" else None
        )
        book = runner.cohorts[0]
        epoch = book.executor.ensure_metric_epoch(runner._metric_epoch_context, sess)
        runner._epoch_id = epoch.epoch_id
        cutoff = session_close(sess)
        shared_data = {
            "usaspending": {
                "data": {"contracts": [verified_contract, unverified_contract]},
                "coverage": usa_cov,
            }
        }
        profiles, govt_profile_errors = runner._prefetch_govt_market_caps(
            sess_str, sess, cutoff, shared_data, (), time.monotonic() + 60.0
        )
        assert govt_profile_errors == {}
        assert "BA" in profiles
        final_sigs, _, final_health = runner._screen_for_horizon(
            shared_data,
            sess_str,
            "3m",
            govt_profile_errors=govt_profile_errors,
        )
        assert [s["ticker"] for s in final_sigs] == ["BA"]
        for rec in final_health:
            runner.generation_db.save_strategy_health(rec)

        conn = runner.generation_db.shared_connection
        _insert(conn, "session_runs", session_run_id="sr:1", cohort_id=cohort.name, session=sess_str, valid=1, invalid_reason="", started_at=cutoff.isoformat(), completed_at=cutoff.isoformat())
        _insert(conn, "account_snapshots", snapshot_id="snap:1", cohort_id=cohort.name, epoch_id=epoch.epoch_id, session=sess_str, valid=1, invalid_reason="", cash="100000", long_market_value="0", short_liability="0", dividend_receivable="0", dividend_cash="0", realized_pnl="0", unrealized_pnl="0", slippage_cost="0", commission_cost="0", other_fees="0", borrow_cost="0", financing_cost="0", gross_equity="100000", net_equity="100000", high_water_mark="100000")
        _insert(conn, "staging_runs", staging_run_id="st:1", cohort_id=cohort.name, session=sess_str, epoch_id=epoch.epoch_id, policy_id=runner._policy_id_for_horizon("3m"), completed_at=cutoff.isoformat())
        conn.commit()
    finally:
        runner.close()

    rep = build_operational_report(tmp_path, GEN_ID, sess_str, expected_cohorts=(cohort.name,))
    assert rep["outcome"] == "clean"
    assert rep["input_coverage_valid"] is True
    assert rep["source_health_failures"] == []
    assert rep["invariant_violations"] == []
    assert rep["performance_claims_withheld"] is False
    assert rep["quiet_anomalies"] == [
        {
            "code": "govt_contracts_unreviewed_top_award",
            "strategy": "govt_contracts",
            "session": sess_str,
            "horizons": ["3m"],
            "count": 1,
            "award_ids": ["70B01C27F00000215"],
        }
    ]


# ---------------------------------------------------------------------------
# 5. Per-size-tier execution telemetry & size_tier_min_value_rejection_spike
# ---------------------------------------------------------------------------


def test_parse_cohort_size_tier_strict() -> None:
    assert parse_cohort_size_tier("horizon_30d_size_5k") == "5k"
    assert parse_cohort_size_tier("horizon_3m_size_10k") == "10k"
    assert parse_cohort_size_tier("horizon_6m_size_50k") == "50k"
    assert parse_cohort_size_tier("horizon_1y_size_100k") == "100k"
    assert parse_cohort_size_tier("horizon_30d_size_250k") == "250k"
    for non_tier in (
        "iso_rule_baseline",
        "iso_full_ai_pm",
        "iso_push_formula",
        "horizon__size_5k",
        "horizon_30d_size_",
        "prefix_horizon_30d_size_5k",
        "horizon_30d_size_5k_extra",
        "",
    ):
        assert parse_cohort_size_tier(non_tier) is None


@pytest.mark.parametrize(
    ("target_tier", "min_val_rej_count"),
    [
        ("10k", 3),
        ("50k", 2),
        ("100k", 2),
    ],
)
def test_size_tier_min_value_rejection_spike_fires_below_pooled_threshold(
    tmp_path: Path, target_tier: str, min_val_rej_count: int
) -> None:
    """Reproduces gen_012 Dec 10/14: one tier hits >=2 and >=50% min_position_value rejections
    while the 16-book pooled rejection rate stays well below 75%."""
    sess = "2026-12-10"
    repo, db_path = _seed_db(tmp_path, [sess], cohorts=EXPECTED_COHORTS)
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "AAPL", sess, "100")
        target_cohorts = [c for c in EXPECTED_COHORTS if parse_cohort_size_tier(c) == target_tier]
        other_cohorts = [c for c in EXPECTED_COHORTS if parse_cohort_size_tier(c) != target_tier]
        for idx, cid in enumerate(target_cohorts):
            if idx < min_val_rej_count:
                _insert(
                    conn,
                    "order_intents",
                    intent_id=f"rej-{cid}",
                    cohort_id=cid,
                    side="buy",
                    requested_qty=1,
                    created_at=f"{sess}T14:00:00+00:00",
                    eligible_session=sess,
                    price_rule="next_session_open",
                    status="rejected",
                    terminal_at=f"{sess}T14:30:00+00:00",
                    terminal_reason="min_position_value: $75 < $100",
                )
            else:
                _insert(
                    conn,
                    "order_intents",
                    intent_id=f"fill-{cid}",
                    cohort_id=cid,
                    side="buy",
                    requested_qty=5,
                    created_at=f"{sess}T14:00:00+00:00",
                    eligible_session=sess,
                    price_rule="next_session_open",
                    status="filled",
                    terminal_at=f"{sess}T14:30:00+00:00",
                    terminal_reason="authoritative fill applied",
                )
                _insert(
                    conn,
                    "fills",
                    fill_id=f"f-{cid}",
                    cohort_id=cid,
                    intent_id=f"fill-{cid}",
                    side="buy",
                    session=sess,
                    quantity=5,
                )
        for cid in other_cohorts:
            _insert(
                conn,
                "order_intents",
                intent_id=f"fill-{cid}",
                cohort_id=cid,
                side="buy",
                requested_qty=5,
                created_at=f"{sess}T14:00:00+00:00",
                eligible_session=sess,
                price_rule="next_session_open",
                status="filled",
                terminal_at=f"{sess}T14:30:00+00:00",
                terminal_reason="authoritative fill applied",
            )
            _insert(
                conn,
                "fills",
                fill_id=f"f-{cid}",
                cohort_id=cid,
                intent_id=f"fill-{cid}",
                side="buy",
                session=sess,
                quantity=5,
            )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=EXPECTED_COHORTS)
    assert rep["outcome"] == "clean"
    assert rep["invariant_violations"] == []
    assert rep["performance_claims_withheld"] is False
    assert history_entry_from_report(rep, elapsed_s=0.5)["success"] is True

    # Pooled rejection rate is 2/16 (12.5%) or 3/16 (18.75%) < 75%, so intent_rejection_spike must NOT fire.
    assert rep["quiet_anomalies"] == [
        {
            "code": "size_tier_min_value_rejection_spike",
            "tier": target_tier,
            "session": sess,
            "min_position_value_rejected": min_val_rej_count,
            "rejected": min_val_rej_count,
            "filled": 4 - min_val_rej_count,
            "total_terminal_due": 4,
            "threshold_ratio": "0.50",
        }
    ]
    summary = rep["tier_execution_summary"]
    assert list(summary.keys()) == ["5k", "10k", "50k", "100k"]
    assert summary[target_tier] == {
        "cohorts": 4,
        "filled": 4 - min_val_rej_count,
        "rejected": min_val_rej_count,
        "min_position_value_rejected": min_val_rej_count,
        "cancelled": 0,
        "expired": 0,
        "open_lots": 0,
    }
    md = render_operational_report(rep)
    assert "## Execution by size tier" in md
    assert f"| {target_tier} | 4 | {4 - min_val_rej_count} | {min_val_rej_count} | {min_val_rej_count} | 0 | 0 | 0 |" in md
    assert "size_tier_min_value_rejection_spike" in md
    # JSON round-trip preserves canonical tier ordering in rendered Markdown.
    reloaded = json.loads(json.dumps(rep, sort_keys=True))
    assert render_operational_report(reloaded) == md


@pytest.mark.parametrize(
    ("label", "cohorts", "intent_specs", "expect_summary"),
    [
        (
            "max_open_chase_pct_gap",
            EXPECTED_COHORTS,
            [
                (c, "rejected", "max_open_chase_pct: open gap 4.2% > 3.0%")
                if parse_cohort_size_tier(c) == "10k"
                else (c, "filled", "authoritative fill applied")
                for c in EXPECTED_COHORTS
            ],
            True,
        ),
        (
            "generic_non_min_value_rejections",
            EXPECTED_COHORTS,
            [
                (c, "rejected", "insufficient_cash")
                if parse_cohort_size_tier(c) == "50k"
                else (c, "filled", "authoritative fill applied")
                for c in EXPECTED_COHORTS
            ],
            True,
        ),
        (
            "substring_not_prefix_reason",
            EXPECTED_COHORTS,
            [
                (c, "rejected", "risk_note: min_position_value: $50 < $100")
                if parse_cohort_size_tier(c) == "10k"
                else (c, "filled", "authoritative fill applied")
                for c in EXPECTED_COHORTS
            ],
            True,
        ),
        (
            "single_min_value_rejection_below_count_floor",
            COHORTS,
            [
                ("horizon_30d_size_5k", "rejected", "min_position_value: $50 < $100"),
                ("horizon_30d_size_50k", "filled", "authoritative fill applied"),
            ],
            True,
        ),
        (
            "two_min_value_rejections_below_half_ratio",
            COHORTS,
            [
                ("horizon_30d_size_5k", "rejected", "min_position_value: $50 < $100"),
                ("horizon_30d_size_5k", "rejected", "min_position_value: $60 < $100"),
                ("horizon_30d_size_5k", "filled", "authoritative fill applied"),
                ("horizon_30d_size_5k", "filled", "authoritative fill applied"),
                ("horizon_30d_size_5k", "filled", "authoritative fill applied"),
            ],
            True,
        ),
        (
            "isolated_layout_iso_cohorts",
            ("iso_rule_baseline", "iso_push_formula", "iso_src_earnings_call", "iso_full_ai_pm"),
            [
                ("iso_rule_baseline", "rejected", "min_position_value: $50 < $100"),
                ("iso_push_formula", "rejected", "min_position_value: $50 < $100"),
                ("iso_src_earnings_call", "filled", "authoritative fill applied"),
                ("iso_full_ai_pm", "filled", "authoritative fill applied"),
            ],
            False,
        ),
        (
            "single_tier_only_no_multi_tier",
            ("horizon_30d_size_100k", "horizon_3m_size_100k", "horizon_6m_size_100k", "horizon_1y_size_100k"),
            [
                ("horizon_30d_size_100k", "rejected", "min_position_value: $50 < $100"),
                ("horizon_3m_size_100k", "rejected", "min_position_value: $50 < $100"),
                ("horizon_6m_size_100k", "filled", "authoritative fill applied"),
                ("horizon_1y_size_100k", "filled", "authoritative fill applied"),
            ],
            False,
        ),
    ],
)
def test_size_tier_min_value_rejection_spike_negative_boundaries(
    tmp_path: Path,
    label: str,
    cohorts: tuple[str, ...],
    intent_specs: list[tuple[str, str, str]],
    expect_summary: bool,
) -> None:
    sess = "2026-12-14"
    repo, db_path = _seed_db(tmp_path / label, [sess], cohorts=cohorts)
    with sqlite3.connect(db_path) as conn:
        for idx, (cid, status, reason) in enumerate(intent_specs):
            iid = f"int-{idx}"
            _insert(
                conn,
                "order_intents",
                intent_id=iid,
                cohort_id=cid,
                side="buy",
                requested_qty=5,
                created_at=f"{sess}T14:00:00+00:00",
                eligible_session=sess,
                price_rule="next_session_open",
                status=status,
                terminal_at=f"{sess}T14:30:00+00:00",
                terminal_reason=reason,
            )
            if status == "filled":
                _insert(
                    conn,
                    "fills",
                    fill_id=f"fill-{idx}",
                    cohort_id=cid,
                    intent_id=iid,
                    side="buy",
                    session=sess,
                    quantity=5,
                )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=cohorts)
    assert rep["outcome"] == "clean", label
    assert [a for a in rep["quiet_anomalies"] if a["code"] == "size_tier_min_value_rejection_spike"] == [], label
    md = render_operational_report(rep)
    if expect_summary:
        assert "tier_execution_summary" in rep, label
        assert "## Execution by size tier" in md, label
    else:
        assert "tier_execution_summary" not in rep, label
        assert "## Execution by size tier" not in md, label


def test_tier_execution_summary_json_and_markdown_counts_and_ordering(tmp_path: Path) -> None:
    sess = "2026-12-14"
    cohorts = (
        "horizon_30d_size_250k",
        "horizon_30d_size_100k",
        "horizon_30d_size_25k",
        "horizon_30d_size_50k",
        "horizon_30d_size_10k",
        "horizon_30d_size_5k",
        "horizon_3m_size_5k",
    )
    repo, db_path = _seed_db(tmp_path, [sess], cohorts=cohorts)
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "AAPL", sess, "100")
        # 5k tier: 2 cohorts, 1 filled + 1 open lot (+ 1 closed lot ignored), 2 min_position_value rejections, 1 generic rejection, 1 cancelled, 1 expired.
        _, _, _, lot_open = _add_entry(
            conn,
            cohort="horizon_30d_size_5k",
            session=sess,
            idx="5k-open",
            ticker="AAPL",
            event_key="ev-5k-open",
            original_qty=5,
            open_qty=5,
            price="100",
        )
        _link_exit(conn, cohort="horizon_30d_size_5k", lot_id=lot_open, intent_id="ex-5k-open", qty=5, stop_price="90")
        conn.execute(
            "UPDATE account_snapshots SET cash='9500', long_market_value='500', net_equity='10000', gross_equity='10000', high_water_mark='10000' WHERE cohort_id=?",
            ("horizon_30d_size_5k",),
        )
        _insert(conn, "cash_events", cash_event_id="ce:5k-buy", cohort_id="horizon_30d_size_5k", session=sess, event_type="fill", amount="-500", effective_at=sess, detail="buy")
        # Closed lot (open_qty=0) must NOT count toward open_lots.
        _insert(
            conn,
            "lots",
            lot_id="lot:5k-closed",
            fill_id="fill:5k-open",
            cohort_id="horizon_3m_size_5k",
            ticker="AAPL",
            direction="long",
            opened_session=sess,
            entry_price="100",
            original_qty=5,
            open_qty=0,
            margin_reserved="0",
        )
        for idx, (cid, status, reason) in enumerate(
            [
                ("horizon_30d_size_5k", "rejected", "min_position_value: $40 < $100"),
                ("horizon_3m_size_5k", "rejected", "min_position_value: $55 < $100"),
                ("horizon_3m_size_5k", "rejected", "max_open_chase_pct: 4.1% > 3.0%"),
                ("horizon_3m_size_5k", "cancelled", "stale_intent"),
                ("horizon_30d_size_5k", "expired", "ttl_elapsed"),
            ]
        ):
            _insert(
                conn,
                "order_intents",
                intent_id=f"int-5k-{idx}",
                cohort_id=cid,
                side="buy",
                requested_qty=2,
                created_at=f"{sess}T14:00:00+00:00",
                eligible_session=sess,
                price_rule="next_session_open",
                status=status,
                terminal_at=f"{sess}T14:30:00+00:00",
                terminal_reason=reason,
            )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=cohorts)
    summary = rep["tier_execution_summary"]
    assert list(summary.keys()) == ["5k", "10k", "50k", "100k", "250k", "25k"]
    assert summary["5k"] == {
        "cohorts": 2,
        "filled": 1,
        "rejected": 3,
        "min_position_value_rejected": 2,
        "cancelled": 1,
        "expired": 1,
        "open_lots": 1,
    }
    assert summary["100k"] == {
        "cohorts": 1,
        "filled": 0,
        "rejected": 0,
        "min_position_value_rejected": 0,
        "cancelled": 0,
        "expired": 0,
        "open_lots": 0,
    }
    md = render_operational_report(rep)
    assert "| 5k | 2 | 1 | 3 | 2 | 1 | 1 | 1 |" in md
    assert md.index("| 5k |") < md.index("| 10k |") < md.index("| 50k |") < md.index("| 100k |") < md.index("| 250k |") < md.index("| 25k |")


@pytest.mark.parametrize(
    ("mode", "issues_spec", "expect_streak", "expect_outcome"),
    [
        (
            "isolated_reference_bar_and_volatility",
            [
                ("reference_bar", "PFX", {"reason_code": "missing_data", "severity": "isolated"}),
                ("volatility_history", "UI", {"reason_code": "invalid_data", "severity": "isolated"}),
                ("reference_bar", "ZKH", {"reason_code": "stale_data", "severity": "isolated"}),
            ],
            False,
            "clean",
        ),
        (
            "provider_outage_trips_streak",
            [
                ("reference_bar", "PFX", {"reason_code": "missing_data", "severity": "provider_outage"}),
                ("volatility_history", "UI", {"reason_code": "insufficient_history", "severity": "provider_outage"}),
                ("reference_bar", "ZKH", {"reason_code": "provider_error", "severity": "provider_outage"}),
            ],
            True,
            "degraded",
        ),
        (
            "legacy_without_severity_missing_data_trips_streak",
            [
                ("reference_bar", "PFX", {"reason_code": "missing_data"}),
                ("reference_bar", "UI", {"reason_code": "missing_data"}),
                ("reference_bar", "ZKH", {"reason_code": "missing_data"}),
            ],
            True,
            "degraded",
        ),
        (
            "tampered_severity_fails_closed_and_trips_streak",
            [
                ("volatility_history", "PFX", {"reason_code": "insufficient_history", "severity": "bogus"}),
                ("volatility_history", "UI", {"reason_code": "insufficient_history", "severity": None}),
                ("volatility_history", "ZKH", {"reason_code": "insufficient_history", "severity": "unknown"}),
            ],
            True,
            "degraded",
        ),
    ],
)
def test_degraded_session_streak_respects_candidate_issue_severity(
    tmp_path: Path,
    mode: str,
    issues_spec: list[tuple[str, str, dict[str, Any]]],
    expect_streak: bool,
    expect_outcome: str,
) -> None:
    sessions = _xnys_sessions("2026-10-05", 3)
    overrides = {(s, st): {"status": "signals", "signal_count": 1} for s in sessions for st in STRATEGIES}
    repo, db_path = _seed_db(tmp_path / mode, sessions, health_overrides=overrides)
    with sqlite3.connect(db_path) as conn:
        for idx, (sess, (dep_kind, ticker, payload)) in enumerate(zip(sessions, issues_spec)):
            _insert(
                conn,
                "candidate_input_issues",
                issue_id=f"iss-{idx}",
                epoch_id=EPOCH,
                session=sess,
                dependency_kind=dep_kind,
                ticker=ticker,
                payload_json=json.dumps(payload),
                created_at=f"{sess}T20:00:00+00:00",
            )

    rep = build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS)
    assert rep["outcome"] == expect_outcome
    assert rep["staging_valid"] is (expect_outcome == "clean")
    streaks = [a for a in rep["quiet_anomalies"] if a["code"] == "degraded_session_streak"]
    if expect_streak:
        assert len(streaks) == 1
        assert streaks[0]["causes"] == ["candidate_input_issues"]
    else:
        assert streaks == []


def test_strategy_zero_signal_streak_stays_quiet_when_discovered_count_positive(tmp_path: Path) -> None:
    sessions = _xnys_sessions("2026-01-05", 5)
    overrides: dict[tuple[str, str], dict[str, Any]] = {}
    for s in sessions:
        # Active feed (all candidates deduped/filtered pre-LLM) -> must NOT trip streak.
        overrides[(s, "earnings_call")] = {"evidence": {"data_sources": ["finnhub"], "discovered_count": 3}}
        # Explicitly zero discovered -> still trips streak.
        overrides[(s, "supply_chain")] = {"evidence": {"data_sources": ["sec"], "discovered_count": 0}}
        # Non-int bool True must NOT be treated as int > 0 -> still trips streak.
        overrides[(s, "govt_contracts")] = {"evidence": {"data_sources": ["usaspending"], "discovered_count": True}}
        # Legacy row with discovered_count omitted -> still trips streak.
        overrides[(s, "commodity_macro")] = {"evidence": {"data_sources": ["cftc"]}}
        # discovered_count None -> still trips streak.
        overrides[(s, "weather_ag")] = {"evidence": {"data_sources": ["noaa"], "discovered_count": None}}

    repo, _ = _seed_db(tmp_path, sessions, health_overrides=overrides)
    rep = build_operational_report(repo, GEN_ID, sessions[-1], expected_cohorts=COHORTS)
    assert rep["outcome"] == "clean"
    flagged = [a["strategy"] for a in rep["quiet_anomalies"] if a["code"] == "strategy_zero_signal_streak"]
    assert flagged == ["commodity_macro", "govt_contracts", "supply_chain", "weather_ag"]


@pytest.mark.parametrize(
    ("label", "issues", "signals", "expect_fire", "expected_isolated", "expected_surviving"),
    [
        (
            "single_isolated_below_min_silent",
            [("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"})],
            [],
            False,
            1,
            0,
        ),
        (
            "two_isolated_vs_two_surviving_exact_half_silent",
            [
                ("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"}),
                ("UI", "volatility_history", {"reason_code": "invalid_data", "severity": "isolated"}),
            ],
            [("AAPL", "long", "foundation-30d"), ("MSFT", "short", "foundation-30d")],
            False,
            2,
            2,
        ),
        (
            "two_isolated_vs_one_surviving_fires",
            [
                ("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"}),
                ("UI", "volatility_history", {"reason_code": "invalid_data", "severity": "isolated"}),
            ],
            [
                ("AAPL", "long", "foundation-30d"),
                ("AAPL", "long", "foundation-3m"),  # duplicate ticker across horizons counts once
                ("GOOG", "neutral", "foundation-30d"),  # neutral does NOT count as directional
            ],
            True,
            2,
            1,
        ),
        (
            "two_isolated_vs_zero_surviving_fires",
            [
                ("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"}),
                ("UI", "volatility_history", {"reason_code": "insufficient_history"}),  # legacy inferred isolated
            ],
            [],
            True,
            2,
            0,
        ),
        (
            "duplicate_ticker_isolated_counts_once_silent",
            [
                ("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"}),
                ("PFX", "volatility_history", {"reason_code": "invalid_data", "severity": "isolated"}),
            ],
            [],
            False,
            1,
            0,
        ),
        (
            "provider_outage_not_counted_as_isolated",
            [
                ("PFX", "reference_bar", {"reason_code": "missing_data", "severity": "isolated"}),
                ("NVDA", "reference_bar", {"reason_code": "provider_error", "severity": "provider_outage"}),
            ],
            [],
            False,
            1,
            0,
        ),
    ],
)
def test_candidate_exclusion_spike_boundaries_and_informational_semantics(
    tmp_path: Path,
    label: str,
    issues: list[tuple[str, str, dict[str, Any]]],
    signals: list[tuple[str, str, str]],
    expect_fire: bool,
    expected_isolated: int,
    expected_surviving: int,
) -> None:
    sess = "2026-10-06"
    overrides = {(sess, st): {"status": "signals", "signal_count": 1} for st in STRATEGIES}
    repo, db_path = _seed_db(tmp_path / label, [sess], health_overrides=overrides)
    with sqlite3.connect(db_path) as conn:
        for idx, (ticker, dep_kind, payload) in enumerate(issues):
            _insert(
                conn,
                "candidate_input_issues",
                issue_id=f"iss-{idx}",
                epoch_id=EPOCH,
                session=sess,
                dependency_kind=dep_kind,
                ticker=ticker,
                payload_json=json.dumps(payload),
                created_at=f"{sess}T20:00:00+00:00",
            )
        for idx, (ticker, direction, policy_id) in enumerate(signals):
            _insert(
                conn,
                "signals",
                signal_id=f"sig-{idx}",
                epoch_id=EPOCH,
                policy_id=policy_id,
                event_key=f"ev-{idx}",
                strategy="earnings_call",
                ticker=ticker,
                direction=direction,
                observed_at=f"{sess}T15:00:00+00:00",
                reference_session=sess,
                reference_close="100",
                decision_at=f"{sess}T20:00:00+00:00",
                evidence_hash=f"eh-{idx}",
            )

    rep = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    has_outage = any(item["severity"] != "isolated" for item in rep["candidate_input_issues"])
    assert rep["outcome"] == ("degraded" if has_outage else "clean"), label
    assert rep["staging_valid"] is (not has_outage), label
    spikes = [a for a in rep["quiet_anomalies"] if a["code"] == "candidate_exclusion_spike"]
    if expect_fire:
        assert spikes == [
            {
                "code": "candidate_exclusion_spike",
                "session": sess,
                "isolated_tickers": expected_isolated,
                "surviving_directional_tickers": expected_surviving,
                "threshold_ratio": "0.50",
            }
        ], label
        assert "candidate_exclusion_spike" in render_operational_report(rep)
    else:
        assert spikes == [], label


def test_one_third_reverse_split_partially_closed_lot_exact_fraction_invariants(tmp_path: Path) -> None:
    """DC-M10: repeating 1/3 reverse split on partially closed lot passes check_session_invariants cleanly."""
    from dataclasses import replace
    from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
    from tradingagents.strategies.config import RiskGateSettings
    from tradingagents.strategies.execution import CorporateAction
    from tradingagents.strategies.execution.cost_model import PaperCostModel
    from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
    from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
    from tradingagents.strategies.trading_calendar import previous_session, session_close

    s0 = date(2026, 8, 3)
    s1 = next_session(s0)
    s2 = next_session(s1)
    cohort_id = "horizon_30d_size_50k"
    ledger = PortfolioLedger(tmp_path / GENERATION_DB_FILENAME, cohort_id, Decimal("50000"))
    try:
        with ledger.db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) "
                "VALUES ('ep-m10', 'gen_m10', 3, 'open', ?, NULL, '{}')",
                (s0.isoformat(),),
            )
        zero_cost = PaperCostModel({"slippage_bps": 0, "commission_per_fill": 0, "other_fee_per_fill": 0})
        cfg = replace(
            DEFAULT_GENERATION_CONFIG,
            risk_gate=RiskGateSettings(min_position_value=1.0, max_position_pct=1.0),
        )
        bridge = ExecutionBridge(cfg, ledger=ledger)
        bar = lambda d, px: MarketBar("RVSP", d, *(Decimal(px),) * 4, "fixture", session_close(d) + timedelta(minutes=20), False)
        sig = SignalRecord(
            "sig-1", "ep-m10", "foundation-30d", "ek-1", "earnings_call", "RVSP", "long",
            session_close(s0) - timedelta(days=3), session_close(s0) - timedelta(days=3), previous_session(s0), Decimal("30"), session_close(s0) - timedelta(days=3), "ev-1",
        )
        ledger.record_signal(sig)
        buy_i = OrderIntent("int-buy", ("sig-1",), cohort_id, "buy", 10, sig.decision_at, s0, "next_session_open", "pending", None, None)
        ledger.stage_intent(buy_i)
        assert bridge.execute_due_intent(buy_i, bar(s0, "30"), ledger.account_state(), {"processing_at": session_close(s0) + timedelta(minutes=25)}, zero_cost).status == "filled"
        lot_id = str(ledger.connection.execute("SELECT lot_id FROM lots WHERE open_qty > 0").fetchone()[0])
        sell_i = OrderIntent("int-sell", ("sig-1",), cohort_id, "sell", 4, session_close(s0), s1, "next_session_open", "pending", None, None)
        ledger.stage_exit_intent(sell_i, ((lot_id, 4),))
        assert bridge.execute_due_intent(sell_i, bar(s1, "30"), ledger.account_state(), {"processing_at": session_close(s1) + timedelta(minutes=25)}, zero_cost).status == "filled"

        split_act = CorporateAction("ca-rev3", "RVSP", s2, "split", Decimal("1") / Decimal("3"), None, "alpaca", session_close(s2), True)
        ledger.apply_corporate_actions(s2, [split_act], session_close(s2))
        ledger.record_marks(s2, {"RVSP": MarketBar("RVSP", s2, *(Decimal("90"),) * 4, "fixture", session_close(s2), False)}, session_close(s2), persist_all=True)
        ledger.snapshot_account(s2, "ep-m10", session_close(s2))
        ledger.record_session_complete(s2, session_close(s2))

        with ledger.db.connect(readonly=True) as ro_conn:
            violations = check_session_invariants(
                ro_conn, session=s2.isoformat(), epoch_id="ep-m10", cohorts=[cohort_id], strict_ledger=True
            )
        assert violations == [], f"Unexpected 1/3 reverse split violations: {violations}"
    finally:
        ledger.close()


def test_quiet_anomaly_borrow_fallback_rate_applied(tmp_path: Path) -> None:
    """M4: flagged=1 borrow_accruals emits non-blocking borrow_fallback_rate_applied; flagged=0 stays silent."""
    sess, s_next = "2026-08-03", "2026-08-04"
    repo, db_path = _seed_db(tmp_path, [sess, s_next])
    c0 = COHORTS[0]
    with sqlite3.connect(db_path) as conn:
        _add_mark(conn, "DE", sess, "200")
        _add_mark(conn, "DE", s_next, "200")
        _, _, _, lot_s = _add_entry(
            conn, cohort=c0, session=sess, idx="c0-de-s", ticker="DE",
            direction="short", event_key="ev-short-de", original_qty=2, open_qty=2, price="200",
        )
        _link_exit(
            conn, cohort=c0, lot_id=lot_s, intent_id="ex:c0-de-s", qty=2,
            side="cover", price_rule="resting_stop", stop_price="230",
            created_at=f"{sess}T20:00:00+00:00", eligible_session=s_next,
        )
        # Short proceeds (+400) minus borrow costs: session 1 borrow=0.04, session 2 borrow=3.25.
        # Real book.accrue_borrow() writes lot_id=NULL and cash_events.detail="borrow {ticker} {accrual_id}".
        _insert(conn, "cash_events", cash_event_id="ce:de-short", cohort_id=c0, session=sess, event_type="fill", amount="400.00", effective_at=sess, detail="short")
        _insert(conn, "cash_events", cash_event_id="ce:ba-ok", cohort_id=c0, session=sess, event_type="borrow", amount="-0.04", effective_at=sess, detail="borrow DE ba-ok")
        _insert(conn, "cash_events", cash_event_id="ce:ba-fb", cohort_id=c0, session=s_next, event_type="borrow", amount="-3.25", effective_at=s_next, detail="borrow DE ba-fb")
        # Session 1: normal IBKR borrow rate (flagged=0, lot_id=NULL) -> zero borrow_fallback_rate_applied anomalies.
        _insert(
            conn, "borrow_accruals", accrual_id="ba-ok", cohort_id=c0, lot_id=None,
            session=sess, amount="0.04", annual_rate="0.0035", flagged=0,
        )
        # Session 2: IBKR FTP outage fallback rate (flagged=1, lot_id=NULL) -> resolves ticker DE via cash_events!
        _insert(
            conn, "borrow_accruals", accrual_id="ba-fb", cohort_id=c0, lot_id=None,
            session=s_next, amount="3.25", annual_rate="0.30", flagged=1,
        )
        conn.execute(
            """UPDATE account_snapshots
               SET cash='10399.96', short_liability='400.00', borrow_cost='0.04',
                   gross_equity='10000.00', net_equity='9999.96', high_water_mark='10000.00'
               WHERE cohort_id=? AND session=?""",
            (c0, sess),
        )
        conn.execute(
            """UPDATE account_snapshots
               SET cash='10396.71', short_liability='400.00', borrow_cost='3.29',
                   gross_equity='10000.00', net_equity='9996.71', high_water_mark='10000.00'
               WHERE cohort_id=? AND session=?""",
            (c0, s_next),
        )

    rep_ok = build_operational_report(repo, GEN_ID, sess, expected_cohorts=COHORTS)
    assert rep_ok["outcome"] == "clean"
    assert not any(a["code"] == "borrow_fallback_rate_applied" for a in rep_ok["quiet_anomalies"])

    rep_fb = build_operational_report(repo, GEN_ID, s_next, expected_cohorts=COHORTS)
    assert rep_fb["outcome"] == "clean"
    assert rep_fb["invariant_violations"] == []
    fb_anomalies = [a for a in rep_fb["quiet_anomalies"] if a["code"] == "borrow_fallback_rate_applied"]
    assert fb_anomalies == [
        {
            "code": "borrow_fallback_rate_applied",
            "session": s_next,
            "flagged_accruals": 1,
            "cohorts": [c0],
            "tickers": ["DE"],
            "annual_rates": ["0.30"],
        }
    ]
    assert all(not (k.endswith("_at") or k == "timestamp") for a in rep_fb["quiet_anomalies"] for k in a)
    assert "borrow_fallback_rate_applied" in render_operational_report(rep_fb)
