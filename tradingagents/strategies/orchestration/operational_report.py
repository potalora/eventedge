"""Single-pass read-only operational report builder over ``generation.sqlite3``.

Reads authoritative session facts in one read-only SQLite connection and writes
deterministic ``{session}-{gen_id}-operational-report.{json,md}`` artifacts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from tradingagents.strategies.config import read_generation_config_bytes
from tradingagents.strategies.orchestration._io import (
    CANONICAL_COHORTS,
    atomic_write_text,
)
from tradingagents.strategies.orchestration.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.source_coverage import (
    canonical_source_scope_limits,
    source_scope_limits_from_health,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)

EXPECTED_COHORTS: tuple[str, ...] = CANONICAL_COHORTS
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_HEALTHY_STATUSES = frozenset({"signals", "legitimate_no_event", "disabled_by_policy"})


def _resolve_expected_cohorts(
    expected_cohorts: Sequence[str] | None,
) -> tuple[str, ...]:
    if expected_cohorts is None:
        return EXPECTED_COHORTS
    if isinstance(expected_cohorts, (str, bytes)):
        raise ValueError("expected_cohorts must be a sequence of cohort names")
    resolved = tuple(str(name) for name in expected_cohorts)
    if not resolved or any(not name.strip() for name in resolved):
        raise ValueError("expected_cohorts must be non-empty cohort names")
    if len(set(resolved)) != len(resolved):
        raise ValueError("expected_cohorts must not contain duplicates")
    return resolved


def _short_history_only(issues: list[dict[str, Any]]) -> bool:
    return bool(issues) and all(
        row.get("dependency_kind") == "volatility_history"
        and row.get("reason_code") == "insufficient_history"
        for row in issues
    )


def _select_epoch_id(conn: sqlite3.Connection, generation: str, session: str) -> str | None:
    rows = conn.execute(
        """SELECT epoch_id, status, start_session, end_session
           FROM metric_epochs
           WHERE generation_id = ? AND start_session <= ?
             AND (end_session IS NULL OR end_session >= ?)
           ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, start_session DESC, epoch_id DESC""",
        (generation, session, session),
    ).fetchall()
    if rows:
        return str(rows[0]["epoch_id"])
    fallback = conn.execute(
        """SELECT epoch_id FROM metric_epochs
           WHERE generation_id = ?
           ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, start_session DESC, epoch_id DESC
           LIMIT 1""",
        (generation,),
    ).fetchone()
    return None if fallback is None else str(fallback["epoch_id"])


def read_generation_session_status(
    db_path: str | Path,
    generation_id: str,
    *,
    sessions_limit: int = 5,
    expected_cohorts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read deterministic generation status & recent sessions via one read-only SQL pass."""
    cohorts = _resolve_expected_cohorts(expected_cohorts)
    result: dict[str, Any] = {
        "epoch_id": None,
        "epoch_status": None,
        "total_sessions": 0,
        "consecutive_valid_sessions": 0,
        "latest_session": None,
        "recent_sessions": [],
    }
    target = Path(db_path)
    if not target.is_file():
        return result

    db = GenerationDB.open_readonly(target)
    with db.connect(readonly=True) as conn:
        epoch = conn.execute(
            """SELECT epoch_id, status FROM metric_epochs
               WHERE generation_id = ?
               ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, start_session DESC, epoch_id DESC
               LIMIT 1""",
            (generation_id,),
        ).fetchone()
        if epoch is not None:
            result["epoch_id"] = str(epoch["epoch_id"])
            result["epoch_status"] = str(epoch["status"])

        if expected_cohorts is None:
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
        else:
            placeholders = ",".join("?" for _ in cohorts)
            run_rows = conn.execute(
                f"""SELECT session,
                           SUM(CASE WHEN valid = 1 THEN 1 ELSE 0 END) AS valid_cohorts,
                           SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END) AS failed_cohorts
                    FROM session_runs
                    WHERE cohort_id IN ({placeholders})
                    GROUP BY session
                    ORDER BY session DESC""",
                cohorts,
            ).fetchall()
            staged_map = {
                str(r["session"]): int(r["n"])
                for r in conn.execute(
                    f"SELECT session, COUNT(DISTINCT cohort_id) AS n FROM staging_runs WHERE cohort_id IN ({placeholders}) GROUP BY session",
                    cohorts,
                ).fetchall()
            }
            fills_map = {
                str(r["session"]): int(r["n"])
                for r in conn.execute(
                    f"SELECT session, COUNT(*) AS n FROM fills WHERE cohort_id IN ({placeholders}) GROUP BY session",
                    cohorts,
                ).fetchall()
            }
            snap_valid_map = {
                str(r["session"]): int(r["n"])
                for r in conn.execute(
                    f"SELECT session, COUNT(*) AS n FROM account_snapshots WHERE valid = 1 AND cohort_id IN ({placeholders}) GROUP BY session",
                    cohorts,
                ).fetchall()
            }

    total_cohorts = len(cohorts)
    result["total_sessions"] = len(run_rows)
    if run_rows:
        result["latest_session"] = str(run_rows[0]["session"])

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
    result["consecutive_valid_sessions"] = consecutive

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
    result["recent_sessions"] = recent
    return result


