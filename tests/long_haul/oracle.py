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
from tradingagents.strategies.orchestration.operational_report import check_session_invariants
from tradingagents.strategies.state.generation_db import V3_TABLES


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
        expected_cohorts: Sequence[str] | None = None,
        require_staging: bool = True,
        allow_govt_contracts_data_failure: bool = False,
        operational_report: Mapping[str, Any] | None = None,
        require_clean_outcome: bool = False,
    ) -> list[InvariantViolation]:
        """Verify canonical production invariants plus test-only fill/exposure/SQLite checks."""
        sess_str = session.isoformat()
        violations: list[InvariantViolation] = []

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
            epoch_id=None,
            cohorts=cohorts,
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
            "SELECT lot_id, cohort_id, ticker, direction, entry_price, open_qty FROM lots"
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
                          gross_exposure, net_exposure, unrealized_pnl, valid
                   FROM account_snapshots
                   WHERE session = ?""",
                (sess_str,),
            )
        }
        for cid in cohorts:
            snap = snapshots.get(cid)
            if snap is None or int(snap[6]) != 1:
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

        #    (b) Fill price validity vs bar range + exact slippage formula
        for (
            fill_id,
            cohort_id,
            side,
            ref_px_s,
            fill_px_s,
            qty,
            slip_s,
            price_rule,
            stop_px_s,
            ticker,
        ) in conn.execute(
            """SELECT f.fill_id, f.cohort_id, f.side, f.reference_price, f.fill_price,
                      f.quantity, f.slippage, i.price_rule, i.stop_price, s.ticker
               FROM fills f
               JOIN order_intents i ON i.intent_id = f.intent_id
               JOIN intent_signals isig ON isig.intent_id = f.intent_id AND isig.signal_order = 0
               JOIN signals s ON s.signal_id = isig.signal_id
               WHERE f.session = ?""",
            (sess_str,),
        ):
            cid, tk, fid = str(cohort_id), str(ticker), str(fill_id)
            ref_px, fill_px, slip, q_int = _dec(ref_px_s), _dec(fill_px_s), _dec(slip_s), int(qty)

            if q_int <= 0:
                violations.append(
                    InvariantViolation(sess_str, cid, "fill_quantity_positive", f"fill {fid} qty={q_int}")
                )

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

        #    (d) Unexpected session degradation / govt_contracts data_failure on non-fault sessions
        if not allow_govt_contracts_data_failure:
            govt_failures = conn.execute(
                """SELECT health_id, payload_json
                   FROM strategy_health
                   WHERE session = ? AND strategy = 'govt_contracts' AND status = 'data_failure'
                   ORDER BY health_id""",
                (sess_str,),
            ).fetchall()
            if govt_failures:
                details: list[str] = []
                for health_id, raw_payload in govt_failures:
                    try:
                        payload = json.loads(raw_payload)
                    except ValueError:
                        payload = {}
                    ev = payload.get("evidence") if isinstance(payload, dict) else {}
                    errs = ev.get("provider_errors") if isinstance(ev, dict) else {}
                    policy_id = payload.get("policy_id", "") if isinstance(payload, dict) else ""
                    details.append(f"{policy_id or health_id}:{errs}")
                violations.append(
                    InvariantViolation(
                        sess_str,
                        "*",
                        "unexpected_degraded_session",
                        f"govt_contracts data_failure without usaspending fault: {', '.join(details)}",
                    )
                )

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
                source_failures = operational_report.get("source_health_failures") or []
                if outcome != "clean" or input_cov_valid is not True or source_failures:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            "*",
                            "unexpected_degraded_session",
                            (
                                f"outcome={outcome!r} input_coverage_valid={input_cov_valid!r} "
                                f"source_health_failures={source_failures!r}"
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
