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
    return failures


def _invoke_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = int(cli_main(argv))
    return rc, buf.getvalue()


_REQUIRED_AUDIT_SECTIONS: frozenset[str] = frozenset(
    {
        "causal_car",
        "matched_random_null",
        "track1_breakdown",
        "pm_selection_spread",
        "rule_only_replay",
        "budget_sweep",
    }
)
_REQUIRED_ABLATE_ARMS: frozenset[str] = frozenset({"rule", "push", "pull", "placebo_shuffled"})
_REQUIRED_ABLATE_CONTRASTS: frozenset[str] = frozenset({"B-A", "B-D", "C-B", "C-D"})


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


def _validate_audit_payload(
    payload: dict[str, Any],
    *,
    expected_sessions: int,
    failures: list[str],
) -> None:
    schema_ver = payload.get("schema_version")
    if type(schema_ver) is not int or schema_ver < 1:
        failures.append(f"audit invalid schema_version={schema_ver!r}")
    for key in ("config_sha256", "dataset_fingerprint", "generated_at"):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            failures.append(f"audit missing/empty {key}")
    dbs = payload.get("databases")
    if not isinstance(dbs, list) or not dbs:
        failures.append(f"audit missing/empty databases: {dbs!r}")

    corpus = payload.get("corpus_summary")
    if not isinstance(corpus, dict):
        failures.append("audit missing corpus_summary object")
    else:
        if int(corpus.get("calendar_sessions", -1)) != expected_sessions:
            failures.append(
                f"audit calendar_sessions={corpus.get('calendar_sessions')!r} != {expected_sessions}"
            )
        cohorts = corpus.get("cohorts")
        if not isinstance(cohorts, dict) or not cohorts:
            failures.append("audit corpus_summary.cohorts missing/empty")
        if int(corpus.get("committee_decision_rows", 0)) <= 0:
            failures.append(
                f"audit corpus_summary.committee_decision_rows={corpus.get('committee_decision_rows')!r}"
            )
        for zero_field in (
            "duplicate_signals_deduped",
            "duplicate_committee_count",
            "unadjusted_action_steps_skipped",
            "ff_sentinel_rows_skipped",
        ):
            if int(corpus.get(zero_field, -1)) != 0:
                failures.append(f"audit integrity error {zero_field}={corpus.get(zero_field)!r}")

    sections = payload.get("sections")
    if not isinstance(sections, dict):
        failures.append("audit missing sections object")
    else:
        missing_sections = sorted(_REQUIRED_AUDIT_SECTIONS - set(sections.keys()))
        if missing_sections:
            failures.append(f"audit missing sections={missing_sections!r}")
        for sec_name in sorted(_REQUIRED_AUDIT_SECTIONS & set(sections.keys())):
            sec = sections[sec_name]
            if not isinstance(sec, dict):
                failures.append(f"audit section {sec_name} is not an object")
                continue
            status = str(sec.get("status") or "").strip().lower()
            if not status or status in {"error", "failed"} or sec.get("error"):
                failures.append(f"audit section {sec_name} unhealthy status={status!r} error={sec.get('error')!r}")


def _validate_ablate_payload(
    payload: dict[str, Any],
    *,
    expected_sessions: int,
    horizon: str,
    failures: list[str],
) -> None:
    if payload.get("dry_run") is not True:
        failures.append(f"ablate dry_run={payload.get('dry_run')!r} != True")
    if payload.get("network_attempts") != 0:
        failures.append(f"ablate network_attempts={payload.get('network_attempts')!r} != 0")
    if payload.get("horizon") != horizon:
        failures.append(f"ablate horizon={payload.get('horizon')!r} != {horizon!r}")
    if payload.get("seed") != 1:
        failures.append(f"ablate seed={payload.get('seed')!r} != 1")
    for key in ("config_sha256", "return_basis", "generated_at"):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            failures.append(f"ablate missing/empty {key}")

    arms = payload.get("arms")
    if not isinstance(arms, list) or not _REQUIRED_ABLATE_ARMS.issubset(set(arms)):
        failures.append(f"ablate missing required arms: got {arms!r}")

    arm_summaries = payload.get("arm_summaries")
    if not isinstance(arm_summaries, dict):
        failures.append("ablate missing arm_summaries object")
    else:
        for arm in sorted(_REQUIRED_ABLATE_ARMS):
            summary = arm_summaries.get(arm)
            if not isinstance(summary, dict):
                failures.append(f"ablate missing arm_summary for {arm!r}")
                continue
            if int(summary.get("sessions_failed", -1)) != 0:
                failures.append(
                    f"ablate arm {arm!r} sessions_failed={summary.get('sessions_failed')!r}"
                )

    contrasts = payload.get("contrasts")
    if not isinstance(contrasts, dict):
        failures.append("ablate missing contrasts object")
    else:
        missing_contrasts = sorted(_REQUIRED_ABLATE_CONTRASTS - set(contrasts.keys()))
        if missing_contrasts:
            failures.append(f"ablate missing contrasts={missing_contrasts!r}")
        for cname in sorted(_REQUIRED_ABLATE_CONTRASTS & set(contrasts.keys())):
            cval = contrasts[cname]
            if not isinstance(cval, dict):
                failures.append(f"ablate contrast {cname!r} is not an object")
                continue
            cstatus = str(cval.get("status") or "").strip().lower()
            if not cstatus or cstatus in {"error", "failed"}:
                failures.append(f"ablate contrast {cname!r} unhealthy status={cstatus!r}")

    corpus = payload.get("corpus")
    if not isinstance(corpus, dict):
        failures.append("ablate missing corpus object")
    else:
        c_schema = corpus.get("schema_version")
        if type(c_schema) is not int or c_schema < 1:
            failures.append(f"ablate corpus invalid schema_version={c_schema!r}")
        if int(corpus.get("calendar_sessions", -1)) != expected_sessions:
            failures.append(
                f"ablate corpus.calendar_sessions={corpus.get('calendar_sessions')!r} != {expected_sessions}"
            )
        if not isinstance(corpus.get("dataset_fingerprint"), str) or not str(corpus.get("dataset_fingerprint")).strip():
            failures.append("ablate corpus missing dataset_fingerprint")
        for zero_field in ("unadjusted_action_skips", "unadjusted_split_skips", "entry_open_fallback_count"):
            if int(corpus.get(zero_field, -1)) != 0:
                failures.append(f"ablate corpus integrity error {zero_field}={corpus.get(zero_field)!r}")

    if not isinstance(payload.get("sessions"), dict):
        failures.append("ablate sessions is not an object")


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

    # 3. audit --json (read-only)
    rc, out = _invoke_cli(["audit", "--db", str(db_path), "--null-draws", "50", "--seed", "1", "--json"])
    if rc != 0:
        failures.append(f"audit failed rc={rc}")
    else:
        audit_payload = _parse_json_dict(out, "audit", failures)
        if audit_payload is not None:
            _validate_audit_payload(audit_payload, expected_sessions=expected_sessions, failures=failures)
    commands["audit"] = {"rc": rc, "bytes": len(out)}

    # 4. ablate --dry-run --json (offline deterministic stubs)
    rc, out = _invoke_cli(
        ["ablate", "--db", str(db_path), "--horizon", horizon, "--dry-run", "--seed", "1", "--json"]
    )
    if rc != 0:
        failures.append(f"ablate --dry-run failed rc={rc}")
    else:
        ablate_payload = _parse_json_dict(out, "ablate", failures)
        if ablate_payload is not None:
            _validate_ablate_payload(
                ablate_payload,
                expected_sessions=expected_sessions,
                horizon=horizon,
                failures=failures,
            )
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
