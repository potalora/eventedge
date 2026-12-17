"""Single-pass read-only operational report builder & canonical invariant oracle.

Reads authoritative session facts in one read-only SQLite connection and writes
deterministic ``{session}-{gen_id}-operational-report.{json,md}`` artifacts.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from tradingagents.strategies.config import (
    RiskDisciplineConfig,
    build_cohorts_for_config,
    read_generation_config_bytes,
)
from tradingagents.strategies.metrics.models import (
    VALID_CANDIDATE_ISSUE_SEVERITIES,
    has_blocking_candidate_issues,
    infer_legacy_candidate_issue_severity,
    is_blocking_candidate_issue,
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
from tradingagents.strategies.orchestration.trading_calendar import (
    exchange_date,
    previous_session,
)
from tradingagents.strategies.state.generation_db import (
    GENERATION_DB_FILENAME,
    GenerationDB,
)
from tradingagents.strategies.state.ledger.corporate_actions import (
    parse_split_application_detail,
    parse_split_cil_realized_pnl,
    scale_split_quantity,
)

EXPECTED_COHORTS: tuple[str, ...] = CANONICAL_COHORTS
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_HEALTHY_STATUSES = frozenset({"signals", "legitimate_no_event", "disabled_by_policy"})
_ACTIVE_HEALTHY_STATUSES = frozenset({"signals", "legitimate_no_event"})
_VALID_EXIT_PRICE_RULES = frozenset({"resting_stop", "next_session_open"})
_DEFAULT_REENTRY_COOLDOWN_SESSIONS: int = RiskDisciplineConfig().reentry_cooldown_days
_ZERO = Decimal("0")
_ZERO_SIGNAL_STREAK = 5
_ZERO_FILL_STREAK = 10
_REJECTION_MIN_TERMINAL = 4
_REJECTION_RATIO_NUM = 3
_REJECTION_RATIO_DEN = 4
_TIER_MIN_VALUE_REJECTION_MIN = 2
_TIER_MIN_VALUE_REJECTION_RATIO_NUM = 1
_TIER_MIN_VALUE_REJECTION_RATIO_DEN = 2
_DEGRADED_STREAK = 3
_CANDIDATE_EXCLUSION_SPIKE_MIN = 2
_COHORT_SIZE_TIER_RE = re.compile(r"^horizon_[A-Za-z0-9-]+_size_([A-Za-z0-9]+)$")
_TIER_SORT_ORDER: dict[str, int] = {"5k": 0, "10k": 1, "50k": 2, "100k": 3}
_SNAPSHOT_DEC_FIELDS = (
    "cash",
    "long_market_value",
    "short_liability",
    "dividend_receivable",
    "dividend_cash",
    "realized_pnl",
    "slippage_cost",
    "commission_cost",
    "other_fees",
    "borrow_cost",
    "financing_cost",
    "gross_equity",
    "net_equity",
    "high_water_mark",
)


def _resolve_expected_cohorts(expected_cohorts: Sequence[str] | None) -> tuple[str, ...]:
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


def parse_cohort_size_tier(cohort_id: str) -> str | None:
    """Parse size tier (e.g. ``'5k'``, ``'100k'``) strictly from ``horizon_<h>_size_<tier>``."""
    if not isinstance(cohort_id, str):
        return None
    match = _COHORT_SIZE_TIER_RE.fullmatch(cohort_id)
    return match.group(1) if match else None


def _tier_sort_key(tier: str) -> tuple[int, str]:
    return (_TIER_SORT_ORDER.get(tier, len(_TIER_SORT_ORDER)), tier)


def _group_cohorts_by_size_tier(cohorts: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Group cohorts by parsed size tier only when >= 2 distinct tiers exist."""
    grouped: dict[str, list[str]] = {}
    for cid in cohorts:
        name = str(cid)
        tier = parse_cohort_size_tier(name)
        if tier is not None:
            grouped.setdefault(tier, []).append(name)
    if len(grouped) < 2:
        return {}
    return {tier: tuple(grouped[tier]) for tier in sorted(grouped, key=_tier_sort_key)}


def _is_min_position_value_rejection(terminal_reason: Any) -> bool:
    return isinstance(terminal_reason, str) and terminal_reason.startswith("min_position_value:")


def _build_tier_execution_summary(
    cohorts_by_tier: Mapping[str, tuple[str, ...]],
    intents_by_cohort: Mapping[str, Mapping[str, int]],
    min_value_rejected_by_cohort: Mapping[str, int],
    open_lots_by_cohort: Mapping[str, int],
) -> dict[str, dict[str, int]]:
    return {
        tier: {
            "cohorts": len(tier_cohorts),
            "filled": sum(int(intents_by_cohort.get(c, {}).get("filled", 0)) for c in tier_cohorts),
            "rejected": sum(int(intents_by_cohort.get(c, {}).get("rejected", 0)) for c in tier_cohorts),
            "min_position_value_rejected": sum(int(min_value_rejected_by_cohort.get(c, 0)) for c in tier_cohorts),
            "cancelled": sum(int(intents_by_cohort.get(c, {}).get("cancelled", 0)) for c in tier_cohorts),
            "expired": sum(int(intents_by_cohort.get(c, {}).get("expired", 0)) for c in tier_cohorts),
            "open_lots": sum(int(open_lots_by_cohort.get(c, 0)) for c in tier_cohorts),
        }
        for tier, tier_cohorts in cohorts_by_tier.items()
    }


