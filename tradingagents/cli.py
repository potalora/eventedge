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
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.orchestration._io import load_json_strict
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
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    is_session,
    latest_completed_session,
    session_close,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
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


def _parse_horizons_arg(raw: str) -> tuple[int, ...]:
    parts = [part.strip() for part in str(raw).split(",") if part.strip()]
    if not parts:
        raise ValueError("horizons must contain at least one positive integer")
    horizons: list[int] = []
    for part in parts:
        try:
            val = int(part)
        except ValueError as exc:
            raise ValueError(f"invalid horizon integer: {part!r}") from exc
        if val < 1:
            raise ValueError(f"horizon must be >= 1, got {val}")
        if val not in horizons:
            horizons.append(val)
    return tuple(horizons)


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
            _reject_live_pull_search_mode(config, cohort_configs)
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
                        if isinstance(loaded, dict) and "invariant_violations" in loaded:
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

            started = time.monotonic()
            with DailyRunner(
                cohort_configs,
                config,
                generation_id=gen.gen_id,
                generation_commit=gen.git_commit or (head_commit or "unknown"),
                state_dir=state_dir,
            ) as runner:
                runner.run_daily(trading_date)
            elapsed_s = round(time.monotonic() - started, 2)

            rep = build_operational_report(
                repo_root,
                gen.gen_id,
                trading_date,
                state_dir=state_dir,
                expected_cohorts=expected_cohorts,
            )
            write_operational_report(rep, reports_dir)

            history_entry = history_entry_from_report(rep, elapsed_s=elapsed_s)
            mgr.record_run_history(gen.gen_id, history_entry)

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


def _reject_live_pull_search_mode(
    config: GenerationConfig,
    cohort_configs: Sequence[Any] = (),
) -> None:
    """Fail closed before starting or running unsupported live ``search_mode='pull'``."""
    if config.search_mode == "pull" or any(
        cfg.search_mode == "pull" for cfg in cohort_configs
    ):
        raise ConfigValidationError(
            "search_mode='pull' is not supported in live DailyRunner; "
            "benchmark Tier B pull via 'eventedge ablate' first"
        )


