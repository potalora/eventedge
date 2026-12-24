from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date

import pytest

from tradingagents.strategies.metrics import epochs as epochs_module
from tradingagents.strategies.metrics.epochs import EpochContext, EpochManager, _semantic_hash
from tradingagents.strategies.metrics.models import (
    METRIC_SCHEMA_VERSION,
    CandidateInputIssue,
    MetricEpoch,
    StrategyHealthRecord,
)
from tradingagents.strategies.state.generation_db import ALL_TABLES, GenerationDB


def _context(**changes: str) -> EpochContext:
    vals = dict(
        generation_id="gen_004", generation_commit="abc123", behavior_hash="behavior-a", config_hash="config-a",
        execution_clock_version="next_open_v1", pricing_version="raw_ohlc_v1", cost_model_version="paper_cost_v1",
    )
    vals.update(changes)
    return EpochContext(**vals)


def _epoch(epoch_id: str = "epoch-1", *, start_session: date = date(2026, 8, 3)) -> MetricEpoch:
    return MetricEpoch(
        epoch_id=epoch_id, generation_id="gen_004", generation_commit="abc123", behavior_hash="behavior-a",
        config_hash="config-a", metric_schema_version=METRIC_SCHEMA_VERSION, execution_clock_version="next_open_v1",
        pricing_version="raw_ohlc_v1", cost_model_version="paper_cost_v1",
        start_session=start_session, end_session=None, status="open", boundary_reason="initial",
    )


def _db(path) -> GenerationDB:
    db = GenerationDB(path)
    db.initialize()
    return db


def _health(health_id: str = "health-1") -> StrategyHealthRecord:
    return StrategyHealthRecord(
        health_id=health_id, epoch_id="epoch-1", session=date(2026, 8, 3), policy_id="30d",
        strategy="litigation", status="legitimate_no_event", signal_count=0,
        evidence={"provider": "courtlistener", "result_count": 0},
    )


def test_epoch_reuse_hashing_and_context_transitions(tmp_path, monkeypatch) -> None:
    store = _db(tmp_path / "m1.sqlite3")
    mgr = EpochManager(store)
    ep = mgr.ensure_epoch(_context(), date(2026, 8, 3))
    store.save_candidate_input_issue(CandidateInputIssue(
        issue_id="candidate-input-issue-alx-reference-bar", epoch_id=ep.epoch_id, session=date(2026, 8, 3),
        dependency_kind="reference_bar", ticker="ALX", reason_code="missing_data", created_at="2026-08-03T20:01:00+00:00",
    ))
    assert mgr.ensure_epoch(_context(), date(2026, 8, 4)) == ep
    assert mgr.ensure_epoch(_context(), date(2026, 8, 7)) == ep and store.load_epoch(ep.epoch_id).status == "open"

    # Hash sensitivity to every semantic context field + METRIC_SCHEMA_VERSION.
    base = _context()
    for field, val in (
        ("generation_id", "gen_005"), ("generation_commit", "def456"), ("behavior_hash", "behavior-b"),
        ("config_hash", "config-b"), ("execution_clock_version", "next_open_v2"),
        ("pricing_version", "adjusted_ohlc_v1"), ("cost_model_version", "paper_cost_v2"),
    ):
        assert _semantic_hash(replace(base, **{field: val})) != _semantic_hash(base)
    before_hash = _semantic_hash(base)
    monkeypatch.setattr(epochs_module, "METRIC_SCHEMA_VERSION", METRIC_SCHEMA_VERSION + 1)
    assert _semantic_hash(base) != before_hash
    monkeypatch.undo()

    # Context change closes prior epoch on previous session and opens new one.
    s2 = _db(tmp_path / "m2.sqlite3")
    m2 = EpochManager(s2)
    first = m2.ensure_epoch(_context(), date(2026, 8, 3))
    second = m2.ensure_epoch(_context(config_hash="config-b"), date(2026, 8, 5))
    assert first.epoch_id != second.epoch_id == m2.ensure_epoch(_context(config_hash="config-b"), date(2026, 8, 6)).epoch_id
    assert s2.load_epoch(first.epoch_id) == replace(first, end_session=date(2026, 8, 4), status="closed", boundary_reason="semantic_hash_changed")

    # Earlier session cannot reuse open epoch; suffix-only match with tampered config closes old epoch.
    s3 = _db(tmp_path / "m3.sqlite3")
    m3 = EpochManager(s3)
    e3 = m3.ensure_epoch(_context(), date(2026, 8, 4))
    with pytest.raises(ValueError, match="precedes current epoch start"):
        m3.ensure_epoch(_context(), date(2026, 8, 3))
    assert s3.load_epoch(e3.epoch_id) == e3

    s4 = _db(tmp_path / "m4.sqlite3")
    mismatched = replace(_epoch(f"gen_004-2026-08-03-{_semantic_hash(base)[:16]}"), config_hash="tampered-config")
    s4.save_epoch(mismatched)
    cur = EpochManager(s4).ensure_epoch(base, date(2026, 8, 4))
    assert cur.epoch_id != mismatched.epoch_id and s4.load_epoch(mismatched.epoch_id).status == "closed"