def _parse_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _safe_json_map(raw: Any) -> Mapping[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(str(r[1]) == column for r in conn.execute(f"PRAGMA table_info({table})"))


def _iso_session_date(raw: Any) -> str | None:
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
        return exchange_date(parsed).isoformat()
    return parsed.date().isoformat()


def _created_on_or_before(raw_created_at: Any, session: str) -> bool:
    if raw_created_at == "0":
        return True
    created = _iso_session_date(raw_created_at)
    return created is not None and created <= session


def _is_committee_degraded(payload: Mapping[str, Any]) -> bool:
    status = payload.get("status")
    if isinstance(status, Mapping):
        return bool(status.get("degraded")) or status.get("status") == "degraded"
    return status == "degraded"


def _horizon_from_policy_id(policy_id: str) -> str:
    text = policy_id.strip()
    if not text:
        return ""
    if text.startswith("foundation-"):
        return text[len("foundation-"):].strip()
    if ":" in text:
        return text.rsplit(":", 1)[-1].strip()
    return text


def _is_off_season_skipped(evidence: Mapping[str, Any]) -> bool:
    if evidence.get("off_season_skipped") is True:
        return True
    src_cov = evidence.get("source_coverage")
    if not isinstance(src_cov, Mapping):
        return False
    for cov in src_cov.values():
        if not isinstance(cov, Mapping):
            continue
        if cov.get("off_season_skipped") is True:
            return True
        crops = cov.get("crops")
        if isinstance(crops, Mapping) and crops and all(
            isinstance(item, Mapping) and item.get("off_season_skipped") is True
            for item in crops.values()
        ):
            return True
    return False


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
    """Return an intent's effective status on ``session`` (historical-safe)."""
    if status == "pending":
        return "pending" if (eligible_session == session or _created_on_or_before(created_at, session)) else None
    term_sess = fill_session or _iso_session_date(terminal_at) or eligible_session
    if price_rule == "resting_stop":
        if term_sess == session:
            return status
        return "pending" if term_sess > session and _created_on_or_before(created_at, session) else None
    if eligible_session == session:
        return status
    if eligible_session > session and term_sess > session and _created_on_or_before(created_at, session):
        return "pending"
    return None


def _empty_intent_bucket() -> dict[str, int]:
    return {"pending": 0, "filled": 0, "cancelled": 0, "rejected": 0, "expired": 0, "total": 0}


def _collect_intent_telemetry_by_cohort(
    conn: sqlite3.Connection, cohorts: tuple[str, ...], session: str
) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """Bounded single-JOIN scan of order_intents affecting ``session``."""
    if not cohorts:
        return {}, {}
    ph = ",".join("?" for _ in cohorts)
    # 23:59:59 EST is session+1 04:59:59Z, so substr(created_at,1,10) <= session+1 bounds ET <= session.
    utc_created_upper = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
    has_terminal_at = _column_exists(conn, "order_intents", "terminal_at")
    has_terminal_reason = _column_exists(conn, "order_intents", "terminal_reason")
    term_select = "i.terminal_at" if has_terminal_at else "NULL"
    reason_select = "i.terminal_reason" if has_terminal_reason else "''"
    term_pred = (
        "OR i.terminal_at >= ? OR (i.eligible_session > ? AND i.terminal_at IS NULL AND f.session IS NULL)"
        if has_terminal_at
        else "OR (i.eligible_session > ? AND f.session IS NULL)"
    )
    params = (
        (*cohorts, session, utc_created_upper, session, session, session)
        if has_terminal_at
        else (*cohorts, session, utc_created_upper, session, session)
    )
    rows = conn.execute(
        f"""SELECT i.cohort_id, i.status, i.price_rule, i.created_at,
                   i.eligible_session, {term_select}, {reason_select}, f.session
            FROM order_intents i
            LEFT JOIN fills f
              ON f.intent_id = i.intent_id AND f.cohort_id = i.cohort_id
            WHERE i.cohort_id IN ({ph})
              AND (
                  i.status = 'pending'
                  OR i.eligible_session = ?
                  OR (
                      (i.created_at = '0' OR substr(i.created_at, 1, 10) <= ?)
                      AND (
                          f.session >= ?
                          {term_pred}
                      )
                  )
              )""",
        params,
    ).fetchall()
    out: dict[str, dict[str, int]] = {}
    min_value_rejected: dict[str, int] = {}
    for cid, status, price_rule, created_at, elig_sess, term_at, term_reason, fill_sess in rows:
        eff = _intent_status_for_session(
            status=str(status),
            price_rule=str(price_rule),
            created_at=created_at,
            eligible_session=str(elig_sess),
            terminal_at=term_at,
            fill_session=None if fill_sess is None else str(fill_sess),
            session=session,
        )
        if eff is None:
            continue
        cohort_key = str(cid)
        bucket = out.setdefault(cohort_key, _empty_intent_bucket())
        if eff in bucket:
            bucket[eff] += 1
        bucket["total"] += 1
        if eff == "rejected" and _is_min_position_value_rejection(term_reason):
            min_value_rejected[cohort_key] = min_value_rejected.get(cohort_key, 0) + 1
    return out, min_value_rejected


def _collect_intents_by_cohort(
    conn: sqlite3.Connection, cohorts: tuple[str, ...], session: str
) -> dict[str, dict[str, int]]:
    intents_by_cohort, _ = _collect_intent_telemetry_by_cohort(conn, cohorts, session)
    return intents_by_cohort


def _derive_session_outcome(
    *,
    epoch_id: str | None,
    has_any_run: bool,
    has_explicit_failure: bool,
    accounting_valid: bool,
    staging_complete: bool,
    staging_valid: bool,
    input_coverage_valid: bool,
    committee_degraded: bool,
    has_invariant_violations: bool = False,
) -> str:
    """Single source of truth for session outcome; Tier-1 violations fail closed."""
    if has_invariant_violations or has_explicit_failure or (has_any_run and not accounting_valid):
        return "failed"
    if epoch_id is not None and accounting_valid and staging_complete:
        return (
            "clean"
            if input_coverage_valid and staging_valid and not committee_degraded
            else "degraded"
        )
    return "incomplete"


def _select_snapshots(
    conn: sqlite3.Connection, cohorts: tuple[str, ...], session: str
) -> dict[str, dict[str, Any]]:
    if not cohorts:
        return {}
    ph = ",".join("?" for _ in cohorts)
    div_expr = (
        "dividend_receivable"
        if _column_exists(conn, "account_snapshots", "dividend_receivable")
        else "'0'"
    )
    cols = (
        "cohort_id",
        "valid",
        "invalid_reason",
        "cash",
        "long_market_value",
        "short_liability",
        "dividend_receivable",
        "dividend_cash",
        "realized_pnl",
        "unrealized_pnl",
        "slippage_cost",
        "commission_cost",
        "other_fees",
        "borrow_cost",
        "financing_cost",
        "gross_equity",
        "net_equity",
        "high_water_mark",
    )
    rows = conn.execute(
        f"""SELECT cohort_id, valid, invalid_reason, cash, long_market_value,
                   short_liability, {div_expr}, dividend_cash, realized_pnl,
                   unrealized_pnl, slippage_cost, commission_cost, other_fees,
                   borrow_cost, financing_cost, gross_equity, net_equity, high_water_mark
            FROM account_snapshots
            WHERE session = ? AND cohort_id IN ({ph})
            ORDER BY cohort_id""",
        (session, *cohorts),
    ).fetchall()
    return {str(r[0]): dict(zip(cols, r)) for r in rows}


def _query_session_completeness(
    conn: sqlite3.Connection,
    *,
    cohorts: tuple[str, ...],
    filter_cohorts: bool = True,
    max_session: str | None = None,
    epoch_id: str | None = None,
) -> tuple[list[tuple[str, int, int]], dict[str, int], dict[str, int], list[str]]:
    """Shared session completeness reader for status & quiet-anomaly rolling streaks."""
    clauses: list[str] = []
    params: list[Any] = []
    if max_session is not None:
        clauses.append("session <= ?")
        params.append(max_session)
    if filter_cohorts:
        if not cohorts:
            return [], {}, {}, []
        clauses.append(f"cohort_id IN ({','.join('?' for _ in cohorts)})")
        params.extend(cohorts)
    base_where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    run_rows = [
        (str(r[0]), int(r[1]), int(r[2]))
        for r in conn.execute(
            f"""SELECT session,
                       SUM(CASE WHEN valid = 1 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END)
                FROM session_runs {base_where}
                GROUP BY session ORDER BY session DESC""",
            params,
        ).fetchall()
    ]
    ep_clauses = list(clauses)
    ep_params = list(params)
    if epoch_id is not None:
        ep_clauses.append("epoch_id = ?")
        ep_params.append(epoch_id)
    ep_where = ("WHERE " + " AND ".join(ep_clauses)) if ep_clauses else ""

    staged_map = {
        str(r[0]): int(r[1])
        for r in conn.execute(
            f"SELECT session, COUNT(DISTINCT cohort_id) FROM staging_runs {ep_where} GROUP BY session",
            ep_params,
        ).fetchall()
    }
    snap_clauses = ["valid = 1", *ep_clauses]
    snap_valid_map = {
        str(r[0]): int(r[1])
        for r in conn.execute(
            f"SELECT session, COUNT(DISTINCT cohort_id) FROM account_snapshots WHERE {' AND '.join(snap_clauses)} GROUP BY session",
            ep_params,
        ).fetchall()
    }
    total = len(cohorts)
    valid_streak: list[str] = []
    for sess, valid_c, failed_c in run_rows:
        if (
            valid_c == total
            and failed_c == 0
            and staged_map.get(sess, 0) == total
            and snap_valid_map.get(sess, 0) == total
        ):
            valid_streak.append(sess)
        else:
            break
    return run_rows, staged_map, snap_valid_map, valid_streak


def _sum_dec_by_cohort(
    conn: sqlite3.Connection,
    sql: str,
    params: Sequence[Any],
    *,
    table: str,
    violations: list[dict[str, Any]],
) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for cid, raw in conn.execute(sql, params):
        key = str(cid)
        val = _parse_dec(raw)
        if val is None:
            violations.append(
                {"code": "equity_conservation", "cohort": key, "field": table, "reason": "non_finite_ledger_amount"}
            )
        else:
            totals[key] = totals.get(key, _ZERO) + val
    return totals


def _reconcile_snapshots(
    conn: sqlite3.Connection,
    *,
    session: str,
    cohorts: tuple[str, ...],
    snapshots: Mapping[str, Mapping[str, Any]],
    marks_close: Mapping[str, Decimal],
    open_lots: Sequence[tuple[str, str, str, str, int]],
    latest_cohorts: set[str],
    strict_ledger: bool,
) -> list[dict[str, Any]]:
    if not cohorts or not snapshots:
        return []
    ph = ",".join("?" for _ in cohorts)
    violations: list[dict[str, Any]] = []

    cash_totals: dict[str, Decimal] = {}
    div_cash_totals: dict[str, Decimal] = {}
    split_cil_realized_totals: dict[str, Decimal] = {}
    cash_cohorts: set[str] = set()
    for cid, ev_type, raw_amt, raw_detail in conn.execute(
        f"""SELECT cohort_id, event_type, amount, detail FROM cash_events
            WHERE cohort_id IN ({ph}) AND (session IS NULL OR session <= ?)""",
        (*cohorts, session),
    ):
        key = str(cid)
        cash_cohorts.add(key)
        amt = _parse_dec(raw_amt)
        if amt is None:
            violations.append(
                {"code": "equity_conservation", "cohort": key, "field": "cash_events", "reason": "non_finite_ledger_amount"}
            )
        else:
            cash_totals[key] = cash_totals.get(key, _ZERO) + amt
            ev_name = str(ev_type)
            if ev_name == "dividend":
                div_cash_totals[key] = div_cash_totals.get(key, _ZERO) + amt
            elif ev_name == "split_cash_in_lieu":
                try:
                    cil_pnl = parse_split_cil_realized_pnl(raw_detail)
                except (ValueError, TypeError, json.JSONDecodeError):
                    violations.append(
                        {"code": "equity_conservation", "cohort": key, "field": "split_cash_in_lieu", "reason": "invalid_split_cil_detail"}
                    )
                else:
                    split_cil_realized_totals[key] = split_cil_realized_totals.get(key, _ZERO) + cil_pnl
    enforce_cash = strict_ledger or bool(cash_cohorts)

    div_recv_totals = _sum_dec_by_cohort(
        conn,
        f"""SELECT cohort_id, amount FROM dividend_receivables
            WHERE cohort_id IN ({ph}) AND session <= ?
              AND (settled_session IS NULL OR settled_session > ?)""",
        (*cohorts, session, session),
        table="dividend_receivables",
        violations=violations,
    )
    realized_totals = _sum_dec_by_cohort(
        conn,
        f"""SELECT lc.cohort_id, lc.realized_pnl
            FROM lot_closures lc JOIN fills f ON f.fill_id = lc.fill_id
            WHERE lc.cohort_id IN ({ph}) AND f.session <= ?""",
        (*cohorts, session),
        table="lot_closures",
        violations=violations,
    )
    for key, cil_pnl in split_cil_realized_totals.items():
        realized_totals[key] = realized_totals.get(key, _ZERO) + cil_pnl
    slip_totals: dict[str, Decimal] = {}
    comm_totals: dict[str, Decimal] = {}
    fee_totals: dict[str, Decimal] = {}
    for cid, raw_slip, raw_comm, raw_fee in conn.execute(
        f"SELECT cohort_id, slippage, commission, other_fees FROM fills WHERE cohort_id IN ({ph}) AND session <= ?",
        (*cohorts, session),
    ):
        key = str(cid)
        for target, col_name, raw in (
            (slip_totals, "fills.slippage", raw_slip),
            (comm_totals, "fills.commission", raw_comm),
            (fee_totals, "fills.other_fees", raw_fee),
        ):
            val = _parse_dec(raw)
            if val is None:
                violations.append(
                    {"code": "equity_conservation", "cohort": key, "field": col_name, "reason": "non_finite_ledger_amount"}
                )
            else:
                target[key] = target.get(key, _ZERO) + val
    borrow_totals = _sum_dec_by_cohort(
        conn,
        f"SELECT cohort_id, amount FROM borrow_accruals WHERE cohort_id IN ({ph}) AND session <= ?",
        (*cohorts, session),
        table="borrow_accruals",
        violations=violations,
    )
    financing_totals = _sum_dec_by_cohort(
        conn,
        f"SELECT cohort_id, amount FROM financing_accruals WHERE cohort_id IN ({ph}) AND session <= ?",
        (*cohorts, session),
        table="financing_accruals",
        violations=violations,
    )

    lmv_live: dict[str, Decimal] = {}
    short_live: dict[str, Decimal] = {}
    missing_mark_cohorts: set[str] = set()
    for cid, lot_id, ticker, direction, open_qty in open_lots:
        if cid not in latest_cohorts or cid not in snapshots:
            continue
        close = marks_close.get(ticker)
        if close is None:
            missing_mark_cohorts.add(cid)
            violations.append(
                {"code": "equity_conservation", "cohort": cid, "lot_id": lot_id, "ticker": ticker, "reason": "missing_mark_for_open_lot"}
            )
            continue
        val = Decimal(open_qty) * close
        if direction == "long":
            lmv_live[cid] = lmv_live.get(cid, _ZERO) + val
        elif direction == "short":
            short_live[cid] = short_live.get(cid, _ZERO) + val

    for cid in sorted(snapshots):
        snap = snapshots[cid]
        dec: dict[str, Decimal] = {}
        bad: list[str] = []
        for field in _SNAPSHOT_DEC_FIELDS:
            parsed = _parse_dec(snap.get(field, "0"))
            if parsed is None:
                bad.append(field)
            else:
                dec[field] = parsed
        if bad:
            violations.append(
                {"code": "equity_conservation", "cohort": cid, "reason": "non_finite_or_invalid_decimal", "invalid_fields": sorted(bad)}
            )
            continue

        def _check_eq(field: str, expected: Decimal, reason: str) -> None:
            actual = dec[field]
            if actual != expected:
                violations.append(
                    {
                        "code": "equity_conservation",
                        "cohort": cid,
                        "field": field,
                        "reason": reason,
                        "expected": str(expected),
                        "actual": str(actual),
                        "diff": str(actual - expected),
                    }
                )

        _check_eq(
            "net_equity",
            dec["cash"] + dec["long_market_value"] - dec["short_liability"] + dec["dividend_receivable"],
            "net_equity_mismatch",
        )
        cum_costs = (
            dec["slippage_cost"]
            + dec["commission_cost"]
            + dec["other_fees"]
            + dec["borrow_cost"]
            + dec["financing_cost"]
        )
        if enforce_cash or dec["gross_equity"] != _ZERO:
            _check_eq("gross_equity", dec["net_equity"] + cum_costs, "gross_equity_mismatch")
        if enforce_cash:
            _check_eq("cash", cash_totals.get(cid, _ZERO), "cash_events_mismatch")
            _check_eq("dividend_cash", div_cash_totals.get(cid, _ZERO), "dividend_cash_mismatch")
            if dec["high_water_mark"] < dec["net_equity"]:
                violations.append(
                    {
                        "code": "equity_conservation",
                        "cohort": cid,
                        "field": "high_water_mark",
                        "reason": "high_water_mark_below_net_equity",
                        "expected": str(dec["net_equity"]),
                        "actual": str(dec["high_water_mark"]),
                    }
                )
        _check_eq("dividend_receivable", div_recv_totals.get(cid, _ZERO), "dividend_receivable_mismatch")
        _check_eq("realized_pnl", realized_totals.get(cid, _ZERO), "realized_pnl_mismatch")
        _check_eq("slippage_cost", slip_totals.get(cid, _ZERO), "slippage_cost_mismatch")
        _check_eq("commission_cost", comm_totals.get(cid, _ZERO), "commission_cost_mismatch")
        _check_eq("other_fees", fee_totals.get(cid, _ZERO), "other_fees_mismatch")
        _check_eq("borrow_cost", borrow_totals.get(cid, _ZERO), "borrow_cost_mismatch")
        _check_eq("financing_cost", financing_totals.get(cid, _ZERO), "financing_cost_mismatch")
        if cid in latest_cohorts and cid not in missing_mark_cohorts:
            _check_eq("long_market_value", lmv_live.get(cid, _ZERO), "long_market_value_mismatch")
            _check_eq("short_liability", short_live.get(cid, _ZERO), "short_liability_mismatch")
    return violations


def check_session_invariants(
    conn: sqlite3.Connection,
    *,
    session: str,
    epoch_id: str | None,
    cohorts: Sequence[str],
    report: Mapping[str, Any] | None = None,
    reentry_cooldown_days: int | None = None,
    snapshots_by_cohort: Mapping[str, Mapping[str, Any]] | None = None,
    staged_cohorts: Collection[str] | None = None,
    strict_ledger: bool = False,
) -> list[dict[str, Any]]:
    """Canonical deterministic Tier-1 accounting and structural invariant oracle."""
    cohort_tuple = tuple(str(c) for c in cohorts)
    ph = ",".join("?" for _ in cohort_tuple)
    violations: list[dict[str, Any]] = []

    # (d) Strictly positive finite mark prices on session.
    marks_close: dict[str, Decimal] = {}
    for mark_id, ticker, raw_o, raw_h, raw_l, raw_c in conn.execute(
        "SELECT mark_id, ticker, open, high, low, close FROM marks WHERE session = ? ORDER BY ticker, mark_id",
        (session,),
    ):
        tkr = str(ticker)
        for field, raw, req in (("open", raw_o, False), ("high", raw_h, False), ("low", raw_l, False), ("close", raw_c, True)):
            if raw is None and not req:
                continue
            val = _parse_dec(raw)
            if val is None or val <= _ZERO:
                violations.append(
                    {
                        "code": "invalid_mark_price",
                        "mark_id": str(mark_id),
                        "ticker": tkr,
                        "field": field,
                        "value": str(raw),
                        "reason": "non_finite_or_invalid" if val is None else "non_positive_price",
                    }
                )
            elif field == "close":
                marks_close[tkr] = val

    if cohort_tuple:
        # Mutable lots.open_qty reflects each cohort's latest session; never mis-audit t < max_session.
        max_sess: dict[str, str] = {}
        for cid, ms in conn.execute(
            f"""SELECT cohort_id, MAX(session) FROM (
                    SELECT cohort_id, session FROM session_runs WHERE cohort_id IN ({ph})
                    UNION ALL
                    SELECT cohort_id, session FROM account_snapshots WHERE cohort_id IN ({ph})
                    UNION ALL
                    SELECT cohort_id, session FROM fills WHERE cohort_id IN ({ph})
                ) GROUP BY cohort_id""",
            (*cohort_tuple, *cohort_tuple, *cohort_tuple),
        ):
            if ms is not None:
                max_sess[str(cid)] = str(ms)
        latest_cohorts = {c for c in cohort_tuple if max_sess.get(c, session) <= session}

        lot_rows = conn.execute(
            f"""SELECT l.cohort_id, l.lot_id, l.ticker, l.direction,
                       l.original_qty, l.open_qty, f.quantity
                FROM lots l
                LEFT JOIN fills f ON f.fill_id = l.fill_id
                WHERE l.cohort_id IN ({ph}) AND l.opened_session <= ?
                ORDER BY l.cohort_id, l.lot_id""",
            (*cohort_tuple, session),
        ).fetchall()
        open_lots = [
            (str(r[0]), str(r[1]), str(r[2]), str(r[3]), int(r[5]))
            for r in lot_rows
            if int(r[5]) > 0
        ]

        # (a) Cross-table & intra-row exact Decimal snapshot conservation.
        snapshots = (
            snapshots_by_cohort
            if snapshots_by_cohort is not None
            else _select_snapshots(conn, cohort_tuple, session)
        )
        violations.extend(
            _reconcile_snapshots(
                conn,
                session=session,
                cohorts=cohort_tuple,
                snapshots=snapshots,
                marks_close=marks_close,
                open_lots=open_lots,
                latest_cohorts=latest_cohorts,
                strict_ledger=strict_ledger,
            )
        )

        # (b) Lot quantity bounds & exact split-adjusted closure conservation.
        has_lot_actions = _table_exists(conn, "lot_action_applications")
        splits_by_lot: dict[str, list[tuple[str, str, Decimal, dict[str, Any] | None]]] = {}
        bad_split_detail_lots: set[str] = set()
        if has_lot_actions:
            for lid, split_sess, action_id, raw_ratio, raw_detail in conn.execute(
                f"""SELECT a.lot_id, ca.session, ca.action_id, ca.ratio, a.detail
                    FROM lot_action_applications a
                    JOIN corporate_actions ca ON ca.action_id = a.action_id
                    JOIN lots l ON l.lot_id = a.lot_id
                    WHERE ca.action_type = 'split' AND l.cohort_id IN ({ph})
                    ORDER BY ca.session, a.applied_at, ca.action_id""",
                cohort_tuple,
            ):
                ratio = _parse_dec(raw_ratio)
                if ratio is not None and ratio > _ZERO:
                    try:
                        parsed_detail = parse_split_application_detail(raw_detail)
                    except (ValueError, TypeError, json.JSONDecodeError):
                        bad_split_detail_lots.add(str(lid))
                        continue
                    splits_by_lot.setdefault(str(lid), []).append(
                        (str(split_sess), str(action_id), ratio, parsed_detail)
                    )
        closures_by_lot: dict[str, list[tuple[int, str]]] = {}
        for lid, qty, fill_sess in conn.execute(
            f"""SELECT lc.lot_id, lc.quantity, f.session
                FROM lot_closures lc JOIN fills f ON f.fill_id = lc.fill_id
                WHERE lc.cohort_id IN ({ph})""",
            cohort_tuple,
        ):
            closures_by_lot.setdefault(str(lid), []).append((int(qty), str(fill_sess)))

        for r_cid, r_lid, r_tkr, _r_dir, r_orig, r_open, r_fill_qty in lot_rows:
            cid, lid, tkr, orig, open_q = str(r_cid), str(r_lid), str(r_tkr), int(r_orig), int(r_open)
            base = {"code": "lot_quantity_invalid", "cohort": cid, "lot_id": lid, "ticker": tkr, "original_qty": orig, "open_qty": open_q}
            if open_q < 0:
                violations.append({**base, "reason": "negative_open_qty"})
            if orig <= 0:
                violations.append(
                    {
                        **base,
                        "reason": "non_positive_original_qty" if orig == 0 else "negative_original_qty",
                    }
                )
            elif open_q > orig:
                violations.append({**base, "reason": "open_qty_exceeds_original_qty"})
            if lid in bad_split_detail_lots:
                violations.append({**base, "reason": "invalid_split_application_detail"})
                continue
            if has_lot_actions and orig > 0:
                closures = closures_by_lot.get(lid, ())
                if any(q < 0 for q, _ in closures):
                    violations.append({**base, "reason": "negative_closed_qty"})
                else:
                    lot_splits = splits_by_lot.get(lid, ())
                    has_fractional = any(d is not None for _, _, _, d in lot_splits)
                    if has_fractional and r_fill_qty is None:
                        violations.append(
                            {**base, "reason": "missing_entry_fill_for_fractional_split"}
                        )
                    elif has_fractional and r_fill_qty is not None:
                        qty_walk = int(r_fill_qty)
                        sessions_all = sorted(
                            {s for s, _, _, _ in lot_splits} | {fs for _, fs in closures}
                        )
                        invalid_walk = False
                        for ev_sess in sessions_all:
                            for sp_sess, _aid, ratio, dmap in lot_splits:
                                if sp_sess != ev_sess:
                                    continue
                                if qty_walk < 0:
                                    invalid_walk = True
                                    break
                                floored, exp_rem = scale_split_quantity(qty_walk, ratio)
                                if dmap is None:
                                    if exp_rem != _ZERO:
                                        invalid_walk = True
                                        break
                                    qty_walk = floored
                                else:
                                    rem = _parse_dec(dmap.get("remainder"))
                                    exp_new = dmap.get("new_open_qty")
                                    exp_old = dmap.get("old_open_qty")
                                    if (
                                        rem is None
                                        or rem < _ZERO
                                        or rem >= Decimal("1")
                                        or not isinstance(exp_new, int)
                                        or isinstance(exp_new, bool)
                                        or exp_new != floored
                                        or rem != exp_rem
                                        or (
                                            exp_old is not None
                                            and (
                                                not isinstance(exp_old, int)
                                                or isinstance(exp_old, bool)
                                                or exp_old != qty_walk
                                            )
                                        )
                                    ):
                                        invalid_walk = True
                                        break
                                    qty_walk = floored
                            if invalid_walk:
                                break
                            for q, fs in closures:
                                if fs == ev_sess:
                                    qty_walk -= q
                        if invalid_walk or qty_walk != open_q:
                            violations.append(
                                {**base, "reason": "lot_closure_quantity_mismatch", "expected_open_qty": str(qty_walk)}
                            )
                    else:
                        adj_closed = _ZERO
                        for q, fs in closures:
                            scaled = Decimal(q)
                            for split_sess, _aid, ratio, _dmap in lot_splits:
                                if split_sess > fs:
                                    scaled *= ratio
                            adj_closed += scaled
                        if adj_closed >= orig and open_q != 0:
                            violations.append({**base, "reason": "closed_lot_nonzero_open_qty", "closed_qty": str(adj_closed)})
                        elif 0 <= open_q <= orig and Decimal(open_q) + adj_closed != Decimal(orig):
                            violations.append({**base, "reason": "lot_closure_quantity_mismatch", "closed_qty": str(adj_closed)})

        # (c) Latest-session staged open lots: exact SUM(eil.quantity) == open_qty, valid price_rule & stop_price > 0.
        if staged_cohorts is not None:
            staged_set = set(staged_cohorts)
        elif report is not None and isinstance(report.get("cohorts"), Mapping) and report["cohorts"]:
            staged_set = {
                c for c in cohort_tuple
                if isinstance(report["cohorts"].get(c), Mapping) and report["cohorts"][c].get("staging_complete") is True
            }
        elif report is not None and report.get("staging_complete") is True:
            staged_set = set(cohort_tuple)
        else:
            staged_set = {
                str(r[0])
                for r in conn.execute(
                    f"SELECT DISTINCT cohort_id FROM staging_runs WHERE session = ? AND cohort_id IN ({ph})",
                    (session, *cohort_tuple),
                )
            }
        check_exit_cohorts = tuple(sorted(staged_set & latest_cohorts))
        if check_exit_cohorts and _table_exists(conn, "exit_intent_lots"):
            cph = ",".join("?" for _ in check_exit_cohorts)
            covered_qty: dict[tuple[str, str, str], int] = {}
            for r_lot, r_cid, r_side, r_rule, r_stop, r_created, r_qty in conn.execute(
                f"""SELECT eil.lot_id, i.cohort_id, i.side, i.price_rule, i.stop_price,
                           i.created_at, eil.quantity
                    FROM exit_intent_lots eil
                    JOIN order_intents i ON i.intent_id = eil.intent_id
                    WHERE i.cohort_id IN ({cph}) AND i.status = 'pending'""",
                check_exit_cohorts,
            ):
                qty = int(r_qty)
                rule = str(r_rule)
                if qty <= 0 or rule not in _VALID_EXIT_PRICE_RULES or not _created_on_or_before(r_created, session):
                    continue
                if rule == "resting_stop":
                    sp = _parse_dec(r_stop)
                    if sp is None or sp <= _ZERO:
                        continue
                key = (str(r_cid), str(r_lot), str(r_side))
                covered_qty[key] = covered_qty.get(key, 0) + qty
            for cid, lid, ticker, direction, open_qty in open_lots:
                if cid not in staged_set or cid not in latest_cohorts:
                    continue
                req_side = "sell" if direction == "long" else ("cover" if direction == "short" else "")
                linked_qty = covered_qty.get((cid, lid, req_side), 0) if req_side else 0
                if linked_qty != open_qty:
                    violations.append(
                        {
                            "code": "unprotected_open_lot",
                            "cohort": cid,
                            "lot_id": lid,
                            "ticker": ticker,
                            "direction": direction,
                            "open_qty": open_qty,
                            "covered_qty": linked_qty,
                        }
                    )

        # (e) Generation-wide duplicate consumed event_key across distinct filled entry intents.
        dup_keys = conn.execute(
            f"""SELECT f.cohort_id, s.event_key
                FROM fills f
                JOIN order_intents i ON i.intent_id = f.intent_id AND i.cohort_id = f.cohort_id
                JOIN intent_signals isg ON isg.intent_id = f.intent_id AND isg.cohort_id = f.cohort_id
                JOIN signals s ON s.signal_id = isg.signal_id
                WHERE f.cohort_id IN ({ph}) AND f.session <= ?
                  AND f.side IN ('buy', 'short') AND i.side IN ('buy', 'short')
                  AND i.status = 'filled' AND s.event_key != ''
                GROUP BY f.cohort_id, s.event_key
                HAVING COUNT(DISTINCT f.intent_id) > 1
                ORDER BY f.cohort_id, s.event_key""",
            (*cohort_tuple, session),
        ).fetchall()
        for r_cid, r_ek in dup_keys:
            cid, ek = str(r_cid), str(r_ek)
            detail = conn.execute(
                """SELECT DISTINCT f.session, f.intent_id
                   FROM fills f
                   JOIN order_intents i ON i.intent_id = f.intent_id AND i.cohort_id = f.cohort_id
                   JOIN intent_signals isg ON isg.intent_id = f.intent_id AND isg.cohort_id = f.cohort_id
                   JOIN signals s ON s.signal_id = isg.signal_id
                   WHERE f.cohort_id = ? AND s.event_key = ? AND f.session <= ?
                     AND f.side IN ('buy', 'short') AND i.side IN ('buy', 'short')
                     AND i.status = 'filled'
                   ORDER BY f.session, f.intent_id""",
                (cid, ek, session),
            ).fetchall()
            violations.append(
                {
                    "code": "duplicate_consumed_event_key",
                    "cohort": cid,
                    "event_key": ek,
                    "sessions": sorted({str(r[0]) for r in detail}),
                    "intent_ids": sorted({str(r[1]) for r in detail}),
                }
            )

        # (f) XNYS trading-session stop-loss reentry cooldown (matches PortfolioLedger.cooling_tickers).
        cooldown = (
            _DEFAULT_REENTRY_COOLDOWN_SESSIONS
            if reentry_cooldown_days is None
            else max(0, int(reentry_cooldown_days))
        )
        if cooldown > 0:
            entries_today = conn.execute(
                f"""SELECT DISTINCT f.cohort_id, s.ticker, f.intent_id, f.fill_id
                    FROM fills f
                    JOIN intent_signals isg ON isg.intent_id = f.intent_id AND isg.cohort_id = f.cohort_id
                    JOIN signals s ON s.signal_id = isg.signal_id
                    WHERE f.cohort_id IN ({ph}) AND f.session = ? AND f.side IN ('buy', 'short')
                    ORDER BY f.cohort_id, s.ticker, f.intent_id""",
                (*cohort_tuple, session),
            ).fetchall()
            if entries_today:
                start_d = date.fromisoformat(session)
                for _ in range(cooldown - 1):
                    start_d = previous_session(start_d)
                window_start = start_d.isoformat()
                stops_by_ct: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
                meta_select = (
                    "i.meta_json"
                    if _column_exists(conn, "order_intents", "meta_json")
                    else "'{}'"
                )
                for r_cid, r_tkr, r_sess, r_iid, r_fid, r_rule, r_meta in conn.execute(
                    f"""SELECT DISTINCT f.cohort_id, s.ticker, f.session, f.intent_id,
                               f.fill_id, i.price_rule, {meta_select}
                        FROM fills f
                        JOIN order_intents i ON i.intent_id = f.intent_id AND i.cohort_id = f.cohort_id
                        JOIN intent_signals isg ON isg.intent_id = f.intent_id AND isg.cohort_id = f.cohort_id
                        JOIN signals s ON s.signal_id = isg.signal_id
                        WHERE f.cohort_id IN ({ph})
                          AND f.session >= ? AND f.session <= ?
                          AND f.side IN ('sell', 'cover')
                        ORDER BY f.session, f.intent_id""",
                    (*cohort_tuple, window_start, session),
                ):
                    reason = str(_safe_json_map(r_meta).get("exit_reason", "")).strip().lower()
                    if str(r_rule) == "resting_stop" or reason == "stop_loss":
                        stops_by_ct.setdefault((str(r_cid), str(r_tkr)), []).append(
                            (str(r_sess), str(r_iid), str(r_fid))
                        )
                if stops_by_ct:
                    same_day_closes = {
                        (str(r[0]), str(r[1]))
                        for r in conn.execute(
                            f"""SELECT l.fill_id, lc.fill_id
                                FROM lot_closures lc JOIN lots l ON l.lot_id = lc.lot_id
                                WHERE lc.cohort_id IN ({ph}) AND l.opened_session = ?""",
                            (*cohort_tuple, session),
                        )
                    }
                    for r_cid, r_tkr, r_eiid, r_efid in entries_today:
                        cid, tkr, eiid, efid = str(r_cid), str(r_tkr), str(r_eiid), str(r_efid)
                        prior_stops = [
                            (ss, siid)
                            for ss, siid, sfid in stops_by_ct.get((cid, tkr), ())
                            if siid != eiid and not (ss == session and (efid, sfid) in same_day_closes)
                        ]
                        if prior_stops:
                            stop_sess, stop_iid = prior_stops[-1]
                            violations.append(
                                {
                                    "code": "reentry_cooldown_violation",
                                    "cohort": cid,
                                    "ticker": tkr,
                                    "entry_intent_id": eiid,
                                    "stop_session": stop_sess,
                                    "stop_intent_id": stop_iid,
                                    "cooldown_sessions": cooldown,
                                }
                            )

    # Standalone report-outcome check (skipped inside build_operational_report, which calls _derive_session_outcome directly).
    if report is not None and "outcome" in report:
        if cohort_tuple:
            run_cnt, fail_cnt = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(CASE WHEN valid = 0 THEN 1 ELSE 0 END), 0) FROM session_runs WHERE session = ? AND cohort_id IN ({ph})",
                (session, *cohort_tuple),
            ).fetchone()
        else:
            run_cnt, fail_cnt = 0, 0
        unhealthy_health = (
            conn.execute(
                """SELECT 1 FROM strategy_health
                   WHERE session = ? AND (? IS NULL OR epoch_id = ?)
                     AND status NOT IN ('signals', 'legitimate_no_event', 'disabled_by_policy')
                   LIMIT 1""",
                (session, epoch_id, epoch_id),
            ).fetchone()
            is not None
        )
        comm_deg = any(
            _is_committee_degraded(_safe_json_map(r[0]))
            for r in conn.execute(
                """SELECT payload_json FROM committee_decisions
                   WHERE session = ? AND (? IS NULL OR epoch_id = ?)
                     AND payload_json LIKE '%"degraded"%'""",
                (session, epoch_id, epoch_id),
            )
        )
        expected_outcome = _derive_session_outcome(
            epoch_id=epoch_id,
            has_any_run=bool(run_cnt),
            has_explicit_failure=bool(fail_cnt),
            accounting_valid=bool(report.get("accounting_valid")),
            staging_complete=bool(report.get("staging_complete")),
            staging_valid=bool(report.get("staging_valid", report.get("staging_complete"))),
            input_coverage_valid=bool(report.get("input_coverage_valid")) and not unhealthy_health,
            committee_degraded=comm_deg,
            has_invariant_violations=bool(violations),
        )
        if report.get("outcome") != expected_outcome:
            violations.append(
                {
                    "code": "outcome_consistency",
                    "reason": "outcome_mismatch",
                    "expected_outcome": expected_outcome,
                    "actual_outcome": str(report.get("outcome")),
                }
            )

    violations.sort(
        key=lambda item: (
            str(item.get("code", "")),
            str(item.get("cohort", "")),
            str(item.get("lot_id", "")),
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
    intents_by_cohort: Mapping[str, Mapping[str, int]] | None = None,
    min_value_rejected_by_cohort: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Informational rolling-window quiet anomalies (never flips session outcome)."""
    cohort_tuple = tuple(str(c) for c in cohorts)
    ph = ",".join("?" for _ in cohort_tuple)
    anomalies: list[dict[str, Any]] = []

    run_rows, _, _, raw_streak = _query_session_completeness(
        conn, cohorts=cohort_tuple, max_session=session, epoch_id=epoch_id
    )
    valid_streak = raw_streak if raw_streak and raw_streak[0] == session else []

    # (a) strategy_zero_signal_streak: >= 5 consecutive valid sessions (bounded to valid_streak).
    if len(valid_streak) >= _ZERO_SIGNAL_STREAK:
        earliest_valid = valid_streak[-1]
        by_ss: dict[tuple[str, str], list[tuple[str, int, bool]]] = {}
        active_strats: set[str] = set()
        disabled_strats: set[str] = set()
        for r_sess, r_strat, r_status, r_payload in conn.execute(
            """SELECT session, strategy, status, payload_json FROM strategy_health
               WHERE session >= ? AND session <= ? AND (? IS NULL OR epoch_id = ?)""",
            (earliest_valid, session, epoch_id, epoch_id),
        ):
            sess, strat, st = str(r_sess), str(r_strat), str(r_status)
            if sess == session:
                active_strats.add(strat)
                if st == "disabled_by_policy":
                    disabled_strats.add(strat)
            if st == "legitimate_no_event":
                payload = _safe_json_map(r_payload)
                rc = payload.get("signal_count", 0)
                cnt = rc if isinstance(rc, int) and not isinstance(rc, bool) else -1
                ev = payload.get("evidence")
                ev_map = ev if isinstance(ev, Mapping) else {}
                off_season = _is_off_season_skipped(ev_map)
                raw_disc = ev_map.get("discovered_count")
                feed_active = (
                    isinstance(raw_disc, int)
                    and not isinstance(raw_disc, bool)
                    and raw_disc > 0
                )
            else:
                cnt, off_season, feed_active = -1, False, False
            by_ss.setdefault((sess, strat), []).append((st, cnt, off_season or feed_active))
        for strat in sorted(active_strats - disabled_strats):
            zero_dates: list[str] = []
            for sess in valid_streak:
                entries = by_ss.get((sess, strat))
                if entries and all(st == "legitimate_no_event" and cnt == 0 and not off for st, cnt, off in entries):
                    zero_dates.append(sess)
                else:
                    break
            if len(zero_dates) >= _ZERO_SIGNAL_STREAK:
                anomalies.append(
                    {
                        "code": "strategy_zero_signal_streak",
                        "strategy": strat,
                        "streak_sessions": len(zero_dates),
                        "threshold": _ZERO_SIGNAL_STREAK,
                        "start_session": zero_dates[-1],
                        "end_session": zero_dates[0],
                    }
                )

    # (b) portfolio_zero_fill_streak: >= 10 consecutive valid sessions with 0 fills across expected cohorts.
    if cohort_tuple and len(valid_streak) >= _ZERO_FILL_STREAK:
        filled_sessions = {
            str(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT session FROM fills WHERE session >= ? AND session <= ? AND cohort_id IN ({ph})",
                (valid_streak[-1], session, *cohort_tuple),
            )
        }
        zero_fill_dates: list[str] = []
        for sess in valid_streak:
            if sess not in filled_sessions:
                zero_fill_dates.append(sess)
            else:
                break
        if len(zero_fill_dates) >= _ZERO_FILL_STREAK:
            anomalies.append(
                {
                    "code": "portfolio_zero_fill_streak",
                    "streak_sessions": len(zero_fill_dates),
                    "threshold": _ZERO_FILL_STREAK,
                    "start_session": zero_fill_dates[-1],
                    "end_session": zero_fill_dates[0],
                }
            )

    # (c) intent_rejection_spike: total_terminal_due >= 4 and rejected / total_terminal_due >= 0.75.
    # (c2) size_tier_min_value_rejection_spike (>= 2 distinct size tiers): per-tier
    # min_position_value_rejected >= 2 and min_position_value_rejected / total_terminal_due >= 0.50.
    if cohort_tuple:
        cohorts_by_tier = _group_cohorts_by_size_tier(cohort_tuple)
        if intents_by_cohort is None and min_value_rejected_by_cohort is None:
            buckets, min_val_buckets = _collect_intent_telemetry_by_cohort(conn, cohort_tuple, session)
        else:
            if intents_by_cohort is None or (cohorts_by_tier and min_value_rejected_by_cohort is None):
                queried_buckets, queried_min_val = _collect_intent_telemetry_by_cohort(conn, cohort_tuple, session)
            else:
                queried_buckets, queried_min_val = {}, {}
            buckets = intents_by_cohort if intents_by_cohort is not None else queried_buckets
            min_val_buckets = (
                min_value_rejected_by_cohort if min_value_rejected_by_cohort is not None else queried_min_val
            )
        counts = {k: sum(int(buckets.get(c, {}).get(k, 0)) for c in cohort_tuple) for k in ("filled", "rejected", "cancelled", "expired")}
        total_due = sum(counts.values())
        if total_due >= _REJECTION_MIN_TERMINAL and counts["rejected"] * _REJECTION_RATIO_DEN >= total_due * _REJECTION_RATIO_NUM:
            anomalies.append(
                {
                    "code": "intent_rejection_spike",
                    "session": session,
                    **counts,
                    "total_terminal_due": total_due,
                    "min_terminal_due": _REJECTION_MIN_TERMINAL,
                    "threshold_ratio": "0.75",
                }
            )
        for tier, tier_cohorts in cohorts_by_tier.items():
            tier_counts = {
                k: sum(int(buckets.get(c, {}).get(k, 0)) for c in tier_cohorts)
                for k in ("filled", "rejected", "cancelled", "expired")
            }
            tier_total_due = sum(tier_counts.values())
            tier_min_val_rej = sum(int(min_val_buckets.get(c, 0)) for c in tier_cohorts)
            if (
                tier_min_val_rej >= _TIER_MIN_VALUE_REJECTION_MIN
                and tier_total_due > 0
                and tier_min_val_rej * _TIER_MIN_VALUE_REJECTION_RATIO_DEN
                >= tier_total_due * _TIER_MIN_VALUE_REJECTION_RATIO_NUM
            ):
                anomalies.append(
                    {
                        "code": "size_tier_min_value_rejection_spike",
                        "tier": tier,
                        "session": session,
                        "min_position_value_rejected": tier_min_val_rej,
                        "rejected": tier_counts["rejected"],
                        "filled": tier_counts["filled"],
                        "total_terminal_due": tier_total_due,
                        "threshold_ratio": "0.50",
                    }
                )

    # (d) degraded_session_streak: >= 3 consecutive sessions with unhealthy strategy_health,
    # blocking candidate_input_issues (non-isolated), or committee_decisions degraded status.
    unhealthy_strats: dict[str, set[str]] = {}
    for r_sess, r_strat in conn.execute(
        """SELECT DISTINCT session, strategy FROM strategy_health
           WHERE session <= ? AND (? IS NULL OR epoch_id = ?)
             AND status NOT IN ('signals', 'legitimate_no_event', 'disabled_by_policy')""",
        (session, epoch_id, epoch_id),
    ):
        unhealthy_strats.setdefault(str(r_sess), set()).add(str(r_strat))
    issue_degraded_sessions: set[str] = set()
    for r_sess, r_dep_kind, r_payload in conn.execute(
        """SELECT session, dependency_kind, payload_json FROM candidate_input_issues
           WHERE session <= ? AND (? IS NULL OR epoch_id = ?)""",
        (session, epoch_id, epoch_id),
    ):
        payload = _safe_json_map(r_payload)
        issue_entry: dict[str, Any] = {
            "dependency_kind": str(r_dep_kind),
            "reason_code": str(payload.get("reason_code", "")),
        }
        if "severity" in payload:
            issue_entry["severity"] = payload["severity"]
        if is_blocking_candidate_issue(issue_entry):
            issue_degraded_sessions.add(str(r_sess))
    committee_degraded_sessions = {
        str(r[0])
        for r in conn.execute(
            """SELECT session, payload_json FROM committee_decisions
               WHERE session <= ? AND (? IS NULL OR epoch_id = ?)
                 AND payload_json LIKE '%"degraded"%'""",
            (session, epoch_id, epoch_id),
        )
        if _is_committee_degraded(_safe_json_map(r[1]))
    }
    degraded_set = set(unhealthy_strats) | issue_degraded_sessions | committee_degraded_sessions
    if session in degraded_set:
        health_sessions = {
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT session FROM strategy_health WHERE session <= ? AND (? IS NULL OR epoch_id = ?)",
                (session, epoch_id, epoch_id),
            )
        }
        ordered = sorted({r[0] for r in run_rows} | health_sessions | degraded_set, reverse=True)
        deg_dates: list[str] = []
        deg_strats: set[str] = set()
        deg_causes: set[str] = set()
        for sess in ordered:
            if sess not in degraded_set:
                break
            deg_dates.append(sess)
            if sess in unhealthy_strats:
                deg_strats.update(unhealthy_strats[sess])
                deg_causes.add("strategy_health")
            if sess in issue_degraded_sessions:
                deg_causes.add("candidate_input_issues")
            if sess in committee_degraded_sessions:
                deg_causes.add("committee_degraded")
        if len(deg_dates) >= _DEGRADED_STREAK:
            anomalies.append(
                {
                    "code": "degraded_session_streak",
                    "streak_sessions": len(deg_dates),
                    "threshold": _DEGRADED_STREAK,
                    "start_session": deg_dates[-1],
                    "end_session": deg_dates[0],
                    "causes": sorted(deg_causes),
                    "strategies": sorted(deg_strats),
                }
            )

    # (e) govt_contracts_unreviewed_top_award: purely informational notice when govt_contracts
    # cleanly skips an admitted unverified_recipient_issuer award on the target session.
    unreviewed_horizons: set[str] = set()
    unreviewed_award_ids: set[str] = set()
    unreviewed_max_count = 0
    unreviewed_matched = False
    for r_status, r_payload in conn.execute(
        """SELECT status, payload_json FROM strategy_health
           WHERE session = ? AND strategy = 'govt_contracts'
             AND (? IS NULL OR epoch_id = ?)
           ORDER BY health_id""",
        (session, epoch_id, epoch_id),
    ):
        if str(r_status) not in _ACTIVE_HEALTHY_STATUSES:
            continue
        payload = _safe_json_map(r_payload)
        ev = payload.get("evidence")
        if not isinstance(ev, Mapping):
            continue
        reasons = ev.get("non_actionable_reasons")
        if (
            not isinstance(reasons, Sequence)
            or isinstance(reasons, (str, bytes))
            or "unverified_recipient_issuer" not in reasons
        ):
            continue
        unreviewed_matched = True
        horizon = _horizon_from_policy_id(str(payload.get("policy_id", "")))
        if horizon:
            unreviewed_horizons.add(horizon)
        raw_cnt = ev.get("unreviewed_award_count")
        if type(raw_cnt) is int and raw_cnt > unreviewed_max_count:
            unreviewed_max_count = raw_cnt
        for key in ("unreviewed_award_ids", "award_ids"):
            raw_ids = ev.get(key)
            if isinstance(raw_ids, Sequence) and not isinstance(raw_ids, (str, bytes)):
                for aid in raw_ids:
                    if isinstance(aid, str) and aid.strip():
                        unreviewed_award_ids.add(aid.strip())
        single_aid = ev.get("award_id")
        if isinstance(single_aid, str) and single_aid.strip():
            unreviewed_award_ids.add(single_aid.strip())
        manifest = ev.get("admission_manifest")
        if isinstance(manifest, Mapping):
            admitted = manifest.get("admitted")
            if isinstance(admitted, Sequence) and not isinstance(admitted, (str, bytes)):
                only_unverified = set(reasons) == {"unverified_recipient_issuer"}
                admitted_unv = 0
                for row in admitted:
                    if not isinstance(row, Mapping):
                        continue
                    is_unv_row = row.get("non_actionable_reason") == "unverified_recipient_issuer" or (
                        only_unverified
                        and row.get("journal_only") is True
                        and row.get("ticker") == ""
                    )
                    if not is_unv_row:
                        continue
                    admitted_unv += 1
                    row_aid = row.get("award_id")
                    if isinstance(row_aid, str) and row_aid.strip():
                        unreviewed_award_ids.add(row_aid.strip())
                if admitted_unv > unreviewed_max_count:
                    unreviewed_max_count = admitted_unv
    if unreviewed_matched:
        entry: dict[str, Any] = {
            "code": "govt_contracts_unreviewed_top_award",
            "strategy": "govt_contracts",
            "session": session,
            "horizons": sorted(unreviewed_horizons),
            "count": max(1, len(unreviewed_award_ids), unreviewed_max_count),
        }
        if unreviewed_award_ids:
            entry["award_ids"] = sorted(unreviewed_award_ids)
        anomalies.append(entry)

    # (f) candidate_exclusion_spike: purely informational notice when isolated candidate
    # exclusions on the target session exceed 50% of (isolated + surviving directional).
    isolated_ticker_set: set[str] = set()
    for r_ticker, r_dep_kind, r_payload in conn.execute(
        """SELECT ticker, dependency_kind, payload_json FROM candidate_input_issues
           WHERE session = ? AND (? IS NULL OR epoch_id = ?)""",
        (session, epoch_id, epoch_id),
    ):
        payload = _safe_json_map(r_payload)
        issue_entry = {
            "dependency_kind": str(r_dep_kind),
            "reason_code": str(payload.get("reason_code", "")),
        }
        if "severity" in payload:
            issue_entry["severity"] = payload["severity"]
        if not is_blocking_candidate_issue(issue_entry):
            tkr = str(r_ticker).strip().upper()
            if tkr:
                isolated_ticker_set.add(tkr)
    isolated_tickers = len(isolated_ticker_set)
    if isolated_tickers >= _CANDIDATE_EXCLUSION_SPIKE_MIN:
        surviving_directional_tickers = int(
            conn.execute(
                """SELECT COUNT(DISTINCT UPPER(TRIM(ticker))) FROM signals
                   WHERE reference_session = ? AND (? IS NULL OR epoch_id = ?)
                     AND direction IN ('long', 'short') AND TRIM(ticker) != ''""",
                (session, epoch_id, epoch_id),
            ).fetchone()[0]
        )
        if isolated_tickers > surviving_directional_tickers:
            anomalies.append(
                {
                    "code": "candidate_exclusion_spike",
                    "session": session,
                    "isolated_tickers": isolated_tickers,
                    "surviving_directional_tickers": surviving_directional_tickers,
                    "threshold_ratio": "0.50",
                }
            )

    anomalies.sort(
        key=lambda item: (
            str(item.get("code", "")),
            str(item.get("strategy", "")),
            _tier_sort_key(str(item["tier"])) if "tier" in item else (-1, ""),
            str(item.get("session", "")),
        )
    )
    return anomalies


def _select_epoch_id(conn: sqlite3.Connection, generation: str, session: str) -> str | None:
    rows = conn.execute(
        """SELECT epoch_id FROM metric_epochs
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
        run_rows, staged_map, snap_valid_map, valid_streak = _query_session_completeness(
            conn, cohorts=cohorts, filter_cohorts=expected_cohorts is not None
        )
        if expected_cohorts is None:
            fills_where, fills_params = "", ()
        else:
            fills_where = f"WHERE cohort_id IN ({','.join('?' for _ in cohorts)})"
            fills_params = cohorts
        fills_map = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"SELECT session, COUNT(*) FROM fills {fills_where} GROUP BY session",
                fills_params,
            ).fetchall()
        }

    total_cohorts = len(cohorts)
    result["total_sessions"] = len(run_rows)
    if run_rows:
        result["latest_session"] = run_rows[0][0]
    result["consecutive_valid_sessions"] = len(valid_streak)
    slice_rows = run_rows if sessions_limit is None else run_rows[: max(0, sessions_limit)]
    result["recent_sessions"] = [
        {
            "session": sess,
            "valid_cohorts": v,
            "failed_cohorts": f,
            "staged_cohorts": (st := staged_map.get(sess, 0)),
            "valid_snapshots": (sn := snap_valid_map.get(sess, 0)),
            "fills": fills_map.get(sess, 0),
            "complete": v == total_cohorts and f == 0 and st == total_cohorts and sn == total_cohorts,
        }
        for sess, v, f in slice_rows
    ]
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
            )
        }
        staged_runs = {
            str(r["cohort_id"])
            for r in conn.execute(
                "SELECT DISTINCT cohort_id FROM staging_runs WHERE session = ?",
                (trading_date,),
            )
        }
    return expected <= valid_runs and expected <= staged_runs


