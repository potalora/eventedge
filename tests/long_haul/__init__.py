"""Long-haul offline simulation, fault-injection, and invariant-oracle package."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from typing import Any

from tradingagents.cli import main as cli_main

from .faults import FaultEvent, FaultSchedule, VALID_FAULT_KINDS, default_fault_schedule
from .oracle import InvariantViolation, SessionOracle, normalized_db_state_hash, sqlite_file_hashes
from .virtual_exchange import (
    BENCHMARK_SYMBOLS,
    DEFAULT_START_DATE,
    EQUITY_UNIVERSE,
    HIGH_VOL_TICKER,
    QUARANTINE_TICKER,
    REVERSE_SPLIT_TICKER,
    SoakConfig,
    SoakReport,
    SyntheticMarket,
    VirtualBorrowSource,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualGeminiTransport,
    VirtualPriceSource,
    build_soak_generation_config,
    run_soak,
    warmup_sessions,
    xnys_sessions,
)

EXPECTED_MATRIX_SIZE_TIERS: tuple[str, ...] = ("5k", "10k", "50k", "100k")
MAX_MIN_VALUE_REJECTION_RATE: float = 0.10
MIN_TERMINAL_ENTRIES_FOR_RATE_CHECK: int = 4


def verify_matrix_size_tier_health(
    report: SoakReport,
    *,
    expected_tiers: tuple[str, ...] = EXPECTED_MATRIX_SIZE_TIERS,
    max_min_value_rejection_rate: float = MAX_MIN_VALUE_REJECTION_RATE,
    min_terminal_entries: int = MIN_TERMINAL_ENTRIES_FOR_RATE_CHECK,
) -> list[str]:
    """Verify every matrix size tier has fills and bounded min_position_value rejections."""
    if report.layout != "matrix":
        return []
    failures: list[str] = []
    for tier in expected_tiers:
        fills = int(report.fills_by_size_tier.get(tier, 0))
        if fills <= 0:
            failures.append(
                f"matrix size tier {tier!r} starved: fills_by_size_tier[{tier!r}]={fills} <= 0"
            )
        terminal_entries = int(report.entry_terminal_by_size_tier.get(tier, 0))
        min_val_rejections = int(report.min_value_rejections_by_size_tier.get(tier, 0))
        if terminal_entries >= min_terminal_entries:
            rejection_rate = min_val_rejections / terminal_entries
            if rejection_rate > max_min_value_rejection_rate:
                failures.append(
                    f"matrix size tier {tier!r} min_position_value rejection rate "
                    f"{min_val_rejections}/{terminal_entries} ({rejection_rate:.1%}) "
                    f"exceeds {max_min_value_rejection_rate:.0%}"
                )
    for long_only_tier in ("5k", "10k"):
        short_cnt = int(report.short_fills_by_size_tier.get(long_only_tier, 0))
        if short_cnt > 0:
            failures.append(
                f"long-only matrix size tier {long_only_tier!r} executed {short_cnt} short fill(s)"
            )
    return failures


def _invoke_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = int(cli_main(argv))
    return rc, buf.getvalue()


def _parse_json_dict(raw: str, label: str, failures: list[str]) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        failures.append(f"{label} invalid JSON: {exc}")
        return None
    if not isinstance(parsed, dict):
        failures.append(f"{label} expected JSON object, got {type(parsed).__name__}")
        return None
    return parsed


def run_pipeline_closure(
    work_dir: Path,
    db_path: Path,
    gen_id: str,
    *,
    last_session: str,
    expected_sessions: int,
    horizon: str = "3m",
) -> dict[str, Any]:
    """Run real downstream CLI commands offline against a completed soak DB."""
    del db_path, horizon
    work_dir = Path(work_dir).resolve()
    failures: list[str] = []
    commands: dict[str, dict[str, Any]] = {}

    # 1. status --json
    rc, out = _invoke_cli(["status", "--repo-root", str(work_dir), "--gen", gen_id, "--json"])
    if rc != 0:
        failures.append(f"status failed rc={rc}")
    else:
        status_payload = _parse_json_dict(out, "status", failures)
        if status_payload is not None:
            gens = status_payload.get("generations") or []
            if len(gens) != 1 or int(gens[0].get("total_sessions", -1)) != expected_sessions:
                failures.append(f"status total_sessions mismatch: {gens!r}")
            elif gens[0].get("latest_session") != last_session:
                failures.append(f"status latest_session={gens[0].get('latest_session')!r} != {last_session!r}")
    commands["status"] = {"rc": rc, "bytes": len(out)}

    # 2. report
    report_dir = work_dir / "docs" / "reports"
    report_json_path = report_dir / f"{last_session}-{gen_id}-operational-report.json"
    rc, out = _invoke_cli(
        ["report", "--repo-root", str(work_dir), "--gen", gen_id, "--date", last_session, "--output-dir", str(report_dir)]
    )
    if rc != 0:
        failures.append(f"report failed rc={rc}")
    elif not report_json_path.is_file():
        failures.append(f"report missing json artifact for {last_session}")
    else:
        rep_payload = _parse_json_dict(report_json_path.read_text(encoding="utf-8"), "report", failures)
        if rep_payload is not None:
            if rep_payload.get("accounting_valid") is not True:
                failures.append(f"report accounting_valid={rep_payload.get('accounting_valid')!r}")
            if rep_payload.get("invariant_violations") != []:
                failures.append(f"report invariant_violations={rep_payload.get('invariant_violations')!r}")
    commands["report"] = {"rc": rc, "bytes": len(out)}

    # 3. manifest.json run_history rollover cap (<= 100 entries)
    manifest_path = work_dir / "data" / "generations" / "manifest.json"
    run_history_len = 0
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for row in manifest.get("generations", ()):
            if row.get("gen_id") == gen_id:
                run_history_len = len(row.get("run_history") or [])
                break
        expected_cap = min(expected_sessions, 100)
        if run_history_len != expected_cap:
            failures.append(f"run_history length={run_history_len} != expected {expected_cap}")

    return {"ok": not failures, "commands": commands, "run_history_len": run_history_len, "failures": failures}


__all__ = [
    "BENCHMARK_SYMBOLS",
    "DEFAULT_START_DATE",
    "EQUITY_UNIVERSE",
    "EXPECTED_MATRIX_SIZE_TIERS",
    "FaultEvent",
    "FaultSchedule",
    "HIGH_VOL_TICKER",
    "InvariantViolation",
    "MAX_MIN_VALUE_REJECTION_RATE",
    "MIN_TERMINAL_ENTRIES_FOR_RATE_CHECK",
    "QUARANTINE_TICKER",
    "REVERSE_SPLIT_TICKER",
    "SessionOracle",
    "SoakConfig",
    "SoakReport",
    "SyntheticMarket",
    "VALID_FAULT_KINDS",
    "VirtualBorrowSource",
    "VirtualClock",
    "VirtualDataAcquisition",
    "VirtualGeminiTransport",
    "VirtualPriceSource",
    "build_soak_generation_config",
    "default_fault_schedule",
    "normalized_db_state_hash",
    "run_pipeline_closure",
    "run_soak",
    "sqlite_file_hashes",
    "verify_matrix_size_tier_health",
    "warmup_sessions",
    "xnys_sessions",
]