def test_invalidation_xnys_boundaries_immutability_and_wal_reopen(tmp_path) -> None:
    path = tmp_path / "m_inv.sqlite3"
    store = _db(path)
    mgr = EpochManager(store)
    for non_xnys in (date(2026, 8, 2), date(2026, 9, 7)):
        with pytest.raises(ValueError, match="not an XNYS session"):
            mgr.ensure_epoch(_context(), non_xnys)

    ep = mgr.ensure_epoch(_context(), date(2026, 8, 3))
    with pytest.raises(ValueError, match="not an XNYS session"):
        mgr.invalidate_current(date(2026, 8, 8), "missing_mark")
    assert store.load_epoch(ep.epoch_id) == ep

    invalid = mgr.invalidate_current(date(2026, 8, 4), "missing_mark")
    assert store.invalidate_epoch(ep.epoch_id, date(2026, 8, 4), "missing_mark") == invalid
    assert _db(path).load_epoch(ep.epoch_id) == invalid
    with pytest.raises(ValueError, match="conflicting epoch closure"):
        store.close_epoch(ep.epoch_id, date(2026, 8, 4), "other", False)
    with pytest.raises(ValueError, match="immutable epoch_id"):
        store.save_epoch(ep)

    # Reopen, current_epoch selection, WAL mode, ALL_TABLES, and immutability / ordering.
    p2 = tmp_path / "m_store.sqlite3"
    s2 = _db(p2)
    s2.save_epoch(_epoch("epoch-z", start_session=date(2026, 8, 3)))
    s2.save_epoch(_epoch("epoch-a", start_session=date(2026, 8, 4)))
    assert _db(p2).current_epoch().epoch_id == "epoch-a"
    with sqlite3.connect(p2) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert ALL_TABLES <= tables and "critical_gap_markers" not in tables
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    s3 = _db(tmp_path / "m_imm.sqlite3")
    e_imm, h_imm = _epoch(), _health()
    s3.save_epoch(e_imm); s3.save_epoch(e_imm)
    s3.save_strategy_health(h_imm); s3.save_strategy_health(h_imm)
    assert s3.load_epoch(e_imm.epoch_id) == e_imm and s3.read_strategy_health("epoch-1") == (h_imm,)
    with pytest.raises(ValueError, match="immutable epoch_id"):
        s3.save_epoch(replace(e_imm, config_hash="changed"))
    with pytest.raises(ValueError, match="immutable health_id"):
        s3.save_strategy_health(replace(h_imm, evidence={"provider": "other"}))

    h_z = replace(_health("health-z"), session=date(2026, 8, 4), status="data_failure")
    h_a = replace(_health("health-a"), session=date(2026, 8, 3))
    s4 = _db(tmp_path / "m_ord.sqlite3")
    for h in (h_z, h_a):
        s4.save_strategy_health(h)
    assert s4.read_strategy_health("epoch-1") == (h_a, h_z)

    # Direct close/invalidate boundary rules.
    s5 = _db(tmp_path / "m_close.sqlite3")
    e5 = _epoch()
    s5.save_epoch(e5)
    with pytest.raises(ValueError, match="not an XNYS session"):
        s5.close_epoch(e5.epoch_id, date(2026, 8, 8), "weekend_boundary")
    with pytest.raises(ValueError, match="not an XNYS session"):
        s5.invalidate_epoch(e5.epoch_id, date(2026, 9, 7), "holiday_boundary")
    assert s5.load_epoch(e5.epoch_id) == e5
    closed = s5.close_epoch("epoch-1", date(2026, 8, 4), "manual_boundary", False)
    assert s5.close_epoch("epoch-1", date(2026, 8, 4), "manual_boundary", False) == closed
    with pytest.raises(ValueError, match="conflicting epoch closure"):
        s5.invalidate_epoch("epoch-1", date(2026, 8, 4), "critical_gap")
