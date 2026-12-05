"""Single-pass read-only operational report builder over ``generation.sqlite3``.

Reads authoritative session facts in one read-only SQLite connection and writes
deterministic ``{session}-{gen_id}-operational-report.{json,md}`` artifacts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.strategies.config import (
    RiskDisciplineConfig,
    build_cohorts_for_config,
    read_generation_config_bytes,
)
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
_DEFAULT_REENTRY_COOLDOWN_DAYS: int = RiskDisciplineConfig().reentry_cooldown_days
_STRATEGY_ZERO_SIGNAL_STREAK_THRESHOLD: int = 5
_PORTFOLIO_ZERO_FILL_STREAK_THRESHOLD: int = 10
_INTENT_REJECTION_MIN_TERMINAL: int = 4
_INTENT_REJECTION_RATIO_NUM: int = 3
_INTENT_REJECTION_RATIO_DEN: int = 4
_DEGRADED_SESSION_STREAK_THRESHOLD: int = 3
_EXCHANGE_TZ = ZoneInfo("America/New_York")


def _iso_session_date(raw: Any) -> str | None:
    """Extract YYYY-MM-DD in America/New_York for aware ISO timestamps (or literal date prefix)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text == "0":
        return None
    if len(text) == 10:
        return text
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10] if len(text) >= 10 else None
    if parsed.tzinfo is not None:
        return parsed.astimezone(_EXCHANGE_TZ).date().isoformat()
    return parsed.date().isoformat()


def _created_on_or_before(raw_created_at: Any, session: str) -> bool:
    if raw_created_at == "0":
        return True
    created_date = _iso_session_date(raw_created_at)
    return created_date is not None and created_date <= session


def _intent_status_for_session(
    *,
    status: str,
    price_rule: str,
    created_at: Any,
    eligible_session: str,
    terminal_at: Any,
    fill_session: str | None,
    session: str,
) -> str | None:
    """Classify an ``order_intents`` row's effective status on ``session`` (including carried resting stops)."""
    if status == "pending":
        if eligible_session == session or _created_on_or_before(created_at, session):
            return "pending"
        return None
    if price_rule == "resting_stop":
        term_sess = fill_session or _iso_session_date(terminal_at) or eligible_session
        if term_sess == session:
            return status
        if term_sess > session and _created_on_or_before(created_at, session):
            return "pending"
        return None
    if eligible_session == session:
        return status
    return None


def _query_session_intent_rows(
    conn: sqlite3.Connection,
    cohorts: tuple[str, ...],
    *,
    session: str,
) -> list[tuple[str, str, str, Any, str, Any, str | None]]:
    """Fetch order_intents relevant to ``session`` with authoritative fill session."""
    if not cohorts:
        return []
    ph = ",".join("?" for _ in cohorts)
    return [
        (
            str(r[0]),
            str(r[1]),
            str(r[2]),
            r[3],
            str(r[4]),
            r[5],
            None if r[6] is None else str(r[6]),
        )
        for r in conn.execute(
            f"""SELECT i.cohort_id, i.status, i.price_rule, i.created_at,
                       i.eligible_session, i.terminal_at,
                       (SELECT MIN(f.session) FROM fills f
                        WHERE f.intent_id = i.intent_id AND f.cohort_id = i.cohort_id)
                FROM order_intents i
                WHERE i.cohort_id IN ({ph})
                  AND (
                      i.eligible_session = ?
                      OR i.status = 'pending'
                      OR i.price_rule = 'resting_stop'
                  )""",
            (*cohorts, session),
        ).fetchall()
    ]


