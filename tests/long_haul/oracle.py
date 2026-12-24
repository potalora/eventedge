"""Every-session invariant oracle and normalized DB state hasher for EventEdge."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from tradingagents.strategies.execution.cost_model import quantize_cash
from tradingagents.strategies.metrics.models import has_blocking_candidate_issues
from tradingagents.strategies.orchestration.operational_report import check_session_invariants
from tradingagents.strategies.state.generation_db import V3_TABLES

LLM_MANDATORY_STRATEGIES: frozenset[str] = frozenset({"earnings_call", "supply_chain", "weather_ag"})
HEALTHY_STRATEGY_STATUSES: frozenset[str] = frozenset({"signals", "legitimate_no_event", "disabled_by_policy"})


@dataclass(frozen=True)
class InvariantViolation:
    """One concrete invariant failure observed at a session boundary."""

    session: str
    cohort_id: str
    rule: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "session": self.session,
            "cohort_id": self.cohort_id,
            "rule": self.rule,
            "detail": self.detail,
        }


def _dec(raw: object) -> Decimal:
    return Decimal(str(raw))


def _resolve_epoch_id(
    conn: sqlite3.Connection,
    sess_str: str,
    epoch_id: str | None,
    operational_report: Mapping[str, Any] | None,
) -> str | None:
    if epoch_id is not None and str(epoch_id).strip():
        return str(epoch_id)
    if operational_report is not None:
        rep_epoch = operational_report.get("epoch_id")
        if rep_epoch is not None and str(rep_epoch).strip():
            return str(rep_epoch)
    row = conn.execute(
        "SELECT epoch_id FROM account_snapshots WHERE session = ? ORDER BY cohort_id LIMIT 1",
        (sess_str,),
    ).fetchone()
    if row is not None and row[0] is not None and str(row[0]).strip():
        return str(row[0])
    row = conn.execute(
        "SELECT epoch_id FROM metric_epochs WHERE status = 'open' ORDER BY start_session DESC, epoch_id DESC LIMIT 1"
    ).fetchone()
    if row is not None and row[0] is not None and str(row[0]).strip():
        return str(row[0])
    return None


def _committee_decision_degraded_reason(raw_payload: str) -> str | None:
    try:
        payload = json.loads(raw_payload)
    except ValueError:
        return "invalid_json"
    if not isinstance(payload, Mapping):
        return "non_mapping_payload"
    status = payload.get("status")
    if isinstance(status, Mapping):
        if bool(status.get("degraded")):
            return f"degraded=True status={status.get('status')!r} reason={status.get('reason')!r}"
        status_label = str(status.get("status") or "").strip().lower()
        if status_label in {"degraded", "failed"}:
            return f"status={status_label!r} reason={status.get('reason')!r}"
        model_cov = status.get("model_coverage")
        if isinstance(model_cov, Mapping) and model_cov.get("complete") is False:
            return f"model_coverage_incomplete reason={model_cov.get('reason')!r}"
        return None
    status_label = str(status or "").strip().lower()
    if status_label in {"degraded", "failed"}:
        return f"status={status_label!r}"
    return None


class SessionOracle:
    """Fast, exact-Decimal invariant checker over a GenerationDB SQLite file."""

    def __init__(
        self,
        *,
        slippage_bps: Decimal = Decimal("10"),
        reentry_cooldown_days: int = 7,
        check_quick_check: bool = True,
    ) -> None:
        self.slippage_bps = Decimal(str(slippage_bps))
        self.reentry_cooldown_days = reentry_cooldown_days
        self.check_quick_check = check_quick_check

    def verify_session(
        self,
        conn: sqlite3.Connection,
        session: date,
        *,
        epoch_id: str | None = None,
        expected_cohorts: Sequence[str] | None = None,
        expected_strategies: Sequence[str] | None = None,
        expected_policy_ids: Sequence[str] | None = None,
        require_staging: bool = True,
        allow_govt_contracts_data_failure: bool = False,
        allowed_data_failure_strategies: Iterable[str] | None = None,
        allow_llm_unavailable_data_failure: bool = False,
        allow_committee_degraded: bool = False,
        operational_report: Mapping[str, Any] | None = None,
        require_clean_outcome: bool = False,
    ) -> list[InvariantViolation]:
        """Verify canonical production invariants plus test-only fill/exposure/SQLite checks."""
        sess_str = session.isoformat()
        violations: list[InvariantViolation] = []
        resolved_epoch_id = _resolve_epoch_id(conn, sess_str, epoch_id, operational_report)

        # 1. SQLite structural & foreign-key integrity
        if self.check_quick_check:
            qc = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
            if qc != [("ok",)]:
                violations.append(
                    InvariantViolation(sess_str, "*", "sqlite_quick_check", f"quick_check={qc!r}")
                )
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            violations.append(
                InvariantViolation(
                    sess_str,
                    "*",
                    "sqlite_foreign_key_check",
                    f"{len(fk_rows)} foreign key violations (first={tuple(fk_rows[0])!r})",
                )
            )

        # 2. Discover cohorts and delegate Tier-1 accounting/lot/exit/cooldown/dedupe checks
        #    directly to operational_report.check_session_invariants(..., strict_ledger=True).
        if expected_cohorts is not None:
            cohorts = list(expected_cohorts)
        else:
            cohorts = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT cohort_id FROM cash_events WHERE event_type = 'opening' ORDER BY cohort_id"
                )
            ]

        for item in check_session_invariants(
            conn,
            session=sess_str,
            epoch_id=resolved_epoch_id,
            cohorts=cohorts,
            report=operational_report,
            reentry_cooldown_days=self.reentry_cooldown_days,
            staged_cohorts=cohorts if require_staging else (),
            strict_ledger=True,
        ):
            violations.append(
                InvariantViolation(
                    sess_str,
                    str(item.get("cohort", "*")),
                    str(item.get("code", "invariant_violation")),
                    json.dumps(item, sort_keys=True, separators=(",", ":")),
                )
            )

        # 3. Test-only checks not in check_session_invariants:
        #    (a) lot entry_price > 0, snapshot gross/net exposure & unrealized_pnl conservation
        marks: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {
            str(row[0]): (_dec(row[1]), _dec(row[2]), _dec(row[3]), _dec(row[4]))
            for row in conn.execute(
                "SELECT ticker, open, high, low, close FROM marks WHERE session = ?",
                (sess_str,),
            )
        }

        open_lots_by_cohort: dict[str, list[tuple[str, str, Decimal, int]]] = defaultdict(list)
        for lot_id, cohort_id, ticker, direction, entry_price, open_qty in conn.execute(
            "SELECT lot_id, cohort_id, ticker, direction, entry_price, open_qty FROM lots "
            "ORDER BY cohort_id, ticker, direction, opened_session, lot_id"
        ):
            cid = str(cohort_id)
            ep = _dec(entry_price)
            if not ep.is_finite() or ep <= 0:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "lot_entry_price_positive",
                        f"lot {lot_id} non-positive entry_price={ep}",
                    )
                )
            oq = int(open_qty)
            if oq > 0:
                open_lots_by_cohort[cid].append((str(ticker), str(direction), ep, oq))

        snapshots = {
            str(row[0]): row
            for row in conn.execute(
                """SELECT cohort_id, long_market_value, short_liability,
                          gross_exposure, net_exposure, unrealized_pnl, valid, invalid_reason
                   FROM account_snapshots
                   WHERE session = ?""",
                (sess_str,),
            )
        }
        for cid in cohorts:
            snap = snapshots.get(cid)
            if snap is None:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "account_snapshot_missing",
                        f"missing account_snapshots row for cohort {cid} on {sess_str}",
                    )
                )
                continue
            if int(snap[6]) != 1:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "account_snapshot_invalid",
                        f"account_snapshot valid={snap[6]} invalid_reason={snap[7]!r}",
                    )
                )
                continue
            snap_lmv, snap_sl = _dec(snap[1]), _dec(snap[2])
            snap_gross_exp, snap_net_exp = _dec(snap[3]), _dec(snap[4])
            snap_upnl = _dec(snap[5])
            if snap_gross_exp != snap_lmv + snap_sl or snap_net_exp != snap_lmv - snap_sl:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "exposure_conservation",
                        f"gross/net exposure mismatch ({snap_gross_exp}, {snap_net_exp})",
                    )
                )
            calc_upnl = Decimal("0")
            missing_mark = False
            for tk, direction, ep, oq in open_lots_by_cohort.get(cid, ()):
                bar = marks.get(tk)
                if bar is None:
                    missing_mark = True
                    break
                close = bar[3]
                qty_d = Decimal(oq)
                calc_upnl += (close - ep) * qty_d if direction == "long" else (ep - close) * qty_d
            if not missing_mark and snap_upnl != calc_upnl:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "unrealized_pnl_conservation",
                        f"snap={snap_upnl} != calc={calc_upnl}",
                    )
                )

        #    (b) Fill price validity vs bar range, exact slippage formula, and cohort-scoped signal link
        for (
            fill_id,
            cohort_id,
            intent_id,
            side,
            ref_px_s,
            fill_px_s,
            qty,
            slip_s,
            joined_intent_id,
            price_rule,
            stop_px_s,
            joined_signal_id,
            ticker,
        ) in conn.execute(
            """SELECT f.fill_id, f.cohort_id, f.intent_id, f.side, f.reference_price, f.fill_price,
                      f.quantity, f.slippage, i.intent_id, i.price_rule, i.stop_price,
                      isig.signal_id, s.ticker
               FROM fills f
               LEFT JOIN order_intents i
                 ON i.intent_id = f.intent_id AND i.cohort_id = f.cohort_id
               LEFT JOIN intent_signals isig
                 ON isig.intent_id = f.intent_id
                AND isig.cohort_id = f.cohort_id
                AND isig.signal_order = 0
               LEFT JOIN signals s
                 ON s.signal_id = isig.signal_id
               WHERE f.session = ?
               ORDER BY f.fill_id""",
            (sess_str,),
        ):
            cid, fid = str(cohort_id), str(fill_id)
            ref_px, fill_px, slip, q_int = _dec(ref_px_s), _dec(fill_px_s), _dec(slip_s), int(qty)

            if q_int <= 0:
                violations.append(
                    InvariantViolation(sess_str, cid, "fill_quantity_positive", f"fill {fid} qty={q_int}")
                )

            direction_sign = Decimal("1") if side in {"buy", "cover"} else Decimal("-1")
            expected_fill_px = ref_px * (Decimal("1") + direction_sign * self.slippage_bps / Decimal("10000"))
            expected_slip = quantize_cash(abs(expected_fill_px - ref_px) * q_int)
            if fill_px != expected_fill_px:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "fill_price_slippage_formula",
                        f"fill {fid} fill_price={fill_px} != expected={expected_fill_px}",
                    )
                )
            if slip != expected_slip:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "fill_slippage_amount",
                        f"fill {fid} slippage={slip} != expected={expected_slip}",
                    )
                )

            if joined_intent_id is None or joined_signal_id is None or ticker is None:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "orphan_fill_signal_link",
                        (
                            f"fill {fid} intent={intent_id} missing cohort-scoped link "
                            f"(intent_ok={joined_intent_id is not None}, "
                            f"intent_signal_ok={joined_signal_id is not None}, "
                            f"signal_ok={ticker is not None})"
                        ),
                    )
                )
                continue

            tk = str(ticker)
            bar = marks.get(tk)
            if bar is None:
                violations.append(
                    InvariantViolation(sess_str, cid, "fill_mark_missing", f"fill {fid} ticker {tk} missing mark")
                )
            else:
                b_open, b_high, b_low, _ = bar
                if price_rule == "next_session_open":
                    if ref_px != b_open:
                        violations.append(
                            InvariantViolation(
                                sess_str,
                                cid,
                                "fill_reference_price",
                                f"fill {fid} ref={ref_px} != bar.open={b_open}",
                            )
                        )
                elif price_rule == "resting_stop":
                    if not (b_low <= ref_px <= b_high):
                        violations.append(
                            InvariantViolation(
                                sess_str,
                                cid,
                                "stop_fill_within_bar_range",
                                f"stop fill {fid} ref={ref_px} outside [{b_low}, {b_high}]",
                            )
                        )
                    if stop_px_s is not None:
                        stop_px = _dec(stop_px_s)
                        expected_ref = (
                            (b_open if b_open <= stop_px else stop_px)
                            if side == "sell"
                            else (b_open if b_open >= stop_px else stop_px)
                        )
                        if ref_px != expected_ref:
                            violations.append(
                                InvariantViolation(
                                    sess_str,
                                    cid,
                                    "stop_fill_reference_exact",
                                    f"stop fill {fid} ref={ref_px} != expected={expected_ref}",
                                )
                            )

        #    (c) Signal logical uniqueness per epoch/policy/event_key/direction/session
        dup_signals = conn.execute(
            """SELECT epoch_id, policy_id, strategy, event_key, direction, reference_session, COUNT(*)
               FROM signals
               WHERE reference_session = ?
               GROUP BY epoch_id, policy_id, strategy, event_key, direction, reference_session
               HAVING COUNT(*) > 1""",
            (sess_str,),
        ).fetchall()
        if dup_signals:
            violations.append(
                InvariantViolation(
                    sess_str,
                    "*",
                    "duplicate_signal_key",
                    f"{len(dup_signals)} duplicate signal keys on {sess_str}",
                )
            )

        #    (d) Strategy health completeness and fail-closed on unscheduled failures/defects
        allowed_data_failures: set[str] = {str(s) for s in (allowed_data_failure_strategies or ())}
        if allow_govt_contracts_data_failure:
            allowed_data_failures.add("govt_contracts")

        health_rows = conn.execute(
            """SELECT health_id, strategy, status, payload_json
               FROM strategy_health
               WHERE session = ? AND (? IS NULL OR epoch_id = ?)
               ORDER BY health_id""",
            (sess_str, resolved_epoch_id, resolved_epoch_id),
        ).fetchall()
        if not health_rows:
            violations.append(
                InvariantViolation(
                    sess_str,
                    "*",
                    "missing_strategy_health",
                    f"no strategy_health rows recorded on {sess_str} (epoch_id={resolved_epoch_id!r})",
                )
            )
        seen_strategies: set[str] = set()
        seen_policy_strategy_pairs: set[tuple[str, str]] = set()
        for health_id, strategy_raw, status_raw, raw_payload in health_rows:
            strategy = str(strategy_raw)
            status = str(status_raw)
            seen_strategies.add(strategy)
            try:
                payload = json.loads(raw_payload)
            except ValueError:
                payload = {}
            policy_id = str(payload.get("policy_id") or "") if isinstance(payload, Mapping) else ""
            if policy_id:
                seen_policy_strategy_pairs.add((policy_id, strategy))
            ev = payload.get("evidence") if isinstance(payload, Mapping) else {}
            errs = ev.get("provider_errors") if isinstance(ev, Mapping) else {}
            label = f"{strategy} ({policy_id or health_id})"

            if status in HEALTHY_STRATEGY_STATUSES:
                continue
            if status == "strategy_defect":
                violations.append(
                    InvariantViolation(
                        sess_str,
                        "*",
                        "unexpected_strategy_defect",
                        f"{label} status='strategy_defect' provider_errors={errs!r}",
                    )
                )
                continue
            if status == "data_failure":
                if strategy in allowed_data_failures:
                    continue
                is_expected_llm_off = (
                    allow_llm_unavailable_data_failure
                    and strategy in LLM_MANDATORY_STRATEGIES
                    and isinstance(errs, Mapping)
                    and dict(errs) == {"analysis": "required_evidence_unavailable"}
                )
                if is_expected_llm_off:
                    continue
                violations.append(
                    InvariantViolation(
                        sess_str,
                        "*",
                        "unexpected_strategy_data_failure",
                        f"{label} unexpected data_failure without matching fault: provider_errors={errs!r}",
                    )
                )
                continue
            violations.append(
                InvariantViolation(
                    sess_str,
                    "*",
                    "unexpected_strategy_health_status",
                    f"{label} unexpected status={status!r} provider_errors={errs!r}",
                )
            )

        if expected_strategies is not None:
            exp_strats = {str(s) for s in expected_strategies}
            if expected_policy_ids is not None:
                exp_pairs = {(str(pid), st) for pid in expected_policy_ids for st in exp_strats}
                missing_pairs = sorted(exp_pairs - seen_policy_strategy_pairs)
                if missing_pairs:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            "*",
                            "missing_strategy_health",
                            f"missing strategy_health (policy_id, strategy) rows: {missing_pairs!r}",
                        )
                    )
            else:
                missing_strats = sorted(exp_strats - seen_strategies)
                if missing_strats:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            "*",
                            "missing_strategy_health",
                            f"missing strategy_health strategies: {missing_strats!r}",
                        )
                    )

        #    (e) Direct committee_decisions table check (zero degraded/failed decisions without LLM fault)
        if not allow_committee_degraded:
            comm_rows = conn.execute(
                """SELECT cohort_id, policy_id, payload_json
                   FROM committee_decisions
                   WHERE session = ? AND (? IS NULL OR epoch_id = ?)
                   ORDER BY cohort_id, policy_id""",
                (sess_str, resolved_epoch_id, resolved_epoch_id),
            ).fetchall()
            for cid_raw, pid_raw, raw_payload in comm_rows:
                reason = _committee_decision_degraded_reason(str(raw_payload))
                if reason is not None:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            str(cid_raw),
                            "committee_decision_degraded",
                            f"policy_id={pid_raw} {reason}",
                        )
                    )

        #    (f) Strict clean-outcome check on non-fault LLM sessions
        if require_clean_outcome:
            if operational_report is None:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        "*",
                        "unexpected_degraded_session",
                        "operational_report missing while require_clean_outcome=True",
                    )
                )
            else:
                outcome = operational_report.get("outcome")
                input_cov_valid = operational_report.get("input_coverage_valid")
                staging_valid = operational_report.get("staging_valid")
                source_failures = operational_report.get("source_health_failures")
                cand_issues = operational_report.get("candidate_input_issues")
                diagnostics = operational_report.get("diagnostics")
                if (
                    outcome != "clean"
                    or input_cov_valid is not True
                    or staging_valid is not True
                    or source_failures != []
                    or has_blocking_candidate_issues(cand_issues or ())
                    or diagnostics != []
                ):
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            "*",
                            "unexpected_degraded_session",
                            (
                                f"outcome={outcome!r} input_coverage_valid={input_cov_valid!r} "
                                f"staging_valid={staging_valid!r} "
                                f"source_health_failures={source_failures!r} "
                                f"candidate_input_issues={cand_issues!r} "
                                f"diagnostics={diagnostics!r}"
                            ),
                        )
                    )

        return violations


def normalized_db_state_hash(
    db_path: str | Path,
    *,
    exclude_tables: Iterable[str] = ("schema_metadata",),
) -> str:
    """Compute a deterministic SHA-256 digest of all logical rows in a GenerationDB."""
    excluded = frozenset(exclude_tables)
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    try:
        hasher = hashlib.sha256()
        existing = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        tables = sorted((V3_TABLES & existing) - excluded)
        for table in tables:
            cols = [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")')]
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            normalized_rows = sorted(
                json.dumps(list(row), ensure_ascii=True, separators=(",", ":"))
                for row in rows
            )
            header = json.dumps({"table": table, "cols": cols, "count": len(normalized_rows)}, separators=(",", ":"))
            hasher.update(header.encode("utf-8"))
            hasher.update(b"\n")
            for line in normalized_rows:
                hasher.update(line.encode("utf-8"))
                hasher.update(b"\n")
        return hasher.hexdigest()
    finally:
        conn.close()


def sqlite_file_hashes(db_path: str | Path) -> tuple[str | None, str | None]:
    """Return ``(sha256(db), sha256(db-wal))`` for byte-identical replay checks."""
    p = Path(db_path)

    def _digest(target: Path) -> str | None:
        if not target.is_file():
            return None
        h = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    return (_digest(p), _digest(Path(f"{p}-wal")))