def _cmd_start(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    _configure_logging(repo_root, verbose=args.verbose)
    _load_secret_dotenv(repo_root)

    with _repo_lock(repo_root):
        _, cfg, _ = read_generation_config_bytes(args.config_file, allow_legacy_keys=False)
        _reject_live_pull_search_mode(
            cfg, build_cohorts_for_config(cfg, repo_root / "data" / "state")
        )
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
        suffix = f" diagnostics={diag_codes}" if diag_codes else ""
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


def _cmd_audit(args: argparse.Namespace) -> int:
    from tradingagents.strategies.experiments.offline_audit import (
        format_audit_json,
        format_audit_markdown,
        run_offline_audit,
        write_audit_report,
    )

    horizons = _parse_horizons_arg(args.horizons)
    historical_market_caps = None
    if args.market_caps is not None:
        loaded_caps = load_json_strict(Path(args.market_caps))
        if not isinstance(loaded_caps, dict):
            raise ValueError("market-caps JSON must be an object mapping session -> {ticker: cap}")
        historical_market_caps = loaded_caps
    report = run_offline_audit(
        args.db,
        horizons=horizons,
        null_draws=args.null_draws,
        seed=args.seed,
        daily_ff_factors=args.ff_factors,
        ff_values_in_percent=bool(args.ff_values_in_percent),
        historical_market_caps=historical_market_caps,
        ledger_path=args.ledger,
        git_commit=_current_git_head(Path.cwd()) or "unknown",
    )
    if args.out is not None:
        write_audit_report(report, args.out)
    print(format_audit_json(report) if args.json else format_audit_markdown(report), end="")
    return 0


def _cmd_ablate(args: argparse.Namespace) -> int:
    from tradingagents.strategies.experiments.ablation import (
        format_ablation_json,
        format_ablation_markdown,
        run_paired_ablation,
        write_ablation_report,
    )

    report = run_paired_ablation(
        args.db,
        horizon=args.horizon,
        arms=args.arms,
        max_calls=args.max_calls,
        cache_dir=args.cache_dir,
        seed=args.seed,
        dry_run=bool(args.dry_run),
        ledger_path=args.ledger,
        git_commit=_current_git_head(Path.cwd()) or "unknown",
    )
    if args.out is not None:
        write_ablation_report(report, args.out)
    print(format_ablation_json(report) if args.json else format_ablation_markdown(report), end="")
    return 0


def _cmd_prediction_lab(args: argparse.Namespace) -> int:
    from tradingagents.strategies.experiments.prediction_lab import (
        format_prediction_lab_json,
        format_prediction_lab_markdown,
        record_clv,
        record_forecast,
        record_resolution,
        score_prediction_lab,
        snapshot_markets,
    )

    action = args.lab_action
    if action == "snapshot":
        quotes = None
        if args.quotes_file is not None:
            raw = load_json_strict(Path(args.quotes_file))
            if isinstance(raw, dict) and isinstance(raw.get("quotes"), list):
                quotes = raw["quotes"]
            elif isinstance(raw, list):
                quotes = raw
            else:
                raise ValueError("quotes JSON must be a list of quotes or {'quotes': [...]}")
        result = snapshot_markets(
            args.lab_db,
            quotes=quotes,
            venue=args.venue,
            observed_at=args.observed_at,
            enrich_clob=not args.no_enrich_clob,
            limit=args.limit,
            timeout=args.timeout,
        )
        summary = (
            f"Snapshot recorded: inserted={result['inserted_count']} "
            f"duplicates={result['duplicate_count']} rejected={result['rejected_count']}"
        )
    elif action == "forecast":
        result = record_forecast(
            args.lab_db,
            snapshot_id=args.snapshot_id,
            model_id=args.model_id,
            side=args.side,
            p_model=args.p_model,
            created_at=args.created_at,
            rationale=args.rationale,
        )
        summary = (
            f"Recorded forecast {result['forecast_id']} "
            f"({result['venue']}:{result['market_id']} side={result['side']} "
            f"p={result['p_model']:.4f} edge_vs_book={result['edge_vs_book']:.4f})"
        )
    elif action == "clv":
        result = record_clv(
            args.lab_db,
            forecast_id=args.forecast_id,
            ref_snapshot_id=args.ref_snapshot_id,
            horizon_hours=args.horizon_hours,
        )
        summary = (
            f"Recorded CLV {result['clv_id']} (forecast={result['forecast_id']} "
            f"horizon={result['horizon_hours']}h clv_vs_mid={result['clv_vs_mid']:.4f})"
        )
    elif action == "resolve":
        result = record_resolution(
            args.lab_db,
            venue=args.venue,
            market_id=args.market_id,
            outcome=args.outcome,
            resolved_at=args.resolved_at,
            source=args.source,
        )
        summary = (
            f"Recorded resolution {result['resolution_id']} "
            f"({result['venue']}:{result['market_id']} outcome={result['outcome']})"
        )
    elif action == "score":
        venue_filter = None if args.venue in (None, "all") else args.venue
        result = score_prediction_lab(
            args.lab_db,
            model_id=args.model_id,
            venue=venue_filter,
            n_buckets=args.buckets,
            n_resamples=args.resamples,
            seed=args.seed,
            alpha=args.alpha,
            log_loss_eps=args.log_loss_eps,
        )
        if args.json:
            print(format_prediction_lab_json(result))
        else:
            print(format_prediction_lab_markdown(result), end="")
        return 0
    else:
        raise ValueError(f"unsupported prediction-lab action: {action!r}")

    print(format_prediction_lab_json(result) if args.json else summary)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eventedge", description="EventEdge paper-trading CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    common_repo = argparse.ArgumentParser(add_help=False)
    common_repo.add_argument("--repo-root", default=".", help="Repository root path")
    common_repo.add_argument("--verbose", action="store_true", help="Emit INFO logs to stderr")

    common_exp = argparse.ArgumentParser(add_help=False)
    common_exp.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed (default: 0)")
    common_exp.add_argument("--ledger", default=None, help="Optional append-only SQLite trial ledger path (.sqlite3)")
    common_exp.add_argument("--out", default=None, help="Optional directory to write JSON + Markdown reports")
    common_exp.add_argument("--json", action="store_true", help="Emit strict JSON report to stdout")

    common_lab = argparse.ArgumentParser(add_help=False)
    common_lab.add_argument("--lab-db", required=True, help="Standalone prediction_lab SQLite DB path")
    common_lab.add_argument("--json", action="store_true", help="Emit strict JSON to stdout")

    p_run = sub.add_parser("run", parents=[common_repo], help="Run daily cohorts in-process and write operational report")
    p_run.add_argument("--date", default=None, help="Explicit XNYS session date (YYYY-MM-DD)")
    p_run.add_argument("--gen", default=None, help="Specific generation ID (default: active generations)")
    p_run.add_argument("--allow-commit-drift", action="store_true", help="Allow running when HEAD != gen.git_commit")
    p_run.add_argument("--no-llm", action="store_true", help="Disable LLM calls for cohorts")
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

    p_audit = sub.add_parser("audit", parents=[common_exp], help="Run read-only offline diagnostic audit on SQLite DBs")
    p_audit.add_argument("--db", nargs="+", action="extend", required=True, help="Input generation SQLite DB path(s)")
    p_audit.add_argument("--horizons", default="5,20,60", help="Comma-separated CAR horizons in sessions (default: 5,20,60)")
    p_audit.add_argument("--null-draws", type=int, default=1000, help="Matched random null draws (default: 1000)")
    p_audit.add_argument("--ff-factors", default=None, help="Optional daily Fama-French CSV path")
    p_audit.add_argument(
        "--ff-values-in-percent",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Interpret Fama-French CSV returns as percentages, e.g. 0.50 = 0.50%% (default: true)",
    )
    p_audit.add_argument("--market-caps", default=None, help="Optional point-in-time market-caps JSON ({session: {ticker: cap}})")
    p_audit.set_defaults(func=_cmd_audit)

    p_ablate = sub.add_parser("ablate", parents=[common_exp], help="Run paired 4-arm ablation over frozen session snapshots")
    p_ablate.add_argument("--db", required=True, help="Input generation SQLite DB path")
    p_ablate.add_argument("--horizon", default="3m", help="Evaluation horizon (default: 3m)")
    p_ablate.add_argument("--arms", default="rule,push,pull,placebo", help="Comma-separated arms (default: rule,push,pull,placebo)")
    p_ablate.add_argument("--max-calls", type=int, default=6, help="Max bounded pull tool calls in [3, 6] (default: 6)")
    p_ablate.add_argument("--cache-dir", default=None, help="Optional pull-search cache directory")
    p_ablate.add_argument("--dry-run", action="store_true", help="Run offline deterministic stub handlers (0 network)")
    p_ablate.set_defaults(func=_cmd_ablate)

    p_lab = sub.add_parser("prediction-lab", help="Standalone forward-only prediction markets paper lab")
    lab_sub = p_lab.add_subparsers(dest="lab_action", required=True)

    p_snap = lab_sub.add_parser("snapshot", parents=[common_lab], help="Persist validated prediction market snapshots")
    p_snap.add_argument("--venue", choices=("kalshi", "polymarket", "all"), default="all", help="Venue filter")
    p_snap.add_argument("--quotes-file", default=None, help="Optional local JSON quote list for offline snapshots")
    p_snap.add_argument("--observed-at", default=None, help="Default UTC ISO-8601 observation time")
    p_snap.add_argument("--no-enrich-clob", action="store_true", help="Skip Polymarket CLOB book/midpoint enrichment")
    p_snap.add_argument("--limit", type=int, default=100, help="Per-venue fetch limit (default: 100)")
    p_snap.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds")
    p_snap.set_defaults(func=_cmd_prediction_lab)

    p_fc = lab_sub.add_parser("forecast", parents=[common_lab], help="Record a forward-only binary YES/NO forecast")
    p_fc.add_argument("--snapshot-id", type=int, required=True, help="Market snapshot ID")
    p_fc.add_argument("--model-id", required=True, help="Forecasting model identifier")
    p_fc.add_argument("--side", choices=("yes", "no"), required=True, help="Forecast side")
    p_fc.add_argument("--p-model", type=float, required=True, help="Model probability of YES in [0, 1]")
    p_fc.add_argument("--created-at", required=True, help="Timezone-aware ISO-8601 creation timestamp")
    p_fc.add_argument("--rationale", default=None, help="Optional forecast rationale")
    p_fc.set_defaults(func=_cmd_prediction_lab)

    p_clv = lab_sub.add_parser("clv", parents=[common_lab], help="Record a 1h or 24h post-forecast CLV observation")
    p_clv.add_argument("--forecast-id", type=int, required=True, help="Forecast ID")
    p_clv.add_argument("--ref-snapshot-id", type=int, required=True, help="Later reference snapshot ID")
    p_clv.add_argument("--horizon-hours", type=int, required=True, help="CLV horizon hours (1 or 24)")
    p_clv.set_defaults(func=_cmd_prediction_lab)

    p_res = lab_sub.add_parser("resolve", parents=[common_lab], help="Record a binary market resolution (0 or 1)")
    p_res.add_argument("--venue", choices=("kalshi", "polymarket"), required=True, help="Market venue")
    p_res.add_argument("--market-id", required=True, help="Venue market identifier")
    p_res.add_argument("--outcome", type=int, choices=(0, 1), required=True, help="Resolution outcome")
    p_res.add_argument("--resolved-at", required=True, help="Timezone-aware ISO-8601 resolution time")
    p_res.add_argument("--source", default=None, help="Optional resolution source label")
    p_res.set_defaults(func=_cmd_prediction_lab)

    p_score = lab_sub.add_parser("score", parents=[common_lab], help="Score prediction lab forecasts and CLV (read-only)")
    p_score.add_argument("--venue", choices=("kalshi", "polymarket", "all"), default="all", help="Venue filter")
    p_score.add_argument("--model-id", default=None, help="Optional model_id filter")
    p_score.add_argument("--buckets", type=int, default=10, help="Calibration buckets in [2, 20]")
    p_score.add_argument("--resamples", type=int, default=1000, help="Bootstrap resamples (default: 1000)")
    p_score.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed (default: 0)")
    p_score.add_argument("--alpha", type=float, default=0.05, help="Significance level in (0, 1)")
    p_score.add_argument("--log-loss-eps", type=float, default=1e-6, help="Log-loss clipping epsilon (default: 1e-6)")
    p_score.set_defaults(func=_cmd_prediction_lab)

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
