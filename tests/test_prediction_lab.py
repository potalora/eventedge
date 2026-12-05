"""Behavioral tests for standalone forward-only prediction-market paper lab."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
from pathlib import Path
import socket
import sqlite3
from typing import Any

import pytest

from tradingagents.strategies.experiments.prediction_lab import (
    LAB_TABLES,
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
)
from tradingagents.strategies.experiments.stats import bootstrap_ci, ttest_1samp


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Live network socket call attempted during unit test")

    monkeypatch.setattr(socket, "create_connection", _fail)
    monkeypatch.setattr(socket.socket, "connect", _fail)


def _sample_quote(
    *,
    venue: str = "kalshi",
    market_id: str = "KXFED-26JUN-H25",
    yes_bid: float | None = 0.56,
    yes_ask: float | None = 0.58,
    yes_mid: float | None = None,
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
    return row


def test_schema_exact_five_tables_and_hardened_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "prediction_lab.sqlite3"
    init_prediction_lab_db(db_path)

    with closing(sqlite3.connect(str(db_path))) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert tables == LAB_TABLES
        assert len(tables) == 5
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        meta = dict(conn.execute("SELECT key, value FROM schema_metadata").fetchall())
        assert meta["schema_version"] == "1"
        assert meta["kind"] == "prediction_lab"


def test_tier1_db_isolation_guard_blocks_basename_symlinks_and_tables(tmp_path: Path) -> None:
    # 1. Literal generation.sqlite3 (and mixed case).
    for name in ("generation.sqlite3", "Generation.SQLITE3"):
        with pytest.raises(ValueError, match="Tier-1"):
            init_prediction_lab_db(tmp_path / name)

    # 2. Broken symlink pointing to generation.sqlite3.
    target_gen = tmp_path / "generation.sqlite3"
    dangling = tmp_path / "lab_alias_broken.sqlite3"
    dangling.symlink_to(target_gen)
    with pytest.raises(ValueError, match="Tier-1"):
        init_prediction_lab_db(dangling)
    with pytest.raises(ValueError, match="Tier-1"):
        validate_lab_db_path(dangling, readonly=True)

    # 3. Live symlink pointing to an existing generation.sqlite3.
    with closing(sqlite3.connect(str(target_gen))) as conn:
        conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
    live_link = tmp_path / "lab_alias_live.sqlite3"
    live_link.symlink_to(target_gen)
    with pytest.raises(ValueError, match="Tier-1"):
        init_prediction_lab_db(live_link)
    with pytest.raises(ValueError, match="Tier-1"):
        score_prediction_lab(live_link)

    # 4. Renamed equity DB (e.g. gen_007.sqlite3) containing any Tier-1 table.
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

    # 5. Non-regular pseudo paths rejected.
    for bad in ("", ":memory:", "file:test.db?mode=memory"):
        with pytest.raises(ValueError):
            init_prediction_lab_db(bad)


def test_naive_datetimes_rejected_and_mixed_offsets_normalized(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    init_prediction_lab_db(db)

    with pytest.raises(ValueError, match="timezone-aware"):
        snapshot_markets(db, [_sample_quote(observed_at="2026-05-01T12:00:00")])
    with pytest.raises(ValueError, match="timezone-aware"):
        snapshot_markets(db, [_sample_quote(close_time="2026-05-10T18:00:00")])

    # 14:00+02:00 == 12:00Z; duplicate at 07:00-05:00 must deduplicate cleanly.
    res1 = snapshot_markets(
        db,
        [
            _sample_quote(
                observed_at="2026-05-01T14:00:00+02:00",
                close_time="2026-05-01T20:00:00-05:00",  # 2026-05-02T01:00:00Z
            )
        ],
    )
    res2 = snapshot_markets(db, [_sample_quote(observed_at="2026-05-01T07:00:00-05:00")])
    assert res1["inserted_count"] == 1
    assert res2["inserted_count"] == 0 and res2["duplicate_count"] == 1
    snap_id = res1["snapshot_ids"][0]
    assert res2["snapshot_ids"][0] == snap_id

    # Naive created_at and naive resolved_at rejected.
    with pytest.raises(ValueError, match="timezone-aware"):
        record_forecast(
            db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65,
            created_at=datetime(2026, 5, 1, 13, 0, 0),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        record_resolution(
            db, venue="kalshi", market_id="KXFED-26JUN-H25", outcome=1,
            resolved_at="2026-05-02T02:00:00",
        )

    # Local clock 13:30+02:00 looks > 12:00Z string-wise, but in UTC is 11:30Z (< 12:00Z)!
    with pytest.raises(ForwardOnlyViolationError, match="precedes"):
        record_forecast(
            db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65,
            created_at="2026-05-01T13:30:00+02:00",
        )

    # 07:00-05:00 == 12:00Z == snapshot.observed_at (inclusive lower bound allowed).
    fc = record_forecast(
        db, snapshot_id=snap_id, model_id="m1", side="yes", p_model=0.65,
        created_at="2026-05-01T07:00:00-05:00",
    )
    assert fc["created_at"] == "2026-05-01T12:00:00.000000Z"
    assert fc["snapshot_observed_at"] == "2026-05-01T12:00:00.000000Z"
    assert fc["close_time"] == "2026-05-02T01:00:00.000000Z"


def test_forward_only_guards_python_and_raw_sql_triggers(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    snaps = snapshot_markets(
        db,
        [
            _sample_quote(
                market_id="M1",
                observed_at="2026-05-01T12:00:00.500000Z",
                close_time="2026-05-03T12:00:00Z",
                yes_bid=0.40,
                yes_ask=0.44,
            ),
            _sample_quote(
                market_id="M1",
                observed_at="2026-05-01T13:00:00.499999Z",  # 1 microsecond too early for 1h CLV
                close_time="2026-05-03T12:00:00Z",
                yes_bid=0.45,
                yes_ask=0.49,
            ),
            _sample_quote(
                market_id="M1",
                observed_at="2026-05-01T13:00:00.500000Z",  # exact 1h boundary
                close_time="2026-05-03T12:00:00Z",
                yes_bid=0.46,
                yes_ask=0.50,
            ),
            _sample_quote(
                market_id="M1",
                observed_at="2026-05-02T11:59:59.500000Z",  # 1s too early for 24h CLV
                close_time="2026-05-03T12:00:00Z",
                yes_bid=0.50,
                yes_ask=0.54,
            ),
            _sample_quote(
                market_id="M1",
                observed_at="2026-05-02T12:00:00.500000Z",  # exact 24h boundary
                close_time="2026-05-03T12:00:00Z",
                yes_bid=0.52,
                yes_ask=0.56,
            ),
            _sample_quote(
                market_id="M-NOCLOSE",
                observed_at="2026-05-01T12:00:00Z",
                close_time=None,
            ),
            _sample_quote(
                market_id="M-OTHER",
                observed_at="2026-05-02T15:00:00Z",
                close_time="2026-05-03T12:00:00Z",
            ),
        ],
    )
    s0, s_early_1h, s_ok_1h, s_early_24h, s_ok_24h, s_noclose, s_other = snaps["snapshot_ids"]

    # Pre-snapshot rejected.
    with pytest.raises(ForwardOnlyViolationError):
        record_forecast(
            db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6,
            created_at="2026-05-01T12:00:00.499999Z",
        )
    # Missing close_time rejected.
    with pytest.raises(ForwardOnlyViolationError):
        record_forecast(
            db, snapshot_id=s_noclose, model_id="m", side="yes", p_model=0.6,
            created_at="2026-05-01T12:01:00Z",
        )
    # At-close and post-close rejected (created_at < close_time strictly).
    for ts in ("2026-05-03T12:00:00Z", "2026-05-03T12:00:01Z"):
        with pytest.raises(ForwardOnlyViolationError):
            record_forecast(db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6, created_at=ts)

    fc = record_forecast(
        db, snapshot_id=s0, model_id="m", side="yes", p_model=0.6,
        created_at="2026-05-01T12:00:00.500000Z",
    )
    fid = fc["forecast_id"]

    # Early CLV (1µs early for 1h; 1s early for 24h) rejected.
    with pytest.raises(ForwardOnlyViolationError):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_early_1h, horizon_hours=1)
    with pytest.raises(ForwardOnlyViolationError):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_early_24h, horizon_hours=24)
    # Invalid horizon and cross-market snapshot rejected.
    for bad_h in (0, 6, 12, True):
        with pytest.raises(ValueError):
            record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=bad_h)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="does not match"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_other, horizon_hours=1)

    # Exact boundaries succeed; duplicate (forecast_id, horizon_hours) rejected.
    record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=1)
    record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_24h, horizon_hours=24)
    with pytest.raises(ValueError, match="already recorded"):
        record_clv(db, forecast_id=fid, ref_snapshot_id=s_ok_1h, horizon_hours=1)

    # Post-resolution forecast (both == and >) rejected.
    record_resolution(
        db, venue="kalshi", market_id="M1", outcome=True, resolved_at="2026-05-01T15:00:00Z"
    )
    for ts in ("2026-05-01T15:00:00Z", "2026-05-01T16:00:00Z"):
        with pytest.raises(ForwardOnlyViolationError, match="already resolved"):
            record_forecast(db, snapshot_id=s0, model_id="m", side="yes", p_model=0.8, created_at=ts)

    # Create a second valid pre-resolution forecast before opening a separate raw SQLite connection.
    fc2 = record_forecast(
        db, snapshot_id=s0, model_id="m2", side="no", p_model=0.3,
        created_at="2026-05-01T12:00:00.500000Z",
    )

    # Non-bypassable SQLite constraints & triggers block direct raw SQL tampering.
    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        # Raw post-resolution insert.
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute(
                """
                INSERT INTO forecasts (
                    snapshot_id, venue, market_id, model_id, side, p_model,
                    yes_bid, yes_ask, yes_mid, edge_vs_book, edge_vs_mid,
                    snapshot_observed_at, close_time, created_at
                ) VALUES (?, 'kalshi', 'M1', 'm', 'yes', 0.9, 0.40, 0.44, 0.42, 0.46, 0.48,
                          '2026-05-01T12:00:00.500000Z', '2026-05-03T12:00:00.000000Z',
                          '2026-05-01T15:00:00.000000Z')
                """,
                (s0,),
            )
        # Raw naive timestamp insert.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO resolutions (venue, market_id, outcome, resolved_at)
                VALUES ('kalshi', 'M-OTHER', 0, '2026-05-03T12:00:00')
                """
            )
        # Raw 1µs-early CLV insert on fc2.
        with pytest.raises(sqlite3.IntegrityError, match="forward_only"):
            conn.execute(
                """
                INSERT INTO clv_observations (
                    forecast_id, ref_snapshot_id, horizon_hours,
                    forecast_created_at, ref_observed_at,
                    entry_yes_mid, ref_yes_mid, entry_book_price,
                    clv_vs_mid, clv_vs_book
                ) VALUES (?, ?, 1, '2026-05-01T12:00:00.500000Z',
                          '2026-05-01T13:00:00.499999Z', 0.42, 0.47, 0.40, -0.05, -0.07)
                """,
                (fc2["forecast_id"], s_early_1h),
            )
        # Append-only immutability on forecasts & referenced snapshots.
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE forecasts SET p_model = 0.99 WHERE forecast_id = ?", (fid,))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE market_snapshots SET close_time = '2026-06-01T00:00:00.000000Z' WHERE snapshot_id = ?",
                (s0,),
            )


