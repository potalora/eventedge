"""Read-only Track 1 & full offline diagnostic audit over generation SQLite DBs.

Zero live network I/O. Reads v2 and v3 generation databases strictly via
``GenerationDB.open_readonly()``, never back-fills today's live ``marketCap``,
never mixes monthly/weekly Ken French factors into daily CAR estimation, and
handles unadjusted ``marks`` against ``corporate_actions`` splits fail-closed.
"""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.experiments.stats import (
    OlsFactorModel,
    benjamini_hochberg,
    bootstrap_ci,
    compute_abnormal_returns,
    fit_ols_factor_model,
    matched_random_null,
    student_t_two_sided_p,
    sum_car,
    ttest_1samp,
)
from tradingagents.strategies.experiments.trial_ledger import (
    TrialRecord,
    append_trial_record,
)
from tradingagents.strategies.orchestration._io import atomic_write_text
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger.book import _unpack_signal_context
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    build_portfolio_risk_context,
)

CAP_TIERS: tuple[str, ...] = ("micro", "small", "mid", "large", "mega", "etf_or_unknown")
DEFAULT_DECISION_THRESHOLDS: dict[str, float] = {
    "causal_car": 0.005,
    "matched_random_null": 0.005,
    "track1_breakdown": 0.005,
    "co_occurrence": 0.005,
    "pm_selection_spread": 0.0025,
    "rule_only_replay": 0.50,
    "budget_sweep": -0.0025,
}
_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_COMPACT_RE = re.compile(r"^\d{8}$")
_DATE_MONTHLY_RE = re.compile(r"^\d{6}$")
_COHORT_RE = re.compile(r"^horizon_([^_]+)_size_([^_]+)$")
_FF_ALIASES: dict[str, str] = {
    "mkt-rf": "mkt_rf",
    "mkt_rf": "mkt_rf",
    "mktrf": "mkt_rf",
    "smb": "smb",
    "hml": "hml",
    "rmw": "rmw",
    "cma": "cma",
    "rf": "rf",
}
_FF3_COLS: tuple[str, ...] = ("mkt_rf", "smb", "hml")
_FF5_COLS: tuple[str, ...] = ("mkt_rf", "smb", "hml", "rmw", "cma")


def classify_cap_tier(market_cap: float | None) -> str:
    """Classify pre-session USD market cap into canonical tiers without imputing 0."""
    val = _parse_pos_float(market_cap)
    if val is None:
        return "etf_or_unknown"
    if val < 300_000_000.0:
        return "micro"
    if val < 2_000_000_000.0:
        return "small"
    if val < 10_000_000_000.0:
        return "mid"
    if val < 200_000_000_000.0:
        return "large"
    return "mega"


def _parse_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_pos_float(value: Any) -> float | None:
    num = _parse_finite_float(value)
    return num if (num is not None and num > 0.0) else None


def _normalize_date_str(raw: Any) -> str:
    if isinstance(raw, pd.Timestamp):
        if pd.isna(raw):
            raise ValueError("date value is NaT")
        return raw.date().isoformat()
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if _DATE_MONTHLY_RE.fullmatch(text):
        raise ValueError(f"monthly Ken French date {text!r} rejected; daily FF3/FF5 required")
    if _DATE_COMPACT_RE.fullmatch(text):
        iso = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    elif _DATE_ISO_RE.fullmatch(text):
        iso = text
    else:
        raise ValueError(f"unsupported factor date format: {text!r}")
    try:
        return date.fromisoformat(iso).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid calendar date: {text!r}") from exc


def _verify_daily_spacing(sessions: list[str]) -> None:
    if len(sessions) < 2:
        return
    ordered = sorted(date.fromisoformat(s) for s in sessions)
    gaps = [(b - a).days for a, b in zip(ordered, ordered[1:])]
    if gaps and float(np.median(gaps)) > 5.0:
        raise ValueError(
            "weekly/monthly or low-frequency factor table rejected; daily FF3/FF5 required"
        )


def load_daily_ff_factors(
    source: str | Path | pd.DataFrame | Mapping[str, Mapping[str, float]],
    *,
    values_in_percent: bool = False,
) -> tuple[dict[str, dict[str, float]], tuple[str, ...]]:
    """Load and validate pre-fetched daily FF3/FF5 factors (rejects weekly/monthly)."""
    scale = 0.01 if values_in_percent else 1.0
    rows_raw: list[tuple[str, dict[str, float]]] = []

    def _canon(mapping: Mapping[str, Any]) -> dict[str, float]:
        out: dict[str, float] = {}
        for k, v in mapping.items():
            canon = _FF_ALIASES.get(str(k).strip().lower())
            if canon is None:
                continue
            num = _parse_finite_float(v)
            if num is None:
                raise ValueError(f"non-finite FF factor value for {k!r}: {v!r}")
            out[canon] = num * scale
        return out

    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(path)
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        hdr = next(
            (i for i, ln in enumerate(lines) if any(k in ln.lower() for k in ("mkt-rf", "mkt_rf", "mktrf"))),
            None,
        )
        if hdr is None:
            raise ValueError(f"no FF3/FF5 header found in {path}")
        for row in csv.DictReader(lines[hdr:]):
            if not row:
                continue
            first_key = next(iter(row.keys()))
            raw_d = (
                row.get("date") or row.get("Date") or row.get("session")
                or row.get("Session") or row.get(first_key) or ""
            ).strip()
            if not raw_d:
                continue
            if not any(rx.fullmatch(raw_d) for rx in (_DATE_ISO_RE, _DATE_COMPACT_RE, _DATE_MONTHLY_RE)):
                if rows_raw:
                    break
                continue
            rows_raw.append((_normalize_date_str(raw_d), _canon(row)))
    elif isinstance(source, pd.DataFrame):
        date_col = next((c for c in source.columns if str(c).strip().lower() in {"date", "session"}), None)
        for idx_val, rec in source.iterrows():
            raw_d = rec[date_col] if date_col is not None else idx_val
            rows_raw.append((_normalize_date_str(raw_d), _canon(rec.to_dict())))
    elif isinstance(source, Mapping):
        for raw_d, rec in source.items():
            if not isinstance(rec, Mapping):
                raise ValueError("daily_ff_factors mapping values must be dicts")
            rows_raw.append((_normalize_date_str(raw_d), _canon(rec)))
    else:
        raise TypeError(f"unsupported daily_ff_factors type: {type(source).__name__}")

    if not rows_raw:
        raise ValueError("daily_ff_factors contains no valid observations")
    table: dict[str, dict[str, float]] = {}
    for sess, vals in rows_raw:
        if not all(col in vals for col in _FF3_COLS):
            raise ValueError(f"daily FF factors row {sess} missing required FF3 columns {_FF3_COLS}")
        table[sess] = vals
    _verify_daily_spacing(list(table.keys()))
    factor_cols = _FF5_COLS if all(all(c in v for c in _FF5_COLS) for v in table.values()) else _FF3_COLS
    return table, factor_cols


def _normalize_historical_market_caps(raw: Mapping[Any, Any] | None) -> dict[tuple[str, str], float]:
    """Normalize point-in-time market caps; rejects undated ``{ticker: mcap}`` maps."""
    if raw is None:
        return {}
    out: dict[tuple[str, str], float] = {}
    for key, val in raw.items():
        if isinstance(key, tuple) and len(key) == 2:
            tkr, sess, mcap = str(key[0]).strip().upper(), _normalize_date_str(key[1]), _parse_pos_float(val)
            if tkr and mcap is not None:
                out[(tkr, sess)] = mcap
        elif isinstance(key, str) and isinstance(val, Mapping):
            sess = _normalize_date_str(key)
            for rt, rm in val.items():
                tkr, mcap = str(rt).strip().upper(), _parse_pos_float(rm)
                if tkr and mcap is not None:
                    out[(tkr, sess)] = mcap
        else:
            raise ValueError(
                "historical_market_caps must be point-in-time keyed by (ticker, session) "
                "or {session: {ticker: market_cap}}; undated {ticker: market_cap} maps are forbidden"
            )
    return out


@dataclass(frozen=True)
class _SignalEvent:
    signal_id: str
    session: str
    strategy: str
    ticker: str
    direction: str
    raw_direction: str
    event_key: str
    score: float
    raw_signal_score: float
    confidence: float
    llm_conviction: float | None
    journal_only: bool
    sector: str
    market_cap: float | None
    market_cap_source: str
    cap_tier: str
    strategy_tags: tuple[str, ...]
    risk_tags: tuple[str, ...]
    metadata: dict[str, Any]


@dataclass(frozen=True)
class _CommitteeRecord:
    cohort_id: str
    horizon: str
    size_profile: str
    session: str
    recommendations: tuple[dict[str, Any], ...]
    selected_signal_ids: frozenset[str]


@dataclass
class _Corpus:
    db_meta: list[dict[str, Any]]
    signals: list[_SignalEvent]
    duplicate_signal_count: int
    closes: dict[str, dict[str, float]]
    opens: dict[str, dict[str, float]]
    mark_adjusted: dict[str, dict[str, int]]
    unadjusted_marks_count: int
    verified_splits: dict[tuple[str, str], float]
    blocked_splits: set[tuple[str, str]]
    regimes: dict[str, dict[str, Any]]
    committee_records: list[_CommitteeRecord]
    ticker_context_meta: dict[tuple[str, str], tuple[str, str]]


