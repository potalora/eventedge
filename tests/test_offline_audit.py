"""Offline diagnostic audit tests + mechanical AST unlocked-import & py3.10 guard."""

from __future__ import annotations

import ast
from contextlib import closing
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
from typing import Any

import numpy as np
import pandas as pd
import pytest

from tradingagents.strategies.experiments.offline_audit import (
    CAP_TIERS,
    classify_cap_tier,
    format_audit_json,
    format_audit_markdown,
    load_daily_ff_factors,
    run_offline_audit,
    write_audit_report,
)
from tradingagents.strategies.experiments.trial_ledger import read_trial_ledger
from tradingagents.strategies.state.generation_db import GenerationDB

REPO_ROOT = Path(__file__).resolve().parents[1]

# Explicit dist-name -> import-name map for locked distributions whose module differs.
_LOCKED_DIST_IMPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "beautifulsoup4": ("bs4",),
    "eventedge": ("tradingagents",),
    "protobuf": ("google",),
    "python-dateutil": ("dateutil",),
    "python-dotenv": ("dotenv",),
}
_PKG_NAME_RE = re.compile(r'^name\s*=\s*"([^"]+)"\s*$')


def _locked_import_names(lock_path: Path) -> frozenset[str]:
    names: set[str] = set()
    in_package = False
    for line in lock_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped == "[[package]]":
            in_package = True
            continue
        if stripped.startswith("["):
            in_package = False
            continue
        if in_package:
            match = _PKG_NAME_RE.match(stripped)
            if match:
                dist = match.group(1).strip().lower()
                names.add(dist.replace("-", "_"))
                names.update(_LOCKED_DIST_IMPORT_ALIASES.get(dist, ()))
    return frozenset(names)


def _check_source_imports_and_py310(
    source: str,
    filename: str,
    allowed_modules: frozenset[str],
) -> list[str]:
    errors: list[str] = []
    try:
        tree = ast.parse(source, filename=filename, feature_version=(3, 10))
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno}: py3.10 SyntaxError: {exc.msg}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in allowed_modules:
                    errors.append(
                        f"{filename}:{node.lineno}: unlocked import {root!r} ({alias.name})"
                    )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            if root not in allowed_modules:
                errors.append(
                    f"{filename}:{node.lineno}: unlocked import {root!r} (from {node.module})"
                )
    return errors


def _repo_python_files() -> list[Path]:
    try:
        out = subprocess.check_output(
            [
                "git",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
                "tradingagents",
                "scripts",
                "main.py",
            ],
            cwd=str(REPO_ROOT),
        )
        paths = [
            REPO_ROOT / raw.decode("utf-8")
            for raw in out.split(b"\0")
            if raw and raw.decode("utf-8").endswith(".py")
        ]
        return sorted(p for p in paths if p.is_file())
    except (OSError, subprocess.SubprocessError):
        found: list[Path] = []
        for root_name in ("tradingagents", "scripts"):
            root = REPO_ROOT / root_name
            if root.is_dir():
                found.extend(
                    p for p in root.rglob("*.py") if "__pycache__" not in p.parts
                )
        main_py = REPO_ROOT / "main.py"
        if main_py.is_file():
            found.append(main_py)
        return sorted(found)


def test_worktree_import_resolution() -> None:
    """Guard against stale editable .pth resolving tradingagents to another checkout."""
    import tradingagents

    assert REPO_ROOT in Path(tradingagents.__file__).resolve().parents


def test_ast_guard_no_unlocked_imports_and_py310_compatible() -> None:
    locked = _locked_import_names(REPO_ROOT / "uv.lock")
    # Sanity check: stale .venv extras must never leak into the allowlist.
    for forbidden in ("scipy", "pydantic", "jinja2", "anthropic", "edgar", "pmxt", "pyarrow", "httpx2"):
        assert forbidden not in locked

    stdlib = frozenset(sys.stdlib_module_names)
    base_allowed = stdlib | locked | {"tradingagents"}
    test_local_pkgs = {
        p.name for p in (REPO_ROOT / "tests").iterdir() if p.is_dir() and not p.name.startswith((".", "__"))
    }
    scripts_allowed = base_allowed | test_local_pkgs

    files = _repo_python_files()
    assert len(files) > 50
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        allowed = scripts_allowed if rel.startswith("scripts/") else base_allowed
        src = path.read_text(encoding="utf-8")
        violations.extend(_check_source_imports_and_py310(src, rel, allowed))

    assert violations == [], "AST guard violations:\n" + "\n".join(violations)


