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
    QUARANTINE_TICKER,
    REVERSE_SPLIT_TICKER,
    SoakConfig,
    SoakReport,
    SyntheticMarket,
    VirtualClock,
    VirtualDataAcquisition,
    VirtualGeminiTransport,
    VirtualPriceSource,
    build_soak_generation_config,
    run_soak,
    warmup_sessions,
    xnys_sessions,
)


def _invoke_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = int(cli_main(argv))
    return rc, buf.getvalue()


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
    work_dir = Path(work_dir).resolve()
    db_path = Path(db_path).resolve()
    failures: list[str] = []
    commands: dict[str, dict[str, Any]] = {}

    # 1. status --json
    rc, out = _invoke_cli(["status", "--repo-root", str(work_dir), "--gen", gen_id, "--json"])
    if rc != 0:
        failures.append(f"status failed rc={rc}")
    else:
        gens = (json.loads(out).get("generations") or [])
        if len(gens) != 1 or int(gens[0].get("total_sessions", -1)) != expected_sessions:
            failures.append(f"status total_sessions mismatch: {gens!r}")
        elif gens[0].get("latest_session") != last_session:
            failures.append(f"status latest_session={gens[0].get('latest_session')!r} != {last_session!r}")
    commands["status"] = {"rc": rc, "bytes": len(out)}

    # 2. report
    report_dir = work_dir / "docs" / "reports"
    rc, out = _invoke_cli(
        ["report", "--repo-root", str(work_dir), "--gen", gen_id, "--date", last_session, "--output-dir", str(report_dir)]
    )
    if rc != 0:
        failures.append(f"report failed rc={rc}")
    elif not (report_dir / f"{last_session}-{gen_id}-operational-report.json").is_file():
        failures.append(f"report missing json artifact for {last_session}")
    commands["report"] = {"rc": rc, "bytes": len(out)}

    # 3. audit --json (read-only)
    rc, out = _invoke_cli(["audit", "--db", str(db_path), "--null-draws", "50", "--seed", "1", "--json"])
    if rc != 0 or not isinstance(json.loads(out), dict):
        failures.append(f"audit failed rc={rc}")
    commands["audit"] = {"rc": rc, "bytes": len(out)}

    # 4. ablate --dry-run --json (offline deterministic stubs)
    rc, out = _invoke_cli(
        ["ablate", "--db", str(db_path), "--horizon", horizon, "--dry-run", "--seed", "1", "--json"]
    )
    if rc != 0 or not isinstance(json.loads(out), dict):
        failures.append(f"ablate --dry-run failed rc={rc}")
    commands["ablate"] = {"rc": rc, "bytes": len(out)}

    # 5. manifest.json run_history rollover cap (<= 100 entries)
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
    "FaultEvent",
    "FaultSchedule",
    "InvariantViolation",
    "QUARANTINE_TICKER",
    "REVERSE_SPLIT_TICKER",
    "SessionOracle",
    "SoakConfig",
    "SoakReport",
    "SyntheticMarket",
    "VALID_FAULT_KINDS",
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
    "warmup_sessions",
    "xnys_sessions",
]