@dataclass
class _ReturnGrid:
    calendar: tuple[str, ...]
    sess_idx: dict[str, int]
    returns: dict[str, dict[str, float]]
    split_blocked_steps: set[tuple[str, str]]
    verified_splits_applied: int
    unadjusted_split_steps_skipped: int


def _group_stats(values: Sequence[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "mean": float(np.mean(values)) if values else None,
        "std": (
            0.0
            if len(values) >= 2 and np.all(np.asarray(values, dtype=float) == values[0])
            else float(np.std(np.asarray(values, dtype=float) - values[0], ddof=1))
            if len(values) >= 2
            else None
        ),
    }


def _noise_floor_95(std: float | None, n: int) -> float | None:
    if std is None or n < 2 or not math.isfinite(std):
        return None
    return float(1.96 * std / math.sqrt(n))


def _welch_ttest(a: Sequence[float], b: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    if len(a) < 2 or len(b) < 2:
        return (float(np.mean(a)) - float(np.mean(b)) if (a and b) else None), None, None
    aa, bb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    spread = float(np.mean(aa) - np.mean(bb))
    va = 0.0 if np.all(aa == aa[0]) else float(np.var(aa - aa[0], ddof=1))
    vb = 0.0 if np.all(bb == bb[0]) else float(np.var(bb - bb[0], ddof=1))
    na, nb = len(aa), len(bb)
    se2 = va / na + vb / nb
    if not math.isfinite(se2) or se2 <= 0.0:
        return spread, None, None
    t_stat = spread / math.sqrt(se2)
    denom = ((va / na) ** 2) / (na - 1) + ((vb / nb) ** 2) / (nb - 1)
    if denom <= 0.0 or not math.isfinite(denom):
        return spread, None, None
    return spread, float(t_stat), student_t_two_sided_p(t_stat, max(1, int(math.floor((se2 * se2) / denom))))


def _unavailable_summary(
    *, decision_threshold: float, limiter: str, status: str = "unavailable", **extra: Any
) -> dict[str, Any]:
    return {
        "status": status,
        "n": 0,
        "spread": None,
        "mean": None,
        "median": None,
        "std": None,
        "hit_rate": None,
        "t_stat": None,
        "p_value": None,
        "bootstrap_ci": None,
        "decision_threshold": decision_threshold,
        "noise_floor": None,
        "limiter": limiter,
        **extra,
    }


def _summarize_values(
    values: Sequence[float],
    *,
    decision_threshold: float,
    seed: int,
    n_resamples: int = 1000,
    empty_limiter: str = "no_evaluated_events",
) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return _unavailable_summary(
            decision_threshold=decision_threshold, limiter=empty_limiter, status="insufficient_data"
        )
    tt = ttest_1samp(values, popmean=0.0)
    ci = bootstrap_ci(values, n_resamples=n_resamples, seed=seed)
    status, limiter = (
        ("insufficient_data", "n_lt_2")
        if n < 2
        else ("degenerate_variance", "zero_sample_variance")
        if tt.t_stat is None
        else ("ok", "none")
    )
    return {
        "status": status,
        "n": n,
        "spread": tt.mean,
        "mean": tt.mean,
        "median": float(np.median(values)),
        "std": tt.std,
        "hit_rate": float(sum(1 for v in values if v > 0.0) / n),
        "t_stat": tt.t_stat,
        "p_value": tt.p_value,
        "bootstrap_ci": {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error},
        "decision_threshold": decision_threshold,
        "noise_floor": _noise_floor_95(tt.std, n),
        "limiter": limiter,
    }


def _apply_bh_to_rows(rows: list[dict[str, Any]], alpha: float = 0.05) -> None:
    indexed = [(i, float(r["p_value"])) for i, r in enumerate(rows) if r.get("p_value") is not None]
    for r in rows:
        r["q_value"] = None
        r["bh_rejected"] = None
    if not indexed:
        return
    bh = benjamini_hochberg([p for _, p in indexed], alpha=alpha)
    for pos, (row_idx, _) in enumerate(indexed):
        rows[row_idx]["q_value"] = bh.q_values[pos]
        rows[row_idx]["bh_rejected"] = bh.rejected[pos]


def _extract_context_meta(
    context_json: str | None,
) -> tuple[dict[str, Any], dict[str, Any], float | None, str]:
    c_raw, j_raw = _unpack_signal_context(context_json)
    c_dict = c_raw if isinstance(c_raw, dict) else {}
    j_dict = j_raw if isinstance(j_raw, dict) else {}
    sig_blob = dict(c_dict["signal"]) if isinstance(c_dict.get("signal"), dict) else dict(c_dict)
    meta = sig_blob.get("metadata") if isinstance(sig_blob.get("metadata"), Mapping) else {}
    j_meta = j_dict.get("metadata") if isinstance(j_dict.get("metadata"), Mapping) else {}
    containers = (sig_blob, meta, j_dict, j_meta)
    mcap = next(
        (
            v
            for box in containers
            for k in ("pre_session_market_cap", "market_cap", "marketCap")
            if (v := _parse_pos_float(box.get(k))) is not None
        ),
        None,
    )
    sector = next(
        (
            raw.strip().lower()
            for box in containers
            if isinstance((raw := box.get("sector")), str)
            and raw.strip()
            and raw.strip().lower() != "unknown"
        ),
        "unknown",
    )
    return sig_blob, j_dict, mcap, sector


def _load_readonly_corpus(
    db_paths: Sequence[str | Path],
    hist_mcap: Mapping[tuple[str, str], float],
    external_prices: Mapping[str, Mapping[str, float]] | None,
) -> _Corpus:
    db_meta: list[dict[str, Any]] = []
    signals_by_id: dict[str, _SignalEvent] = {}
    dup_signals = 0
    closes: dict[str, dict[str, float]] = defaultdict(dict)
    opens: dict[str, dict[str, float]] = defaultdict(dict)
    mark_adj: dict[str, dict[str, int]] = defaultdict(dict)
    seen_actions: dict[str, tuple[str, str, str | None, str | None, int]] = {}
    verified_splits: dict[tuple[str, str], float] = {}
    blocked_splits: set[tuple[str, str]] = set()
    regimes: dict[str, dict[str, Any]] = {}
    committee_records: list[_CommitteeRecord] = []
    ticker_ctx_meta: dict[tuple[str, str], tuple[str, str]] = {}

    for raw_path in db_paths:
        path = Path(raw_path)
        with GenerationDB.open_readonly(path) as db:
            schema_ver = db.schema_version()
            with db.connect(readonly=True) as conn:
                sig_rows = conn.execute(
                    """SELECT s.signal_id, s.event_key, s.strategy, s.ticker, s.direction,
                              s.reference_session, c.payload_json AS context_json
                       FROM signals s
                       LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                       ORDER BY s.reference_session, s.signal_id"""
                ).fetchall()
                mark_rows = conn.execute(
                    "SELECT ticker, session, open, close, adjusted FROM marks ORDER BY ticker, session"
                ).fetchall()
                split_rows = conn.execute(
                    """SELECT action_id, ticker, session, ratio, cash_per_share, verified
                       FROM corporate_actions WHERE action_type = 'split'
                       ORDER BY ticker, session, action_id"""
                ).fetchall()
                bench_rows = conn.execute(
                    """SELECT symbol, session, close FROM benchmark_observations
                       WHERE valid = 1 ORDER BY symbol, session"""
                ).fetchall()
                regime_rows = conn.execute(
                    "SELECT session, payload_json FROM regime_snapshots ORDER BY session"
                ).fetchall()
                comm_rows = conn.execute(
                    """SELECT cohort_id, session, payload_json, payload_sha256
                       FROM committee_decisions ORDER BY session, cohort_id"""
                ).fetchall()

        db_meta.append(
            {
                "path": str(path),
                "schema_version": schema_ver,
                "signals": len(sig_rows),
                "marks": len(mark_rows),
                "benchmark_observations": len(bench_rows),
                "committee_decisions": len(comm_rows),
            }
        )

        for r in mark_rows:
            tkr, sess = str(r["ticker"]).strip().upper(), str(r["session"]).strip()
            c_val = _parse_pos_float(r["close"])
            if tkr and sess and c_val is not None:
                closes[tkr][sess] = c_val
                mark_adj[tkr][sess] = int(r["adjusted"])
            o_val = _parse_pos_float(r["open"])
            if tkr and sess and o_val is not None:
                opens[tkr][sess] = o_val

        for r in split_rows:
            aid = str(r["action_id"])
            tkr, sess = str(r["ticker"]).strip().upper(), str(r["session"]).strip()
            sig_tup = (tkr, sess, r["ratio"], r["cash_per_share"], int(r["verified"]))
            if aid in seen_actions:
                if seen_actions[aid] != sig_tup:
                    blocked_splits.add((tkr, sess))
                continue
            seen_actions[aid] = sig_tup
            ratio = _parse_pos_float(r["ratio"])
            if int(r["verified"]) != 1 or ratio is None or r["cash_per_share"] is not None:
                blocked_splits.add((tkr, sess))
            else:
                verified_splits[(tkr, sess)] = verified_splits.get((tkr, sess), 1.0) * ratio

        for r in bench_rows:
            sym, sess, c_val = str(r["symbol"]).strip().upper(), str(r["session"]).strip(), _parse_pos_float(r["close"])
            if sym and sess and c_val is not None and sess not in closes[sym]:
                closes[sym][sess] = c_val
                mark_adj[sym][sess] = 1

        for r in regime_rows:
            sess = str(r["session"]).strip()
            if sess and r["payload_json"]:
                parsed = json.loads(r["payload_json"])
                if isinstance(parsed, dict):
                    regimes[sess] = parsed

        for r in sig_rows:
            sig_id = str(r["signal_id"])
            if sig_id in signals_by_id:
                dup_signals += 1
                continue
            sig_blob, j_blob, ctx_mcap, sector = _extract_context_meta(r["context_json"])
            tkr, sess = str(r["ticker"]).strip().upper(), str(r["reference_session"]).strip()
            direction = str(r["direction"]).strip().lower()
            meta = dict(sig_blob["metadata"]) if isinstance(sig_blob.get("metadata"), Mapping) else {}
            raw_dir = str(meta.get("raw_direction") or direction).strip().lower()
            if raw_dir not in {"long", "short"}:
                raw_dir = direction

            if ctx_mcap is not None:
                mcap, mcap_src = ctx_mcap, "signal_context"
            elif (tkr, sess) in hist_mcap:
                mcap, mcap_src = hist_mcap[(tkr, sess)], "historical_mapping"
            else:
                mcap, mcap_src = None, "missing"
            cap_tier = classify_cap_tier(mcap)
            ticker_ctx_meta[(tkr, sess)] = (cap_tier, sector)

            score_val = _parse_finite_float(sig_blob.get("score"))
            if score_val is None:
                score_val = _parse_finite_float(j_blob.get("score"))
            score = 0.0 if score_val is None else score_val
            raw_score_val = _parse_finite_float(sig_blob.get("raw_signal_score"))
            raw_score = score if raw_score_val is None else raw_score_val
            conf_val = _parse_finite_float(sig_blob.get("confidence"))
            confidence = score if conf_val is None else conf_val
            llm_conv = _parse_finite_float(sig_blob.get("llm_conviction"))
            if llm_conv is None and isinstance(meta.get("llm_analysis"), Mapping):
                la = meta["llm_analysis"]
                raw_lc = la.get("conviction") if la.get("conviction") is not None else la.get("score")
                llm_conv = _parse_finite_float(raw_lc)

            signals_by_id[sig_id] = _SignalEvent(
                signal_id=sig_id,
                session=sess,
                strategy=str(r["strategy"]).strip(),
                ticker=tkr,
                direction=direction,
                raw_direction=raw_dir,
                event_key=str(r["event_key"] or ""),
                score=score,
                raw_signal_score=raw_score,
                confidence=confidence,
                llm_conviction=llm_conv,
                journal_only=bool(sig_blob.get("journal_only", False)),
                sector=sector,
                market_cap=mcap,
                market_cap_source=mcap_src,
                cap_tier=cap_tier,
                strategy_tags=tuple(str(t) for t in sig_blob.get("strategy_tags", ()) if isinstance(t, str) and t),
                risk_tags=tuple(str(t) for t in sig_blob.get("risk_tags", ()) if isinstance(t, str) and t),
                metadata=meta,
            )

        for r in comm_rows:
            pj, sha = str(r["payload_json"]), str(r["payload_sha256"] or "")
            if sha and hashlib.sha256(pj.encode("utf-8")).hexdigest() != sha:
                raise ValueError(f"committee_decisions digest mismatch in {path} for {r['cohort_id']}/{r['session']}")
            payload = json.loads(pj)
            if not isinstance(payload, dict):
                continue
            status = payload.get("status") if isinstance(payload.get("status"), dict) else {}
            recs_raw = payload.get("recommendations")
            recs = tuple(x for x in recs_raw if isinstance(x, dict)) if isinstance(recs_raw, list) else ()
            sel_raw = status.get("selected_signal_ids")
            sel_ids = frozenset(str(x) for x in sel_raw) if isinstance(sel_raw, list) else frozenset()
            cid = str(r["cohort_id"])
            m = _COHORT_RE.fullmatch(cid)
            committee_records.append(
                _CommitteeRecord(
                    cohort_id=cid,
                    horizon=m.group(1) if m else "unknown",
                    size_profile=m.group(2) if m else "unknown",
                    session=str(r["session"]).strip(),
                    recommendations=recs,
                    selected_signal_ids=sel_ids,
                )
            )

    if external_prices:
        for rt, series in external_prices.items():
            tkr = str(rt).strip().upper()
            for rs, rp in series.items():
                sess, px = _normalize_date_str(rs), _parse_pos_float(rp)
                if tkr and px is not None and sess not in closes[tkr]:
                    closes[tkr][sess] = px
                    mark_adj[tkr][sess] = 1

    unadj_count = sum(1 for sm in mark_adj.values() for flag in sm.values() if flag == 0)
    return _Corpus(
        db_meta=db_meta,
        signals=sorted(signals_by_id.values(), key=lambda e: (e.session, e.signal_id)),
        duplicate_signal_count=dup_signals,
        closes=closes,
        opens=opens,
        mark_adjusted=mark_adj,
        unadjusted_marks_count=unadj_count,
        verified_splits=verified_splits,
        blocked_splits=blocked_splits,
        regimes=regimes,
        committee_records=committee_records,
        ticker_context_meta=ticker_ctx_meta,
    )


def _build_return_grid(corpus: _Corpus) -> _ReturnGrid:
    calendar = tuple(sorted({s for series in corpus.closes.values() for s in series}))
    sess_idx = {s: i for i, s in enumerate(calendar)}
    returns: dict[str, dict[str, float]] = {}
    blocked_steps: set[tuple[str, str]] = set()
    applied = 0
    skipped = 0

    for tkr, series in corpus.closes.items():
        adj_map = corpus.mark_adjusted.get(tkr, {})
        tkr_ret: dict[str, float] = {}
        ordered = sorted(series.keys())
        for prev_s, cur_s in zip(ordered, ordered[1:]):
            if sess_idx[cur_s] != sess_idx[prev_s] + 1:
                continue
            prev_adj, cur_adj = adj_map.get(prev_s, 1), adj_map.get(cur_s, 1)
            if prev_adj != cur_adj:
                blocked_steps.add((tkr, cur_s))
                skipped += 1
                continue
            ratio = 1.0
            if cur_adj == 0:
                if (tkr, cur_s) in corpus.blocked_splits:
                    blocked_steps.add((tkr, cur_s))
                    skipped += 1
                    continue
                if (tkr, cur_s) in corpus.verified_splits:
                    ratio = corpus.verified_splits[(tkr, cur_s)]
                    applied += 1
            ret = (series[cur_s] * ratio - series[prev_s]) / series[prev_s]
            if math.isfinite(ret):
                tkr_ret[cur_s] = ret
        if tkr_ret:
            returns[tkr] = tkr_ret

    return _ReturnGrid(calendar, sess_idx, returns, blocked_steps, applied, skipped)


def _compute_car_for_model(
    *,
    ticker: str,
    t0: int,
    horizon: int,
    est_window: int,
    est_gap: int,
    min_est_obs: int,
    grid: _ReturnGrid,
    factor_getter: Callable[[str], list[float] | None],
    excess_getter: Callable[[str], float | None] | None = None,
    model_cache: dict[tuple[Any, ...], OlsFactorModel | str],
    cache_key: tuple[Any, ...],
) -> tuple[float | None, str]:
    """Compute unsigned causal CAR over ``[t0 + 1, t0 + horizon]`` from ``[t0 - est_window, t0 - est_gap]``."""
    tkr_ret = grid.returns.get(ticker)
    if not tkr_ret:
        return None, "missing_ticker_returns"
    est_start, est_end = t0 - est_window, t0 - est_gap
    if est_start < 0 or est_end < est_start:
        return None, "insufficient_estimation_obs"
    if t0 + horizon >= len(grid.calendar):
        return None, "insufficient_event_obs"

    cached = model_cache.get(cache_key)
    if isinstance(cached, str):
        return None, cached
    if cached is None:
        y_est: list[float] = []
        x_est: list[list[float]] = []
        saw_split_block = False
        for i in range(est_start, est_end + 1):
            sess = grid.calendar[i]
            if (ticker, sess) in grid.split_blocked_steps:
                saw_split_block = True
                continue
            r_i, f_vec = tkr_ret.get(sess), factor_getter(sess)
            rf = 0.0 if excess_getter is None else excess_getter(sess)
            if r_i is None or f_vec is None or rf is None:
                continue
            y_est.append(r_i - rf)
            x_est.append(f_vec)
        if len(y_est) < min_est_obs:
            reason = "unadjusted_split" if saw_split_block else "insufficient_estimation_obs"
            model_cache[cache_key] = reason
            return None, reason
        try:
            model = fit_ols_factor_model(y_est, x_est)
        except ValueError:
            model_cache[cache_key] = "rank_deficient"
            return None, "rank_deficient"
        model_cache[cache_key] = model
    else:
        model = cached

    y_evt: list[float] = []
    x_evt: list[list[float]] = []
    for i in range(t0 + 1, t0 + horizon + 1):
        sess = grid.calendar[i]
        if (ticker, sess) in grid.split_blocked_steps:
            return None, "unadjusted_split"
        r_i, f_vec = tkr_ret.get(sess), factor_getter(sess)
        rf = 0.0 if excess_getter is None else excess_getter(sess)
        if r_i is None or f_vec is None or rf is None:
            return None, "insufficient_event_obs"
        y_evt.append(r_i - rf)
        x_evt.append(f_vec)

    return sum_car(compute_abnormal_returns(y_evt, x_evt, model)), "ok"


def _eval_car_model(
    signals: Sequence[_SignalEvent],
    *,
    horizon: int,
    est_window: int,
    est_gap: int,
    min_est_obs: int,
    grid: _ReturnGrid,
    resolve_spec: Callable[
        [_SignalEvent, int],
        tuple[Callable[[str], list[float] | None], Callable[[str], float | None] | None, tuple[Any, ...]] | str,
    ],
    model_cache: dict[tuple[Any, ...], OlsFactorModel | str],
    threshold: float,
    seed: int,
    n_resamples: int,
    empty_limiter: str = "no_evaluated_events",
    record_into: dict[str, float] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    vals: list[float] = []
    skips: dict[str, int] = defaultdict(int)
    for sig in signals:
        t0 = grid.sess_idx.get(sig.session)
        if t0 is None:
            skips["missing_session"] += 1
            continue
        spec = resolve_spec(sig, t0)
        if isinstance(spec, str):
            skips[spec] += 1
            continue
        factor_getter, excess_getter, cache_key = spec
        raw_car, reason = _compute_car_for_model(
            ticker=sig.ticker,
            t0=t0,
            horizon=horizon,
            est_window=est_window,
            est_gap=est_gap,
            min_est_obs=min_est_obs,
            grid=grid,
            factor_getter=factor_getter,
            excess_getter=excess_getter,
            model_cache=model_cache,
            cache_key=cache_key,
        )
        if raw_car is None:
            skips[reason] += 1
            continue
        signed = raw_car if sig.direction == "long" else -raw_car
        vals.append(signed)
        if record_into is not None:
            record_into[sig.signal_id] = signed
    row = _summarize_values(
        vals, decision_threshold=threshold, seed=seed, n_resamples=n_resamples, empty_limiter=empty_limiter
    )
    if extra:
        row.update(extra)
    row["skipped"] = dict(sorted(skips.items()))
    return row


def _car_section(
    signals: Sequence[_SignalEvent],
    *,
    horizons: tuple[int, ...],
    est_window: int,
    est_gap: int,
    min_est_obs: int,
    null_draws: int,
    seed: int,
    mkt_sym: str,
    sector_etf: Mapping[str, str],
    ff_table: Mapping[str, Mapping[str, float]] | None,
    ff_cols: tuple[str, ...],
    grid: _ReturnGrid,
    threshold: float,
) -> tuple[dict[str, Any], dict[int, dict[str, float]], dict[tuple[Any, ...], OlsFactorModel | str], list[dict[str, Any]]]:
    mkt_ret = grid.returns.get(mkt_sym, {})
    mkt_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}
    sec_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}
    ff_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}
    market_signed: dict[int, dict[str, float]] = {h: {} for h in horizons}
    models: dict[str, dict[str, Any]] = {"market": {}, "sector_etf": {}, "fama_french": {}}
    bh_rows: list[dict[str, Any]] = []

    def _mkt_getter(s: str) -> list[float] | None:
        v = mkt_ret.get(s)
        return None if v is None else [v]

    def _ff_getter(s: str) -> list[float] | None:
        row = ff_table.get(s) if ff_table is not None else None
        return None if row is None else [row[c] for c in ff_cols]

    def _rf_getter(s: str) -> float | None:
        row = ff_table.get(s) if ff_table is not None else None
        return None if row is None else row.get("rf", 0.0)

    def _sec_spec(sig: _SignalEvent, t0: int) -> Any:
        etf = sector_etf.get(sig.sector)
        if not etf or etf == mkt_sym or etf not in grid.returns:
            return "missing_sector_etf"
        er = grid.returns[etf]
        return (lambda s, _er=er: None if (s not in mkt_ret or s not in _er) else [mkt_ret[s], _er[s]]), None, ("sec", sig.ticker, etf, t0)

    for h in horizons:
        hk = str(h)
        m_row = (
            _unavailable_summary(
                decision_threshold=threshold,
                limiter=f"missing_market_symbol_{mkt_sym}",
                skipped={"missing_market_symbol": len(signals)},
            )
            if not mkt_ret
            else _eval_car_model(
                signals, horizon=h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs,
                grid=grid, resolve_spec=lambda sig, t0: (_mkt_getter, None, ("mkt", sig.ticker, t0)),
                model_cache=mkt_cache, threshold=threshold, seed=seed + h, n_resamples=null_draws,
                record_into=market_signed[h],
            )
        )
        s_row = (
            _unavailable_summary(
                decision_threshold=threshold,
                limiter="sector_etf_map_not_provided" if not sector_etf else f"missing_market_symbol_{mkt_sym}",
                skipped={},
            )
            if (not sector_etf or not mkt_ret)
            else _eval_car_model(
                signals, horizon=h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs,
                grid=grid, resolve_spec=_sec_spec, model_cache=sec_cache, threshold=threshold,
                seed=seed + 100 + h, n_resamples=null_draws, empty_limiter="sector_etf_history_unavailable",
            )
        )
        f_row = (
            _unavailable_summary(
                decision_threshold=threshold,
                limiter="daily_ff_factors_not_provided",
                factor_set=None,
                skipped={},
            )
            if ff_table is None
            else _eval_car_model(
                signals, horizon=h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs,
                grid=grid, resolve_spec=lambda sig, t0: (_ff_getter, _rf_getter, ("ff", sig.ticker, t0)),
                model_cache=ff_cache, threshold=threshold, seed=seed + 200 + h, n_resamples=null_draws,
                empty_limiter="insufficient_daily_ff_overlap",
                extra={"factor_set": "ff5" if len(ff_cols) == 5 else "ff3"},
            )
        )
        models["market"][hk], models["sector_etf"][hk], models["fama_french"][hk] = m_row, s_row, f_row
        bh_rows.extend((m_row, s_row, f_row))

    _apply_bh_to_rows(bh_rows)
    p_h = horizons[0]
    p_car = models["market"][str(p_h)]
    section = {
        "status": p_car["status"],
        "n": p_car["n"],
        "spread": p_car["spread"],
        "decision_threshold": threshold,
        "noise_floor": p_car["noise_floor"],
        "limiter": p_car["limiter"],
        "primary_horizon": p_h,
        "estimation_window": [-est_window, -est_gap],
        "event_entry": "T+1",
        "market_symbol": mkt_sym,
        "models": models,
    }
    return section, market_signed, mkt_cache, bh_rows


