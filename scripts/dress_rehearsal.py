#!/usr/bin/env python3
"""Isolated 2-session pre-cutover dress rehearsal (zero writes to live state).

Copies ``config/`` and ``.env`` into a temporary git repo, runs two consecutive
completed XNYS sessions plus an idempotent replay of the second session in fresh
cold subprocesses, and checks ``outcome == "clean"``, T+1 ``fills``, replay DB
immutability (including WAL sidecar), ``PRAGMA quick_check``, read-only
``audit``, and unchanged live ``manifest.json`` / active ``generation.sqlite3``
(+ ``-wal``) SHA-256 checksums.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from datetime import date, datetime, time as dtime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_SCRIPT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_REPO_ROOT))

from tradingagents.cli import SECRET_ENV_ALLOWLIST
from tradingagents.strategies.http_client import strip_url_query
from tradingagents.strategies.orchestration.trading_calendar import (
    is_session,
    latest_completed_session,
    previous_session,
)

_ET = ZoneInfo("America/New_York")
_CACHE_ENV_KEYS = (
    "EVENTEDGE_YFINANCE_CACHE_DIR",
    "EVENTEDGE_SOURCE_CACHE_DIR",
    "EVENTEDGE_NOAA_CACHE_DIR",
)
_SESSION_RUNNER = """
import sys
repo_root, sess, acq_utc, use_llm = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
if acq_utc:
    from tradingagents.strategies.data_sources import (
        cftc_source, drought_monitor_source, enrichment_source, evidence,
        finra_query, noaa_yearly_source, usaspending_source, usda_source,
    )
    for mod in (evidence, cftc_source, drought_monitor_source, usda_source, usaspending_source):
        mod.current_session_date = lambda _s=sess: _s
    for mod in (evidence, cftc_source, drought_monitor_source, usda_source, enrichment_source, finra_query):
        mod.acquisition_time = lambda _t=acq_utc: _t
    noaa_yearly_source.current_vintage_date = lambda _s=sess: _s
from tradingagents.cli import main
argv = ["run", "--repo-root", repo_root, "--date", sess]
if not use_llm:
    argv.append("--no-llm")
