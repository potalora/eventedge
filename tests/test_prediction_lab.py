"""Behavioral and SQLite trigger integrity tests for standalone prediction_lab (schema v2)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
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