def _matched_null_section(
    signals: Sequence[_SignalEvent],
    *,
    horizons: tuple[int, ...],
    market_signed: Mapping[int, Mapping[str, float]],
    est_window: int,
    est_gap: int,
    min_est_obs: int,
    null_draws: int,
    seed: int,
    mkt_sym: str,
    grid: _ReturnGrid,
    mkt_cache: dict[tuple[Any, ...], OlsFactorModel | str],
    corpus: _Corpus,
    hist_mcap: Mapping[tuple[str, str], float],
    threshold: float,
) -> dict[str, Any]:
    mkt_ret = grid.returns.get(mkt_sym, {})
    peer_tickers = sorted(t for t in grid.returns if t != mkt_sym)
    sig_sessions = sorted({s.session for s in signals if s.session in grid.sess_idx})
    mkt_getter = lambda s: None if s not in mkt_ret else [mkt_ret[s]]
    by_h: dict[str, Any] = {}

    for h in horizons:
        evt_rows = [
            {
                "session": s.session, "cap_tier": s.cap_tier, "sector": s.sector,
                "direction": s.direction, "ticker": s.ticker, "value": market_signed[h][s.signal_id],
            }
            for s in signals
            if s.signal_id in market_signed[h]
        ]
        peer_rows: list[dict[str, Any]] = []
        if evt_rows and mkt_ret:
            dirs_by_sess: dict[str, set[str]] = defaultdict(set)
            for e in evt_rows:
                dirs_by_sess[e["session"]].add(e["direction"])
            for sess in sig_sessions:
                dirs = dirs_by_sess.get(sess)
                if not dirs:
                    continue
                t0 = grid.sess_idx[sess]
                for tkr in peer_tickers:
                    raw_car, _ = _compute_car_for_model(
                        ticker=tkr, t0=t0, horizon=h, est_window=est_window, est_gap=est_gap,
                        min_est_obs=min_est_obs, grid=grid, factor_getter=mkt_getter,
                        model_cache=mkt_cache, cache_key=("mkt", tkr, t0),
                    )
                    if raw_car is None:
                        continue
                    if (tkr, sess) in corpus.ticker_context_meta:
                        p_cap, p_sec = corpus.ticker_context_meta[(tkr, sess)]
                    elif (tkr, sess) in hist_mcap:
                        p_cap, p_sec = classify_cap_tier(hist_mcap[(tkr, sess)]), "unknown"
                    else:
                        p_cap, p_sec = "etf_or_unknown", "unknown"
                    for d in sorted(dirs):
                        peer_rows.append(
                            {
                                "session": sess, "cap_tier": p_cap, "sector": p_sec,
                                "direction": d, "ticker": tkr, "value": raw_car if d == "long" else -raw_car,
                            }
                        )
        res = matched_random_null(evt_rows, peer_rows, n_draws=null_draws, seed=seed + 300 + h)
        entry = res.to_dict()
        entry.update(
            n=res.n_events_matched,
            decision_threshold=threshold,
            noise_floor=float(1.96 * res.null_std) if res.null_std is not None else None,
        )
        by_h[str(h)] = entry

    p_h = horizons[0]
    p_null = by_h[str(p_h)]
    return {
        "status": p_null["status"],
        "n": p_null["n"],
        "spread": p_null["spread"],
        "decision_threshold": threshold,
        "noise_floor": p_null["noise_floor"],
        "limiter": p_null["limiter"],
        "primary_horizon": p_h,
        "by_horizon": by_h,
    }


