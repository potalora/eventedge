"""4-arm paired ablation runner over identical read-only ``(session, horizon)`` snapshots.

Arms: ``rule`` (A), ``push`` (B), ``pull`` (C, Tier B two-hop), and
``placebo_shuffled`` (D, deterministic cross-ticker derangement ``perm[i] != i``).
Returns use next-session open total shareholder return aligned with ``metrics/outcomes``
via ``_common``. Zero DB mutations; ``dry_run=True`` never writes fake ledger trials.
"""

from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import hashlib
import itertools
import json
from pathlib import Path
import random
import secrets
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import VALID_COHORT_HORIZONS
from tradingagents.strategies.execution.ids import sha256_canonical
from tradingagents.strategies.experiments._common import (
    AuditCorpus, compute_total_return, fmt_num, format_utc_iso, load_readonly_corpus,
    parse_utc_timestamp, require_finite_float, write_report_files, xnys_sessions_between,
)
from tradingagents.strategies.experiments.pull_search import (
    DEFAULT_MAX_CALLS, EASTERN_TZ, MAX_CALL_OUTPUT_BYTES, MAX_HOPS,
    PullCallSpec, PullExecutionContext, PullToolHandler, PullToolSpec, SnapshotLookup,
    _validate_bounds, build_default_tool_registry, build_local_db_tool_registry,
    run_pull_search, session_close_cutoff_utc,
)
from tradingagents.strategies.experiments.stats import benjamini_hochberg, summarize_sample, ttest_1samp
from tradingagents.strategies.experiments.trial_ledger import TrialRecord, append_trial_record
from tradingagents.strategies.llm_utils import request_receipt
from tradingagents.strategies.orchestration.trading_calendar import XNYSCalendar
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation

RETURN_BASIS = "next_open_total_shareholder_return_gross_v2"
CANONICAL_ARMS: tuple[str, ...] = ("rule", "push", "pull", "placebo_shuffled")
ARM_ALIASES: dict[str, str] = {
    "a": "rule", "rule": "rule", "b": "push", "push": "push",
    "c": "pull", "pull": "pull", "d": "placebo_shuffled",
    "placebo": "placebo_shuffled", "placebo_shuffled": "placebo_shuffled",
}
PAIRED_CONTRASTS: tuple[tuple[str, str, str], ...] = (
    ("B-A", "push", "rule"), ("C-B", "pull", "push"),
    ("B-D", "push", "placebo_shuffled"), ("C-D", "pull", "placebo_shuffled"),
)
DEFAULT_ABLATION_HURDLES: dict[str, float] = {"B-A": 0.0025, "C-B": 0.0025, "B-D": 0.0025, "C-D": 0.0050}
HORIZON_TRADING_SESSIONS: dict[str, int] = {"30d": 20, "3m": 60, "6m": 126, "1y": 252}
_SHUFFLED_META_KEYS: tuple[str, ...] = (
    "llm_analysis", "thesis", "headline", "summary", "rationale", "reasoning",
    "evidence_claim", "news", "articles", "analysis_text", "catalyst",
    "eps_surprise_pct", "contract_amount", "cot_percentile", "drought_score",
    "trailing_return", "evidence_mode", "gate_reasons", "affected_peers",
)
_ACTION_SKIP_REASONS = frozenset({"unadjusted_corporate_action", "adjusted_flag_mismatch"})
_RUNTIME_PULL_FAILURE_STATUSES = frozenset({"source_error", "timeout", "deadline_exceeded", "invalid_payload", "non_pit_endpoint_blocked"})
_TRIAL_SEQ = itertools.count(1)
LlmSelectorFn = Callable[[str, str, str, list[dict[str, Any]], dict[str, Any]], str | list[dict[str, Any]]]
PullPlanBuilderFn = Callable[[str, list[dict[str, Any]], int], list[PullCallSpec]]


@dataclass(frozen=True)
class SessionSnapshot:
    session: str; horizon: str; entry_session: str; exit_session: str
    signals: tuple[dict[str, Any], ...]; regime: dict[str, Any]
    forward_returns: dict[tuple[str, str], float]; snapshot_sha256: str


@dataclass(frozen=True)
class ArmSessionOutcome:
    arm: str; session: str; status: str; portfolio_return: float | None
    selected_count: int; selected_tickers: tuple[str, ...]
    scored_count: int = 0; missing_price_count: int = 0
    prompt_sha256: str | None = None; pull_bundle_sha256: str | None = None
    pull_executed_calls: int = 0; pull_cache_hits: int = 0
    pull_dropped_future: int = 0; pull_dropped_undated: int = 0
    permutation: dict[str, str] | None = None; reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _actionable(signals: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in signals if not s.get("journal_only") and not (s.get("metadata") or {}).get("non_actionable_reason") and s.get("direction") in {"long", "short"}]


def _has_deadline_exhausted(signals: Sequence[Mapping[str, Any]]) -> bool:
    return any((s.get("metadata") or {}).get("analysis_failure_reason") == "model_deadline_exhausted" for s in signals)


def _callable_id(fn: Any) -> str:
    mod, qn = getattr(fn, "__module__", ""), getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None) or type(fn).__name__
    return f"{mod}.{qn}" if mod else str(qn)


def _check_research_hold(regime: Mapping[str, Any]) -> str | None:
    holds = regime.get("research_hold_reasons", [])
    if not holds:
        return None
    if not isinstance(holds, list) or any(type(r) is not str or not r for r in holds):
        raise ValueError("invalid_research_hold")
    return holds[0]