def test_ast_guard_helper_catches_unlocked_imports_and_py312_syntax() -> None:
    allowed = frozenset(sys.stdlib_module_names) | _locked_import_names(REPO_ROOT / "uv.lock") | {"tradingagents"}
    for bad_src, needle in (
        ("import scipy.stats\n", "scipy"),
        ("from pydantic import BaseModel\n", "pydantic"),
        ("from jinja2 import Template\n", "jinja2"),
        ("def f():\n    import anthropic\n", "anthropic"),
        ("type MyAlias = list[int]\n", "py3.10 SyntaxError"),
    ):
        errs = _check_source_imports_and_py310(bad_src, "fake.py", allowed)
        assert errs and needle in errs[0], (bad_src, errs)


def test_classify_cap_tier_boundaries_and_unknowns() -> None:
    assert classify_cap_tier(299_999_999) == "micro"
    assert classify_cap_tier(300_000_000) == "small"
    assert classify_cap_tier(1_999_999_999) == "small"
    assert classify_cap_tier(2_000_000_000) == "mid"
    assert classify_cap_tier(10_000_000_000) == "large"
    assert classify_cap_tier(200_000_000_000) == "mega"
    for missing in (None, 0, -100, float("nan"), float("inf"), True, "bad"):
        assert classify_cap_tier(missing) == "etf_or_unknown"  # type: ignore[arg-type]