def history_entry_from_report(report: Mapping[str, Any], *, elapsed_s: float) -> dict[str, Any]:
    """Derive a ``manifest.json`` run-history entry directly from an operational report."""
    has_violations = bool(report.get("invariant_violations"))
    outcome = "failed" if has_violations else str(report["outcome"])
    entry: dict[str, Any] = {
        "date": str(report["session"]),
        "action": "daily",
        "outcome": outcome,
        "success": outcome == "clean" and not has_violations,
        "execution_valid": bool(report["accounting_valid"]) and not has_violations,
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
    failed = sorted(name for name, row in cohorts.items() if not row.get("accounting_valid"))
    if outcome == "failed" and failed:
        entry["error"] = f"{len(failed)}/{len(cohorts)} cohorts failed: {', '.join(failed)}"
    elif outcome == "failed" and has_violations:
        codes = sorted({str(v.get("code", "unknown")) for v in report["invariant_violations"]})
        entry["error"] = f"tier1 invariant violation: {', '.join(codes)}"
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
    reentry_cooldown = _DEFAULT_REENTRY_COOLDOWN_SESSIONS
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
                reentry_cooldown = int(risk_disc.reentry_cooldown_days)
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
            )
        }
        staging_rows = conn.execute(
            "SELECT cohort_id, policy_id FROM staging_runs WHERE session = ?",
            (session,),
        ).fetchall()
        staging_cohorts = {str(r["cohort_id"]) for r in staging_rows}
        staging_policy_ids = sorted({str(r["policy_id"]) for r in staging_rows if str(r["policy_id"] or "")})
        snapshots = _select_snapshots(conn, cohorts, session)

        fills_by_cohort: dict[str, dict[str, int]] = {}
        for r in conn.execute(
            "SELECT cohort_id, side, COUNT(*) AS n FROM fills WHERE session = ? GROUP BY cohort_id, side",
            (session,),
        ):
            bucket = fills_by_cohort.setdefault(str(r["cohort_id"]), {"entries": 0, "exits": 0, "total": 0})
            cnt = int(r["n"])
            bucket["entries" if str(r["side"]) in {"buy", "short"} else "exits"] += cnt
            bucket["total"] += cnt

        intents_by_cohort, min_value_rejected_by_cohort = _collect_intent_telemetry_by_cohort(
            conn, cohorts, session
        )
        cohorts_by_tier = _group_cohorts_by_size_tier(cohorts)
        open_lots_by_cohort: dict[str, int] = {}
        if cohorts_by_tier:
            ph = ",".join("?" for _ in cohorts)
            open_lots_by_cohort = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    f"""SELECT cohort_id, COUNT(*)
                        FROM lots
                        WHERE cohort_id IN ({ph}) AND opened_session <= ? AND open_qty > 0
                        GROUP BY cohort_id""",
                    (*cohorts, session),
                )
            }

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
            """SELECT health_id, strategy, status, payload_json
               FROM strategy_health
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)
               ORDER BY strategy, health_id""",
            (session, epoch_id, epoch_id),
        ).fetchall()
        issue_rows = conn.execute(
            """SELECT issue_id, dependency_kind, ticker, payload_json
               FROM candidate_input_issues
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)
               ORDER BY ticker, dependency_kind, issue_id""",
            (session, epoch_id, epoch_id),
        ).fetchall()
        committee_degraded = any(
            _is_committee_degraded(_safe_json_map(r["payload_json"]))
            for r in conn.execute(
                """SELECT payload_json FROM committee_decisions
                   WHERE session = ? AND (? IS NULL OR epoch_id = ?)
                     AND payload_json LIKE '%"degraded"%'""",
                (session, epoch_id, epoch_id),
            )
        )

        health_records: list[dict[str, Any]] = []
        source_failures: list[dict[str, Any]] = []
        disabled: dict[str, str] = {}
        present_scopes: set[tuple[str, str]] = set()
        for r in health_rows:
            payload = _safe_json_map(r["payload_json"])
            evidence = payload.get("evidence", {})
            ev_map = evidence if isinstance(evidence, Mapping) else {}
            policy_id = str(payload.get("policy_id", ""))
            status, strategy = str(r["status"]), str(r["strategy"])
            present_scopes.add((policy_id, strategy))
            health_records.append({"policy_id": policy_id, "strategy": strategy, "status": status, "evidence": ev_map})
            if status == "disabled_by_policy":
                disabled[strategy] = str(ev_map.get("reason", "disabled"))
            elif status not in _HEALTHY_STATUSES:
                errors = ev_map.get("provider_errors", {})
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
            expected_strats = configured_strategies or tuple(sorted(ACTIVE_STRATEGY_NAMES))
            for policy_id in staging_policy_ids:
                for strategy in expected_strats:
                    if (policy_id, strategy) not in present_scopes:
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

        default_affected = sorted(set(session_runs) | staging_cohorts) or list(cohorts)
        candidate_issues: list[dict[str, Any]] = []
        for r in issue_rows:
            payload = _safe_json_map(r["payload_json"])
            dep_kind = str(r["dependency_kind"])
            reason_code = str(payload.get("reason_code", "unknown"))
            if "severity" in payload:
                raw_sev = payload["severity"]
                severity = (
                    raw_sev
                    if isinstance(raw_sev, str) and raw_sev in VALID_CANDIDATE_ISSUE_SEVERITIES
                    else "provider_outage"
                )
            else:
                severity = infer_legacy_candidate_issue_severity(dep_kind, reason_code)
            raw_affected = payload.get("affected_cohorts")
            candidate_issues.append(
                {
                    "issue_id": str(r["issue_id"]),
                    "dependency_kind": dep_kind,
                    "reason_code": reason_code,
                    "severity": severity,
                    "ticker": str(r["ticker"]),
                    "detail": str(payload.get("detail", "")),
                    "affected_cohorts": sorted(str(c) for c in raw_affected) if raw_affected else list(default_affected),
                }
            )
        report["candidate_input_issues"] = candidate_issues

        cohorts_out: dict[str, dict[str, Any]] = {}
        has_any_run = False
        has_explicit_failure = False
        staging_issues_ok = not has_blocking_candidate_issues(candidate_issues)
        for name in cohorts:
            srun = session_runs.get(name)
            snap = snapshots.get(name)
            if srun is not None:
                has_any_run = True
                if not srun["valid"]:
                    has_explicit_failure = True
            acct_valid = bool(srun is not None and srun["valid"] and snap is not None and bool(snap["valid"]))
            staged = name in staging_cohorts
            cohorts_out[name] = {
                "accounting_valid": acct_valid,
                "invalid_reason": (srun["invalid_reason"] if srun else "") or ("" if snap is None else str(snap["invalid_reason"] or "")),
                "staging_complete": staged,
                "staging_valid": staged and staging_issues_ok,
                "net_equity": None if snap is None else str(snap["net_equity"]),
                "cash": None if snap is None else str(snap["cash"]),
                "realized_pnl": None if snap is None else str(snap["realized_pnl"]),
                "unrealized_pnl": None if snap is None else str(snap["unrealized_pnl"]),
                "fills": fills_by_cohort.get(name, {"entries": 0, "exits": 0, "total": 0}),
                "order_intents": intents_by_cohort.get(name, _empty_intent_bucket()),
            }

        report["cohorts"] = cohorts_out
        if cohorts_by_tier:
            report["tier_execution_summary"] = _build_tier_execution_summary(
                cohorts_by_tier,
                intents_by_cohort,
                min_value_rejected_by_cohort,
                open_lots_by_cohort,
            )
        report["accounting_valid"] = all(c["accounting_valid"] for c in cohorts_out.values())
        report["staging_complete"] = all(c["staging_complete"] for c in cohorts_out.values())
        report["staging_valid"] = all(c["staging_valid"] for c in cohorts_out.values())
        report["input_coverage_valid"] = epoch_id is not None and bool(health_rows) and not source_failures

        violations = check_session_invariants(
            conn,
            session=session,
            epoch_id=epoch_id,
            cohorts=cohorts,
            reentry_cooldown_days=reentry_cooldown,
            snapshots_by_cohort=snapshots,
            staged_cohorts=staging_cohorts,
        )
        report["invariant_violations"] = violations
        for v in violations:
            diagnose("tier1_invariant_violation", str(v["code"]))

        report["outcome"] = _derive_session_outcome(
            epoch_id=epoch_id,
            has_any_run=has_any_run,
            has_explicit_failure=has_explicit_failure,
            accounting_valid=report["accounting_valid"],
            staging_complete=report["staging_complete"],
            staging_valid=report["staging_valid"],
            input_coverage_valid=report["input_coverage_valid"],
            committee_degraded=committee_degraded,
            has_invariant_violations=bool(violations),
        )
        if report["outcome"] == "incomplete":
            diagnose("session_incomplete")

        report["quiet_anomalies"] = detect_quiet_anomalies(
            conn,
            session=session,
            epoch_id=epoch_id,
            cohorts=cohorts,
            intents_by_cohort=intents_by_cohort,
            min_value_rejected_by_cohort=min_value_rejected_by_cohort,
        )

    report["performance_claims_withheld"] = not (
        report["accounting_valid"]
        and report["staging_complete"]
        and report["outcome"] in {"clean", "degraded"}
        and not violations
    )
    diagnostics.sort(key=lambda row: (row["code"], row.get("scope", "")))
    return report