def _track1_section(
    signals: Sequence[_SignalEvent],
    *,
    horizons: tuple[int, ...],
    market_signed: Mapping[int, Mapping[str, float]],
    primary_car: Mapping[str, Any],
    grid: _ReturnGrid,
    null_draws: int,
    seed: int,
    threshold: float,
    co_threshold: float,
) -> dict[str, Any]:
    td_hist: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    mcap_sources: dict[str, int] = defaultdict(int)
    for s in signals:
        mcap_sources[s.market_cap_source] += 1
        if (t0 := grid.sess_idx.get(s.session)) is not None:
            td_hist[(s.ticker, s.direction)].append((t0, s.strategy))

    strategies = sorted({s.strategy for s in signals})
    by_feeder: dict[str, dict[str, Any]] = {}
    co_occ: dict[str, dict[str, Any]] = {}
    by_tier: dict[str, dict[str, Any]] = {}

    for h in horizons:
        hk, h_cars = str(h), market_signed[h]

        f_map: dict[str, Any] = {}
        for st in strategies:
            st_sigs = [s for s in signals if s.strategy == st]
            row = _summarize_values(
                [h_cars[s.signal_id] for s in st_sigs if s.signal_id in h_cars],
                decision_threshold=threshold, seed=seed + 400 + h, n_resamples=null_draws,
            )
            row["n_signals"] = len(st_sigs)
            f_map[st] = row
        _apply_bh_to_rows(list(f_map.values()))
        by_feeder[hk] = f_map

        unit_car: dict[tuple[str, str, str], float] = {}
        unit_same: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for s in signals:
            key = (s.session, s.ticker, s.direction)
            unit_same[key].add(s.strategy)
            if s.signal_id in h_cars and key not in unit_car:
                unit_car[key] = h_cars[s.signal_id]

        co_h: dict[str, Any] = {}
        for k_val in (0, 5):
            single, multi = [], []
            for key, c_val in sorted(unit_car.items()):
                sess, tkr, d = key
                if k_val == 0:
                    feeders = unit_same[key]
                else:
                    t0 = grid.sess_idx[sess]
                    feeders = {st for tp, st in td_hist[(tkr, d)] if t0 - k_val <= tp <= t0}
                (multi if len(feeders) >= 2 else single).append(c_val)
            spread, t_stat, p_val = _welch_ttest(multi, single)
            s_stats, m_stats = _group_stats(single), _group_stats(multi)
            se_diff = (
                math.sqrt((m_stats["std"] ** 2) / len(multi) + (s_stats["std"] ** 2) / len(single))
                if (m_stats["std"] is not None and s_stats["std"] is not None)
                else None
            )
            ok = len(multi) >= 2 and len(single) >= 2 and t_stat is not None
            co_h[f"k{k_val}"] = {
                "status": "ok" if ok else "insufficient_data",
                "window": "same_session" if k_val == 0 else f"trailing_[t-{k_val},t]",
                "n": len(single) + len(multi),
                "single_feeder": s_stats,
                "multi_feeder": m_stats,
                "spread": spread,
                "t_stat": t_stat,
                "p_value": p_val,
                "decision_threshold": co_threshold,
                "noise_floor": float(1.96 * se_diff) if se_diff is not None and math.isfinite(se_diff) else None,
                "limiter": "none" if ok else f"single_n={len(single)},multi_n={len(multi)}",
            }
        co_occ[hk] = co_h

        t_map: dict[str, Any] = {}
        for tier in CAP_TIERS:
            t_sigs = [s for s in signals if s.cap_tier == tier]
            row = _summarize_values(
                [h_cars[s.signal_id] for s in t_sigs if s.signal_id in h_cars],
                decision_threshold=threshold, seed=seed + 500 + h, n_resamples=null_draws,
                empty_limiter=f"no_evaluated_events_in_{tier}",
            )
            row["n_signals"] = len(t_sigs)
            t_map[tier] = row
        _apply_bh_to_rows(list(t_map.values()))
        by_tier[hk] = t_map

    p_h = horizons[0]
    p_co = co_occ[str(p_h)]["k0"]
    return {
        "status": "ok" if primary_car["n"] >= 2 else primary_car["status"],
        "n": primary_car["n"],
        "spread": p_co["spread"],
        "decision_threshold": threshold,
        "noise_floor": p_co["noise_floor"],
        "limiter": p_co["limiter"] if primary_car["n"] >= 2 else primary_car["limiter"],
        "primary_horizon": p_h,
        "by_feeder": by_feeder,
        "co_occurrence": co_occ,
        "by_cap_tier": by_tier,
        "market_cap_coverage": {
            "known_count": sum(1 for s in signals if s.market_cap is not None),
            "unknown_count": sum(1 for s in signals if s.market_cap is None),
            "source_breakdown": dict(sorted(mcap_sources.items())),
        },
    }