def _weekdays(start: date, count: int) -> list[str]:
    days: list[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def _build_synthetic_audit_db(
    db_path: Path,
    *,
    downgrade_to_v2: bool = False,
) -> tuple[list[str], dict[str, dict[str, float]]]:
    """Create a compact deterministic generation DB covering all 6 audit sections."""
    sessions = _weekdays(date(2025, 1, 2), 85)
    rng = np.random.default_rng(123)
    n = len(sessions)

    spy_ret = rng.normal(0.0004, 0.008, size=n)
    xlk_ret = 1.1 * spy_ret + rng.normal(0.0, 0.004, size=n)
    smb = rng.normal(0.0, 0.004, size=n)
    hml = rng.normal(0.0, 0.004, size=n)
    rmw = rng.normal(0.0, 0.003, size=n)
    cma = rng.normal(0.0, 0.003, size=n)
    rf = np.full(n, 0.0001)

    tickers = {
        "AAPL": (100.0, 1.1, "technology", 250_000_000_000.0),
        "MSFT": (120.0, 1.0, "technology", 220_000_000_000.0),
        "NVDA": (80.0, 1.3, "technology", 50_000_000_000.0),
        "ACME": (40.0, 0.9, "industrials", 1_200_000_000.0),
        "BRKX": (1800.0, 0.8, "financials", 120_000_000_000.0),  # Triggers $5k zero-share truncation
        "GAPX": (50.0, 1.0, "technology", 5_000_000_000.0),  # Triggers 5% open-chase reject
        "LOSR": (60.0, 1.0, "technology", 15_000_000_000.0),
        "SHRT": (70.0, 1.0, "energy", 8_000_000_000.0),
    }

    tkr_rets: dict[str, np.ndarray] = {}
    for tkr, (_, beta, _, _) in tickers.items():
        tkr_rets[tkr] = beta * spy_ret + 0.3 * smb - 0.2 * hml + rng.normal(0.0, 0.002, size=n)

    # Event days spaced by 8 (> k=5 + 2) so prior events do not spill into next NVDA prev.
    event_indices = [46, 54, 62, 70]
    for ei in event_indices:
        # Inject strong T+1..T+5 positive abnormal drift on selected winners.
        tkr_rets["AAPL"][ei + 1 : ei + 6] += 0.012
        tkr_rets["BRKX"][ei + 1 : ei + 6] += 0.010
        # Inject negative drift on rejected LOSR so PM spread > 0.
        tkr_rets["LOSR"][ei + 1 : ei + 6] -= 0.010
        # Short signal SHRT falls -> positive signed CAR.
        tkr_rets["SHRT"][ei + 1 : ei + 6] -= 0.008
    # Inject a huge T+0 same-day jump on ACME at ei=46 to verify T+1 entry ignores T+0!
    tkr_rets["ACME"][46] += 0.25

    def _to_prices(start_px: float, rets: np.ndarray) -> np.ndarray:
        px = np.empty(n, dtype=float)
        px[0] = start_px
        for i in range(1, n):
            px[i] = px[i - 1] * (1.0 + rets[i])
        return px

    spy_px = _to_prices(500.0, spy_ret)
    xlk_px = _to_prices(200.0, xlk_ret)

    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            conn.execute(
                """INSERT INTO benchmark_observations
                   (observation_id, epoch_id, session, symbol, close, return_basis, source, observed_at, valid, invalid_reason)
                   VALUES (?, 'ep1', ?, 'SPY', ?, 'close', 'fixture', ?, 1, '')""",
                (f"spy_{i}", sess, f"{spy_px[i]:.6f}", f"{sess}T21:00:00Z"),
            )
            conn.execute(
                """INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
                   VALUES (?, 'XLK', ?, ?, ?, ?, ?, 'fixture', ?, 1)""",
                (f"xlk_{i}", sess, f"{xlk_px[i]:.6f}", f"{xlk_px[i]:.6f}", f"{xlk_px[i]:.6f}", f"{xlk_px[i]:.6f}", f"{sess}T21:00:00Z"),
            )
        for tkr, (p0, _, _, _) in tickers.items():
            px = _to_prices(p0, tkr_rets[tkr])
            for i, sess in enumerate(sessions):
                open_px = px[i - 1] if i > 0 else px[i]
                if tkr == "GAPX" and (i - 1) in event_indices:
                    # +9% overnight open gap triggers 5% open-chase rejection.
                    open_px = px[i - 1] * 1.09
                conn.execute(
                    """INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'fixture', ?, 1)""",
                    (f"{tkr}_{i}", tkr, sess, f"{open_px:.6f}", f"{px[i]:.6f}", f"{px[i]:.6f}", f"{px[i]:.6f}", f"{sess}T21:00:00Z"),
                )

        def _insert_sig(
            sig_id: str,
            sess: str,
            strategy: str,
            ticker: str,
            direction: str,
            *,
            score: float = 0.75,
            llm_conv: float | None = 0.85,
            raw_direction: str | None = None,
            include_mcap: bool = True,
        ) -> None:
            _, _, sector, mcap = tickers[ticker]
            meta: dict[str, Any] = {"sector": sector}
            if include_mcap:
                meta["market_cap"] = mcap
            if llm_conv is not None:
                meta["llm_analysis"] = {"conviction": llm_conv}
            if raw_direction is not None:
                meta["raw_direction"] = raw_direction
            envelope = {
                "__eventedge_signal_context_v2__": True,
                "candidate_context": {
                    "signal": {
                        "ticker": ticker,
                        "strategy": strategy,
                        "direction": direction,
                        "score": score,
                        "raw_signal_score": score,
                        "confidence": score,
                        "llm_conviction": llm_conv,
                        "event_key": f"ev:{sess}:{ticker}:{strategy}",
                        "journal_only": False,
                        "metadata": meta,
                    }
                },
                "journal_payload": {"score": score},
            }
            ctx_json = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
            conn.execute(
                """INSERT INTO signals
                   (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction,
                    event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash)
                   VALUES (?, 'ep1', 'pol1', ?, ?, ?, ?, ?, ?, ?, '100', ?, 'eh')""",
                (
                    sig_id,
                    f"ev:{sess}:{ticker}:{strategy}",
                    strategy,
                    ticker,
                    direction,
                    f"{sess}T15:00:00Z",
                    f"{sess}T16:00:00Z",
                    sess,
                    f"{sess}T20:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO signal_candidate_contexts VALUES (?, ?, ?, ?)",
                (sig_id, ctx_json, hashlib.sha256(ctx_json.encode()).hexdigest(), f"{sess}T20:00:00Z"),
            )

        for idx_num, ei in enumerate(event_indices):
            sess = sessions[ei]
            # Same-session k=0 co-occurrence on AAPL (2 feeders)
            _insert_sig(f"s_aapl_ec_{idx_num}", sess, "earnings_call", "AAPL", "long", score=0.80)
            _insert_sig(f"s_aapl_sc_{idx_num}", sess, "supply_chain", "AAPL", "long", score=0.72)
            # Single feeder winner BRKX (high price $1800 -> zero shares on $5k!)
            _insert_sig(f"s_brkx_{idx_num}", sess, "govt_contracts", "BRKX", "long", score=0.78, llm_conv=None)
            # GAPX (9% open gap -> open-chase rejection in budget sweep)
            _insert_sig(f"s_gapx_{idx_num}", sess, "earnings_call", "GAPX", "long", score=0.70)
            # Rejected LOSR (low raw score 0.40 so rule-only ignores too)
            _insert_sig(f"s_losr_{idx_num}", sess, "supply_chain", "LOSR", "long", score=0.40, llm_conv=0.30)
            # Short SHRT without market_cap in context -> tests etf_or_unknown fallback
            _insert_sig(
                f"s_shrt_{idx_num}",
                sess,
                "commodity_macro",
                "SHRT",
                "short",
                score=0.55,
                llm_conv=0.75,
                include_mcap=False,
            )

            # Trailing k=5 causal co-occurrence: NVDA fires on ei-2 (feeder 1) and ei (feeder 2).
            _insert_sig(f"s_nvda_prev_{idx_num}", sessions[ei - 2], "earnings_call", "NVDA", "long", score=0.50, llm_conv=0.50)
            _insert_sig(f"s_nvda_cur_{idx_num}", sess, "supply_chain", "NVDA", "long", score=0.50, llm_conv=0.50)

            reg_payload = json.dumps({"overall_regime": "normal", "session": sess}, sort_keys=True)
            conn.execute(
                "INSERT INTO regime_snapshots VALUES (?, 'ep1', 'normal', '16', ?, ?, ?)",
                (sess, reg_payload, hashlib.sha256(reg_payload.encode()).hexdigest(), f"{sess}T20:00:00Z"),
            )

            comm_payload = {
                "status": {
                    "status": "selected",
                    "selected_signal_ids": [
                        f"s_aapl_ec_{idx_num}",
                        f"s_aapl_sc_{idx_num}",
                        f"s_brkx_{idx_num}",
                        f"s_gapx_{idx_num}",
                    ],
                },
                "recommendations": [
                    {
                        "ticker": "AAPL",
                        "direction": "long",
                        "confidence": 0.90,
                        "contributing_strategies": ["earnings_call", "supply_chain"],
                        "event_key": f"ev:{sess}:AAPL:earnings_call",
                    },
                    {
                        "ticker": "BRKX",
                        "direction": "long",
                        "confidence": 0.80,
                        "contributing_strategies": ["govt_contracts"],
                        "event_key": f"ev:{sess}:BRKX:govt_contracts",
                    },
                    {
                        "ticker": "GAPX",
                        "direction": "long",
                        "confidence": 0.75,
                        "contributing_strategies": ["earnings_call"],
                        "event_key": f"ev:{sess}:GAPX:earnings_call",
                    },
                ],
                "policy_decisions": [],
            }
            c_json = json.dumps(comm_payload, sort_keys=True, separators=(",", ":"))
            conn.execute(
                "INSERT INTO committee_decisions VALUES ('horizon_3m_size_100k', ?, 'ep1', 'pol1', ?, ?, ?)",
                (sess, c_json, hashlib.sha256(c_json.encode()).hexdigest(), f"{sess}T20:05:00Z"),
            )

        # Standalone ACME signal on ei=46 (has +25% T+0 jump) and a FUTURE second feeder at ei=48!
        # Proves k=5 causal co-occurrence on ei=46 does NOT look ahead to ei=48.
        _insert_sig("s_acme_t0", sessions[46], "weather_ag", "ACME", "long", score=0.45, llm_conv=None)
        _insert_sig("s_acme_future", sessions[48], "govt_contracts", "ACME", "long", score=0.45, llm_conv=None)

    db.close()

    with closing(sqlite3.connect(db_path)) as conn:
        if downgrade_to_v2:
            with conn:
                conn.execute("DROP VIEW IF EXISTS accounting_state")
                conn.execute("CREATE TABLE accounting_state (cohort_id TEXT PRIMARY KEY)")
                conn.execute("CREATE TABLE IF NOT EXISTS policy_audit_records (audit_id TEXT PRIMARY KEY)")
                conn.execute("CREATE TABLE IF NOT EXISTS dividend_events (event_id TEXT PRIMARY KEY)")
                conn.execute("UPDATE schema_metadata SET metadata_value = '2' WHERE metadata_key = 'schema_version'")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    ff_map = {
        sessions[i]: {
            "Mkt-RF": float(spy_ret[i] - rf[i]),
            "SMB": float(smb[i]),
            "HML": float(hml[i]),
            "RMW": float(rmw[i]),
            "CMA": float(cma[i]),
            "RF": float(rf[i]),
        }
        for i in range(n)
    }
    return sessions, ff_map


def test_offline_audit_end_to_end_readonly_and_zero_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "generation.sqlite3"
    sessions, ff_map = _build_synthetic_audit_db(db_path)
    before_bytes = db_path.read_bytes()

    def _deny_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("live network call attempted during offline audit")

    monkeypatch.setattr(socket, "socket", _deny_network)
    monkeypatch.setattr(socket, "create_connection", _deny_network)

    ledger_path = tmp_path / "ledger.jsonl"
    report = run_offline_audit(
        [db_path],
        horizons=(5, 10),
        est_window=40,
        est_gap=3,
        min_est_obs=20,
        null_draws=200,
        seed=42,
        sector_etf_map={"technology": "XLK"},
        daily_ff_factors=None,
        ledger_path=ledger_path,
        ledger_label="baseline_audit",
        git_commit="6d4fdee6",
    )

    # DB strictly unmutated byte-for-byte.
    assert db_path.read_bytes() == before_bytes

    # Every section obeys explain-the-number envelope.
    required_keys = {"status", "n", "spread", "decision_threshold", "noise_floor", "limiter"}
    for sec_name, sec in report["sections"].items():
        assert required_keys.issubset(sec.keys()), sec_name

    # 1. Causal CAR: missing daily FF factors emits exact unavailable contract.
    ff_h5 = report["sections"]["causal_car"]["models"]["fama_french"]["5"]
    assert ff_h5["status"] == "unavailable"
    assert ff_h5["limiter"] == "daily_ff_factors_not_provided"

    mkt_h5 = report["sections"]["causal_car"]["models"]["market"]["5"]
    assert mkt_h5["status"] == "ok" and mkt_h5["n"] > 10
    assert mkt_h5["spread"] is not None and mkt_h5["spread"] > 0.01
    sec_h5 = report["sections"]["causal_car"]["models"]["sector_etf"]["5"]
    assert sec_h5["status"] == "ok" and sec_h5["n"] >= 8

    # T+1 entry check: ACME had +25% jump on T+0 (sessions[50]); weather_ag mean CAR must stay tiny!
    weather_row = report["sections"]["track1_breakdown"]["by_feeder"]["5"]["weather_ag"]
    assert weather_row["n"] == 1
    assert abs(weather_row["mean"]) < 0.05

    # 2. Matched random null runs deterministically with fallback disclosure fields.
    null_h5 = report["sections"]["matched_random_null"]["by_horizon"]["5"]
    assert null_h5["n_draws"] == 200
    assert "fallback_count" in null_h5 and "skipped_count" in null_h5

    # 3. Track 1 breakdown: co-occurrence k=5 catches NVDA trailing pair without leaking future ACME.
    co_k0 = report["sections"]["track1_breakdown"]["co_occurrence"]["5"]["k0"]
    co_k5 = report["sections"]["track1_breakdown"]["co_occurrence"]["5"]["k5"]
    # k=0: only 4 AAPL events have 2 same-day feeders; k=5 adds 4 NVDA cur events + 1 ACME at t=52 = 9 (NOT ACME at t=50!).
    assert co_k0["multi_feeder"]["n"] == 4
    assert co_k5["multi_feeder"]["n"] == 9
    assert set(report["sections"]["track1_breakdown"]["by_cap_tier"]["5"].keys()) == set(CAP_TIERS)
    # SHRT lacked market_cap -> lands in etf_or_unknown (never imputed 0 -> micro!).
    assert report["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["etf_or_unknown"]["n"] == 4
    assert report["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["micro"]["n"] == 0

    # 4. PM selection spread: paired same-session selected - rejected > 0.
    pm_h5 = report["sections"]["pm_selection_spread"]["by_horizon"]["5"]
    assert pm_h5["status"] == "ok"
    assert pm_h5["n_paired_sessions"] == 4
    assert pm_h5["paired_spread"] is not None and pm_h5["paired_spread"] > 0.02

    # 5. Rule-only replay (enabled=False): AAPL, BRKX, GAPX all clear >=0.65 raw score -> exact Jaccard 1.0!
    replay = report["sections"]["rule_only_replay"]
    assert replay["status"] == "ok"
    assert replay["mean_jaccard_active"] == pytest.approx(1.0)

    # 6. Budget sweep: $5k truncates $1,800 BRKX to 0 shares; all tiers reject +9% gap GAPX.
    tiers = report["sections"]["budget_sweep"]["tiers"]
    assert tiers["5k"]["zero_share_truncations"] == 4
    assert tiers["100k"]["zero_share_truncations"] == 0
    for tier_name in ("5k", "10k", "50k", "100k"):
        assert tiers[tier_name]["open_chase_rejections"] == 4
    assert tiers["5k"]["paired_diff_vs_100k"]["n"] == 4

    # Trial ledger recorded per-period SR and parses cleanly.
    ledger_summary = read_trial_ledger(ledger_path)
    assert ledger_summary.total_records == 1
    assert ledger_summary.entries[0].record.label == "baseline_audit"

    # Strict JSON (allow_nan=False), Markdown, and atomic file export.
    written = write_audit_report(report, tmp_path / "out")
    assert json.loads(written["json"].read_text(encoding="utf-8"))["schema_version"] == 1
    md = format_audit_markdown(report)
    assert "# Offline Diagnostic Audit" in md and "budget_sweep" in md
    assert json.loads(format_audit_json(report))["config_sha256"] == report["config_sha256"]

    # Daily FF5 factors accepted and evaluated cleanly (both mapping & CSV).
    report_ff = run_offline_audit(
        [db_path],
        horizons=(5,),
        est_window=40,
        est_gap=3,
        min_est_obs=20,
        null_draws=50,
        seed=0,
        daily_ff_factors=ff_map,
        historical_market_caps={sessions[46]: {"SHRT": 150_000_000.0}},
    )
    ff_res = report_ff["sections"]["causal_car"]["models"]["fama_french"]["5"]
    assert ff_res["status"] == "ok" and ff_res["factor_set"] == "ff5"
    # Explicit point-in-time historical cap moves only sessions[46] SHRT into micro.
    assert report_ff["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["micro"]["n"] == 1
    assert report_ff["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["etf_or_unknown"]["n"] == 3


def test_offline_audit_rejects_monthly_ff_factors_and_undated_market_caps(tmp_path: Path) -> None:
    monthly_csv = tmp_path / "ff_monthly.csv"
    monthly_csv.write_text(
        "Ken French header\n,Mkt-RF,SMB,HML,RF\n202501,1.2,0.3,-0.4,0.3\n202502,-0.5,0.1,0.2,0.3\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="monthly"):
        load_daily_ff_factors(monthly_csv, values_in_percent=True)

    sparse_df = pd.DataFrame(
        {
            "date": ["2025-01-31", "2025-02-28", "2025-03-31"],
            "Mkt-RF": [0.01, -0.02, 0.015],
            "SMB": [0.002, 0.001, -0.003],
            "HML": [-0.001, 0.004, 0.002],
        }
    )
    with pytest.raises(ValueError, match="monthly|low-frequency"):
        load_daily_ff_factors(sparse_df)

    # Weekly (7-day spacing) factor table must also be rejected.
    weekly_df = pd.DataFrame(
        {
            "date": ["2025-01-03", "2025-01-10", "2025-01-17", "2025-01-24"],
            "Mkt-RF": [0.01, -0.01, 0.005, 0.002],
            "SMB": [0.001, 0.002, -0.001, 0.0],
            "HML": [0.0, -0.001, 0.002, 0.001],
        }
    )
    with pytest.raises(ValueError, match="weekly|low-frequency"):
        load_daily_ff_factors(weekly_df)

    # Invalid calendar dates (compact & ISO) must be rejected fail-closed.
    for bad_date in ("20269999", "2026-02-30"):
        with pytest.raises(ValueError, match="invalid calendar date"):
            load_daily_ff_factors({bad_date: {"Mkt-RF": 0.01, "SMB": 0.0, "HML": 0.0}})

    daily_csv = tmp_path / "ff_daily.csv"
    daily_csv.write_text(
        "Copyright note\n,Mkt-RF,SMB,HML,RF\n20250102,0.50,0.10,-0.20,0.01\n20250103,-0.30,0.05,0.10,0.01\nAnnual Factors:\n2025,10,1,2,4\n",
        encoding="utf-8",
    )
    tbl, cols = load_daily_ff_factors(daily_csv, values_in_percent=True)
    assert cols == ("mkt_rf", "smb", "hml")
    assert tbl["2025-01-02"]["mkt_rf"] == pytest.approx(0.005)
    assert len(tbl) == 2

    db_path = tmp_path / "generation.sqlite3"
    _build_synthetic_audit_db(db_path)
    with pytest.raises(ValueError, match="undated"):
        run_offline_audit(
            [db_path],
            horizons=(5,),
            est_window=40,
            est_gap=3,
            null_draws=10,
            historical_market_caps={"AAPL": 3_000_000_000_000.0},
        )


def test_offline_audit_reads_v2_and_deduplicates_multi_db(tmp_path: Path) -> None:
    db_v2 = tmp_path / "gen_v2.sqlite3"
    db_v3 = tmp_path / "gen_v3.sqlite3"
    _build_synthetic_audit_db(db_v2, downgrade_to_v2=True)
    _build_synthetic_audit_db(db_v3, downgrade_to_v2=False)
    v2_before = db_v2.read_bytes()

    report = run_offline_audit(
        [db_v2, db_v3],
        horizons=(5,),
        est_window=40,
        est_gap=3,
        min_est_obs=20,
        null_draws=50,
        seed=0,
    )
    assert db_v2.read_bytes() == v2_before
    assert [m["schema_version"] for m in report["databases"]] == [2, 3]
    assert report["corpus_summary"]["duplicate_signals_deduped"] == report["corpus_summary"]["total_unique_signals"]
    assert report["sections"]["causal_car"]["status"] == "ok"


def test_offline_audit_preserves_zero_confidence_and_explicit_none_conviction(tmp_path: Path) -> None:
    """Valid 0.0 confidence/score must not be overwritten; conviction=None falls back to score."""
    from tradingagents.strategies.experiments.offline_audit import (
        _canonical_session_recs,
        _load_readonly_corpus,
    )

    db_path = tmp_path / "falsy.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    envelope = {
        "__eventedge_signal_context_v2__": True,
        "candidate_context": {
            "signal": {
                "ticker": "ZERO",
                "strategy": "earnings_call",
                "direction": "long",
                "score": 0.7,
                "raw_signal_score": 0.0,
                "confidence": 0.0,
                "metadata": {"llm_analysis": {"conviction": None, "score": 0.8}},
            }
        },
        "journal_payload": {"score": 0.7},
    }
    ctx_json = json.dumps(envelope, sort_keys=True)
    comm_json = json.dumps(
        {
            "status": {"status": "selected", "selected_signal_ids": ["s0"]},
            "recommendations": [
                {"ticker": "ZERO", "direction": "long", "confidence": 0.0, "contributing_strategies": ["earnings_call"]}
            ],
        },
        sort_keys=True,
    )
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO signals VALUES
               ('s0', 'ep1', 'pol1', 'ev0', 'earnings_call', 'ZERO', 'long',
                '2025-02-03T15:00:00Z', '2025-02-03T16:00:00Z', '2025-02-03', '10',
                '2025-02-03T20:00:00Z', 'eh')"""
        )
        conn.execute(
            "INSERT INTO signal_candidate_contexts VALUES ('s0', ?, ?, '2025-02-03T20:00:00Z')",
            (ctx_json, hashlib.sha256(ctx_json.encode()).hexdigest()),
        )
        conn.execute(
            "INSERT INTO committee_decisions VALUES ('horizon_3m_size_100k', '2025-02-03', 'ep1', 'pol1', ?, ?, '2025-02-03T20:05:00Z')",
            (comm_json, hashlib.sha256(comm_json.encode()).hexdigest()),
        )
    db.close()

    corpus = _load_readonly_corpus([db_path], {}, None)
    sig = corpus.signals[0]
    assert sig.raw_signal_score == 0.0
    assert sig.confidence == 0.0
    assert sig.llm_conviction == pytest.approx(0.8)
    canon, _ = _canonical_session_recs(corpus.committee_records, {})
    assert canon["2025-02-03"][0].confidence == 0.0


def test_offline_audit_handles_unadjusted_splits_verified_and_unverified(tmp_path: Path) -> None:
    """Verified 10:1 split on raw (adjusted=0) marks adjusts cleanly; unverified fails closed."""
    sessions = _weekdays(date(2025, 1, 2), 60)
    rng = np.random.default_rng(9)
    spy_ret = rng.normal(0.0003, 0.008, size=len(sessions))
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + spy_ret[1:]]))
    # Underlying stock tracks SPY 1:1 with zero abnormal return; 10:1 split on session 45 (in T+1..T+5 of event at 43).
    base_px = np.cumprod(np.concatenate([[100.0], 1.0 + spy_ret[1:]]))

    def _run_with_verified(verified_flag: int) -> dict[str, Any]:
        db_path = tmp_path / f"split_v{verified_flag}.sqlite3"
        db = GenerationDB(db_path, readonly=False)
        with db.transaction() as conn:
            for i, sess in enumerate(sessions):
                conn.execute(
                    """INSERT INTO benchmark_observations VALUES
                       (?, 'ep1', ?, 'SPY', ?, 'close', 'fix', ?, 1, '')""",
                    (f"spy_{i}", sess, f"{spy_px[i]:.12f}", f"{sess}T21:00:00Z"),
                )
                raw_px = base_px[i] / 10.0 if i >= 45 else base_px[i]
                conn.execute(
                    """INSERT INTO marks VALUES (?, 'SPLT', ?, ?, ?, ?, ?, 'fix', ?, 0)""",
                    (f"splt_{i}", sess, f"{raw_px:.12f}", f"{raw_px:.12f}", f"{raw_px:.12f}", f"{raw_px:.12f}", f"{sess}T21:00:00Z"),
                )
            conn.execute(
                """INSERT INTO corporate_actions VALUES
                   ('act_split', 'SPLT', ?, 'split', '10', NULL, NULL, NULL, 'fix', ?, ?)""",
                (sessions[45], f"{sessions[45]}T12:00:00Z", verified_flag),
            )
            conn.execute(
                """INSERT INTO signals VALUES
                   ('sig_splt', 'ep1', 'pol1', 'ev_splt', 'govt_contracts', 'SPLT', 'long',
                    ?, ?, ?, '100', ?, 'eh')""",
                (f"{sessions[43]}T15:00:00Z", f"{sessions[43]}T16:00:00Z", sessions[43], f"{sessions[43]}T20:00:00Z"),
            )
            c_json = json.dumps(
                {
                    "status": {"status": "selected", "selected_signal_ids": ["sig_splt"]},
                    "recommendations": [
                        {"ticker": "SPLT", "direction": "long", "confidence": 0.8, "contributing_strategies": ["govt_contracts"]}
                    ],
                },
                sort_keys=True,
            )
            conn.execute(
                "INSERT INTO committee_decisions VALUES ('horizon_3m_size_100k', ?, 'ep1', 'pol1', ?, ?, ?)",
                (sessions[43], c_json, hashlib.sha256(c_json.encode()).hexdigest(), f"{sessions[43]}T20:05:00Z"),
            )
        db.close()
        return run_offline_audit(
            [db_path], horizons=(5,), est_window=35, est_gap=2, min_est_obs=20, null_draws=20, seed=0
        )

    rep_ok = _run_with_verified(1)
    assert rep_ok["corpus_summary"]["unadjusted_marks_count"] == len(sessions)
    assert rep_ok["corpus_summary"]["verified_splits_applied"] == 1
    assert rep_ok["corpus_summary"]["unadjusted_split_steps_skipped"] == 0
    mkt_ok = rep_ok["sections"]["causal_car"]["models"]["market"]["5"]
    assert mkt_ok["n"] == 1 and abs(mkt_ok["mean"]) < 1e-9
    t100 = rep_ok["sections"]["budget_sweep"]["tiers"]["100k"]
    assert t100["executed_trades"] == 1 and t100["split_rejections"] == 0
    assert abs(t100["mean_deployed_return"]) < 0.15  # Not -90%!

    rep_bad = _run_with_verified(0)
    assert rep_bad["corpus_summary"]["unadjusted_split_steps_skipped"] == 1
    mkt_bad = rep_bad["sections"]["causal_car"]["models"]["market"]["5"]
    assert mkt_bad["n"] == 0 and mkt_bad["skipped"].get("unadjusted_split") == 1
    assert rep_bad["sections"]["budget_sweep"]["tiers"]["100k"]["split_rejections"] == 1
