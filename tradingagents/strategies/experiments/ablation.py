"""4-arm paired ablation runner over identical read-only ``(session, horizon)`` snapshots.

Arms: ``rule`` (A), ``push`` (B), ``pull`` (C, Tier B two-hop), and
``placebo_shuffled`` (D, deterministic cross-ticker derangement ``perm[i] != i``,
with explicit ``insufficient_candidates`` disclosure when ``< 2`` distinct tickers).
Zero subprocess calls; zero SQLite DB mutations.
"""

from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import VALID_COHORT_HORIZONS
from tradingagents.strategies.experiments.pull_search import (
    DEFAULT_MAX_CALLS,
    MAX_CALL_OUTPUT_BYTES,
    MAX_HOPS,
    PullCallSpec,
    PullExecutionContext,
    PullToolHandler,
    SnapshotLookup,
    _validate_bounds,
    build_pull_signal_metadata,
    format_utc_iso,
    normalize_utc,
    run_pull_search,
    session_close_cutoff_utc,
)
from tradingagents.strategies.experiments.stats import (
    benjamini_hochberg,
    bootstrap_ci,
    ttest_1samp,
)
from tradingagents.strategies.experiments.trial_ledger import TrialRecord, append_trial_record
from tradingagents.strategies.llm_utils import request_receipt
from tradingagents.strategies.orchestration._io import atomic_write_text
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger.book import _unpack_signal_context
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation

CANONICAL_ARMS: tuple[str, ...] = ("rule", "push", "pull", "placebo_shuffled")
ARM_ALIASES: dict[str, str] = {
    "a": "rule", "rule": "rule",
    "b": "push", "push": "push",
    "c": "pull", "pull": "pull",
    "d": "placebo_shuffled", "placebo": "placebo_shuffled", "placebo_shuffled": "placebo_shuffled",
}
PAIRED_CONTRASTS: tuple[tuple[str, str, str], ...] = (
    ("B-A", "push", "rule"), ("C-B", "pull", "push"),
    ("B-D", "push", "placebo_shuffled"), ("C-D", "pull", "placebo_shuffled"),
)
DEFAULT_ABLATION_HURDLES: dict[str, float] = {
    "B-A": 0.0025, "C-B": 0.0025, "B-D": 0.0025, "C-D": 0.0050,
}
HORIZON_TRADING_SESSIONS: dict[str, int] = {"30d": 20, "3m": 60, "6m": 126, "1y": 252}
_SHUFFLED_META_KEYS: tuple[str, ...] = (
    "llm_analysis", "thesis", "headline", "summary", "rationale", "reasoning",
    "evidence_claim", "news", "articles", "analysis_text", "catalyst",
    "eps_surprise_pct", "contract_amount", "cot_percentile", "drought_score",
    "trailing_return", "evidence_mode", "gate_reasons", "affected_peers",
)

LlmSelectorFn = Callable[[str, str, str, list[dict[str, Any]], dict[str, Any]], str | list[dict[str, Any]]]
PullPlanBuilderFn = Callable[[str, list[dict[str, Any]], int], list[PullCallSpec]]


@dataclass(frozen=True)
class SessionSnapshot:
    session: str
    horizon: str
    exit_session: str
    signals: tuple[dict[str, Any], ...]
    regime: dict[str, Any]
    forward_returns: dict[tuple[str, str], float]
    snapshot_sha256: str