def _signal_is_selected(sig: _SignalEvent, rec: _CommitteeRecord) -> bool:
    if sig.signal_id in rec.selected_signal_ids:
        return True
    return any(
        str(item.get("ticker", "")).strip().upper() == sig.ticker
        and str(item.get("direction", "")).strip().lower() == sig.direction
        and (not item.get("contributing_strategies") or sig.strategy in item["contributing_strategies"])
        for item in rec.recommendations
    )


def _pm_spread_section(
    signals_by_session: Mapping[str, list[_SignalEvent]],
    committee_records: Sequence[_CommitteeRecord],
    *,
    horizons: tuple[int, ...],
    market_signed: Mapping[int, Mapping[str, float]],
    null_draws: int,
    seed: int,
    threshold: float,
) -> dict[str, Any]:
    dec_by_sess: dict[str, list[_CommitteeRecord]] = defaultdict(list)
    for rec in committee_records:
        dec_by_sess[rec.session].append(rec)

    by_h: dict[str, Any] = {}
    for h in horizons:
        if not committee_records:
            by_h[str(h)] = {
                "status": "unavailable", "n": 0, "n_paired_sessions": 0, "spread": None,
                "paired_spread": None, "unpaired_spread": None,
                "selected": _group_stats(()), "rejected": _group_stats(()),
                "t_stat": None, "p_value": None, "unpaired_t_stat": None, "unpaired_p_value": None,
                "bootstrap_ci": None, "decision_threshold": threshold, "noise_floor": None,
                "limiter": "no_committee_decisions_recorded",
            }
            continue
        h_cars = market_signed[h]
        sel_all: list[float] = []
        rej_all: list[float] = []
        paired_diffs: list[float] = []
        for sess in sorted(dec_by_sess):
            s_sel, s_rej = [], []
            for sig in signals_by_session.get(sess, ()):
                if (cv := h_cars.get(sig.signal_id)) is None:
                    continue
                if any(_signal_is_selected(sig, rec) for rec in dec_by_sess[sess]):
                    s_sel.append(cv)
                    sel_all.append(cv)
                else:
                    s_rej.append(cv)
                    rej_all.append(cv)
            if s_sel and s_rej:
                paired_diffs.append(float(np.mean(s_sel) - np.mean(s_rej)))

        u_spread, u_t, u_p = _welch_ttest(sel_all, rej_all)
        p_tt = ttest_1samp(paired_diffs, 0.0)
        p_ci = bootstrap_ci(paired_diffs, n_resamples=null_draws, seed=seed + 600 + h) if paired_diffs else None
        if p_tt.n >= 2 and p_tt.t_stat is not None:
            st, lim = "ok", "none"
        elif p_tt.n == 1:
            st, lim = "insufficient_data", "only_1_paired_session"
        elif sel_all or rej_all:
            st, lim = "insufficient_data", "no_same_session_selected_and_rejected_pairs"
        else:
            st, lim = "insufficient_data", "no_evaluated_committee_signals"
        by_h[str(h)] = {
            "status": st,
            "n": p_tt.n,
            "n_paired_sessions": len(paired_diffs),
            "spread": p_tt.mean,
            "paired_spread": p_tt.mean,
            "unpaired_spread": u_spread,
            "selected": _group_stats(sel_all),
            "rejected": _group_stats(rej_all),
            "t_stat": p_tt.t_stat,
            "p_value": p_tt.p_value,
            "unpaired_t_stat": u_t,
            "unpaired_p_value": u_p,
            "bootstrap_ci": {"lower": p_ci.lower, "upper": p_ci.upper, "std_error": p_ci.std_error} if p_ci else None,
            "decision_threshold": threshold,
            "noise_floor": _noise_floor_95(p_tt.std, p_tt.n),
            "limiter": lim,
        }

    p_h = horizons[0]
    p_pm = by_h[str(p_h)]
    return {
        "status": p_pm["status"],
        "n": p_pm["n"],
        "spread": p_pm["spread"],
        "decision_threshold": threshold,
        "noise_floor": p_pm["noise_floor"],
        "limiter": p_pm["limiter"],
        "primary_horizon": p_h,
        "by_horizon": by_h,
    }