def session_already_complete(
    state_dir: str | Path,
    trading_date: str,
    *,
    expected_cohorts: Sequence[str] | None = None,
) -> bool:
    """Return True iff all expected cohorts have valid ``session_runs`` and ``staging_runs``."""
    expected = set(_resolve_expected_cohorts(expected_cohorts))
    db_path = Path(state_dir) / GENERATION_DB_FILENAME
    if not db_path.is_file():
        return False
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


def history_entry_from_report(
    report: Mapping[str, Any], *, elapsed_s: float
) -> dict[str, Any]:
    """Derive a ``manifest.json`` run-history entry directly from an operational report."""
    outcome = str(report["outcome"])
    entry: dict[str, Any] = {
        "date": str(report["session"]),
        "action": "daily",
        "outcome": outcome,
        "success": outcome == "clean",
        "execution_valid": bool(report["accounting_valid"]),
        "input_coverage_valid": bool(report["input_coverage_valid"]),
        "elapsed_s": elapsed_s,
    }
    if outcome == "degraded":
        entry["degraded"] = True
    if report.get("source_health_failures"):
        entry["source_health_failures"] = list(report["source_health_failures"])
    if report.get("candidate_input_issues"):
        entry["candidate_input_issues"] = list(report["candidate_input_issues"])
    cohorts = report.get("cohorts") or {}
    failed = sorted(
        name for name, row in cohorts.items() if not row.get("accounting_valid")
    )
    if outcome == "failed" and failed:
        entry["error"] = f"{len(failed)}/{len(cohorts)} cohorts failed: {', '.join(failed)}"
    return entry