raise SystemExit(main(argv))
""".strip()


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _db_hashes(db_path: Path) -> tuple[str | None, str | None]:
    return (_sha256(db_path), _sha256(Path(f"{db_path}-wal")))


def _snapshot_live_hashes(repo_root: Path) -> dict[str, str | None]:
    manifest = repo_root / "data" / "generations" / "manifest.json"
    hashes: dict[str, str | None] = {str(manifest): _sha256(manifest)}
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        for row in data.get("generations", ()):
            if isinstance(row, dict) and row.get("status") == "active" and row.get("state_dir"):
                raw_dir = Path(str(row["state_dir"]))
                state_dir = raw_dir if raw_dir.is_absolute() else (repo_root / raw_dir)
                db_path = state_dir / "generation.sqlite3"
                wal_path = Path(f"{db_path}-wal")
                hashes[str(db_path)] = _sha256(db_path)
                hashes[str(wal_path)] = _sha256(wal_path)
    return hashes


def _resolve_sessions(raw: str | None) -> tuple[str, str]:
    if raw is None:
        s2 = latest_completed_session()
        s1 = previous_session(s2)
        return s1.isoformat(), s2.isoformat()
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) != 2:
        raise ValueError("--sessions must be two comma-separated YYYY-MM-DD dates")
    s1, s2 = date.fromisoformat(parts[0]), date.fromisoformat(parts[1])
    if not (is_session(s1) and is_session(s2)) or previous_session(s2) != s1:
        raise ValueError(f"--sessions must be two consecutive ascending XNYS trading dates, got {raw!r}")
    return s1.isoformat(), s2.isoformat()


def _parse_clock_et(raw: str) -> tuple[int, int] | None:
    text = raw.strip().lower()
    if text in {"none", "off", ""}:
        return None
    parts = text.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"--clock-et must be HH:MM or 'none', got {raw!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"--clock-et out of range: {raw!r}")
    return hh, mm


def _clean_env(work: Path) -> dict[str, str]:
    drop = set(SECRET_ENV_ALLOWLIST) | set(_CACHE_ENV_KEYS) | {"PYTHONHOME", "PYTHONPATH"}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = str(_SCRIPT_REPO_ROOT)
    env["TMPDIR"] = str(work / "tmp")
    env["EVENTEDGE_YFINANCE_CACHE_DIR"] = str(work / "yf-cache")
    (work / "tmp").mkdir(mode=0o700, exist_ok=True)
    (work / "yf-cache").mkdir(mode=0o700, exist_ok=True)
    return env


def _git_init_repo(work_repo: Path) -> None:
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "DressRehearsal",
        "GIT_AUTHOR_EMAIL": "rehearsal@local",
        "GIT_COMMITTER_NAME": "DressRehearsal",
        "GIT_COMMITTER_EMAIL": "rehearsal@local",
    })
    for cmd in (
        ["git", "init", "-q", str(work_repo)],
        ["git", "-C", str(work_repo), "add", "config"],
        ["git", "-C", str(work_repo), "commit", "-q", "-m", "rehearsal snapshot"],
    ):
        subprocess.run(cmd, check=True, env=git_env, capture_output=True, text=True, timeout=30)


def _call_proc(run_proc: Any, cmd: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> Any:
    try:
        return run_proc(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return SimpleNamespace(returncode=124, stdout="", stderr=f"timed out after {timeout}s")


_REQUIRED_AUDIT_KEYS = (
    "schema_version",
    "generated_at",
    "config_sha256",
    "dataset_fingerprint",
    "pre_registered_thresholds",
    "parameters",
    "databases",
    "corpus_summary",
    "sections",
    "ledger_record",
)
_REQUIRED_AUDIT_SECTIONS = (
    "causal_car",
    "matched_random_null",
    "track1_breakdown",
    "pm_selection_spread",
    "rule_only_replay",
    "budget_sweep",
)


def _validate_audit_json(raw_stdout: str) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    if not raw_stdout.strip():
        return None, ["audit --json emitted empty stdout"]
    try:
        parsed = json.loads(raw_stdout)
    except (TypeError, ValueError) as exc:
        return None, [f"audit --json invalid JSON: {exc}"]
    if not isinstance(parsed, dict):
        return None, [f"audit --json expected JSON object, got {type(parsed).__name__}"]
    if parsed.get("ok") is False:
        errors.append("audit --json reported ok=False")
    for err_key in ("error", "errors", "failure", "failures"):
        if parsed.get(err_key):
            errors.append(f"audit --json reported unexpected {err_key}")
    missing = [k for k in _REQUIRED_AUDIT_KEYS if k not in parsed]
    if missing:
        errors.append(f"audit --json missing keys: {', '.join(missing)}")
    if "schema_version" in parsed and parsed.get("schema_version") != 1:
        errors.append(f"audit --json schema_version={parsed.get('schema_version')!r} (expected 1)")
    databases = parsed.get("databases")
    if "databases" in parsed and (not isinstance(databases, list) or not databases):
        errors.append("audit --json databases must be a non-empty list")
    if "corpus_summary" in parsed and not isinstance(parsed.get("corpus_summary"), dict):
        errors.append("audit --json corpus_summary must be an object")
    sections = parsed.get("sections")
    if "sections" in parsed:
        if not isinstance(sections, dict):
            errors.append("audit --json sections must be an object")
        else:
            missing_sec = [s for s in _REQUIRED_AUDIT_SECTIONS if s not in sections]
            if missing_sec:
                errors.append(f"audit --json missing sections: {', '.join(missing_sec)}")
    summary = {
        "schema_version": parsed.get("schema_version"),
        "databases": len(databases) if isinstance(databases, list) else 0,
        "sections": sorted(sections) if isinstance(sections, dict) else [],
    }
    return summary, errors


def _summarize_committee_decisions(conn: sqlite3.Connection, sessions: Sequence[str]) -> dict[str, Any]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'committee_decisions'"
    ).fetchone()
    if has_table is None:
        return {"table_present": False, "total_rows": 0, "by_session": {}}
    by_session: dict[str, dict[str, int]] = {sess: {} for sess in sessions}
    total_rows = 0
    placeholders = ",".join("?" for _ in sessions)
    rows = conn.execute(
        f"SELECT session, payload_json FROM committee_decisions WHERE session IN ({placeholders}) "
        "ORDER BY session, cohort_id, policy_id",
        tuple(sessions),
    ).fetchall()
    for sess_val, raw_payload in rows:
        sess = str(sess_val)
        total_rows += 1
        bucket = by_session.setdefault(sess, {})
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            bucket["invalid_json"] = bucket.get("invalid_json", 0) + 1
            continue
        status_obj = payload.get("status") if isinstance(payload, dict) else None
        if isinstance(status_obj, dict):
            label = str(status_obj.get("status") or ("degraded" if status_obj.get("degraded") else "unknown"))
            if status_obj.get("degraded") and label != "degraded":
                label = f"{label}_degraded"
        elif status_obj is not None:
            label = str(status_obj)
        else:
            label = "unknown"
        bucket[label] = bucket.get(label, 0) + 1
    return {"table_present": True, "total_rows": total_rows, "by_session": by_session}


def _safe_error_hint(stderr: str) -> str:
    line = next((ln.strip() for ln in reversed(stderr.splitlines()) if ln.strip()), "")
    return strip_url_query(line)[:160]


def run_rehearsal(args: argparse.Namespace, *, run_proc: Any = subprocess.run) -> dict[str, Any]:
    os.umask(0o077)
    if args.session_timeout <= 0:
        raise ValueError(f"--session-timeout must be > 0, got {args.session_timeout}")
    min_fills = args.min_fills if args.min_fills is not None else (0 if args.no_llm else 1)
    if min_fills < 0:
        raise ValueError(f"--min-fills must be >= 0, got {min_fills}")

    repo_root = Path(args.repo_root).resolve()
    cfg_dir = repo_root / "config"
    if not cfg_dir.is_dir():
        raise FileNotFoundError(f"config directory not found: {cfg_dir}")
    if args.config_file:
        raw_cfg = Path(args.config_file)
        cfg_src = raw_cfg.resolve() if raw_cfg.is_absolute() or raw_cfg.is_file() else (repo_root / raw_cfg).resolve()
    else:
        cfg_src = (cfg_dir / "profiles" / "gemini4-clean.json").resolve()
    if not cfg_src.is_file():
        raise FileNotFoundError(f"config profile not found: {cfg_src}")
    env_src = repo_root / ".env"
    if not env_src.is_file():
        raise FileNotFoundError(f".env not found in repo root: {env_src}")

    s1, s2 = _resolve_sessions(args.sessions)
    clock_et = _parse_clock_et(args.clock_et)
    tmp_base = Path(args.tmp_dir).resolve() if args.tmp_dir else Path(tempfile.gettempdir()).resolve()
    tmp_base.mkdir(parents=True, exist_ok=True)

    live_before = _snapshot_live_hashes(repo_root)
    work = Path(tempfile.mkdtemp(prefix="eventedge-rehearsal-", dir=str(tmp_base)))
    env = _clean_env(work)
    failures: list[str] = []
    runs: dict[str, dict[str, Any]] = {}
    reports: dict[str, dict[str, Any]] = {}
    fills_count = 0
    open_lots = 0
    quick_check = "not_run"
    replay_unchanged = False
    audit_rc: int | None = None
    audit_summary: dict[str, Any] | None = None
    committee_decisions: dict[str, Any] = {"table_present": False, "total_rows": 0, "by_session": {}}

    try:
        work_repo = work / "repo"
        (work_repo / "docs" / "reports").mkdir(parents=True)
        shutil.copytree(cfg_dir, work_repo / "config")
        shutil.copy2(env_src, work_repo / ".env")
        os.chmod(work_repo / ".env", 0o600)
        cfg_copy = work / "profile.json"
        shutil.copy2(cfg_src, cfg_copy)
        _git_init_repo(work_repo)

        start_p = _call_proc(
            run_proc,
            [sys.executable, "-m", "tradingagents.cli", "start", f"rehearsal {s1}->{s2}",
             "--config-file", str(cfg_copy), "--repo-root", str(work_repo)],
            cwd=work_repo, env=env, timeout=60,
        )
        if start_p.returncode != 0:
            failures.append(f"start failed (rc={start_p.returncode}): {_safe_error_hint(start_p.stderr)}")
        else:
            db_path = work_repo / "data" / "generations" / "gen_001" / "generation.sqlite3"

            def _run_step(label: str, sess: str) -> int:
                acq = ""
                if clock_et is not None:
                    d = date.fromisoformat(sess)
                    acq = datetime.combine(d, dtime(*clock_et), _ET).astimezone(timezone.utc).isoformat()
                t0 = time.monotonic()
                proc = _call_proc(
                    run_proc,
                    [sys.executable, "-c", _SESSION_RUNNER, str(work_repo), sess, acq, "0" if args.no_llm else "1"],
                    cwd=work_repo, env=env, timeout=args.session_timeout,
                )
                stderr_lines = len(proc.stderr.splitlines()) if proc.stderr else 0
                runs[label] = {
                    "session": sess,
                    "rc": int(proc.returncode),
                    "elapsed_s": round(time.monotonic() - t0, 2),
                    "stdout_bytes": len(proc.stdout.encode("utf-8")),
                    "stderr_lines": stderr_lines,
                }
                if proc.returncode != 0:
                    hint = _safe_error_hint(proc.stderr)
                    failures.append(f"{label} exited {proc.returncode}" + (f" ({hint})" if hint else ""))
                if runs[label]["stdout_bytes"] != 0:
                    failures.append(f"{label} emitted {runs[label]['stdout_bytes']} stdout bytes")
                return int(proc.returncode)

            if _run_step("session_1", s1) == 0 and _run_step("session_2", s2) == 0:
                db_s2 = _db_hashes(db_path)
                if _run_step("session_2_replay", s2) == 0:
                    replay_unchanged = (db_s2[0] is not None and db_s2 == _db_hashes(db_path))
                    if not replay_unchanged:
                        failures.append("session_2_replay mutated generation.sqlite3")

            for sess in (s1, s2):
                rp = work_repo / "docs" / "reports" / f"{sess}-gen_001-operational-report.json"
                if not rp.is_file():
                    failures.append(f"missing operational report for {sess}")
                    continue
                rep = json.loads(rp.read_text(encoding="utf-8"))
                outcome = rep.get("outcome")
                inv_present = "invariant_violations" in rep
                inv_violations = rep.get("invariant_violations") if inv_present else None
                staging_present = "staging_valid" in rep
                staging_valid = rep.get("staging_valid") if staging_present else None
                issues_present = "candidate_input_issues" in rep
                candidate_issues = rep.get("candidate_input_issues") if issues_present else None
                diags_present = "diagnostics" in rep
                diagnostics = rep.get("diagnostics") if diags_present else None
                quiet_anomalies = rep.get("quiet_anomalies") if isinstance(rep.get("quiet_anomalies"), list) else []
                reports[sess] = {
                    "outcome": outcome,
                    "accounting_valid": bool(rep.get("accounting_valid")),
                    "input_coverage_valid": bool(rep.get("input_coverage_valid")),
                    "staging_valid": staging_valid,
                    "cohorts": len(rep.get("cohorts") or {}),
                    "source_health_failures": rep.get("source_health_failures") or [],
                    "candidate_input_issues": candidate_issues,
                    "diagnostics": diagnostics,
                    "quiet_anomalies": quiet_anomalies,
                    "invariant_violations": inv_violations,
                }
                if not inv_present:
                    failures.append(f"{sess} missing invariant_violations in operational report")
                elif inv_violations != []:
                    count = len(inv_violations) if isinstance(inv_violations, list) else 1
                    failures.append(f"{sess} invariant_violations={count} (expected [])")
                if not staging_present:
                    failures.append(f"{sess} missing staging_valid in operational report")
                elif staging_valid is not True:
                    failures.append(f"{sess} staging_valid={staging_valid!r} (expected True)")
                if not issues_present:
                    failures.append(f"{sess} missing candidate_input_issues in operational report")
                elif candidate_issues != []:
                    count = len(candidate_issues) if isinstance(candidate_issues, list) else 1
                    failures.append(f"{sess} candidate_input_issues={count} (expected [])")
                if not diags_present:
                    failures.append(f"{sess} missing diagnostics in operational report")
                elif diagnostics != []:
                    count = len(diagnostics) if isinstance(diagnostics, list) else 1
                    failures.append(f"{sess} diagnostics={count} (expected [])")
                if not args.allow_degraded and outcome != "clean":
                    failures.append(f"{sess} outcome={outcome!r} (expected 'clean')")
                elif args.allow_degraded and outcome not in {"clean", "degraded"}:
                    failures.append(f"{sess} outcome={outcome!r}")

            if db_path.is_file():
                uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
                conn = sqlite3.connect(uri, uri=True)
                try:
                    quick_check = str(conn.execute("PRAGMA quick_check").fetchone()[0])
                    fills_count = int(conn.execute("SELECT COUNT(*) FROM fills WHERE session = ?", (s2,)).fetchone()[0])
                    open_lots = int(conn.execute("SELECT COUNT(*) FROM lots WHERE CAST(open_qty AS REAL) > 0").fetchone()[0])
                    committee_decisions = _summarize_committee_decisions(conn, (s1, s2))
                finally:
                    conn.close()
                if quick_check != "ok":
                    failures.append(f"sqlite quick_check={quick_check!r}")
                if fills_count < min_fills:
                    failures.append(f"fills={fills_count} < min_fills={min_fills}")

                aud = _call_proc(
                    run_proc,
                    [sys.executable, "-m", "tradingagents.cli", "audit", "--db", str(db_path),
                     "--null-draws", "50", "--seed", "1", "--json"],
                    cwd=work_repo, env=env, timeout=120,
                )
                audit_rc = int(aud.returncode)
                if audit_rc != 0:
                    failures.append(f"audit failed (rc={audit_rc})")
                else:
                    audit_summary, audit_errors = _validate_audit_json(aud.stdout)
                    failures.extend(audit_errors)
    finally:
        if not args.keep_tmp:
            shutil.rmtree(work, ignore_errors=True)

    live_after = {k: _sha256(Path(k)) for k in live_before}
    live_unchanged = (live_before == live_after)
    if not live_unchanged:
        failures.append("live production file hash changed during isolated rehearsal")

    return {
        "ok": not failures,
        "sessions": [s1, s2],
        "clock_et": args.clock_et,
        "use_llm": not args.no_llm,
        "min_fills": min_fills,
        "fills": fills_count,
        "open_lots": open_lots,
        "quick_check": quick_check,
        "replay_db_unchanged": replay_unchanged,
        "audit_rc": audit_rc,
        "audit_summary": audit_summary,
        "committee_decisions": committee_decisions,
        "live_unchanged": live_unchanged,
        "runs": runs,
        "reports": reports,
        "failures": failures,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated 2-session pre-cutover dress rehearsal")
    parser.add_argument("--repo-root", default=".", help="Source repository root (read-only)")
    parser.add_argument("--config-file", default=None, help="GenerationConfig JSON (default: gemini4-clean.json)")
    parser.add_argument("--sessions", default=None, help="Two consecutive XNYS dates: YYYY-MM-DD,YYYY-MM-DD")
    parser.add_argument("--clock-et", default="15:55", help="Simulated HH:MM America/New_York clock, or 'none'")
    parser.add_argument("--no-llm", action="store_true", help="Disable live Gemini LLM calls")
    parser.add_argument("--allow-degraded", action="store_true", help="Accept outcome='degraded' (e.g. with --no-llm)")
    parser.add_argument("--min-fills", type=int, default=None, help="Minimum Day-2 T+1 fills required (default: 1, or 0 with --no-llm)")
    parser.add_argument("--tmp-dir", default=None, help="Base temporary directory (default: TMPDIR)")
    parser.add_argument("--session-timeout", type=int, default=900, help="Per-session subprocess timeout seconds")
    parser.add_argument("--keep-tmp", action="store_true", help="Retain temporary workspace after completion")
    parser.add_argument("--json", action="store_true", help="Emit strict JSON report to stdout")
    args = parser.parse_args(argv)

    result = run_rehearsal(args)
    if args.json:
        print(json.dumps(result, sort_keys=True, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(
            f"Dress rehearsal {status}: sessions={result['sessions']} fills={result['fills']} "
            f"open_lots={result['open_lots']} replay_unchanged={result['replay_db_unchanged']} "
            f"live_unchanged={result['live_unchanged']}"
        )
        for item in result["failures"]:
            print(f"  - {item}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
