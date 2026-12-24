"""Single portable EventEdge CLI (``python -m tradingagents.cli`` / ``eventedge``)."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Iterator

from dotenv import dotenv_values

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    ConfigValidationError,
    GenerationConfig,
    build_cohorts_for_config,
    missing_gemini_credentials,
    read_generation_config_bytes,
)
from tradingagents.strategies._io import SECRET_ENV_ALLOWLIST
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.alpaca_daily_bar import HISTORICAL_DELAY
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import (
    check_sources,
    probe_live_sources,
)
from tradingagents.strategies.orchestration.generation_manager import (
    CircuitBreakerError,
    GenerationInfo,
    GenerationManager,
    GenerationManifestError,
)
from tradingagents.strategies.orchestration.operational_report import (
    build_operational_report,
    history_entry_from_report,
    read_generation_session_status,
    session_already_complete,
    write_operational_report,
)
from tradingagents.strategies.trading_calendar import (
    exchange_date,
    is_session,
    latest_completed_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
from tradingagents.sys_limits import raise_fd_limit

logger = logging.getLogger("tradingagents.cli")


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


def _load_runtime_config(repo_root: Path, gen: GenerationInfo) -> GenerationConfig:
    """Load typed ``GenerationConfig`` from frozen ``generation-config.json`` (or defaults)."""
    if gen.config_file:
        _, cfg, file_sha = read_generation_config_bytes(
            _resolve_config_file(repo_root, gen.config_file),
            expected_file_sha256=gen.config_sha256,
            allow_legacy_keys=False,
        )
        return cfg.bind_config_file_sha(file_sha)
    return DEFAULT_GENERATION_CONFIG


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
    if utc_now < session_close(today_et) + HISTORICAL_DELAY:
        logger.info(
            "Skipping run: %s has not reached SIP readiness (XNYS close + %dm)",
            today_et.isoformat(),
            int(HISTORICAL_DELAY.total_seconds() // 60),
        )
        return None
    return today_et.isoformat()


def _cmd_run(args: argparse.Namespace) -> int:
    """Execute daily cohorts in-process; emit ZERO stdout on clean/degraded success."""
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)
    raise_fd_limit()
    _load_secret_dotenv(repo_root)

    retry_delay_s = float(getattr(args, "incomplete_retry_delay_s", 120.0))
    if not math.isfinite(retry_delay_s) or retry_delay_s < 0.0:
        raise ValueError("--incomplete-retry-delay-s must be a finite number >= 0")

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
            if (
                head_commit is not None
                and gen.git_commit
                and head_commit != gen.git_commit
                and not args.allow_commit_drift
            ):
                print(
                    f"error: commit drift for {gen.gen_id}: HEAD={head_commit[:12]} "
                    f"!= pinned {gen.git_commit[:12]} (pass --allow-commit-drift to override)",
                    file=sys.stderr,
                )
                return 1

            state_dir = _resolve_state_dir(repo_root, gen)
            config = _load_runtime_config(repo_root, gen)
            if not args.no_llm and missing_gemini_credentials(config):
                print(
                    f"error: missing GEMINI_API_KEY / GOOGLE_API_KEY for {gen.gen_id}",
                    file=sys.stderr,
                )
                return 1

            cohort_configs = build_cohorts_for_config(
                config, state_dir, use_llm=not args.no_llm
            )
            expected_cohorts = tuple(c.name for c in cohort_configs)
            if session_already_complete(
                state_dir, trading_date, expected_cohorts=expected_cohorts
            ):
                logger.info(
                    "Session %s already complete (%d/%d) for %s; skipping",
                    trading_date,
                    len(expected_cohorts),
                    len(expected_cohorts),
                    gen.gen_id,
                )
                report_json = reports_dir / f"{trading_date}-{gen.gen_id}-operational-report.json"
                rep: dict[str, Any] | None = None
                if report_json.is_file():
                    try:
                        loaded = json.loads(report_json.read_text(encoding="utf-8"))
                        if (
                            isinstance(loaded, dict)
                            and "invariant_violations" in loaded
                            and loaded.get("outcome") in ("clean", "degraded")
                            and not loaded.get("invariant_violations")
                        ):
                            rep = loaded
                    except Exception:
                        rep = None
                if rep is None:
                    rep = build_operational_report(
                        repo_root,
                        gen.gen_id,
                        trading_date,
                        state_dir=state_dir,
                        expected_cohorts=expected_cohorts,
                    )
                    write_operational_report(rep, reports_dir)
                    mgr.record_run_history(
                        gen.gen_id,
                        history_entry_from_report(rep, elapsed_s=0.0),
                    )
                if rep.get("outcome") not in ("clean", "degraded") or bool(rep.get("invariant_violations")):
                    any_failed = True
                    print(
                        f"error: {gen.gen_id} session {trading_date} {rep.get('outcome')} ({_format_session_failure_detail(rep)})",
                        file=sys.stderr,
                    )
                continue

            def _run_and_report() -> dict[str, Any]:
                with DailyRunner(
                    cohort_configs,
                    config,
                    generation_id=gen.gen_id,
                    generation_commit=gen.git_commit or (head_commit or "unknown"),
                    state_dir=state_dir,
                ) as runner:
                    runner.run_daily(trading_date)

                built = build_operational_report(
                    repo_root,
                    gen.gen_id,
                    trading_date,
                    state_dir=state_dir,
                    expected_cohorts=expected_cohorts,
                )
                write_operational_report(built, reports_dir)
                return built

            run_started = time.monotonic()
            retried = False
            rep = _run_and_report()
            if (
                rep["outcome"] == "incomplete"
                and not rep.get("invariant_violations")
                and retry_delay_s > 0.0
            ):
                bounded_delay = min(retry_delay_s, 300.0)
                logger.warning(
                    "%s session %s incomplete; sleeping %.1fs before 1-shot retry",
                    gen.gen_id,
                    trading_date,
                    bounded_delay,
                )
                time.sleep(bounded_delay)
                rep = _run_and_report()
                retried = True
            elapsed_s = round(time.monotonic() - run_started, 2)
            entry = history_entry_from_report(rep, elapsed_s=elapsed_s)
            if retried:
                entry = {**entry, "retried": True}
            mgr.record_run_history(gen.gen_id, entry)

            if rep["outcome"] not in ("clean", "degraded") or bool(rep.get("invariant_violations")):
                any_failed = True
                print(
                    f"error: {gen.gen_id} session {trading_date} {rep['outcome']} ({_format_session_failure_detail(rep)})",
                    file=sys.stderr,
                )

        return 1 if any_failed else 0


def _format_session_failure_detail(rep: Mapping[str, Any]) -> str:
    cohorts = rep.get("cohorts") or {}
    failed = [name for name, row in cohorts.items() if not row.get("accounting_valid")]
    unstaged = [name for name, row in cohorts.items() if not row.get("staging_complete")]
    if rep.get("outcome") == "failed":
        detail = f"{len(failed)}/{len(cohorts)} cohorts failed"
        inv = rep.get("invariant_violations") or []
        if inv:
            codes = sorted(
                {str(item.get("code", "unknown")) for item in inv if isinstance(item, Mapping)}
            )
            if codes:
                detail += f"; invariant_violations={','.join(codes)}"
        return detail
    return f"{len(unstaged)}/{len(cohorts)} cohorts unstaged"


def _cmd_start(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)
    _load_secret_dotenv(repo_root)

    with _repo_lock(repo_root):
        _, cfg, _ = read_generation_config_bytes(args.config_file, allow_legacy_keys=False)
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


def _generation_status_payload(
    repo_root: Path, gen: GenerationInfo, *, sessions_limit: int
) -> dict[str, Any]:
    """Build deterministic status payload with ZERO volatile timestamps."""
    state_dir = _resolve_state_dir(repo_root, gen)
    db_path = state_dir / GENERATION_DB_FILENAME
    cfg_path = _resolve_config_file(repo_root, gen.config_file) if gen.config_file else None
    session_status = read_generation_session_status(
        db_path,
        gen.gen_id,
        sessions_limit=sessions_limit,
        config_path=cfg_path,
        expected_config_sha256=gen.config_sha256,
        allow_legacy_archive=(gen.status == "retired"),
    )
    return {
        "gen_id": gen.gen_id,
        "status": gen.status,
        "git_commit": gen.git_commit,
        "git_branch": gen.git_branch,
        "description": gen.description,
        "config_sha256": gen.config_sha256,
        **session_status,
    }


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
        diag_codes = ",".join(d["code"] for d in item.get("diagnostics", ()))
        parts: list[str] = []
        if item.get("legacy_schema_version") is not None:
            parts.append(f"legacy_schema=v{item['legacy_schema_version']}")
        if diag_codes:
            parts.append(f"diagnostics={diag_codes}")
        suffix = f" {' '.join(parts)}" if parts else ""
        print(
            f"{item['gen_id']} [{item['status']}] commit={item['git_commit'][:12]} "
            f"sessions={item['total_sessions']} streak={item['consecutive_valid_sessions']} "
            f"latest={item['latest_session'] or 'none'}{suffix}"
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

    output_dir = (
        Path(args.output_dir).resolve() if args.output_dir else (repo_root / "docs" / "reports")
    )
    for gen in targets:
        state_dir = _resolve_state_dir(repo_root, gen)
        session = args.date
        if not session:
            status_info = _generation_status_payload(repo_root, gen, sessions_limit=1)
            session = status_info["latest_session"] or latest_completed_session().isoformat()
        report = build_operational_report(
            repo_root,
            gen.gen_id,
            session,
            state_dir=state_dir,
        )
        paths = write_operational_report(report, output_dir)
        print(f"{gen.gen_id} {session} ({report['outcome']}): {paths['markdown']}")
    return 0


def _cmd_check_sources(args: argparse.Namespace) -> int:
    if args.include_gemini and not args.probe_live:
        raise ValueError("--include-gemini requires --probe-live")

    repo_root = Path(args.repo_root).resolve()
    _load_secret_dotenv(repo_root)
    if args.config_file:
        _, cfg, _ = read_generation_config_bytes(args.config_file, allow_legacy_keys=True)
    else:
        cfg = DEFAULT_GENERATION_CONFIG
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
    if args.probe_live:
        result = probe_live_sources(
            cfg,
            args.date,
            include_gemini=bool(args.include_gemini),
            timeout_s=float(args.timeout),
        )
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    else:
        result = check_sources(cfg, args.date)
        print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("ok") else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eventedge", description="EventEdge paper-trading CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    common_repo = argparse.ArgumentParser(add_help=False)
    common_repo.add_argument("--repo-root", default=".", help="Repository root path")
    common_repo.add_argument("--verbose", action="store_true", help="Emit INFO logs to stderr")

    p_run = sub.add_parser("run", parents=[common_repo], help="Run daily cohorts in-process and write operational report")
    p_run.add_argument("--date", default=None, help="Explicit XNYS session date (YYYY-MM-DD)")
    p_run.add_argument("--gen", default=None, help="Specific generation ID (default: active generations)")
    p_run.add_argument("--allow-commit-drift", action="store_true", help="Allow running when HEAD != gen.git_commit")
    p_run.add_argument("--no-llm", action="store_true", help="Disable LLM calls for cohorts")
    p_run.add_argument(
        "--incomplete-retry-delay-s",
        type=float,
        default=120.0,
        help="Seconds to sleep before one bounded retry on transient 'incomplete' outcome (0 disables)",
    )
    p_run.set_defaults(func=_cmd_run)

    p_start = sub.add_parser("start", parents=[common_repo], help="Start a new generation with a frozen config profile")
    p_start.add_argument("description", help="Human-readable generation description")
    p_start.add_argument("--config-file", required=True, help="Path to GenerationConfig JSON profile")
    p_start.add_argument("--force-circuit-breaker", action="store_true", help="Override 2-gen churn circuit breaker")
    p_start.set_defaults(func=_cmd_start)

    p_retire = sub.add_parser("retire", parents=[common_repo], help="Retire a generation while preserving its SQLite database")
    p_retire.add_argument("gen_id", help="Generation ID to retire (e.g. gen_007)")
    p_retire.add_argument("--reason", default=None, help="Optional retirement reason")
    p_retire.set_defaults(func=_cmd_retire)

    p_status = sub.add_parser("status", parents=[common_repo], help="Inspect read-only generation status from SQLite")
    p_status.add_argument("--gen", default=None, help="Filter to one generation ID")
    p_status.add_argument("--sessions", type=int, default=5, help="Recent sessions to include (default: 5)")
    p_status.add_argument("--json", action="store_true", help="Emit deterministic JSON (zero volatile timestamps)")
    p_status.set_defaults(func=_cmd_status)

    p_report = sub.add_parser("report", parents=[common_repo], help="Re-render operational report directly from SQLite")
    p_report.add_argument("--date", default=None, help="Session date (YYYY-MM-DD)")
    p_report.add_argument("--gen", default=None, help="Generation ID (default: active generations)")
    p_report.add_argument("--output-dir", default=None, help="Output directory (default: <repo>/docs/reports)")
    p_report.set_defaults(func=_cmd_report)

    p_check = sub.add_parser("check-sources", parents=[common_repo], help="Check credentials and Tier-2 source health (read-only)")
    p_check.add_argument("--date", default=None, help="Session date (YYYY-MM-DD)")
    p_check.add_argument("--config-file", default=None, help="Optional GenerationConfig JSON profile")
    p_check.add_argument("--probe-live", action="store_true", help="Run read-only live probes (Tier-1 Alpaca SIP + Tier-2 sources)")
    p_check.add_argument("--include-gemini", action="store_true", help="Include read-only Gemini generateContent probe for frozen models (requires --probe-live)")
    p_check.add_argument("--timeout", type=float, default=20.0, help="Total wall-clock timeout budget in seconds (default: 20.0)")
    p_check.set_defaults(func=_cmd_check_sources)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        RepoLockBusyError,
        CircuitBreakerError,
        GenerationManifestError,
        ConfigValidationError,
        SourceFetchError,
        FileNotFoundError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        logger.exception("Unhandled error in eventedge %s", args.command)
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
