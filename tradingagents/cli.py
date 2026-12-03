"""Single portable EventEdge CLI (``python -m tradingagents.cli`` / ``eventedge``)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Iterator

from dotenv import dotenv_values

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.strategies.config import (
    ConfigValidationError,
    apply_generation_config,
    missing_gemini_credentials,
    read_generation_config_bytes,
)
from tradingagents.strategies.orchestration._io import CANONICAL_COHORTS
from tradingagents.strategies.orchestration.cohort_orchestrator import (
    CohortOrchestrator,
    build_default_cohorts,
)
from tradingagents.strategies.orchestration.daily_pipeline import (
    summarize_cohort_results,
)
from tradingagents.strategies.orchestration.data_acquisition import check_sources
from tradingagents.strategies.orchestration.generation_manager import (
    CircuitBreakerError,
    GenerationInfo,
    GenerationManager,
    GenerationManifestError,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    write_operational_report,
)
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    latest_completed_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)
from tradingagents.sys_limits import raise_fd_limit

logger = logging.getLogger("tradingagents.cli")

# Secrets-only .env allowlist: ambient .env can NEVER inject strategy behavior keys
# such as BLOCKED_TICKERS.
SECRET_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_BASE_URL",
        "ALPACA_API_KEY",
        "ALPACA_SECRET_KEY",
        "FINNHUB_API_KEY",
        "FRED_API_KEY",
        "USDA_NASS_API_KEY",
    }
)


class RepoLockBusyError(RuntimeError):
    """Raised when ``data/eventedge.lock`` is already held by another process."""


def _load_secret_dotenv(repo_root: Path) -> list[str]:
    """Load ONLY allowlisted secret/endpoint keys from ``<repo_root>/.env`` (``override=False``)."""
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return []
    loaded: list[str] = []
    for key, val in dotenv_values(env_path).items():
        if key in SECRET_ENV_ALLOWLIST and val is not None and str(val).strip():
            if key not in os.environ:
                os.environ[key] = str(val)
                loaded.append(key)
    return loaded


@contextmanager
def _repo_lock(repo_root: Path) -> Iterator[Path]:
    """Acquire a single non-blocking exclusive ``flock`` on ``data/eventedge.lock``."""
    lock_path = repo_root / "data" / "eventedge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RepoLockBusyError(f"lock contended: {lock_path}") from exc
        yield lock_path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _configure_logging(repo_root: Path, *, verbose: bool = False) -> None:
    """Configure rotating file logging plus stderr warnings/errors (never stdout)."""
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, "_eventedge_cli_handler", False):
            root.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    log_dir = repo_root / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")

    file_handler = RotatingFileHandler(
        log_dir / "eventedge.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=10,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(fmt)
    file_handler._eventedge_cli_handler = True  # type: ignore[attr-defined]

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.INFO if verbose else logging.WARNING)
    stderr_handler.setFormatter(fmt)
    stderr_handler._eventedge_cli_handler = True  # type: ignore[attr-defined]

    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(stderr_handler)


def _current_git_head(repo_root: Path) -> str | None:
    """Return ``HEAD`` SHA when ``repo_root`` itself is a git working tree, else ``None``."""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if Path(top).resolve() != repo_root.resolve():
            return None
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _resolve_state_dir(repo_root: Path, gen: GenerationInfo) -> Path:
    path = Path(gen.state_dir)
    return path.resolve() if path.is_absolute() else (repo_root / path).resolve()


def _resolve_config_file(repo_root: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else (repo_root / path)


def _session_already_complete(state_dir: Path, trading_date: str) -> bool:
    """Return True iff all 16 cohorts have valid ``session_runs`` and ``staging_runs`` for ``trading_date``."""
    db_path = state_dir / GENERATION_DB_FILENAME
    if not db_path.is_file():
        return False
    expected = set(CANONICAL_COHORTS)
    db = GenerationDB.open_readonly(db_path)
    with db.connect(readonly=True) as conn:
        valid_runs = {
            str(r["cohort_id"])
            for r in conn.execute(
                "SELECT cohort_id FROM session_runs WHERE session = ? AND valid = 1",
                (trading_date,),
            ).fetchall()
        }
        staged_runs = {
            str(r["cohort_id"])
            for r in conn.execute(
                "SELECT DISTINCT cohort_id FROM staging_runs WHERE session = ?",
                (trading_date,),
            ).fetchall()
        }
    return expected <= valid_runs and expected <= staged_runs


def _build_runtime_config(repo_root: Path, gen: GenerationInfo) -> dict[str, Any]:
    """Load frozen ``generation-config.json`` (or defaults) and bind generation state & secret keys."""
    state_dir = _resolve_state_dir(repo_root, gen)
    if gen.config_file:
        config = apply_generation_config(
            DEFAULT_CONFIG,
            _resolve_config_file(repo_root, gen.config_file),
            gen.config_sha256,
            allow_legacy_keys=True,
        )
    else:
        config = deepcopy(dict(DEFAULT_CONFIG))
    config["autoresearch"] = dict(config.get("autoresearch", {}))
    config["autoresearch"]["state_dir"] = str(state_dir)
    for key in ("finnhub_api_key", "fred_api_key", "usda_nass_api_key"):
        val = os.environ.get(key.upper(), "").strip()
        if val:
            config["autoresearch"][key] = val
    return config


def _resolve_run_session(explicit_date: str | None, *, now: datetime | None = None) -> str | None:
    """Resolve target trading date; return ``None`` on weekends, market holidays, or pre-close."""
    if explicit_date is not None:
        parsed = date.fromisoformat(explicit_date)
        if not is_session(parsed):
            raise ValueError(f"{parsed.isoformat()} is not an XNYS trading session")
        return parsed.isoformat()
    utc_now = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    today_et = exchange_date(utc_now)
    if not is_session(today_et):
        logger.info("Skipping run: %s is not an XNYS trading session", today_et.isoformat())
        return None
    if utc_now < session_close(today_et):
        logger.info("Skipping run: %s has not reached XNYS session close", today_et.isoformat())
        return None
    return today_et.isoformat()


def _cmd_run(args: argparse.Namespace) -> int:
    """Execute daily cohorts in-process; emit ZERO stdout on clean/degraded success."""
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)
    raise_fd_limit()
    _load_secret_dotenv(repo_root)

    with _repo_lock(repo_root):
        trading_date = _resolve_run_session(args.date)
        if trading_date is None:
            return 0

        mgr = GenerationManager(repo_root)
        if args.gen:
            gen = mgr.get_generation(args.gen)
            if gen is None:
                print(f"error: generation not found: {args.gen}", file=sys.stderr)
                return 1
            targets = [gen]
        else:
            targets = mgr.active_generations()
            if not targets:
                print("error: no active generations in manifest", file=sys.stderr)
                return 1

        head_commit = _current_git_head(repo_root)
        reports_dir = repo_root / "docs" / "reports"
        any_failed = False

        for gen in targets:
            if head_commit is not None and gen.git_commit and head_commit != gen.git_commit and not args.allow_commit_drift:
                print(
                    f"error: commit drift for {gen.gen_id}: HEAD={head_commit[:12]} "
                    f"!= pinned {gen.git_commit[:12]} (pass --allow-commit-drift to override)",
                    file=sys.stderr,
                )
                return 1

            state_dir = _resolve_state_dir(repo_root, gen)
            config = _build_runtime_config(repo_root, gen)
            if not args.no_llm and missing_gemini_credentials(config):
                print(
                    f"error: missing GEMINI_API_KEY / GOOGLE_API_KEY for {gen.gen_id}",
                    file=sys.stderr,
                )
                return 1

            if _session_already_complete(state_dir, trading_date):
                logger.info("Session %s already complete (16/16) for %s; skipping", trading_date, gen.gen_id)
                report_json = reports_dir / f"{trading_date}-{gen.gen_id}-operational-report.json"
                if not report_json.is_file():
                    rep = build_operational_report(repo_root, gen.gen_id, trading_date, state_dir=state_dir)
                    write_operational_report(rep, reports_dir)
                continue

            cohort_configs = build_default_cohorts(config)
            if args.no_llm:
                for cc in cohort_configs:
                    cc.use_llm = False

            started = time.monotonic()
            orchestrator = CohortOrchestrator(
                cohort_configs,
                config,
                generation_id=gen.gen_id,
                generation_commit=gen.git_commit or (head_commit or "unknown"),
            )
            try:
                cohort_results = orchestrator.run_daily(trading_date)
            finally:
                orchestrator.close()
            elapsed_s = round(time.monotonic() - started, 2)

            summary = summarize_cohort_results(cohort_results, trading_date)
            history_entry: dict[str, Any] = {
                "date": trading_date,
                "action": "daily",
                "outcome": summary.outcome,
                "success": summary.outcome == "clean",
                "execution_valid": summary.execution_valid,
                "input_coverage_valid": summary.input_coverage_valid,
                "elapsed_s": elapsed_s,
            }
            if summary.outcome == "degraded":
                history_entry["degraded"] = True
            if summary.source_health_failures:
                history_entry["source_health_failures"] = list(summary.source_health_failures)
            if summary.candidate_input_issues:
                history_entry["candidate_input_issues"] = list(summary.candidate_input_issues)
            if summary.failed:
                history_entry["error"] = f"{len(summary.failed)}/{summary.total} cohorts failed: {', '.join(summary.failed)}"

            mgr.record_run_history(gen.gen_id, history_entry)

            rep = build_operational_report(repo_root, gen.gen_id, trading_date, state_dir=state_dir)
            write_operational_report(rep, reports_dir)

            if summary.outcome == "failed":
                any_failed = True
                print(
                    f"error: {gen.gen_id} session {trading_date} failed "
                    f"({len(summary.failed)}/{summary.total} cohorts failed)",
                    file=sys.stderr,
                )

        return 1 if any_failed else 0


def _cmd_start(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)
    _load_secret_dotenv(repo_root)

    with _repo_lock(repo_root):
        _, cfg, _ = read_generation_config_bytes(args.config_file)
        if missing_gemini_credentials(cfg):
            print("error: missing GEMINI_API_KEY / GOOGLE_API_KEY", file=sys.stderr)
            return 1
        mgr = GenerationManager(repo_root)
        info = mgr.start_generation(
            args.description,
            config_file=args.config_file,
            force_circuit_breaker=args.force_circuit_breaker,
        )
        print(
            f"Started {info.gen_id} (commit={info.git_commit[:12]}, "
            f"config_sha256={info.config_sha256 or 'none'})"
        )
        return 0


def _cmd_retire(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)

    with _repo_lock(repo_root):
        mgr = GenerationManager(repo_root)
        info = mgr.retire_generation(args.gen_id, reason=args.reason)
        print(f"Retired {info.gen_id}")
        return 0


def _generation_status_payload(repo_root: Path, gen: GenerationInfo, *, sessions_limit: int) -> dict[str, Any]:
    """Build deterministic status payload with ZERO volatile timestamps."""
    state_dir = _resolve_state_dir(repo_root, gen)
    db_path = state_dir / GENERATION_DB_FILENAME
    payload: dict[str, Any] = {
        "gen_id": gen.gen_id,
        "status": gen.status,
        "git_commit": gen.git_commit,
        "git_branch": gen.git_branch,
        "description": gen.description,
        "config_sha256": gen.config_sha256,
        "epoch_id": None,
        "epoch_status": None,
        "total_sessions": 0,
        "consecutive_valid_sessions": 0,
        "latest_session": None,
        "recent_sessions": [],
    }
    if not db_path.is_file():
        return payload

    db = GenerationDB.open_readonly(db_path)
    with db.connect(readonly=True) as conn:
        epoch = conn.execute(
            """SELECT epoch_id, status FROM metric_epochs
               WHERE generation_id = ?
               ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, start_session DESC, epoch_id DESC
               LIMIT 1""",
            (gen.gen_id,),
        ).fetchone()
        if epoch is not None:
            payload["epoch_id"] = str(epoch["epoch_id"])
            payload["epoch_status"] = str(epoch["status"])

        run_rows = conn.execute(
            """SELECT session,
                      SUM(CASE WHEN valid = 1 THEN 1 ELSE 0 END) AS valid_cohorts,
                      SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END) AS failed_cohorts
               FROM session_runs
               GROUP BY session
               ORDER BY session DESC"""
        ).fetchall()
        staged_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                "SELECT session, COUNT(DISTINCT cohort_id) AS n FROM staging_runs GROUP BY session"
            ).fetchall()
        }
        fills_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                "SELECT session, COUNT(*) AS n FROM fills GROUP BY session"
            ).fetchall()
        }
        snap_valid_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                "SELECT session, COUNT(*) AS n FROM account_snapshots WHERE valid = 1 GROUP BY session"
            ).fetchall()
        }

    total_cohorts = len(CANONICAL_COHORTS)
    payload["total_sessions"] = len(run_rows)
    if run_rows:
        payload["latest_session"] = str(run_rows[0]["session"])

    consecutive = 0
    for r in run_rows:
        sess = str(r["session"])
        if (
            int(r["valid_cohorts"]) == total_cohorts
            and int(r["failed_cohorts"]) == 0
            and staged_map.get(sess, 0) == total_cohorts
            and snap_valid_map.get(sess, 0) == total_cohorts
        ):
            consecutive += 1
        else:
            break
    payload["consecutive_valid_sessions"] = consecutive

    recent = []
    for r in run_rows[: max(0, sessions_limit)]:
        sess = str(r["session"])
        v = int(r["valid_cohorts"])
        f = int(r["failed_cohorts"])
        st = staged_map.get(sess, 0)
        sn = snap_valid_map.get(sess, 0)
        recent.append(
            {
                "session": sess,
                "valid_cohorts": v,
                "failed_cohorts": f,
                "staged_cohorts": st,
                "valid_snapshots": sn,
                "fills": fills_map.get(sess, 0),
                "complete": v == total_cohorts and f == 0 and st == total_cohorts and sn == total_cohorts,
            }
        )
    payload["recent_sessions"] = recent
    return payload


def _cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mgr = GenerationManager(repo_root)
    if args.gen:
        gen = mgr.get_generation(args.gen)
        if gen is None:
            print(f"error: generation not found: {args.gen}", file=sys.stderr)
            return 1
        gens = [gen]
    else:
        gens = mgr.list_generations()

    items = [_generation_status_payload(repo_root, g, sessions_limit=args.sessions) for g in gens]
    if args.json:
        print(json.dumps({"generations": items}, sort_keys=True, indent=2))
        return 0

    if not items:
        print("No generations found.")
        return 0
    for item in items:
        print(
            f"{item['gen_id']} [{item['status']}] commit={item['git_commit'][:12]} "
            f"sessions={item['total_sessions']} streak={item['consecutive_valid_sessions']} "
            f"latest={item['latest_session'] or 'none'}"
        )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    mgr = GenerationManager(repo_root)
    if args.gen:
        gen = mgr.get_generation(args.gen)
        if gen is None:
            print(f"error: generation not found: {args.gen}", file=sys.stderr)
            return 1
        targets = [gen]
    else:
        targets = mgr.active_generations()
        if not targets:
            print("error: no active generations in manifest", file=sys.stderr)
            return 1

    output_dir = Path(args.output_dir).resolve() if args.output_dir else (repo_root / "docs" / "reports")
    for gen in targets:
        state_dir = _resolve_state_dir(repo_root, gen)
        session = args.date
        if not session:
            status_info = _generation_status_payload(repo_root, gen, sessions_limit=1)
            session = status_info["latest_session"] or latest_completed_session().isoformat()
        report = build_operational_report(repo_root, gen.gen_id, session, state_dir=state_dir)
        paths = write_operational_report(report, output_dir)
        print(f"{gen.gen_id} {session} ({report['outcome']}): {paths['markdown']}")
    return 0


def _cmd_check_sources(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    _load_secret_dotenv(repo_root)
    if args.config_file:
        _, cfg, _ = read_generation_config_bytes(args.config_file, allow_legacy_keys=True)
    else:
        cfg = DEFAULT_CONFIG
        mgr = GenerationManager(repo_root)
        active = mgr.active_generations()
        if active and active[0].config_file:
            cfg_path = _resolve_config_file(repo_root, active[0].config_file)
            if cfg_path.is_file():
                _, cfg, _ = read_generation_config_bytes(
                    cfg_path,
                    expected_file_sha256=active[0].config_sha256,
                    allow_legacy_keys=True,
                )
    result = check_sources(cfg, args.date)
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("ok") else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eventedge", description="EventEdge paper-trading CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run daily cohorts in-process and write operational report")
    p_run.add_argument("--repo-root", default=".", help="Repository root path")
    p_run.add_argument("--date", default=None, help="Explicit XNYS session date (YYYY-MM-DD)")
    p_run.add_argument("--gen", default=None, help="Specific generation ID (default: active generations)")
    p_run.add_argument("--allow-commit-drift", action="store_true", help="Allow running when HEAD != gen.git_commit")
    p_run.add_argument("--no-llm", action="store_true", help="Disable LLM calls for cohorts")
    p_run.add_argument("--verbose", action="store_true", help="Emit INFO logs to stderr")
    p_run.set_defaults(func=_cmd_run)

    p_start = sub.add_parser("start", help="Start a new generation with a frozen config profile")
    p_start.add_argument("description", help="Human-readable generation description")
    p_start.add_argument("--config-file", required=True, help="Path to GenerationConfig JSON profile")
    p_start.add_argument("--repo-root", default=".", help="Repository root path")
    p_start.add_argument("--force-circuit-breaker", action="store_true", help="Override 2-gen churn circuit breaker")
    p_start.add_argument("--verbose", action="store_true")
    p_start.set_defaults(func=_cmd_start)

    p_retire = sub.add_parser("retire", help="Retire a generation while preserving its SQLite database")
    p_retire.add_argument("gen_id", help="Generation ID to retire (e.g. gen_007)")
    p_retire.add_argument("--repo-root", default=".", help="Repository root path")
    p_retire.add_argument("--reason", default=None, help="Optional retirement reason")
    p_retire.add_argument("--verbose", action="store_true")
    p_retire.set_defaults(func=_cmd_retire)

    p_status = sub.add_parser("status", help="Inspect read-only generation status from SQLite")
    p_status.add_argument("--repo-root", default=".", help="Repository root path")
    p_status.add_argument("--gen", default=None, help="Filter to one generation ID")
    p_status.add_argument("--sessions", type=int, default=5, help="Recent sessions to include (default: 5)")
    p_status.add_argument("--json", action="store_true", help="Emit deterministic JSON (zero volatile timestamps)")
    p_status.add_argument("--verbose", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_report = sub.add_parser("report", help="Re-render operational report directly from SQLite")
    p_report.add_argument("--repo-root", default=".", help="Repository root path")
    p_report.add_argument("--date", default=None, help="Session date (YYYY-MM-DD)")
    p_report.add_argument("--gen", default=None, help="Generation ID (default: active generations)")
    p_report.add_argument("--output-dir", default=None, help="Output directory (default: <repo>/docs/reports)")
    p_report.add_argument("--verbose", action="store_true")
    p_report.set_defaults(func=_cmd_report)

    p_check = sub.add_parser("check-sources", help="Check credentials and Tier-2 source health (read-only)")
    p_check.add_argument("--repo-root", default=".", help="Repository root path")
    p_check.add_argument("--date", default=None, help="Session date (YYYY-MM-DD)")
    p_check.add_argument("--config-file", default=None, help="Optional GenerationConfig JSON profile")
    p_check.add_argument("--verbose", action="store_true")
    p_check.set_defaults(func=_cmd_check_sources)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (RepoLockBusyError, CircuitBreakerError, GenerationManifestError, ConfigValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        logger.exception("Unhandled error in eventedge %s", args.command)
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