@dataclass(frozen=True)
class ArmSessionOutcome:
    arm: str
    session: str
    status: str
    portfolio_return: float | None
    selected_count: int
    selected_tickers: tuple[str, ...]
    prompt_sha256: str | None = None
    pull_bundle_sha256: str | None = None
    pull_executed_calls: int = 0
    pull_cache_hits: int = 0
    pull_dropped_future: int = 0
    pull_dropped_undated: int = 0
    permutation: dict[str, str] | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_float(value: Any, *, positive: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or (positive and num <= 0.0):
        return None
    return num


def _actionable_signals(signals: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        s for s in signals
        if not s.get("journal_only")
        and not (s.get("metadata") or {}).get("non_actionable_reason")
        and s.get("direction") in {"long", "short"}
    ]


def parse_arms_arg(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Parse and validate arm selector string or sequence in canonical order."""
    tokens = raw.split(",") if isinstance(raw, str) else list(raw)
    selected: set[str] = set()
    for tok in tokens:
        if type(tok) is not str:
            raise ValueError(f"arm name must be a string, got {tok!r}")
        key = tok.strip().lower()
        if not key:
            continue
        if key not in ARM_ALIASES:
            raise ValueError(f"unknown ablation arm {tok!r}; valid: {list(CANONICAL_ARMS)}")
        selected.add(ARM_ALIASES[key])
    if not selected:
        raise ValueError("at least one ablation arm must be selected")
    return tuple(a for a in CANONICAL_ARMS if a in selected)


def deterministic_derangement(n: int, *, seed: int) -> tuple[int, ...]:
    """Return a fixed-seed Sattolo n-cycle (``perm[i] != i`` for every ``i``)."""
    if type(n) is not int or n < 2:
        raise ValueError(f"derangement requires int n >= 2, got {n!r}")
    if type(seed) is not int:
        raise ValueError(f"seed must be an int, got {seed!r}")
    perm = list(range(n))
    rng = random.Random(seed)
    for i in range(n - 1, 0, -1):
        j = rng.randrange(0, i)
        perm[i], perm[j] = perm[j], perm[i]
    return tuple(perm)


def _session_seed(base_seed: int, session: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{base_seed}:{session}".encode("utf-8")).digest()[:8], "big")


def shuffle_session_candidates(
    signals: Sequence[Mapping[str, Any]], *, seed: int,
) -> tuple[list[dict[str, Any]], str, dict[str, str]]:
    """Derange catalyst/thesis/news blobs across distinct tickers within one session."""
    by_ticker: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sig in signals:
        tkr = str(sig.get("ticker", "")).strip().upper()
        if tkr:
            by_ticker[tkr].append(copy.deepcopy(dict(sig)))
    unique_tickers = sorted(by_ticker)
    if len(signals) < 2 or len(unique_tickers) < 2:
        return [], "insufficient_candidates", {}

    perm = deterministic_derangement(len(unique_tickers), seed=seed)
    donor_map = {unique_tickers[i]: unique_tickers[perm[i]] for i in range(len(unique_tickers))}
    seen: dict[str, int] = defaultdict(int)
    shuffled: list[dict[str, Any]] = []
    for sig in signals:
        target = copy.deepcopy(dict(sig))
        tkr = str(target.get("ticker", "")).strip().upper()
        if not tkr:
            continue
        donor_tkr = donor_map[tkr]
        donor = by_ticker[donor_tkr][seen[tkr] % len(by_ticker[donor_tkr])]
        seen[tkr] += 1
        t_meta = dict(target.get("metadata") or {})
        d_meta = donor.get("metadata") if isinstance(donor.get("metadata"), Mapping) else {}
        for key in _SHUFFLED_META_KEYS:
            t_meta.pop(key, None)
            if key in d_meta:
                t_meta[key] = copy.deepcopy(d_meta[key])
        t_meta["placebo_donor_ticker"] = donor_tkr
        target["metadata"] = t_meta
        target["llm_conviction"] = donor.get("llm_conviction")
        shuffled.append(target)
    return shuffled, "ok", donor_map


def _strip_llm_fields(signals: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sig in signals:
        row = copy.deepcopy(dict(sig))
        meta = dict(row.get("metadata") or {})
        if meta.get("raw_direction") in {"long", "short", "neutral"}:
            row["direction"] = meta["raw_direction"]
        raw_score = _parse_float(row.get("raw_signal_score"))
        if raw_score is not None:
            row["score"] = raw_score
        row["llm_conviction"] = None
        for key in ("llm_analysis", "pull_llm_conviction", "pull_score", "pull_direction", "pull_evidence"):
            meta.pop(key, None)
        row["metadata"] = meta
        out.append(row)
    return out


def _compute_forward_return(
    ticker: str, entry_sess: str, exit_sess: str, window: Sequence[str],
    closes: Mapping[str, Mapping[str, float]], mark_adj: Mapping[str, Mapping[str, int]],
    verified_splits: Mapping[tuple[str, str], float], blocked_splits: set[tuple[str, str]],
) -> tuple[float | None, str | None]:
    series = closes.get(ticker)
    if not series or entry_sess not in series or exit_sess not in series:
        return None, "missing_mark"
    entry_px, exit_px = series[entry_sess], series[exit_sess]
    if entry_px <= 0.0 or exit_px <= 0.0:
        return None, "invalid_mark"
    adj_map = mark_adj.get(ticker, {})
    entry_adj, exit_adj = adj_map.get(entry_sess, 1), adj_map.get(exit_sess, 1)
    if entry_adj != exit_adj:
        return None, "unadjusted_split"
    factor = 1.0
    if entry_adj == 0:
        for s in window:
            if (s in adj_map and adj_map[s] != 0) or (ticker, s) in blocked_splits:
                return None, "unadjusted_split"
            if (ticker, s) in verified_splits:
                factor *= verified_splits[(ticker, s)]
    ret = (exit_px * factor) / entry_px - 1.0
    return (float(ret), None) if math.isfinite(ret) else (None, "invalid_mark")


def _read_db_tables(db_path: Path) -> tuple[int, list[Any], list[Any], list[Any], list[Any]]:
    with GenerationDB.open_readonly(db_path) as db:
        schema_ver = db.schema_version()
        with db.connect(readonly=True) as conn:
            sigs = conn.execute(
                """SELECT s.signal_id, s.event_key, s.strategy, s.ticker, s.direction,
                          s.reference_session, c.payload_json AS context_json
                   FROM signals s LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                   ORDER BY s.reference_session, s.signal_id"""
            ).fetchall()
            marks = conn.execute("SELECT ticker, session, close, adjusted FROM marks ORDER BY ticker, session").fetchall()
            splits = conn.execute(
                """SELECT action_id, ticker, session, ratio, cash_per_share, verified
                   FROM corporate_actions WHERE action_type = 'split' ORDER BY ticker, session, action_id"""
            ).fetchall()
            regimes = conn.execute("SELECT session, payload_json FROM regime_snapshots ORDER BY session").fetchall()
    return schema_ver, sigs, marks, splits, regimes


def _unpack_signal_row(row: Any) -> dict[str, Any]:
    c_raw, j_raw = _unpack_signal_context(row["context_json"])
    c_dict = c_raw if isinstance(c_raw, dict) else {}
    sig_blob = dict(c_dict["signal"]) if isinstance(c_dict.get("signal"), dict) else dict(c_dict)
    meta = dict(sig_blob.get("metadata")) if isinstance(sig_blob.get("metadata"), Mapping) else {}
    if isinstance(j_raw, dict) and isinstance(j_raw.get("metadata"), Mapping):
        for k, v in j_raw["metadata"].items():
            meta.setdefault(k, v)
    score = _parse_float(sig_blob.get("score"))
    raw_score = _parse_float(sig_blob.get("raw_signal_score"))
    raw_score = raw_score if raw_score is not None else (score if score is not None else 0.5)
    return {
        "signal_id": str(row["signal_id"]), "event_key": str(row["event_key"]),
        "strategy": str(row["strategy"]), "ticker": str(row["ticker"]).strip().upper(),
        "direction": str(row["direction"]).strip().lower(),
        "score": raw_score if score is None else score, "raw_signal_score": raw_score,
        "llm_conviction": _parse_float(sig_blob.get("llm_conviction")),
        "journal_only": bool(sig_blob.get("journal_only", False)), "metadata": meta,
    }


def _load_session_snapshots(
    db_path: Path, *, horizon: str, horizon_sessions: int, session_filter: set[str] | None,
) -> tuple[list[SessionSnapshot], dict[str, Any]]:
    schema_ver, sig_rows, mark_rows, split_rows, regime_rows = _read_db_tables(db_path)
    closes: dict[str, dict[str, float]] = defaultdict(dict)
    mark_adj: dict[str, dict[str, int]] = defaultdict(dict)
    for r in mark_rows:
        tkr, sess, px = str(r["ticker"]).strip().upper(), str(r["session"]).strip(), _parse_float(r["close"], positive=True)
        if tkr and sess and px is not None:
            closes[tkr][sess], mark_adj[tkr][sess] = px, int(r["adjusted"])

    seen_actions: dict[str, tuple[Any, ...]] = {}
    verified_splits: dict[tuple[str, str], float] = {}
    blocked_splits: set[tuple[str, str]] = set()
    for r in split_rows:
        aid, tkr, sess = str(r["action_id"]), str(r["ticker"]).strip().upper(), str(r["session"]).strip()
        tup = (tkr, sess, r["ratio"], r["cash_per_share"], int(r["verified"]))
        if aid in seen_actions:
            if seen_actions[aid] != tup:
                blocked_splits.add((tkr, sess))
            continue
        seen_actions[aid] = tup
        ratio = _parse_float(r["ratio"], positive=True)
        if int(r["verified"]) != 1 or ratio is None or r["cash_per_share"] is not None:
            blocked_splits.add((tkr, sess))
        else:
            verified_splits[(tkr, sess)] = verified_splits.get((tkr, sess), 1.0) * ratio

    regimes = {
        str(r["session"]).strip(): p
        for r in regime_rows
        if r["payload_json"] and isinstance((p := json.loads(r["payload_json"])), dict)
    }
    sigs_by_sess: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sig_rows:
        sess = str(r["reference_session"]).strip()
        if session_filter is None or sess in session_filter:
            sigs_by_sess[sess].append(_unpack_signal_row(r))

    calendar = tuple(sorted({s for series in closes.values() for s in series}))
    sess_idx = {s: i for i, s in enumerate(calendar)}
    snapshots: list[SessionSnapshot] = []
    skipped_no_exit = split_skips = 0
    for sess in sorted(sigs_by_sess):
        idx = sess_idx.get(sess)
        if idx is None or idx + horizon_sessions >= len(calendar):
            skipped_no_exit += 1
            continue
        exit_sess = calendar[idx + horizon_sessions]
        window = calendar[idx + 1 : idx + horizon_sessions + 1]
        fwd: dict[tuple[str, str], float] = {}
        checked_tickers: set[str] = set()
        for sig in sigs_by_sess[sess]:
            tkr = sig["ticker"]
            raw_dir = (sig.get("metadata") or {}).get("raw_direction")
            if sig["direction"] not in {"long", "short"} and raw_dir not in {"long", "short"}:
                continue
            if tkr in checked_tickers:
                continue
            checked_tickers.add(tkr)
            raw_ret, reason = _compute_forward_return(tkr, sess, exit_sess, window, closes, mark_adj, verified_splits, blocked_splits)
            if reason == "unadjusted_split":
                split_skips += 1
            elif raw_ret is not None:
                fwd[(tkr, "long")] = raw_ret
                fwd[(tkr, "short")] = -raw_ret
        if not fwd:
            skipped_no_exit += 1
            continue
        regime = dict(regimes.get(sess, {}))
        snap_sha = _sha256_canonical({"session": sess, "horizon": horizon, "exit_session": exit_sess, "signal_ids": [s["signal_id"] for s in sigs_by_sess[sess]], "regime": regime})
        snapshots.append(SessionSnapshot(sess, horizon, exit_sess, tuple(sigs_by_sess[sess]), regime, fwd, snap_sha))

    meta = {
        "db_path": str(db_path), "schema_version": schema_ver, "total_signals": len(sig_rows),
        "calendar_sessions": len(calendar), "evaluated_sessions": len(snapshots),
        "skipped_no_forward_return": skipped_no_exit, "unadjusted_split_skips": split_skips,
        "dataset_fingerprint": _sha256_canonical([s.snapshot_sha256 for s in snapshots] or [str(db_path), len(sig_rows)]),
    }
    return snapshots, meta


def _default_pull_plan(session: str, signals: list[dict[str, Any]], max_calls: int) -> list[PullCallSpec]:
    _ = session
    tickers = sorted({str(s["ticker"]) for s in signals if s.get("direction") in {"long", "short"}})
    plan: list[PullCallSpec] = []
    for idx, tkr in enumerate(tickers[: max(1, max_calls // 2)], start=1):
        c1 = f"ctx_{idx}"
        plan.append(PullCallSpec(c1, "get_prior_journal", {"ticker": tkr}, hop=1))
        if len(plan) < max_calls:
            plan.append(PullCallSpec(f"sec_{idx}", "get_sec_submissions", {"ticker": tkr, "cik": f"prev:{c1}.items.0.cik"}, hop=2))
    return plan[:max_calls]


def _build_dry_run_pull_handlers() -> dict[str, PullToolHandler]:
    def _journal(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        tkr = str(args.get("ticker", "UNK")).upper()
        cik = (int.from_bytes(hashlib.sha256(tkr.encode()).digest()[:3], "big") % 899999) + 100000
        return {"ticker": tkr, "items": [{"ticker": tkr, "cik": f"{cik:010d}", "note": f"dry-run context for {tkr}", "available_at": format_utc_iso(ctx.as_of_cutoff_utc)}]}

    def _sec(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        tkr = str(args.get("ticker", "UNK")).upper()
        return {"cik": str(args.get("cik", "0000000001")), "items": [{"form": "8-K", "filingDate": ctx.as_of_session, "acceptanceDateTime": format_utc_iso(ctx.as_of_cutoff_utc), "primaryDocDescription": f"dry-run filing for {tkr}"}]}

    return {"get_prior_journal": _journal, "get_sec_submissions": _sec}


def _dry_run_llm_select(
    arm: str, session: str, prompt: str, signals: list[dict[str, Any]], enrichment: dict[str, Any],
) -> list[dict[str, Any]]:
    _ = (session, prompt)
    pull_map = enrichment.get("pull_evidence")
    pull_tickers: set[str] = set()
    if isinstance(pull_map, Mapping):
        by_t = pull_map.get("by_ticker") if isinstance(pull_map.get("by_ticker"), Mapping) else pull_map
        pull_tickers = {str(k).upper() for k, v in by_t.items() if isinstance(v, Mapping) and v.get("items")}

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for sig in _actionable_signals(signals):
        grouped[(str(sig["ticker"]).upper(), str(sig["direction"]).lower())].append(sig)

    recs: list[dict[str, Any]] = []
    for (tkr, direction), group in sorted(grouped.items()):
        strategies = sorted({str(s.get("strategy", "unknown")) for s in group})
        convs = [c for s in group if (c := PortfolioCommittee._extract_llm_conviction(s)) is not None]
        base = float(np.mean(convs)) if convs else float(np.mean([PortfolioCommittee._signal_raw_score(s) for s in group]))
        has_thesis = bool(PortfolioCommittee._clean_signal_for_prompt(group[0]).get("thesis"))
        score = max(0.0, min(1.0, round(base + (0.04 if has_thesis else 0.0) + (0.08 if arm == "pull" and tkr in pull_tickers else 0.0), 4)))
        if direction == "short" and len(strategies) < 2 and (not convs or max(convs) < 0.70):
            continue
        if score >= 0.55:
            recs.append({"ticker": tkr, "direction": direction, "confidence": score, "rationale": f"dry-run {arm} selection", "contributing_strategies": strategies, "regime_alignment": "neutral"})
    recs.sort(key=lambda r: (-float(r["confidence"]), r["ticker"], r["direction"]))
    return recs


def _score_recommendations(recs: Sequence[TradeRecommendation], fwd: Mapping[tuple[str, str], float]) -> tuple[float, tuple[str, ...]]:
    realized = [fwd[(r.ticker.upper(), r.direction)] for r in recs if (r.ticker.upper(), r.direction) in fwd]
    return (float(np.mean(realized)) if realized else 0.0), tuple(r.ticker.upper() for r in recs)


def _run_llm_arm_session(
    arm: str, snap: SessionSnapshot, signals: list[dict[str, Any]], enrichment: dict[str, Any], *,
    committee: PortfolioCommittee, selector: LlmSelectorFn | None,
    pull_meta: dict[str, Any] | None = None, permutation: dict[str, str] | None = None,
) -> ArmSessionOutcome:
    eligible = _actionable_signals(signals)
    prompt = committee._build_prompt(eligible, snap.regime, {}, [], enrichment=enrichment, horizon=snap.horizon)
    prompt_sha = request_receipt(
        model=committee._model_name, role="committee", effort=committee._effort,
        max_tokens=4096, temperature=committee._temperature, system=f"ablation:{arm}", prompt=prompt,
    )["prompt_sha256"]
    pm = pull_meta or {}
    if not eligible:
        return ArmSessionOutcome(arm, snap.session, "ok", 0.0, 0, (), prompt_sha, permutation=permutation, **pm)
    if selector is None:
        recs = committee.synthesize_horizon(snap.horizon, eligible, regime=snap.regime, enrichment=enrichment)
        if committee.last_decision_status.get("status") == "failed":
            reason = str(committee.last_decision_status.get("reason") or "model_failed")
            return ArmSessionOutcome(arm, snap.session, "failed", None, 0, (), prompt_sha, permutation=permutation, reason=reason, **pm)
    else:
        raw_out = selector(arm, snap.session, prompt, eligible, enrichment)
        parsed = committee._parse_llm_response(raw_out if isinstance(raw_out, str) else json.dumps(raw_out, allow_nan=False))
        if parsed is None or not committee._recommendations_are_grounded(parsed, eligible):
            reason = "invalid_model_response" if parsed is None else "invalid_model_attribution"
            return ArmSessionOutcome(arm, snap.session, "failed", None, 0, (), prompt_sha, permutation=permutation, reason=reason, **pm)
        recs = committee._finalize_recommendations(parsed, eligible)
    ret, tickers = _score_recommendations(recs, snap.forward_returns)
    return ArmSessionOutcome(arm, snap.session, "ok", ret, len(recs), tickers, prompt_sha, permutation=permutation, **pm)


def _run_pull_arm_session(
    snap: SessionSnapshot, *, now_dt: datetime, max_calls: int, cache_dir: str | Path | None,
    plan_builder: PullPlanBuilderFn, pull_handlers: Mapping[str, PullToolHandler] | None,
    pull_snapshots: Mapping[str, Any] | SnapshotLookup | None,
    committee: PortfolioCommittee, selector: LlmSelectorFn | None,
) -> ArmSessionOutcome:
    pull_sigs = [copy.deepcopy(s) for s in snap.signals]
    bundle = run_pull_search(
        plan_builder(snap.session, pull_sigs, max_calls),
        as_of_session=snap.session, as_of_cutoff=session_close_cutoff_utc(snap.session),
        now_utc=now_dt, handlers=pull_handlers, snapshots=pull_snapshots,
        cache_dir=cache_dir, max_hops=MAX_HOPS, max_calls=max_calls,
    )
    by_ticker: dict[str, dict[str, Any]] = {}
    for rec in bundle.receipts:
        if rec.status == "ok" and rec.resolved_args and rec.resolved_args.get("ticker"):
            tkr = str(rec.resolved_args["ticker"]).upper()
            by_ticker.setdefault(tkr, {"bundle_sha256": bundle.bundle_sha256, "items": []})["items"].append(
                {"call_id": rec.call_id, "tool": rec.tool, "output": bundle.outputs[rec.call_id]}
            )
    sig_meta = build_pull_signal_metadata(bundle)
    enrich = {"pull_evidence": {"by_ticker": by_ticker}} if by_ticker else (
        {"pull_evidence": sig_meta["pull_evidence"]} if sig_meta["pull_evidence"]["items"] else {}
    )
    pull_trace = {
        "pull_bundle_sha256": bundle.bundle_sha256, "pull_executed_calls": bundle.executed_calls,
        "pull_cache_hits": bundle.cache_hits, "pull_dropped_future": bundle.dropped_future_items,
        "pull_dropped_undated": bundle.dropped_undated_items,
    }
    return _run_llm_arm_session("pull", snap, pull_sigs, enrich, committee=committee, selector=selector, pull_meta=pull_trace)


def _empty_contrast(label: str, lhs: str, rhs: str, *, status: str, hurdle: float, limiter: str) -> dict[str, Any]:
    return {
        "contrast": label, "lhs": lhs, "rhs": rhs, "status": status, "n": 0, "paired_sessions": [],
        "spread": None, "mean": None, "median": None, "std": None, "hit_rate": None, "sharpe": None,
        "t_stat": None, "p_value": None, "q_value": None, "bh_rejected": None, "bootstrap_ci": None,
        "decision_threshold": hurdle, "noise_floor": None, "meets_hurdle": False, "limiter": limiter,
    }


def _summarize_contrast(
    label: str, lhs: str, rhs: str, arm_outcomes: Mapping[str, Mapping[str, ArmSessionOutcome]],
    *, hurdle: float, n_resamples: int, alpha: float, seed: int,
) -> dict[str, Any]:
    if lhs not in arm_outcomes or rhs not in arm_outcomes:
        return _empty_contrast(label, lhs, rhs, status="arm_not_run", hurdle=hurdle, limiter="arm_not_run")
    lm, rm = arm_outcomes[lhs], arm_outcomes[rhs]
    common = sorted(
        s for s in lm.keys() & rm.keys()
        if lm[s].status == "ok" and rm[s].status == "ok"
        and lm[s].portfolio_return is not None and rm[s].portfolio_return is not None
    )
    if not common:
        return _empty_contrast(label, lhs, rhs, status="insufficient_data", hurdle=hurdle, limiter="no_paired_sessions")
    diffs = [float(lm[s].portfolio_return) - float(rm[s].portfolio_return) for s in common]  # type: ignore[arg-type]
    n = len(diffs)
    tt = ttest_1samp(diffs, popmean=0.0)
    ci = bootstrap_ci(diffs, n_resamples=n_resamples, alpha=alpha, seed=seed)
    noise = float(1.96 * tt.std / math.sqrt(n)) if tt.std is not None and n >= 2 and math.isfinite(tt.std) else None
    sharpe = float(tt.mean / tt.std) if tt.mean is not None and tt.std is not None and tt.std > 0.0 else None
    status, limiter = (
        ("insufficient_data", "n_lt_2") if n < 2
        else ("degenerate_variance", "zero_sample_variance") if tt.t_stat is None
        else ("ok", "none")
    )
    return {
        "contrast": label, "lhs": lhs, "rhs": rhs, "status": status, "n": n, "paired_sessions": common,
        "spread": tt.mean, "mean": tt.mean, "median": float(np.median(diffs)), "std": tt.std,
        "hit_rate": float(sum(1 for d in diffs if d > 0.0) / n), "sharpe": sharpe,
        "t_stat": tt.t_stat, "p_value": tt.p_value, "q_value": None, "bh_rejected": None,
        "bootstrap_ci": {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error},
        "decision_threshold": hurdle, "noise_floor": noise, "meets_hurdle": False, "limiter": limiter,
    }


def _summarize_arm(arm: str, outcomes: Sequence[ArmSessionOutcome]) -> dict[str, Any]:
    ok_rets = [o.portfolio_return for o in outcomes if o.status == "ok" and o.portfolio_return is not None]
    tt = ttest_1samp(ok_rets, popmean=0.0) if ok_rets else None
    return {
        "arm": arm, "sessions_total": len(outcomes), "sessions_ok": len(ok_rets),
        "sessions_insufficient_candidates": sum(1 for o in outcomes if o.status == "insufficient_candidates"),
        "sessions_failed": sum(1 for o in outcomes if o.status == "failed"),
        "mean_return": tt.mean if tt else None, "std_return": tt.std if tt else None,
        "mean_selected_count": float(np.mean([o.selected_count for o in outcomes if o.status == "ok"])) if ok_rets else None,
        "total_pull_calls": sum(o.pull_executed_calls for o in outcomes),
        "total_pull_cache_hits": sum(o.pull_cache_hits for o in outcomes),
        "total_dropped_future": sum(o.pull_dropped_future for o in outcomes),
        "total_dropped_undated": sum(o.pull_dropped_undated for o in outcomes),
    }


def _append_ledger_entries(
    ledger_path: str | Path, contrasts: Mapping[str, Mapping[str, Any]], *,
    horizon: str, h_sessions: int, dry_run: bool, now_iso: str,
    git_commit: str, config_sha: str, dataset_fp: str,
) -> list[str]:
    entry_ids: list[str] = []
    for label, row in contrasts.items():
        if row["status"] == "arm_not_run":
            continue
        trial_id = f"ablation-{horizon}-{label}-{config_sha[:10]}-{dataset_fp[:10]}"
        append_trial_record(
            ledger_path,
            TrialRecord(
                trial_id=trial_id, recorded_at=now_iso, experiment_kind="paired_ablation",
                label=f"{horizon}:{label}", git_commit=git_commit, config_sha256=config_sha,
                dataset_fingerprint=dataset_fp, n_obs=int(row["n"]),
                primary_metric=row["mean"], sharpe=row["sharpe"], p_value=row["p_value"],
                hypothesis_count=1,
                metadata={
                    "contrast": label, "lhs": row["lhs"], "rhs": row["rhs"], "horizon": horizon,
                    "horizon_sessions": h_sessions, "dry_run": dry_run,
                    "decision_threshold": row["decision_threshold"], "q_value": row["q_value"], "status": row["status"],
                },
            ),
        )
        entry_ids.append(trial_id)
    return entry_ids


def run_paired_ablation(
    db_path: str | Path, *, horizon: str = "3m", horizon_sessions: int | None = None,
    arms: str | Sequence[str] = CANONICAL_ARMS, max_calls: int = DEFAULT_MAX_CALLS,
    cache_dir: str | Path | None = None, seed: int = 0, dry_run: bool = False,
    n_resamples: int = 1000, alpha: float = 0.05, decision_hurdles: Mapping[str, float] | None = None,
    ledger_path: str | Path | None = None, git_commit: str = "unknown",
    sessions: Sequence[str] | None = None, pull_handlers: Mapping[str, PullToolHandler] | None = None,
    pull_plan_builder: PullPlanBuilderFn | None = None, pull_snapshots: Mapping[str, Any] | SnapshotLookup | None = None,
    llm_fn: LlmSelectorFn | None = None, now_utc: datetime | str | None = None, config: Any = None,
) -> dict[str, Any]:
    """Run paired 4-arm ablation over identical read-only ``(session, horizon)`` snapshots."""
    if horizon not in VALID_COHORT_HORIZONS:
        raise ValueError(f"horizon must be one of {sorted(VALID_COHORT_HORIZONS)}, got {horizon!r}")
    h_sessions = HORIZON_TRADING_SESSIONS[horizon] if horizon_sessions is None else horizon_sessions
    if type(h_sessions) is not int or h_sessions < 1:
        raise ValueError(f"horizon_sessions must be a positive int, got {h_sessions!r}")
    if type(seed) is not int or type(n_resamples) is not int or n_resamples < 1:
        raise ValueError("seed must be an int and n_resamples must be an int >= 1")
    alpha_f = _parse_float(alpha)
    if alpha_f is None or not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha!r}")
    _validate_bounds(MAX_HOPS, max_calls, MAX_CALL_OUTPUT_BYTES)
    selected_arms = parse_arms_arg(arms)
    now_dt = datetime.now(timezone.utc) if now_utc is None else normalize_utc(now_utc, name="now_utc")
    now_iso = format_utc_iso(now_dt)

    hurdles = dict(DEFAULT_ABLATION_HURDLES)
    for k, v in (decision_hurdles or {}).items():
        fv = _parse_float(v)
        if k not in hurdles or fv is None:
            raise ValueError(f"invalid decision hurdle ({k!r}: {v!r})")
        hurdles[k] = fv

    session_filter = {str(s).strip() for s in sessions} if sessions is not None else None
    snapshots, corpus_meta = _load_session_snapshots(Path(db_path), horizon=horizon, horizon_sessions=h_sessions, session_filter=session_filter)
    cfg = DEFAULT_GENERATION_CONFIG if config is None else config
    rule_committee = PortfolioCommittee(cfg, enabled=False)
    llm_committee = PortfolioCommittee(cfg, enabled=not dry_run and llm_fn is None)
    selector = llm_fn if llm_fn is not None else (_dry_run_llm_select if dry_run else None)
    eff_handlers = dict(pull_handlers) if pull_handlers is not None else (_build_dry_run_pull_handlers() if dry_run else None)
    plan_builder = pull_plan_builder or _default_pull_plan

    arm_outcomes: dict[str, dict[str, ArmSessionOutcome]] = {a: {} for a in selected_arms}
    disclosures: list[dict[str, Any]] = []
    for snap in snapshots:
        if "rule" in selected_arms:
            recs = rule_committee.synthesize_horizon(snap.horizon, _strip_llm_fields(snap.signals), regime=snap.regime)
            ret, tickers = _score_recommendations(recs, snap.forward_returns)
            arm_outcomes["rule"][snap.session] = ArmSessionOutcome("rule", snap.session, "ok", ret, len(recs), tickers)
        if "push" in selected_arms:
            arm_outcomes["push"][snap.session] = _run_llm_arm_session(
                "push", snap, [copy.deepcopy(s) for s in snap.signals], {}, committee=llm_committee, selector=selector
            )
        if "pull" in selected_arms:
            arm_outcomes["pull"][snap.session] = _run_pull_arm_session(
                snap, now_dt=now_dt, max_calls=max_calls, cache_dir=cache_dir, plan_builder=plan_builder,
                pull_handlers=eff_handlers, pull_snapshots=pull_snapshots, committee=llm_committee, selector=selector,
            )
        if "placebo_shuffled" in selected_arms:
            shuffled, status, dmap = shuffle_session_candidates(_actionable_signals(snap.signals), seed=_session_seed(seed, snap.session))
            if status != "ok":
                reason = "fewer_than_2_distinct_tickers_for_derangement"
                disclosures.append({"arm": "placebo_shuffled", "session": snap.session, "status": "insufficient_candidates", "reason": reason, "candidate_count": len(snap.signals)})
                arm_outcomes["placebo_shuffled"][snap.session] = ArmSessionOutcome("placebo_shuffled", snap.session, "insufficient_candidates", None, 0, (), reason=reason)
            else:
                arm_outcomes["placebo_shuffled"][snap.session] = _run_llm_arm_session(
                    "placebo_shuffled", snap, shuffled, {}, committee=llm_committee, selector=selector, permutation=dmap
                )

    contrasts = {
        label: _summarize_contrast(label, lhs, rhs, arm_outcomes, hurdle=hurdles[label], n_resamples=n_resamples, alpha=alpha_f, seed=seed + idx + 1)
        for idx, (label, lhs, rhs) in enumerate(PAIRED_CONTRASTS)
    }
    valid_labels = [lbl for lbl, row in contrasts.items() if row["p_value"] is not None]
    if valid_labels:
        bh = benjamini_hochberg([float(contrasts[lbl]["p_value"]) for lbl in valid_labels], alpha=alpha_f)
        for pos, lbl in enumerate(valid_labels):
            row = contrasts[lbl]
            row["q_value"], row["bh_rejected"] = bh.q_values[pos], bh.rejected[pos]
            row["meets_hurdle"] = bool(row["mean"] is not None and row["mean"] >= row["decision_threshold"] and bh.rejected[pos])

    config_sha = _sha256_canonical({"horizon": horizon, "horizon_sessions": h_sessions, "arms": list(selected_arms), "max_calls": max_calls, "seed": seed, "dry_run": dry_run, "alpha": alpha_f, "n_resamples": n_resamples, "decision_hurdles": hurdles})
    ledger_entries = (
        _append_ledger_entries(ledger_path, contrasts, horizon=horizon, h_sessions=h_sessions, dry_run=dry_run, now_iso=now_iso, git_commit=git_commit, config_sha=config_sha, dataset_fp=corpus_meta["dataset_fingerprint"])
        if ledger_path is not None else []
    )
    return {
        "generated_at": now_iso, "horizon": horizon, "horizon_sessions": h_sessions,
        "arms": list(selected_arms), "max_calls": max_calls, "seed": seed, "dry_run": dry_run,
        "network_attempts": 0 if dry_run else None, "alpha": alpha_f, "decision_hurdles": hurdles,
        "config_sha256": config_sha, "corpus": corpus_meta,
        "arm_summaries": {a: _summarize_arm(a, [arm_outcomes[a][s.session] for s in snapshots]) for a in selected_arms},
        "contrasts": contrasts, "disclosures": disclosures, "ledger_entries": ledger_entries,
        "sessions": {
            s.session: {"snapshot_sha256": s.snapshot_sha256, "exit_session": s.exit_session, "signal_count": len(s.signals), "arms": {a: arm_outcomes[a][s.session].to_dict() for a in selected_arms}}
            for s in snapshots
        },
    }


def _fmt_num(val: float | None, *, pct: bool = False, digits: int = 4) -> str:
    return "n/a" if val is None else (f"{float(val) * 100:.2f}%" if pct else f"{float(val):.{digits}f}")


def format_ablation_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize an ablation report to strict JSON (``allow_nan=False``)."""
    return json.dumps(report, indent=indent, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def format_ablation_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary of the 4-arm paired ablation."""
    c = report["corpus"]
    lines = [
        f"# 4-Arm Paired Ablation (`{report['horizon']}`)", "",
        f"- **Generated:** `{report['generated_at']}` | **Dry-run:** `{report['dry_run']}` | **Seed:** `{report['seed']}`",
        f"- **Sessions evaluated:** {c['evaluated_sessions']} (skipped no exit: {c['skipped_no_forward_return']}, split skips: {c['unadjusted_split_skips']})",
        f"- **Config SHA-256:** `{report['config_sha256'][:12]}` | **Dataset:** `{c['dataset_fingerprint'][:12]}`",
        "", "## Arm Summary", "",
        "| Arm | OK | Insuff | Failed | Mean Ret | Std | Mean Picks |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm, r in report["arm_summaries"].items():
        lines.append(f"| `{arm}` | {r['sessions_ok']} | {r['sessions_insufficient_candidates']} | {r['sessions_failed']} | {_fmt_num(r['mean_return'], pct=True)} | {_fmt_num(r['std_return'], pct=True)} | {_fmt_num(r['mean_selected_count'], digits=2)} |")
    lines.extend([
        "", "## Paired Contrasts (Pre-Registered Hurdles & BH-FDR)", "",
        "| Contrast | Status | n | Spread | Hurdle | Noise Floor (95%) | t-stat | p-value | q-value | Hurdle Met | Limiter |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ])
    for lbl, r in report["contrasts"].items():
        lines.append(f"| `{lbl}` | `{r['status']}` | {r['n']} | {_fmt_num(r['spread'], pct=True)} | {_fmt_num(r['decision_threshold'], pct=True)} | {_fmt_num(r['noise_floor'], pct=True)} | {_fmt_num(r['t_stat'], digits=2)} | {_fmt_num(r['p_value'])} | {_fmt_num(r['q_value'])} | `{r['meets_hurdle']}` | `{r['limiter']}` |")
    if report.get("disclosures"):
        lines.extend(["", "## Disclosures", ""])
        lines.extend(f"- `{d['session']}` `{d['arm']}`: `{d['status']}` ({d['reason']})" for d in report["disclosures"])
    return "\n".join(lines) + "\n"


def write_ablation_report(report: Mapping[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``ablation_report.json`` and ``ablation_report.md``."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    return {
        "json": atomic_write_text(base / "ablation_report.json", format_ablation_json(report)),
        "markdown": atomic_write_text(base / "ablation_report.md", format_ablation_markdown(report)),
    }


__all__ = [
    "ARM_ALIASES", "ArmSessionOutcome", "CANONICAL_ARMS", "DEFAULT_ABLATION_HURDLES",
    "HORIZON_TRADING_SESSIONS", "PAIRED_CONTRASTS", "SessionSnapshot",
    "deterministic_derangement", "format_ablation_json", "format_ablation_markdown",
    "parse_arms_arg", "run_paired_ablation", "shuffle_session_candidates", "write_ablation_report",
]