def _rule_replay_section(
    signals_by_session: Mapping[str, list[_SignalEvent]],
    committee_records: Sequence[_CommitteeRecord],
    regimes: Mapping[str, dict[str, Any]],
    h0_cars: Mapping[str, float],
    threshold: float,
) -> tuple[dict[str, Any], dict[str, list[TradeRecommendation]]]:
    rule_committee = PortfolioCommittee(None, enabled=False)
    replayed: dict[str, list[TradeRecommendation]] = {}
    for sess in sorted(signals_by_session):
        inputs = [
            {
                "ticker": s.ticker, "strategy": s.strategy, "direction": s.raw_direction,
                "score": s.raw_signal_score, "raw_signal_score": s.raw_signal_score,
                "confidence": s.confidence, "llm_conviction": None,
                "event_key": s.event_key or f"{sess}:{s.ticker}:{s.raw_direction}",
                "strategy_tags": s.strategy_tags or (s.strategy,), "risk_tags": s.risk_tags,
                "journal_only": False,
                "metadata": {k: v for k, v in s.metadata.items() if k != "llm_analysis"},
            }
            for s in signals_by_session[sess]
        ]
        replayed[sess] = rule_committee.synthesize_horizon("3m", inputs, regime=regimes.get(sess, {}))

    recorded_by_scope: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for rec in committee_records:
        scope = (rec.session, rec.horizon)
        recorded_by_scope.setdefault(scope, set())
        for item in rec.recommendations:
            tkr, d = str(item.get("ticker", "")).strip().upper(), str(item.get("direction", "")).strip().lower()
            if tkr and d in {"long", "short"}:
                recorded_by_scope[scope].add((tkr, d))

    if not recorded_by_scope:
        return {
            "status": "unavailable", "n": 0, "spread": None, "mean_jaccard_active": None,
            "mean_jaccard_all": None, "pooled_jaccard": None, "both_abstained_sessions": 0,
            "replayed_sessions": len(replayed),
            "replayed_total_picks": sum(len(v) for v in replayed.values()),
            "recorded_total_picks": 0, "intersection_count": 0, "union_count": 0,
            "car_diff_recorded_minus_rule": None, "decision_threshold": threshold,
            "noise_floor": None, "limiter": "no_committee_decisions_recorded",
        }, replayed

    active_j: list[float] = []
    all_j: list[float] = []
    car_diffs: list[float] = []
    both_abstained = rec_total = rep_total = inter_total = union_total = 0

    for (sess, _), rec_set in sorted(recorded_by_scope.items()):
        rule_set = {(r.ticker, r.direction) for r in replayed.get(sess, ())}
        rec_total += len(rec_set)
        rep_total += len(rule_set)
        inter, union = len(rec_set & rule_set), len(rec_set | rule_set)
        inter_total += inter
        union_total += union
        if union == 0:
            both_abstained += 1
            all_j.append(1.0)
        else:
            j = inter / float(union)
            active_j.append(j)
            all_j.append(j)
        pair_car: dict[tuple[str, str], float] = {}
        for s in signals_by_session.get(sess, ()):
            if s.signal_id in h0_cars:
                sv = h0_cars[s.signal_id]
                pair_car[(s.ticker, s.direction)] = sv
                pair_car.setdefault((s.ticker, "short" if s.direction == "long" else "long"), -sv)
        rc = [pair_car[p] for p in rec_set if p in pair_car]
        rl = [pair_car[p] for p in rule_set if p in pair_car]
        if rc and rl:
            car_diffs.append(float(np.mean(rc) - np.mean(rl)))

    j_stats = _group_stats(active_j)
    return {
        "status": "ok" if active_j else "insufficient_data",
        "n": len(active_j),
        "n_scopes_total": len(recorded_by_scope),
        "spread": j_stats["mean"],
        "mean_jaccard_active": j_stats["mean"],
        "mean_jaccard_all": float(np.mean(all_j)) if all_j else None,
        "pooled_jaccard": (inter_total / float(union_total)) if union_total > 0 else None,
        "both_abstained_sessions": both_abstained,
        "replayed_sessions": len(replayed),
        "replayed_total_picks": rep_total,
        "recorded_total_picks": rec_total,
        "intersection_count": inter_total,
        "union_count": union_total,
        "car_diff_recorded_minus_rule": ttest_1samp(car_diffs, 0.0).to_dict() if car_diffs else None,
        "decision_threshold": threshold,
        "noise_floor": _noise_floor_95(j_stats["std"], len(active_j)),
        "limiter": "none" if active_j else "all_scopes_abstained",
    }, replayed


def _canonical_session_recs(
    committee_records: Sequence[_CommitteeRecord],
    rule_replay_recs: Mapping[str, list[TradeRecommendation]],
) -> tuple[dict[str, list[TradeRecommendation]], str]:
    size_rank = {"100k": 4, "50k": 3, "10k": 2, "5k": 1}
    by_sess: dict[str, list[_CommitteeRecord]] = defaultdict(list)
    for rec in committee_records:
        if rec.recommendations:
            by_sess[rec.session].append(rec)
    if by_sess:
        out: dict[str, list[TradeRecommendation]] = {}
        for sess in sorted(by_sess):
            best = max(
                by_sess[sess],
                key=lambda r: (size_rank.get(r.size_profile, 0), len(r.recommendations), r.cohort_id),
            )
            parsed: list[TradeRecommendation] = []
            for item in best.recommendations:
                tkr, d = str(item.get("ticker", "")).strip().upper(), str(item.get("direction", "")).strip().lower()
                if not tkr or d not in {"long", "short"}:
                    continue
                conf_val = _parse_finite_float(item.get("confidence"))
                conf = 0.5 if conf_val is None else conf_val
                contribs = [str(c) for c in (item.get("contributing_strategies") or ())]
                parsed.append(
                    TradeRecommendation(
                        ticker=tkr, direction=d, position_size_pct=0.0,
                        confidence=max(0.0, min(1.0, conf)),
                        rationale=str(item.get("rationale", "")),
                        contributing_strategies=contribs,
                        event_key=str(item.get("event_key", f"{sess}:{tkr}:{d}")),
                        strategy_tags=tuple(str(t) for t in (item.get("strategy_tags") or contribs)),
                        risk_tags=tuple(str(t) for t in (item.get("risk_tags") or ())),
                        journal_only=bool(item.get("journal_only", False)),
                    )
                )
            if parsed:
                out[sess] = parsed
        if out:
            return out, "recorded_committee_decisions"
    return {s: list(rs) for s, rs in rule_replay_recs.items() if rs}, "rule_replay_fallback"


def _split_factor_between(corpus: _Corpus, ticker: str, start_idx: int, end_idx: int, calendar: tuple[str, ...]) -> float | None:
    adj = corpus.mark_adjusted.get(ticker, {})
    s_flag, e_flag = adj.get(calendar[start_idx], 1), adj.get(calendar[end_idx], 1)
    if s_flag != e_flag:
        return None
    if s_flag == 1:
        return 1.0
    factor = 1.0
    for i in range(start_idx + 1, end_idx + 1):
        sess = calendar[i]
        if (ticker, sess) in corpus.blocked_splits:
            return None
        if (ticker, sess) in corpus.verified_splits:
            factor *= corpus.verified_splits[(ticker, sess)]
    return factor