def _format_structured_bullet(row: Mapping[str, Any]) -> str:
    code = str(row.get("code", "unknown"))
    parts = [
        f"{k}={','.join(str(x) for x in v) if isinstance(v, list) else v}"
        for k, v in sorted(row.items())
        if k != "code" and v not in (None, "", [])
    ]
    return f"- {code}" + (f" ({'; '.join(parts)})" if parts else "")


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
        lines.extend([f"Regime: **{reg.get('regime_label', 'unknown')}** (VIX: {reg.get('vix_close') or 'n/a'}).", ""])
    lines.extend(
        [
            "Counts are per scenario book; books share signals and source observations.",
            "",
            "| Book | Accounting | Staging | Net Equity | Entry Fills | Exit Fills | Pending Intents |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for name, row in sorted(report["cohorts"].items()):
        fills, intents = row["fills"], row["order_intents"]
        equity = row["net_equity"] if row["net_equity"] is not None else "n/a"
        lines.append(
            f"| {name} | {str(row['accounting_valid']).lower()} | "
            f"{str(row['staging_complete']).lower()} | {equity} | "
            f"{fills['entries']} | {fills['exits']} | {intents['pending']} |"
        )
    tier_summary = report.get("tier_execution_summary")
    if isinstance(tier_summary, Mapping) and tier_summary:
        lines.extend(
            [
                "",
                "## Execution by size tier",
                "",
                "| Tier | Books | Filled | Rejected | Min-Value Rejected | Cancelled | Expired | Open Lots |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for tier, row in sorted(tier_summary.items(), key=lambda kv: _tier_sort_key(str(kv[0]))):
            lines.append(
                f"| {tier} | {row['cohorts']} | {row['filled']} | {row['rejected']} | "
                f"{row['min_position_value_rejected']} | {row['cancelled']} | "
                f"{row['expired']} | {row['open_lots']} |"
            )
    if report.get("disabled_strategies"):
        lines.extend(
            ["", "Policy exclusions: " + ", ".join(f"{k} ({v})" for k, v in sorted(report["disabled_strategies"].items())) + "."]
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
    for key, heading in (("invariant_violations", "Invariant violations"), ("quiet_anomalies", "Quiet anomalies")):
        if report.get(key):
            lines.extend(["", f"## {heading}", ""])
            lines.extend(_format_structured_bullet(row) for row in report[key])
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