def test_executable_side_edge_and_scoring_math(tmp_path: Path) -> None:
    db = tmp_path / "lab.sqlite3"
    # Verify one-sided snapshot rejections for missing executable side.
    one_sided = snapshot_markets(
        db,
        [
            _sample_quote(market_id="NO-ASK", yes_bid=0.45, yes_ask=None, yes_mid=0.45),
            _sample_quote(market_id="NO-BID", yes_bid=None, yes_ask=0.55, yes_mid=0.55),
        ],
    )["snapshot_ids"]
    with pytest.raises(ValueError, match="yes_ask"):
        record_forecast(
            db, snapshot_id=one_sided[0], model_id="m", side="yes", p_model=0.60,
            created_at="2026-05-01T12:00:00Z",
        )
    with pytest.raises(ValueError, match="yes_bid"):
        record_forecast(
            db, snapshot_id=one_sided[1], model_id="m", side="no", p_model=0.40,
            created_at="2026-05-01T12:00:00Z",
        )

    # Fresh DB for exact hand-computed scoring math across 4 forecasts (yes & no).
    score_db = tmp_path / "score.sqlite3"
    specs = [
        # (venue, market_id, bid, ask, side, p_model, ref1_mid, ref24_mid, outcome)
        ("kalshi", "K1", 0.56, 0.60, "yes", 0.80, 0.66, 0.72, 1),
        ("kalshi", "K2", 0.40, 0.44, "no", 0.20, 0.36, 0.28, 0),
        ("polymarket", "P1", 0.70, 0.74, "yes", 1.00, 0.76, 0.80, 1),
        ("polymarket", "P2", 0.28, 0.32, "no", 0.00, 0.35, 0.25, 0),
    ]
    for venue, mid_id, bid, ask, side, p_mod, r1, r24, outcome in specs:
        s_ids = snapshot_markets(
            score_db,
            [
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=bid, yes_ask=ask,
                              observed_at="2026-05-01T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=r1 - 0.01, yes_ask=r1 + 0.01,
                              observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
                _sample_quote(venue=venue, market_id=mid_id, yes_bid=r24 - 0.01, yes_ask=r24 + 0.01,
                              observed_at="2026-05-02T12:00:00Z", close_time="2026-05-05T12:00:00Z"),
            ],
        )["snapshot_ids"]
        fc = record_forecast(
            score_db, snapshot_id=s_ids[0], model_id="alpha-v1", side=side, p_model=p_mod,
            created_at="2026-05-01T12:00:00Z",
        )
        mid_entry = (bid + ask) / 2.0
        if side == "yes":
            assert fc["edge_vs_book"] == pytest.approx(p_mod - ask)
            assert fc["edge_vs_mid"] == pytest.approx(p_mod - mid_entry)
        else:
            assert fc["edge_vs_book"] == pytest.approx(bid - p_mod)
            assert fc["edge_vs_mid"] == pytest.approx(mid_entry - p_mod)
        c1 = record_clv(score_db, forecast_id=fc["forecast_id"], ref_snapshot_id=s_ids[1], horizon_hours=1)
        record_clv(score_db, forecast_id=fc["forecast_id"], ref_snapshot_id=s_ids[2], horizon_hours=24)
        expected_c1_mid = (r1 - mid_entry) if side == "yes" else (mid_entry - r1)
        expected_c1_book = (r1 - ask) if side == "yes" else (bid - r1)
        assert c1["clv_vs_mid"] == pytest.approx(expected_c1_mid)
        assert c1["clv_vs_book"] == pytest.approx(expected_c1_book)
        record_resolution(
            score_db, venue=venue, market_id=mid_id, outcome=outcome,
            resolved_at="2026-05-05T13:00:00Z",
        )

    # Late-arriving resolution with resolved_at <= created_at is excluded from Brier, edge, AND CLV.
    late_snaps = snapshot_markets(
        score_db,
        [
            _sample_quote(venue="kalshi", market_id="LATE", yes_bid=0.48, yes_ask=0.52,
                          observed_at="2026-05-01T10:00:00Z", close_time="2026-05-05T12:00:00Z"),
            _sample_quote(venue="kalshi", market_id="LATE", yes_bid=0.90, yes_ask=0.94,
                          observed_at="2026-05-01T13:00:00Z", close_time="2026-05-05T12:00:00Z"),
        ],
    )["snapshot_ids"]
    late_fc = record_forecast(
        score_db, snapshot_id=late_snaps[0], model_id="alpha-v1", side="yes", p_model=0.95,
        created_at="2026-05-01T12:00:00Z",
    )
    record_clv(score_db, forecast_id=late_fc["forecast_id"], ref_snapshot_id=late_snaps[1], horizon_hours=1)
    record_resolution(
        score_db, venue="kalshi", market_id="LATE", outcome=1,
        resolved_at="2026-05-01T11:00:00Z",
    )

    before_bytes = score_db.read_bytes()
    report = score_prediction_lab(score_db, n_buckets=5, n_resamples=200, seed=7)
    assert score_db.read_bytes() == before_bytes  # read-only non-mutation

    assert report["status"] == "low_sample"
    assert report["counts"]["forecasts"] == 5
    assert report["counts"]["resolved_forecasts"] == 4
    assert report["counts"]["excluded_post_resolution_forecasts"] == 1
    assert report["counts"]["clv_1h"] == 4
    assert report["edge"]["edge_vs_book"]["n"] == 4
    assert report["edge"]["edge_vs_mid"]["n"] == 4
    assert any("excluded_post_resolution_forecasts(1)" in x for x in report["limiters"])

    ps = report["probability_scoring"]
    exp_brier = ((0.8 - 1) ** 2 + (0.2 - 0) ** 2 + (1.0 - 1) ** 2 + (0.0 - 0) ** 2) / 4.0
    exp_mid_brier = ((0.58 - 1) ** 2 + (0.42 - 0) ** 2 + (0.72 - 1) ** 2 + (0.30 - 0) ** 2) / 4.0
    exp_book_brier = ((0.60 - 1) ** 2 + (0.40 - 0) ** 2 + (0.74 - 1) ** 2 + (0.28 - 0) ** 2) / 4.0
    assert ps["brier_score"] == pytest.approx(exp_brier)
    assert ps["baseline_brier_mid"] == pytest.approx(exp_mid_brier)
    assert ps["baseline_brier_book"] == pytest.approx(exp_book_brier)
    assert ps["bss_vs_mid"] == pytest.approx(1.0 - exp_brier / exp_mid_brier)
    assert ps["bss_vs_book"] == pytest.approx(1.0 - exp_brier / exp_book_brier)

    eps = 1e-6
    exp_ll = (
        -math.log(0.8) - math.log(0.8) - math.log(1.0 - eps) - math.log(1.0 - eps)
    ) / 4.0
    assert ps["log_loss"] == pytest.approx(exp_ll)

    # CLV 1h stats cross-checked against experiments.stats directly.
    c1_vals = [0.66 - 0.58, 0.42 - 0.36, 0.76 - 0.72, 0.30 - 0.35]
    tt = ttest_1samp(c1_vals)
    ci = bootstrap_ci(c1_vals, n_resamples=200, seed=8)
    assert report["clv"]["1h"]["n"] == 4
    assert report["clv"]["1h"]["positive_rate"] == pytest.approx(0.75)
    assert report["clv"]["1h"]["mean"] == pytest.approx(tt.mean)
    assert report["clv"]["1h"]["t_stat"] == pytest.approx(tt.t_stat)
    assert report["clv"]["1h"]["p_value"] == pytest.approx(tt.p_value)
    assert report["clv"]["1h"]["ci_lower"] == pytest.approx(ci.lower)
    assert report["clv"]["1h"]["ci_upper"] == pytest.approx(ci.upper)

    # Calibration buckets (5 quintiles): p=0.0 in [0.0,0.2], p=0.2 in [0.2,0.4], p=0.8 & 1.0 in [0.8,1.0].
    buckets = report["calibration_buckets"]
    assert len(buckets) == 5
    assert sum(b["count"] for b in buckets) == 4
    assert buckets[0]["count"] == 1 and buckets[0]["empirical_rate"] == 0.0
    assert buckets[4]["count"] == 2 and buckets[4]["mean_pred"] == pytest.approx(0.9)
    assert buckets[4]["empirical_rate"] == 1.0

    # Strict JSON + Markdown formatters work with zero NaN/Inf.
    json_text = format_prediction_lab_json(report)
    assert json.loads(json_text)["probability_scoring"]["n_resolved"] == 4
    md = format_prediction_lab_markdown(report)
    assert "Prediction Lab Scorecard" in md
    assert "clv_24h" in md and "Limiters" in md

    # Venue filter isolates Polymarket only.
    pm_only = score_prediction_lab(score_db, venue="polymarket", n_resamples=50)
    assert pm_only["counts"]["forecasts"] == 2
    assert pm_only["counts"]["resolved_forecasts"] == 2


