"""Offline diagnostic audit tests + mechanical AST unlocked-import & py3.10 guard."""

from __future__ import annotations

import ast
from contextlib import closing
from datetime import date, timedelta
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback (pytest installs tomli)
    import tomli as tomllib  # type: ignore[no-redef]
from typing import Any

import numpy as np
from packaging.markers import Marker
import pandas as pd
import pytest

from tests.conftest import REPO_ROOT, assert_worktree_import, deny_live_sockets
import tradingagents.strategies.experiments as exp_pkg
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.experiments._common import (
    BENCHMARK_RETURN_BASIS,
    CommitteeRecord,
    SignalEvent,
    load_readonly_corpus,
    xnys_sessions_between,
)
from tradingagents.strategies.experiments.offline_audit import (
    CAP_TIERS,
    DEFAULT_DECISION_THRESHOLDS,
    _canonical_session_recs,
    _noise_floor_95,
    _parse_cohort_id,
    _signal_is_selected,
    _welch_ttest,
    classify_cap_tier,
    format_audit_json,
    format_audit_markdown,
    load_daily_ff_factors,
    run_offline_audit,
    write_audit_report,
)
from tradingagents.strategies.experiments.stats import student_t_critical
from tradingagents.strategies.experiments.trial_ledger import read_trial_ledger
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

# Pinned static Python 3.10-3.13 intersection of public stdlib module names:
# excludes 3.11+ additions (tomllib, annotationlib, compression) AND modules
# removed in 3.11 (binhex), 3.12 (asynchat, asyncore, distutils, imp, smtpd),
# and 3.13 (lib2to3 + 19 PEP-594 modules).
_PY310_STDLIB_MODULES: frozenset[str] = frozenset(
    {
        "__future__", "abc", "antigravity", "argparse", "array", "ast", "asyncio",
        "atexit", "base64", "bdb", "binascii", "bisect", "builtins", "bz2",
        "cProfile", "calendar", "cmath", "cmd", "code", "codecs", "codeop",
        "collections", "colorsys", "compileall", "concurrent", "configparser",
        "contextlib", "contextvars", "copy", "copyreg", "csv", "ctypes", "curses",
        "dataclasses", "datetime", "dbm", "decimal", "difflib", "dis", "doctest",
        "email", "encodings", "ensurepip", "enum", "errno", "faulthandler",
        "fcntl", "filecmp", "fileinput", "fnmatch", "fractions", "ftplib",
        "functools", "gc", "genericpath", "getopt", "getpass", "gettext", "glob",
        "graphlib", "grp", "gzip", "hashlib", "heapq", "hmac", "html", "http",
        "idlelib", "imaplib", "importlib", "inspect", "io", "ipaddress",
        "itertools", "json", "keyword", "linecache", "locale", "logging", "lzma",
        "mailbox", "marshal", "math", "mimetypes", "mmap", "modulefinder",
        "msvcrt", "multiprocessing", "netrc", "nt", "ntpath", "nturl2path",
        "numbers", "opcode", "operator", "optparse", "os", "pathlib", "pdb",
        "pickle", "pickletools", "pkgutil", "platform", "plistlib", "poplib",
        "posix", "posixpath", "pprint", "profile", "pstats", "pty", "pwd",
        "py_compile", "pyclbr", "pydoc", "pydoc_data", "pyexpat", "queue",
        "quopri", "random", "re", "readline", "reprlib", "resource",
        "rlcompleter", "runpy", "sched", "secrets", "select", "selectors",
        "shelve", "shlex", "shutil", "signal", "site", "smtplib", "socket",
        "socketserver", "sqlite3", "sre_compile", "sre_constants", "sre_parse",
        "ssl", "stat", "statistics", "string", "stringprep", "struct",
        "subprocess", "symtable", "sys", "sysconfig", "syslog", "tabnanny",
        "tarfile", "tempfile", "termios", "textwrap", "this", "threading",
        "time", "timeit", "tkinter", "token", "tokenize", "trace", "traceback",
        "tracemalloc", "tty", "turtle", "turtledemo", "types", "typing",
        "unicodedata", "unittest", "urllib", "uuid", "venv", "warnings", "wave",
        "weakref", "webbrowser", "winreg", "winsound", "wsgiref", "xml",
        "xmlrpc", "zipapp", "zipfile", "zipimport", "zlib", "zoneinfo",
    }
)

# Explicit dist-name -> import-name map for locked distributions whose module differs.
_LOCKED_DIST_IMPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "beautifulsoup4": ("bs4",),
    "eventedge": ("tradingagents",),
    "protobuf": ("google",),
    "python-dateutil": ("dateutil",),
    "python-dotenv": ("dotenv",),
}
_LOCK_TARGET_ENVS: tuple[dict[str, str], ...] = tuple(
    {
        "python_full_version": py_ver,
        "python_version": ".".join(py_ver.split(".")[:2]),
        "sys_platform": plat,
        "implementation_name": "cpython",
    }
    for py_ver in ("3.10.15", "3.11.11", "3.12.9", "3.13.15")
    for plat in ("linux", "darwin", "win32")
)


def _parse_uv_lock_packages(lock_path: Path) -> list[dict[str, Any]]:
    """Parse ``[[package]]`` entries (name, version, dependencies, resolution-markers) via ``tomllib``."""
    data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    return [
        {
            "name": name,
            "version": str(pkg.get("version", "")).strip(),
            "dependencies": [
                (str(dep["name"]).strip().lower(), dep.get("version"), dep.get("marker"))
                for dep in pkg.get("dependencies", ())
                if isinstance(dep, dict) and "name" in dep
            ],
            "resolution_markers": [str(m) for m in pkg.get("resolution-markers", ())],
        }
        for pkg in data.get("package", ())
        if isinstance(pkg, dict) and (name := str(pkg.get("name", "")).strip().lower())
    ]


