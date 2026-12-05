"""Behavioral and SQLite trigger integrity tests for standalone prediction_lab (schema v2)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tradingagents.strategies.data_sources.prediction_markets import PredictionMarketsSource
from tradingagents.strategies.experiments import prediction_lab as pl
from tradingagents.strategies.experiments._common import to_epoch_us
from tradingagents.strategies.experiments.prediction_lab import (
    LAB_TABLES,
    SCHEMA_VERSION,
    TIER1_FORBIDDEN_TABLES,
    ForwardOnlyViolationError,
    format_prediction_lab_json,
    format_prediction_lab_markdown,
    init_prediction_lab_db,
    record_clv,
    record_forecast,
    record_resolution,
    score_prediction_lab,
    snapshot_markets,
    validate_lab_db_path,
    write_prediction_lab_report,
)
from tradingagents.strategies.experiments.stats import summarize_sample


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _sample_quote(
    *,
    venue: str = "kalshi",
    market_id: str = "KXFED-26JUN-H25",
    yes_bid: float | None = 0.56,
    yes_ask: float | None = 0.58,
    yes_mid: float | None = None,
    last_price: float | None = None,
    observed_at: str = "2026-05-01T12:00:00Z",
    close_time: str | None = "2026-05-10T18:00:00Z",
    topic: str | None = "fed_rates",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "venue": venue,
        "market_id": market_id,
        "title": f"Market {market_id}",
        "topic": topic,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "observed_at": observed_at,
        "close_time": close_time,
    }
    if yes_mid is not None:
        row["yes_mid"] = yes_mid
    if last_price is not None:
        row["last_price"] = last_price
    return row


def test_schema_v2_exact_five_tables_integer_epoch_us_and_pragmas(tmp_path: Path) -> None:
    assert_worktree_import(pl)
    assert SCHEMA_VERSION == 2
    db_path = tmp_path / "prediction_lab.sqlite3"
    init_prediction_lab_db(db_path)

    with closing(sqlite3.connect(str(db_path))) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert tables == LAB_TABLES and len(tables) == 5
        assert "sqlite_sequence" not in tables
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        meta = dict(conn.execute("SELECT key, value FROM schema_metadata").fetchall())
        assert meta["schema_version"] == "2" and meta["kind"] == "prediction_lab"

        snap_cols = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(market_snapshots)").fetchall()}
        assert snap_cols["observed_at_us"] == "INTEGER" and snap_cols["close_time_us"] == "INTEGER"
        fc_cols = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(forecasts)").fetchall()}
        assert fc_cols["created_at_us"] == "INTEGER" and fc_cols["snapshot_observed_at_us"] == "INTEGER"
        clv_cols = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(clv_observations)").fetchall()}
        assert clv_cols["ref_observed_at_us"] == "INTEGER" and clv_cols["forecast_created_at_us"] == "INTEGER"
        res_cols = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(resolutions)").fetchall()}
        assert res_cols["resolved_at_us"] == "INTEGER"


def test_tier1_db_isolation_non_sqlite_and_legacy_schema_rejection(tmp_path: Path) -> None:
    for name in ("generation.sqlite3", "Generation.SQLITE3"):
        with pytest.raises(ValueError, match="Tier-1"):
            init_prediction_lab_db(tmp_path / name)

    target_gen = tmp_path / "generation.sqlite3"
    dangling = tmp_path / "lab_alias_broken.sqlite3"
    dangling.symlink_to(target_gen)
    with pytest.raises(ValueError, match="Tier-1"):
        init_prediction_lab_db(dangling)
    with pytest.raises(ValueError, match="Tier-1"):
        validate_lab_db_path(dangling, readonly=True)

    with closing(sqlite3.connect(str(target_gen))) as conn:
        conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
    live_link = tmp_path / "lab_alias_live.sqlite3"
    live_link.symlink_to(target_gen)
    with pytest.raises(ValueError, match="Tier-1"):
        init_prediction_lab_db(live_link)
    with pytest.raises(ValueError, match="Tier-1"):
        score_prediction_lab(live_link)

    for tier1_table in sorted(TIER1_FORBIDDEN_TABLES):
        renamed = tmp_path / f"gen_007_{tier1_table}.sqlite3"
        with closing(sqlite3.connect(str(renamed))) as conn:
            conn.execute(f"CREATE TABLE {tier1_table} (id INTEGER PRIMARY KEY)")
        with pytest.raises(ValueError, match=tier1_table):
            init_prediction_lab_db(renamed)
        with pytest.raises(ValueError, match=tier1_table):
            score_prediction_lab(renamed)
        sym = tmp_path / f"link_{tier1_table}.sqlite3"
        sym.symlink_to(renamed)
        with pytest.raises(ValueError, match=tier1_table):
            score_prediction_lab(sym)

    for bad in ("", ":memory:", "file:test.db?mode=memory"):
        with pytest.raises(ValueError):
            init_prediction_lab_db(bad)

    # Non-SQLite text file rejected.
    plain = tmp_path / "not_a_db.sqlite3"
    plain.write_text("hello world", encoding="utf-8")
    with pytest.raises(ValueError, match="not a SQLite"):
        score_prediction_lab(plain)

    # Legacy v1 schema version rejected cleanly (no raw OperationalError).
    v1_db = tmp_path / "legacy_v1.sqlite3"
    init_prediction_lab_db(v1_db)
    with closing(sqlite3.connect(str(v1_db))) as conn:
        conn.execute("UPDATE schema_metadata SET value = '1' WHERE key = 'schema_version'")
        conn.commit()
    with pytest.raises(ValueError, match="schema_version"):
        score_prediction_lab(v1_db)


def test_timestamps_idempotent_vs_conflicting_snapshots_and_duplicate_forecasts(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    init_prediction_lab_db(db)

    for bad_q in (
        _sample_quote(observed_at="2026-05-01T12:00:00"),
        _sample_quote(close_time="2026-05-10T18:00:00"),
        _sample_quote(observed_at="9999-12-31T23:00:00-02:00"),
    ):
        with pytest.raises(ValueError):
            snapshot_markets(db, [bad_q])

    # 14:00+02:00 == 07:00-05:00 == 12:00+00 -> identical quote deduplicates cleanly.
    res1 = snapshot_markets(
        db,
        [_sample_quote(observed_at="2026-05-01T14:00:00+02:00", close_time="2026-05-01T20:00:00-05:00")],
    )
    res2 = snapshot_markets(
        db,
        [_sample_quote(observed_at="2026-05-01 07:00:00-05", close_time="2026-05-02T01:00:00Z")],
    )
    assert res1["inserted_count"] == 1
    assert res2["inserted_count"] == 0 and res2["duplicate_count"] == 1
    snap_id = res1["snapshot_ids"][0]
    assert res2["snapshot_ids"][0] == snap_id

    # Verify stored value is exact INTEGER epoch microseconds.
    with closing(sqlite3.connect(str(db))) as conn:
        typ, val = conn.execute("SELECT typeof(observed_at_us), observed_at_us FROM market_snapshots WHERE snapshot_id = ?", (snap_id,)).fetchone()
        assert typ == "integer" and val == to_epoch_us("2026-05-01T12:00:00Z")

    # Conflicting quote at exact same (venue, market_id, observed_at_us) raises ValueError & rolls back batch.
    for conflict in (
        _sample_quote(observed_at="2026-05-01T12:00:00Z", close_time="2026-05-10T18:00:00Z"),
        _sample_quote(observed_at="2026-05-01T12:00:00Z", close_time="2026-05-02T01:00:00Z", yes_bid=0.55, yes_ask=0.59),
        _sample_quote(observed_at="2026-05-01T12:00:00Z", close_time="2026-05-02T01:00:00Z", last_price=0.57),
    ):
        with pytest.raises(ValueError, match="conflicting duplicate snapshot"):
            snapshot_markets(db, [_sample_quote(market_id="UNCOMMITTED"), conflict])
    with closing(sqlite3.connect(str(db))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM market_snapshots WHERE market_id = 'UNCOMMITTED'").fetchone()[0] == 0

    with pytest.raises(ValueError, match="timezone-aware"):
        record_forecast(db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65, created_at=datetime(2026, 5, 1, 13, 0, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        record_resolution(db, venue="kalshi", market_id="KXFED-26JUN-H25", outcome=1, resolved_at="2026-05-02T02:00:00")

    # 13:30+02:00 == 11:30Z < 12:00Z!
    with pytest.raises(ForwardOnlyViolationError, match="precedes"):
        record_forecast(db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65, created_at="2026-05-01T13:30:00+02:00")

    fc = record_forecast(db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65, created_at="2026-05-01T07:00:00-05:00")
    assert fc["created_at"] == "2026-05-01T12:00:00.000000Z"
    assert fc["snapshot_observed_at"] == "2026-05-01T12:00:00.000000Z"
    assert fc["close_time"] == "2026-05-02T01:00:00.000000Z"

    # Duplicate (snapshot_id, model_id, side) rejected so p-values cannot be inflated (#49).
    with pytest.raises(ValueError, match="duplicate forecast"):
        record_forecast(db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.70, created_at="2026-05-01T12:30:00Z")
    # Distinct side or distinct model_id succeeds.
    record_forecast(db, snapshot_id=snap_id, model_id="m1", side="no", p_model=0.35, created_at="2026-05-01T12:30:00Z")
    record_forecast(db, snapshot_id=snap_id, model_id="m2", side="yes", p_model=0.66, created_at="2026-05-01T12:30:00Z")


def test_forward_only_upper_bounds_overflow_and_append_only_triggers(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    snaps = snapshot_markets(
        db,
        [
            _sample_quote(market_id="M1", observed_at="2026-05-01T12:00:00.500000Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.40, yes_ask=0.44),
            _sample_quote(market_id="M1", observed_at="2026-05-01T13:00:00.499999Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.45, yes_ask=0.49),
            _sample_quote(market_id="M1", observed_at="2026-05-01T13:00:00.500000Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.46, yes_ask=0.50),
            _sample_quote(market_id="M1", observed_at="2026-05-02T11:59:59.500000Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.50, yes_ask=0.54),
            _sample_quote(market_id="M1", observed_at="2026-05-02T12:00:00.500000Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.52, yes_ask=0.56),
            _sample_quote(market_id="M1", observed_at="2026-05-03T12:00:00.000000Z", close_time="2026-05-03T12:00:00Z", yes_bid=0.98, yes_ask=1.00),
            _sample_quote(market_id="M-NOCLOSE", observed_at="2026-05-01T12:00:00Z", close_time=None),
            _sample_quote(market_id="M-OTHER", observed_at="2026-05-02T15:00:00Z", close_time="2026-05-03T12:00:00Z"),
            # Year 9999 overflow trigger bypass regression (#49).
            _sample_quote(market_id="M-MAX", observed_at="9999-12-31T23:30:00Z", close_time="9999-12-31T23:59:00Z", yes_bid=0.40, yes_ask=0.44),
            _sample_quote(market_id="M-MAX", observed_at="9999-12-31T23:30:01Z", close_time="9999-12-31T23:59:00Z", yes_bid=0.80, yes_ask=0.84),
        ],
    )
    s0, s_early_1h, s_ok_1h, s_early_24h, s_ok_24h, s_at_close, s_noclose, s_other, s_max0, s_max1 = snaps["snapshot_ids"]

    with pytest.raises(ForwardOnlyViolationError):
        record_forecast(db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6, created_at="2026-05-01T12:00:00.499999Z")
    with pytest.raises(ForwardOnlyViolationError):
        record_forecast(db, snapshot_id=s_noclose, model_id="m", side="yes", p_model=0.6, created_at="2026-05-01T12:01:00Z")
    for ts in ("2026-05-03T12:00:00Z", "2026-05-03T12:00:01Z"):
        with pytest.raises(ForwardOnlyViolationError):
            record_forecast(db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6, created_at=ts)

    fc = record_forecast(db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6, created_at="2026-05-01T12:00:00.500000Z")
    fid = fc["forecast_id"]
    fc_max = record_forecast(db, snapshot_id=s_max0, model_id="m", side="yes", p_model=0.6, created_at="9999-12-31T23:30:00Z")

    # Early CLV + year-9999 +1s overflow CLV rejected cleanly as ForwardOnlyViolationError.
    with pytest.raises(ForwardOnlyViolationError):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_early_1h, horizon_hours=1)
    with pytest.raises(ForwardOnlyViolationError):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_early_24h, horizon_hours=24)
    with pytest.raises(ForwardOnlyViolationError):
        record_clv(db, forecast_id=fc_max["forecast_id"], ref_snapshot_id=s_max1, horizon_hours=1)
    # Post-close / at-close CLV rejected in Python.
    with pytest.raises(ForwardOnlyViolationError, match="close_time"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_at_close, horizon_hours=24)

    for bad_h in (0, 6, 12, True):
        with pytest.raises(ValueError):
            record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=bad_h)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="does not match"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_other, horizon_hours=1)

    c1 = record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=1)
    assert c1["ref_observed_at"] == "2026-05-01T13:00:00.500000Z"
    assert c1["forecast_created_at"] == "2026-05-01T12:00:00.500000Z"
    with pytest.raises(ValueError, match="already recorded"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=1)

    # Early resolution at 2026-05-01T15:00:00Z blocks BOTH post-resolution forecast AND post-resolution 24h CLV!
    res = record_resolution(db, venue="kalshi", market_id="M1", outcome=True, resolved_at="2026-05-01T15:00:00Z")
    assert res["resolved_at"] == "2026-05-01T15:00:00.000000Z"
    for ts in ("2026-05-01T15:00:00Z", "2026-05-01T16:00:00Z"):
        with pytest.raises(ForwardOnlyViolationError, match="already resolved"):
            record_forecast(db, snapshot_id=s0, model_id="m_post", side="yes", p_model=0.8, created_at=ts)
    with pytest.raises(ForwardOnlyViolationError, match="resolution"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_24h, horizon_hours=24)

    fc2 = record_forecast(db, snapshot_id=s0, model_id="m2", side="no", p_model=0.3, created_at="2026-05-01T12:00:00.500000Z")

    # Non-bypassable raw SQLite constraints & triggers (even with foreign_keys=OFF).
    t0 = to_epoch_us("2026-05-01T12:00:00.500000Z")
    t_close = to_epoch_us("2026-05-03T12:00:00Z")
    t_res = to_epoch_us("2026-05-01T15:00:00Z")
    t_early_1h = to_epoch_us("2026-05-01T13:00:00.499999Z")
    t_ok_24h = to_epoch_us("2026-05-02T12:00:00.500000Z")
    t_max0 = to_epoch_us("9999-12-31T23:30:00Z")
    t_max1 = to_epoch_us("9999-12-31T23:30:01Z")

    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        # Invalid text dates ('2026-13-01'), floats, and out-of-range ints blocked by typeof/BETWEEN CHECK.
        for bad_val in ("2026-13-01T00:00:00.000000Z", "2026-05-03T12:00:00", 1700000000000000.5, 2**62):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO resolutions (venue, market_id, outcome, resolved_at_us) VALUES ('kalshi', 'M-BAD', 0, ?)",
                    (bad_val,),
                )
        # Raw post-resolution forecast insert.
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute(
                "INSERT INTO forecasts (snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                "VALUES (?, 'kalshi', 'M1', 'm_raw', 'yes', 0.9, 0.40, 0.44, 0.42, 0.46, 0.48, ?, ?, ?)",
                (s0, t0, t_close, t_res),
            )
        # Raw 1µs-early CLV insert.
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute(
                "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 1, ?, ?, 0.42, 0.47, 0.40, -0.05, -0.07)",
                (fc2["forecast_id"], s_early_1h, t0, t_early_1h),
            )
        # Raw year-9999 +1s CLV insert (old datetime() NULL bypass is structurally dead!).
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute(
                "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 1, ?, ?, 0.42, 0.82, 0.44, 0.40, 0.38)",
                (fc_max["forecast_id"], s_max1, t_max0, t_max1),
            )
        # Raw post-resolution & at-close CLV inserts.
        with pytest.raises(sqlite3.IntegrityError, match="resolution"):
            conn.execute(
                "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 24, ?, ?, 0.42, 0.54, 0.40, -0.12, -0.14)",
                (fc2["forecast_id"], s_ok_24h, t0, t_ok_24h),
            )
        with pytest.raises(sqlite3.IntegrityError, match="close_time"):
            conn.execute(
                "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 24, ?, ?, 0.42, 0.99, 0.40, -0.57, -0.59)",
                (fc2["forecast_id"], s_at_close, t0, t_close),
            )
        # Complete append-only triggers: UPDATE & DELETE blocked on forecasts, clv_observations, resolutions, referenced snapshots.
        for stmt, param in (
            ("UPDATE forecasts SET p_model = 0.99 WHERE forecast_id = ?", (fid,)),
            ("DELETE FROM forecasts WHERE forecast_id = ?", (fid,)),
            ("UPDATE clv_observations SET clv_vs_mid = 0.5 WHERE clv_id = ?", (c1["clv_id"],)),
            ("DELETE FROM clv_observations WHERE clv_id = ?", (c1["clv_id"],)),
            ("UPDATE resolutions SET outcome = 0 WHERE resolution_id = ?", (res["resolution_id"],)),
            ("DELETE FROM resolutions WHERE resolution_id = ?", (res["resolution_id"],)),
            ("UPDATE market_snapshots SET close_time_us = ? WHERE snapshot_id = ?", (t_close + 1, s0)),
            ("DELETE FROM market_snapshots WHERE snapshot_id = ?", (s0,)),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute(stmt, param)


def test_executable_side_edge_scoring_math_and_late_early_resolution_clv(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    one_sided = snapshot_markets(
        db,
        [
            _sample_quote(market_id="NO-ASK", yes_bid=0.45, yes_ask=None, yes_mid=0.45),
            _sample_quote(market_id="NO-BID", yes_bid=None, yes_ask=0.55, yes_mid=0.55),
        ],
    )["snapshot_ids"]
    with pytest.raises(ValueError, match="yes_ask"):
        record_forecast(db, snapshot_id=one_sided[0], model_id="m", side="yes", p_model=0.60, created_at="2026-05-01T12:00:00Z")
    with pytest.raises(ValueError, match="yes_bid"):
        record_forecast(db, snapshot_id=one_sided[1], model_id="m", side="no", p_model=0.40, created_at="2026-05-01T12:00:00Z")

    score_db = tmp_path / "score.sqlite3"
    specs = [
        ("kalshi", "K1", 0.56, 0.60, "yes", 0.80, 0.66, 0.72, 1),
        ("kalshi", "K2", 0.40, 0.44, "no", 0.20, 0.36, 0.28, 0),
        ("polymarket", "P1", 0.70, 0.74, "yes", 1.00, 0.76, 0.80, 1),
        ("polymarket", "P2", 0.28, 0.32, "no", 0.00, 0.35, 0.25, 0),
    ]
    for venue, mid_id, bid, ask, side, p_mod, r1, r24, outcome in specs:
        s_ids = snapshot_markets(
            score_db,
            [
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=bid, yes_ask=ask, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=r1 - 0.01, yes_ask=r1 + 0.01, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=r24 - 0.01, yes_ask=r24 + 0.01, observed_at="2026-05-02T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            ],
        )["snapshot_ids"]
        fc = record_forecast(score_db, snapshot_id=s_ids[0], model_id="alpha-v1", side=side, p_model=p_mod, created_at="2026-05-01T12:00:00Z")
        mid_entry = (bid + ask) / 2.0
        assert fc["edge_vs_book"] == pytest.approx((p_mod - ask) if side == "yes" else (bid - p_mod))
        assert fc["edge_vs_mid"] == pytest.approx((p_mod - mid_entry) if side == "yes" else (mid_entry - p_mod))
        c1 = record_clv(score_db, forecast_id=fc["forecast_id"], ref_snapshot_id=s_ids[1], horizon_hours=1)
        record_clv(score_db, forecast_id=fc["forecast_id"], ref_snapshot_id=s_ids[2], horizon_hours=24)
        assert c1["clv_vs_mid"] == pytest.approx((r1 - mid_entry) if side == "yes" else (mid_entry - r1))
        assert c1["clv_vs_book"] == pytest.approx((r1 - ask) if side == "yes" else (bid - r1))
        record_resolution(score_db, venue=venue, market_id=mid_id, outcome=outcome, resolved_at="2026-05-05T13:00:00Z")

    # Late-arriving resolution with resolved_at <= created_at excluded from Brier, edge, AND CLV.
    late_snaps = snapshot_markets(
        score_db,
        [
            _sample_quote(market_id="LATE", yes_bid=0.48, yes_ask=0.52, observed_at="2026-05-01T10:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="LATE", yes_bid=0.90, yes_ask=0.94, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    late_fc = record_forecast(score_db, snapshot_id=late_snaps[0], model_id="alpha-v1", side="yes", p_model=0.95, created_at="2026-05-01T12:00:00Z")
    record_clv(score_db, forecast_id=late_fc["forecast_id"], ref_snapshot_id=late_snaps[1], horizon_hours=1)
    record_resolution(score_db, venue="kalshi", market_id="LATE", outcome=1, resolved_at="2026-05-01T11:00:00Z")

    before_bytes = score_db.read_bytes()
    report = score_prediction_lab(score_db, n_buckets=5, n_resamples=200, seed=7)
    assert score_db.read_bytes() == before_bytes
    assert report["schema_version"] == 2 and report["status"] == "low_sample"
    assert report["counts"]["forecasts"] == 5 and report["counts"]["resolved_forecasts"] == 4
    assert report["counts"]["excluded_post_resolution_forecasts"] == 1
    assert report["counts"]["clv_1h"] == 4

    ps = report["probability_scoring"]
    exp_brier = ((0.8 - 1) ** 2 + (0.2 - 0) ** 2 + (1.0 - 1) ** 2 + (0.0 - 0) ** 2) / 4.0
    exp_mid = ((0.58 - 1) ** 2 + (0.42 - 0) ** 2 + (0.72 - 1) ** 2 + (0.30 - 0) ** 2) / 4.0
    exp_book = ((0.60 - 1) ** 2 + (0.40 - 0) ** 2 + (0.74 - 1) ** 2 + (0.28 - 0) ** 2) / 4.0
    assert ps["brier_score"] == pytest.approx(exp_brier)
    assert ps["bss_vs_mid"] == pytest.approx(1.0 - exp_brier / exp_mid)
    assert ps["bss_vs_book"] == pytest.approx(1.0 - exp_brier / exp_book)
    assert ps["log_loss"] == pytest.approx((-math.log(0.8) - math.log(0.8) - math.log(1.0 - 1e-6) - math.log(1.0 - 1e-6)) / 4.0)

    c1_vals = [0.66 - 0.58, 0.42 - 0.36, 0.76 - 0.72, 0.30 - 0.35]
    ref_sum = summarize_sample(c1_vals, alpha=0.05, seed=8, n_resamples=200)
    assert report["clv"]["1h"]["mean"] == pytest.approx(ref_sum["mean"])
    assert report["clv"]["1h"]["t_stat"] == pytest.approx(ref_sum["t_stat"])
    assert report["clv"]["1h"]["p_value"] == pytest.approx(ref_sum["p_value"])
    assert report["clv"]["1h"]["noise_floor_95"] == pytest.approx(ref_sum["noise_floor"])
    assert report["clv"]["1h"]["ci_lower"] == pytest.approx(ref_sum["bootstrap_ci"]["lower"])

    written = write_prediction_lab_report(tmp_path / "out", report)
    assert json.loads(Path(written["json"]).read_text(encoding="utf-8"))["probability_scoring"]["n_resolved"] == 4
    assert "# Prediction Lab Scorecard" in Path(written["markdown"]).read_text(encoding="utf-8")
    assert score_prediction_lab(score_db, venue="polymarket", n_resamples=50)["counts"]["forecasts"] == 2

    # Backfilled early resolution (between created_at and ref_observed_at) excludes post-resolution CLV from scoring.
    early_db = tmp_path / "early_res.sqlite3"
    es = snapshot_markets(
        early_db,
        [
            _sample_quote(market_id="E1", yes_bid=0.48, yes_ask=0.52, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="E1", yes_bid=0.99, yes_ask=1.00, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    efc = record_forecast(early_db, snapshot_id=es[0], model_id="m", side="yes", p_model=0.60, created_at="2026-05-01T12:00:00Z")
    record_clv(early_db, forecast_id=efc["forecast_id"], ref_snapshot_id=es[1], horizon_hours=1)
    record_resolution(early_db, venue="kalshi", market_id="E1", outcome=1, resolved_at="2026-05-01T12:30:00Z")
    erep = score_prediction_lab(early_db, n_resamples=50)
    assert erep["counts"]["resolved_forecasts"] == 1
    assert erep["counts"]["clv_1h"] == 0 and erep["counts"]["excluded_post_resolution_clv"] == 1


def test_empty_uninitialized_db_zero_baseline_and_live_mock_fetch(tmp_path: Path) -> None:
    # 1. Non-existent DB -> clean status='no_data' without creating file on disk.
    missing = tmp_path / "missing.sqlite3"
    rep_missing = score_prediction_lab(missing)
    assert rep_missing["status"] == "no_data" and not missing.exists()
    assert "uninitialized_lab_db" in rep_missing["limiters"]
    format_prediction_lab_json(rep_missing)
    format_prediction_lab_markdown(rep_missing)

    # 2. 0-byte empty file -> clean status='no_data'.
    zero_byte = tmp_path / "zero.sqlite3"
    zero_byte.touch()
    assert score_prediction_lab(zero_byte)["status"] == "no_data"

    # 3. Blank SQLite file (valid header, 0 tables) -> clean status='no_data' (no OperationalError).
    blank_sql = tmp_path / "blank_sql.sqlite3"
    with closing(sqlite3.connect(str(blank_sql))) as conn:
        conn.execute("CREATE TABLE tmp_t (x INT)")
        conn.execute("DROP TABLE tmp_t")
        conn.commit()
    assert score_prediction_lab(blank_sql)["status"] == "no_data"

    # 4. Initialized empty DB -> status='no_data'.
    empty_db = tmp_path / "empty.sqlite3"
    init_prediction_lab_db(empty_db)
    empty_report = score_prediction_lab(empty_db)
    assert empty_report["status"] == "no_data" and "no_resolved_forecasts" in empty_report["limiters"]

    # Zero-baseline BSS & error paths.
    zero_db = tmp_path / "zero_base.sqlite3"
    sid = snapshot_markets(
        zero_db,
        [_sample_quote(market_id="CERTAIN", yes_bid=1.0, yes_ask=1.0, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-02T12:00:00Z")],
    )["snapshot_ids"][0]
    record_forecast(zero_db, snapshot_id=sid, model_id="m", side="yes", p_model=0.9, created_at="2026-05-01T12:00:00Z")
    record_resolution(zero_db, venue="kalshi", market_id="CERTAIN", outcome=1, resolved_at="2026-05-02T13:00:00Z")
    rep = score_prediction_lab(zero_db, n_resamples=50)
    assert rep["probability_scoring"]["baseline_brier_mid"] == 0.0
    assert rep["probability_scoring"]["bss_vs_mid"] is None and rep["probability_scoring"]["bss_vs_book"] is None
    assert "baseline_brier_mid_zero" in rep["limiters"]
    format_prediction_lab_json(rep)

    with pytest.raises(ValueError, match="already recorded"):
        record_resolution(zero_db, venue="kalshi", market_id="CERTAIN", outcome=0, resolved_at="2026-05-02T14:00:00Z")
    for bad_outcome in (2, -1, 0.5, "1"):
        with pytest.raises(ValueError, match="outcome"):
            record_resolution(zero_db, venue="kalshi", market_id="OTHER", outcome=bad_outcome, resolved_at="2026-05-02T14:00:00Z")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="yes_mid"):
        snapshot_markets(zero_db, [_sample_quote(market_id="BAD-MID", yes_bid=0.40, yes_ask=0.50, yes_mid=0.90)])

    # Live-fetch path via injected httpx.MockTransport.
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "markets": [
                    {"ticker": "KXFED-MOCK", "series_ticker": "KXFED", "title": "Mock Fed", "yes_bid": 48, "yes_ask": 52, "updated_time": "2026-05-01T12:00:00Z", "close_time": "2026-06-01T12:00:00Z"},
                    {"ticker": "BAD", "yes_bid": 80, "yes_ask": 20, "updated_time": "2026-05-01T12:00:00Z"},
                ]
            },
        )
    )
    with httpx.Client(transport=transport) as client:
        snap_res = snapshot_markets(zero_db, venue="kalshi", client=client)
        src_res = PredictionMarketsSource(enabled=True, client=client).fetch({"method": "enrichment", "venues": "kalshi", "tickers": ["SPY"]})
    assert snap_res["inserted_count"] == 1 and snap_res["rejected_count"] == 1
    assert src_res["meta"] == {"rejected_count": 1, "venues": ["kalshi"], "errors": {}}
    assert src_res["by_ticker"]["SPY"][0]["market_id"] == "KXFED-MOCK"


def test_atomic_init_rollback_and_unrelated_db_guard(tmp_path: Path) -> None:
    # Bug #1: failed first snapshot_markets batch must NOT leave schema_version=None.
    fresh_snap = tmp_path / "fresh_snap.sqlite3"
    q1 = _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z")
    q1_conflict = _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T12:00:00Z")
    with pytest.raises(ValueError, match="conflicting duplicate snapshot"):
        snapshot_markets(fresh_snap, [q1, q1_conflict])
    with closing(sqlite3.connect(str(fresh_snap))) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
    rep = score_prediction_lab(fresh_snap)
    assert rep["status"] == "no_data" and "uninitialized_lab_db" in rep["limiters"]
    init_prediction_lab_db(fresh_snap)
    assert snapshot_markets(fresh_snap, [q1])["inserted_count"] == 1

    # Failed first record_forecast / record_clv on fresh DB must also roll back cleanly.
    fresh_fc = tmp_path / "fresh_fc.sqlite3"
    with pytest.raises(ValueError, match="unknown snapshot_id"):
        record_forecast(fresh_fc, snapshot_id=1, model_id="m1", side="yes", p_model=0.6, created_at="2026-05-01T12:00:00Z")
    assert score_prediction_lab(fresh_fc)["status"] == "no_data"
    assert snapshot_markets(fresh_fc, [q1])["inserted_count"] == 1

    fresh_clv = tmp_path / "fresh_clv.sqlite3"
    with pytest.raises(ValueError, match="unknown forecast_id"):
        record_clv(fresh_clv, forecast_id=1, ref_snapshot_id=2, horizon_hours=1)
    assert score_prediction_lab(fresh_clv)["status"] == "no_data"
    init_prediction_lab_db(fresh_clv)

    # Unrelated SQLite DB (e.g. trial_ledger.sqlite3's trials table) rejected without mutation.
    trial_db = tmp_path / "trial_ledger.sqlite3"
    with closing(sqlite3.connect(str(trial_db))) as conn:
        conn.execute("CREATE TABLE trials (trial_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO trials (trial_id) VALUES ('t1')")
        conn.commit()
    for fn in (
        lambda: init_prediction_lab_db(trial_db),
        lambda: snapshot_markets(trial_db, [q1]),
        lambda: score_prediction_lab(trial_db),
    ):
        with pytest.raises(ValueError, match="unexpected.*trials"):
            fn()
    with closing(sqlite3.connect(str(trial_db))) as conn:
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {"trials"}
        assert conn.execute("SELECT trial_id FROM trials").fetchall() == [("t1",)]

    # Valid lab DB with an extra table or view rejected; SQLite internal sqlite_stat1 allowed.
    extra_tbl = tmp_path / "extra_tbl.sqlite3"
    init_prediction_lab_db(extra_tbl)
    with closing(sqlite3.connect(str(extra_tbl))) as conn:
        conn.execute("CREATE TABLE trials (id INTEGER PRIMARY KEY)")
        conn.commit()
    with pytest.raises(ValueError, match="unexpected.*trials"):
        init_prediction_lab_db(extra_tbl)
    with pytest.raises(ValueError, match="unexpected.*trials"):
        score_prediction_lab(extra_tbl)

    extra_view = tmp_path / "extra_view.sqlite3"
    init_prediction_lab_db(extra_view)
    with closing(sqlite3.connect(str(extra_view))) as conn:
        conn.execute("CREATE VIEW rogue_view AS SELECT 1 AS x")
        conn.commit()
    with pytest.raises(ValueError, match="unexpected.*rogue_view"):
        score_prediction_lab(extra_view)

    analyzed = tmp_path / "analyzed.sqlite3"
    snapshot_markets(analyzed, [q1])
    with closing(sqlite3.connect(str(analyzed))) as conn:
        conn.execute("ANALYZE")
        conn.commit()
        assert any(r[0].startswith("sqlite_stat") for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    assert score_prediction_lab(analyzed)["counts"]["snapshots"] == 1


def test_insert_or_replace_blocked_with_pragmas_off_and_finite_checks(tmp_path: Path) -> None:
    db = tmp_path / "immutable.sqlite3"
    sids = snapshot_markets(
        db,
        [
            _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M-UNREF", yes_bid=0.30, yes_ask=0.34, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    s0, s1, s_unref = sids
    fc_ref = record_forecast(db, snapshot_id=s0, model_id="m1", side="yes", p_model=0.80, created_at="2026-05-01T12:00:00Z")
    fc_unref = record_forecast(db, snapshot_id=s0, model_id="m2", side="yes", p_model=0.90, created_at="2026-05-01T12:00:00Z")
    clv = record_clv(db, forecast_id=fc_ref["forecast_id"], ref_snapshot_id=s1, horizon_hours=1)
    res = record_resolution(db, venue="kalshi", market_id="M1", outcome=1, resolved_at="2026-05-05T13:00:00Z")

    # _open_lab_db enables PRAGMA recursive_triggers=ON on opened connections.
    with pl._open_lab_db(db, readonly=False) as lab_conn:
        assert lab_conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 1

    # Duplicate API calls still raise plain ValueError (not ForwardOnlyViolationError).
    with pytest.raises(ValueError, match="duplicate forecast") as fc_dup:
        record_forecast(db, snapshot_id=s0, model_id="m1", side="yes", p_model=0.75, created_at="2026-05-01T12:10:00Z")
    assert type(fc_dup.value) is ValueError
    with pytest.raises(ValueError, match="already recorded") as clv_dup:
        record_clv(db, forecast_id=fc_ref["forecast_id"], ref_snapshot_id=s1, horizon_hours=1)
    assert type(clv_dup.value) is ValueError
    with pytest.raises(ValueError, match="already recorded") as res_dup:
        record_resolution(db, venue="kalshi", market_id="M1", outcome=0, resolved_at="2026-05-05T14:00:00Z")
    assert type(res_dup.value) is ValueError

    t0 = to_epoch_us("2026-05-01T12:00:00Z")
    t1 = to_epoch_us("2026-05-01T13:00:00Z")
    t_close = to_epoch_us("2026-05-05T12:00:00Z")
    t_res = to_epoch_us("2026-05-05T13:00:00Z")

    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        assert conn.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0

        # Bug #2: INSERT OR REPLACE blocked on resolutions, clv_observations, forecasts, market_snapshots.
        replace_attacks = [
            # resolutions by UNIQUE (venue, market_id) and by PK resolution_id
            ("INSERT OR REPLACE INTO resolutions (venue, market_id, outcome, resolved_at_us) VALUES ('kalshi', 'M1', 0, ?)", (t_res,)),
            ("INSERT OR REPLACE INTO resolutions (resolution_id, venue, market_id, outcome, resolved_at_us) VALUES (?, 'kalshi', 'M-NEW', 0, ?)", (res["resolution_id"], t_res)),
            # clv_observations by UNIQUE (forecast_id, horizon_hours) and by PK clv_id
            (
                "INSERT OR REPLACE INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 1, ?, ?, 0.42, 0.52, 0.44, 0.99, 0.99)",
                (fc_ref["forecast_id"], s1, t0, t1),
            ),
            (
                "INSERT OR REPLACE INTO clv_observations (clv_id, forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, ?, 1, ?, ?, 0.42, 0.52, 0.44, 0.99, 0.99)",
                (clv["clv_id"], fc_unref["forecast_id"], s1, t0, t1),
            ),
            # forecasts (unreferenced and referenced) by UNIQUE (snapshot_id, model_id, side) and by PK forecast_id
            (
                "INSERT OR REPLACE INTO forecasts (snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                "VALUES (?, 'kalshi', 'M1', 'm2', 'yes', 0.0, 0.40, 0.44, 0.42, -0.44, -0.42, ?, ?, ?)",
                (s0, t0, t_close, t0),
            ),
            (
                "INSERT OR REPLACE INTO forecasts (forecast_id, snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                "VALUES (?, ?, 'kalshi', 'M1', 'm-hijack', 'yes', 0.0, 0.40, 0.44, 0.42, -0.44, -0.42, ?, ?, ?)",
                (fc_unref["forecast_id"], s0, t0, t_close, t0),
            ),
            # referenced market_snapshots (forecast-ref by PK & UNIQUE with identical values, CLV-ref by UNIQUE)
            (
                "INSERT OR REPLACE INTO market_snapshots (snapshot_id, venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES (?, 'kalshi', 'M1', 'tampered', 'fed_rates', 0.01, 0.02, 0.015, 0.01, ?, ?)",
                (s0, t0, t_close),
            ),
            (
                "INSERT OR REPLACE INTO market_snapshots (venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES ('kalshi', 'M1', 'Market M1', 'fed_rates', 0.40, 0.44, 0.42, 0.04, ?, ?)",
                (t0, t_close),
            ),
            (
                "INSERT OR REPLACE INTO market_snapshots (venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES ('kalshi', 'M1', 'Market M1', 'fed_rates', 0.50, 0.54, 0.52, 0.04, ?, ?)",
                (t1, t_close),
            ),
            # unreferenced market_snapshots with conflicting values (by UNIQUE and by PK)
            (
                "INSERT OR REPLACE INTO market_snapshots (venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES ('kalshi', 'M-UNREF', 'Market M-UNREF', 'fed_rates', 0.30, 0.34, 0.33, 0.04, ?, ?)",
                (t0, t_close),
            ),
            (
                "INSERT OR REPLACE INTO market_snapshots (snapshot_id, venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES (?, 'kalshi', 'M-UNREF', 'changed-title', 'fed_rates', 0.30, 0.34, 0.32, 0.04, ?, ?)",
                (s_unref, t0, t_close),
            ),
        ]
        for sql, params in replace_attacks:
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute(sql, params)

        assert conn.execute("SELECT outcome FROM resolutions WHERE resolution_id = ?", (res["resolution_id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT clv_vs_mid FROM clv_observations WHERE clv_id = ?", (clv["clv_id"],)).fetchone()[0] == pytest.approx(0.10)
        assert conn.execute("SELECT p_model FROM forecasts WHERE forecast_id = ?", (fc_unref["forecast_id"],)).fetchone()[0] == pytest.approx(0.90)

        # Material #2: finite-numeric SQLite CHECK constraints reject TEXT, BLOB, and +/-Inf.
        for bad_col, bad_val in (
            ("volume", "not_a_num"),
            ("volume", float("inf")),
            ("volume", b"123"),
            ("open_interest", "not_a_num"),
            ("open_interest", float("inf")),
            ("yes_bid", "bad"),
            ("yes_bid", float("-inf")),
            ("yes_ask", float("inf")),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    f"INSERT INTO market_snapshots (venue, market_id, title, yes_mid, {bad_col}, observed_at_us) "
                    "VALUES ('kalshi', 'M-CHK', 'Bad Num', 0.5, ?, ?)",
                    (bad_val, t0),
                )
        for bad_mid in ("not_a_num", float("inf"), float("-inf"), b"0.5"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO market_snapshots (venue, market_id, title, yes_mid, observed_at_us) "
                    "VALUES ('kalshi', 'M-CHK-MID', 'Bad Mid', ?, ?)",
                    (bad_mid, t0),
                )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO forecasts (snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                "VALUES (?, 'kalshi', 'M1', 'm-bad', 'yes', 'not_a_num', 0.40, 0.44, 0.42, 0.0, 0.0, ?, ?, ?)",
                (s0, t0, t_close, t0),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO clv_observations (forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, 1, ?, ?, 0.42, 0.52, 0.44, ?, 0.0)",
                (fc_unref["forecast_id"], s1, t0, t1, float("inf")),
            )

        # Dropping a no_replace trigger is automatically healed on next init_prediction_lab_db.
        conn.execute("DROP TRIGGER trg_resolutions_no_replace")
        conn.commit()
    init_prediction_lab_db(db)
    with closing(sqlite3.connect(str(db))) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert "trg_resolutions_no_replace" in names


def test_concurrent_snapshot_markets_default_utc_and_one_sided_mid_validation(tmp_path: Path) -> None:
    # Material #2: concurrent BEGIN IMMEDIATE writers deduplicate without raw IntegrityError.
    conc_db = tmp_path / "concurrent.sqlite3"
    quote = _sample_quote(market_id="KXFED-CONC", observed_at="2026-05-01T12:00:00Z")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: snapshot_markets(conc_db, [quote]), range(6)))
    assert sum(r["inserted_count"] for r in results) == 1
    assert sum(r["duplicate_count"] for r in results) == 5
    assert len({r["snapshot_ids"][0] for r in results}) == 1

    # Bug #11b: snapshot_markets(observed_at=None) defaults to current UTC for timestamp-less Kalshi quotes.
    live_db = tmp_path / "live_default_ts.sqlite3"
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"markets": [{"ticker": "KXFED-NOTS", "yes_bid": 44, "yes_ask": 48}]})
    )
    before_us = to_epoch_us(datetime.now(timezone.utc) - timedelta(seconds=2))
    with httpx.Client(transport=transport) as client:
        snap = snapshot_markets(live_db, venue="kalshi", client=client)
    after_us = to_epoch_us(datetime.now(timezone.utc) + timedelta(seconds=2))
    assert snap["inserted_count"] == 1 and snap["rejected_count"] == 0
    with closing(sqlite3.connect(str(live_db))) as conn:
        obs_us = conn.execute("SELECT observed_at_us FROM market_snapshots WHERE market_id = 'KXFED-NOTS'").fetchone()[0]
    assert before_us <= obs_us <= after_us

    # Explicit quotes missing observed_at remain rejected fail-closed.
    no_obs = _sample_quote(market_id="NO-OBS")
    no_obs.pop("observed_at")
    with pytest.raises(ValueError, match="observed_at"):
        snapshot_markets(live_db, [no_obs])

    # One-sided snapshots reject inconsistent yes_mid.
    with pytest.raises(ValueError, match="yes_mid"):
        snapshot_markets(live_db, [_sample_quote(market_id="BAD-BID-MID", yes_bid=0.70, yes_ask=None, yes_mid=0.20)])
    with pytest.raises(ValueError, match="yes_mid"):
        snapshot_markets(live_db, [_sample_quote(market_id="BAD-ASK-MID", yes_bid=None, yes_ask=0.30, yes_mid=0.80)])


def test_r3_foreign_db_byte_identical_and_wal_immutable_0555(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bug #12: DELETE-mode foreign DB stays byte-for-byte identical (no delete -> wal mutation, no sidecars).
    del_dir = tmp_path / "del_case"
    del_dir.mkdir()
    foreign_del = del_dir / "foreign.sqlite3"
    with closing(sqlite3.connect(str(foreign_del))) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("CREATE TABLE other_app (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO other_app VALUES (1, 'keep')")
        conn.commit()
    before_bytes = foreign_del.read_bytes()
    assert sorted(p.name for p in del_dir.iterdir()) == ["foreign.sqlite3"]

    for fn in (
        lambda: init_prediction_lab_db(foreign_del),
        lambda: snapshot_markets(foreign_del, [_sample_quote()]),
        lambda: record_forecast(foreign_del, snapshot_id=1, model_id="m", side="yes", p_model=0.6, created_at="2026-05-01T12:00:00Z"),
        lambda: record_resolution(foreign_del, venue="kalshi", market_id="M1", outcome=1, resolved_at="2026-05-02T12:00:00Z"),
        lambda: score_prediction_lab(foreign_del),
    ):
        with pytest.raises(ValueError, match="incompatible prediction_lab schema"):
            fn()
    assert foreign_del.read_bytes() == before_bytes
    assert sorted(p.name for p in del_dir.iterdir()) == ["foreign.sqlite3"]
    with closing(sqlite3.connect(str(foreign_del))) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"

    # Legacy v1 DELETE-mode DB also stays byte-for-byte untouched on init_prediction_lab_db.
    v1_del = tmp_path / "v1_del.sqlite3"
    init_prediction_lab_db(v1_del)
    with closing(sqlite3.connect(str(v1_del))) as conn:
        conn.execute("UPDATE schema_metadata SET value = '1' WHERE key = 'schema_version'")
        conn.commit()
        conn.execute("PRAGMA journal_mode = DELETE")
    v1_before = v1_del.read_bytes()
    with pytest.raises(ValueError, match="schema_version"):
        init_prediction_lab_db(v1_del)
    assert v1_del.read_bytes() == v1_before

    # Active uncheckpointed WAL DB (direct path and symlink): effective_immutable is False, reads live WAL rows.
    live_db = tmp_path / "live_wal.sqlite3"
    snapshot_markets(live_db, [_sample_quote(market_id="M-BASE", observed_at="2026-05-01T12:00:00Z")])
    live_link = tmp_path / "live_link.sqlite3"
    live_link.symlink_to(live_db)
    with closing(sqlite3.connect(str(live_db))) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO market_snapshots (venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us) "
            "VALUES ('kalshi', 'M-WAL', 'In WAL', 'fed_rates', 0.4, 0.5, 0.45, 0.1, ?)",
            (to_epoch_us("2026-05-01T13:00:00Z"),),
        )
        writer.commit()
        assert Path(f"{live_db}-wal").stat().st_size > 0
        assert score_prediction_lab(live_db)["counts"]["snapshots"] == 2
        assert score_prediction_lab(live_link)["counts"]["snapshots"] == 2

    # Cleanly-closed WAL DBs: prediction_lab and _common.assert_not_tier1_db pass immutable=True, work in 0555 dir, and create 0 sidecars.
    wal_dir = tmp_path / "wal_ro"
    wal_dir.mkdir()
    lab_wal = wal_dir / "lab.sqlite3"
    snapshot_markets(lab_wal, [_sample_quote(market_id="M-RO")])
    foreign_wal = wal_dir / "foreign_wal.sqlite3"
    with closing(sqlite3.connect(str(foreign_wal))) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        conn.commit()
    foreign_wal_bytes = foreign_wal.read_bytes()
    assert sorted(p.name for p in wal_dir.iterdir()) == ["foreign_wal.sqlite3", "lab.sqlite3"]

    seen_immutable: list[bool] = []
    real_open_sqlite = pl.open_sqlite

    def _spy_open_sqlite(path: Any, **kwargs: Any) -> Any:
        if kwargs.get("readonly"):
            seen_immutable.append(bool(kwargs.get("immutable", False)))
        return real_open_sqlite(path, **kwargs)

    monkeypatch.setattr(pl, "open_sqlite", _spy_open_sqlite)
    os.chmod(wal_dir, 0o555)
    try:
        assert score_prediction_lab(lab_wal)["counts"]["snapshots"] == 1
        with pl._open_lab_db(lab_wal, readonly=True) as ro_conn:
            assert ro_conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0] == 1
        with pytest.raises(ValueError, match="incompatible prediction_lab schema"):
            init_prediction_lab_db(foreign_wal)
    finally:
        os.chmod(wal_dir, 0o755)
    assert seen_immutable == [True, True, True]
    assert foreign_wal.read_bytes() == foreign_wal_bytes
    assert sorted(p.name for p in wal_dir.iterdir()) == ["foreign_wal.sqlite3", "lab.sqlite3"]


def test_r3_shadow_view_rejection_and_page2_corruption_error(tmp_path: Path) -> None:
    # Bug #13: a VIEW must never shadow a required lab TABLE.
    shadow = tmp_path / "shadow_res.sqlite3"
    init_prediction_lab_db(shadow)
    with closing(sqlite3.connect(str(shadow))) as conn:
        conn.execute("DROP TABLE resolutions")
        conn.execute(
            "CREATE VIEW resolutions AS SELECT 1 AS resolution_id, 'kalshi' AS venue, "
            "'M1' AS market_id, 1 AS outcome, 0 AS resolved_at_us, NULL AS source"
        )
        conn.commit()
        conn.execute("PRAGMA journal_mode = DELETE")
    shadow_before = shadow.read_bytes()
    with pytest.raises(ValueError, match="missing.*resolutions.*views.*resolutions"):
        score_prediction_lab(shadow)
    with pytest.raises(ValueError, match="missing.*resolutions.*views.*resolutions"):
        init_prediction_lab_db(shadow)
    assert shadow.read_bytes() == shadow_before

    view_only = tmp_path / "view_only.sqlite3"
    with closing(sqlite3.connect(str(view_only))) as conn:
        conn.execute("CREATE VIEW only_v AS SELECT 1 AS x")
        conn.commit()
    with pytest.raises(ValueError, match="views.*only_v"):
        score_prediction_lab(view_only)
    with pytest.raises(ValueError, match="views.*only_v"):
        init_prediction_lab_db(view_only)

    # Bug #14: page-2+ corruption raises ValueError("corrupt SQLite database ...") instead of raw DatabaseError.
    corrupt = tmp_path / "corrupt_p2.sqlite3"
    sids = snapshot_markets(
        corrupt,
        [
            _sample_quote(
                market_id=f"M-{i}",
                observed_at=f"2026-05-01T12:{i:02d}:00Z",
                close_time="2026-05-05T12:00:00Z",
            )
            for i in range(40)
        ],
    )["snapshot_ids"]
    record_forecast(corrupt, snapshot_id=sids[0], model_id="m1", side="yes", p_model=0.7, created_at="2026-05-01T12:00:00Z")
    record_resolution(corrupt, venue="kalshi", market_id="M-0", outcome=1, resolved_at="2026-05-05T13:00:00Z")
    with closing(sqlite3.connect(str(corrupt))) as conn:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
        fc_root = int(conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'forecasts'").fetchone()[0])
        meta_root = int(conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'schema_metadata'").fetchone()[0])
    assert fc_root >= 2 and meta_root >= 2

    # Corrupt forecasts table root page (page 1 sqlite_master & schema_metadata stay intact -> fails inside score_prediction_lab reads).
    raw_data = bytearray(corrupt.read_bytes())
    off = (fc_root - 1) * page_size
    raw_data[off : off + page_size] = b"\xff" * page_size
    corrupt_data = tmp_path / "corrupt_data_page.sqlite3"
    corrupt_data.write_bytes(bytes(raw_data))
    validate_lab_db_path(corrupt_data, readonly=True)  # confirm page-1 Tier-1 inspection succeeds
    with pytest.raises(ValueError, match="corrupt SQLite database"):
        score_prediction_lab(corrupt_data)

    # Corrupt schema_metadata root page -> fails cleanly inside _inspect_lab_schema.
    raw_meta = bytearray(corrupt.read_bytes())
    moff = (meta_root - 1) * page_size
    raw_meta[moff : moff + page_size] = b"\xff" * page_size
    corrupt_meta = tmp_path / "corrupt_meta_page.sqlite3"
    corrupt_meta.write_bytes(bytes(raw_meta))
    validate_lab_db_path(corrupt_meta, readonly=True)  # confirm page-1 Tier-1 inspection succeeds
    with pytest.raises(ValueError, match="corrupt SQLite database"):
        score_prediction_lab(corrupt_meta)
    with pytest.raises(ValueError, match="corrupt SQLite database"):
        init_prediction_lab_db(corrupt_meta)


def test_r3_rowid_insert_or_replace_and_nonpositive_rowid_blocked_all_tables(tmp_path: Path) -> None:
    db = tmp_path / "rowid_guard.sqlite3"
    sids = snapshot_markets(
        db,
        [
            _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    fc = record_forecast(db, snapshot_id=sids[0], model_id="m1", side="yes", p_model=0.80, created_at="2026-05-01T12:00:00Z")
    clv = record_clv(db, forecast_id=fc["forecast_id"], ref_snapshot_id=sids[1], horizon_hours=1)
    res = record_resolution(db, venue="kalshi", market_id="M1", outcome=1, resolved_at="2026-05-05T13:00:00Z")

    t0 = to_epoch_us("2026-05-01T12:00:00Z")
    t1 = to_epoch_us("2026-05-01T13:00:00Z")
    t_close = to_epoch_us("2026-05-05T12:00:00Z")
    t_res = to_epoch_us("2026-05-05T13:00:00Z")

    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        expected_rowid_trgs = {
            f"trg_{t}_{s}"
            for t in ("market_snapshots", "forecasts", "clv_observations", "resolutions")
            for s in ("no_rowid_replace", "positive_rowid")
        }
        assert expected_rowid_trgs <= triggers

        # INSERT OR REPLACE via rowid / _rowid_ / oid blocked on all 4 lab tables.
        for alias in ("rowid", "_rowid_", "oid"):
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute(
                    f"INSERT OR REPLACE INTO resolutions ({alias}, venue, market_id, outcome, resolved_at_us) "
                    "VALUES (?, 'kalshi', 'M-FORGED', 0, ?)",
                    (res["resolution_id"], t_res),
                )
        for sql, params in (
            (
                "INSERT OR REPLACE INTO market_snapshots (rowid, venue, market_id, title, topic, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                "VALUES (?, 'kalshi', 'M-FORGED', 'tampered', 'fed_rates', 0.1, 0.2, 0.15, 0.1, ?, ?)",
                (sids[0], t0, t_close),
            ),
            (
                "INSERT OR REPLACE INTO forecasts (rowid, snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                "VALUES (?, ?, 'kalshi', 'M1', 'm-forged', 'yes', 0.1, 0.40, 0.44, 0.42, -0.34, -0.32, ?, ?, ?)",
                (fc["forecast_id"], sids[0], t0, t_close, t0),
            ),
            (
                "INSERT OR REPLACE INTO clv_observations (rowid, forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                "VALUES (?, ?, ?, 1, ?, ?, 0.42, 0.52, 0.44, 0.99, 0.99)",
                (clv["clv_id"], fc["forecast_id"], sids[1], t0, t1),
            ),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute(sql, params)

        # Non-positive rowid / resolution_id (-2, -1, 0) blocked by BEFORE/AFTER INSERT rowid guards & CHECK.
        for bad_rid in (-2, -1, 0):
            for col in ("rowid", "resolution_id"):
                with pytest.raises(sqlite3.IntegrityError, match="forward_only|CHECK constraint failed"):
                    conn.execute(
                        f"INSERT INTO resolutions ({col}, venue, market_id, outcome, resolved_at_us) "
                        "VALUES (?, 'kalshi', ?, 0, ?)",
                        (bad_rid, f"M-BAD-{col}-{bad_rid}", t_res),
                    )

        # Dropping the new triggers simulates an older v2 DB and auto-heals on init_prediction_lab_db.
        conn.execute("DROP TRIGGER trg_resolutions_no_rowid_replace")
        conn.execute("DROP TRIGGER trg_resolutions_positive_rowid")
        conn.commit()

    init_prediction_lab_db(db)
    with closing(sqlite3.connect(str(db))) as conn:
        healed = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert {"trg_resolutions_no_rowid_replace", "trg_resolutions_positive_rowid"} <= healed
        # Normal auto-assigned and explicit positive rowid inserts still succeed.
        conn.execute(
            "INSERT INTO resolutions (rowid, venue, market_id, outcome, resolved_at_us) "
            "VALUES (99, 'kalshi', 'M-POS', 0, ?)",
            (t_res,),
        )
        conn.commit()
    res2 = record_resolution(db, venue="polymarket", market_id="M2", outcome=0, resolved_at="2026-05-05T14:00:00Z")
    assert res2["resolution_id"] >= 100
    assert score_prediction_lab(db)["counts"]["resolutions"] == 3


def test_r4_nonpositive_pk_all_tables_and_legacy_v2_trigger_heal(tmp_path: Path) -> None:
    # P1 #2 + Material #2: CHECK (<pk> >= 1) + uniform BEFORE/AFTER INSERT rowid guards on all 4 tables.
    db = tmp_path / "pk_guard.sqlite3"
    sids = snapshot_markets(
        db,
        [
            _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    fc = record_forecast(db, snapshot_id=sids[0], model_id="m1", side="yes", p_model=0.80, created_at="2026-05-01T12:00:00Z")

    t0 = to_epoch_us("2026-05-01T12:00:00Z")
    t1 = to_epoch_us("2026-05-01T13:00:00Z")
    t_close = to_epoch_us("2026-05-05T12:00:00Z")
    t_res = to_epoch_us("2026-05-05T13:00:00Z")

    def _assert_nonpositive_blocked(conn: sqlite3.Connection, *, match: str) -> None:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        for bad_id in (-2, -1, 0):
            for col in ("snapshot_id", "rowid"):
                with pytest.raises(sqlite3.IntegrityError, match=match):
                    conn.execute(
                        f"INSERT INTO market_snapshots ({col}, venue, market_id, title, yes_bid, yes_ask, yes_mid, spread, observed_at_us, close_time_us) "
                        "VALUES (?, 'kalshi', ?, 'bad', 0.4, 0.5, 0.45, 0.1, ?, ?)",
                        (bad_id, f"MS-{col}-{bad_id}", t0, t_close),
                    )
            for col in ("forecast_id", "rowid"):
                with pytest.raises(sqlite3.IntegrityError, match=match):
                    conn.execute(
                        f"INSERT INTO forecasts ({col}, snapshot_id, venue, market_id, model_id, side, p_model, yes_bid, yes_ask, yes_mid, "
                        "edge_vs_book, edge_vs_mid, snapshot_observed_at_us, close_time_us, created_at_us) "
                        "VALUES (?, ?, 'kalshi', 'M1', ?, 'yes', 0.7, 0.40, 0.44, 0.42, 0.26, 0.28, ?, ?, ?)",
                        (bad_id, sids[0], f"mbad-{col}-{bad_id}", t0, t_close, t0),
                    )
            for col in ("clv_id", "rowid"):
                with pytest.raises(sqlite3.IntegrityError, match=match):
                    conn.execute(
                        f"INSERT INTO clv_observations ({col}, forecast_id, ref_snapshot_id, horizon_hours, forecast_created_at_us, "
                        "ref_observed_at_us, entry_yes_mid, ref_yes_mid, entry_book_price, clv_vs_mid, clv_vs_book) "
                        "VALUES (?, ?, ?, 1, ?, ?, 0.42, 0.52, 0.44, 0.10, 0.08)",
                        (bad_id, fc["forecast_id"], sids[1], t0, t1),
                    )
            for col in ("resolution_id", "rowid"):
                with pytest.raises(sqlite3.IntegrityError, match=match):
                    conn.execute(
                        f"INSERT INTO resolutions ({col}, venue, market_id, outcome, resolved_at_us) "
                        "VALUES (?, 'kalshi', ?, 1, ?)",
                        (bad_id, f"MR-{col}-{bad_id}", t_res),
                    )

    with closing(sqlite3.connect(str(db))) as conn:
        ddl_by_tbl = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall())
        for tbl, pk in (
            ("market_snapshots", "snapshot_id"),
            ("forecasts", "forecast_id"),
            ("clv_observations", "clv_id"),
            ("resolutions", "resolution_id"),
        ):
            assert f"CHECK ({pk} >= 1)" in ddl_by_tbl[tbl]
        _assert_nonpositive_blocked(conn, match="forward_only|CHECK constraint failed")
        # Even with CHECK constraints disabled, BEFORE/AFTER INSERT rowid triggers still reject -2, -1, 0.
        conn.execute("PRAGMA ignore_check_constraints = ON")
        _assert_nonpositive_blocked(conn, match="forward_only")

    # Subsequent auto-ID API inserts must NOT be bricked.
    s_new = snapshot_markets(
        db, [_sample_quote(market_id="M-AFTER", observed_at="2026-05-01T14:00:00Z", close_time="2026-05-05T12:00:00Z")]
    )["snapshot_ids"][0]
    assert s_new >= 1
    fc_new = record_forecast(db, snapshot_id=sids[0], model_id="m2", side="no", p_model=0.35, created_at="2026-05-01T12:05:00Z")
    assert fc_new["forecast_id"] >= 1
    clv_new = record_clv(db, forecast_id=fc["forecast_id"], ref_snapshot_id=sids[1], horizon_hours=1)
    assert clv_new["clv_id"] >= 1
    res_new = record_resolution(db, venue="kalshi", market_id="M1", outcome=1, resolved_at="2026-05-05T13:00:00Z")
    assert res_new["resolution_id"] >= 1

    # Simulated legacy v2 DB (tables created WITHOUT CHECK (<pk> >= 1) and WITHOUT rowid triggers) auto-heals cleanly.
    legacy = tmp_path / "legacy_v2.sqlite3"
    with closing(sqlite3.connect(str(legacy))) as conn:
        conn.execute("CREATE TABLE schema_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_metadata VALUES ('schema_version', '2')")
        conn.execute(
            "CREATE TABLE market_snapshots (snapshot_id INTEGER PRIMARY KEY, venue TEXT NOT NULL, market_id TEXT NOT NULL, "
            "title TEXT NOT NULL, topic TEXT, yes_bid REAL, yes_ask REAL, yes_mid REAL NOT NULL, spread REAL, "
            "last_price REAL, volume REAL, open_interest REAL, status TEXT NOT NULL DEFAULT 'open', "
            "observed_at_us INTEGER NOT NULL, close_time_us INTEGER, UNIQUE (venue, market_id, observed_at_us))"
        )
        conn.execute(
            "CREATE TABLE forecasts (forecast_id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL, venue TEXT NOT NULL, "
            "market_id TEXT NOT NULL, model_id TEXT NOT NULL, side TEXT NOT NULL, p_model REAL NOT NULL, "
            "yes_bid REAL, yes_ask REAL, yes_mid REAL NOT NULL, edge_vs_book REAL NOT NULL, edge_vs_mid REAL NOT NULL, "
            "snapshot_observed_at_us INTEGER NOT NULL, close_time_us INTEGER NOT NULL, created_at_us INTEGER NOT NULL, "
            "rationale TEXT, UNIQUE (snapshot_id, model_id, side))"
        )
        conn.execute(
            "CREATE TABLE clv_observations (clv_id INTEGER PRIMARY KEY, forecast_id INTEGER NOT NULL, ref_snapshot_id INTEGER NOT NULL, "
            "horizon_hours INTEGER NOT NULL, forecast_created_at_us INTEGER NOT NULL, ref_observed_at_us INTEGER NOT NULL, "
            "entry_yes_mid REAL NOT NULL, ref_yes_mid REAL NOT NULL, entry_book_price REAL NOT NULL, "
            "clv_vs_mid REAL NOT NULL, clv_vs_book REAL NOT NULL, UNIQUE (forecast_id, horizon_hours))"
        )
        conn.execute(
            "CREATE TABLE resolutions (resolution_id INTEGER PRIMARY KEY, venue TEXT NOT NULL, market_id TEXT NOT NULL, "
            "outcome INTEGER NOT NULL, resolved_at_us INTEGER NOT NULL, source TEXT, UNIQUE (venue, market_id))"
        )
        conn.commit()

    init_prediction_lab_db(legacy)
    lsids = snapshot_markets(
        legacy,
        [
            _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    lfc = record_forecast(legacy, snapshot_id=lsids[0], model_id="m1", side="yes", p_model=0.80, created_at="2026-05-01T12:00:00Z")
    with closing(sqlite3.connect(str(legacy))) as conn:
        healed = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert pl._EXPECTED_TRIGGERS <= healed
        sids, fc = lsids, lfc
        _assert_nonpositive_blocked(conn, match="forward_only")
    assert snapshot_markets(
        legacy, [_sample_quote(market_id="M-OK", observed_at="2026-05-01T14:00:00Z", close_time="2026-05-05T12:00:00Z")]
    )["inserted_count"] == 1
    assert record_forecast(legacy, snapshot_id=lsids[0], model_id="m2", side="no", p_model=0.30, created_at="2026-05-01T12:10:00Z")["forecast_id"] >= 1
    assert record_clv(legacy, forecast_id=lfc["forecast_id"], ref_snapshot_id=lsids[1], horizon_hours=1)["clv_id"] >= 1


def test_r4_quick_check_all_nonheader_pages_and_operational_error_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P2 #3 + Material #1: PRAGMA quick_check(1) catches corruption on EVERY non-header page (including rootpages 4..19).
    pop = tmp_path / "populated.sqlite3"
    quotes = [
        _sample_quote(
            market_id=f"M-{i:03d}",
            yes_bid=0.40,
            yes_ask=0.44,
            observed_at=f"2026-05-01T{i // 60:02d}:{i % 60:02d}:00Z",
            close_time="2026-05-10T12:00:00Z",
        )
        for i in range(60)
    ]
    ref_quotes = [
        _sample_quote(
            market_id=f"M-{i:03d}",
            yes_bid=0.50,
            yes_ask=0.54,
            observed_at=f"2026-05-02T{i // 60:02d}:{i % 60:02d}:00Z",
            close_time="2026-05-10T12:00:00Z",
        )
        for i in range(60)
    ]
    sids = snapshot_markets(pop, quotes)["snapshot_ids"]
    rsids = snapshot_markets(pop, ref_quotes)["snapshot_ids"]
    for i in range(30):
        fci = record_forecast(
            pop,
            snapshot_id=sids[i],
            model_id="m1",
            side="yes",
            p_model=0.65,
            created_at=f"2026-05-01T{i // 60:02d}:{i % 60:02d}:00Z",
            rationale="r" * 120,
        )
        record_clv(pop, forecast_id=fci["forecast_id"], ref_snapshot_id=rsids[i], horizon_hours=1)
        record_resolution(pop, venue="kalshi", market_id=f"M-{i:03d}", outcome=i % 2, resolved_at="2026-05-10T13:00:00Z")

    with closing(sqlite3.connect(str(pop))) as conn:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
    base_bytes = pop.read_bytes()
    n_pages = len(base_bytes) // page_size
    assert n_pages >= 15

    probe = tmp_path / "probe.sqlite3"
    for page_no in range(2, n_pages + 1):
        buf = bytearray(base_bytes)
        off = (page_no - 1) * page_size
        buf[off : off + page_size] = b"\xff" * page_size
        corrupted = bytes(buf)
        probe.write_bytes(corrupted)
        with pytest.raises(ValueError, match="corrupt SQLite database"):
            init_prediction_lab_db(probe)
        assert probe.read_bytes() == corrupted, f"init mutated corrupt page {page_no}"
        with pytest.raises(ValueError, match="corrupt SQLite database"):
            score_prediction_lab(probe)

    # classify_sqlite_error: real 0555 dir RW open raises OperationalError (not ValueError("corrupt ...")).
    ro_dir = tmp_path / "corrupt_named_ro_dir"
    ro_dir.mkdir()
    ro_db = ro_dir / "lab.sqlite3"
    snapshot_markets(ro_db, [_sample_quote(market_id="M-RO")])
    os.chmod(ro_dir, 0o555)
    try:
        assert score_prediction_lab(ro_db)["counts"]["snapshots"] == 1
        with pytest.raises(sqlite3.OperationalError, match="cannot access SQLite database") as rw_err:
            init_prediction_lab_db(ro_db)
        assert "corrupt SQLite database" not in str(rw_err.value)
    finally:
        os.chmod(ro_dir, 0o755)
    assert sorted(p.name for p in ro_dir.iterdir()) == ["lab.sqlite3"]

    # Transient lock/busy/readonly/permission OperationalErrors are never mislabeled corrupt or double-prefixed.
    for msg, expected in (
        ("database is locked", "SQLite database busy/locked"),
        ("database table is locked", "SQLite database busy/locked"),
        ("attempt to write a readonly database", "cannot access SQLite database"),
        ("unable to open database file", "cannot access SQLite database"),
    ):
        def _raise_op(*_args: Any, _msg: str = msg, **_kwargs: Any) -> Any:
            raise sqlite3.OperationalError(_msg)

        monkeypatch.setattr(pl, "open_sqlite", _raise_op)
        for fn in (lambda: score_prediction_lab(ro_db), lambda: init_prediction_lab_db(ro_db)):
            with pytest.raises(sqlite3.OperationalError, match=expected) as op_err:
                fn()
            assert str(op_err.value).count(expected) == 1
            assert "corrupt SQLite database" not in str(op_err.value)


def test_r5_snapshot_update_or_replace_and_legacy_nonpositive_pk_update_blocked(tmp_path: Path) -> None:
    """R5 P1 #1 + P2 #2: trg_snapshots_no_replace_update blocks UPDATE OR REPLACE and non-positive PK updates."""
    assert_worktree_import(pl)
    db = tmp_path / "update_replace_guard.sqlite3"
    s_fc, s_clv, s_u1, s_u2 = snapshot_markets(
        db,
        [
            {**_sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"), "title": "Orig M1"},
            {**_sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"), "title": "Orig CLV"},
            {**_sample_quote(market_id="M2", yes_bid=0.80, yes_ask=0.90, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"), "title": "Trojan"},
            {**_sample_quote(market_id="M3", yes_bid=0.20, yes_ask=0.24, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"), "title": "Unref M3"},
        ],
    )["snapshot_ids"]
    fc = record_forecast(db, snapshot_id=s_fc, model_id="m1", side="yes", p_model=0.80, created_at="2026-05-01T12:00:00Z")
    record_clv(db, forecast_id=fc["forecast_id"], ref_snapshot_id=s_clv, horizon_hours=1)
    t0 = to_epoch_us("2026-05-01T12:00:00Z")
    t1 = to_epoch_us("2026-05-01T13:00:00Z")

    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        assert "trg_snapshots_no_replace_update" in pl._EXPECTED_TRIGGERS
        attacks = [
            # PK and rowid collision onto forecast-referenced snapshot (differing and identical values)
            ("UPDATE OR REPLACE market_snapshots SET snapshot_id = ? WHERE snapshot_id = ?", (s_fc, s_u1)),
            ("UPDATE OR REPLACE market_snapshots SET rowid = ? WHERE snapshot_id = ?", (s_fc, s_u1)),
            (
                "UPDATE OR REPLACE market_snapshots SET snapshot_id = ?, market_id = 'M1', title = 'Orig M1', "
                "yes_bid = 0.40, yes_ask = 0.44, yes_mid = 0.42, spread = 0.04 WHERE snapshot_id = ?",
                (s_fc, s_u1),
            ),
            # UNIQUE collision onto forecast-referenced snapshot (differing and identical values)
            ("UPDATE OR REPLACE market_snapshots SET market_id = 'M1', observed_at_us = ? WHERE snapshot_id = ?", (t0, s_u1)),
            (
                "UPDATE OR REPLACE market_snapshots SET market_id = 'M1', title = 'Orig M1', "
                "yes_bid = 0.40, yes_ask = 0.44, yes_mid = 0.42, spread = 0.04, observed_at_us = ? WHERE snapshot_id = ?",
                (t0, s_u1),
            ),
            # PK and UNIQUE collision onto CLV-referenced snapshot
            ("UPDATE OR REPLACE market_snapshots SET snapshot_id = ? WHERE snapshot_id = ?", (s_clv, s_u1)),
            ("UPDATE OR REPLACE market_snapshots SET market_id = 'M1', observed_at_us = ? WHERE snapshot_id = ?", (t1, s_u1)),
            # PK and UNIQUE collision onto unreferenced conflicting snapshot
            ("UPDATE OR REPLACE market_snapshots SET snapshot_id = ? WHERE snapshot_id = ?", (s_u2, s_u1)),
            ("UPDATE OR REPLACE market_snapshots SET market_id = 'M3', observed_at_us = ? WHERE snapshot_id = ?", (t0, s_u1)),
        ]
        for sql, params in attacks:
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute(sql, params)

        # Non-positive PK/rowid updates blocked even with CHECK constraints disabled.
        conn.execute("PRAGMA ignore_check_constraints = ON")
        for bad_id in (-2, -1, 0):
            for col in ("snapshot_id", "rowid"):
                with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                    conn.execute(f"UPDATE market_snapshots SET {col} = ? WHERE snapshot_id = ?", (bad_id, s_u1))
        with pytest.raises(sqlite3.IntegrityError, match="forward_only|datatype mismatch"):
            conn.execute("UPDATE market_snapshots SET snapshot_id = NULL WHERE snapshot_id = ?", (s_u1,))
        conn.execute("PRAGMA ignore_check_constraints = OFF")

        # Referenced and conflicting rows remain intact; unreferenced non-conflicting update still succeeds.
        assert conn.execute(
            "SELECT market_id, title, yes_mid FROM market_snapshots WHERE snapshot_id = ?", (s_fc,)
        ).fetchone() == ("M1", "Orig M1", pytest.approx(0.42))
        assert conn.execute(
            "SELECT market_id, title, yes_mid FROM market_snapshots WHERE snapshot_id = ?", (s_clv,)
        ).fetchone() == ("M1", "Orig CLV", pytest.approx(0.52))
        conn.execute("UPDATE market_snapshots SET title = 'Updated Unref' WHERE snapshot_id = ?", (s_u1,))
        conn.execute("UPDATE market_snapshots SET snapshot_id = 99 WHERE snapshot_id = ?", (s_u1,))
        assert conn.execute("SELECT title FROM market_snapshots WHERE snapshot_id = 99").fetchone() == ("Updated Unref",)

        # Auto-heal restores trigger if dropped.
        conn.execute("DROP TRIGGER trg_snapshots_no_replace_update")
        conn.commit()

    init_prediction_lab_db(db)
    with closing(sqlite3.connect(str(db))) as conn:
        trgs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert "trg_snapshots_no_replace_update" in trgs

    # Legacy v2 DB (no CHECK (snapshot_id >= 1)) auto-heals and blocks UPDATE snapshot_id = -1 even with rec=ON, fk=ON.
    legacy = tmp_path / "legacy_v2_update.sqlite3"
    with closing(sqlite3.connect(str(legacy))) as conn:
        conn.execute("CREATE TABLE schema_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_metadata VALUES ('schema_version', '2')")
        conn.execute(
            "CREATE TABLE market_snapshots (snapshot_id INTEGER PRIMARY KEY, venue TEXT NOT NULL, market_id TEXT NOT NULL, "
            "title TEXT NOT NULL, topic TEXT, yes_bid REAL, yes_ask REAL, yes_mid REAL NOT NULL, spread REAL, "
            "last_price REAL, volume REAL, open_interest REAL, status TEXT NOT NULL DEFAULT 'open', "
            "observed_at_us INTEGER NOT NULL, close_time_us INTEGER, UNIQUE (venue, market_id, observed_at_us))"
        )
        conn.execute(
            "CREATE TABLE forecasts (forecast_id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL, venue TEXT NOT NULL, "
            "market_id TEXT NOT NULL, model_id TEXT NOT NULL, side TEXT NOT NULL, p_model REAL NOT NULL, "
            "yes_bid REAL, yes_ask REAL, yes_mid REAL NOT NULL, edge_vs_book REAL NOT NULL, edge_vs_mid REAL NOT NULL, "
            "snapshot_observed_at_us INTEGER NOT NULL, close_time_us INTEGER NOT NULL, created_at_us INTEGER NOT NULL, "
            "rationale TEXT, UNIQUE (snapshot_id, model_id, side))"
        )
        conn.execute(
            "CREATE TABLE clv_observations (clv_id INTEGER PRIMARY KEY, forecast_id INTEGER NOT NULL, ref_snapshot_id INTEGER NOT NULL, "
            "horizon_hours INTEGER NOT NULL, forecast_created_at_us INTEGER NOT NULL, ref_observed_at_us INTEGER NOT NULL, "
            "entry_yes_mid REAL NOT NULL, ref_yes_mid REAL NOT NULL, entry_book_price REAL NOT NULL, "
            "clv_vs_mid REAL NOT NULL, clv_vs_book REAL NOT NULL, UNIQUE (forecast_id, horizon_hours))"
        )
        conn.execute(
            "CREATE TABLE resolutions (resolution_id INTEGER PRIMARY KEY, venue TEXT NOT NULL, market_id TEXT NOT NULL, "
            "outcome INTEGER NOT NULL, resolved_at_us INTEGER NOT NULL, source TEXT, UNIQUE (venue, market_id))"
        )
        conn.commit()
    init_prediction_lab_db(legacy)
    ls1, ls2 = snapshot_markets(
        legacy,
        [
            _sample_quote(market_id="M1", observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M2", observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    record_forecast(legacy, snapshot_id=ls1, model_id="m1", side="yes", p_model=0.70, created_at="2026-05-01T12:00:00Z")
    with closing(sqlite3.connect(str(legacy))) as conn:
        conn.execute("PRAGMA recursive_triggers = ON")
        conn.execute("PRAGMA foreign_keys = ON")
        for bad_id in (-2, -1, 0):
            with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
                conn.execute("UPDATE market_snapshots SET snapshot_id = ? WHERE snapshot_id = ?", (bad_id, ls2))
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute("UPDATE market_snapshots SET rowid = -1 WHERE snapshot_id = ?", (ls2,))
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute("UPDATE OR REPLACE market_snapshots SET snapshot_id = ? WHERE snapshot_id = ?", (ls1, ls2))
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute("UPDATE OR REPLACE market_snapshots SET market_id = 'M1', observed_at_us = ? WHERE snapshot_id = ?", (t0, ls2))


def test_r5_warm_write_runs_quick_check_once_and_catches_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5 Material #1: warm write runs PRAGMA quick_check(1) once (not twice) while preserving schema re-inspection."""
    assert_worktree_import(pl)
    calls = 0
    orig_qc = pl.assert_sqlite_quick_check

    def _spy_qc(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return orig_qc(*args, **kwargs)

    monkeypatch.setattr(pl, "assert_sqlite_quick_check", _spy_qc)
    db = tmp_path / "warm_qc.sqlite3"

    # Cold init (nonexistent file): runs quick_check once inside BEGIN IMMEDIATE.
    init_prediction_lab_db(db)
    assert calls == 1

    # Every warm write and read runs quick_check exactly once (RO preflight only, not duplicated inside BEGIN IMMEDIATE).
    calls = 0
    s0, s1 = snapshot_markets(
        db,
        [
            _sample_quote(market_id="M1", yes_bid=0.40, yes_ask=0.44, observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(market_id="M1", yes_bid=0.50, yes_ask=0.54, observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    assert calls == 1

    calls = 0
    fc = record_forecast(db, snapshot_id=s0, model_id="m1", side="yes", p_model=0.75, created_at="2026-05-01T12:00:00Z")
    assert calls == 1

    calls = 0
    record_clv(db, forecast_id=fc["forecast_id"], ref_snapshot_id=s1, horizon_hours=1)
    assert calls == 1

    calls = 0
    record_resolution(db, venue="kalshi", market_id="M1", outcome=1, resolved_at="2026-05-05T13:00:00Z")
    assert calls == 1

    calls = 0
    assert score_prediction_lab(db)["counts"]["resolutions"] == 1
    assert calls == 1

    # sqlite_master triggers are still re-inspected inside BEGIN IMMEDIATE even when a trigger disappears post-preflight.
    orig_ro = pl._open_lab_ro
    dropped = False

    @pl.contextmanager
    def _drop_after_ro(target: Path) -> Any:
        nonlocal dropped
        with orig_ro(target) as res:
            yield res
        if not dropped:
            dropped = True
            with closing(sqlite3.connect(str(target))) as raw_conn:
                raw_conn.execute("DROP TRIGGER trg_snapshots_no_replace_update")
                raw_conn.commit()

    monkeypatch.setattr(pl, "_open_lab_ro", _drop_after_ro)
    calls = 0
    init_prediction_lab_db(db)
    assert dropped and calls == 1
    with closing(sqlite3.connect(str(db))) as conn:
        assert "trg_snapshots_no_replace_update" in {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
    monkeypatch.setattr(pl, "_open_lab_ro", orig_ro)

    # Corrupt non-header page is still caught on first quick_check without mutating bytes.
    with closing(sqlite3.connect(str(db))) as conn:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
    buf = bytearray(db.read_bytes())
    buf[page_size : 2 * page_size] = b"\xff" * page_size
    corrupted = bytes(buf)
    bad = tmp_path / "warm_corrupt.sqlite3"
    bad.write_bytes(corrupted)
    calls = 0
    with pytest.raises(ValueError, match="corrupt SQLite database"):
        snapshot_markets(bad, [_sample_quote(market_id="M-NEW")])
    assert calls == 1
    assert bad.read_bytes() == corrupted
