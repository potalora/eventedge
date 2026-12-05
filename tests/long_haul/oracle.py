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
from typing import Iterable, Sequence

from tradingagents.strategies.execution.cost_model import quantize_cash
from tradingagents.strategies.orchestration.trading_calendar import previous_session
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


def _cooldown_start(session: date, cooldown_sessions: int) -> date:
    day = session
    for _ in range(max(0, cooldown_sessions - 1)):
        day = previous_session(day)
    return day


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
    ) -> list[InvariantViolation]:
        """Verify all accounting, lot, fill, stop, cooldown, and DB invariants."""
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

        # 2. Load marks for this session
        marks: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
        for row in conn.execute(
            "SELECT ticker, open, high, low, close FROM marks WHERE session = ?",
            (sess_str,),
        ):
            marks[str(row[0])] = (
                _dec(row[1]),
                _dec(row[2]),
                _dec(row[3]),
                _dec(row[4]),
            )

        # 3. Discover cohorts to check
        if expected_cohorts is not None:
            cohorts = list(expected_cohorts)
        else:
            cohorts = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT cohort_id FROM cash_events WHERE event_type = 'opening' ORDER BY cohort_id"
                )
            ]

        # Pre-fetch per-cohort aggregates in single passes to keep 252-session checks O(N)
        cash_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        div_cash_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, ev_type, amt in conn.execute(
            "SELECT cohort_id, event_type, amount FROM cash_events"
        ):
            cid = str(cohort_id)
            val = _dec(amt)
            cash_by_cohort[cid] += val
            if ev_type == "dividend":
                div_cash_by_cohort[cid] += val

        realized_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, rpnl in conn.execute(
            "SELECT cohort_id, realized_pnl FROM lot_closures"
        ):
            realized_by_cohort[str(cohort_id)] += _dec(rpnl)

        slippage_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        comm_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        fees_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, slip, comm, fees in conn.execute(
            "SELECT cohort_id, slippage, commission, other_fees FROM fills"
        ):
            cid = str(cohort_id)
            slippage_by_cohort[cid] += _dec(slip)
            comm_by_cohort[cid] += _dec(comm)
            fees_by_cohort[cid] += _dec(fees)

        borrow_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, amt in conn.execute("SELECT cohort_id, amount FROM borrow_accruals"):
            borrow_by_cohort[str(cohort_id)] += _dec(amt)

        fin_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, amt in conn.execute("SELECT cohort_id, amount FROM financing_accruals"):
            fin_by_cohort[str(cohort_id)] += _dec(amt)

        div_recv_by_cohort: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for cohort_id, amt in conn.execute(
            "SELECT cohort_id, amount FROM dividend_receivables WHERE settled_session IS NULL"
        ):
            div_recv_by_cohort[str(cohort_id)] += _dec(amt)

        # 4. Lot bounds + open lot inventory
        open_lots_by_cohort: dict[str, list[tuple[str, str, str, Decimal, int]]] = defaultdict(list)
        for lot_id, cohort_id, ticker, direction, entry_price, orig_qty, open_qty in conn.execute(
            "SELECT lot_id, cohort_id, ticker, direction, entry_price, original_qty, open_qty FROM lots"
        ):
            cid = str(cohort_id)
            lid = str(lot_id)
            oq = int(open_qty)
            orig = int(orig_qty)
            ep = _dec(entry_price)
            if orig <= 0 or oq < 0 or oq > orig:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "lot_quantity_bounds",
                        f"lot {lid} invalid qty open_qty={oq} original_qty={orig}",
                    )
                )
            if not ep.is_finite() or ep <= 0:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "lot_entry_price_positive",
                        f"lot {lid} non-positive entry_price={ep}",
                    )
                )
            if oq > 0:
                open_lots_by_cohort[cid].append((lid, str(ticker), str(direction), ep, oq))

        # 5. Exact Decimal accounting conservation on account_snapshots for `session`
        snapshots = {
            str(row[0]): row
            for row in conn.execute(
                """SELECT cohort_id, cash, long_market_value, short_liability,
                          gross_exposure, net_exposure, realized_pnl, unrealized_pnl,
                          gross_equity, slippage_cost, commission_cost, other_fees,
                          borrow_cost, financing_cost, dividend_cash, net_equity,
                          high_water_mark, dividend_receivable, valid
                   FROM account_snapshots
                   WHERE session = ?""",
                (sess_str,),
            )
        }

        for cid in cohorts:
            snap = snapshots.get(cid)
            if snap is None:
                continue
            if int(snap[18]) != 1:
                continue
            snap_cash = _dec(snap[1])
            snap_lmv = _dec(snap[2])
            snap_sl = _dec(snap[3])
            snap_gross_exp = _dec(snap[4])
            snap_net_exp = _dec(snap[5])
            snap_rpnl = _dec(snap[6])
            snap_upnl = _dec(snap[7])
            snap_gross_eq = _dec(snap[8])
            snap_slip = _dec(snap[9])
            snap_comm = _dec(snap[10])
            snap_other = _dec(snap[11])
            snap_borrow = _dec(snap[12])
            snap_fin = _dec(snap[13])
            snap_div_cash = _dec(snap[14])
            snap_net_eq = _dec(snap[15])
            snap_hwm = _dec(snap[16])
            snap_div_recv = _dec(snap[17])

            calc_lmv = Decimal("0")
            calc_sl = Decimal("0")
            calc_upnl = Decimal("0")
            missing_mark = False
            for lid, tk, direction, ep, oq in open_lots_by_cohort.get(cid, ()):
                bar = marks.get(tk)
                if bar is None:
                    missing_mark = True
                    violations.append(
                        InvariantViolation(
                            sess_str, cid, "open_lot_mark_missing", f"lot {lid} ticker {tk} has no mark"
                        )
                    )
                    continue
                close = bar[3]
                qty_d = Decimal(oq)
                if direction == "long":
                    calc_lmv += qty_d * close
                    calc_upnl += (close - ep) * qty_d
                else:
                    calc_sl += qty_d * close
                    calc_upnl += (ep - close) * qty_d

            calc_cash = cash_by_cohort[cid]
            calc_div_recv = div_recv_by_cohort[cid]
            calc_div_cash = div_cash_by_cohort[cid]
            calc_rpnl = realized_by_cohort[cid]
            calc_costs = (
                slippage_by_cohort[cid]
                + comm_by_cohort[cid]
                + fees_by_cohort[cid]
                + borrow_by_cohort[cid]
                + fin_by_cohort[cid]
            )
            snap_costs = snap_slip + snap_comm + snap_other + snap_borrow + snap_fin

            if snap_cash != calc_cash:
                violations.append(
                    InvariantViolation(
                        sess_str, cid, "cash_conservation", f"snap={snap_cash} != sum(cash_events)={calc_cash}"
                    )
                )
            if snap_div_recv != calc_div_recv:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "dividend_receivable_conservation",
                        f"snap={snap_div_recv} != sum(unsettled)={calc_div_recv}",
                    )
                )
            if snap_div_cash != calc_div_cash:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "dividend_cash_conservation",
                        f"snap={snap_div_cash} != sum(div_cash)={calc_div_cash}",
                    )
                )
            if snap_rpnl != calc_rpnl:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "realized_pnl_conservation",
                        f"snap={snap_rpnl} != sum(lot_closures)={calc_rpnl}",
                    )
                )
            if snap_costs != calc_costs:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "cumulative_cost_conservation",
                        f"snap={snap_costs} != computed={calc_costs}",
                    )
                )
            if not missing_mark:
                if snap_lmv != calc_lmv or snap_sl != calc_sl:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "holdings_conservation",
                            f"snap=(long={snap_lmv}, short={snap_sl}) != calc=(long={calc_lmv}, short={calc_sl})",
                        )
                    )
                if snap_upnl != calc_upnl:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "unrealized_pnl_conservation",
                            f"snap={snap_upnl} != calc={calc_upnl}",
                        )
                    )
                expected_net = calc_cash + calc_lmv - calc_sl + calc_div_recv
                if snap_net_eq != expected_net:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "equity_conservation",
                            f"net_equity={snap_net_eq} != cash+holdings+receivables={expected_net}",
                        )
                    )
                if snap_gross_eq != snap_net_eq + snap_costs:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "gross_equity_conservation",
                            f"gross_equity={snap_gross_eq} != net_equity+costs={snap_net_eq + snap_costs}",
                        )
                    )
                if snap_gross_exp != snap_lmv + snap_sl or snap_net_exp != snap_lmv - snap_sl:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "exposure_conservation",
                            f"gross/net exposure mismatch ({snap_gross_exp}, {snap_net_exp})",
                        )
                    )
                if snap_hwm < snap_net_eq:
                    violations.append(
                        InvariantViolation(
                            sess_str,
                            cid,
                            "high_water_mark_monotonic",
                            f"hwm={snap_hwm} < net_equity={snap_net_eq}",
                        )
                    )

        # 6. Fill price validity vs bar range + slippage & 7-day cooldown dedupe
        cooldown_start = _cooldown_start(session, self.reentry_cooldown_days).isoformat()
        recent_stop_fills: set[tuple[str, str]] = set()
        if self.reentry_cooldown_days > 0:
            for cid, tk in conn.execute(
                """SELECT DISTINCT f.cohort_id, s.ticker
                   FROM fills f
                   JOIN order_intents i ON i.intent_id = f.intent_id
                   JOIN intent_signals isig ON isig.intent_id = f.intent_id AND isig.signal_order = 0
                   JOIN signals s ON s.signal_id = isig.signal_id
                   WHERE i.price_rule = 'resting_stop'
                     AND f.session >= ? AND f.session < ?""",
                (cooldown_start, sess_str),
            ):
                recent_stop_fills.add((str(cid), str(tk)))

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
            cid = str(cohort_id)
            tk = str(ticker)
            fid = str(fill_id)
            ref_px = _dec(ref_px_s)
            fill_px = _dec(fill_px_s)
            slip = _dec(slip_s)
            q_int = int(qty)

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
                        if side == "sell":
                            expected_ref = b_open if b_open <= stop_px else stop_px
                        else:
                            expected_ref = b_open if b_open >= stop_px else stop_px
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

            if side in {"buy", "short"} and (cid, tk) in recent_stop_fills:
                violations.append(
                    InvariantViolation(
                        sess_str,
                        cid,
                        "reentry_cooldown_violation",
                        f"entry fill {fid} on {tk} inside {self.reentry_cooldown_days}-session stop cooldown",
                    )
                )

        # 7. Resting-stop / exit coverage on every open lot after completed staging
        if require_staging:
            staged_cohorts = {
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT cohort_id FROM staging_runs WHERE session = ?",
                    (sess_str,),
                )
            }
            pending_exit_qty: dict[str, int] = defaultdict(int)
            pending_exit_rules: dict[str, set[str]] = defaultdict(set)
            for lot_id, qty, rule, stop_px_s, side in conn.execute(
                """SELECT e.lot_id, e.quantity, i.price_rule, i.stop_price, i.side
                   FROM exit_intent_lots e
                   JOIN order_intents i ON i.intent_id = e.intent_id
                   WHERE i.status = 'pending'"""
            ):
                lid = str(lot_id)
                pending_exit_qty[lid] += int(qty)
                pending_exit_rules[lid].add(str(rule))
                if rule == "resting_stop":
                    if stop_px_s is None or _dec(stop_px_s) <= 0:
                        violations.append(
                            InvariantViolation(
                                sess_str,
                                "*",
                                "resting_stop_price_invalid",
                                f"lot {lid} resting_stop has invalid stop_price={stop_px_s!r}",
                            )
                        )

            for cid in cohorts:
                if cid not in staged_cohorts:
                    continue
                for lid, tk, direction, ep, oq in open_lots_by_cohort.get(cid, ()):
                    covered = pending_exit_qty.get(lid, 0)
                    if covered != oq:
                        violations.append(
                            InvariantViolation(
                                sess_str,
                                cid,
                                "open_lot_exit_coverage",
                                f"open lot {lid} ({tk} {direction} qty={oq}) has pending exit qty={covered}",
                            )
                        )
                    rules = pending_exit_rules.get(lid, set())
                    if not (rules & {"resting_stop", "next_session_open"}):
                        violations.append(
                            InvariantViolation(
                                sess_str,
                                cid,
                                "open_lot_stop_missing",
                                f"open lot {lid} ({tk}) lacks pending resting_stop or next_session_open exit",
                            )
                        )

        # 8. Duplicate-key sanity (beyond SQLite PKs: signal logical uniqueness per epoch/policy/event_key/direction/session)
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