def _locked_import_names(lock_path: Path, *, root_package: str = "eventedge") -> frozenset[str]:
    """Return import roots locked and reachable across ALL Python 3.10-3.13 target environments."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for pkg in _parse_uv_lock_packages(lock_path):
        by_name.setdefault(pkg["name"], []).append(pkg)
    root = root_package.strip().lower()
    if root not in by_name:
        return frozenset()

    per_env: list[set[str]] = []
    for env in _LOCK_TARGET_ENVS:
        visited: set[tuple[str, str | None]] = set()
        matched: set[str] = set()
        stack: list[tuple[str, str | None]] = [(root, None)]
        while stack:
            dist, ver = stack.pop()
            if (dist, ver) in visited:
                continue
            visited.add((dist, ver))
            for pkg in by_name.get(dist, ()):
                if ver is not None and pkg["version"] != ver:
                    continue
                res_markers = pkg["resolution_markers"]
                if res_markers and not any(Marker(rm).evaluate(env) for rm in res_markers):
                    continue
                matched.add(dist)
                for dep_name, dep_ver, dep_marker in pkg["dependencies"]:
                    if dep_marker and not Marker(dep_marker).evaluate(env):
                        continue
                    stack.append((dep_name, dep_ver))
        per_env.append(matched)

    names: set[str] = set()
    for dist in set.intersection(*per_env):
        names.add(dist.replace("-", "_"))
        names.update(_LOCKED_DIST_IMPORT_ALIASES.get(dist, ()))
    return frozenset(names)


def _check_source_imports_and_py310(
    source: str, filename: str, allowed_modules: frozenset[str]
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
                    errors.append(f"{filename}:{node.lineno}: unlocked import {root!r} ({alias.name})")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            if root not in allowed_modules:
                errors.append(f"{filename}:{node.lineno}: unlocked import {root!r} (from {node.module})")
    return errors


def _repo_python_files() -> list[Path]:
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "tradingagents", "scripts", "main.py"],
            cwd=str(REPO_ROOT),
        )
        return sorted(
            p for raw in out.split(b"\0")
            if raw and (rel := raw.decode("utf-8")).endswith(".py") and (p := REPO_ROOT / rel).is_file()
        )
    except (OSError, subprocess.SubprocessError):
        found = [
            p for name in ("tradingagents", "scripts") if (root := REPO_ROOT / name).is_dir()
            for p in root.rglob("*.py") if "__pycache__" not in p.parts
        ]
        if (main_py := REPO_ROOT / "main.py").is_file():
            found.append(main_py)
        return sorted(found)


def _xnys_sessions(start: date, count: int) -> list[str]:
    """Return ``count`` official XNYS trading sessions starting on/after ``start``."""
    end = start + timedelta(days=int(count * 1.7) + 20)
    sessions = list(xnys_sessions_between(start, end))
    assert len(sessions) >= count
    return sessions[:count]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _insert_bench(conn: sqlite3.Connection, idx: int, sess: str, px: float, *, basis: str = BENCHMARK_RETURN_BASIS, sym: str = "SPY") -> None:
    conn.execute(
        "INSERT INTO benchmark_observations (observation_id, epoch_id, session, symbol, close, return_basis, source, observed_at, valid, invalid_reason) "
        "VALUES (?, 'ep1', ?, ?, ?, ?, 'fixture', ?, 1, '')",
        (f"{sym.lower()}_{idx}_{basis}", sess, sym, f"{px:.12f}", basis, f"{sess}T21:00:00Z"),
    )


def _insert_mark(conn: sqlite3.Connection, mark_id: str, tkr: str, sess: str, close: float, *, open_px: float | None = None, adjusted: int = 1) -> None:
    o_str = None if open_px is None else f"{open_px:.12f}"
    c_str = f"{close:.12f}"
    conn.execute(
        "INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'fixture', ?, ?)",
        (mark_id, tkr, sess, o_str, c_str, c_str, c_str, f"{sess}T21:00:00Z", adjusted),
    )


def _insert_signal(
    conn: sqlite3.Connection, sig_id: str, sess: str, strategy: str, ticker: str, direction: str,
    *, score: float = 0.75, raw_score: float | None = None, confidence: float | None = None,
    llm_conv: float | None = 0.85, raw_direction: str | None = None, sector: str = "technology",
    market_cap: float | None = 50_000_000_000.0, journal_only: bool = False,
    extra_meta: dict[str, Any] | None = None,
) -> None:
    meta: dict[str, Any] = {"sector": sector}
    if market_cap is not None:
        meta["market_cap"] = market_cap
    if llm_conv is not None:
        meta["llm_analysis"] = {"conviction": llm_conv}
    if raw_direction is not None:
        meta["raw_direction"] = raw_direction
    if extra_meta:
        meta.update(extra_meta)
    envelope = {
        "__eventedge_signal_context_v2__": True,
        "candidate_context": {
            "signal": {
                "ticker": ticker, "strategy": strategy, "direction": direction, "score": score,
                "raw_signal_score": score if raw_score is None else raw_score,
                "confidence": score if confidence is None else confidence,
                "llm_conviction": llm_conv, "event_key": f"ev:{sess}:{ticker}:{strategy}",
                "journal_only": journal_only, "metadata": meta,
            }
        },
        "journal_payload": {"score": score},
    }
    ctx_json = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    conn.execute(
        "INSERT INTO signals (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction, "
        "event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash) "
        "VALUES (?, 'ep1', 'pol1', ?, ?, ?, ?, ?, ?, ?, '100', ?, 'eh')",
        (sig_id, f"ev:{sess}:{ticker}:{strategy}", strategy, ticker, direction, f"{sess}T15:00:00Z", f"{sess}T16:00:00Z", sess, f"{sess}T20:00:00Z"),
    )
    conn.execute("INSERT INTO signal_candidate_contexts VALUES (?, ?, ?, ?)", (sig_id, ctx_json, _sha(ctx_json), f"{sess}T20:00:00Z"))


def _insert_comm(
    conn: sqlite3.Connection, cohort_id: str, sess: str, recs: list[dict[str, Any]],
    *, sel_ids: list[str] | None = None, status: str = "selected", horizon: str | None = None,
    degraded: bool | None = None, sha_override: str | None = None,
) -> None:
    st: dict[str, Any] = {"status": status}
    if sel_ids is not None:
        st["selected_signal_ids"] = sel_ids
    if horizon is not None:
        st["horizon"] = horizon
    if degraded is not None:
        st["degraded"] = degraded
    c_json = json.dumps({"status": st, "recommendations": recs, "policy_decisions": []}, sort_keys=True, separators=(",", ":"))
    conn.execute(
        "INSERT INTO committee_decisions VALUES (?, ?, 'ep1', 'pol1', ?, ?, ?)",
        (cohort_id, sess, c_json, _sha(c_json) if sha_override is None else sha_override, f"{sess}T20:05:00Z"),
    )


def _build_synthetic_audit_db(db_path: Path, *, downgrade_to_v2: bool = False) -> tuple[list[str], dict[str, dict[str, float]]]:
    """Create a deterministic XNYS-aligned generation DB covering all 6 audit sections."""
    sessions = _xnys_sessions(date(2025, 1, 2), 85)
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
    tkr_rets = {t: beta * spy_ret + 0.3 * smb - 0.2 * hml + rng.normal(0.0, 0.002, size=n) for t, (_, beta, _, _) in tickers.items()}

    # Spaced by 8 (> k=5 + 2 and > primary_h=5) so holds release before next session.
    event_indices = [46, 54, 62, 70]
    for ei in event_indices:
        tkr_rets["AAPL"][ei + 1 : ei + 6] += 0.012
        tkr_rets["BRKX"][ei + 1 : ei + 6] += 0.010
        tkr_rets["LOSR"][ei + 1 : ei + 6] -= 0.010
        tkr_rets["SHRT"][ei + 1 : ei + 6] -= 0.008
    # Huge T+0 same-day jump on ACME at ei=46 proves T+1 entry ignores T+0.
    tkr_rets["ACME"][46] += 0.25

    def _to_px(p0: float, rets: np.ndarray) -> np.ndarray:
        return np.cumprod(np.concatenate([[p0], 1.0 + rets[1:]]))

    spy_px, xlk_px = _to_px(500.0, spy_ret), _to_px(200.0, xlk_ret)
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(spy_px[i]))
            _insert_mark(conn, f"xlk_{i}", "XLK", sess, float(xlk_px[i]), open_px=float(xlk_px[i]))
        for tkr, (p0, _, _, _) in tickers.items():
            px = _to_px(p0, tkr_rets[tkr])
            for i, sess in enumerate(sessions):
                opx = float(px[i - 1]) if i > 0 else float(px[i])
                if tkr == "GAPX" and (i - 1) in event_indices:
                    opx = float(px[i - 1]) * 1.09
                _insert_mark(conn, f"{tkr}_{i}", tkr, sess, float(px[i]), open_px=opx)

        for idx, ei in enumerate(event_indices):
            sess = sessions[ei]
            _insert_signal(conn, f"s_aapl_ec_{idx}", sess, "earnings_call", "AAPL", "long", score=0.80, sector="technology", market_cap=250e9)
            _insert_signal(conn, f"s_aapl_sc_{idx}", sess, "supply_chain", "AAPL", "long", score=0.72, sector="technology", market_cap=250e9)
            _insert_signal(conn, f"s_brkx_{idx}", sess, "govt_contracts", "BRKX", "long", score=0.78, llm_conv=None, sector="financials", market_cap=120e9)
            _insert_signal(conn, f"s_gapx_{idx}", sess, "earnings_call", "GAPX", "long", score=0.70, sector="technology", market_cap=5e9)
            _insert_signal(conn, f"s_losr_{idx}", sess, "supply_chain", "LOSR", "long", score=0.40, llm_conv=0.30, sector="technology", market_cap=15e9)
            _insert_signal(conn, f"s_shrt_{idx}", sess, "commodity_macro", "SHRT", "short", score=0.55, llm_conv=0.75, sector="energy", market_cap=None)
            _insert_signal(conn, f"s_nvda_prev_{idx}", sessions[ei - 2], "earnings_call", "NVDA", "long", score=0.50, llm_conv=0.50, sector="technology", market_cap=50e9)
            _insert_signal(conn, f"s_nvda_cur_{idx}", sess, "supply_chain", "NVDA", "long", score=0.50, llm_conv=0.50, sector="technology", market_cap=50e9)

            reg_json = json.dumps({"overall_regime": "normal", "session": sess}, sort_keys=True)
            conn.execute("INSERT INTO regime_snapshots VALUES (?, 'ep1', 'normal', '16', ?, ?, ?)", (sess, reg_json, _sha(reg_json), f"{sess}T20:00:00Z"))
            _insert_comm(
                conn, "horizon_3m_size_100k", sess,
                [
                    {"ticker": "AAPL", "direction": "long", "confidence": 0.90, "contributing_strategies": ["earnings_call", "supply_chain"], "event_key": f"ev:{sess}:AAPL:earnings_call"},
                    {"ticker": "BRKX", "direction": "long", "confidence": 0.80, "contributing_strategies": ["govt_contracts"], "event_key": f"ev:{sess}:BRKX:govt_contracts"},
                    {"ticker": "GAPX", "direction": "long", "confidence": 0.75, "contributing_strategies": ["earnings_call"], "event_key": f"ev:{sess}:GAPX:earnings_call"},
                ],
                sel_ids=[f"s_aapl_ec_{idx}", f"s_aapl_sc_{idx}", f"s_brkx_{idx}", f"s_gapx_{idx}"],
            )
        # Future second ACME feeder at ei=48 must NOT leak into k=5 co-occurrence at ei=46.
        _insert_signal(conn, "s_acme_t0", sessions[46], "weather_ag", "ACME", "long", score=0.45, llm_conv=None, sector="industrials", market_cap=1.2e9)
        _insert_signal(conn, "s_acme_future", sessions[48], "govt_contracts", "ACME", "long", score=0.45, llm_conv=None, sector="industrials", market_cap=1.2e9)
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
            "Mkt-RF": float(spy_ret[i] - rf[i]), "SMB": float(smb[i]), "HML": float(hml[i]),
            "RMW": float(rmw[i]), "CMA": float(cma[i]), "RF": float(rf[i]),
        }
        for i in range(n)
    }
    return sessions, ff_map


def test_worktree_import_and_package_exports() -> None:
    """Guard against stale editable .pth and confirm locked package re-exports."""
    assert_worktree_import()
    for name in (
        "CAP_TIERS", "DEFAULT_DECISION_THRESHOLDS", "classify_cap_tier",
        "format_audit_json", "format_audit_markdown", "load_daily_ff_factors",
        "run_offline_audit", "write_audit_report", "student_t_critical",
        "summarize_sample", "export_trial_ledger_jsonl",
    ):
        assert hasattr(exp_pkg, name), name
    assert DEFAULT_DECISION_THRESHOLDS["causal_car"] > 0


def test_ast_guard_no_unlocked_imports_and_py310_stdlib_pinned() -> None:
    locked = _locked_import_names(REPO_ROOT / "uv.lock")
    for forbidden in ("scipy", "pydantic", "jinja2", "anthropic", "edgar", "pmxt", "pyarrow", "httpx2", "exceptiongroup"):
        assert forbidden not in locked
    for required in ("numpy", "pandas", "httpx", "yfinance", "exchange_calendars", "tzdata"):
        assert required in locked
    # Static Python 3.10-3.13 intersection excludes 3.11+ additions and 3.11-3.13 removals!
    for excluded in (
        "tomllib", "annotationlib", "compression", "typing_extensions",
        "binhex", "asynchat", "asyncore", "distutils", "imp", "smtpd",
        "aifc", "audioop", "cgi", "cgitb", "chunk", "crypt", "imghdr", "lib2to3",
        "mailcap", "msilib", "nis", "nntplib", "ossaudiodev", "pipes", "sndhdr",
        "spwd", "sunau", "telnetlib", "uu", "xdrlib",
    ):
        assert excluded not in _PY310_STDLIB_MODULES
    assert "wsgiref" in _PY310_STDLIB_MODULES

    base_allowed = _PY310_STDLIB_MODULES | locked | {"tradingagents"}
    test_local_pkgs = {p.name for p in (REPO_ROOT / "tests").iterdir() if p.is_dir() and not p.name.startswith((".", "__"))}
    scripts_allowed = base_allowed | test_local_pkgs

    files = _repo_python_files()
    assert len(files) > 50
    violations: list[str] = []
    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        allowed = scripts_allowed if rel.startswith("scripts/") else base_allowed
        violations.extend(_check_source_imports_and_py310(path.read_text(encoding="utf-8"), rel, allowed))
    assert violations == [], "AST guard violations:\n" + "\n".join(violations)


def test_ast_guard_helper_catches_unlocked_py311_stdlib_and_py312_syntax() -> None:
    allowed = _PY310_STDLIB_MODULES | _locked_import_names(REPO_ROOT / "uv.lock") | {"tradingagents"}
    for bad_src, needle in (
        ("import scipy.stats\n", "scipy"),
        ("import exceptiongroup\n", "exceptiongroup"),
        ("import tomllib\n", "tomllib"),
        ("import binhex\n", "binhex"),
        ("import distutils\n", "distutils"),
        ("import cgi\n", "cgi"),
        ("from annotationlib import get_annotations\n", "annotationlib"),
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


def test_offline_audit_end_to_end_readonly_zero_network_and_unique_ledger_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "generation.sqlite3"
    sessions, ff_map = _build_synthetic_audit_db(db_path)
    before_bytes = db_path.read_bytes()
    deny_live_sockets(monkeypatch)

    ledger_path = tmp_path / "trial_ledger.sqlite3"
    report = run_offline_audit(
        [db_path], horizons=(5, 10), est_window=40, est_gap=3, min_est_obs=20,
        null_draws=200, seed=42, sector_etf_map={"technology": "XLK"},
        daily_ff_factors=None, ledger_path=ledger_path, ledger_label="baseline_audit", git_commit="05cace9c",
    )
    assert db_path.read_bytes() == before_bytes

    required_keys = {"status", "n", "spread", "decision_threshold", "noise_floor", "limiter"}
    for sec_name, sec in report["sections"].items():
        assert required_keys.issubset(sec.keys()), sec_name

    ff_h5 = report["sections"]["causal_car"]["models"]["fama_french"]["5"]
    assert ff_h5["status"] == "unavailable" and ff_h5["limiter"] == "daily_ff_factors_not_provided"
    mkt_h5 = report["sections"]["causal_car"]["models"]["market"]["5"]
    assert mkt_h5["status"] == "ok" and mkt_h5["n"] > 10 and mkt_h5["spread"] > 0.01
    sec_h5 = report["sections"]["causal_car"]["models"]["sector_etf"]["5"]
    assert sec_h5["status"] == "ok" and sec_h5["n"] >= 8

    # T+1 entry check: ACME +25% jump on T+0 ignored.
    weather_row = report["sections"]["track1_breakdown"]["by_feeder"]["5"]["weather_ag"]
    assert weather_row["n"] == 1 and abs(weather_row["mean"]) < 0.05

    # Matched null deterministic with fallback disclosure.
    null_h5 = report["sections"]["matched_random_null"]["by_horizon"]["5"]
    assert null_h5["n_draws"] == 200 and "fallback_count" in null_h5 and "skipped_count" in null_h5

    # Track 1 causal co-occurrence: k=0 has 4 AAPL, k=5 adds 4 NVDA cur + 1 ACME future = 9 (NOT ACME t0).
    co_k0 = report["sections"]["track1_breakdown"]["co_occurrence"]["5"]["k0"]
    co_k5 = report["sections"]["track1_breakdown"]["co_occurrence"]["5"]["k5"]
    assert co_k0["multi_feeder"]["n"] == 4 and co_k5["multi_feeder"]["n"] == 9
    assert set(report["sections"]["track1_breakdown"]["by_cap_tier"]["5"]) == set(CAP_TIERS)
    assert report["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["etf_or_unknown"]["n"] == 4
    assert report["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["micro"]["n"] == 0

    # PM selection spread & rule-only replay.
    pm_h5 = report["sections"]["pm_selection_spread"]["by_horizon"]["5"]
    assert pm_h5["status"] == "ok" and pm_h5["n_paired_sessions"] == 4 and pm_h5["paired_spread"] > 0.02
    replay = report["sections"]["rule_only_replay"]
    assert replay["status"] == "ok" and replay["mean_jaccard_active"] == pytest.approx(1.0)
    assert replay["comparison_basis"] == "recorded_post_policy_vs_replayed_pre_policy"

    # Budget sweep: $5k truncates $1800 BRKX to 0 shares; all tiers reject +9% gap GAPX.
    sweep = report["sections"]["budget_sweep"]
    assert sweep["accounting_basis"] == "overlapping_hold_fixed_capital"
    assert sweep["tiers"]["5k"]["zero_share_truncations"] == 4
    assert sweep["tiers"]["100k"]["zero_share_truncations"] == 0
    for tn in ("5k", "10k", "50k", "100k"):
        assert sweep["tiers"][tn]["open_chase_rejections"] == 4
    assert sweep["tiers"]["5k"]["paired_diff_vs_100k"]["n"] == 4

    # Rapid second append within 1s must produce a unique deterministic trial_id (no SQLite PK collision).
    report2 = run_offline_audit(
        [db_path], horizons=(5, 10), est_window=40, est_gap=3, min_est_obs=20,
        null_draws=20, seed=42, ledger_path=ledger_path, ledger_label="baseline_audit", git_commit="05cace9c",
    )
    t1, t2 = report["ledger_record"]["trial_id"], report2["ledger_record"]["trial_id"]
    assert t1 != t2 and report["config_sha256"][:8] in t1 and report["dataset_fingerprint"][:8] in t1 and "_h5_" in t1
    ledger_summary = read_trial_ledger(ledger_path)
    assert ledger_summary.total_records == 2

    # Strict JSON, Markdown, and atomic export via _common.write_report_files.
    written = write_audit_report(report, tmp_path / "out")
    assert json.loads(written["json"].read_text(encoding="utf-8"))["schema_version"] == 1
    assert "# Offline Diagnostic Audit" in format_audit_markdown(report)
    assert json.loads(format_audit_json(report))["config_sha256"] == report["config_sha256"]

    # Default ff_values_in_percent=True matches ff_values_in_percent=False on 100x-scaled map.
    ff_pct = {s: {k: v * 100.0 for k, v in row.items()} for s, row in ff_map.items()}
    rep_dec = run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=50, seed=0, daily_ff_factors=ff_map, ff_values_in_percent=False, historical_market_caps={sessions[46]: {"SHRT": 150e6}})
    rep_pct = run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=50, seed=0, daily_ff_factors=ff_pct, historical_market_caps={sessions[46]: {"SHRT": 150e6}})
    assert rep_pct["sections"]["causal_car"]["models"]["fama_french"]["5"]["factor_set"] == "ff5"
    assert rep_pct["sections"]["causal_car"]["models"]["fama_french"]["5"]["mean"] == pytest.approx(rep_dec["sections"]["causal_car"]["models"]["fama_french"]["5"]["mean"], abs=1e-12)
    assert rep_pct["config_sha256"] != rep_dec["config_sha256"]
    assert rep_dec["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["micro"]["n"] == 1
    assert rep_dec["sections"]["track1_breakdown"]["by_cap_tier"]["5"]["etf_or_unknown"]["n"] == 3


def test_ken_french_daily_csv_all_five_real_world_quirks(tmp_path: Path) -> None:
    """P0-5: percent default, missing sentinels, preamble prose, blank-line cutoff, latin-1 copyright byte."""
    raw_bytes = (
        b"This file was created by Kenneth R. French \xa9 2025.\n"
        b"Preamble mentioning Mkt-RF, SMB, HML, and RF should NOT hijack header search.\n"
        b"\n"
        b" , Mkt-RF , SMB , HML , RF \n"
        b"20250102,  0.50,  0.10, -0.20,  0.01\n"
        b"20250103, -99.99,  0.05,  0.10,  0.01\n"
        b"20250106,  0.20, -999,   0.05,  0.01\n"
        b"20250107,  0.15,  0.02, -99.990, 0.01\n"
        b"20250108,  0.25,  0.04,  0.03, -999.0\n"
        b"20250109, -0.30,  0.05,  0.10,  0.01\n"
        b"\n"
        b"Equal-Weighted Daily Factors:\n"
        b",Mkt-RF,SMB,HML,RF\n"
        b"20250102,  9.99,  9.99,  9.99,  0.01\n"
        b"\n"
        b"Monthly Factors:\n"
        b",Mkt-RF,SMB,HML,RF\n"
        b"202501, 1.20, 0.30, -0.40, 0.30\n"
    )
    kf_path = tmp_path / "kf_real.csv"
    kf_path.write_bytes(raw_bytes)

    # Default values_in_percent=True on both file path and raw bytes!
    for src in (kf_path, raw_bytes):
        tbl, cols = load_daily_ff_factors(src)
        assert cols == ("mkt_rf", "smb", "hml")
        assert sorted(tbl.keys()) == ["2025-01-02", "2025-01-09"]
        # 0.50% -> 0.005, and NOT overwritten by trailing equal-weighted 9.99%!
        assert tbl["2025-01-02"]["mkt_rf"] == pytest.approx(0.005)
        assert tbl["2025-01-09"]["mkt_rf"] == pytest.approx(-0.003)

    # Decimal mode exact sentinels {-99.99, -999.0} dropped; non-sentinel 0.50 kept unscaled.
    tbl_dec, _ = load_daily_ff_factors(
        {
            "2025-01-02": {"Mkt-RF": 0.005, "SMB": 0.001, "HML": -0.002},
            "2025-01-03": {"Mkt-RF": -99.99, "SMB": 0.001, "HML": 0.0},
            "2025-01-06": {"Mkt-RF": 0.002, "SMB": -999.0, "HML": 0.0},
        },
        values_in_percent=False,
    )
    assert list(tbl_dec.keys()) == ["2025-01-02"]
    assert tbl_dec["2025-01-02"]["mkt_rf"] == pytest.approx(0.005)

    # Sentinel row skip count disclosed in run_offline_audit report.
    db_path = tmp_path / "gen.sqlite3"
    sessions, ff_map = _build_synthetic_audit_db(db_path)
    ff_pct = {s: {k: v * 100.0 for k, v in row.items()} for s, row in ff_map.items()}
    ff_pct[sessions[10]]["SMB"] = -99.99
    ff_pct[sessions[11]]["HML"] = -999.0
    rep = run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, seed=0, daily_ff_factors=ff_pct)
    assert rep["corpus_summary"]["ff_sentinel_rows_skipped"] == 2
    assert rep["sections"]["causal_car"]["models"]["fama_french"]["5"]["sentinel_rows_skipped"] == 2

    # Reject monthly, weekly, invalid calendar dates, and undated market caps.
    monthly_csv = tmp_path / "ff_monthly.csv"
    monthly_csv.write_text("Ken French header\n,Mkt-RF,SMB,HML,RF\n202501,1.2,0.3,-0.4,0.3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="monthly"):
        load_daily_ff_factors(monthly_csv)
    for bad_dates, pat in (
        (["2025-01-31", "2025-02-28", "2025-03-31"], "monthly|low-frequency"),
        (["2025-01-03", "2025-01-10", "2025-01-17", "2025-01-24"], "weekly|low-frequency"),
    ):
        df = pd.DataFrame({"date": bad_dates, "Mkt-RF": [0.1] * len(bad_dates), "SMB": [0.0] * len(bad_dates), "HML": [0.0] * len(bad_dates)})
        with pytest.raises(ValueError, match=pat):
            load_daily_ff_factors(df)
    for bad_d in ("20269999", "2026-02-30"):
        with pytest.raises(ValueError, match="invalid calendar date"):
            load_daily_ff_factors({bad_d: {"Mkt-RF": 0.1, "SMB": 0.0, "HML": 0.0}})
    with pytest.raises(ValueError, match="undated"):
        run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, null_draws=10, historical_market_caps={"AAPL": 3e12})


def test_outage_splits_cash_dividends_and_unsupported_actions(tmp_path: Path) -> None:
    """P0-3 & P0-4: verified splits/dividends adjust cleanly; unverified/outage/unsupported fail closed."""
    sessions = _xnys_sessions(date(2025, 1, 2), 60)
    rng = np.random.default_rng(9)
    spy_ret = rng.normal(0.0003, 0.008, size=len(sessions))
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + spy_ret[1:]]))
    base_px = np.cumprod(np.concatenate([[100.0], 1.0 + spy_ret[1:]]))

    def _run_case(name: str, *, action_type: str, verified: int, ratio: str | None = None, cash: str | None = None, drop_action_day: bool = False, div_drop: float = 0.0, split_div: float = 1.0) -> dict[str, Any]:
        db_path = tmp_path / f"{name}.sqlite3"
        db = GenerationDB(db_path, readonly=False)
        with db.transaction() as conn:
            for i, sess in enumerate(sessions):
                _insert_bench(conn, i, sess, float(spy_px[i]))
                if drop_action_day and i == 45:
                    continue
                raw = float(base_px[i]) / split_div if i >= 45 else float(base_px[i])
                if div_drop > 0.0 and i >= 45:
                    # Ex-div drop on session 45; subsequent returns track SPY from post-div base.
                    if i == 45:
                        raw = float(base_px[44]) * (1.0 + float(spy_ret[45])) - div_drop
                    else:
                        prev_post = float(base_px[44]) * (1.0 + float(spy_ret[45])) - div_drop
                        raw = prev_post * float(np.prod(1.0 + spy_ret[46 : i + 1]))
                _insert_mark(conn, f"m_{i}", "SPLT", sess, raw, open_px=raw, adjusted=0)
            conn.execute(
                "INSERT INTO corporate_actions VALUES ('act_1', 'SPLT', ?, ?, ?, ?, NULL, NULL, 'fix', ?, ?)",
                (sessions[45], action_type, ratio, cash, f"{sessions[45]}T12:00:00Z", verified),
            )
            _insert_signal(conn, "sig_1", sessions[43], "govt_contracts", "SPLT", "long", score=0.8)
            _insert_comm(conn, "horizon_3m_size_100k", sessions[43], [{"ticker": "SPLT", "direction": "long", "confidence": 0.8, "contributing_strategies": ["govt_contracts"]}], sel_ids=["sig_1"])
        db.close()
        return run_offline_audit([db_path], horizons=(5,), est_window=35, est_gap=2, min_est_obs=20, null_draws=20, seed=0)

    # 1. Verified 10:1 split adjusts to ~0 CAR.
    rep_sv = _run_case("split_v1", action_type="split", verified=1, ratio="10", split_div=10.0)
    assert rep_sv["corpus_summary"]["verified_splits_applied"] == 1
    assert rep_sv["corpus_summary"]["unadjusted_action_steps_skipped"] == 0
    assert abs(rep_sv["sections"]["causal_car"]["models"]["market"]["5"]["mean"]) < 1e-9
    assert rep_sv["sections"]["budget_sweep"]["tiers"]["100k"]["split_rejections"] == 0

    # 2. Unverified 10:1 split fails closed.
    rep_su = _run_case("split_v0", action_type="split", verified=0, ratio="10", split_div=10.0)
    assert rep_su["corpus_summary"]["unadjusted_action_steps_skipped"] == 1
    assert rep_su["sections"]["causal_car"]["models"]["market"]["5"]["skipped"].get("unadjusted_corporate_action") == 1
    assert rep_su["sections"]["budget_sweep"]["tiers"]["100k"]["split_rejections"] == 1

    # 3. Unverified 10:1 split on MISSING/OUTAGE session 45 fails closed (never emits -90% CAR!).
    rep_out = _run_case("split_outage", action_type="split", verified=0, ratio="10", split_div=10.0, drop_action_day=True)
    assert rep_out["corpus_summary"]["unadjusted_action_steps_skipped"] >= 1
    assert rep_out["sections"]["causal_car"]["models"]["market"]["5"]["n"] == 0
    assert rep_out["sections"]["causal_car"]["models"]["market"]["5"]["skipped"].get("unadjusted_corporate_action") == 1
    assert rep_out["sections"]["budget_sweep"]["tiers"]["100k"]["split_rejections"] == 1

    # 4. Verified $10 special cash dividend on raw marks adjusts to ~0 CAR (NOT -10%!).
    rep_dv = _run_case("div_v1", action_type="cash_dividend", verified=1, cash="10", div_drop=10.0)
    assert rep_dv["corpus_summary"]["verified_dividends_applied"] == 1
    assert abs(rep_dv["sections"]["causal_car"]["models"]["market"]["5"]["mean"]) < 1e-9
    assert abs(rep_dv["sections"]["budget_sweep"]["tiers"]["100k"]["mean_deployed_return"]) < 0.05

    # 5. Unverified cash_dividend and unsupported spinoff action fail closed.
    for case_name, atype, cash_arg in (("div_v0", "cash_dividend", "10"), ("spinoff_v1", "spinoff", None)):
        rep_bad = _run_case(case_name, action_type=atype, verified=0 if atype == "cash_dividend" else 1, cash=cash_arg)
        assert rep_bad["corpus_summary"]["unadjusted_action_steps_skipped"] == 1
        assert rep_bad["sections"]["causal_car"]["models"]["market"]["5"]["n"] == 0
        assert rep_bad["sections"]["budget_sweep"]["tiers"]["100k"]["split_rejections"] == 1


def test_multi_db_dedup_strict_digest_return_basis_and_atomic_marks(tmp_path: Path) -> None:
    db_v2 = tmp_path / "gen_v2.sqlite3"
    db_v3 = tmp_path / "gen_v3.sqlite3"
    _build_synthetic_audit_db(db_v2, downgrade_to_v2=True)
    _build_synthetic_audit_db(db_v3, downgrade_to_v2=False)
    v2_before = db_v2.read_bytes()

    report = run_offline_audit([db_v2, db_v3], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=50, seed=0)
    assert db_v2.read_bytes() == v2_before
    assert [m["schema_version"] for m in report["databases"]] == [2, 3]
    assert report["corpus_summary"]["duplicate_signals_deduped"] == report["corpus_summary"]["total_unique_signals"]
    assert report["corpus_summary"]["committee_decision_rows"] == 4
    assert report["corpus_summary"]["duplicate_committee_count"] == 4
    assert report["sections"]["causal_car"]["status"] == "ok"

    # Empty payload_sha256 fails closed.
    bad_sha_db = tmp_path / "bad_sha.sqlite3"
    db = GenerationDB(bad_sha_db, readonly=False)
    with db.transaction() as conn:
        _insert_comm(conn, "horizon_3m_size_100k", "2025-02-03", [], sha_override="")
    db.close()
    with pytest.raises(ValueError, match="digest mismatch"):
        run_offline_audit([bad_sha_db], horizons=(5,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)

    # Atomic marks overwrite clears stale open from DB1; return_basis='close' ignored; known ctx preserved.
    db1, db2 = tmp_path / "m1.sqlite3", tmp_path / "m2.sqlite3"
    d1, d2 = GenerationDB(db1, readonly=False), GenerationDB(db2, readonly=False)
    with d1.transaction() as conn:
        _insert_mark(conn, "a1", "AAA", "2025-02-03", 100.0, open_px=100.0, adjusted=0)
        _insert_bench(conn, 0, "2025-02-03", 500.0, basis="close")
        _insert_signal(conn, "s1", "2025-02-03", "earnings_call", "AAA", "long", sector="energy", market_cap=5e9)
    with d2.transaction() as conn:
        _insert_mark(conn, "a2", "AAA", "2025-02-03", 25.0, open_px=None, adjusted=1)
        _insert_signal(conn, "s2", "2025-02-03", "supply_chain", "AAA", "long", sector="unknown", market_cap=None)
    d1.close(); d2.close()
    corpus = load_readonly_corpus([db1, db2])
    assert corpus.closes["AAA"]["2025-02-03"] == 25.0
    assert "2025-02-03" not in corpus.opens.get("AAA", {})
    assert "SPY" not in corpus.closes
    assert corpus.ticker_context_meta[("AAA", "2025-02-03")] == ("mid", "energy")


def test_preserves_zero_confidence_and_explicit_none_conviction(tmp_path: Path) -> None:
    """Valid 0.0 confidence/score preserved; conviction=None falls back to score."""
    db_path = tmp_path / "falsy.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        _insert_signal(
            conn, "s0", "2025-02-03", "earnings_call", "ZERO", "long",
            score=0.7, raw_score=0.0, confidence=0.0, llm_conv=None,
            extra_meta={"llm_analysis": {"conviction": None, "score": 0.8}},
        )
        _insert_comm(conn, "horizon_3m_size_100k", "2025-02-03", [{"ticker": "ZERO", "direction": "long", "confidence": 0.0, "contributing_strategies": ["earnings_call"]}], sel_ids=["s0"])
    db.close()

    corpus = load_readonly_corpus([db_path])
    sig = corpus.signals[0]
    assert sig.raw_signal_score == 0.0 and sig.confidence == 0.0 and sig.llm_conviction == pytest.approx(0.8)
    canon, _ = _canonical_session_recs(corpus.committee_records, {})
    assert canon["2025-02-03"][0].confidence == 0.0


def test_welch_continuous_df_and_small_n_noise_floor() -> None:
    """P1: Welch passes continuous float df (no int floor) and noise floor uses student_t_critical."""
    spread, t_stat, p_val, df = _welch_ttest([0.0, 1.0], [4.0, 4.9])
    assert spread == pytest.approx(-3.95)
    expected_df = (0.4525 ** 2) / (0.25 ** 2 + 0.2025 ** 2)
    assert t_stat is not None and df == pytest.approx(expected_df, rel=1e-12)
    # Exact scipy.stats.ttest_ind([0,1],[4,4.9], equal_var=False).pvalue == 0.028513... (NOT 0.107386!)
    assert p_val == pytest.approx(0.02851303, abs=1e-5)
    nf_3 = _noise_floor_95(1.0, 3)
    assert nf_3 == pytest.approx(student_t_critical(0.05, 2) / np.sqrt(3.0), rel=1e-12)
    assert nf_3 is not None and nf_3 > 2.4  # Not 1.96/sqrt(3) ~= 1.13!


def test_budget_sweep_edge_cases_short_margin_commodity_costs_vol_fallback_overlap(tmp_path: Path) -> None:
    """P1: empty budgets, dynamic diff key, short margin buffer/cap, commodity allowlist, PaperCostModel, partial vol, fallback open-chase, overlapping holds."""
    sessions = _xnys_sessions(date(2025, 1, 2), 65)
    rng = np.random.default_rng(77)
    n = len(sessions)
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + rng.normal(0.0002, 0.006, size=n - 1)]))

    # Build DB exercising:
    # - USO (commodity_macro): disallowed on 5k & 10k, allowed on 50k & 100k.
    # - GLD (commodity_macro): disallowed on 5k, allowed on 10k+.
    # - FALL (open=NULL, next close jumps +12%): must NOT trigger open-chase rejection!
    # - NOVOL (only 2 marks -> 1 return obs): fails closed with volatility_rejections!
    # - SHRT (short on 50k/100k with borrow fee & commissions).
    # - OVER (appears at t0=45 and overlapping t0=47 with primary_h=5 -> second rejected as duplicate_ticker!).
    db_path = tmp_path / "sweep.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(spy_px[i]))
            for tkr, base in (("USO", 70.0), ("GLD", 200.0), ("OVER", 50.0), ("SHRT", 40.0)):
                px = base * (1.0 + 0.001 * ((i % 5) - 2))
                if tkr == "SHRT" and i >= 46:
                    px = base * 0.95
                _insert_mark(conn, f"{tkr}_{i}", tkr, sess, px, open_px=px)
            # FALL has open=NULL on entry session 46 and close jumps +12% from 50 -> 56!
            f_px = 50.0 * (1.0 + 0.001 * ((i % 3) - 1)) if i <= 45 else 56.0
            _insert_mark(conn, f"FALL_{i}", "FALL", sess, f_px, open_px=None if i == 46 else f_px)
        # NOVOL has marks only on sessions 44, 45 (1 return obs < 2) plus exit 50.
        for i in (44, 45, 46, 50):
            _insert_mark(conn, f"NOVOL_{i}", "NOVOL", sessions[i], 30.0, open_px=30.0)

        _insert_signal(conn, "s_shrt", sessions[45], "earnings_call", "SHRT", "short", score=0.8, sector="energy", extra_meta={"borrow_rate": 0.12})
        _insert_comm(
            conn, "horizon_3m_size_100k", sessions[45],
            [
                {"ticker": "USO", "direction": "long", "confidence": 0.8, "contributing_strategies": ["commodity_macro"]},
                {"ticker": "GLD", "direction": "long", "confidence": 0.8, "contributing_strategies": ["commodity_macro"]},
                {"ticker": "FALL", "direction": "long", "confidence": 0.8, "contributing_strategies": ["earnings_call"]},
                {"ticker": "NOVOL", "direction": "long", "confidence": 0.8, "contributing_strategies": ["earnings_call"]},
                {"ticker": "OVER", "direction": "long", "confidence": 0.8, "contributing_strategies": ["supply_chain"]},
                {"ticker": "SHRT", "direction": "short", "confidence": 0.8, "contributing_strategies": ["earnings_call"]},
            ],
        )
        # Overlapping session 47 (exit of session 45 is 50 > 47!): OVER is still held!
        _insert_comm(conn, "horizon_3m_size_100k", sessions[47], [{"ticker": "OVER", "direction": "long", "confidence": 0.8, "contributing_strategies": ["supply_chain"]}])
    db.close()

    # Empty budgets=() never raises IndexError.
    rep_empty = run_offline_audit([db_path], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=())
    assert rep_empty["sections"]["budget_sweep"]["status"] == "unavailable"
    assert rep_empty["sections"]["budget_sweep"]["limiter"] == "no_budgets_specified"

    # Non-100k ref tier uses dynamic paired_diff_vs_10k key and updates Markdown.
    rep_sub = run_offline_audit([db_path], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("5k", "10k"))
    sw_sub = rep_sub["sections"]["budget_sweep"]
    assert sw_sub["reference_tier"] == "10k" and sw_sub["paired_diff_key"] == "paired_diff_vs_10k"
    assert "paired_diff_vs_10k" in sw_sub["tiers"]["5k"] and "paired_diff_vs_100k" not in sw_sub["tiers"]["5k"]
    assert "Diff vs 10k" in format_audit_markdown(rep_sub)

    # Full sweep with commissions + other fees via PaperCostModel.
    zero_cost = PaperCostModel({"slippage_bps": "0", "commission_per_fill": "0", "other_fee_per_fill": "0"})
    high_cost = PaperCostModel({"slippage_bps": "10", "commission_per_fill": "5.00", "other_fee_per_fill": "1.25"})
    rep_zc = run_offline_audit([db_path], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, cost_model=zero_cost)
    rep_hc = run_offline_audit([db_path], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, cost_model=high_cost)

    t5, t10, t50 = rep_hc["sections"]["budget_sweep"]["tiers"]["5k"], rep_hc["sections"]["budget_sweep"]["tiers"]["10k"], rep_hc["sections"]["budget_sweep"]["tiers"]["50k"]
    assert t5["commodity_rejections"] == 2  # Both USO and GLD rejected on 5k
    assert t10["commodity_rejections"] == 1  # USO rejected, GLD allowed on 10k
    assert t50["commodity_rejections"] == 0  # Both allowed on 50k
    assert t50["volatility_rejections"] == 1  # NOVOL rejected (<2 return obs)
    assert t50["open_chase_rejections"] == 0 and t50["entry_price_basis"]["next_close_fallback"] == 1
    # Session 47 OVER rejected as duplicate_ticker because session 45 OVER is still open!
    assert t50["policy_rejections"] >= 1
    assert t50["total_execution_costs"] > rep_zc["sections"]["budget_sweep"]["tiers"]["50k"]["total_execution_costs"]
    assert t50["mean_return"] < rep_zc["sections"]["budget_sweep"]["tiers"]["50k"]["mean_return"]

    # Explicit short sizing test on 50k tier (cash_reserve_pct=0.15 -> $7.5k, margin_cash_buffer_pct=0.20 -> $10k):
    # Case A: 8 longs at $5,000 exact = $40,000 locked -> cash = $10,000 == margin_buffer -> short SHX blocked!
    # (Buggy code using cash_reserve_pct=0.15 would see $2,500 free cash and execute short!)
    # Case B: 7 longs at $5,000 + 1 long at $4,000 = $39,000 locked -> cash = $11,000 -> free_margin = $1,000
    # -> short notional cap = $1,000 / (1.50 - 1.0) = $2,000 (20 shares @ $100, drops to $90 -> +$200 PnL = +0.4%!).
    # (Old buggy code capped notional at free_margin = $1,000 -> 10 shares -> +$100 PnL = +0.2%!)
    def _run_short_margin(tag: str, eighth_conf: float) -> dict[str, Any]:
        s_db = tmp_path / f"short_margin_{tag}.sqlite3"
        sd = GenerationDB(s_db, readonly=False)
        with sd.transaction() as conn:
            for i, sess in enumerate(sessions):
                _insert_bench(conn, i, sess, float(spy_px[i]))
                for k in range(8):
                    # Flat $100 marks (std=0 -> floored to 0.15) so target weight == max_position_pct * conf exact!
                    _insert_mark(conn, f"L{k}_{i}", f"L{k}", sess, 100.0, open_px=100.0)
                spx = 100.0 if i <= 47 else 90.0
                _insert_mark(conn, f"S_{i}", "SHX", sess, spx, open_px=100.0)
            long_recs = [
                {"ticker": f"L{k}", "direction": "long", "confidence": eighth_conf if k == 7 else 1.0,
                 "contributing_strategies": [f"st{k % 5}"], "event_key": f"ek_l{k}"}
                for k in range(8)
            ]
            for k in range(8):
                _insert_signal(conn, f"sl_{k}", sessions[45], f"st{k % 5}", f"L{k}", "long", sector=f"sec{k}")
            _insert_comm(conn, "horizon_3m_size_50k", sessions[45], long_recs)
            _insert_signal(conn, "ss_x", sessions[46], "st0", "SHX", "short", sector="sec_short")
            _insert_comm(conn, "horizon_3m_size_50k", sessions[46], [{"ticker": "SHX", "direction": "short", "confidence": 1.0, "contributing_strategies": ["st0"], "event_key": "ek_s"}])
        sd.close()
        return run_offline_audit([s_db], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("50k",), cost_model=zero_cost)["sections"]["budget_sweep"]["tiers"]["50k"]

    t50_blocked = _run_short_margin("blocked", 1.0)
    assert t50_blocked["executed_trades"] == 8 and t50_blocked["policy_rejections"] >= 1
    t50_levered = _run_short_margin("levered", 0.8)
    assert t50_levered["executed_trades"] == 9
    # Session 45 PnL=0, session 46 PnL = 20 * ($100 - $90) = +$200 -> mean_return = ($200 / $50,000) / 2 = 0.002!
    assert t50_levered["mean_return"] == pytest.approx(200.0 / 50_000.0 / 2.0, rel=1e-9)


def test_audit_logic_selection_rule_replay_degenerate_var_self_bench_cohorts_and_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: strict selected_signal_ids, rule replay fixes, degenerate_variance, self_benchmark, iso_* cohorts, dataset fingerprint."""
    # 1. Strict _signal_is_selected when selected_signal_ids is non-empty.
    sig1 = SignalEvent("sig_1", "2025-02-03", "earnings_call", "AAPL", "long", "long", "e1", 0.8, 0.8, 0.8, 0.8, False, "tech", 1e11, "signal_context", "large", (), (), {})
    sig2 = SignalEvent("sig_2", "2025-02-03", "earnings_call", "AAPL", "long", "long", "e2", 0.8, 0.8, 0.8, 0.8, False, "tech", 1e11, "signal_context", "large", (), (), {})
    rec_strict = CommitteeRecord("horizon_3m_size_100k", "3m", "100k", "2025-02-03", "ep1", "pol1", "selected", ({"ticker": "AAPL", "direction": "long", "contributing_strategies": ["earnings_call"]},), frozenset({"sig_1"}))
    assert _signal_is_selected(sig1, rec_strict) is True
    assert _signal_is_selected(sig2, rec_strict) is False
    rec_legacy = CommitteeRecord("horizon_3m_size_100k", "3m", "100k", "2025-02-03", "ep1", "pol1", "selected", ({"ticker": "AAPL", "direction": "long", "contributing_strategies": ["earnings_call"]},), frozenset())
    assert _signal_is_selected(sig2, rec_legacy) is True

    # 2. _COHORT_RE parses matrix and iso_* cohorts cleanly.
    assert _parse_cohort_id("horizon_6m_size_50k") == {"layout": "matrix", "horizon": "6m", "size_profile": "50k", "role": "matrix"}
    assert _parse_cohort_id("iso_src_earnings_call", fallback_horizon="6m") == {"layout": "isolated", "horizon": "6m", "size_profile": "100k", "role": "src_earnings_call"}
    assert _parse_cohort_id("iso_full_ai_pm") == {"layout": "isolated", "horizon": "3m", "size_profile": "100k", "role": "full_ai_pm"}

    # 3. Rule replay (strips model_deadline_exhausted, includes neutralized, excludes failed rows, passes actual horizon) + self_benchmark + degenerate_variance.
    sessions = _xnys_sessions(date(2025, 1, 2), 65)
    rng = np.random.default_rng(5)
    n = len(sessions)
    spy_ret = rng.normal(0.0003, 0.008, size=n)
    xlk_ret = 1.05 * spy_ret + rng.normal(0.0, 0.003, size=n)
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + spy_ret[1:]]))
    xlk_px = np.cumprod(np.concatenate([[200.0], 1.0 + xlk_ret[1:]]))

    # Exact zero-variance CAR across 2 sessions (WIN & LOSE share identical SPY price path -> exact paired diff 0.0).
    win_px = spy_px.copy()
    lose_px = spy_px.copy()

    db_path = tmp_path / "logic.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(spy_px[i]))
            _insert_mark(conn, f"xlk_{i}", "XLK", sess, float(xlk_px[i]), open_px=float(xlk_px[i]))
            _insert_mark(conn, f"w_{i}", "WIN", sess, float(win_px[i]), open_px=float(win_px[i]))
            _insert_mark(conn, f"l_{i}", "LOSE", sess, float(lose_px[i]), open_px=float(lose_px[i]))
        # Self-benchmark signals on SPY and XLK (placed on session 45 without committee row) must be skipped!
        _insert_signal(conn, "s_spy", sessions[45], "commodity_macro", "SPY", "long", score=0.4)
        _insert_signal(conn, "s_xlk", sessions[45], "earnings_call", "XLK", "long", score=0.4, sector="technology")
        for idx, ei in enumerate((42, 50)):
            sess = sessions[ei]
            # Multi-feeder WIN (2 feeders) with model_deadline_exhausted metadata on feeder 1!
            _insert_signal(conn, f"sw1_{idx}", sess, "earnings_call", "WIN", "long", score=0.80, extra_meta={"analysis_failure_reason": "model_deadline_exhausted", "non_actionable_reason": "model_sample_incomplete"})
            _insert_signal(conn, f"sw2_{idx}", sess, "supply_chain", "WIN", "long", score=0.75)
            # Single-feeder LOSE (identical CAR=0.0 across both sessions -> zero variance!).
            _insert_signal(conn, f"sl_{idx}", sess, "govt_contracts", "LOSE", "long", score=0.35, llm_conv=None)
            _insert_comm(conn, "horizon_30d_size_100k", sess, [{"ticker": "WIN", "direction": "long", "confidence": 0.9, "contributing_strategies": ["earnings_call", "supply_chain"]}], sel_ids=[f"sw1_{idx}", f"sw2_{idx}"])
        # LLM-neutralized signal at session 54 (raw_direction='long', direction='neutral') + iso_push_formula 6m + failed committee row.
        _insert_signal(conn, "s_neut", sessions[54], "earnings_call", "WIN", "neutral", score=0.85, raw_direction="long", llm_conv=0.2)
        _insert_comm(conn, "iso_push_formula", sessions[54], [{"ticker": "WIN", "direction": "long", "confidence": 0.85, "contributing_strategies": ["earnings_call"]}], sel_ids=["s_neut"], horizon="6m")
        _insert_comm(conn, "horizon_6m_size_100k", sessions[56], [], sel_ids=[], status="failed")
    db.close()

    seen_horizons: list[str] = []
    orig_synth = PortfolioCommittee.synthesize_horizon

    def _spy_synth(self: PortfolioCommittee, horizon: str, *args: Any, **kwargs: Any) -> Any:
        seen_horizons.append(horizon)
        return orig_synth(self, horizon, *args, **kwargs)

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _spy_synth)
    rep = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=20, seed=0, sector_etf_map={"technology": "XLK"})

    assert rep["sections"]["causal_car"]["models"]["market"]["3"]["skipped"].get("self_benchmark") == 1
    assert rep["sections"]["causal_car"]["models"]["sector_etf"]["3"]["skipped"].get("self_benchmark") == 2
    assert rep["sections"]["pm_selection_spread"]["by_horizon"]["3"]["status"] == "degenerate_variance"
    assert rep["sections"]["pm_selection_spread"]["by_horizon"]["3"]["limiter"] == "degenerate_variance"
    # Direct constant non-zero co-occurrence check (exact zero variance across n>=2 multi & single).
    from tradingagents.strategies.experiments.offline_audit import _track1_section
    from tradingagents.strategies.experiments._common import ReturnGrid
    const_sigs = [
        SignalEvent("c1", sessions[42], "earnings_call", "A", "long", "long", "e1", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("c2", sessions[42], "supply_chain", "A", "long", "long", "e2", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("c3", sessions[50], "earnings_call", "A", "long", "long", "e3", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("c4", sessions[50], "supply_chain", "A", "long", "long", "e4", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("c5", sessions[42], "govt_contracts", "B", "long", "long", "e5", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("c6", sessions[50], "govt_contracts", "B", "long", "long", "e6", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
    ]
    const_grid = ReturnGrid(tuple(sessions), {s: i for i, s in enumerate(sessions)}, {}, set(), 0, 0, 0, 0)
    const_t1 = _track1_section(
        const_sigs, horizons=(3,),
        market_signed={3: {"c1": 0.05, "c2": 0.05, "c3": 0.05, "c4": 0.05, "c5": 0.01, "c6": 0.01}},
        primary_car={"status": "ok", "n": 6, "limiter": "none"},
        grid=const_grid, null_draws=10, seed=0, threshold=0.005, co_threshold=0.005,
    )
    assert const_t1["co_occurrence"]["3"]["k0"]["status"] == "degenerate_variance"
    assert const_t1["co_occurrence"]["3"]["k0"]["limiter"] == "degenerate_variance"

    replay = rep["sections"]["rule_only_replay"]
    assert replay["status"] == "ok" and replay["mean_jaccard_active"] == pytest.approx(1.0)
    assert replay["neutralized_signals_included"] == 1
    assert replay["failed_committee_rows_excluded"] == 1
    assert replay["both_abstained_sessions"] == 0
    assert replay["horizons_replayed"] == ["30d", "6m"]
    assert "30d" in seen_horizons and "6m" in seen_horizons
    assert rep["corpus_summary"]["cohorts"]["iso_push_formula"] == {"layout": "isolated", "horizon": "6m", "size_profile": "100k", "role": "push_formula"}

    # 4. dataset_fingerprint changes on ff_table, external_prices, and historical_market_caps.
    base_fp = rep["dataset_fingerprint"]
    rep_ext = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=10, external_prices={"QQQ": {sessions[0]: 400.0}})
    rep_cap = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=10, historical_market_caps={sessions[42]: {"WIN": 9e9}})
    rep_ff = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=10, daily_ff_factors={sessions[0]: {"Mkt-RF": 0.1, "SMB": 0.0, "HML": 0.0}, sessions[1]: {"Mkt-RF": 0.2, "SMB": 0.0, "HML": 0.0}})
    assert len({base_fp, rep_ext["dataset_fingerprint"], rep_cap["dataset_fingerprint"], rep_ff["dataset_fingerprint"]}) == 4


def test_r2_ff_dataframe_int64_yyyymmdd_and_duplicate_dates() -> None:
    import io

    df_date = pd.read_csv(io.StringIO("date,Mkt-RF,SMB,HML,RF\n20250102,0.5,0.1,-0.2,0.01\n20250103,-0.2,0.0,0.1,0.01\n"))
    assert df_date["date"].dtype == np.int64
    tbl, cols = load_daily_ff_factors(df_date)
    assert cols == ("mkt_rf", "smb", "hml")
    assert sorted(tbl) == ["2025-01-02", "2025-01-03"]
    assert tbl["2025-01-02"]["mkt_rf"] == pytest.approx(0.005)

    df_ymd = pd.read_csv(io.StringIO("YYYYMMDD,Mkt-RF,SMB,HML,RF\n20250102,0.4,0.1,-0.1,0.01\n"))
    tbl_y, _ = load_daily_ff_factors(df_ymd)
    assert tbl_y["2025-01-02"]["mkt_rf"] == pytest.approx(0.004)

    # Duplicate dates rejected fail-closed across CSV bytes, DataFrame, and Mapping.
    dup_csv = b",Mkt-RF,SMB,HML,RF\n20250102,0.5,0.1,-0.2,0.01\n20250102,0.9,0.1,-0.2,0.01\n"
    with pytest.raises(ValueError, match="duplicate"):
        load_daily_ff_factors(dup_csv)
    dup_df = pd.DataFrame({"date": [20250102, 20250102], "Mkt-RF": [0.5, 0.5], "SMB": [0.0, 0.0], "HML": [0.0, 0.0]})
    with pytest.raises(ValueError, match="duplicate"):
        load_daily_ff_factors(dup_df)
    with pytest.raises(ValueError, match="duplicate"):
        load_daily_ff_factors({
            "20250102": {"Mkt-RF": 0.5, "SMB": 0.0, "HML": 0.0},
            "2025-01-02": {"Mkt-RF": 0.5, "SMB": 0.0, "HML": 0.0},
        })


def test_r2_llm_failed_journal_only_replay_horizons_validation_and_research_hold(tmp_path: Path) -> None:
    sessions = _xnys_sessions(date(2025, 1, 2), 60)
    rng = np.random.default_rng(19)
    n = len(sessions)
    spy_ret = rng.normal(0.0002, 0.007, size=n)
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + spy_ret[1:]]))
    aaa_ret = spy_ret.copy(); aaa_ret[43:48] += 0.01
    bbb_ret = spy_ret.copy(); bbb_ret[45:50] -= 0.01
    aaa_px = np.cumprod(np.concatenate([[100.0], 1.0 + aaa_ret[1:]]))
    bbb_px = np.cumprod(np.concatenate([[100.0], 1.0 + bbb_ret[1:]]))

    db_path = tmp_path / "r2_replay_hold.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(spy_px[i]))
            _insert_mark(conn, f"a_{i}", "AAA", sess, float(aaa_px[i]), open_px=float(aaa_px[i]))
            _insert_mark(conn, f"b_{i}", "BBB", sess, float(bbb_px[i]), open_px=float(bbb_px[i]))
        # Bug #2: production LLM-failed signals have journal_only=True + _LLM_NON_ACTIONABLE reason.
        _insert_signal(
            conn, "s_llm_inc", sessions[42], "earnings_call", "AAA", "long",
            score=0.85, journal_only=True,
            extra_meta={"analysis_status": "failed", "analysis_failure_reason": "model_deadline_exhausted", "non_actionable_reason": "model_sample_incomplete"},
        )
        _insert_signal(
            conn, "s_llm_req", sessions[42], "supply_chain", "AAA", "long",
            score=0.80, journal_only=True,
            extra_meta={"analysis_status": "failed", "analysis_failure_reason": "timeout", "non_actionable_reason": "required_analysis_failed"},
        )
        # Non-LLM journal_only signal MUST stay excluded from rule-only replay!
        _insert_signal(
            conn, "s_non_llm", sessions[42], "govt_contracts", "BBB", "long",
            score=0.95, journal_only=True,
            extra_meta={"non_actionable_reason": "missing_reference_bar"},
        )
        _insert_comm(conn, "horizon_3m_size_100k", sessions[42], [], sel_ids=[], status="abstained")

        # Bug #11: 1 selected session + 1 research_hold session + 1 custom degraded non-decision session.
        _insert_signal(conn, "s_sel", sessions[44], "govt_contracts", "AAA", "long", score=0.85)
        _insert_comm(
            conn, "horizon_3m_size_100k", sessions[44],
            [{"ticker": "AAA", "direction": "long", "confidence": 0.85, "contributing_strategies": ["govt_contracts"]}],
            sel_ids=["s_sel"], status="selected",
        )
        _insert_signal(conn, "s_hold", sessions[45], "govt_contracts", "BBB", "long", score=0.85)
        _insert_comm(conn, "horizon_3m_size_100k", sessions[45], [], sel_ids=[], status="research_hold", degraded=True)
        _insert_signal(conn, "s_deg", sessions[46], "govt_contracts", "BBB", "long", score=0.85)
        _insert_comm(conn, "horizon_3m_size_100k", sessions[46], [], sel_ids=[], status="stale_data", degraded=True)
    db.close()

    # Bug #10: reject bool, non-int, and duplicate horizons.
    for bad_h in ((True,), (False,), (np.bool_(True),), (5.5,), (5, 10, 10)):
        with pytest.raises(ValueError, match="horizons"):
            run_offline_audit([db_path], horizons=bad_h, est_window=30, est_gap=2, min_est_obs=15, null_draws=10)  # type: ignore[arg-type]

    rep = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=20, seed=0)
    # Bug #2 assertions: AAA replayed on session 42 (not both_abstained!), BBB non-LLM stayed excluded!
    replay = rep["sections"]["rule_only_replay"]
    assert replay["replayed_sessions"] >= 2
    assert replay["both_abstained_sessions"] == 0
    assert replay["replayed_total_picks"] == 2  # AAA on sess 42 + AAA on sess 44 (BBB excluded!)
    assert replay["research_hold_rows_excluded"] == 1
    assert replay["degraded_non_decision_rows_excluded"] == 1

    # Bug #11 assertions: research_hold & degraded non-decision sessions NOT miscounted as PM rejections!
    pm_h3 = rep["sections"]["pm_selection_spread"]["by_horizon"]["3"]
    assert pm_h3["selected"]["n"] == 1
    assert pm_h3["rejected"]["n"] == 0
    assert pm_h3["research_hold_rows_excluded"] == 1
    assert pm_h3["degraded_non_decision_rows_excluded"] == 1
    assert pm_h3["excluded_committee_rows"] == 2

    # All-research_hold DB discloses held limiter.
    hold_db = tmp_path / "all_hold.sqlite3"
    hd = GenerationDB(hold_db, readonly=False)
    with hd.transaction() as conn:
        _insert_comm(conn, "horizon_3m_size_100k", sessions[45], [], sel_ids=[], status="research_hold")
    hd.close()
    rep_hold = run_offline_audit([hold_db], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
    assert rep_hold["sections"]["pm_selection_spread"]["limiter"] == "all_committee_decisions_failed_or_held"


def test_r2_config_sha_margin_and_content_dataset_fingerprint(tmp_path: Path) -> None:
    import shutil

    db_base = tmp_path / "fp.sqlite3"
    sessions, _ = _build_synthetic_audit_db(db_base)
    kw: dict[str, Any] = dict(horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, seed=0)

    # margin_requirement alters config_sha256.
    r1 = run_offline_audit([db_base], cost_model=PaperCostModel({"margin_requirement": "1.50"}), **kw)
    r1_repeat = run_offline_audit([db_base], cost_model=PaperCostModel({"margin_requirement": "1.50"}), **kw)
    r2 = run_offline_audit([db_base], cost_model=PaperCostModel({"margin_requirement": "2.00"}), **kw)
    assert r1["config_sha256"] == r1_repeat["config_sha256"]
    assert r1["dataset_fingerprint"] == r1_repeat["dataset_fingerprint"]
    assert r1["config_sha256"] != r2["config_sha256"]
    assert r1["parameters"]["margin_requirement"] == 1.5 and r2["parameters"]["margin_requirement"] == 2.0

    # Add a corporate action baseline to mutate ratio/verified.
    with closing(sqlite3.connect(db_base)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO corporate_actions VALUES ('ca1', 'AAPL', ?, 'split', '2', NULL, NULL, NULL, 'yf', ?, 0)",
                (sessions[5], f"{sessions[5]}T12:00:00Z"),
            )
    base_fp = run_offline_audit([db_base], **kw)["dataset_fingerprint"]

    def _mutated_fp(tag: str, sql_fn: Any) -> str:
        sub = tmp_path / tag
        sub.mkdir()
        copy_p = sub / "fp.sqlite3"  # Same basename so only content differs!
        shutil.copy2(db_base, copy_p)
        with closing(sqlite3.connect(copy_p)) as c:
            with c:
                sql_fn(c)
        return run_offline_audit([copy_p], **kw)["dataset_fingerprint"]

    fps = {
        "base": base_fp,
        "mark_close": _mutated_fp("m_close", lambda c: c.execute("UPDATE marks SET close='50' WHERE ticker='AAPL' AND session=?", (sessions[10],))),
        "mark_open": _mutated_fp("m_open", lambda c: c.execute("UPDATE marks SET open='51' WHERE ticker='AAPL' AND session=?", (sessions[10],))),
        "mark_adj": _mutated_fp("m_adj", lambda c: c.execute("UPDATE marks SET adjusted=0 WHERE ticker='AAPL' AND session=?", (sessions[10],))),
        "ca_ratio": _mutated_fp("ca_ratio", lambda c: c.execute("UPDATE corporate_actions SET ratio='3' WHERE action_id='ca1'")),
        "ca_verified": _mutated_fp("ca_ver", lambda c: c.execute("UPDATE corporate_actions SET verified=1 WHERE action_id='ca1'")),
        "bench": _mutated_fp("bench", lambda c: c.execute("UPDATE benchmark_observations SET close='555.0' WHERE session=?", (sessions[10],))),
        "regime": _mutated_fp("regime", lambda c: c.execute("UPDATE regime_snapshots SET payload_json=? WHERE session=?", (json.dumps({"overall_regime": "high_vol"}), sessions[46]))),
        "signal_ctx": _mutated_fp("sig_ctx", lambda c: c.execute("UPDATE signals SET direction='short' WHERE signal_id='s_acme_t0'")),
    }
    alt_comm = json.dumps({"status": {"status": "abstained"}, "recommendations": [], "policy_decisions": []}, sort_keys=True)
    fps["committee"] = _mutated_fp(
        "comm",
        lambda c: c.execute(
            "UPDATE committee_decisions SET payload_json=?, payload_sha256=? WHERE session=?",
            (alt_comm, _sha(alt_comm), sessions[46]),
        ),
    )
    assert len(set(fps.values())) == len(fps), fps


def test_r2_dividend_not_slipped_and_borrow_rate_precedence(tmp_path: Path) -> None:
    sessions = _xnys_sessions(date(2025, 1, 2), 60)
    db_path = tmp_path / "div_slip.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
            # Flat $100 until session 47, then $50 ex-div with verified $50 cash dividend (0% total return).
            px = 100.0 if i < 47 else 50.0
            _insert_mark(conn, f"d_{i}", "DIVX", sess, px, open_px=px, adjusted=0)
            _insert_mark(conn, f"s_{i}", "SHRX", sess, 100.0, open_px=100.0, adjusted=1)
        conn.execute(
            "INSERT INTO corporate_actions VALUES ('div50', 'DIVX', ?, 'cash_dividend', NULL, '50', NULL, NULL, 'yf', ?, 1)",
            (sessions[47], f"{sessions[47]}T12:00:00Z"),
        )
        _insert_signal(conn, "sd", sessions[45], "govt_contracts", "DIVX", "long", score=1.0)
        _insert_comm(
            conn, "horizon_3m_size_100k", sessions[45],
            [{"ticker": "DIVX", "direction": "long", "confidence": 1.0, "contributing_strategies": ["govt_contracts"]}],
            sel_ids=["sd"],
        )
    db.close()

    cm = PaperCostModel({"slippage_bps": "10", "commission_per_fill": "0", "other_fee_per_fill": "0"})
    rep = run_offline_audit([db_path], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("100k",), cost_model=cm)
    t100 = rep["sections"]["budget_sweep"]["tiers"]["100k"]
    assert t100["executed_trades"] == 1
    # 100k tier, max_position_pct=0.08, conf=1.0 -> target=$8000, entry fill=$100.10 -> qty=79 shares.
    # Entry slip = 79 * $0.10 = $7.90; exit slip on $50 shares ONLY = 79 * $0.05 = $3.95 -> total=$11.85 (NOT $15.80!).
    assert t100["total_execution_costs"] == pytest.approx(11.85, abs=1e-9)
    assert t100["mean_return"] == pytest.approx(-11.85 / 100_000.0, rel=1e-9)

    # Short side also charges exit slippage strictly on $50 closing shares, NOT $50 dividend.
    short_div_db = tmp_path / "div_slip_short.sqlite3"
    sdb = GenerationDB(short_div_db, readonly=False)
    with sdb.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
            px = 100.0 if i < 47 else 50.0
            _insert_mark(conn, f"d_{i}", "DIVX", sess, px, open_px=px, adjusted=0)
        conn.execute(
            "INSERT INTO corporate_actions VALUES ('div50s', 'DIVX', ?, 'cash_dividend', NULL, '50', NULL, NULL, 'yf', ?, 1)",
            (sessions[47], f"{sessions[47]}T12:00:00Z"),
        )
        _insert_signal(conn, "sds", sessions[45], "govt_contracts", "DIVX", "short", score=1.0)
        _insert_comm(
            conn, "horizon_3m_size_100k", sessions[45],
            [{"ticker": "DIVX", "direction": "short", "confidence": 1.0, "contributing_strategies": ["govt_contracts"]}],
            sel_ids=["sds"],
        )
    sdb.close()
    rep_s = run_offline_audit([short_div_db], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("100k",), cost_model=cm)
    ts100 = rep_s["sections"]["budget_sweep"]["tiers"]["100k"]
    # 100k max_short_position_pct=0.05 -> target=$5000, short entry fill=$99.90 -> qty=50 shares;
    # slip = 50 * ($0.10 + $0.05) = $7.50 (NOT 50 * $0.20 = $10.00!).
    assert ts100["total_execution_costs"] == pytest.approx(7.50, abs=1e-9)
    assert ts100["mean_return"] == pytest.approx(-7.50 / 100_000.0, rel=1e-9)

    # Borrow rate precedence: annual_borrow_rate takes priority over borrow_rate (single & multi-signal, incl. 0.0).
    def _run_borrow(tag: str, sigs: list[dict[str, Any]]) -> float:
        bp = tmp_path / f"borrow_{tag}.sqlite3"
        bd = GenerationDB(bp, readonly=False)
        with bd.transaction() as conn:
            for i, sess in enumerate(sessions):
                _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
                _insert_mark(conn, f"s_{i}", "SHRX", sess, 100.0, open_px=100.0, adjusted=1)
            for idx, meta in enumerate(sigs):
                _insert_signal(conn, f"ss_{idx}", sessions[45], f"st{idx}", "SHRX", "short", score=0.8, extra_meta=meta)
            _insert_comm(
                conn, "horizon_3m_size_100k", sessions[45],
                [{"ticker": "SHRX", "direction": "short", "confidence": 0.8, "contributing_strategies": ["st0"]}],
            )
        bd.close()
        zero_slip = PaperCostModel({"slippage_bps": "0", "commission_per_fill": "0", "other_fee_per_fill": "0"})
        r = run_offline_audit([bp], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("100k",), cost_model=zero_slip, short_borrow_rate=0.01)
        return float(r["sections"]["budget_sweep"]["tiers"]["100k"]["total_execution_costs"])

    cost_high = _run_borrow("ann_wins", [{"annual_borrow_rate": 0.25, "borrow_rate": 0.05}])
    cost_only_ann = _run_borrow("only_ann", [{"annual_borrow_rate": 0.25}])
    cost_only_low = _run_borrow("only_low", [{"borrow_rate": 0.05}])
    cost_multi = _run_borrow("multi", [{"annual_borrow_rate": 0.25}, {"borrow_rate": 0.05}])
    cost_zero_ann = _run_borrow("zero_ann", [{"annual_borrow_rate": 0.0, "borrow_rate": 0.25}])
    assert cost_high == pytest.approx(cost_only_ann) and cost_high > cost_only_low * 3.0
    assert cost_multi == pytest.approx(cost_only_ann)
    assert cost_zero_ann == 0.0


def test_r2_isolated_cohorts_not_unioned_in_rule_replay(tmp_path: Path) -> None:
    sessions = _xnys_sessions(date(2025, 1, 2), 60)
    rng = np.random.default_rng(31)
    spy_px = np.cumprod(np.concatenate([[500.0], 1.0 + rng.normal(0.0002, 0.006, size=len(sessions) - 1)]))
    db_path = tmp_path / "iso.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(spy_px[i]))
            for tkr in ("RULE", "ALTX", "ALTY"):
                _insert_mark(conn, f"{tkr}_{i}", tkr, sess, 100.0 + 0.05 * i, open_px=100.0 + 0.05 * i)
        # Rule replay picks RULE (strong 2-feeder signal), not ALTX/ALTY.
        _insert_signal(conn, "sr1", sessions[45], "earnings_call", "RULE", "long", score=0.90)
        _insert_signal(conn, "sr2", sessions[45], "supply_chain", "RULE", "long", score=0.85)
        # Non-comparable isolated cohorts that pick RULE (would falsely inflate Jaccard if unioned!).
        _insert_comm(conn, "iso_src_earnings_call", sessions[45], [{"ticker": "RULE", "direction": "long", "confidence": 0.9, "contributing_strategies": ["earnings_call"]}])
        _insert_comm(conn, "iso_src_supply_chain", sessions[45], [{"ticker": "RULE", "direction": "long", "confidence": 0.85, "contributing_strategies": ["supply_chain"]}])
        _insert_comm(conn, "iso_rule_baseline", sessions[45], [{"ticker": "RULE", "direction": "long", "confidence": 0.9, "contributing_strategies": ["earnings_call", "supply_chain"]}])
        # Comparable full-source cohorts picking disjoint ALTX vs matching RULE (must NOT be unioned together!).
        _insert_comm(conn, "iso_full_ai_pm", sessions[45], [{"ticker": "ALTX", "direction": "long", "confidence": 0.8, "contributing_strategies": ["earnings_call"]}])
        _insert_comm(conn, "iso_push_formula", sessions[45], [{"ticker": "RULE", "direction": "long", "confidence": 0.9, "contributing_strategies": ["earnings_call", "supply_chain"]}])
    db.close()

    rep = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=10, seed=0)
    replay = rep["sections"]["rule_only_replay"]
    assert replay["scope_mode"] == "session_horizon_cohort_isolated"
    assert replay["isolated_non_comparable_rows_excluded"] == 3
    assert replay["isolated_cohorts_compared"] == ["iso_full_ai_pm", "iso_push_formula"]
    assert replay["n_scopes_total"] == 2
    # iso_full_ai_pm Jaccard = 0.0 ({ALTX} vs {RULE}); iso_push_formula Jaccard = 1.0 ({RULE} vs {RULE}) -> mean 0.5!
    assert replay["mean_jaccard_active"] == pytest.approx(0.5)

    # DB containing ONLY iso_src_* and iso_rule_baseline fails closed as unavailable.
    only_nc = tmp_path / "iso_nc.sqlite3"
    nd = GenerationDB(only_nc, readonly=False)
    with nd.transaction() as conn:
        _insert_comm(conn, "iso_src_earnings_call", sessions[45], [{"ticker": "RULE", "direction": "long"}])
        _insert_comm(conn, "iso_rule_baseline", sessions[45], [{"ticker": "RULE", "direction": "long"}])
    nd.close()
    rep_nc = run_offline_audit([only_nc], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
    assert rep_nc["sections"]["rule_only_replay"]["status"] == "unavailable"
    assert rep_nc["sections"]["rule_only_replay"]["limiter"] == "no_comparable_full_source_cohorts"
    assert rep_nc["sections"]["rule_only_replay"]["isolated_non_comparable_rows_excluded"] == 2


# ---------------------------------------------------------------------------
# Round 3 regression tests (#82 Bugs #3, #7, #10, #11, Materials #1, #2, #3)
# ---------------------------------------------------------------------------


def test_r3_uv_lock_marker_filtering_excludes_version_and_platform_gated_deps(tmp_path: Path) -> None:
    synth_lock = tmp_path / "uv.lock"
    synth_lock.write_text(
        'version = 1\n\n'
        '[[package]]\nname = "eventedge"\nversion = "0.4.0"\n'
        'dependencies = [\n'
        '    { name = "py310-only", marker = "python_full_version < \'3.11\'" },\n'
        '    { name = "win-only", marker = "sys_platform == \'win32\'" },\n'
        '    { name = "win-sq-only", marker = \'sys_platform == "win32"\' },\n'
        '    { name = "win-sq-res" },\n'
        '    { name = "split-pkg", version = "1.0", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version < \'3.11\'" },\n'
        '    { name = "split-pkg", version = "2.0", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version >= \'3.11\'" },\n'
        '    { name = "always-dep" },\n'
        ']\n\n'
        '[[package]]\nname = "py310-only"\nversion = "1.0"\n'
        'dependencies = [{ name = "py310-trans" }]\n\n'
        '[[package]]\nname = "py310-trans"\nversion = "1.0"\n\n'
        '[[package]]\nname = "win-only"\nversion = "1.0"\n\n'
        '[[package]]\nname = "win-sq-only"\nversion = "1.0"\n\n'
        '[[package]]\nname = "win-sq-res"\nversion = "1.0"\nresolution-markers = [\'sys_platform == "win32"\']\n\n'
        '[[package]]\nname = "split-pkg"\nversion = "1.0"\nresolution-markers = ["python_full_version < \'3.11\'"]\n\n'
        '[[package]]\nname = "split-pkg"\nversion = "2.0"\nresolution-markers = ["python_full_version >= \'3.11\'"]\n\n'
        '[[package]]\nname = "always-dep"\nversion = "1.0"\n',
        encoding="utf-8",
    )
    allowed = _locked_import_names(synth_lock)
    assert {"eventedge", "tradingagents", "split_pkg", "always_dep"} == allowed
    for gated in ("py310_only", "py310_trans", "win_only", "win_sq_only", "win_sq_res"):
        assert gated not in allowed


def test_r3_isolated_pm_spread_and_canonical_session_recs_tiebreak(tmp_path: Path) -> None:
    sessions = _xnys_sessions(date(2025, 1, 2), 68)
    rng = np.random.default_rng(71)
    n = len(sessions)
    spy_ret = rng.normal(0.0003, 0.007, size=n)
    aapl_ret = spy_ret.copy()
    push_ret = spy_ret.copy()
    losr_ret = spy_ret.copy()
    corn_ret = spy_ret.copy()
    for ei in (44, 52):
        aapl_ret[ei + 1 : ei + 4] += 0.015 if ei == 44 else 0.025
        push_ret[ei + 1 : ei + 4] += 0.001
        losr_ret[ei + 1 : ei + 4] -= 0.012
        corn_ret[ei + 1 : ei + 4] -= 0.010

    def _px(r: np.ndarray) -> np.ndarray:
        return np.cumprod(np.concatenate([[100.0], 1.0 + r[1:]]))

    db_path = tmp_path / "iso_8cohort.sqlite3"
    db = GenerationDB(db_path, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(_px(spy_ret)[i] * 5.0))
            for tkr, arr in (("AAPL", _px(aapl_ret)), ("PUSH", _px(push_ret)), ("LOSR", _px(losr_ret)), ("CORN", _px(corn_ret))):
                _insert_mark(conn, f"{tkr}_{i}", tkr, sess, float(arr[i]), open_px=float(arr[i]))
        for idx, ei in enumerate((44, 52)):
            sess = sessions[ei]
            _insert_signal(conn, f"sa_{idx}", sess, "earnings_call", "AAPL", "long", score=0.90)
            _insert_signal(conn, f"sp_{idx}", sess, "supply_chain", "PUSH", "long", score=0.75)
            _insert_signal(conn, f"sl_{idx}", sess, "govt_contracts", "LOSR", "long", score=0.50)
            _insert_signal(conn, f"sc_{idx}", sess, "weather_ag", "CORN", "long", score=0.45)
            _insert_comm(conn, "iso_full_ai_pm", sess, [{"ticker": "AAPL", "direction": "long", "confidence": 0.9}], sel_ids=[f"sa_{idx}"])
            _insert_comm(conn, "iso_push_formula", sess, [{"ticker": "PUSH", "direction": "long", "confidence": 0.8}, {"ticker": "LOSR", "direction": "long", "confidence": 0.7}], sel_ids=[f"sp_{idx}"])
            _insert_comm(conn, "iso_rule_baseline", sess, [{"ticker": "LOSR", "direction": "long", "confidence": 0.8}, {"ticker": "CORN", "direction": "long", "confidence": 0.7}], sel_ids=[f"sl_{idx}"])
            # Alphabetically last AND more recommendations than iso_full_ai_pm — must NOT beat iso_full_ai_pm!
            _insert_comm(conn, "iso_src_weather_ag", sess, [{"ticker": "CORN", "direction": "long", "confidence": 0.8}, {"ticker": "LOSR", "direction": "long", "confidence": 0.7}, {"ticker": "PUSH", "direction": "long", "confidence": 0.6}], sel_ids=[f"sc_{idx}"])
    db.close()

    rep = run_offline_audit([db_path], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=20, seed=0)
    pm = rep["sections"]["pm_selection_spread"]["by_horizon"]["3"]
    assert pm["status"] == "ok"
    assert pm["isolated_cohorts_compared"] == ["iso_full_ai_pm"]
    assert pm["isolated_non_comparable_rows_excluded"] == 6
    assert pm["selected"]["n"] == 2 and pm["rejected"]["n"] == 6
    assert pm["n_paired_sessions"] == 2 and pm["paired_spread"] > 0.03

    # _canonical_session_recs strict preference: iso_full_ai_pm > iso_push_formula > iso_rule_baseline > iso_src_*.
    corpus = load_readonly_corpus([db_path])
    canon_all, src = _canonical_session_recs(corpus.committee_records, {})
    assert src == "recorded_committee_decisions"
    assert [(r.ticker, r.direction) for r in canon_all[sessions[44]]] == [("AAPL", "long")]

    no_ai = [r for r in corpus.committee_records if r.cohort_id != "iso_full_ai_pm"]
    assert [(r.ticker, r.direction) for r in _canonical_session_recs(no_ai, {})[0][sessions[44]]][0] == ("PUSH", "long")

    no_push = [r for r in no_ai if r.cohort_id != "iso_push_formula"]
    assert [(r.ticker, r.direction) for r in _canonical_session_recs(no_push, {})[0][sessions[44]]][0] == ("LOSR", "long")

    only_src = [r for r in no_push if r.cohort_id != "iso_rule_baseline"]
    assert [(r.ticker, r.direction) for r in _canonical_session_recs(only_src, {})[0][sessions[44]]][0] == ("CORN", "long")

    # Non-list string/null tags in committee recommendations never crash or split into characters.
    bad_tag_rec = CommitteeRecord(
        "iso_full_ai_pm", "3m", "100k", "2025-03-03", "ep1", "pol1", "selected",
        ({"ticker": "AAPL", "direction": "long", "contributing_strategies": "earnings_call", "strategy_tags": "earnings_call", "risk_tags": None},),
        frozenset(),
    )
    parsed_bt, _ = _canonical_session_recs([bad_tag_rec], {})
    assert parsed_bt["2025-03-03"][0].contributing_strategies == []
    assert parsed_bt["2025-03-03"][0].strategy_tags == ()
    assert parsed_bt["2025-03-03"][0].risk_tags == ()

    # Only iso_push_formula (no iso_full_ai_pm) evaluates iso_push_formula while excluding rule_baseline & iso_src_*.
    push_only = tmp_path / "iso_pm_push.sqlite3"
    pd_db = GenerationDB(push_only, readonly=False)
    with pd_db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, float(_px(spy_ret)[i] * 5.0))
            for tkr, arr in (("PUSH", _px(push_ret)), ("LOSR", _px(losr_ret)), ("CORN", _px(corn_ret))):
                _insert_mark(conn, f"{tkr}_{i}", tkr, sess, float(arr[i]), open_px=float(arr[i]))
        _insert_signal(conn, "sp0", sessions[44], "supply_chain", "PUSH", "long", score=0.8)
        _insert_signal(conn, "sl0", sessions[44], "govt_contracts", "LOSR", "long", score=0.5)
        _insert_signal(conn, "sc0", sessions[44], "weather_ag", "CORN", "long", score=0.4)
        _insert_comm(conn, "iso_push_formula", sessions[44], [{"ticker": "PUSH", "direction": "long"}], sel_ids=["sp0"])
        _insert_comm(conn, "iso_rule_baseline", sessions[44], [{"ticker": "LOSR", "direction": "long"}], sel_ids=["sl0"])
        _insert_comm(conn, "iso_src_weather_ag", sessions[44], [{"ticker": "CORN", "direction": "long"}], sel_ids=["sc0"])
    pd_db.close()
    rep_push = run_offline_audit([push_only], horizons=(3,), est_window=30, est_gap=2, min_est_obs=15, null_draws=10, seed=0)
    pm_push = rep_push["sections"]["pm_selection_spread"]["by_horizon"]["3"]
    assert pm_push["isolated_cohorts_compared"] == ["iso_push_formula"]
    assert pm_push["isolated_non_comparable_rows_excluded"] == 2
    assert pm_push["selected"]["n"] == 1 and pm_push["rejected"]["n"] == 2

    # Only iso_src_* and iso_rule_baseline -> pm_selection_spread fails closed as unavailable.
    only_nc = tmp_path / "iso_pm_nc.sqlite3"
    nd = GenerationDB(only_nc, readonly=False)
    with nd.transaction() as conn:
        _insert_comm(conn, "iso_src_weather_ag", sessions[44], [{"ticker": "CORN", "direction": "long"}])
        _insert_comm(conn, "iso_rule_baseline", sessions[44], [{"ticker": "LOSR", "direction": "long"}])
    nd.close()
    rep_nc = run_offline_audit([only_nc], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
    assert rep_nc["sections"]["pm_selection_spread"]["status"] == "unavailable"
    assert rep_nc["sections"]["pm_selection_spread"]["limiter"] == "no_comparable_full_source_cohorts"


def test_r3_welch_extreme_scale_track1_hypot_ff_dup_aliases_and_materials(tmp_path: Path) -> None:
    from tradingagents.strategies.experiments._common import ReturnGrid
    from tradingagents.strategies.experiments.offline_audit import _track1_section

    # P2 #7: _welch_ttest scaling at 1e±90 (no 4th-power overflow/underflow) and asymmetric tiny variance.
    base_sp, base_t, base_p, base_df = _welch_ttest([1.0, 2.0], [3.0, 4.0])
    assert base_t is not None and base_p is not None and base_df is not None
    for factor in (1e90, 1e-90, 1e200, 1e-200):
        sp, t_v, p_v, df_v = _welch_ttest([1.0 * factor, 2.0 * factor], [3.0 * factor, 4.0 * factor])
        assert sp == pytest.approx(base_sp * factor, rel=1e-12)
        assert t_v == pytest.approx(base_t, rel=1e-12)
        assert p_v == pytest.approx(base_p, rel=1e-12)
        assert df_v == pytest.approx(base_df, rel=1e-12)
    sp_asym, t_asym, p_asym, df_asym = _welch_ttest([0.0, 1e-200], [1.0, 1.0])
    assert sp_asym == pytest.approx(-1.0) and t_asym is not None and math.isfinite(t_asym) and df_asym == pytest.approx(1.0) and p_asym is not None

    # P2 #7: _track1_section with ±1e200 CARs uses math.hypot without OverflowError.
    sessions = _xnys_sessions(date(2025, 1, 2), 60)
    huge_sigs = [
        SignalEvent("h1", sessions[10], "earnings_call", "A", "long", "long", "e1", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("h2", sessions[10], "supply_chain", "A", "long", "long", "e2", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("h3", sessions[12], "earnings_call", "A", "long", "long", "e3", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("h4", sessions[12], "supply_chain", "A", "long", "long", "e4", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("h5", sessions[10], "govt_contracts", "B", "long", "long", "e5", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
        SignalEvent("h6", sessions[12], "govt_contracts", "B", "long", "long", "e6", 0.8, 0.8, 0.8, None, False, "tech", 1e10, "signal_context", "large", (), (), {}),
    ]
    huge_grid = ReturnGrid(tuple(sessions), {s: i for i, s in enumerate(sessions)}, {}, set(), 0, 0, 0, 0)
    t1_huge = _track1_section(
        huge_sigs, horizons=(3,),
        market_signed={3: {"h1": 1e200, "h2": 1e200, "h3": -1e200, "h4": -1e200, "h5": 2e200, "h6": -2e200}},
        primary_car={"status": "ok", "n": 6, "limiter": "none"},
        grid=huge_grid, null_draws=10, seed=0, threshold=0.005, co_threshold=0.005,
    )
    co_k0 = t1_huge["co_occurrence"]["3"]["k0"]
    assert co_k0["status"] == "ok" and co_k0["noise_floor"] is not None and math.isfinite(co_k0["noise_floor"])
    json.dumps(t1_huge, allow_nan=False)

    # P2 #10: duplicate canonical FF factor aliases and non-unique DataFrame column names rejected.
    with pytest.raises(ValueError, match="duplicate canonical FF factor"):
        load_daily_ff_factors(pd.DataFrame({"date": [20250102], "Mkt-RF": [0.5], "mkt_rf": [9.9], "SMB": [0.1], "HML": [-0.1]}))
    with pytest.raises(ValueError, match="duplicate canonical FF factor"):
        load_daily_ff_factors({"2025-01-02": {"Mkt-RF": -99.99, "mktrf": 0.5, "SMB": 0.1, "HML": -0.1}})
    dup_cols_df = pd.DataFrame([[20250102, 0.5, 9.9, 0.1, -0.1]], columns=["date", "Mkt-RF", "Mkt-RF", "SMB", "HML"])
    with pytest.raises(ValueError, match="duplicate column names"):
        load_daily_ff_factors(dup_cols_df)
    dup_date_df = pd.DataFrame({"date": [20250102], "session": [20250102], "Mkt-RF": [0.5], "SMB": [0.1], "HML": [-0.1]})
    with pytest.raises(ValueError, match="duplicate date columns"):
        load_daily_ff_factors(dup_date_df)

    # Materials #1 & #2: thresholds in config_sha256, np.int64 coercion, non_actionable_reason excluded from PM rejections.
    db_path = tmp_path / "mat.sqlite3"
    s_list, _ = _build_synthetic_audit_db(db_path)
    # Add a journal_only=False signal with non_actionable_reason on session 46 -> must NOT inflate PM rejected count!
    rep_before = run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, seed=0)
    rej_before = rep_before["sections"]["pm_selection_spread"]["by_horizon"]["5"]["rejected"]["n"]

    rep_thr = run_offline_audit(
        [db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, seed=0,
        decision_thresholds={"causal_car": 0.5},
    )
    assert rep_thr["config_sha256"] != rep_before["config_sha256"]

    ledger_np = tmp_path / "np_int64.sqlite3"
    rep_np = run_offline_audit(
        [db_path], horizons=(np.int64(5),), est_window=np.int64(40), est_gap=np.int64(3),  # type: ignore[arg-type]
        min_est_obs=np.int64(20), null_draws=np.int64(10), seed=np.int64(0), ledger_path=ledger_np,  # type: ignore[arg-type]
    )
    assert rep_np["config_sha256"] == rep_before["config_sha256"]
    assert read_trial_ledger(ledger_np).total_records == 1

    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            _insert_signal(
                conn, "s_non_act", s_list[46], "weather_ag", "LOSR", "long",
                score=0.6, journal_only=False, extra_meta={"non_actionable_reason": "missing_reference_bar"},
            )
    rep_after = run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, seed=0)
    assert rep_after["sections"]["pm_selection_spread"]["by_horizon"]["5"]["rejected"]["n"] == rej_before

    # Material #3: extreme annual_borrow_rate / short_borrow_rate / fill fee fail closed with ValueError (no DecimalException).
    with pytest.raises(ValueError, match="short_borrow_rate"):
        run_offline_audit([db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10, short_borrow_rate=1e30)
    with pytest.raises(ValueError, match="fill fee"):
        run_offline_audit(
            [db_path], horizons=(5,), est_window=40, est_gap=3, min_est_obs=20, null_draws=10,
            cost_model=PaperCostModel({"commission_per_fill": "1e30"}),
        )

    borrow_db = tmp_path / "bad_borrow.sqlite3"
    bd = GenerationDB(borrow_db, readonly=False)
    with bd.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
            _insert_mark(conn, f"s_{i}", "SHRX", sess, 100.0, open_px=100.0, adjusted=1)
        _insert_signal(conn, "ss_huge", sessions[45], "earnings_call", "SHRX", "short", score=0.8, extra_meta={"annual_borrow_rate": 1e30})
        _insert_comm(conn, "horizon_3m_size_100k", sessions[45], [{"ticker": "SHRX", "direction": "short", "confidence": 0.8, "contributing_strategies": ["earnings_call"]}])
    bd.close()
    with pytest.raises(ValueError, match="annual_borrow_rate"):
        run_offline_audit([borrow_db], horizons=(5,), est_window=30, est_gap=2, min_est_obs=10, null_draws=10, budgets=("100k",))


# ---------------------------------------------------------------------------
# Round 4 regression tests (#99 Bugs #2-#6 + #97 Bug #10 cross-process parity)
# ---------------------------------------------------------------------------


def test_r4_isolated_canonical_abstain_fail_rule_replay_limiter_seed_slippage_np_bool_and_trial_id(
    tmp_path: Path,
) -> None:
    assert_worktree_import()
    sessions = _xnys_sessions(date(2025, 1, 2), 70)

    # P1 #2: isolated _canonical_session_recs ranks ALL arms first — never splices lower/single-source arms!
    iso_db = tmp_path / "iso_abstain_fail.sqlite3"
    db = GenerationDB(iso_db, readonly=False)
    with db.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
            aapl_px = 110.0 if i >= 47 else 100.0
            corn_px = 50.0 if i >= 55 else 100.0
            losr_px = 50.0 if i >= 61 else 100.0
            _insert_mark(conn, f"a_{i}", "AAPL", sess, aapl_px, open_px=aapl_px)
            _insert_mark(conn, f"c_{i}", "CORN", sess, corn_px, open_px=corn_px)
            _insert_mark(conn, f"l_{i}", "LOSR", sess, losr_px, open_px=losr_px)
        _insert_signal(conn, "sa", sessions[44], "earnings_call", "AAPL", "long", score=0.9)
        _insert_signal(conn, "sc", sessions[52], "weather_ag", "CORN", "long", score=0.6)
        _insert_signal(conn, "sl", sessions[58], "govt_contracts", "LOSR", "long", score=0.6)
        _insert_signal(conn, "sh", sessions[60], "supply_chain", "LOSR", "long", score=0.6)
        _insert_signal(conn, "sd", sessions[62], "weather_ag", "CORN", "long", score=0.6)

        _insert_comm(conn, "iso_full_ai_pm", sessions[44], [{"ticker": "AAPL", "direction": "long", "confidence": 0.9}], sel_ids=["sa"])
        _insert_comm(conn, "iso_src_weather_ag", sessions[44], [{"ticker": "CORN", "direction": "long", "confidence": 0.8}])

        _insert_comm(conn, "iso_full_ai_pm", sessions[52], [], sel_ids=[], status="abstained")
        _insert_comm(conn, "iso_src_weather_ag", sessions[52], [{"ticker": "CORN", "direction": "long", "confidence": 0.8}], sel_ids=["sc"])

        _insert_comm(conn, "iso_full_ai_pm", sessions[58], [], sel_ids=[], status="failed")
        _insert_comm(conn, "iso_rule_baseline", sessions[58], [{"ticker": "LOSR", "direction": "long", "confidence": 0.8}], sel_ids=["sl"])

        _insert_comm(conn, "iso_full_ai_pm", sessions[60], [], sel_ids=[], status="research_hold")
        _insert_comm(conn, "iso_push_formula", sessions[60], [{"ticker": "LOSR", "direction": "long", "confidence": 0.8}], sel_ids=["sh"])

        _insert_comm(conn, "iso_full_ai_pm", sessions[62], [], sel_ids=[], status="stale_data", degraded=True)
        _insert_comm(conn, "iso_src_weather_ag", sessions[62], [{"ticker": "CORN", "direction": "long", "confidence": 0.8}], sel_ids=["sd"])
    db.close()

    corpus = load_readonly_corpus([iso_db])
    canon, src = _canonical_session_recs(corpus.committee_records, {})
    assert src == "recorded_committee_decisions"
    assert sorted(canon.keys()) == [sessions[44], sessions[52]]
    assert [(r.ticker, r.direction) for r in canon[sessions[44]]] == [("AAPL", "long")]
    assert canon[sessions[52]] == []

    rep_iso = run_offline_audit(
        [iso_db], horizons=(3,), est_window=20, est_gap=2, min_est_obs=10,
        null_draws=10, seed=0, budgets=("100k",), cost_model=PaperCostModel({"slippage_bps": "0"}),
    )
    t100 = rep_iso["sections"]["budget_sweep"]["tiers"]["100k"]
    assert rep_iso["sections"]["budget_sweep"]["recommendation_source"] == "recorded_committee_decisions"
    assert t100["n_sessions"] == 2
    assert t100["executed_trades"] == 1
    assert t100["mean_return"] is not None and t100["mean_return"] > 0.0
    assert t100["mean_deployed_return"] == pytest.approx(0.10, abs=1e-6)

    # All-abstained canonical arm stays recorded_committee_decisions (cash); all-failed falls back explicitly.
    only_abs = [r for r in corpus.committee_records if r.session == sessions[52]]
    c_abs, s_abs = _canonical_session_recs(only_abs, {})
    assert s_abs == "recorded_committee_decisions" and c_abs == {sessions[52]: []}
    only_fail = [r for r in corpus.committee_records if r.session == sessions[58]]
    c_fail, s_fail = _canonical_session_recs(only_fail, {})
    assert s_fail == "rule_replay_fallback" and c_fail == {}

    # P2 #3: _rule_replay_section matches _pm_spread_section limiter during LLM outage.
    for status_pair, expected_lim in (
        (("failed", "failed"), "all_committee_decisions_failed"),
        (("degraded", "research_hold"), "all_committee_decisions_failed_or_held"),
    ):
        outage_db = tmp_path / f"outage_{status_pair[0]}.sqlite3"
        odb = GenerationDB(outage_db, readonly=False)
        with odb.transaction() as conn:
            _insert_comm(conn, "iso_full_ai_pm", sessions[44], [], status=status_pair[0])
            _insert_comm(conn, "iso_push_formula", sessions[44], [], status=status_pair[1])
            _insert_comm(conn, "iso_rule_baseline", sessions[44], [{"ticker": "AAPL", "direction": "long"}])
            _insert_comm(conn, "iso_src_govt_contracts", sessions[44], [{"ticker": "CORN", "direction": "long"}])
        odb.close()
        rep_out = run_offline_audit([outage_db], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
        assert rep_out["sections"]["pm_selection_spread"]["limiter"] == expected_lim
        assert rep_out["sections"]["rule_only_replay"]["limiter"] == expected_lim

    # P2 #4: negative seed rejected in run_offline_audit.
    with pytest.raises(ValueError, match="seed must be >= 0"):
        run_offline_audit([iso_db], horizons=(3,), est_window=20, est_gap=2, min_est_obs=10, null_draws=10, seed=-10)

    # P2 #5: slippage_bps >= 10_000 rejected (both kwarg and cost_model).
    for bad_slip in (10_000.0, 20_000.0):
        with pytest.raises(ValueError, match="slippage_bps"):
            run_offline_audit([iso_db], horizons=(3,), est_window=20, est_gap=2, min_est_obs=10, null_draws=10, slippage_bps=bad_slip)
    for bad_cm_slip in ("10000", "20000"):
        with pytest.raises(ValueError, match="slippage_bps"):
            run_offline_audit(
                [iso_db], horizons=(3,), est_window=20, est_gap=2, min_est_obs=10, null_draws=10,
                cost_model=PaperCostModel({"slippage_bps": bad_cm_slip}),
            )

    # P2 #6: np.bool_ rejected in FF factor loading, confidence, and market caps (reusing _common._parse_text_float).
    with pytest.raises(ValueError, match="non-finite FF factor"):
        load_daily_ff_factors({"2025-01-02": {"Mkt-RF": np.bool_(True), "SMB": np.bool_(False), "HML": np.bool_(False)}})  # type: ignore[dict-item]
    bool_conf_rec = CommitteeRecord(
        "iso_full_ai_pm", "3m", "100k", sessions[44], "ep1", "pol1", "selected",
        ({"ticker": "AAPL", "direction": "long", "confidence": np.bool_(True)},),
        frozenset(),
    )
    parsed_bc, _ = _canonical_session_recs([bool_conf_rec], {})
    assert parsed_bc[sessions[44]][0].confidence == pytest.approx(0.5)

    # Cross-process unique trial_id parity even when two subprocesses freeze identical UTC timestamp.
    shared_ledger = tmp_path / "xproc_ledger.sqlite3"
    snippet = (
        "import datetime as dt, sys\n"
        "from tests.conftest import assert_worktree_import\n"
        "import tradingagents.strategies.experiments.offline_audit as oa\n"
        "assert_worktree_import(oa)\n"
        "class _FixedDT(dt.datetime):\n"
        "    @classmethod\n"
        "    def now(cls, tz=None):\n"
        "        return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)\n"
        "oa.datetime = _FixedDT\n"
        "rep = oa.run_offline_audit([sys.argv[1]], horizons=(3,), est_window=20, est_gap=2, "
        "min_est_obs=10, null_draws=10, seed=0, budgets=('100k',), ledger_path=sys.argv[2])\n"
        "print(rep['ledger_record']['trial_id'])\n"
    )
    tids: list[str] = []
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, "-c", snippet, str(iso_db), str(shared_ledger)],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        )
        tids.append(proc.stdout.strip())
    assert len(set(tids)) == 2
    assert all(t.startswith("audit_causal_car_h3_") for t in tids)
    assert read_trial_ledger(shared_ledger).total_records == 2


# ---------------------------------------------------------------------------
# Round 5 regression tests (#113 P2 #1 & #5)
# ---------------------------------------------------------------------------


def test_r5_canonical_isolated_corpus_pinning_and_non_comparable_limiter(tmp_path: Path) -> None:
    assert_worktree_import()

    # P2 #1a: missing session on pinned iso_full_ai_pm NEVER splices iso_rule_baseline.
    partial_recs = [
        CommitteeRecord(
            "iso_full_ai_pm", "3m", "100k", "2025-03-03", "ep1", "pol1", "selected",
            ({"ticker": "AAPL", "direction": "long", "confidence": 0.9},), frozenset(),
        ),
        CommitteeRecord(
            "iso_rule_baseline", "3m", "100k", "2025-03-03", "ep1", "pol1", "selected",
            ({"ticker": "LOSR", "direction": "long", "confidence": 0.8},), frozenset(),
        ),
        CommitteeRecord(
            "iso_rule_baseline", "3m", "100k", "2025-03-04", "ep1", "pol1", "selected",
            ({"ticker": "LOSR", "direction": "long", "confidence": 0.8},), frozenset(),
        ),
    ]
    canon_partial, src_partial = _canonical_session_recs(partial_recs, {})
    assert src_partial == "recorded_committee_decisions"
    assert sorted(canon_partial.keys()) == ["2025-03-03"]
    assert [(r.ticker, r.direction) for r in canon_partial["2025-03-03"]] == [("AAPL", "long")]

    # P2 #1b: tied-rank iso_src_* arms pin ONE cohort_id corpus-wide (no splicing on abstain/fail/omit).
    src_recs = [
        CommitteeRecord(
            "iso_src_weather_ag", "3m", "100k", "2025-03-03", "ep1", "pol1", "selected",
            ({"ticker": "CORN", "direction": "long", "confidence": 0.8},), frozenset(),
        ),
        CommitteeRecord(
            "iso_src_weather_ag", "3m", "100k", "2025-03-04", "ep1", "pol1", "abstained",
            (), frozenset(),
        ),
        CommitteeRecord(
            "iso_src_weather_ag", "3m", "100k", "2025-03-05", "ep1", "pol1", "failed",
            (), frozenset(),
        ),
        *(
            CommitteeRecord(
                "iso_src_govt_contracts", "3m", "100k", d, "ep1", "pol1", "selected",
                ({"ticker": "LMT", "direction": "long", "confidence": 0.9},), frozenset(),
            )
            for d in ("2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06")
        ),
    ]
    canon_src, src_mode = _canonical_session_recs(src_recs, {})
    assert src_mode == "recorded_committee_decisions"
    assert sorted(canon_src.keys()) == ["2025-03-03", "2025-03-04"]
    assert [(r.ticker, r.direction) for r in canon_src["2025-03-03"]] == [("CORN", "long")]
    assert canon_src["2025-03-04"] == []

    # P2 #1c: same-arm multi-epoch tie still prefers non-degraded / richer record for the pinned cohort_id.
    multi_epoch = [
        CommitteeRecord("iso_full_ai_pm", "3m", "100k", "2025-03-03", "ep1", "pol1", "failed", (), frozenset()),
        CommitteeRecord(
            "iso_full_ai_pm", "3m", "100k", "2025-03-03", "ep2", "pol1", "selected",
            ({"ticker": "AAPL", "direction": "long", "confidence": 0.9},), frozenset(),
        ),
        CommitteeRecord(
            "iso_rule_baseline", "3m", "100k", "2025-03-03", "ep1", "pol1", "selected",
            ({"ticker": "LOSR", "direction": "long", "confidence": 0.8}, {"ticker": "X", "direction": "long", "confidence": 0.8}),
            frozenset(),
        ),
    ]
    canon_me, _ = _canonical_session_recs(multi_epoch, {})
    assert [(r.ticker, r.direction) for r in canon_me["2025-03-03"]] == [("AAPL", "long")]

    # End-to-end budget_sweep with omitted day on iso_full_ai_pm never trades crashing iso_rule_baseline.
    sessions = _xnys_sessions(date(2025, 1, 2), 62)
    sweep_db = tmp_path / "iso_partial_sweep.sqlite3"
    sdb = GenerationDB(sweep_db, readonly=False)
    with sdb.transaction() as conn:
        for i, sess in enumerate(sessions):
            _insert_bench(conn, i, sess, 500.0 + 0.1 * i)
            aapl_px = 110.0 if i >= 47 else 100.0
            losr_px = 50.0 if i >= 55 else 100.0
            _insert_mark(conn, f"a_{i}", "AAPL", sess, aapl_px, open_px=aapl_px)
            _insert_mark(conn, f"l_{i}", "LOSR", sess, losr_px, open_px=losr_px)
        _insert_signal(conn, "sa", sessions[44], "earnings_call", "AAPL", "long", score=0.9)
        _insert_signal(conn, "sl", sessions[52], "govt_contracts", "LOSR", "long", score=0.6)
        _insert_comm(conn, "iso_full_ai_pm", sessions[44], [{"ticker": "AAPL", "direction": "long", "confidence": 0.9}], sel_ids=["sa"])
        _insert_comm(conn, "iso_rule_baseline", sessions[44], [{"ticker": "LOSR", "direction": "long", "confidence": 0.8}])
        _insert_comm(conn, "iso_rule_baseline", sessions[52], [{"ticker": "LOSR", "direction": "long", "confidence": 0.8}], sel_ids=["sl"])
    sdb.close()
    rep_sw = run_offline_audit(
        [sweep_db], horizons=(3,), est_window=20, est_gap=2, min_est_obs=10,
        null_draws=10, seed=0, budgets=("100k",), cost_model=PaperCostModel({"slippage_bps": "0"}),
    )
    t100 = rep_sw["sections"]["budget_sweep"]["tiers"]["100k"]
    assert t100["n_sessions"] == 1 and t100["executed_trades"] == 1
    assert t100["mean_deployed_return"] == pytest.approx(0.10, abs=1e-6)

    # P2 #5: failed / held / degraded non-comparable isolated rows report no_comparable_full_source_cohorts.
    for tag, rows in (
        ("fail", [("iso_rule_baseline", "selected"), ("iso_src_weather_ag", "failed")]),
        ("hold_deg", [("iso_rule_baseline", "research_hold"), ("iso_src_weather_ag", "degraded")]),
    ):
        nc_db = tmp_path / f"iso_nc_{tag}.sqlite3"
        ndb = GenerationDB(nc_db, readonly=False)
        with ndb.transaction() as conn:
            for cid, st in rows:
                recs = [{"ticker": "AAPL", "direction": "long"}] if st == "selected" else []
                _insert_comm(conn, cid, sessions[44], recs, status=st)
        ndb.close()
        rep_nc = run_offline_audit([nc_db], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
        for sec_name in ("pm_selection_spread", "rule_only_replay"):
            sec = rep_nc["sections"][sec_name]
            assert sec["status"] == "unavailable"
            assert sec["limiter"] == "no_comparable_full_source_cohorts", (tag, sec_name, sec)
            assert sec["isolated_non_comparable_rows_excluded"] == 2
            assert sec["failed_committee_rows_excluded"] == 0
            assert sec["research_hold_rows_excluded"] == 0
            assert sec["degraded_non_decision_rows_excluded"] == 0

    # Non-comparable research_hold must NOT turn a comparable-cohort all-failed outage into failed_or_held.
    mix_db = tmp_path / "iso_comp_fail_nc_hold.sqlite3"
    mdb = GenerationDB(mix_db, readonly=False)
    with mdb.transaction() as conn:
        _insert_comm(conn, "iso_full_ai_pm", sessions[44], [], status="failed")
        _insert_comm(conn, "iso_push_formula", sessions[44], [], status="failed")
        _insert_comm(conn, "iso_src_weather_ag", sessions[44], [], status="research_hold")
        _insert_comm(conn, "iso_rule_baseline", sessions[44], [{"ticker": "AAPL", "direction": "long"}])
    mdb.close()
    rep_mix = run_offline_audit([mix_db], horizons=(3,), est_window=10, est_gap=2, min_est_obs=3, null_draws=10)
    for sec_name in ("pm_selection_spread", "rule_only_replay"):
        sec = rep_mix["sections"][sec_name]
        assert sec["limiter"] == "all_committee_decisions_failed", (sec_name, sec)
        assert sec["research_hold_rows_excluded"] == 0