def build_operational_report(
    repo_root: str | Path,
    generation: str,
    session: str,
    *,
    state_dir: str | Path | None = None,
    expected_cohorts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build a deterministic session report via a single read-only SQL pass."""
    cohorts = _resolve_expected_cohorts(expected_cohorts)
    if not isinstance(generation, str) or not _SAFE_ID_RE.fullmatch(generation):
        raise ValueError(f"invalid generation id: {generation!r}")
    if date.fromisoformat(session).isoformat() != session:
        raise ValueError(f"invalid ISO session date: {session!r}")

    repo = Path(repo_root).resolve()
    diagnostics: list[dict[str, str]] = []

    def diagnose(code: str, scope: str | None = None) -> None:
        item = {"code": code} if scope is None else {"code": code, "scope": scope}
        if item not in diagnostics:
            diagnostics.append(item)

    report: dict[str, Any] = {
        "schema_version": 2,
        "generation_id": generation,
        "generation_commit": None,
        "session": session,
        "epoch_id": None,
        "outcome": "incomplete",
        "accounting_valid": False,
        "input_coverage_valid": False,
        "staging_complete": False,
        "staging_valid": False,
        "performance_claims_withheld": True,
        "regime": None,
        "cohorts": {},
        "source_health_failures": [],
        "disabled_strategies": {},
        "candidate_input_issues": [],
        "diagnostics": diagnostics,
    }

    resolved_state: Path | None = Path(state_dir).resolve() if state_dir is not None else None
    manifest_path = repo / "data" / "generations" / "manifest.json"
    metadata: dict[str, Any] | None = None
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            matches = [r for r in manifest.get("generations", []) if r.get("gen_id") == generation]
            if len(matches) == 1:
                metadata = matches[0]
                report["generation_commit"] = str(metadata.get("git_commit") or "")
                if resolved_state is None:
                    raw_sd = Path(str(metadata["state_dir"]))
                    resolved_state = raw_sd.resolve() if raw_sd.is_absolute() else (repo / raw_sd).resolve()
            elif resolved_state is None:
                diagnose("manifest_invalid")
                return report
        except (OSError, ValueError, TypeError, KeyError):
            if resolved_state is None:
                diagnose("manifest_invalid")
                return report
    elif resolved_state is None:
        diagnose("manifest_invalid")
        return report

    configured_strategies: tuple[str, ...] | None = None
    if metadata and metadata.get("config_file"):
        try:
            raw_cfg = Path(str(metadata["config_file"]))
            cfg_path = raw_cfg if raw_cfg.is_absolute() else (repo / raw_cfg)
            _, loaded_cfg, digest = read_generation_config_bytes(
                cfg_path,
                expected_file_sha256=metadata.get("config_sha256"),
                allow_legacy_keys=True,
            )
            report["profile_sha256"] = digest
            if getattr(loaded_cfg, "enabled_strategies", None):
                configured_strategies = tuple(sorted(str(s) for s in loaded_cfg.enabled_strategies))
        except (OSError, ValueError, TypeError, KeyError):
            diagnose("frozen_profile_invalid")

    assert resolved_state is not None
    db_path = resolved_state / GENERATION_DB_FILENAME
    if not db_path.is_file():
        diagnose("db_missing")
        return report

    db = GenerationDB.open_readonly(db_path)
    db_schema_version = db.schema_version()
    with db.connect(readonly=True) as conn:
        epoch_id = _select_epoch_id(conn, generation, session)
        report["epoch_id"] = epoch_id
        if epoch_id is None:
            diagnose("epoch_missing")

        session_runs = {
            str(r["cohort_id"]): {"valid": bool(r["valid"]), "invalid_reason": str(r["invalid_reason"] or "")}
            for r in conn.execute(
                "SELECT cohort_id, valid, invalid_reason FROM session_runs WHERE session = ?",
                (session,),
            ).fetchall()
        }
        staging_rows = conn.execute(
            "SELECT cohort_id, policy_id FROM staging_runs WHERE session = ?",
            (session,),
        ).fetchall()
        staging_cohorts = {str(r["cohort_id"]) for r in staging_rows}
        staging_policy_ids = sorted(
            {str(r["policy_id"]) for r in staging_rows if str(r["policy_id"] or "")}
        )
        snapshots = {
            str(r["cohort_id"]): r
            for r in conn.execute(
                """SELECT cohort_id, valid, invalid_reason, net_equity, cash,
                          realized_pnl, unrealized_pnl
                   FROM account_snapshots WHERE session = ?""",
                (session,),
            ).fetchall()
        }
        fills_by_cohort: dict[str, dict[str, int]] = {}
        for r in conn.execute(
            "SELECT cohort_id, side, COUNT(*) AS n FROM fills WHERE session = ? GROUP BY cohort_id, side",
            (session,),
        ).fetchall():
            bucket = fills_by_cohort.setdefault(str(r["cohort_id"]), {"entries": 0, "exits": 0, "total": 0})
            cnt = int(r["n"])
            if str(r["side"]) in {"buy", "short"}:
                bucket["entries"] += cnt
            else:
                bucket["exits"] += cnt
            bucket["total"] += cnt

        intents_by_cohort: dict[str, dict[str, int]] = {}
        for r in conn.execute(
            """SELECT cohort_id, status, COUNT(*) AS n
               FROM order_intents
               WHERE eligible_session = ?
                  OR (status = 'pending' AND (created_at = '0' OR substr(created_at, 1, 10) <= ?))
               GROUP BY cohort_id, status""",
            (session, session),
        ).fetchall():
            bucket = intents_by_cohort.setdefault(
                str(r["cohort_id"]),
                {
                    "pending": 0,
                    "filled": 0,
                    "cancelled": 0,
                    "rejected": 0,
                    "expired": 0,
                    "total": 0,
                },
            )
            st = str(r["status"])
            cnt = int(r["n"])
            if st in bucket:
                bucket[st] += cnt
            bucket["total"] += cnt

        regime_row = conn.execute(
            "SELECT regime_label, vix_close, captured_at FROM regime_snapshots WHERE session = ?",
            (session,),
        ).fetchone()
        if regime_row is not None:
            report["regime"] = {
                "regime_label": str(regime_row["regime_label"]),
                "vix_close": regime_row["vix_close"],
                "captured_at": str(regime_row["captured_at"]),
            }

        health_rows = conn.execute(
            """SELECT health_id, epoch_id, session, strategy, status, payload_json
               FROM strategy_health
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)
               ORDER BY strategy, health_id""",
            (session, epoch_id, epoch_id),
        ).fetchall()

        issue_rows = conn.execute(
            """SELECT issue_id, epoch_id, session, dependency_kind, ticker, payload_json
               FROM candidate_input_issues
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)
               ORDER BY ticker, dependency_kind, issue_id""",
            (session, epoch_id, epoch_id),
        ).fetchall()

        committee_rows = conn.execute(
            """SELECT cohort_id, payload_json
               FROM committee_decisions
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)""",
            (session, epoch_id, epoch_id),
        ).fetchall()

    # Decode strategy health & candidate issues
    health_records: list[dict[str, Any]] = []
    source_failures: list[dict[str, Any]] = []
    disabled: dict[str, str] = {}
    present_health_scopes: set[tuple[str, str]] = set()
    for r in health_rows:
        payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
        evidence = payload.get("evidence", {}) if isinstance(payload, Mapping) else {}
        policy_id = str(payload.get("policy_id", "")) if isinstance(payload, Mapping) else ""
        status = str(r["status"])
        strategy = str(r["strategy"])
        present_health_scopes.add((policy_id, strategy))
        health_records.append(
            {"policy_id": policy_id, "strategy": strategy, "status": status, "evidence": evidence}
        )
        if status == "disabled_by_policy":
            disabled[strategy] = str(evidence.get("reason", "disabled"))
        elif status not in _HEALTHY_STATUSES:
            errors = evidence.get("provider_errors", {}) if isinstance(evidence, Mapping) else {}
            source_failures.append(
                {
                    "health_id": str(r["health_id"]),
                    "policy_id": policy_id,
                    "strategy": strategy,
                    "status": status,
                    "sources": sorted(str(k) for k in errors) if isinstance(errors, Mapping) else [],
                }
            )
    if epoch_id is not None and db_schema_version >= 3 and staging_policy_ids:
        expected_strategies = configured_strategies or tuple(sorted(ACTIVE_STRATEGY_NAMES))
        for policy_id in staging_policy_ids:
            for strategy in expected_strategies:
                if (policy_id, strategy) not in present_health_scopes:
                    missing_id = hashlib.sha256(
                        json.dumps([epoch_id, session, policy_id, strategy]).encode()
                    ).hexdigest()[:32]
                    source_failures.append(
                        {
                            "health_id": "missing_health_" + missing_id,
                            "policy_id": policy_id,
                            "strategy": strategy,
                            "status": "missing_health",
                            "sources": [],
                        }
                    )
    source_failures.sort(key=lambda item: (item["policy_id"], item["strategy"], item["health_id"]))
    report["source_health_failures"] = source_failures
    report["disabled_strategies"] = dict(sorted(disabled.items()))
    try:
        scope_limits = source_scope_limits_from_health(health_records)
        if scope_limits:
            report["source_scope_limits"] = scope_limits
    except (ValueError, TypeError, KeyError):
        diagnose("source_scope_limits_invalid")

    default_affected_cohorts = sorted(set(session_runs) | staging_cohorts) or list(cohorts)
    candidate_issues: list[dict[str, Any]] = []
    for r in issue_rows:
        payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
        raw_affected = payload.get("affected_cohorts") if isinstance(payload, Mapping) else None
        affected = (
            sorted(str(c) for c in raw_affected)
            if raw_affected
            else list(default_affected_cohorts)
        )
        candidate_issues.append(
            {
                "issue_id": str(r["issue_id"]),
                "dependency_kind": str(r["dependency_kind"]),
                "reason_code": str(payload.get("reason_code", "unknown")),
                "ticker": str(r["ticker"]),
                "detail": str(payload.get("detail", "")),
                "affected_cohorts": affected,
            }
        )
    report["candidate_input_issues"] = candidate_issues

    # Assemble per-cohort summary across all expected cohorts
    cohorts_out: dict[str, dict[str, Any]] = {}
    has_any_run = False
    has_explicit_failure = False
    for name in cohorts:
        srun = session_runs.get(name)
        snap = snapshots.get(name)
        if srun is not None:
            has_any_run = True
            if not srun["valid"]:
                has_explicit_failure = True
        acct_valid = bool(srun is not None and srun["valid"] and snap is not None and bool(snap["valid"]))
        staged = name in staging_cohorts
        staging_valid = staged and (not candidate_issues or _short_history_only(candidate_issues))
        srun_reason = srun["invalid_reason"] if srun else ""
        snap_reason = "" if snap is None else str(snap["invalid_reason"] or "")
        cohorts_out[name] = {
            "accounting_valid": acct_valid,
            "invalid_reason": srun_reason or snap_reason,
            "staging_complete": staged,
            "staging_valid": staging_valid,
            "net_equity": None if snap is None else str(snap["net_equity"]),
            "cash": None if snap is None else str(snap["cash"]),
            "realized_pnl": None if snap is None else str(snap["realized_pnl"]),
            "unrealized_pnl": None if snap is None else str(snap["unrealized_pnl"]),
            "fills": fills_by_cohort.get(name, {"entries": 0, "exits": 0, "total": 0}),
            "order_intents": intents_by_cohort.get(
                name,
                {
                    "pending": 0,
                    "filled": 0,
                    "cancelled": 0,
                    "rejected": 0,
                    "expired": 0,
                    "total": 0,
                },
            ),
        }

    report["cohorts"] = cohorts_out
    report["accounting_valid"] = all(c["accounting_valid"] for c in cohorts_out.values())
    report["staging_complete"] = all(c["staging_complete"] for c in cohorts_out.values())
    report["staging_valid"] = all(c["staging_valid"] for c in cohorts_out.values())
    report["input_coverage_valid"] = epoch_id is not None and bool(health_rows) and not source_failures

    committee_degraded = False
    for r in committee_rows:
        payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
        status = payload.get("status", {}) if isinstance(payload, Mapping) else {}
        if isinstance(status, Mapping) and status.get("degraded"):
            committee_degraded = True

    if has_explicit_failure or (has_any_run and not report["accounting_valid"]):
        report["outcome"] = "failed"
    elif epoch_id is not None and report["accounting_valid"] and report["staging_complete"]:
        report["outcome"] = (
            "clean"
            if report["input_coverage_valid"]
            and report["staging_valid"]
            and not committee_degraded
            else "degraded"
        )
    else:
        diagnose("session_incomplete")
        report["outcome"] = "incomplete"

    report["performance_claims_withheld"] = not (
        report["accounting_valid"]
        and report["staging_complete"]
        and report["outcome"] in {"clean", "degraded"}
    )
    diagnostics.sort(key=lambda row: (row["code"], row.get("scope", "")))
    return report


def render_operational_report(report: Mapping[str, Any]) -> str:
    """Render a deterministic Markdown operational report."""
    lines = [
        f"# EventEdge {report['generation_id']} — {report['session']}",
        "",
        (
            f"Outcome: **{report['outcome']}**. "
            f"Accounting valid: {str(report['accounting_valid']).lower()}; "
            f"input coverage valid: {str(report['input_coverage_valid']).lower()}; "
            f"staging complete: {str(report['staging_complete']).lower()}; "
            f"staging valid: {str(report['staging_valid']).lower()}."
        ),
        "",
    ]
    if report.get("regime"):
        reg = report["regime"]
        lines.extend(
            [f"Regime: **{reg.get('regime_label', 'unknown')}** (VIX: {reg.get('vix_close') or 'n/a'}).", ""]
        )
    lines.extend(
        [
            "Counts are per scenario book; books share signals and source observations.",
            "",
            "| Book | Accounting | Staging | Net Equity | Entry Fills | Exit Fills | Pending Intents |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for name, row in sorted(report["cohorts"].items()):
        fills = row["fills"]
        intents = row["order_intents"]
        equity = row["net_equity"] if row["net_equity"] is not None else "n/a"
        lines.append(
            f"| {name} | {str(row['accounting_valid']).lower()} | "
            f"{str(row['staging_complete']).lower()} | {equity} | "
            f"{fills['entries']} | {fills['exits']} | {intents['pending']} |"
        )
    if report.get("disabled_strategies"):
        lines.extend(
            [
                "",
                "Policy exclusions: "
                + ", ".join(f"{k} ({v})" for k, v in sorted(report["disabled_strategies"].items()))
                + ".",
            ]
        )
    if report["performance_claims_withheld"]:
        lines.extend(["", "Performance claims withheld because completed, consistent evidence is unavailable."])
    if report.get("candidate_input_issues"):
        lines.extend(["", "## Candidate input issues", ""])
        for row in report["candidate_input_issues"]:
            lines.append(
                f"- {row['ticker']}: {row['dependency_kind']} / {row['reason_code']}; "
                f"{len(row['affected_cohorts'])} affected books ({row['issue_id']})."
            )
    if report.get("source_scope_limits"):
        lines.extend(["", "## Source scope limitations", ""])
        for provider, scope in canonical_source_scope_limits(report["source_scope_limits"]).items():
            if provider == "usaspending":
                c = scope["counts"]
                lines.append(
                    f"- USAspending: {c['verified_listed_target']} verified listed, "
                    f"{c['verified_no_listed_target']} proven no-listed, {c['unresolved']} unresolved awards."
                )
    if report.get("source_health_failures"):
        lines.extend(["", "## Source coverage failures", ""])
        for row in report["source_health_failures"]:
            srcs = ", ".join(row["sources"]) or "no source identity"
            lines.append(f"- {row['policy_id']} / {row['strategy']}: {row['status']} ({srcs}).")
    if report.get("diagnostics"):
        lines.extend(["", "## Diagnostics", ""])
        for row in report["diagnostics"]:
            suffix = f" ({row['scope']})" if "scope" in row else ""
            lines.append(f"- {row['code']}{suffix}")
    return "\n".join(lines) + "\n"


def write_operational_report(report: Mapping[str, Any], output_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``{session}-{generation_id}-operational-report.{json,md}``."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    basename = f"{report['session']}-{report['generation_id']}-operational-report"
    paths = {"json": output / f"{basename}.json", "markdown": output / f"{basename}.md"}
    atomic_write_text(paths["json"], json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
    atomic_write_text(paths["markdown"], render_operational_report(report))
    return paths