def parse_arms_arg(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Parse and validate arm selector string or sequence in canonical order."""
    selected: set[str] = set()
    for tok in (raw.split(",") if isinstance(raw, str) else list(raw)):
        if type(tok) is not str:
            raise ValueError(f"arm name must be a string, got {tok!r}")
        if not (key := tok.strip().lower()):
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
    perm, rng = list(range(n)), random.Random(seed)
    for i in range(n - 1, 0, -1):
        j = rng.randrange(0, i)
        perm[i], perm[j] = perm[j], perm[i]
    return tuple(perm)


def shuffle_session_candidates(signals: Sequence[Mapping[str, Any]], *, seed: int) -> tuple[list[dict[str, Any]], str, dict[str, str]]:
    """Derange catalyst/thesis/news blobs across distinct tickers within one session."""
    by_ticker: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sig in signals:
        if (tkr := str(sig.get("ticker", "")).strip().upper()):
            by_ticker[tkr].append(copy.deepcopy(dict(sig)))
    unique = sorted(by_ticker)
    if len(signals) < 2 or len(unique) < 2:
        return [], "insufficient_candidates", {}
    perm = deterministic_derangement(len(unique), seed=seed)
    donor_map = {unique[i]: unique[perm[i]] for i in range(len(unique))}
    seen: dict[str, int] = defaultdict(int)
    shuffled: list[dict[str, Any]] = []
    for sig in signals:
        target = copy.deepcopy(dict(sig))
        if not (tkr := str(target.get("ticker", "")).strip().upper()):
            continue
        donor_tkr = donor_map[tkr]
        donor = by_ticker[donor_tkr][seen[tkr] % len(by_ticker[donor_tkr])]
        seen[tkr] += 1
        t_meta = {k: v for k, v in (target.get("metadata") or {}).items() if not (isinstance(k, str) and k.startswith("pull_"))}
        d_meta = donor.get("metadata") if isinstance(donor.get("metadata"), Mapping) else {}
        for k in _SHUFFLED_META_KEYS:
            t_meta.pop(k, None)
            if k in d_meta:
                t_meta[k] = copy.deepcopy(d_meta[k])
        t_meta["placebo_donor_ticker"] = donor_tkr
        target["metadata"], target["llm_conviction"] = t_meta, donor.get("llm_conviction")
        shuffled.append(target)
    return shuffled, "ok", donor_map


def _strip_pull_fields(signals: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sig in signals:
        row = copy.deepcopy(dict(sig))
        if isinstance(row.get("metadata"), Mapping):
            row["metadata"] = {k: v for k, v in row["metadata"].items() if not (isinstance(k, str) and k.startswith("pull_"))}
        out.append(row)
    return out


def _strip_llm_fields(signals: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in _strip_pull_fields(signals):
        meta = dict(row.get("metadata") or {})
        if meta.get("raw_direction") in {"long", "short", "neutral"}:
            row["direction"] = meta["raw_direction"]
        try:
            rs = require_finite_float(row.get("raw_signal_score"), "raw_signal_score", allow_none=True)
        except ValueError:
            rs = None
        if rs is not None:
            row["score"] = rs
        row["llm_conviction"] = None
        meta.pop("llm_analysis", None)
        row["metadata"] = meta
        out.append(row)
    return out


def _load_session_snapshots(
    db_path: Path, *, horizon: str, horizon_sessions: int, session_filter: set[str] | None,
) -> tuple[list[SessionSnapshot], dict[str, Any], list[dict[str, Any]], AuditCorpus]:
    cal = XNYSCalendar()
    corpus = load_readonly_corpus([db_path], calendar=cal)
    all_ms = [s for series in corpus.closes.values() for s in series]
    cal_sessions = xnys_sessions_between(min(all_ms), max(all_ms), calendar=cal) if all_ms else ()
    sigs_by_sess: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in corpus.signals:
        if session_filter is None or ev.session in session_filter:
            meta = copy.deepcopy(ev.metadata)
            meta.setdefault("raw_direction", ev.raw_direction)
            sigs_by_sess[ev.session].append({
                "signal_id": ev.signal_id, "event_key": ev.event_key, "strategy": ev.strategy,
                "ticker": ev.ticker, "direction": ev.direction, "score": ev.score,
                "raw_signal_score": ev.raw_signal_score, "confidence": ev.confidence,
                "llm_conviction": ev.llm_conviction, "journal_only": ev.journal_only,
                "strategy_tags": ev.strategy_tags, "risk_tags": ev.risk_tags, "metadata": meta,
            })

    snapshots, disclosures = [], []
    skipped_no_exit = action_skips = open_fallbacks = 0
    for sess in sorted(sigs_by_sess):
        try:
            entry_d = cal.next_session(date.fromisoformat(sess))
            exit_d = cal.held_session(entry_d, horizon_sessions)
        except (ValueError, KeyError, IndexError):
            skipped_no_exit += 1; continue
        entry_s, exit_s = entry_d.isoformat(), exit_d.isoformat()
        fwd: dict[tuple[str, str], float] = {}
        checked: set[str] = set()
        for sig in sigs_by_sess[sess]:
            tkr, raw_dir = sig["ticker"], (sig.get("metadata") or {}).get("raw_direction")
            if tkr in checked or (sig["direction"] not in {"long", "short"} and raw_dir not in {"long", "short"}):
                continue
            checked.add(tkr)
            entry_px = corpus.opens.get(tkr, {}).get(entry_s)
            fallback = entry_px is None and entry_s in corpus.closes.get(tkr, {})
            if fallback:
                entry_px = corpus.closes[tkr][entry_s]
            if entry_px is None:
                continue
            ret, reason = compute_total_return(corpus, tkr, entry_s, exit_s, entry_price=entry_px)
            if reason in _ACTION_SKIP_REASONS:
                action_skips += 1
            elif ret is not None:
                if fallback:
                    open_fallbacks += 1
                    disclosures.append({"arm": "corpus", "session": sess, "status": "entry_price_fallback", "reason": "missing_next_session_open", "ticker": tkr, "entry_session": entry_s, "fallback": "entry_session_close"})
                fwd[(tkr, "long")], fwd[(tkr, "short")] = ret, -ret
        if not fwd:
            skipped_no_exit += 1; continue
        regime = copy.deepcopy(corpus.regimes.get(sess, {}))
        sha = sha256_canonical({"session": sess, "horizon": horizon, "entry_session": entry_s, "exit_session": exit_s, "signal_ids": [s["signal_id"] for s in sigs_by_sess[sess]], "regime": regime})[1]
        snapshots.append(SessionSnapshot(sess, horizon, entry_s, exit_s, tuple(sigs_by_sess[sess]), regime, fwd, sha))

    meta = {
        "db_path": str(db_path), "schema_version": corpus.db_meta[0]["schema_version"] if corpus.db_meta else 0,
        "return_basis": RETURN_BASIS, "total_signals": len(corpus.signals),
        "calendar_sessions": len(cal_sessions), "evaluated_sessions": len(snapshots),
        "skipped_no_forward_return": skipped_no_exit, "unadjusted_split_skips": action_skips,
        "unadjusted_action_skips": action_skips, "entry_open_fallback_count": open_fallbacks,
        "dataset_fingerprint": sha256_canonical([s.snapshot_sha256 for s in snapshots] or [str(db_path), len(corpus.signals)])[1],
    }
    return snapshots, meta, disclosures, corpus


def _default_pull_plan(session: str, signals: list[dict[str, Any]], max_calls: int) -> list[PullCallSpec]:
    _ = session
    tickers = sorted({str(s["ticker"]) for s in _actionable(signals)})
    if not tickers:
        return []
    chosen = tickers[: max(1, max_calls - 2)]
    hop1 = [PullCallSpec(f"ctx_{i}", "get_prior_journal", {"ticker": t}, hop=1) for i, t in enumerate(chosen, start=1)]
    hop2: list[PullCallSpec] = []
    for i, t in enumerate(chosen, start=1):
        if len(hop1) + len(hop2) < max_calls:
            hop1.append(PullCallSpec(f"ret_{i}", "get_trailing_returns", {"ticker": t}, hop=1))
        if len(hop1) + len(hop2) < max_calls:
            hop2.append(PullCallSpec(f"sec_{i}", "get_sec_submissions", {"ticker": t, "cik": f"prev:ctx_{i}.items.0.cik"}, hop=2))
    return (hop1 + hop2)[:max_calls]


def _build_dry_run_pull_handlers() -> dict[str, PullToolHandler]:
    def _j(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        t = str(args.get("ticker", "UNK")).upper()
        cik = (int.from_bytes(hashlib.sha256(t.encode()).digest()[:3], "big") % 899999) + 100000
        ts = format_utc_iso(ctx.as_of_cutoff_utc)
        return {"ticker": t, "recorded_at": ts, "items": [{"ticker": t, "cik": f"{cik:010d}", "note": f"dry-run context for {t}", "available_at": ts}]}

    def _r(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        t, ts = str(args.get("ticker", "UNK")).upper(), format_utc_iso(ctx.as_of_cutoff_utc)
        return {"ticker": t, "recorded_at": ts, "items": [{"window_sessions": 5, "total_return": 0.01, "available_at": ts}]}

    def _s(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        t = str(args.get("ticker", "UNK")).upper()
        return {"cik": str(args.get("cik", "0000000001")), "items": [{"form": "8-K", "filingDate": ctx.as_of_session, "acceptanceDateTime": ctx.as_of_cutoff_utc.astimezone(EASTERN_TZ).isoformat(), "primaryDocDescription": f"dry-run filing for {t}"}]}

    return {"get_prior_journal": _j, "get_trailing_returns": _r, "get_sec_submissions": _s}


def _dry_run_llm_select(arm: str, session: str, prompt: str, signals: list[dict[str, Any]], enrichment: dict[str, Any]) -> list[dict[str, Any]]:
    _ = (session, prompt)
    pm = enrichment.get("pull_evidence")
    by_t = pm["by_ticker"] if isinstance(pm, Mapping) and isinstance(pm.get("by_ticker"), Mapping) else {}
    pull_tkrs = {str(k).upper() for k, es in by_t.items() if isinstance(es, (list, tuple)) and any(PortfolioCommittee._has_nonempty_evidence(e) for e in es)}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for sig in _actionable(signals):
        grouped[(str(sig["ticker"]).upper(), str(sig["direction"]).lower())].append(sig)
    recs: list[dict[str, Any]] = []
    for (tkr, direction), group in sorted(grouped.items()):
        strats = sorted({str(s.get("strategy", "unknown")) for s in group})
        convs = [c for s in group if (c := PortfolioCommittee._extract_llm_conviction(s)) is not None]
        base = float(np.mean(convs)) if convs else float(np.mean([PortfolioCommittee._signal_raw_score(s) for s in group]))
        boost = (0.04 if PortfolioCommittee._clean_signal_for_prompt(group[0]).get("thesis") else 0.0) + (0.08 if arm == "pull" and tkr in pull_tkrs else 0.0)
        score = max(0.0, min(1.0, round(base + boost, 4)))
        if direction == "short" and len(strats) < 2 and (not convs or max(convs) < PortfolioCommittee.SHORT_CONVICTION_THRESHOLD):
            continue
        if score >= (PortfolioCommittee.SHORT_CONVICTION_THRESHOLD if direction == "short" else PortfolioCommittee.LONG_CONVICTION_THRESHOLD):
            recs.append({"ticker": tkr, "direction": direction, "confidence": score, "rationale": f"dry-run {arm} selection", "contributing_strategies": strats, "regime_alignment": "neutral"})
    return sorted(recs, key=lambda r: (-float(r["confidence"]), r["ticker"], r["direction"]))


def _score_outcome(
    arm: str, session: str, recs: Sequence[TradeRecommendation], fwd: Mapping[tuple[str, str], float],
    disclosures: list[dict[str, Any]], *, prompt_sha: str | None = None,
    permutation: dict[str, str] | None = None, pull_meta: Mapping[str, Any] | None = None,
) -> ArmSessionOutcome:
    tickers = tuple(r.ticker.upper() for r in recs)
    pm = dict(pull_meta or {})
    if not recs:
        return ArmSessionOutcome(arm, session, "ok", 0.0, 0, (), 0, 0, prompt_sha, permutation=permutation, **pm)
    realized = [fwd[(r.ticker.upper(), r.direction)] for r in recs if (r.ticker.upper(), r.direction) in fwd]
    scored, missing = len(realized), len(recs) - len(realized)
    if missing:
        disclosures.append({"arm": arm, "session": session, "status": "missing_forward_return" if not scored else "partial_missing_forward_return", "reason": f"{missing}_of_{len(recs)}_selected_missing_forward_return"})
    if not scored:
        return ArmSessionOutcome(arm, session, "missing_forward_return", None, len(recs), tickers, 0, missing, prompt_sha, permutation=permutation, reason="all_selected_missing_forward_return", **pm)
    return ArmSessionOutcome(arm, session, "ok", float(np.mean(realized)), len(recs), tickers, scored, missing, prompt_sha, permutation=permutation, **pm)


def _run_llm_arm(
    arm: str, snap: SessionSnapshot, signals: list[dict[str, Any]], enrichment: dict[str, Any], *,
    committee: PortfolioCommittee, selector: LlmSelectorFn | None, disclosures: list[dict[str, Any]],
    pull_meta: dict[str, Any] | None = None, permutation: dict[str, str] | None = None,
) -> ArmSessionOutcome:
    pm = pull_meta or {}
    if _has_deadline_exhausted(signals):
        return ArmSessionOutcome(arm, snap.session, "failed", None, 0, (), permutation=permutation, reason="model_deadline_exhausted", **pm)
    if (hold := _check_research_hold(snap.regime)) is not None:
        disclosures.append({"arm": arm, "session": snap.session, "status": "research_hold", "reason": hold})
        return ArmSessionOutcome(arm, snap.session, "research_hold", None, 0, (), permutation=permutation, reason=hold, **pm)
    eligible = _actionable(signals)
    filtered = committee._filter_signals_for_llm(eligible)
    prompt = committee._build_prompt(filtered, snap.regime, {}, [], enrichment=enrichment, horizon=snap.horizon)
    prompt_sha = request_receipt(model=committee._model_name, role="committee", effort=committee._effort, max_tokens=4096, temperature=committee._temperature, system=committee._build_system_prompt(snap.horizon), prompt=prompt)["prompt_sha256"]
    if not filtered:
        return ArmSessionOutcome(arm, snap.session, "ok", 0.0, 0, (), 0, 0, prompt_sha, permutation=permutation, **pm)
    if selector is None:
        recs = committee.synthesize_horizon(snap.horizon, eligible, regime=snap.regime, enrichment=enrichment)
        if (st := committee.last_decision_status.get("status")) in {"failed", "research_hold"}:
            reason = str(committee.last_decision_status.get("reason") or "model_failed")
            if st == "research_hold":
                disclosures.append({"arm": arm, "session": snap.session, "status": "research_hold", "reason": reason})
            return ArmSessionOutcome(arm, snap.session, str(st), None, 0, (), prompt_sha=prompt_sha, permutation=permutation, reason=reason, **pm)
    else:
        raw_out = selector(arm, snap.session, prompt, filtered, enrichment)
        parsed = committee._parse_llm_response(raw_out if isinstance(raw_out, str) else json.dumps(raw_out, allow_nan=False))
        if parsed is None or not committee._recommendations_are_grounded(parsed, filtered):
            return ArmSessionOutcome(arm, snap.session, "failed", None, 0, (), prompt_sha=prompt_sha, permutation=permutation, reason="invalid_model_response" if parsed is None else "invalid_model_attribution", **pm)
        parsed = [r for r in parsed if not (r.direction == "short" and len(set(r.contributing_strategies)) < 2 and r.confidence < committee._short_conviction_threshold)]
        recs = committee._finalize_recommendations(parsed, filtered)
    return _score_outcome(arm, snap.session, recs, snap.forward_returns, disclosures, prompt_sha=prompt_sha, permutation=permutation, pull_meta=pm)


def _run_pull_arm(
    snap: SessionSnapshot, *, now_dt: datetime, max_calls: int, cache_dir: str | Path | None,
    dry_run: bool, plan_builder: PullPlanBuilderFn, tool_registry: Mapping[str, PullToolSpec],
    pull_snapshots: Mapping[str, Any] | SnapshotLookup | None,
    committee: PortfolioCommittee, selector: LlmSelectorFn | None, disclosures: list[dict[str, Any]],
) -> ArmSessionOutcome:
    pull_sigs = _strip_pull_fields(snap.signals)
    if _has_deadline_exhausted(pull_sigs):
        return ArmSessionOutcome("pull", snap.session, "failed", None, 0, (), reason="model_deadline_exhausted")
    if (hold := _check_research_hold(snap.regime)) is not None:
        disclosures.append({"arm": "pull", "session": snap.session, "status": "research_hold", "reason": hold})
        return ArmSessionOutcome("pull", snap.session, "research_hold", None, 0, (), reason=hold)
    plan = plan_builder(snap.session, pull_sigs, max_calls)
    bundle = run_pull_search(plan, as_of_session=snap.session, as_of_cutoff=session_close_cutoff_utc(snap.session), now_utc=now_dt, registry=tool_registry, snapshots=pull_snapshots, cache_dir=cache_dir, max_hops=MAX_HOPS, max_calls=max_calls)
    ptrace = {"pull_bundle_sha256": bundle.bundle_sha256, "pull_executed_calls": bundle.executed_calls, "pull_cache_hits": bundle.cache_hits, "pull_dropped_future": bundle.dropped_future_items, "pull_dropped_undated": bundle.dropped_undated_items}
    uncfg = sorted({r.tool for r in bundle.receipts if r.status == "unconfigured_tool" or "no handler configured" in (r.error or "")})
    fail_counts = dict(sorted((st, sum(r.status == st for r in bundle.receipts)) for st in {r.status for r in bundle.receipts if r.status != "ok"}))
    if not dry_run and plan and bundle.executed_calls == 0:
        if uncfg and not (set(fail_counts) - {"unconfigured_tool", "invalid_ref"}):
            reason = f"no handler configured for tool(s): {','.join(uncfg)}"
            disclosures.append({"arm": "pull", "session": snap.session, "status": "unconfigured_tool", "reason": reason, "failure_counts": fail_counts})
            return ArmSessionOutcome("pull", snap.session, "unconfigured_tool", None, 0, (), reason=reason, **ptrace)
        counts_str = ",".join(f"{k}={v}" for k, v in fail_counts.items())
        reason = f"pull_all_calls_failed: {counts_str}" if counts_str else "pull_all_calls_failed"
        disclosures.append({"arm": "pull", "session": snap.session, "status": "pull_all_calls_failed", "reason": reason, "failure_counts": fail_counts})
        return ArmSessionOutcome("pull", snap.session, "failed", None, 0, (), reason=reason, **ptrace)
    if not dry_run and uncfg:
        disclosures.append({"arm": "pull", "session": snap.session, "status": "partial_unconfigured_tool", "reason": f"unconfigured tool(s): {','.join(uncfg)}"})
    runtime_fails = {k: v for k, v in fail_counts.items() if k in _RUNTIME_PULL_FAILURE_STATUSES}
    if not dry_run and runtime_fails:
        counts_str = ",".join(f"{k}={v}" for k, v in runtime_fails.items())
        disclosures.append({"arm": "pull", "session": snap.session, "status": "partial_pull_call_failed", "reason": f"partial pull call failure(s): {counts_str}", "failure_counts": runtime_fails})

    by_t: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in bundle.receipts:
        if rec.status != "ok":
            continue
        out = bundle.outputs.get(rec.call_id)
        raw_tkr = (rec.resolved_args or {}).get("ticker")
        tkr = raw_tkr.strip().upper() if isinstance(raw_tkr, str) and raw_tkr.strip() else "SESSION"
        items = list(out["items"]) if isinstance(out, Mapping) and isinstance(out.get("items"), list) else ([dict(out)] if isinstance(out, Mapping) and out else (list(out) if isinstance(out, list) else []))
        entry: dict[str, Any] = {"call_id": rec.call_id, "tool": rec.tool, "items": items, "bundle_sha256": bundle.bundle_sha256}
        if isinstance(out, Mapping) and isinstance(out.get("summary"), str) and out["summary"].strip():
            entry["summary"] = out["summary"].strip()
        if PortfolioCommittee._has_nonempty_evidence(entry):
            by_t[tkr].append(entry)
    return _run_llm_arm("pull", snap, pull_sigs, {"pull_evidence": {"by_ticker": dict(by_t)}} if by_t else {}, committee=committee, selector=selector, disclosures=disclosures, pull_meta=ptrace)


def _summarize_contrast(label: str, lhs: str, rhs: str, outcomes: Mapping[str, Mapping[str, ArmSessionOutcome]], *, hurdle: float, n_resamples: int, alpha: float, seed: int) -> dict[str, Any]:
    meta = {"contrast": label, "lhs": lhs, "rhs": rhs, "q_value": None, "bh_rejected": None, "decision_threshold": hurdle, "meets_hurdle": False}
    if lhs not in outcomes or rhs not in outcomes:
        return {**summarize_sample([], alpha=alpha, seed=seed, n_resamples=n_resamples), **meta, "status": "arm_not_run", "paired_sessions": [], "spread": None, "limiter": "arm_not_run"}
    lm, rm = outcomes[lhs], outcomes[rhs]
    common = sorted(s for s in lm.keys() & rm.keys() if lm[s].status == "ok" and rm[s].status == "ok" and lm[s].portfolio_return is not None and rm[s].portfolio_return is not None)
    if not common:
        return {**summarize_sample([], alpha=alpha, seed=seed, n_resamples=n_resamples), **meta, "paired_sessions": [], "spread": None, "limiter": "no_paired_sessions"}
    summary = summarize_sample([float(lm[s].portfolio_return) - float(rm[s].portfolio_return) for s in common], alpha=alpha, seed=seed, n_resamples=n_resamples)  # type: ignore[arg-type]
    return {**summary, **meta, "paired_sessions": common, "spread": summary["mean"]}


def _summarize_arm(arm: str, outcomes: Sequence[ArmSessionOutcome]) -> dict[str, Any]:
    ok_rets = [o.portfolio_return for o in outcomes if o.status == "ok" and o.portfolio_return is not None]
    tt = ttest_1samp(ok_rets, popmean=0.0) if ok_rets else None
    return {
        "arm": arm, "sessions_total": len(outcomes), "sessions_ok": len(ok_rets),
        "sessions_insufficient_candidates": sum(o.status == "insufficient_candidates" for o in outcomes),
        "sessions_unconfigured": sum(o.status == "unconfigured_tool" for o in outcomes),
        "sessions_research_hold": sum(o.status == "research_hold" for o in outcomes),
        "sessions_missing_forward_return": sum(o.status == "missing_forward_return" for o in outcomes),
        "sessions_failed": sum(o.status == "failed" for o in outcomes),
        "mean_return": tt.mean if tt else None, "std_return": tt.std if tt else None,
        "mean_selected_count": float(np.mean([o.selected_count for o in outcomes if o.status == "ok"])) if ok_rets else None,
        "total_pull_calls": sum(o.pull_executed_calls for o in outcomes),
        "total_pull_cache_hits": sum(o.pull_cache_hits for o in outcomes),
        "total_dropped_future": sum(o.pull_dropped_future for o in outcomes),
        "total_dropped_undated": sum(o.pull_dropped_undated for o in outcomes),
    }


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
    alpha_f = require_finite_float(alpha, "alpha")
    assert alpha_f is not None
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha!r}")
    _validate_bounds(MAX_HOPS, max_calls, MAX_CALL_OUTPUT_BYTES)
    selected_arms = parse_arms_arg(arms)
    now_dt = datetime.now(timezone.utc) if now_utc is None else parse_utc_timestamp(now_utc, field_name="now_utc")
    now_iso = format_utc_iso(now_dt)
    hurdles = dict(DEFAULT_ABLATION_HURDLES)
    for k, v in (decision_hurdles or {}).items():
        if k not in hurdles:
            raise ValueError(f"invalid decision hurdle ({k!r}: {v!r})")
        hurdles[k] = float(require_finite_float(v, f"decision_hurdles[{k!r}]"))  # type: ignore[arg-type]

    db_file = Path(db_path)
    snapshots, corpus_meta, disclosures, corpus = _load_session_snapshots(db_file, horizon=horizon, horizon_sessions=h_sessions, session_filter={str(s).strip() for s in sessions} if sessions is not None else None)
    cfg = DEFAULT_GENERATION_CONFIG if config is None else config
    rule_comm, llm_comm = PortfolioCommittee(cfg, enabled=False), PortfolioCommittee(cfg, enabled=not dry_run and llm_fn is None)
    selector = llm_fn if llm_fn is not None else (_dry_run_llm_select if dry_run else None)
    tool_reg = (
        build_local_db_tool_registry(None, include_sec=False, extra_handlers=pull_handlers) if pull_handlers is not None
        else (build_default_tool_registry(_build_dry_run_pull_handlers()) if dry_run else build_local_db_tool_registry(db_file, corpus=corpus))
    )
    plan_builder = pull_plan_builder or _default_pull_plan

    arm_outcomes: dict[str, dict[str, ArmSessionOutcome]] = {a: {} for a in selected_arms}
    for snap in snapshots:
        if "rule" in selected_arms:
            rule_recs = rule_comm.synthesize_horizon(snap.horizon, _strip_llm_fields(snap.signals), regime=snap.regime)
            if (rst := rule_comm.last_decision_status.get("status")) in {"failed", "research_hold"}:
                reason = str(rule_comm.last_decision_status.get("reason") or "rule_failed")
                if rst == "research_hold":
                    disclosures.append({"arm": "rule", "session": snap.session, "status": "research_hold", "reason": reason})
                arm_outcomes["rule"][snap.session] = ArmSessionOutcome("rule", snap.session, str(rst), None, 0, (), reason=reason)
            else:
                arm_outcomes["rule"][snap.session] = _score_outcome("rule", snap.session, rule_recs, snap.forward_returns, disclosures)
        if "push" in selected_arms:
            arm_outcomes["push"][snap.session] = _run_llm_arm("push", snap, _strip_pull_fields(snap.signals), {}, committee=llm_comm, selector=selector, disclosures=disclosures)
        if "pull" in selected_arms:
            arm_outcomes["pull"][snap.session] = _run_pull_arm(snap, now_dt=now_dt, max_calls=max_calls, cache_dir=cache_dir, dry_run=dry_run, plan_builder=plan_builder, tool_registry=tool_reg, pull_snapshots=pull_snapshots, committee=llm_comm, selector=selector, disclosures=disclosures)
        if "placebo_shuffled" in selected_arms:
            if _has_deadline_exhausted(snap.signals):
                arm_outcomes["placebo_shuffled"][snap.session] = ArmSessionOutcome("placebo_shuffled", snap.session, "failed", None, 0, (), reason="model_deadline_exhausted")
            elif (hold := _check_research_hold(snap.regime)) is not None:
                disclosures.append({"arm": "placebo_shuffled", "session": snap.session, "status": "research_hold", "reason": hold})
                arm_outcomes["placebo_shuffled"][snap.session] = ArmSessionOutcome("placebo_shuffled", snap.session, "research_hold", None, 0, (), reason=hold)
            else:
                s_seed = int.from_bytes(hashlib.sha256(f"{seed}:{snap.session}".encode()).digest()[:8], "big")
                shuffled, st, dmap = shuffle_session_candidates(_strip_pull_fields(_actionable(snap.signals)), seed=s_seed)
                if st != "ok":
                    reason = "fewer_than_2_distinct_tickers_for_derangement"
                    disclosures.append({"arm": "placebo_shuffled", "session": snap.session, "status": "insufficient_candidates", "reason": reason, "candidate_count": len(snap.signals)})
                    arm_outcomes["placebo_shuffled"][snap.session] = ArmSessionOutcome("placebo_shuffled", snap.session, "insufficient_candidates", None, 0, (), reason=reason)
                else:
                    arm_outcomes["placebo_shuffled"][snap.session] = _run_llm_arm("placebo_shuffled", snap, shuffled, {}, committee=llm_comm, selector=selector, disclosures=disclosures, permutation=dmap)

    contrasts = {lbl: _summarize_contrast(lbl, lhs, rhs, arm_outcomes, hurdle=hurdles[lbl], n_resamples=n_resamples, alpha=alpha_f, seed=seed + i + 1) for i, (lbl, lhs, rhs) in enumerate(PAIRED_CONTRASTS)}
    valid_labels = [lbl for lbl, r in contrasts.items() if r["p_value"] is not None]
    if valid_labels:
        bh = benjamini_hochberg([float(contrasts[lbl]["p_value"]) for lbl in valid_labels], alpha=alpha_f)
        for pos, lbl in enumerate(valid_labels):
            r = contrasts[lbl]
            r["q_value"], r["bh_rejected"] = bh.q_values[pos], bh.rejected[pos]
            r["meets_hurdle"] = bool(r["mean"] is not None and r["mean"] >= r["decision_threshold"] and bh.rejected[pos])

    handlers_fp: dict[str, Any] = (
        {"custom": True, "handlers": {str(k): _callable_id(v) for k, v in sorted(pull_handlers.items(), key=lambda kv: str(kv[0]))}}
        if pull_handlers is not None
        else {"custom": False, "mode": "dry_run" if dry_run else "local_db"}
    )
    snapshots_fp: dict[str, Any] = (
        {"present": False} if pull_snapshots is None
        else ({"present": True, "kind": "callable", "id": _callable_id(pull_snapshots)} if callable(pull_snapshots)
              else {"present": True, "kind": "mapping", "keys": sorted(str(k) for k in pull_snapshots)})
    )
    config_sha = sha256_canonical({
        "horizon": horizon, "horizon_sessions": h_sessions, "arms": list(selected_arms), "max_calls": max_calls,
        "seed": seed, "dry_run": dry_run, "alpha": alpha_f, "n_resamples": n_resamples, "decision_hurdles": hurdles,
        "return_basis": RETURN_BASIS, "model": llm_comm._model_name, "effort": llm_comm._effort,
        "temperature": llm_comm._temperature, "short_conviction_threshold": llm_comm._short_conviction_threshold,
        "long_conviction_threshold": llm_comm._long_conviction_threshold, "pull_plan_builder": _callable_id(plan_builder),
        "pull_handlers": handlers_fp, "pull_snapshots": snapshots_fp, "use_cache_dir": cache_dir is not None,
        "selector": _callable_id(llm_fn) if llm_fn is not None else ("dry_run" if dry_run else "committee"),
    })[1]

    ledger_entries: list[str] = []
    ledger_skipped_reason = "dry_run" if (ledger_path is not None and dry_run) else None
    if ledger_path is not None and not dry_run:
        dfp = corpus_meta["dataset_fingerprint"]
        for lbl, r in contrasts.items():
            if r["status"] == "arm_not_run":
                continue
            tid = (
                f"ablation-{horizon}-{lbl}-"
                + sha256_canonical({
                    "horizon": horizon, "contrast": lbl, "config_sha": config_sha,
                    "dataset_fp": dfp, "git_commit": git_commit, "recorded_at": now_iso,
                    "seq": next(_TRIAL_SEQ), "nonce": secrets.token_hex(8),
                })[1][:16]
            )
            append_trial_record(
                ledger_path,
                TrialRecord(
                    trial_id=tid, recorded_at=now_iso, experiment_kind="paired_ablation",
                    label=f"{horizon}:{lbl}", git_commit=git_commit, config_sha256=config_sha,
                    dataset_fingerprint=dfp, n_obs=int(r["n"]), primary_metric=r["mean"],
                    sharpe=r["sharpe"], p_value=r["p_value"], hypothesis_count=1,
                    metadata={
                        "contrast": lbl, "lhs": r["lhs"], "rhs": r["rhs"], "horizon": horizon,
                        "horizon_sessions": h_sessions, "dry_run": False, "return_basis": RETURN_BASIS,
                        "decision_threshold": r["decision_threshold"], "q_value": r["q_value"],
                        "status": r["status"],
                    },
                ),
            )
            ledger_entries.append(tid)

    return {
        "generated_at": now_iso, "horizon": horizon, "horizon_sessions": h_sessions, "return_basis": RETURN_BASIS,
        "arms": list(selected_arms), "max_calls": max_calls, "seed": seed, "dry_run": dry_run,
        "network_attempts": 0 if dry_run else None, "alpha": alpha_f, "decision_hurdles": hurdles,
        "config_sha256": config_sha, "corpus": corpus_meta,
        "arm_summaries": {a: _summarize_arm(a, [arm_outcomes[a][s.session] for s in snapshots]) for a in selected_arms},
        "contrasts": contrasts, "disclosures": disclosures, "ledger_entries": ledger_entries,
        "ledger_skipped_reason": ledger_skipped_reason,
        "sessions": {s.session: {"snapshot_sha256": s.snapshot_sha256, "entry_session": s.entry_session, "exit_session": s.exit_session, "signal_count": len(s.signals), "arms": {a: arm_outcomes[a][s.session].to_dict() for a in selected_arms}} for s in snapshots},
    }


def format_ablation_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize an ablation report to strict JSON (``allow_nan=False``)."""
    return json.dumps(report, indent=indent, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def format_ablation_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary of the 4-arm paired ablation."""
    c = report["corpus"]
    lines = [
        f"# 4-Arm Paired Ablation (`{report['horizon']}`)", "",
        f"- **Generated:** `{report['generated_at']}` | **Dry-run:** `{report['dry_run']}` | **Seed:** `{report['seed']}`",
        f"- **Return basis:** `{c.get('return_basis', RETURN_BASIS)}` (open fallbacks: {c.get('entry_open_fallback_count', 0)})",
        f"- **Sessions evaluated:** {c['evaluated_sessions']} (skipped no exit: {c['skipped_no_forward_return']}, action skips: {c['unadjusted_split_skips']})",
        f"- **Config SHA-256:** `{report['config_sha256'][:12]}` | **Dataset:** `{c['dataset_fingerprint'][:12]}`", "",
        "## Arm Summary", "",
        "| Arm | OK | Insuff | Uncfg | Hold | NoPx | Failed | Mean Ret | Std | Mean Picks |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *(f"| `{a}` | {r['sessions_ok']} | {r['sessions_insufficient_candidates']} | {r.get('sessions_unconfigured', 0)} | {r.get('sessions_research_hold', 0)} | {r.get('sessions_missing_forward_return', 0)} | {r['sessions_failed']} | {fmt_num(r['mean_return'], pct=True)} | {fmt_num(r['std_return'], pct=True)} | {fmt_num(r['mean_selected_count'], digits=2)} |" for a, r in report["arm_summaries"].items()),
        "", "## Paired Contrasts (Pre-Registered Hurdles & BH-FDR)", "",
        "| Contrast | Status | n | Spread | Hurdle | Noise Floor | t-stat | p-value | q-value | Hurdle Met | Limiter |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
        *(f"| `{lbl}` | `{r['status']}` | {r['n']} | {fmt_num(r['spread'], pct=True)} | {fmt_num(r['decision_threshold'], pct=True)} | {fmt_num(r['noise_floor'], pct=True)} | {fmt_num(r['t_stat'], digits=2)} | {fmt_num(r['p_value'])} | {fmt_num(r['q_value'])} | `{r['meets_hurdle']}` | `{r['limiter']}` |" for lbl, r in report["contrasts"].items()),
    ]
    if report.get("ledger_skipped_reason"):
        lines.extend(["", f"- **Trial ledger:** skipped (`{report['ledger_skipped_reason']}`)"])
    if report.get("disclosures"):
        lines.extend(["", "## Disclosures", "", *(f"- `{d['session']}` `{d['arm']}`: `{d['status']}` ({d['reason']})" for d in report["disclosures"])])
    return "\n".join(lines) + "\n"


def write_ablation_report(report: Mapping[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``ablation_report.json`` and ``ablation_report.md``."""
    written = write_report_files(out_dir, "ablation_report", report, format_ablation_markdown(report))
    return {"json": Path(written["json"]), "markdown": Path(written["markdown"])}


__all__ = [
    "ARM_ALIASES", "ArmSessionOutcome", "CANONICAL_ARMS", "DEFAULT_ABLATION_HURDLES",
    "HORIZON_TRADING_SESSIONS", "PAIRED_CONTRASTS", "RETURN_BASIS", "SessionSnapshot",
    "deterministic_derangement", "format_ablation_json", "format_ablation_markdown",
    "parse_arms_arg", "run_paired_ablation", "shuffle_session_candidates", "write_ablation_report",
]