def _budget_sweep_section(
    corpus: _Corpus,
    grid: _ReturnGrid,
    replayed_recs: Mapping[str, list[TradeRecommendation]],
    *,
    primary_h: int,
    budgets: tuple[str, ...],
    slippage_bps: float,
    max_open_chase_pct: float,
    null_draws: int,
    seed: int,
    threshold: float,
) -> dict[str, Any]:
    canon_recs, source = _canonical_session_recs(corpus.committee_records, replayed_recs)
    policy = PortfolioPolicy()
    slip = slippage_bps / 10_000.0
    p_settings = {
        "version": "portfolio_policy_v2",
        "volatility_lookback_sessions": 60,
        "annualized_volatility_floor": 0.15,
        "max_open_chase_pct": max_open_chase_pct,
    }
    tier_rets: dict[str, dict[str, float]] = {b: {} for b in budgets}
    tier_reports: dict[str, Any] = {}

    for tier in budgets:
        profile = SIZE_PROFILES[tier]
        cap = float(profile.total_capital)
        p_cfg = PortfolioPolicyConfig.from_size_profile(profile, p_settings)
        sess_rets: list[float] = []
        dep_rets: list[float] = []
        utils: list[float] = []
        acc = exe = zero_sh = chase_rej = pol_rej = split_rej = open_cnt = close_cnt = 0

        for sess, recs in sorted(canon_recs.items()):
            t0 = grid.sess_idx.get(sess)
            if t0 is None or t0 + primary_h >= len(grid.calendar):
                continue
            entry_s, exit_s = grid.calendar[t0 + 1], grid.calendar[t0 + primary_h]
            vol_map: dict[str, float] = {}
            for r in recs:
                tr = grid.returns.get(r.ticker, {})
                vs = [tr[grid.calendar[i]] for i in range(max(0, t0 - 59), t0 + 1) if grid.calendar[i] in tr]
                vol = float(np.std(vs, ddof=1) * math.sqrt(252.0)) if len(vs) >= 2 else p_cfg.annualized_volatility_floor
                vol_map[r.ticker] = max(p_cfg.annualized_volatility_floor, vol) if math.isfinite(vol) else p_cfg.annualized_volatility_floor
            ctx = build_portfolio_risk_context(
                portfolio_value=cap, cash=cap, current_positions=(), pending_positions=(),
                annualized_volatility_evidence=vol_map, earnings_dates={}, short_interest={},
                borrow_available={r.ticker: True for r in recs}, margin_used=0.0, consumed_event_keys=(),
                config=p_cfg,
                sectors={r.ticker: corpus.ticker_context_meta.get((r.ticker, sess), ("etf_or_unknown", "unknown"))[1] for r in recs},
                require_borrow=False,
            )
            approved, decisions = policy.evaluate(list(recs), ctx)
            acc += len(approved)
            pol_rej += sum(1 for d in decisions if d.decision == "rejected")
            free_cash = cap * (1.0 - profile.cash_reserve_pct)
            pnl = deployed = 0.0

            for rec in approved:
                ref_c = corpus.closes.get(rec.ticker, {}).get(sess)
                e_open = corpus.opens.get(rec.ticker, {}).get(entry_s)
                entry_raw = e_open if e_open is not None else corpus.closes.get(rec.ticker, {}).get(entry_s)
                exit_raw = corpus.closes.get(rec.ticker, {}).get(exit_s)
                if entry_raw is None or exit_raw is None:
                    continue
                gap_fac = _split_factor_between(corpus, rec.ticker, t0, t0 + 1, grid.calendar) if ref_c is not None else 1.0
                hold_fac = _split_factor_between(corpus, rec.ticker, t0 + 1, t0 + primary_h, grid.calendar)
                if gap_fac is None or hold_fac is None:
                    split_rej += 1
                    continue
                if ref_c is not None and ref_c > 0.0:
                    adj_entry = entry_raw * gap_fac
                    adv_gap = (adj_entry - ref_c) / ref_c if rec.direction == "long" else (ref_c - adj_entry) / ref_c
                    if adv_gap > max_open_chase_pct + 1e-9:
                        chase_rej += 1
                        continue
                e_fill = entry_raw * (1.0 + slip if rec.direction == "long" else 1.0 - slip)
                x_fill = exit_raw * (1.0 - slip if rec.direction == "long" else 1.0 + slip) * hold_fac
                qty = int(math.floor(min(rec.position_size_pct * cap, free_cash) / e_fill)) if e_fill > 0.0 else 0
                if qty <= 0:
                    zero_sh += 1
                    continue
                notional = qty * e_fill
                if rec.direction == "long":
                    free_cash = max(0.0, free_cash - notional)
                    pnl += qty * (x_fill - e_fill)
                else:
                    free_cash = max(0.0, free_cash - notional * max(p_cfg.margin_requirement - 1.0, 0.0))
                    pnl += qty * (e_fill - x_fill)
                deployed += notional
                exe += 1
                open_cnt += int(e_open is not None)
                close_cnt += int(e_open is None)

            p_ret = pnl / cap
            tier_rets[tier][sess] = p_ret
            sess_rets.append(p_ret)
            utils.append(deployed / cap)
            if deployed > 0.0:
                dep_rets.append(pnl / deployed)

        r_stats = _group_stats(sess_rets)
        tier_reports[tier] = {
            "capital": cap, "n_sessions": r_stats["n"], "mean_return": r_stats["mean"],
            "std_return": r_stats["std"],
            "mean_deployed_return": float(np.mean(dep_rets)) if dep_rets else None,
            "mean_utilization_pct": float(np.mean(utils)) if utils else None,
            "accepted_trades": acc, "executed_trades": exe, "zero_share_truncations": zero_sh,
            "open_chase_rejections": chase_rej, "split_rejections": split_rej,
            "policy_rejections": pol_rej,
            "entry_price_basis": {"next_open": open_cnt, "next_close_fallback": close_cnt},
            "paired_diff_vs_100k": None,
        }

    ref_tier = "100k" if "100k" in tier_rets else budgets[-1]
    ref_map = tier_rets[ref_tier]
    for tier in budgets:
        if tier == ref_tier:
            tier_reports[tier]["paired_diff_vs_100k"] = {
                "n": len(ref_map), "mean": 0.0 if ref_map else None,
                "std": 0.0 if len(ref_map) >= 2 else None, "t_stat": None, "p_value": None,
            }
            continue
        diffs = [tier_rets[tier][s] - ref_map[s] for s in sorted(set(tier_rets[tier]) & set(ref_map))]
        dd = ttest_1samp(diffs, 0.0).to_dict()
        ci = bootstrap_ci(diffs, n_resamples=null_draws, seed=seed + 700) if diffs else None
        dd["bootstrap_ci"] = {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error} if ci else None
        tier_reports[tier]["paired_diff_vs_100k"] = dd

    cmp_tier = "5k" if "5k" in tier_reports else budgets[0]
    cmp_diff = tier_reports[cmp_tier]["paired_diff_vs_100k"]
    n_sw = int(cmp_diff["n"]) if cmp_diff else 0
    ok = bool(canon_recs) and n_sw > 0
    return {
        "status": "ok" if ok else "insufficient_data",
        "n": n_sw,
        "spread": cmp_diff["mean"] if cmp_diff else None,
        "decision_threshold": threshold,
        "noise_floor": _noise_floor_95(cmp_diff["std"] if cmp_diff else None, n_sw),
        "limiter": ("none" if source == "recorded_committee_decisions" else source) if ok else "no_evaluable_sessions_for_sweep",
        "horizon": primary_h,
        "reference_tier": ref_tier,
        "comparison_tier": cmp_tier,
        "recommendation_source": source,
        "slippage_bps": float(slippage_bps),
        "max_open_chase_pct": float(max_open_chase_pct),
        "tiers": tier_reports,
    }