def test_bss_zero_baseline_and_empty_db_scoring(tmp_path: Path) -> None:
    empty_db = tmp_path / "empty.sqlite3"
    init_prediction_lab_db(empty_db)
    empty_report = score_prediction_lab(empty_db)
    assert empty_report["status"] == "no_data"
    assert empty_report["probability_scoring"]["brier_score"] is None
    assert "no_resolved_forecasts" in empty_report["limiters"]
    format_prediction_lab_json(empty_report)

    zero_db = tmp_path / "zero_base.sqlite3"
    sid = snapshot_markets(
        zero_db,
        [_sample_quote(market_id="CERTAIN", yes_bid=1.0, yes_ask=1.0,
                       observed_at="2026-05-01T12:00:00Z", close_time="2026-05-02T12:00:00Z")],
    )["snapshot_ids"][0]
    record_forecast(
        zero_db, snapshot_id=sid, model_id="m", side="yes", p_model=0.9,
        created_at="2026-05-01T12:00:00Z",
    )
    record_resolution(
        zero_db, venue="kalshi", market_id="CERTAIN", outcome=1,
        resolved_at="2026-05-02T13:00:00Z",
    )
    rep = score_prediction_lab(zero_db, n_resamples=50)
    assert rep["probability_scoring"]["baseline_brier_mid"] == 0.0
    assert rep["probability_scoring"]["bss_vs_mid"] is None
    assert rep["probability_scoring"]["bss_vs_book"] is None
    assert "baseline_brier_mid_zero" in rep["limiters"]
    # Strict JSON serializability check on zero baseline.
    format_prediction_lab_json(rep)

    # Duplicate resolution and invalid outcome values are rejected fail-closed.
    with pytest.raises(ValueError, match="already recorded"):
        record_resolution(
            zero_db, venue="kalshi", market_id="CERTAIN", outcome=0,
            resolved_at="2026-05-02T14:00:00Z",
        )
    for bad_outcome in (2, -1, 0.5, "1"):
        with pytest.raises(ValueError, match="outcome"):
            record_resolution(
                zero_db, venue="kalshi", market_id="OTHER", outcome=bad_outcome,  # type: ignore[arg-type]
                resolved_at="2026-05-02T14:00:00Z",
            )
    # Inconsistent yes_mid outside [yes_bid, yes_ask] is rejected.
    with pytest.raises(ValueError, match="yes_mid"):
        snapshot_markets(zero_db, [_sample_quote(market_id="BAD-MID", yes_bid=0.40, yes_ask=0.50, yes_mid=0.90)])
    # Enabled live-fetch path via injected httpx.MockTransport isolates corrupt markets.
    import httpx
    from tradingagents.strategies.data_sources.prediction_markets import PredictionMarketsSource

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "markets": [
                    {
                        "ticker": "KXFED-MOCK",
                        "series_ticker": "KXFED",
                        "title": "Mock Fed",
                        "yes_bid": 48,
                        "yes_ask": 52,
                        "updated_time": "2026-05-01T12:00:00Z",
                        "close_time": "2026-06-01T12:00:00Z",
                    },
                    {"ticker": "BAD", "yes_bid": 80, "yes_ask": 20, "updated_time": "2026-05-01T12:00:00Z"},
                ]
            },
        )
    )
    with httpx.Client(transport=transport) as client:
        snap_res = snapshot_markets(zero_db, venue="kalshi", client=client)
        src_res = PredictionMarketsSource(enabled=True, client=client).fetch(
            {"method": "enrichment", "venues": "kalshi", "tickers": ["SPY"]}
        )
    assert snap_res["inserted_count"] == 1 and snap_res["rejected_count"] == 1
    assert src_res["meta"] == {"rejected_count": 1, "venues": ["kalshi"]}
    assert src_res["by_ticker"]["SPY"][0]["market_id"] == "KXFED-MOCK"