def _parse_finite_decimal(raw: Any) -> Decimal | None:
    """Parse a stored text/numeric value into a finite Decimal, else None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(
        str(row[1]) == column
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    )


def _safe_json_mapping(raw: Any) -> Mapping[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _source_cov_is_off_season(cov: Any) -> bool:
    if not isinstance(cov, Mapping):
        return False
    if cov.get("off_season_skipped") is True:
        return True
    crops = cov.get("crops")
    if isinstance(crops, Mapping) and crops:
        return all(
            isinstance(item, Mapping) and item.get("off_season_skipped") is True
            for item in crops.values()
        )
    return False


def _is_off_season_skipped_health(evidence: Mapping[str, Any]) -> bool:
    """Return True when persisted strategy health documents an off-season source skip."""
    if evidence.get("off_season_skipped") is True:
        return True
    source_cov = evidence.get("source_coverage")
    if not isinstance(source_cov, Mapping):
        return False
    return any(_source_cov_is_off_season(cov) for cov in source_cov.values())


def _consecutive_valid_sessions_ending_at(
    conn: sqlite3.Connection,
    *,
    session: str,
    epoch_id: str | None,
    cohorts: tuple[str, ...],
) -> list[str]:
    """Return consecutive complete/valid sessions ``<= session`` starting at ``session``."""
    if not cohorts:
        return []
    placeholders = ",".join("?" for _ in cohorts)
    total = len(cohorts)
    run_rows = conn.execute(
        f"""SELECT session,
                   SUM(CASE WHEN valid = 1 THEN 1 ELSE 0 END) AS valid_cohorts,
                   SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END) AS failed_cohorts
            FROM session_runs
            WHERE session <= ? AND cohort_id IN ({placeholders})
            GROUP BY session
            ORDER BY session DESC""",
        (session, *cohorts),
    ).fetchall()
    if not run_rows or str(run_rows[0][0]) != session:
        return []
    staged_map = {
        str(r[0]): int(r[1])
        for r in conn.execute(
            f"""SELECT session, COUNT(DISTINCT cohort_id)
                FROM staging_runs
                WHERE session <= ? AND cohort_id IN ({placeholders})
                  AND (? IS NULL OR epoch_id = ?)
                GROUP BY session""",
            (session, *cohorts, epoch_id, epoch_id),
        ).fetchall()
    }
    snap_valid_map = {
        str(r[0]): int(r[1])
        for r in conn.execute(
            f"""SELECT session, COUNT(DISTINCT cohort_id)
                FROM account_snapshots
                WHERE session <= ? AND valid = 1 AND cohort_id IN ({placeholders})
                  AND (? IS NULL OR epoch_id = ?)
                GROUP BY session""",
            (session, *cohorts, epoch_id, epoch_id),
        ).fetchall()
    }
    streak: list[str] = []
    for row in run_rows:
        sess = str(row[0])
        if (
            int(row[1]) == total
            and int(row[2]) == 0
            and staged_map.get(sess, 0) == total
            and snap_valid_map.get(sess, 0) == total
        ):
            streak.append(sess)
        else:
            break
    return streak


def check_session_invariants(
    conn: sqlite3.Connection,
    *,
    session: str,
    epoch_id: str | None,
    cohorts: Sequence[str],
    report: Mapping[str, Any],
    reentry_cooldown_days: int | None = None,
) -> list[dict[str, Any]]:
    """Verify deterministic Tier-1 end-of-session accounting and structural invariants."""
    cohort_tuple = tuple(str(c) for c in cohorts)
    placeholders = ",".join("?" for _ in cohort_tuple)
    violations: list[dict[str, Any]] = []

    if cohort_tuple:
        # (a) Exact Decimal equity conservation (matches PortfolioLedger._build_snapshot).
        has_div_recv = _column_exists(conn, "account_snapshots", "dividend_receivable")
        div_expr = "dividend_receivable" if has_div_recv else "'0'"
        snap_rows = conn.execute(
            f"""SELECT cohort_id, cash, long_market_value, short_liability,
                       {div_expr}, net_equity
                FROM account_snapshots
                WHERE session = ? AND cohort_id IN ({placeholders})
                ORDER BY cohort_id""",
            (session, *cohort_tuple),
        ).fetchall()
        for cohort_id, raw_cash, raw_lmv, raw_short, raw_div, raw_net in snap_rows:
            parsed = {
                "cash": _parse_finite_decimal(raw_cash),
                "long_market_value": _parse_finite_decimal(raw_lmv),
                "short_liability": _parse_finite_decimal(raw_short),
                "dividend_receivable": _parse_finite_decimal(raw_div),
                "net_equity": _parse_finite_decimal(raw_net),
            }
            bad_fields = sorted(k for k, v in parsed.items() if v is None)
            if bad_fields:
                violations.append(
                    {
                        "code": "equity_conservation",
                        "cohort": str(cohort_id),
                        "reason": "non_finite_or_invalid_decimal",
                        "invalid_fields": bad_fields,
                    }
                )
                continue
            cash = parsed["cash"]
            lmv = parsed["long_market_value"]
            short_liab = parsed["short_liability"]
            div_recv = parsed["dividend_receivable"]
            net_equity = parsed["net_equity"]
            assert (
                cash is not None
                and lmv is not None
                and short_liab is not None
                and div_recv is not None
                and net_equity is not None
            )
            expected = cash + lmv - short_liab + div_recv
            if expected != net_equity:
                violations.append(
                    {
                        "code": "equity_conservation",
                        "cohort": str(cohort_id),
                        "reason": "net_equity_mismatch",
                        "cash": str(cash),
                        "long_market_value": str(lmv),
                        "short_liability": str(short_liab),
                        "dividend_receivable": str(div_recv),
                        "expected_net_equity": str(expected),
                        "actual_net_equity": str(net_equity),
                        "diff": str(net_equity - expected),
                    }
                )

        # (b) Lot quantity bounds and closure conservation (excluding split-scaled lots).
        closed_by_lot = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"""SELECT lot_id, SUM(quantity)
                    FROM lot_closures
                    WHERE cohort_id IN ({placeholders})
                    GROUP BY lot_id""",
                cohort_tuple,
            ).fetchall()
        }
        split_lots: set[str] | None = None
        if _table_exists(conn, "lot_action_applications"):
            split_lots = {
                str(r[0])
                for r in conn.execute(
                    """SELECT DISTINCT a.lot_id
                       FROM lot_action_applications a
                       JOIN corporate_actions ca ON ca.action_id = a.action_id
                       WHERE ca.action_type = 'split'"""
                ).fetchall()
            }
        lot_rows = conn.execute(
            f"""SELECT cohort_id, lot_id, ticker, original_qty, open_qty
                FROM lots
                WHERE cohort_id IN ({placeholders}) AND opened_session <= ?
                ORDER BY cohort_id, lot_id""",
            (*cohort_tuple, session),
        ).fetchall()
        for cohort_id, lot_id, ticker, raw_orig, raw_open in lot_rows:
            cid, lid, tkr = str(cohort_id), str(lot_id), str(ticker)
            orig, open_q = int(raw_orig), int(raw_open)

            def _add_lot(reason: str, **extra: Any) -> None:
                violations.append(
                    {
                        "code": "lot_quantity_invalid",
                        "cohort": cid,
                        "lot_id": lid,
                        "ticker": tkr,
                        "reason": reason,
                        "original_qty": orig,
                        "open_qty": open_q,
                        **extra,
                    }
                )

            if open_q < 0:
                _add_lot("negative_open_qty")
            if orig < 0:
                _add_lot("negative_original_qty")
            elif open_q > orig:
                _add_lot("open_qty_exceeds_original_qty")
            if split_lots is not None and lid not in split_lots and orig > 0:
                closed_q = closed_by_lot.get(lid, 0)
                if closed_q < 0:
                    _add_lot("negative_closed_qty", closed_qty=closed_q)
                elif closed_q >= orig and open_q != 0:
                    _add_lot("closed_lot_nonzero_open_qty", closed_qty=closed_q)
                elif 0 <= open_q <= orig and open_q + closed_q != orig:
                    _add_lot("lot_closure_quantity_mismatch", closed_qty=closed_q)

        # (c) After staging_complete, every open lot has a linked pending exit or resting stop.
        raw_cohorts_map = report.get("cohorts")
        if isinstance(raw_cohorts_map, Mapping) and raw_cohorts_map:
            staged_cohorts = tuple(
                sorted(
                    name
                    for name in cohort_tuple
                    if isinstance(raw_cohorts_map.get(name), Mapping)
                    and raw_cohorts_map[name].get("staging_complete") is True
                )
            )
        elif report.get("staging_complete") is True:
            staged_cohorts = tuple(sorted(cohort_tuple))
        else:
            staged_cohorts = ()
        if staged_cohorts and _table_exists(conn, "exit_intent_lots"):
            staged_ph = ",".join("?" for _ in staged_cohorts)
            open_lots = conn.execute(
                f"""SELECT cohort_id, lot_id, ticker, direction, open_qty
                    FROM lots
                    WHERE cohort_id IN ({staged_ph})
                      AND open_qty > 0
                      AND opened_session <= ?
                    ORDER BY cohort_id, lot_id""",
                (*staged_cohorts, session),
            ).fetchall()
            linked_rows = conn.execute(
                f"""SELECT eil.lot_id, i.cohort_id, i.side, i.status, i.created_at,
                           i.terminal_at,
                           (SELECT MIN(f.session) FROM fills f
                            WHERE f.intent_id = i.intent_id AND f.cohort_id = i.cohort_id)
                    FROM exit_intent_lots eil
                    JOIN order_intents i ON i.intent_id = eil.intent_id
                    WHERE i.cohort_id IN ({staged_ph})
                      AND eil.quantity > 0""",
                staged_cohorts,
            ).fetchall()
            protected_lots: set[tuple[str, str, str]] = set()
            for r_lot, r_cid, r_side, r_status, r_created, r_term, r_fill_sess in linked_rows:
                if not _created_on_or_before(r_created, session):
                    continue
                if r_status == "pending":
                    protected_lots.add((str(r_cid), str(r_lot), str(r_side)))
                    continue
                term_sess = (
                    str(r_fill_sess)
                    if r_fill_sess is not None
                    else _iso_session_date(r_term)
                )
                if term_sess is not None and term_sess > session:
                    protected_lots.add((str(r_cid), str(r_lot), str(r_side)))
            for cohort_id, lot_id, ticker, direction, open_qty in open_lots:
                cid, lid, d = str(cohort_id), str(lot_id), str(direction)
                req_side = "sell" if d == "long" else ("cover" if d == "short" else "")
                if not req_side or (cid, lid, req_side) not in protected_lots:
                    violations.append(
                        {
                            "code": "unprotected_open_lot",
                            "cohort": cid,
                            "lot_id": lid,
                            "ticker": str(ticker),
                            "direction": d,
                            "open_qty": int(open_qty),
                        }
                    )

    # (d) No non-finite (NaN/Inf) or negative prices in marks for session.
    mark_rows = conn.execute(
        """SELECT mark_id, ticker, open, high, low, close
           FROM marks
           WHERE session = ?
           ORDER BY ticker, mark_id""",
        (session,),
    ).fetchall()
    for mark_id, ticker, raw_open, raw_high, raw_low, raw_close in mark_rows:
        for field_name, raw_val, required in (
            ("open", raw_open, False),
            ("high", raw_high, False),
            ("low", raw_low, False),
            ("close", raw_close, True),
        ):
            if raw_val is None and not required:
                continue
            parsed_price = _parse_finite_decimal(raw_val)
            if parsed_price is None:
                violations.append(
                    {
                        "code": "invalid_mark_price",
                        "mark_id": str(mark_id),
                        "ticker": str(ticker),
                        "field": field_name,
                        "value": str(raw_val),
                        "reason": "non_finite_or_invalid",
                    }
                )
            elif parsed_price < 0:
                violations.append(
                    {
                        "code": "invalid_mark_price",
                        "mark_id": str(mark_id),
                        "ticker": str(ticker),
                        "field": field_name,
                        "value": str(raw_val),
                        "reason": "negative_price",
                    }
                )

    # (e) Outcome consistency with accounting_valid, staging_complete, input_coverage_valid, and strategy_health.
    if cohort_tuple:
        srun_rows = conn.execute(
            f"""SELECT cohort_id, valid
                FROM session_runs
                WHERE session = ? AND cohort_id IN ({placeholders})""",
            (session, *cohort_tuple),
        ).fetchall()
        valid_snaps = {
            str(r[0])
            for r in conn.execute(
                f"""SELECT cohort_id
                    FROM account_snapshots
                    WHERE session = ? AND valid = 1 AND cohort_id IN ({placeholders})""",
                (session, *cohort_tuple),
            ).fetchall()
        }
        db_staged_set = {
            str(r[0])
            for r in conn.execute(
                f"""SELECT DISTINCT cohort_id
                    FROM staging_runs
                    WHERE session = ? AND cohort_id IN ({placeholders})""",
                (session, *cohort_tuple),
            ).fetchall()
        }
    else:
        srun_rows = []
        valid_snaps = set()
        db_staged_set = set()

    has_any_run = bool(srun_rows)
    has_explicit_failure = any(not bool(r[1]) for r in srun_rows)
    valid_runs = {str(r[0]) for r in srun_rows if bool(r[1])}
    db_accounting_valid = bool(cohort_tuple) and all(
        c in valid_runs and c in valid_snaps for c in cohort_tuple
    )
    db_staging_complete = bool(cohort_tuple) and all(
        c in db_staged_set for c in cohort_tuple
    )

    issue_rows = conn.execute(
        """SELECT dependency_kind, payload_json
           FROM candidate_input_issues
           WHERE session = ? AND (? IS NULL OR epoch_id = ?)""",
        (session, epoch_id, epoch_id),
    ).fetchall()
    db_issues = [
        {
            "dependency_kind": str(r[0]),
            "reason_code": str(_safe_json_mapping(r[1]).get("reason_code", "unknown")),
        }
        for r in issue_rows
    ]
    db_staging_valid = db_staging_complete and (
        not db_issues or _short_history_only(db_issues)
    )

    health_statuses = [
        str(r[0])
        for r in conn.execute(
            """SELECT status
               FROM strategy_health
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)""",
            (session, epoch_id, epoch_id),
        ).fetchall()
    ]
    has_health_rows = bool(health_statuses)
    has_unhealthy_health = any(st not in _HEALTHY_STATUSES for st in health_statuses)

    committee_degraded = any(
        isinstance(status := _safe_json_mapping(r[0]).get("status"), Mapping)
        and bool(status.get("degraded"))
        for r in conn.execute(
            """SELECT payload_json
               FROM committee_decisions
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)""",
            (session, epoch_id, epoch_id),
        ).fetchall()
    )

    rep_accounting = bool(report.get("accounting_valid"))
    rep_staging_complete = bool(report.get("staging_complete"))
    rep_staging_valid = bool(report.get("staging_valid", db_staging_valid))
    rep_input_cov = bool(report.get("input_coverage_valid"))
    rep_source_failures = bool(report.get("source_health_failures"))
    rep_outcome = report.get("outcome")

    if rep_accounting != db_accounting_valid:
        violations.append(
            {
                "code": "outcome_consistency",
                "reason": "accounting_valid_mismatch",
                "expected": db_accounting_valid,
                "actual": rep_accounting,
            }
        )
    if rep_staging_complete != db_staging_complete:
        violations.append(
            {
                "code": "outcome_consistency",
                "reason": "staging_complete_mismatch",
                "expected": db_staging_complete,
                "actual": rep_staging_complete,
            }
        )
    if "staging_valid" in report and rep_staging_valid != db_staging_valid:
        violations.append(
            {
                "code": "outcome_consistency",
                "reason": "staging_valid_mismatch",
                "expected": db_staging_valid,
                "actual": rep_staging_valid,
            }
        )
    expected_input_cov = (
        epoch_id is not None
        and has_health_rows
        and not has_unhealthy_health
        and not rep_source_failures
    )
    if rep_input_cov != expected_input_cov:
        violations.append(
            {
                "code": "outcome_consistency",
                "reason": "input_coverage_valid_mismatch",
                "expected": expected_input_cov,
                "actual": rep_input_cov,
            }
        )
    if has_explicit_failure or (has_any_run and not db_accounting_valid):
        expected_outcome = "failed"
    elif epoch_id is not None and db_accounting_valid and db_staging_complete:
        expected_outcome = (
            "clean"
            if expected_input_cov and db_staging_valid and not committee_degraded
            else "degraded"
        )
    else:
        expected_outcome = "incomplete"
    if rep_outcome != expected_outcome:
        violations.append(
            {
                "code": "outcome_consistency",
                "reason": "outcome_mismatch",
                "expected_outcome": expected_outcome,
                "actual_outcome": str(rep_outcome),
            }
        )

    # (f) No duplicate consumed event_key opened by distinct entry intents within cooldown window.
    if cohort_tuple:
        cooldown = (
            _DEFAULT_REENTRY_COOLDOWN_DAYS
            if reentry_cooldown_days is None
            else max(0, int(reentry_cooldown_days))
        )
        window_start = (date.fromisoformat(session) - timedelta(days=cooldown)).isoformat()
        entry_rows = conn.execute(
            f"""SELECT DISTINCT f.cohort_id, s.event_key, f.session, f.intent_id
                FROM fills f
                JOIN order_intents i
                  ON i.intent_id = f.intent_id AND i.cohort_id = f.cohort_id
                JOIN intent_signals isg
                  ON isg.intent_id = f.intent_id AND isg.cohort_id = f.cohort_id
                JOIN signals s ON s.signal_id = isg.signal_id
                WHERE f.cohort_id IN ({placeholders})
                  AND f.side IN ('buy', 'short')
                  AND i.side IN ('buy', 'short')
                  AND i.status = 'filled'
                  AND f.session >= ?
                  AND f.session <= ?
                  AND s.event_key != ''
                ORDER BY f.cohort_id, s.event_key, f.session, f.intent_id""",
            (*cohort_tuple, window_start, session),
        ).fetchall()
        grouped: dict[tuple[str, str], dict[str, set[str]]] = {}
        for cohort_id, event_key, fill_session, intent_id in entry_rows:
            grouped.setdefault((str(cohort_id), str(event_key)), {}).setdefault(
                str(intent_id), set()
            ).add(str(fill_session))
        for (cohort_id, event_key), by_intent in sorted(grouped.items()):
            if len(by_intent) > 1 and any(
                session in fill_sessions for fill_sessions in by_intent.values()
            ):
                all_sessions = sorted(
                    {fs for fill_sessions in by_intent.values() for fs in fill_sessions}
                )
                violations.append(
                    {
                        "code": "duplicate_consumed_event_key",
                        "cohort": cohort_id,
                        "event_key": event_key,
                        "sessions": all_sessions,
                        "intent_ids": sorted(by_intent),
                        "cooldown_days": cooldown,
                    }
                )

    violations.sort(
        key=lambda item: (
            str(item.get("code", "")),
            str(item.get("cohort", "")),
            str(item.get("lot_id", "")),
            str(item.get("mark_id", "")),
            str(item.get("ticker", "")),
            str(item.get("event_key", "")),
            str(item.get("field", "")),
            str(item.get("reason", "")),
            json.dumps(item, sort_keys=True),
        )
    )
    return violations


def detect_quiet_anomalies(
    conn: sqlite3.Connection,
    *,
    session: str,
    epoch_id: str | None,
    cohorts: Sequence[str],
) -> list[dict[str, Any]]:
    """Compute informational rolling-window quiet anomalies up to and including ``session``."""
    cohort_tuple = tuple(str(c) for c in cohorts)
    placeholders = ",".join("?" for _ in cohort_tuple)
    anomalies: list[dict[str, Any]] = []

    valid_streak = _consecutive_valid_sessions_ending_at(
        conn, session=session, epoch_id=epoch_id, cohorts=cohort_tuple
    )

    health_rows = conn.execute(
        """SELECT session, strategy, status, payload_json
           FROM strategy_health
           WHERE session <= ? AND (? IS NULL OR epoch_id = ?)
           ORDER BY session DESC, strategy""",
        (session, epoch_id, epoch_id),
    ).fetchall()
    health_by_sess_strat: dict[tuple[str, str], list[tuple[str, int, bool]]] = {}
    unhealthy_by_sess: dict[str, set[str]] = {}
    health_sessions: set[str] = set()
    session_strategies: set[str] = set()
    disabled_on_session: set[str] = set()
    for raw_sess, raw_strat, raw_status, raw_payload in health_rows:
        sess = str(raw_sess)
        strat = str(raw_strat)
        status = str(raw_status)
        health_sessions.add(sess)
        payload = _safe_json_mapping(raw_payload)
        evidence = payload.get("evidence")
        ev_map = evidence if isinstance(evidence, Mapping) else {}
        raw_count = payload.get("signal_count", 0)
        sig_count = (
            raw_count
            if isinstance(raw_count, int) and not isinstance(raw_count, bool)
            else -1
        )
        off_season = _is_off_season_skipped_health(ev_map)
        health_by_sess_strat.setdefault((sess, strat), []).append(
            (status, sig_count, off_season)
        )
        if status not in _HEALTHY_STATUSES:
            unhealthy_by_sess.setdefault(sess, set()).add(strat)
        if sess == session:
            session_strategies.add(strat)
            if status == "disabled_by_policy":
                disabled_on_session.add(strat)

    # (a) strategy_zero_signal_streak: >= 5 consecutive valid sessions with 0 signals (excluding off-season).
    if len(valid_streak) >= _STRATEGY_ZERO_SIGNAL_STREAK_THRESHOLD:
        for strategy in sorted(session_strategies - disabled_on_session):
            zero_dates: list[str] = []
            for sess in valid_streak:
                entries = health_by_sess_strat.get((sess, strategy))
                if not entries:
                    break
                if all(
                    st == "legitimate_no_event" and cnt == 0 and not off_season
                    for st, cnt, off_season in entries
                ):
                    zero_dates.append(sess)
                else:
                    break
            if len(zero_dates) >= _STRATEGY_ZERO_SIGNAL_STREAK_THRESHOLD:
                anomalies.append(
                    {
                        "code": "strategy_zero_signal_streak",
                        "strategy": strategy,
                        "streak_sessions": len(zero_dates),
                        "threshold": _STRATEGY_ZERO_SIGNAL_STREAK_THRESHOLD,
                        "start_session": zero_dates[-1],
                        "end_session": zero_dates[0],
                    }
                )

    # (b) portfolio_zero_fill_streak: >= 10 consecutive valid sessions with 0 fills across all expected cohorts.
    if cohort_tuple and len(valid_streak) >= _PORTFOLIO_ZERO_FILL_STREAK_THRESHOLD:
        earliest = valid_streak[-1]
        fills_by_session = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"""SELECT session, COUNT(*)
                    FROM fills
                    WHERE session >= ? AND session <= ? AND cohort_id IN ({placeholders})
                    GROUP BY session""",
                (earliest, session, *cohort_tuple),
            ).fetchall()
        }
        zero_fill_dates: list[str] = []
        for sess in valid_streak:
            if fills_by_session.get(sess, 0) == 0:
                zero_fill_dates.append(sess)
            else:
                break
        if len(zero_fill_dates) >= _PORTFOLIO_ZERO_FILL_STREAK_THRESHOLD:
            anomalies.append(
                {
                    "code": "portfolio_zero_fill_streak",
                    "streak_sessions": len(zero_fill_dates),
                    "threshold": _PORTFOLIO_ZERO_FILL_STREAK_THRESHOLD,
                    "start_session": zero_fill_dates[-1],
                    "end_session": zero_fill_dates[0],
                }
            )

    # (c) intent_rejection_spike: total_terminal_due >= 4 and rejected / total_terminal_due >= 0.75 on session.
    if cohort_tuple:
        terminal_counts = {
            "filled": 0,
            "rejected": 0,
            "cancelled": 0,
            "expired": 0,
        }
        for (
            _cid,
            raw_status,
            price_rule,
            created_at,
            eligible_sess,
            terminal_at,
            fill_sess,
        ) in _query_session_intent_rows(conn, cohort_tuple, session=session):
            eff = _intent_status_for_session(
                status=raw_status,
                price_rule=price_rule,
                created_at=created_at,
                eligible_session=eligible_sess,
                terminal_at=terminal_at,
                fill_session=fill_sess,
                session=session,
            )
            if eff in terminal_counts:
                terminal_counts[eff] += 1
        total_terminal_due = sum(terminal_counts.values())
        rejected = terminal_counts["rejected"]
        if (
            total_terminal_due >= _INTENT_REJECTION_MIN_TERMINAL
            and rejected * _INTENT_REJECTION_RATIO_DEN
            >= total_terminal_due * _INTENT_REJECTION_RATIO_NUM
        ):
            anomalies.append(
                {
                    "code": "intent_rejection_spike",
                    "session": session,
                    "rejected": rejected,
                    "filled": terminal_counts["filled"],
                    "cancelled": terminal_counts["cancelled"],
                    "expired": terminal_counts["expired"],
                    "total_terminal_due": total_terminal_due,
                    "min_terminal_due": _INTENT_REJECTION_MIN_TERMINAL,
                    "threshold_ratio": "0.75",
                }
            )

    # (d) degraded_session_streak: >= 3 consecutive sessions with any non-healthy strategy_health status.
    run_sessions = (
        {
            str(r[0])
            for r in conn.execute(
                f"""SELECT DISTINCT session
                    FROM session_runs
                    WHERE session <= ? AND cohort_id IN ({placeholders})""",
                (session, *cohort_tuple),
            ).fetchall()
        }
        if cohort_tuple
        else set()
    )
    ordered_sessions = sorted(run_sessions | health_sessions, reverse=True)
    if ordered_sessions and ordered_sessions[0] == session:
        degraded_dates: list[str] = []
        degraded_strategies: set[str] = set()
        for sess in ordered_sessions:
            bad_strats = unhealthy_by_sess.get(sess)
            if bad_strats:
                degraded_dates.append(sess)
                degraded_strategies.update(bad_strats)
            else:
                break
        if len(degraded_dates) >= _DEGRADED_SESSION_STREAK_THRESHOLD:
            anomalies.append(
                {
                    "code": "degraded_session_streak",
                    "streak_sessions": len(degraded_dates),
                    "threshold": _DEGRADED_SESSION_STREAK_THRESHOLD,
                    "start_session": degraded_dates[-1],
                    "end_session": degraded_dates[0],
                    "strategies": sorted(degraded_strategies),
                }
            )

    anomalies.sort(
        key=lambda item: (
            str(item.get("code", "")),
            str(item.get("strategy", "")),
            str(item.get("session", "")),
        )
    )
    return anomalies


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
    sessions_limit: int | None = 5,
    expected_cohorts: Sequence[str] | None = None,
    config_path: str | Path | None = None,
    expected_config_sha256: str | None = None,
) -> dict[str, Any]:
    """Read deterministic generation status & recent sessions via one read-only SQL pass."""
    frozen_profile_invalid = False
    if expected_cohorts is None and config_path is not None:
        try:
            _, loaded_cfg, _ = read_generation_config_bytes(
                config_path,
                expected_file_sha256=expected_config_sha256,
                allow_legacy_keys=True,
            )
            expected_cohorts = tuple(c.name for c in build_cohorts_for_config(loaded_cfg))
        except (OSError, ValueError, TypeError, KeyError):
            frozen_profile_invalid = True
    cohorts = _resolve_expected_cohorts(expected_cohorts)
    result: dict[str, Any] = {
        "epoch_id": None,
        "epoch_status": None,
        "total_sessions": 0,
        "consecutive_valid_sessions": 0,
        "latest_session": None,
        "recent_sessions": [],
    }
    if frozen_profile_invalid:
        result["diagnostics"] = [{"code": "frozen_profile_invalid"}]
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
            where, snap_and, params = "", "", ()
        else:
            placeholders = ",".join("?" for _ in cohorts)
            where = f"WHERE cohort_id IN ({placeholders})"
            snap_and = f"AND cohort_id IN ({placeholders})"
            params = cohorts

        run_rows = conn.execute(
            f"""SELECT session,
                       SUM(CASE WHEN valid = 1 THEN 1 ELSE 0 END) AS valid_cohorts,
                       SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END) AS failed_cohorts
                FROM session_runs
                {where}
                GROUP BY session
                ORDER BY session DESC""",
            params,
        ).fetchall()
        staged_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                f"SELECT session, COUNT(DISTINCT cohort_id) AS n FROM staging_runs {where} GROUP BY session",
                params,
            ).fetchall()
        }
        fills_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                f"SELECT session, COUNT(*) AS n FROM fills {where} GROUP BY session",
                params,
            ).fetchall()
        }
        snap_valid_map = {
            str(r["session"]): int(r["n"])
            for r in conn.execute(
                f"SELECT session, COUNT(*) AS n FROM account_snapshots WHERE valid = 1 {snap_and} GROUP BY session",
                params,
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
    slice_rows = run_rows if sessions_limit is None else run_rows[: max(0, sessions_limit)]
    for r in slice_rows:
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
        "invariant_violations": [],
        "quiet_anomalies": [],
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
    reentry_cooldown_days: int = _DEFAULT_REENTRY_COOLDOWN_DAYS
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
            if expected_cohorts is None:
                cohorts = _resolve_expected_cohorts(
                    tuple(c.name for c in build_cohorts_for_config(loaded_cfg))
                )
            if getattr(loaded_cfg, "enabled_strategies", None):
                configured_strategies = tuple(sorted(str(s) for s in loaded_cfg.enabled_strategies))
            risk_disc = getattr(loaded_cfg, "risk_discipline", None)
            if risk_disc is not None and getattr(risk_disc, "reentry_cooldown_days", None) is not None:
                reentry_cooldown_days = int(risk_disc.reentry_cooldown_days)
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
        for (
            cid,
            raw_status,
            price_rule,
            created_at,
            eligible_sess,
            terminal_at,
            fill_sess,
        ) in _query_session_intent_rows(conn, cohorts, session=session):
            eff = _intent_status_for_session(
                status=raw_status,
                price_rule=price_rule,
                created_at=created_at,
                eligible_session=eligible_sess,
                terminal_at=terminal_at,
                fill_session=fill_sess,
                session=session,
            )
            if eff is None:
                continue
            bucket = intents_by_cohort.setdefault(
                cid,
                {
                    "pending": 0,
                    "filled": 0,
                    "cancelled": 0,
                    "rejected": 0,
                    "expired": 0,
                    "total": 0,
                },
            )
            if eff in bucket:
                bucket[eff] += 1
            bucket["total"] += 1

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

        # Decode strategy health & candidate issues inside the single read-only connection.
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

        violations = check_session_invariants(
            conn,
            session=session,
            epoch_id=epoch_id,
            cohorts=cohorts,
            report=report,
            reentry_cooldown_days=reentry_cooldown_days,
        )
        report["invariant_violations"] = violations
        for violation in violations:
            diagnose("tier1_invariant_violation", str(violation["code"]))

        report["quiet_anomalies"] = detect_quiet_anomalies(
            conn,
            session=session,
            epoch_id=epoch_id,
            cohorts=cohorts,
        )

    report["performance_claims_withheld"] = not (
        report["accounting_valid"]
        and report["staging_complete"]
        and report["outcome"] in {"clean", "degraded"}
        and not violations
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
    if report.get("invariant_violations"):
        lines.extend(["", "## Invariant violations", ""])
        for row in report["invariant_violations"]:
            lines.append(_format_invariant_violation_md(row))
    if report.get("quiet_anomalies"):
        lines.extend(["", "## Quiet anomalies", ""])
        for row in report["quiet_anomalies"]:
            lines.append(_format_quiet_anomaly_md(row))
    if report.get("diagnostics"):
        lines.extend(["", "## Diagnostics", ""])
        for row in report["diagnostics"]:
            suffix = f" ({row['scope']})" if "scope" in row else ""
            lines.append(f"- {row['code']}{suffix}")
    return "\n".join(lines) + "\n"


def _format_invariant_violation_md(row: Mapping[str, Any]) -> str:
    code = str(row.get("code", "unknown"))
    if code == "equity_conservation":
        if row.get("reason") == "net_equity_mismatch":
            return (
                f"- {code} ({row['cohort']}): expected net_equity {row['expected_net_equity']}, "
                f"actual {row['actual_net_equity']} (diff {row['diff']})."
            )
        fields = ", ".join(str(f) for f in row.get("invalid_fields") or ())
        return f"- {code} ({row['cohort']}): {row.get('reason', 'invalid')} ({fields})."
    if code == "lot_quantity_invalid":
        return (
            f"- {code} ({row['cohort']} / {row['lot_id']} {row['ticker']}): "
            f"{row.get('reason', 'invalid')} (open={row['open_qty']}, original={row['original_qty']})."
        )
    if code == "unprotected_open_lot":
        return (
            f"- {code} ({row['cohort']} / {row['lot_id']} {row['ticker']}): "
            f"open_qty={row['open_qty']} ({row['direction']}) lacks linked pending exit intent."
        )
    if code == "invalid_mark_price":
        return (
            f"- {code} ({row['ticker']} / {row['field']}): "
            f"{row.get('reason', 'invalid')} (value={row['value']})."
        )
    if code == "outcome_consistency":
        if row.get("reason") == "outcome_mismatch":
            return (
                f"- {code}: expected outcome {row['expected_outcome']}, "
                f"actual {row['actual_outcome']}."
            )
        return (
            f"- {code}: {row.get('reason', 'mismatch')} "
            f"(expected={row.get('expected')}, actual={row.get('actual')})."
        )
    if code == "duplicate_consumed_event_key":
        sessions = ", ".join(str(s) for s in row.get("sessions") or ())
        intents = row.get("intent_ids") or ()
        return (
            f"- {code} ({row['cohort']} / {row['event_key']}): "
            f"{len(intents)} entry intents within {row['cooldown_days']}d window ({sessions})."
        )
    return f"- {code}: {row.get('reason', 'violation')}."


def _format_quiet_anomaly_md(row: Mapping[str, Any]) -> str:
    code = str(row.get("code", "unknown"))
    if code == "strategy_zero_signal_streak":
        return (
            f"- {code} ({row['strategy']}): {row['streak_sessions']} consecutive valid sessions "
            f"with 0 signals ({row['start_session']}..{row['end_session']}; threshold {row['threshold']})."
        )
    if code == "portfolio_zero_fill_streak":
        return (
            f"- {code}: {row['streak_sessions']} consecutive valid sessions with 0 fills "
            f"across expected books ({row['start_session']}..{row['end_session']}; threshold {row['threshold']})."
        )
    if code == "intent_rejection_spike":
        return (
            f"- {code} ({row['session']}): {row['rejected']}/{row['total_terminal_due']} terminal "
            f"due intents rejected (threshold >= {row['threshold_ratio']} with >= {row['min_terminal_due']} due)."
        )
    if code == "degraded_session_streak":
        strats = ", ".join(str(s) for s in row.get("strategies") or ())
        return (
            f"- {code}: {row['streak_sessions']} consecutive sessions with non-healthy strategy health "
            f"({row['start_session']}..{row['end_session']}; strategies: {strats}; threshold {row['threshold']})."
        )
    return f"- {code}."


def write_operational_report(report: Mapping[str, Any], output_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``{session}-{generation_id}-operational-report.{json,md}``."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    basename = f"{report['session']}-{report['generation_id']}-operational-report"
    paths = {"json": output / f"{basename}.json", "markdown": output / f"{basename}.md"}
    atomic_write_text(paths["json"], json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n")
    atomic_write_text(paths["markdown"], render_operational_report(report))
    return paths