def run_offline_audit(
    db_paths: Sequence[str | Path],
    *,
    horizons: Sequence[int] = (5, 20, 60),
    est_window: int = 60,
    est_gap: int = 5,
    min_est_obs: int = 20,
    null_draws: int = 1000,
    seed: int = 0,
    market_symbol: str = "SPY",
    sector_etf_map: Mapping[str, str] | None = None,
    daily_ff_factors: str | Path | pd.DataFrame | Mapping[str, Mapping[str, float]] | None = None,
    ff_values_in_percent: bool = False,
    historical_market_caps: Mapping[Any, Any] | None = None,
    external_prices: Mapping[str, Mapping[str, float]] | None = None,
    slippage_bps: float = 10.0,
    max_open_chase_pct: float = 0.05,
    budgets: Sequence[str] = ("5k", "10k", "50k", "100k"),
    decision_thresholds: Mapping[str, float] | None = None,
    ledger_path: str | Path | None = None,
    ledger_label: str = "offline_audit",
    git_commit: str = "unknown",
) -> dict[str, Any]:
    """Run the full read-only offline diagnostic audit across one or more SQLite DBs."""
    if not db_paths:
        raise ValueError("db_paths must contain at least one database path")
    norm_h = tuple(int(h) for h in horizons)
    if not norm_h or any(h < 1 for h in norm_h):
        raise ValueError(f"horizons must contain positive integers, got {horizons!r}")
    if est_gap < 1 or est_window <= est_gap:
        raise ValueError(f"causal estimation requires est_window > est_gap >= 1, got ({est_window}, {est_gap})")
    if min_est_obs < 3 or null_draws < 1:
        raise ValueError("min_est_obs must be >= 3 and null_draws >= 1")
    if not math.isfinite(slippage_bps) or slippage_bps < 0.0:
        raise ValueError(f"slippage_bps must be finite and >= 0, got {slippage_bps}")
    if not math.isfinite(max_open_chase_pct) or not (0.0 < max_open_chase_pct <= 0.50):
        raise ValueError(f"max_open_chase_pct must lie in (0, 0.50], got {max_open_chase_pct}")
    norm_budgets = tuple(str(b) for b in budgets)
    if bad_b := [b for b in norm_budgets if b not in SIZE_PROFILES]:
        raise ValueError(f"unknown budget profile(s): {bad_b}")

    thresholds = dict(DEFAULT_DECISION_THRESHOLDS)
    for k, v in (decision_thresholds or {}).items():
        if (num := _parse_finite_float(v)) is None:
            raise ValueError(f"non-finite decision threshold for {k!r}")
        thresholds[str(k)] = num

    mkt_sym = str(market_symbol).strip().upper()
    norm_sec_etf = {
        str(k).strip().lower(): str(v).strip().upper()
        for k, v in (sector_etf_map or {}).items()
        if str(k).strip() and str(v).strip()
    }
    ff_table, ff_cols = (
        load_daily_ff_factors(daily_ff_factors, values_in_percent=ff_values_in_percent)
        if daily_ff_factors is not None
        else (None, ())
    )
    hist_mcap = _normalize_historical_market_caps(historical_market_caps)
    corpus = _load_readonly_corpus(db_paths, hist_mcap, external_prices)
    grid = _build_return_grid(corpus)
    dir_sigs = [s for s in corpus.signals if s.direction in {"long", "short"}]
    sigs_by_sess: dict[str, list[_SignalEvent]] = defaultdict(list)
    for s in dir_sigs:
        if not s.journal_only:
            sigs_by_sess[s.session].append(s)

    p_h = norm_h[0]
    car_sec, mkt_signed, mkt_cache, bh_car_rows = _car_section(
        dir_sigs, horizons=norm_h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs,
        null_draws=null_draws, seed=seed, mkt_sym=mkt_sym, sector_etf=norm_sec_etf,
        ff_table=ff_table, ff_cols=ff_cols, grid=grid, threshold=thresholds["causal_car"],
    )
    p_car = car_sec["models"]["market"][str(p_h)]
    null_sec = _matched_null_section(
        dir_sigs, horizons=norm_h, market_signed=mkt_signed, est_window=est_window, est_gap=est_gap,
        min_est_obs=min_est_obs, null_draws=null_draws, seed=seed, mkt_sym=mkt_sym, grid=grid,
        mkt_cache=mkt_cache, corpus=corpus, hist_mcap=hist_mcap, threshold=thresholds["matched_random_null"],
    )
    track1_sec = _track1_section(
        dir_sigs, horizons=norm_h, market_signed=mkt_signed, primary_car=p_car, grid=grid,
        null_draws=null_draws, seed=seed, threshold=thresholds["track1_breakdown"],
        co_threshold=thresholds["co_occurrence"],
    )
    pm_sec = _pm_spread_section(
        sigs_by_sess, corpus.committee_records, horizons=norm_h, market_signed=mkt_signed,
        null_draws=null_draws, seed=seed, threshold=thresholds["pm_selection_spread"],
    )
    replay_sec, replayed_recs = _rule_replay_section(
        sigs_by_sess, corpus.committee_records, corpus.regimes, mkt_signed[p_h], thresholds["rule_only_replay"]
    )
    sweep_sec = _budget_sweep_section(
        corpus, grid, replayed_recs, primary_h=p_h, budgets=norm_budgets, slippage_bps=slippage_bps,
        max_open_chase_pct=max_open_chase_pct, null_draws=null_draws, seed=seed, threshold=thresholds["budget_sweep"],
    )

    cfg_payload = {
        "horizons": list(norm_h), "est_window": est_window, "est_gap": est_gap,
        "min_est_obs": min_est_obs, "null_draws": null_draws, "seed": seed,
        "market_symbol": mkt_sym, "sector_etf_map": dict(sorted(norm_sec_etf.items())),
        "has_daily_ff_factors": ff_table is not None, "ff_cols": list(ff_cols),
        "slippage_bps": float(slippage_bps), "max_open_chase_pct": float(max_open_chase_pct),
        "budgets": list(norm_budgets),
    }
    cfg_sha = hashlib.sha256(json.dumps(cfg_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ds_payload = {
        "dbs": [{k: m[k] for k in ("schema_version", "signals", "marks", "committee_decisions")} | {"name": Path(m["path"]).name} for m in corpus.db_meta],
        "signal_ids_sha256": hashlib.sha256("\n".join(s.signal_id for s in corpus.signals).encode()).hexdigest(),
    }
    ds_fp = hashlib.sha256(json.dumps(ds_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_sha256": cfg_sha,
        "dataset_fingerprint": ds_fp,
        "pre_registered_thresholds": thresholds,
        "parameters": cfg_payload,
        "databases": corpus.db_meta,
        "corpus_summary": {
            "total_unique_signals": len(corpus.signals),
            "directional_signals": len(dir_sigs),
            "duplicate_signals_deduped": corpus.duplicate_signal_count,
            "calendar_sessions": len(grid.calendar),
            "tickers_with_returns": len(grid.returns),
            "committee_decision_rows": len(corpus.committee_records),
            "unadjusted_marks_count": corpus.unadjusted_marks_count,
            "verified_splits_applied": grid.verified_splits_applied,
            "unadjusted_split_steps_skipped": grid.unadjusted_split_steps_skipped,
        },
        "sections": {
            "causal_car": car_sec,
            "matched_random_null": null_sec,
            "track1_breakdown": track1_sec,
            "pm_selection_spread": pm_sec,
            "rule_only_replay": replay_sec,
            "budget_sweep": sweep_sec,
        },
        "ledger_record": None,
    }

    if ledger_path is not None:
        pm, ps, pn = p_car["mean"], p_car["std"], int(p_car["n"])
        sr = float(pm / ps) if (pm is not None and ps is not None and ps > 0.0 and pn >= 3) else None
        recorded_at = report["generated_at"]
        rec = TrialRecord(
            trial_id="audit_" + hashlib.sha256(f"{ledger_label}:{cfg_sha}:{ds_fp}:{recorded_at}".encode()).hexdigest()[:16],
            recorded_at=recorded_at,
            experiment_kind="offline_audit",
            label=ledger_label,
            git_commit=git_commit,
            config_sha256=cfg_sha,
            dataset_fingerprint=ds_fp,
            n_obs=pn,
            primary_metric=pm,
            sharpe=sr,
            p_value=p_car["p_value"],
            hypothesis_count=max(1, sum(1 for r in bh_car_rows if r.get("p_value") is not None)),
            metadata={"primary_horizon": p_h, "horizons": list(norm_h), "db_count": len(db_paths), "null_draws": null_draws, "seed": seed},
        )
        append_trial_record(ledger_path, rec)
        report["ledger_record"] = rec.to_dict()

    return report


def _fmt(val: Any, *, pct: bool = False, digits: int = 4) -> str:
    if val is None:
        return "n/a"
    return f"{float(val) * 100:.2f}%" if pct else f"{float(val):.{digits}f}"


def format_audit_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize an offline audit report to strict JSON (``allow_nan=False``)."""
    return json.dumps(report, indent=indent, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def format_audit_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary of the offline diagnostic audit."""
    cs, secs = report["corpus_summary"], report["sections"]
    lines = [
        "# Offline Diagnostic Audit", "",
        f"- **Generated:** `{report['generated_at']}`",
        f"- **Databases:** {len(report['databases'])} | **Signals:** {cs['total_unique_signals']} ({cs['directional_signals']} directional) | **Sessions:** {cs['calendar_sessions']}",
        f"- **Config SHA-256:** `{report['config_sha256'][:12]}` | **Dataset:** `{report['dataset_fingerprint'][:12]}`",
        "", "## Section Overview", "",
        "| Section | Status | n | Spread | Threshold | Noise Floor (95%) | Limiter |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for name in ("causal_car", "matched_random_null", "track1_breakdown", "pm_selection_spread", "rule_only_replay", "budget_sweep"):
        s = secs[name]
        pct = name != "rule_only_replay"
        lines.append(
            f"| `{name}` | `{s['status']}` | {s['n']} | {_fmt(s['spread'], pct=pct)} | "
            f"{_fmt(s['decision_threshold'], pct=pct)} | {_fmt(s['noise_floor'], pct=pct)} | `{s['limiter']}` |"
        )
    lines.extend(["", "## Causal CAR by Model & Horizon", "", "| Model | Horizon | Status | n | Mean CAR | t-stat | p-value | q-value | Limiter |", "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |"])
    for m_name, by_h in secs["causal_car"]["models"].items():
        for hk, row in by_h.items():
            lines.append(
                f"| `{m_name}` | `+{hk}` | `{row['status']}` | {row['n']} | {_fmt(row['mean'], pct=True)} | "
                f"{_fmt(row['t_stat'], digits=2)} | {_fmt(row['p_value'])} | {_fmt(row.get('q_value'))} | `{row['limiter']}` |"
            )
    lines.extend(["", "## Budget Sweep", "", "| Tier | Capital | Sessions | Mean Ret | Util | Executed | Zero-Share | Chase Rej | Diff vs Ref |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for tier, row in secs["budget_sweep"]["tiers"].items():
        diff = row.get("paired_diff_vs_100k") or {}
        lines.append(
            f"| `{tier}` | ${row['capital']:,.0f} | {row['n_sessions']} | {_fmt(row['mean_return'], pct=True)} | "
            f"{_fmt(row['mean_utilization_pct'], pct=True)} | {row['executed_trades']} | "
            f"{row['zero_share_truncations']} | {row['open_chase_rejections']} | {_fmt(diff.get('mean'), pct=True)} |"
        )
    return "\n".join(lines) + "\n"


def write_audit_report(report: Mapping[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``audit_report.json`` and ``audit_report.md`` into ``out_dir``."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    return {
        "json": atomic_write_text(base / "audit_report.json", format_audit_json(report)),
        "markdown": atomic_write_text(base / "audit_report.md", format_audit_markdown(report)),
    }


__all__ = [
    "CAP_TIERS",
    "DEFAULT_DECISION_THRESHOLDS",
    "classify_cap_tier",
    "format_audit_json",
    "format_audit_markdown",
    "load_daily_ff_factors",
    "run_offline_audit",
    "write_audit_report",
]
