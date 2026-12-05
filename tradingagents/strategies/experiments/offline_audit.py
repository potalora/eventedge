"""Read-only Track 1 & full offline diagnostic audit over generation SQLite DBs.

Zero live network I/O. Delegates v2/v3 read-only DB loading, ``XNYSCalendar``
session grids, fail-closed split/dividend total returns, strict JSON/atomic
report writes, and statistical summaries to ``_common`` and ``stats``.
"""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal, DecimalException
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import secrets
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from tradingagents.strategies.config import PortfolioSizeProfile, SIZE_PROFILES
from tradingagents.strategies.execution.cost_model import PaperCostModel, quantize_cash
from tradingagents.strategies.execution.ids import sha256_canonical
from tradingagents.strategies.experiments._common import (
    AuditCorpus, CAP_TIERS, CommitteeRecord, ReturnGrid, SignalEvent,
    _parse_text_float, build_return_grid, classify_cap_tier, compute_total_return,
    compute_total_return_components, fmt_num, format_utc_iso,
    load_readonly_corpus, require_finite_float, write_report_files,
)
from tradingagents.strategies.experiments.stats import (
    OlsFactorModel, _as_int, benjamini_hochberg, bootstrap_ci, compute_abnormal_returns,
    fit_ols_factor_model, matched_random_null, student_t_critical,
    student_t_two_sided_p, sum_car, summarize_sample, ttest_1samp,
)
from tradingagents.strategies.experiments.trial_ledger import TrialRecord, append_trial_record
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee, TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy, PortfolioPolicyConfig, build_portfolio_risk_context,
)

DEFAULT_DECISION_THRESHOLDS: dict[str, float] = {
    "causal_car": 0.005, "matched_random_null": 0.005, "track1_breakdown": 0.005,
    "co_occurrence": 0.005, "pm_selection_spread": 0.0025, "rule_only_replay": 0.50, "budget_sweep": -0.0025,
}
_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_COMPACT_RE = re.compile(r"^\d{8}$")
_DATE_MONTHLY_RE = re.compile(r"^\d{6}$")
_COHORT_RE = re.compile(r"^(?:horizon_(?P<horizon>[^_]+)_size_(?P<size>[^_]+)|iso_(?P<iso_role>[a-z0-9_]+))$")
_FF_ALIASES: dict[str, str] = {
    "mkt-rf": "mkt_rf", "mkt_rf": "mkt_rf", "mktrf": "mkt_rf",
    "smb": "smb", "hml": "hml", "rmw": "rmw", "cma": "cma", "rf": "rf",
}
_FF3_COLS: tuple[str, ...] = ("mkt_rf", "smb", "hml")
_FF5_COLS: tuple[str, ...] = ("mkt_rf", "smb", "hml", "rmw", "cma")
_FF_FIRST_COL: frozenset[str] = frozenset({"", "date", "session", "yyyymmdd"})
_LLM_NON_ACTIONABLE: frozenset[str] = frozenset({"model_sample_incomplete", "required_analysis_failed"})
_ACTION_SKIP_REASONS: frozenset[str] = frozenset({"unadjusted_corporate_action", "adjusted_flag_mismatch"})
_EXCLUDED_COMMITTEE_STATUSES: frozenset[str] = frozenset({"failed", "research_hold", "degraded"})
_ISO_NON_COMPARABLE_ROLES: frozenset[str] = frozenset({"rule_baseline"})
_MAX_BORROW_RATE: float = 1e12
_SIZE_RANK: dict[str, int] = {"100k": 4, "50k": 3, "10k": 2, "5k": 1}
_TRIAL_SEQ = itertools.count(1)
_FFSource = str | Path | bytes | bytearray | pd.DataFrame | Mapping[str, Mapping[str, float]]


def _parse_cohort_id(cohort_id: str, *, fallback_horizon: str = "unknown", fallback_size: str = "unknown") -> dict[str, str]:
    """Parse matrix (``horizon_<h>_size_<s>``) and isolated (``iso_*``) cohort IDs."""
    m = _COHORT_RE.fullmatch(str(cohort_id).strip())
    if m is None:
        return {"layout": "unknown", "horizon": fallback_horizon or "unknown", "size_profile": fallback_size or "unknown", "role": "unknown"}
    if m.group("iso_role") is not None:
        return {
            "layout": "isolated", "role": m.group("iso_role"),
            "horizon": fallback_horizon if fallback_horizon not in ("", "unknown") else "3m",
            "size_profile": fallback_size if fallback_size not in ("", "unknown") else "100k",
        }
    return {"layout": "matrix", "horizon": m.group("horizon"), "size_profile": m.group("size"), "role": "matrix"}


def _is_comparable_iso_role(role: str) -> bool:
    """Return True for full-universe isolated cohorts (excludes ``rule_baseline`` and ``iso_src_*``)."""
    return role not in _ISO_NON_COMPARABLE_ROLES and not role.startswith("src_")


def _cohort_role_rank(info: Mapping[str, str]) -> int:
    """Deterministic preference rank when cohorts tie on capital tier."""
    layout, role = info.get("layout", ""), info.get("role", "")
    if layout == "matrix":
        return 5
    if layout == "isolated":
        if role == "full_ai_pm":
            return 4
        if role == "push_formula":
            return 3
        if role == "rule_baseline":
            return 2
        if role.startswith("src_"):
            return 1
    return 0


def _normalize_date_str(raw: Any) -> str:
    if isinstance(raw, datetime):
        if raw is pd.NaT or pd.isna(raw):
            raise ValueError("date value is NaT")
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if _DATE_MONTHLY_RE.fullmatch(text):
        raise ValueError(f"monthly Ken French date {text!r} rejected; daily FF3/FF5 required")
    iso = f"{text[:4]}-{text[4:6]}-{text[6:8]}" if _DATE_COMPACT_RE.fullmatch(text) else text
    if not _DATE_ISO_RE.fullmatch(iso):
        raise ValueError(f"unsupported factor date format: {text!r}")
    try:
        return date.fromisoformat(iso).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid calendar date: {text!r}") from exc


def _match_ff_header(tokens: Sequence[str]) -> list[str | None] | None:
    """Strictly match a Ken French CSV header line by trimmed CSV tokens."""
    cleaned = [t.strip() for t in tokens]
    while len(cleaned) > 1 and cleaned[-1] == "":
        cleaned.pop()
    if len(cleaned) < 4 or cleaned[0].lower() not in _FF_FIRST_COL:
        return None
    rest = cleaned[1:]
    if any(not t or any(ch.isspace() for ch in t) for t in rest):
        return None
    canon = [_FF_ALIASES.get(t.lower()) for t in rest]
    present = {c for c in canon if c is not None}
    if sum(c is not None for c in canon) != len(present):
        return None
    if {"mkt_rf", "smb", "hml", "rf"} <= present or ({"mkt_rf", "smb", "hml"} <= present and all(c is not None for c in canon)):
        return canon
    return None


def _canon_ff_pairs(pairs: Sequence[tuple[str, Any]], *, values_in_percent: bool) -> dict[str, float] | None:
    """Parse canonical FF columns; return ``None`` when any column holds a missing sentinel."""
    scale = 0.01 if values_in_percent else 1.0
    out: dict[str, float] = {}
    seen_canon: set[str] = set()
    has_sentinel = False
    for key, val in pairs:
        if (canon := _FF_ALIASES.get(str(key).strip().lower())) is None:
            continue
        if canon in seen_canon:
            raise ValueError(f"duplicate canonical FF factor column {canon!r} (from {key!r})")
        seen_canon.add(canon)
        if (num := _parse_text_float(val)) is None:
            raise ValueError(f"non-finite FF factor value for {key!r}: {val!r}")
        if (values_in_percent and abs(num) >= 99.0) or math.isclose(num, -99.99, rel_tol=0.0, abs_tol=1e-9) or math.isclose(num, -999.0, rel_tol=0.0, abs_tol=1e-9):
            has_sentinel = True
        else:
            out[canon] = num * scale
    return None if has_sentinel else out


def _load_daily_ff_factors_with_meta(
    source: _FFSource, *, values_in_percent: bool = True
) -> tuple[dict[str, dict[str, float]], tuple[str, ...], int]:
    rows_raw: list[tuple[str, dict[str, float]]] = []
    seen_dates: set[str] = set()
    sentinels = 0
    if isinstance(source, (str, Path, bytes, bytearray)):
        if isinstance(source, (bytes, bytearray)):
            raw_bytes, label = bytes(source), "<bytes>"
        else:
            path = Path(source)
            if not path.is_file():
                raise FileNotFoundError(path)
            raw_bytes, label = path.read_bytes(), str(path)
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1")
        header_cols: list[str | None] | None = None
        saw_data = False
        for line in text.splitlines():
            if not line.strip():
                if header_cols is not None and saw_data:
                    break  # Blank line ends first daily table before trailing sub-tables.
                continue
            parts = [p.strip() for p in next(csv.reader([line]))]
            if header_cols is None:
                header_cols = _match_ff_header(parts)
                continue
            raw_d = parts[0] if parts else ""
            if not raw_d or not any(rx.fullmatch(raw_d) for rx in (_DATE_ISO_RE, _DATE_COMPACT_RE, _DATE_MONTHLY_RE)):
                if saw_data:
                    break
                continue
            sess = _normalize_date_str(raw_d)
            if sess in seen_dates:
                raise ValueError(f"duplicate daily FF factor date: {sess}")
            seen_dates.add(sess)
            saw_data = True
            if len(parts) - 1 < len(header_cols):
                raise ValueError(f"daily FF factors row {sess} has fewer columns than header")
            parsed = _canon_ff_pairs([(c, v) for c, v in zip(header_cols, parts[1:]) if c is not None], values_in_percent=values_in_percent)
            sentinels += int(parsed is None)
            if parsed is not None:
                rows_raw.append((sess, parsed))
        if header_cols is None:
            raise ValueError(f"no FF3/FF5 header found in {label}")
    elif isinstance(source, (pd.DataFrame, Mapping)):
        if isinstance(source, pd.DataFrame):
            if not source.columns.is_unique:
                raise ValueError("daily_ff_factors DataFrame has duplicate column names")
            seen_df_canon: set[str] = set()
            for col in source.columns:
                if (canon := _FF_ALIASES.get(str(col).strip().lower())) is not None:
                    if canon in seen_df_canon:
                        raise ValueError(f"duplicate canonical FF factor column {canon!r} (from {col!r})")
                    seen_df_canon.add(canon)
            dcol_idxs = [
                i for i, c in enumerate(source.columns) if str(c).strip().lower() in {"date", "session", "yyyymmdd"}
            ]
            if len(dcol_idxs) > 1:
                raise ValueError("daily_ff_factors DataFrame has duplicate date columns")
            dcol_idx = dcol_idxs[0] if dcol_idxs else None
            raw_dates = source.iloc[:, dcol_idx].tolist() if dcol_idx is not None else source.index.tolist()
            raw_iter = list(zip(raw_dates, source.to_dict("records")))
        else:
            raw_iter = list(source.items())
        for raw_d, rec in raw_iter:
            if not isinstance(rec, Mapping):
                raise ValueError("daily_ff_factors mapping values must be dicts")
            sess = _normalize_date_str(raw_d)
            if sess in seen_dates:
                raise ValueError(f"duplicate daily FF factor date: {sess}")
            seen_dates.add(sess)
            parsed = _canon_ff_pairs(list(rec.items()), values_in_percent=values_in_percent)
            sentinels += int(parsed is None)
            if parsed is not None:
                rows_raw.append((sess, parsed))
    else:
        raise TypeError(f"unsupported daily_ff_factors type: {type(source).__name__}")

    if not rows_raw:
        raise ValueError("daily_ff_factors contains no valid observations")
    table: dict[str, dict[str, float]] = {}
    for sess, vals in rows_raw:
        if not all(c in vals for c in _FF3_COLS):
            raise ValueError(f"daily FF factors row {sess} missing required FF3 columns {_FF3_COLS}")
        table[sess] = vals
    if len(seen_dates) >= 2:
        ordered = sorted(date.fromisoformat(s) for s in seen_dates)
        if float(np.median([(b - a).days for a, b in zip(ordered, ordered[1:])])) > 5.0:
            raise ValueError("weekly/monthly or low-frequency factor table rejected; daily FF3/FF5 required")
    return table, (_FF5_COLS if all(all(c in v for c in _FF5_COLS) for v in table.values()) else _FF3_COLS), sentinels


def load_daily_ff_factors(source: _FFSource, *, values_in_percent: bool = True) -> tuple[dict[str, dict[str, float]], tuple[str, ...]]:
    """Load and validate pre-fetched daily FF3/FF5 factors (rejects weekly/monthly)."""
    table, cols, _ = _load_daily_ff_factors_with_meta(source, values_in_percent=values_in_percent)
    return table, cols


def _normalize_historical_market_caps(raw: Mapping[Any, Any] | None) -> dict[tuple[str, str], float]:
    """Normalize point-in-time market caps; rejects undated ``{ticker: mcap}`` maps."""
    out: dict[tuple[str, str], float] = {}
    for key, val in (raw or {}).items():
        if isinstance(key, tuple) and len(key) == 2:
            tkr, sess, mcap = str(key[0]).strip().upper(), _normalize_date_str(key[1]), _parse_text_float(val, positive=True)
            if tkr and mcap is not None:
                out[(tkr, sess)] = mcap
        elif isinstance(key, str) and isinstance(val, Mapping):
            sess = _normalize_date_str(key)
            for rt, rm in val.items():
                tkr, mcap = str(rt).strip().upper(), _parse_text_float(rm, positive=True)
                if tkr and mcap is not None:
                    out[(tkr, sess)] = mcap
        else:
            raise ValueError("historical_market_caps must be point-in-time keyed by (ticker, session) or {session: {ticker: market_cap}}; undated {ticker: market_cap} maps are forbidden")
    return out


def _group_stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "std": None}
    tt = ttest_1samp(values, popmean=0.0)
    return {"n": tt.n, "mean": tt.mean, "std": tt.std}


def _bootstrap_dict(values: Sequence[float], *, n_resamples: int, seed: int) -> dict[str, float] | None:
    if not values:
        return None
    ci = bootstrap_ci(values, n_resamples=n_resamples, seed=seed)
    return {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error}


def _noise_floor_95(std: float | None, n: int, *, df: float | None = None) -> float | None:
    eff_df = float(n - 1) if df is None else float(df)
    if std is None or n < 2 or not (math.isfinite(std) and math.isfinite(eff_df) and eff_df > 0.0):
        return None
    val = student_t_critical(0.05, eff_df) * std / math.sqrt(n)
    return float(val) if math.isfinite(val) else None


def _scaled_sample_std(arr: np.ndarray) -> float:
    if np.all(arr == arr[0]):
        return 0.0
    diff = arr - arr[0]
    peak = float(np.max(np.abs(diff)))
    if not math.isfinite(peak) or peak <= 0.0:
        return 0.0 if peak == 0.0 else float("nan")
    if peak > 1e50 or peak < 1e-50:
        return float(np.std(diff / peak, ddof=1)) * peak
    return float(np.std(diff, ddof=1))


def _welch_ttest(a: Sequence[float], b: Sequence[float]) -> tuple[float | None, float | None, float | None, float | None]:
    """Two-sample Welch t-test passing continuous ``float`` ``df`` into ``student_t_two_sided_p``."""
    if len(a) < 2 or len(b) < 2:
        sp = float(np.mean(a)) - float(np.mean(b)) if (a and b) else None
        return (sp if (sp is not None and math.isfinite(sp)) else None), None, None, None
    aa, bb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    peak = max(float(np.max(np.abs(aa))), float(np.max(np.abs(bb))))
    scale = peak if (peak > 1e50 or 0.0 < peak < 1e-50) else 1.0
    sa, sb = (aa / scale, bb / scale) if scale != 1.0 else (aa, bb)
    spread_s = float(np.mean(sa) - np.mean(sb))
    spread = spread_s * scale
    if not math.isfinite(spread):
        return None, None, None, None
    na, nb = len(sa), len(sb)
    se_a = _scaled_sample_std(sa) / math.sqrt(na)
    se_b = _scaled_sample_std(sb) / math.sqrt(nb)
    s_max = max(se_a, se_b)
    se = math.hypot(se_a, se_b)
    if not (math.isfinite(se) and se > 0.0 and math.isfinite(s_max) and s_max > 0.0):
        return spread, None, None, None
    ra = (se_a / s_max) ** 2
    rb = (se_b / s_max) ** 2
    denom = (ra * ra) / (na - 1) + (rb * rb) / (nb - 1)
    if not (math.isfinite(denom) and denom > 0.0):
        return spread, None, None, None
    rs = ra + rb
    df, t_stat = (rs * rs) / denom, spread_s / se
    if not (math.isfinite(df) and df > 0.0 and math.isfinite(t_stat)):
        return spread, None, None, None
    return spread, float(t_stat), student_t_two_sided_p(t_stat, float(df)), float(df)


def _envelope(*, status: str, n: int, spread: float | None, threshold: float, noise_floor: float | None, limiter: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "n": n, "spread": spread, "decision_threshold": threshold, "noise_floor": noise_floor, "limiter": limiter, **extra}


def _unavailable(*, threshold: float, limiter: str, status: str = "unavailable", **extra: Any) -> dict[str, Any]:
    return _envelope(
        status=status, n=0, spread=None, threshold=threshold, noise_floor=None, limiter=limiter,
        mean=None, median=None, std=None, hit_rate=None, t_stat=None, p_value=None, bootstrap_ci=None, **extra,
    )


def _summarize_values(values: Sequence[float], *, threshold: float, seed: int, n_resamples: int = 1000, empty_limiter: str = "no_evaluated_events") -> dict[str, Any]:
    if not values:
        return _unavailable(threshold=threshold, limiter=empty_limiter, status="insufficient_data")
    summary = summarize_sample(values, alpha=0.05, seed=seed, n_resamples=n_resamples)
    return {**summary, "spread": summary["mean"], "decision_threshold": threshold}


def _apply_bh(rows: list[dict[str, Any]], alpha: float = 0.05) -> None:
    indexed = [(i, float(r["p_value"])) for i, r in enumerate(rows) if r.get("p_value") is not None]
    for r in rows:
        r["q_value"] = r["bh_rejected"] = None
    if indexed:
        bh = benjamini_hochberg([p for _, p in indexed], alpha=alpha)
        for pos, (idx, _) in enumerate(indexed):
            rows[idx]["q_value"], rows[idx]["bh_rejected"] = bh.q_values[pos], bh.rejected[pos]


def _collect_window(
    ticker: str, start: int, end: int, grid: ReturnGrid, tkr_ret: Mapping[str, float],
    factor_getter: Callable[[str], list[float] | None], excess_getter: Callable[[str], float | None] | None, *, strict: bool,
) -> tuple[list[float], list[list[float]], str | None]:
    ys: list[float] = []
    xs: list[list[float]] = []
    saw_block = False
    for i in range(start, end + 1):
        sess = grid.calendar[i]
        if (ticker, sess) in grid.blocked_steps:
            if strict:
                return [], [], "unadjusted_corporate_action"
            saw_block = True
            continue
        r_i, f_vec, rf = tkr_ret.get(sess), factor_getter(sess), (0.0 if excess_getter is None else excess_getter(sess))
        if r_i is None or f_vec is None or rf is None:
            if strict:
                return [], [], "insufficient_event_obs"
            continue
        ys.append(r_i - rf)
        xs.append(f_vec)
    return ys, xs, ("unadjusted_corporate_action" if saw_block else None)


def _compute_car(
    ticker: str, t0: int, horizon: int, *, est_window: int, est_gap: int, min_est_obs: int,
    grid: ReturnGrid, factor_getter: Callable[[str], list[float] | None],
    excess_getter: Callable[[str], float | None] | None, model_cache: dict[tuple[Any, ...], OlsFactorModel | str],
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
        y_est, x_est, blk = _collect_window(ticker, est_start, est_end, grid, tkr_ret, factor_getter, excess_getter, strict=False)
        if len(y_est) < min_est_obs:
            reason = blk or "insufficient_estimation_obs"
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
    y_evt, x_evt, err = _collect_window(ticker, t0 + 1, t0 + horizon, grid, tkr_ret, factor_getter, excess_getter, strict=True)
    return (None, err) if err is not None else (sum_car(compute_abnormal_returns(y_evt, x_evt, model)), "ok")


def _car_section(
    signals: Sequence[SignalEvent], *, horizons: tuple[int, ...], est_window: int, est_gap: int,
    min_est_obs: int, null_draws: int, seed: int, mkt_sym: str, sector_etf: Mapping[str, str],
    ff_table: Mapping[str, Mapping[str, float]] | None, ff_cols: tuple[str, ...],
    ff_sentinels: int, grid: ReturnGrid, threshold: float,
) -> tuple[dict[str, Any], dict[int, dict[str, float]], Callable[[str, int, int], tuple[float | None, str]], list[dict[str, Any]]]:
    mkt_ret = grid.returns.get(mkt_sym, {})
    caches: dict[str, dict[tuple[Any, ...], OlsFactorModel | str]] = {"market": {}, "sector_etf": {}, "fama_french": {}}
    market_signed: dict[int, dict[str, float]] = {h: {} for h in horizons}
    models: dict[str, dict[str, Any]] = {"market": {}, "sector_etf": {}, "fama_french": {}}
    bh_rows: list[dict[str, Any]] = []
    mkt_get = lambda s: None if s not in mkt_ret else [mkt_ret[s]]
    ff_get = lambda s: None if (ff_table is None or s not in ff_table) else [ff_table[s][c] for c in ff_cols]
    rf_get = lambda s: None if (ff_table is None or s not in ff_table) else ff_table[s].get("rf", 0.0)

    def mkt_car(tkr: str, t0: int, h: int) -> tuple[float | None, str]:
        return _compute_car(tkr, t0, h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs, grid=grid, factor_getter=mkt_get, excess_getter=None, model_cache=caches["market"], cache_key=("mkt", tkr, t0))

    def _sec_spec(sig: SignalEvent, t0: int) -> Any:
        if sig.ticker == mkt_sym:
            return "self_benchmark"
        etf = sector_etf.get(sig.sector)
        if not etf or etf == mkt_sym or etf not in grid.returns:
            return "missing_sector_etf"
        if sig.ticker == etf:
            return "self_benchmark"
        er = grid.returns[etf]
        return (lambda s, _er=er: None if (s not in mkt_ret or s not in _er) else [mkt_ret[s], _er[s]]), None, ("sec", sig.ticker, etf, t0)

    specs: tuple[tuple[str, int, str | None, dict[str, int], Callable[[SignalEvent, int], Any], str, dict[str, Any]], ...] = (
        ("market", 0, None if mkt_ret else f"missing_market_symbol_{mkt_sym}", {"missing_market_symbol": len(signals)},
         lambda s, t0: "self_benchmark" if s.ticker == mkt_sym else (mkt_get, None, ("mkt", s.ticker, t0)), "no_evaluated_events", {}),
        ("sector_etf", 100, "sector_etf_map_not_provided" if not sector_etf else (f"missing_market_symbol_{mkt_sym}" if not mkt_ret else None), {},
         _sec_spec, "sector_etf_history_unavailable", {}),
        ("fama_french", 200, "daily_ff_factors_not_provided" if ff_table is None else None, {},
         lambda s, t0: (ff_get, rf_get, ("ff", s.ticker, t0)), "insufficient_daily_ff_overlap",
         {"factor_set": ("ff5" if len(ff_cols) == 5 else "ff3") if ff_table is not None else None, "sentinel_rows_skipped": ff_sentinels if ff_table is not None else 0}),
    )

    for h in horizons:
        hk = str(h)
        for name, s_off, unavail, unavail_skip, resolver, empty_lim, extra in specs:
            if unavail is not None:
                row = _unavailable(threshold=threshold, limiter=unavail, skipped=unavail_skip, **extra)
            else:
                vals: list[float] = []
                skips: dict[str, int] = defaultdict(int)
                for sig in signals:
                    if (t0 := grid.sess_idx.get(sig.session)) is None:
                        skips["missing_session"] += 1
                        continue
                    spec = resolver(sig, t0)
                    if isinstance(spec, str):
                        skips[spec] += 1
                        continue
                    f_get, x_get, ckey = spec
                    raw_c, reason = _compute_car(sig.ticker, t0, h, est_window=est_window, est_gap=est_gap, min_est_obs=min_est_obs, grid=grid, factor_getter=f_get, excess_getter=x_get, model_cache=caches[name], cache_key=ckey)
                    if raw_c is None:
                        skips[reason] += 1
                        continue
                    signed = raw_c if sig.direction == "long" else -raw_c
                    vals.append(signed)
                    if name == "market":
                        market_signed[h][sig.signal_id] = signed
                row = {**_summarize_values(vals, threshold=threshold, seed=seed + s_off + h, n_resamples=null_draws, empty_limiter=empty_lim), **extra, "skipped": dict(sorted(skips.items()))}
            models[name][hk] = row
            bh_rows.append(row)

    _apply_bh(bh_rows)
    p_h = horizons[0]
    p_car = models["market"][str(p_h)]
    return _envelope(
        status=p_car["status"], n=p_car["n"], spread=p_car["spread"], threshold=threshold,
        noise_floor=p_car["noise_floor"], limiter=p_car["limiter"], primary_horizon=p_h,
        estimation_window=[-est_window, -est_gap], event_entry="T+1", market_symbol=mkt_sym, models=models,
    ), market_signed, mkt_car, bh_rows


def _matched_null_section(
    signals: Sequence[SignalEvent], *, horizons: tuple[int, ...], market_signed: Mapping[int, Mapping[str, float]],
    mkt_car: Callable[[str, int, int], tuple[float | None, str]], null_draws: int, seed: int,
    mkt_sym: str, grid: ReturnGrid, corpus: AuditCorpus, hist_mcap: Mapping[tuple[str, str], float], threshold: float,
) -> dict[str, Any]:
    has_mkt = bool(grid.returns.get(mkt_sym))
    peer_tickers = sorted(t for t in grid.returns if t != mkt_sym)
    sig_sessions = sorted({s.session for s in signals if s.session in grid.sess_idx})
    by_h: dict[str, Any] = {}
    for h in horizons:
        evt_rows = [{"session": s.session, "cap_tier": s.cap_tier, "sector": s.sector, "direction": s.direction, "ticker": s.ticker, "value": market_signed[h][s.signal_id]} for s in signals if s.signal_id in market_signed[h]]
        peer_rows: list[dict[str, Any]] = []
        if evt_rows and has_mkt:
            dirs_by_sess: dict[str, set[str]] = defaultdict(set)
            for e in evt_rows:
                dirs_by_sess[e["session"]].add(e["direction"])
            for sess in sig_sessions:
                if not (dirs := dirs_by_sess.get(sess)):
                    continue
                t0 = grid.sess_idx[sess]
                for tkr in peer_tickers:
                    raw_c, _ = mkt_car(tkr, t0, h)
                    if raw_c is None:
                        continue
                    p_cap, p_sec = corpus.ticker_context_meta.get((tkr, sess)) or ((classify_cap_tier(hist_mcap[(tkr, sess)]), "unknown") if (tkr, sess) in hist_mcap else ("etf_or_unknown", "unknown"))
                    for d in sorted(dirs):
                        peer_rows.append({"session": sess, "cap_tier": p_cap, "sector": p_sec, "direction": d, "ticker": tkr, "value": raw_c if d == "long" else -raw_c})
        res = matched_random_null(evt_rows, peer_rows, n_draws=null_draws, seed=seed + 300 + h)
        crit = student_t_critical(0.05, res.n_draws - 1) if res.n_draws >= 2 else None
        nf = float(crit * res.null_std) if (crit is not None and res.null_std is not None and math.isfinite(res.null_std)) else None
        by_h[str(h)] = {**res.to_dict(), "n": res.n_events_matched, "decision_threshold": threshold, "noise_floor": nf}
    p_h = horizons[0]
    p_n = by_h[str(p_h)]
    return _envelope(status=p_n["status"], n=p_n["n"], spread=p_n["spread"], threshold=threshold, noise_floor=p_n["noise_floor"], limiter=p_n["limiter"], primary_horizon=p_h, by_horizon=by_h)


def _grouped_car_summaries(
    signals: Sequence[SignalEvent], keys: Sequence[str], key_fn: Callable[[SignalEvent], str],
    h_cars: Mapping[str, float], *, threshold: float, seed: int, null_draws: int, limiter_fmt: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in keys:
        group = [s for s in signals if key_fn(s) == k]
        row = _summarize_values([h_cars[s.signal_id] for s in group if s.signal_id in h_cars], threshold=threshold, seed=seed, n_resamples=null_draws, empty_limiter=limiter_fmt.format(k) if limiter_fmt else "no_evaluated_events")
        row["n_signals"] = len(group)
        out[k] = row
    _apply_bh(list(out.values()))
    return out


def _track1_section(
    signals: Sequence[SignalEvent], *, horizons: tuple[int, ...], market_signed: Mapping[int, Mapping[str, float]],
    primary_car: Mapping[str, Any], grid: ReturnGrid, null_draws: int, seed: int, threshold: float, co_threshold: float,
) -> dict[str, Any]:
    td_hist: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    mcap_src: dict[str, int] = defaultdict(int)
    for s in signals:
        mcap_src[s.market_cap_source] += 1
        if (t0 := grid.sess_idx.get(s.session)) is not None:
            td_hist[(s.ticker, s.direction)].append((t0, s.strategy))
    strategies = sorted({s.strategy for s in signals})
    by_feeder: dict[str, Any] = {}
    co_occ: dict[str, Any] = {}
    by_tier: dict[str, Any] = {}
    for h in horizons:
        hk, h_cars = str(h), market_signed[h]
        by_feeder[hk] = _grouped_car_summaries(signals, strategies, lambda s: s.strategy, h_cars, threshold=threshold, seed=seed + 400 + h, null_draws=null_draws)
        by_tier[hk] = _grouped_car_summaries(signals, CAP_TIERS, lambda s: s.cap_tier, h_cars, threshold=threshold, seed=seed + 500 + h, null_draws=null_draws, limiter_fmt="no_evaluated_events_in_{}")
        unit_car: dict[tuple[str, str, str], float] = {}
        unit_same: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for s in signals:
            key = (s.session, s.ticker, s.direction)
            unit_same[key].add(s.strategy)
            if s.signal_id in h_cars and key not in unit_car:
                unit_car[key] = h_cars[s.signal_id]
        co_h: dict[str, Any] = {}
        for k_val in (0, 5):
            single: list[float] = []
            multi: list[float] = []
            for key, c_val in sorted(unit_car.items()):
                sess, tkr, d = key
                feeders = unit_same[key] if k_val == 0 else {st for tp, st in td_hist[(tkr, d)] if grid.sess_idx[sess] - k_val <= tp <= grid.sess_idx[sess]}
                (multi if len(feeders) >= 2 else single).append(c_val)
            spread, t_stat, p_val, df = _welch_ttest(multi, single)
            s_st, m_st = _group_stats(single), _group_stats(multi)
            se = math.hypot(m_st["std"] / math.sqrt(len(multi)), s_st["std"] / math.sqrt(len(single))) if (m_st["std"] is not None and s_st["std"] is not None) else None
            nf = float(student_t_critical(0.05, df) * se) if (df is not None and se is not None and math.isfinite(se)) else (0.0 if se == 0.0 else None)
            if len(multi) >= 2 and len(single) >= 2:
                cst, clim = ("ok", "none") if t_stat is not None else ("degenerate_variance", "degenerate_variance")
            else:
                cst, clim = "insufficient_data", f"single_n={len(single)},multi_n={len(multi)}"
            co_h[f"k{k_val}"] = _envelope(
                status=cst, n=len(single) + len(multi), spread=spread, threshold=co_threshold,
                noise_floor=nf if (nf is not None and math.isfinite(nf)) else None, limiter=clim,
                window="same_session" if k_val == 0 else f"trailing_[t-{k_val},t]",
                single_feeder=s_st, multi_feeder=m_st, t_stat=t_stat, p_value=p_val, df=df,
            )
        co_occ[hk] = co_h
    p_h = horizons[0]
    p_co = co_occ[str(p_h)]["k0"]
    return _envelope(
        status="ok" if primary_car["n"] >= 2 else primary_car["status"], n=primary_car["n"], spread=p_co["spread"],
        threshold=threshold, noise_floor=p_co["noise_floor"], limiter=p_co["limiter"] if primary_car["n"] >= 2 else primary_car["limiter"],
        primary_horizon=p_h, by_feeder=by_feeder, co_occurrence=co_occ, by_cap_tier=by_tier,
        market_cap_coverage={"known_count": sum(1 for s in signals if s.market_cap is not None), "unknown_count": sum(1 for s in signals if s.market_cap is None), "source_breakdown": dict(sorted(mcap_src.items()))},
    )


def _signal_is_selected(sig: SignalEvent, rec: CommitteeRecord) -> bool:
    """Strict ``selected_signal_ids`` check when populated; legacy fallback only when empty."""
    if rec.selected_signal_ids:
        return sig.signal_id in rec.selected_signal_ids
    return any(
        str(it.get("ticker", "")).strip().upper() == sig.ticker
        and str(it.get("direction", "")).strip().lower() == sig.direction
        and (not it.get("contributing_strategies") or sig.strategy in it["contributing_strategies"])
        for it in rec.recommendations
    )


def _is_non_decision_committee(rec: CommitteeRecord) -> bool:
    """Return True for failed, research_hold, or degraded non-decision committee records."""
    st = rec.status.strip().lower()
    return st in _EXCLUDED_COMMITTEE_STATUSES or (rec.degraded and st not in {"selected", "abstained"})


def _pm_spread_section(
    signals_by_sess: Mapping[str, list[SignalEvent]], committee_records: Sequence[CommitteeRecord],
    *, horizons: tuple[int, ...], market_signed: Mapping[int, Mapping[str, float]], null_draws: int, seed: int, threshold: float,
) -> dict[str, Any]:
    parsed_recs = [
        (rec, _parse_cohort_id(rec.cohort_id, fallback_horizon=rec.horizon, fallback_size=rec.size_profile))
        for rec in committee_records
    ]
    has_full_ai_pm = any(info["layout"] == "isolated" and info["role"] == "full_ai_pm" for _, info in parsed_recs)
    active: list[CommitteeRecord] = []
    iso_compared: set[str] = set()
    failed_excl = hold_excl = degraded_excl = iso_excl = 0
    for rec, info in parsed_recs:
        if info["layout"] == "isolated" and (
            not _is_comparable_iso_role(info["role"]) or (has_full_ai_pm and info["role"] != "full_ai_pm")
        ):
            iso_excl += 1
            continue
        st_low = rec.status.strip().lower()
        if st_low == "failed":
            failed_excl += 1
        elif st_low == "research_hold":
            hold_excl += 1
        elif _is_non_decision_committee(rec):
            degraded_excl += 1
        else:
            if info["layout"] == "isolated":
                iso_compared.add(rec.cohort_id)
            active.append(rec)
    excl_meta = {
        "isolated_cohorts_compared": sorted(iso_compared),
        "isolated_non_comparable_rows_excluded": iso_excl,
        "failed_committee_rows_excluded": failed_excl,
        "research_hold_rows_excluded": hold_excl,
        "degraded_non_decision_rows_excluded": degraded_excl,
        "excluded_committee_rows": failed_excl + hold_excl + degraded_excl,
    }
    dec_by_sess: dict[str, list[CommitteeRecord]] = defaultdict(list)
    for rec in active:
        dec_by_sess[rec.session].append(rec)
    by_h: dict[str, Any] = {}
    for h in horizons:
        if not active:
            lim = (
                "no_committee_decisions_recorded" if not committee_records
                else "no_comparable_full_source_cohorts" if (iso_excl > 0 and failed_excl == 0 and hold_excl == 0 and degraded_excl == 0)
                else ("all_committee_decisions_failed" if (hold_excl == 0 and degraded_excl == 0) else "all_committee_decisions_failed_or_held")
            )
            by_h[str(h)] = _envelope(
                status="unavailable", n=0, spread=None, threshold=threshold, noise_floor=None, limiter=lim,
                n_paired_sessions=0, paired_spread=None, unpaired_spread=None, selected=_group_stats(()),
                rejected=_group_stats(()), t_stat=None, p_value=None, unpaired_t_stat=None, unpaired_p_value=None, bootstrap_ci=None,
                **excl_meta,
            )
            continue
        h_cars = market_signed[h]
        sel_all: list[float] = []
        rej_all: list[float] = []
        paired: list[float] = []
        for sess in sorted(dec_by_sess):
            s_sel, s_rej = [], []
            for sig in signals_by_sess.get(sess, ()):
                if (cv := h_cars.get(sig.signal_id)) is None:
                    continue
                if any(_signal_is_selected(sig, r) for r in dec_by_sess[sess]):
                    s_sel.append(cv); sel_all.append(cv)
                else:
                    s_rej.append(cv); rej_all.append(cv)
            if s_sel and s_rej:
                paired.append(float(np.mean(s_sel) - np.mean(s_rej)))
        u_sp, u_t, u_p, _ = _welch_ttest(sel_all, rej_all)
        p_tt = ttest_1samp(paired, 0.0)
        if p_tt.n >= 2 and p_tt.t_stat is not None:
            st, lim = "ok", "none"
        elif p_tt.n >= 2:
            st, lim = "degenerate_variance", "degenerate_variance"
        elif p_tt.n == 1:
            st, lim = "insufficient_data", "only_1_paired_session"
        else:
            st, lim = "insufficient_data", ("no_same_session_selected_and_rejected_pairs" if (sel_all or rej_all) else "no_evaluated_committee_signals")
        by_h[str(h)] = _envelope(
            status=st, n=p_tt.n, spread=p_tt.mean, threshold=threshold, noise_floor=_noise_floor_95(p_tt.std, p_tt.n),
            limiter=lim, n_paired_sessions=len(paired), paired_spread=p_tt.mean, unpaired_spread=u_sp,
            selected=_group_stats(sel_all), rejected=_group_stats(rej_all), t_stat=p_tt.t_stat, p_value=p_tt.p_value,
            unpaired_t_stat=u_t, unpaired_p_value=u_p, bootstrap_ci=_bootstrap_dict(paired, n_resamples=null_draws, seed=seed + 600 + h),
            **excl_meta,
        )
    p_h = horizons[0]
    p_pm = by_h[str(p_h)]
    return _envelope(status=p_pm["status"], n=p_pm["n"], spread=p_pm["spread"], threshold=threshold, noise_floor=p_pm["noise_floor"], limiter=p_pm["limiter"], primary_horizon=p_h, by_horizon=by_h, **excl_meta)


def _rule_replay_section(
    replay_sigs_by_sess: Mapping[str, list[SignalEvent]], committee_records: Sequence[CommitteeRecord],
    regimes: Mapping[str, dict[str, Any]], h0_cars: Mapping[str, float], *, primary_h: int,
    mkt_sym: str, grid: ReturnGrid, mkt_car: Callable[[str, int, int], tuple[float | None, str]], threshold: float,
) -> tuple[dict[str, Any], dict[str, list[TradeRecommendation]]]:
    rule_committee = PortfolioCommittee(None, enabled=False)
    inputs_by_sess: dict[str, list[dict[str, Any]]] = {}
    neutralized = 0
    for sess in sorted(replay_sigs_by_sess):
        items: list[dict[str, Any]] = []
        for s in replay_sigs_by_sess[sess]:
            neutralized += int(s.direction == "neutral" and s.raw_direction in {"long", "short"})
            meta = {k: v for k, v in s.metadata.items() if k not in {"llm_analysis", "analysis_failure_reason"}}
            if meta.get("non_actionable_reason") in _LLM_NON_ACTIONABLE:
                meta.pop("non_actionable_reason", None)
            items.append({
                "ticker": s.ticker, "strategy": s.strategy, "direction": s.raw_direction,
                "score": s.raw_signal_score, "raw_signal_score": s.raw_signal_score,
                "confidence": s.confidence, "llm_conviction": None,
                "event_key": s.event_key or f"{sess}:{s.ticker}:{s.raw_direction}",
                "strategy_tags": s.strategy_tags or (s.strategy,), "risk_tags": s.risk_tags,
                "journal_only": False, "metadata": meta,
            })
        inputs_by_sess[sess] = items

    cache: dict[tuple[str, str], list[TradeRecommendation]] = {}

    def _replay(sess: str, hz: str) -> list[TradeRecommendation]:
        if (sess, hz) not in cache:
            cache[(sess, hz)] = rule_committee.synthesize_horizon(hz, inputs_by_sess.get(sess, []), regime=regimes.get(sess, {}))
        return cache[(sess, hz)]

    recorded_by_scope: dict[tuple[str, str, str], set[tuple[str, str]]] = defaultdict(set)
    failed_excluded = hold_excluded = degraded_excluded = iso_excluded = 0
    has_matrix = False
    iso_compared: set[str] = set()
    for rec in committee_records:
        info = _parse_cohort_id(rec.cohort_id, fallback_horizon=rec.horizon, fallback_size=rec.size_profile)
        if info["layout"] == "isolated" and not _is_comparable_iso_role(info["role"]):
            iso_excluded += 1
            continue
        st_low = rec.status.strip().lower()
        if st_low == "failed":
            failed_excluded += 1
            continue
        if st_low == "research_hold":
            hold_excluded += 1
            continue
        if _is_non_decision_committee(rec):
            degraded_excluded += 1
            continue
        eff_h = info["horizon"] if info["horizon"] != "unknown" else "3m"
        if info["layout"] == "isolated":
            scope = (rec.session, eff_h, rec.cohort_id)
            iso_compared.add(rec.cohort_id)
        else:
            scope = (rec.session, eff_h, "")
            has_matrix = True
        recorded_by_scope.setdefault(scope, set())
        for it in rec.recommendations:
            tkr, d = str(it.get("ticker", "")).strip().upper(), str(it.get("direction", "")).strip().lower()
            if tkr and d in {"long", "short"}:
                recorded_by_scope[scope].add((tkr, d))

    scope_mode = (
        "mixed_matrix_and_isolated" if (has_matrix and iso_compared)
        else "session_horizon_cohort_isolated" if iso_compared
        else "session_horizon_matrix" if has_matrix
        else "none"
    )
    fallback = {sess: _replay(sess, "3m" if ("3m" in (sh := sorted({hz for sk, hz, _ in recorded_by_scope if sk == sess})) or not sh) else sh[0]) for sess in sorted(inputs_by_sess)}
    meta_out = {
        "comparison_basis": "recorded_post_policy_vs_replayed_pre_policy",
        "comparison_note": "Recorded committee_decisions are post-PortfolioPolicy; rule-only replay invokes PortfolioCommittee.synthesize_horizon(enabled=False) pre-policy.",
        "scope_mode": scope_mode,
        "isolated_cohorts_compared": sorted(iso_compared),
        "isolated_non_comparable_rows_excluded": iso_excluded,
        "failed_committee_rows_excluded": failed_excluded,
        "research_hold_rows_excluded": hold_excluded,
        "degraded_non_decision_rows_excluded": degraded_excluded,
        "neutralized_signals_included": neutralized,
        "replayed_sessions": len(fallback),
    }
    if not recorded_by_scope:
        lim = (
            "no_committee_decisions_recorded" if not committee_records
            else "no_comparable_full_source_cohorts" if (iso_excluded > 0 and failed_excluded == 0 and hold_excluded == 0 and degraded_excluded == 0)
            else "all_committee_decisions_failed" if (hold_excluded == 0 and degraded_excluded == 0)
            else "all_committee_decisions_failed_or_held"
        )
        return _envelope(
            status="unavailable", n=0, spread=None, threshold=threshold, noise_floor=None, limiter=lim,
            mean_jaccard_active=None, mean_jaccard_all=None, pooled_jaccard=None, both_abstained_sessions=0,
            replayed_total_picks=sum(len(v) for v in fallback.values()), recorded_total_picks=0,
            intersection_count=0, union_count=0, horizons_replayed=sorted({hz for _, hz in cache}),
            car_diff_recorded_minus_rule=None, **meta_out,
        ), fallback

    has_mkt = bool(grid.returns.get(mkt_sym))
    active_j: list[float] = []
    all_j: list[float] = []
    car_diffs: list[float] = []
    both_abstained = rec_total = rep_total = inter_total = union_total = 0
    for (sess, eff_h, _cid), rec_set in sorted(recorded_by_scope.items()):
        rule_set = {(r.ticker, r.direction) for r in _replay(sess, eff_h)}
        rec_total += len(rec_set); rep_total += len(rule_set)
        inter, union = len(rec_set & rule_set), len(rec_set | rule_set)
        inter_total += inter; union_total += union
        if union == 0:
            both_abstained += 1; all_j.append(1.0)
        else:
            j = inter / float(union)
            active_j.append(j); all_j.append(j)
        pair_car: dict[tuple[str, str], float] = {}
        t0 = grid.sess_idx.get(sess)
        for s in replay_sigs_by_sess.get(sess, ()):
            if s.signal_id in h0_cars and s.direction in {"long", "short"}:
                sv = h0_cars[s.signal_id]
                pair_car[(s.ticker, s.direction)] = sv
                pair_car.setdefault((s.ticker, "short" if s.direction == "long" else "long"), -sv)
            elif t0 is not None and has_mkt and s.ticker != mkt_sym and (s.ticker, s.raw_direction) not in pair_car:
                raw_c, _ = mkt_car(s.ticker, t0, primary_h)
                if raw_c is not None:
                    pair_car[(s.ticker, "long")], pair_car[(s.ticker, "short")] = raw_c, -raw_c
        rc, rl = [pair_car[p] for p in rec_set if p in pair_car], [pair_car[p] for p in rule_set if p in pair_car]
        if rc and rl:
            car_diffs.append(float(np.mean(rc) - np.mean(rl)))
    j_st = _group_stats(active_j)
    return _envelope(
        status="ok" if active_j else "insufficient_data", n=len(active_j), spread=j_st["mean"],
        threshold=threshold, noise_floor=_noise_floor_95(j_st["std"], len(active_j)),
        limiter="none" if active_j else "all_scopes_abstained", n_scopes_total=len(recorded_by_scope),
        mean_jaccard_active=j_st["mean"], mean_jaccard_all=float(np.mean(all_j)) if all_j else None,
        pooled_jaccard=(inter_total / float(union_total)) if union_total > 0 else None,
        both_abstained_sessions=both_abstained, replayed_total_picks=rep_total, recorded_total_picks=rec_total,
        intersection_count=inter_total, union_count=union_total, horizons_replayed=sorted({hz for _, hz, _ in recorded_by_scope}),
        car_diff_recorded_minus_rule=ttest_1samp(car_diffs, 0.0).to_dict() if car_diffs else None, **meta_out,
    ), fallback


def _canonical_session_recs(
    committee_records: Sequence[CommitteeRecord], rule_replay_recs: Mapping[str, list[TradeRecommendation]]
) -> tuple[dict[str, list[TradeRecommendation]], str]:
    by_sess: dict[str, list[tuple[CommitteeRecord, dict[str, str]]]] = defaultdict(list)
    iso_all: list[tuple[CommitteeRecord, dict[str, str]]] = []
    for rec in committee_records:
        pair = (rec, _parse_cohort_id(rec.cohort_id, fallback_horizon=rec.horizon, fallback_size=rec.size_profile))
        by_sess[rec.session].append(pair)
        if pair[1]["layout"] == "isolated":
            iso_all.append(pair)
    canonical_iso_cohort: str | None = (
        max(
            iso_all,
            key=lambda p: (
                _cohort_role_rank(p[1]),
                _SIZE_RANK.get(p[1]["size_profile"], 0),
                p[0].cohort_id,
            ),
        )[0].cohort_id
        if iso_all
        else None
    )
    out: dict[str, list[TradeRecommendation]] = {}
    for sess in sorted(by_sess):
        sess_recs = by_sess[sess]
        non_iso = [p for p in sess_recs if p[1]["layout"] != "isolated"]
        if non_iso:
            valid_non_iso = [p for p in non_iso if p[0].recommendations and not _is_non_decision_committee(p[0])]
            if not valid_non_iso:
                continue
            best, _ = max(
                valid_non_iso,
                key=lambda p: (_SIZE_RANK.get(p[1]["size_profile"], 0), _cohort_role_rank(p[1]), len(p[0].recommendations), p[0].cohort_id),
            )
        else:
            # Isolated layout: pin ONE canonical cohort_id corpus-wide by (role, size, cohort_id)
            # so missing/abstained/failed sessions never splice lower or sibling isolated arms.
            pinned = [p for p in sess_recs if p[0].cohort_id == canonical_iso_cohort]
            if not pinned:
                continue
            best, _ = max(
                pinned,
                key=lambda p: (
                    int(not _is_non_decision_committee(p[0])),
                    len(p[0].recommendations),
                    _SIZE_RANK.get(p[1]["size_profile"], 0),
                ),
            )
            if _is_non_decision_committee(best):
                continue
            if best.status.strip().lower() == "abstained":
                out[sess] = []
                continue
        parsed: list[TradeRecommendation] = []
        for it in best.recommendations:
            tkr, d = str(it.get("ticker", "")).strip().upper(), str(it.get("direction", "")).strip().lower()
            if tkr and d in {"long", "short"}:
                cv = _parse_text_float(it.get("confidence"))
                raw_contribs = it.get("contributing_strategies")
                contribs = [str(c) for c in raw_contribs] if isinstance(raw_contribs, (list, tuple)) else []
                raw_st, raw_rt = it.get("strategy_tags"), it.get("risk_tags")
                st_tags = tuple(str(t) for t in raw_st if isinstance(t, str) and t) if isinstance(raw_st, (list, tuple)) else ()
                rt_tags = tuple(str(t) for t in raw_rt if isinstance(t, str) and t) if isinstance(raw_rt, (list, tuple)) else ()
                parsed.append(TradeRecommendation(
                    ticker=tkr, direction=d, position_size_pct=0.0,
                    confidence=0.5 if cv is None else max(0.0, min(1.0, cv)),
                    rationale=str(it.get("rationale", "")), contributing_strategies=contribs,
                    event_key=str(it.get("event_key", f"{sess}:{tkr}:{d}")),
                    strategy_tags=st_tags or tuple(contribs),
                    risk_tags=rt_tags,
                    journal_only=bool(it.get("journal_only", False)),
                ))
        if parsed:
            out[sess] = parsed
    return (out, "recorded_committee_decisions") if out else ({s: list(rs) for s, rs in rule_replay_recs.items() if rs}, "rule_replay_fallback")


def _filter_commodity_rec(rec: TradeRecommendation, profile: PortfolioSizeProfile) -> TradeRecommendation | None:
    strategies = set(rec.contributing_strategies) | set(rec.strategy_tags)
    if "commodity_macro" not in strategies:
        return rec
    allowed = {str(s).strip().upper() for s in profile.commodity_instruments if str(s).strip()}
    if profile.commodity_eligible and rec.ticker in allowed:
        return rec
    if len(strategies) <= 1:
        return None
    return replace(rec, contributing_strategies=[s for s in rec.contributing_strategies if s != "commodity_macro"], strategy_tags=tuple(t for t in rec.strategy_tags if t != "commodity_macro"))


def _measured_vol(grid: ReturnGrid, ticker: str, t0: int, *, floor: float, lookback: int = 60) -> float | None:
    """Return floored annualized vol from ``>= 2`` trailing returns, else ``None`` (fail closed)."""
    tr = grid.returns.get(ticker, {})
    vs = [tr[grid.calendar[i]] for i in range(max(0, t0 - lookback + 1), t0 + 1) if grid.calendar[i] in tr]
    if len(vs) < 2:
        return None
    arr = np.asarray(vs, dtype=float)
    vol = (0.0 if np.all(arr == arr[0]) else float(np.std(arr - arr[0], ddof=1))) * math.sqrt(252.0)
    return max(floor, vol) if math.isfinite(vol) else None


def _budget_sweep_section(
    corpus: AuditCorpus, grid: ReturnGrid, replayed_recs: Mapping[str, list[TradeRecommendation]],
    *, primary_h: int, budgets: tuple[str, ...], cost_model: PaperCostModel, short_borrow_rate: float,
    max_open_chase_pct: float, null_draws: int, seed: int, threshold: float,
) -> dict[str, Any]:
    canon_recs, source = _canonical_session_recs(corpus.committee_records, replayed_recs)
    base_meta = {
        "horizon": primary_h, "recommendation_source": source,
        "accounting_basis": "overlapping_hold_fixed_capital",
        "slippage_bps": float(cost_model.slippage_bps), "max_open_chase_pct": float(max_open_chase_pct),
        "cost_model": {
            "slippage_bps": float(cost_model.slippage_bps), "commission_per_fill": float(cost_model.commission_per_fill),
            "other_fee_per_fill": float(cost_model.other_fee_per_fill), "margin_requirement": float(cost_model.margin_requirement),
            "short_borrow_annual_rate": float(short_borrow_rate),
        },
    }
    if not budgets:
        return _envelope(status="unavailable", n=0, spread=None, threshold=threshold, noise_floor=None, limiter="no_budgets_specified", reference_tier=None, comparison_tier=None, tiers={}, **base_meta)

    signal_borrow: dict[tuple[str, str], float] = {}
    signal_borrow_prio: dict[tuple[str, str], int] = {}
    for s in corpus.signals:
        if s.direction != "short":
            continue
        key = (s.session, s.ticker)
        for prio, bk in ((2, "annual_borrow_rate"), (1, "borrow_rate")):
            if (bv := _parse_text_float(s.metadata.get(bk))) is not None and bv >= 0.0:
                if bv > _MAX_BORROW_RATE:
                    raise ValueError(f"extreme {bk} for {s.ticker} on {s.session}: {bv!r}")
                if prio >= signal_borrow_prio.get(key, 0):
                    signal_borrow[key] = bv
                    signal_borrow_prio[key] = prio
                break
    if not cost_model.slippage_bps.is_finite() or cost_model.slippage_bps < Decimal("0") or cost_model.slippage_bps >= Decimal("10000"):
        raise ValueError(f"cost_model.slippage_bps must be in [0, 10000), got {cost_model.slippage_bps!r}")
    slip_frac = cost_model.slippage_bps / Decimal("10000")
    if slip_frac >= Decimal("1"):
        raise ValueError(f"cost_model.slippage_bps must be strictly below 10000, got {cost_model.slippage_bps!r}")
    policy = PortfolioPolicy()
    try:
        fill_fee = float(quantize_cash(cost_model.commission_per_fill) + quantize_cash(cost_model.other_fee_per_fill))
    except (DecimalException, OverflowError) as exc:
        raise ValueError(f"invalid fill fee in cost_model: {exc}") from exc
    if not math.isfinite(fill_fee):
        raise ValueError("non-finite fill fee in cost_model")
    p_settings = {"version": "portfolio_policy_v2", "volatility_lookback_sessions": 60, "annualized_volatility_floor": 0.15, "max_open_chase_pct": max_open_chase_pct, "margin_requirement": float(cost_model.margin_requirement)}
    ref_tier = "100k" if "100k" in budgets else budgets[-1]
    diff_key = f"paired_diff_vs_{ref_tier}"
    tier_rets: dict[str, dict[str, float]] = {b: {} for b in budgets}
    tier_reports: dict[str, Any] = {}

    for tier in budgets:
        profile = SIZE_PROFILES[tier]
        cap = float(profile.total_capital)
        p_cfg = PortfolioPolicyConfig.from_size_profile(profile, p_settings)
        dep_rate = max(float(p_cfg.margin_requirement) - 1.0, 0.0)
        sess_rets: list[float] = []
        dep_rets: list[float] = []
        utils: list[float] = []
        active_holds: list[dict[str, Any]] = []
        acc = exe = zero_sh = chase_rej = pol_rej = action_rej = comm_rej = vol_rej = open_cnt = close_cnt = 0
        total_costs = 0.0

        for sess, recs in sorted(canon_recs.items()):
            t0 = grid.sess_idx.get(sess)
            if t0 is None or t0 + primary_h >= len(grid.calendar):
                continue
            entry_s, exit_s = grid.calendar[t0 + 1], grid.calendar[t0 + primary_h]
            active_holds = [h for h in active_holds if h["exit_idx"] > t0]
            vol_map = {h["ticker"]: (_measured_vol(grid, h["ticker"], t0, floor=p_cfg.annualized_volatility_floor) or h["vol"]) for h in active_holds}
            eligible: list[TradeRecommendation] = []
            for r in recs:
                if (flt := _filter_commodity_rec(r, profile)) is None:
                    comm_rej += 1
                    continue
                if (vol := _measured_vol(grid, flt.ticker, t0, floor=p_cfg.annualized_volatility_floor)) is None:
                    vol_rej += 1
                    continue
                vol_map[flt.ticker] = vol
                eligible.append(flt)

            cash = max(0.0, cap - sum(h["notional"] for h in active_holds if h["direction"] == "long"))
            margin_used = sum(h["margin_locked"] for h in active_holds if h["direction"] == "short")
            sectors = {r.ticker: corpus.ticker_context_meta.get((r.ticker, sess), ("etf_or_unknown", "unknown"))[1] for r in eligible}
            approved: list[TradeRecommendation] = []
            if eligible:
                ctx = build_portfolio_risk_context(
                    portfolio_value=cap, cash=cash, pending_positions=(),
                    current_positions=[{"ticker": h["ticker"], "direction": h["direction"], "marked_value": h["notional"], "sector": h["sector"], "strategy_tags": h["strategy_tags"], "risk_tags": h["risk_tags"]} for h in active_holds],
                    annualized_volatility_evidence=vol_map, earnings_dates={}, short_interest={},
                    borrow_available={r.ticker: True for r in eligible}, margin_used=margin_used,
                    consumed_event_keys=(), config=p_cfg, sectors=sectors, require_borrow=False,
                )
                approved, decisions = policy.evaluate(eligible, ctx)
                acc += len(approved)
                pol_rej += sum(1 for d in decisions if d.decision == "rejected")

            pnl = deployed = 0.0
            hold_days = max(0, (date.fromisoformat(exit_s) - date.fromisoformat(entry_s)).days)
            for rec in approved:
                ref_c = corpus.closes.get(rec.ticker, {}).get(sess)
                e_open = corpus.opens.get(rec.ticker, {}).get(entry_s)
                entry_raw = e_open if e_open is not None else corpus.closes.get(rec.ticker, {}).get(entry_s)
                exit_raw = corpus.closes.get(rec.ticker, {}).get(exit_s)
                if entry_raw is None or exit_raw is None:
                    continue
                if e_open is not None and ref_c is not None and ref_c > 0.0:
                    gap_ret, gap_rsn = compute_total_return(corpus, rec.ticker, sess, entry_s, entry_price=ref_c, exit_price=e_open)
                    if gap_ret is None:
                        action_rej += int(gap_rsn in _ACTION_SKIP_REASONS)
                        continue
                    if (gap_ret if rec.direction == "long" else -gap_ret) > max_open_chase_pct + 1e-9:
                        chase_rej += 1
                        continue
                hold_ret, share_factor, cash_dist, hold_rsn = compute_total_return_components(
                    corpus, rec.ticker, entry_s, exit_s, entry_price=entry_raw, exit_price=exit_raw
                )
                if hold_ret is None or share_factor is None or cash_dist is None:
                    action_rej += int(hold_rsn in _ACTION_SKIP_REASONS)
                    continue

                e_dec = Decimal(str(float(entry_raw)))
                x_shares_gross = Decimal(str(float(exit_raw))) * Decimal(str(share_factor))
                dist_dec = Decimal(str(cash_dist))
                sign = Decimal("1") if rec.direction == "long" else Decimal("-1")
                e_fill_d = e_dec * (Decimal("1") + sign * slip_frac)
                x_shares_fill_d = x_shares_gross * (Decimal("1") - sign * slip_frac)
                x_fill_d = x_shares_fill_d + dist_dec
                e_fill, x_fill = float(e_fill_d), float(x_fill_d)
                target, pool = rec.position_size_pct * cap, cash - margin_used
                if rec.direction == "long":
                    cap_notional = min(target, max(0.0, pool - profile.cash_reserve_pct * cap - fill_fee))
                else:
                    buf = profile.margin_cash_buffer_pct * cap
                    free_m = max(0.0, pool - buf - fill_fee)
                    cap_notional = min(target, free_m / dep_rate if dep_rate > 1e-12 else (target if pool >= buf + fill_fee else 0.0))
                qty = int(math.floor(cap_notional / e_fill)) if e_fill > 0.0 else 0
                if qty <= 0:
                    zero_sh += 1
                    continue

                notional = qty * e_fill
                try:
                    slip_cost = float(
                        quantize_cash(abs(e_fill_d - e_dec) * qty)
                        + quantize_cash(abs(x_shares_fill_d - x_shares_gross) * qty)
                    )
                except (DecimalException, OverflowError) as exc:
                    raise ValueError(f"slippage decimal overflow for {rec.ticker} on {sess}: {exc}") from exc
                borrow_fee = margin_locked = 0.0
                if rec.direction == "long":
                    cash = max(0.0, cash - notional - fill_fee)
                    gross_pnl = qty * (x_fill - e_fill)
                else:
                    margin_locked = notional * dep_rate
                    margin_used += margin_locked
                    cash = max(0.0, cash - fill_fee)
                    gross_pnl = qty * (e_fill - x_fill)
                    ann_r = signal_borrow.get((sess, rec.ticker), short_borrow_rate)
                    if ann_r > 0.0 and hold_days > 0:
                        try:
                            borrow_fee = float(cost_model.borrow_charge(Decimal(str(notional)) * Decimal(hold_days), Decimal(str(ann_r))))
                        except (DecimalException, OverflowError) as exc:
                            raise ValueError(f"borrow charge decimal overflow for {rec.ticker} on {sess}: {exc}") from exc
                if not (math.isfinite(slip_cost) and math.isfinite(borrow_fee)):
                    raise ValueError(f"non-finite execution cost for {rec.ticker} on {sess}")
                fees = 2.0 * fill_fee + borrow_fee
                pnl += gross_pnl - fees
                total_costs += slip_cost + fees
                deployed += notional
                exe += 1
                open_cnt += int(e_open is not None)
                close_cnt += int(e_open is None)
                active_holds.append({
                    "exit_idx": t0 + primary_h, "ticker": rec.ticker, "direction": rec.direction,
                    "notional": notional, "margin_locked": margin_locked, "sector": sectors.get(rec.ticker, "unknown"),
                    "strategy_tags": rec.strategy_tags, "risk_tags": rec.risk_tags, "vol": vol_map[rec.ticker],
                })

            p_ret = pnl / cap
            tier_rets[tier][sess] = p_ret
            sess_rets.append(p_ret)
            utils.append(sum(h["notional"] for h in active_holds) / cap)
            if deployed > 0.0:
                dep_rets.append(pnl / deployed)

        rs = _group_stats(sess_rets)
        tier_reports[tier] = {
            "capital": cap, "n_sessions": rs["n"], "mean_return": rs["mean"], "std_return": rs["std"],
            "mean_deployed_return": float(np.mean(dep_rets)) if dep_rets else None,
            "mean_utilization_pct": float(np.mean(utils)) if utils else None,
            "accepted_trades": acc, "executed_trades": exe, "zero_share_truncations": zero_sh,
            "open_chase_rejections": chase_rej, "split_rejections": action_rej, "commodity_rejections": comm_rej,
            "volatility_rejections": vol_rej, "policy_rejections": pol_rej, "total_execution_costs": total_costs,
            "entry_price_basis": {"next_open": open_cnt, "next_close_fallback": close_cnt}, diff_key: None,
        }

    ref_map = tier_rets[ref_tier]
    for tier in budgets:
        if tier == ref_tier:
            tier_reports[tier][diff_key] = {"n": len(ref_map), "mean": 0.0 if ref_map else None, "std": 0.0 if len(ref_map) >= 2 else None, "t_stat": None, "p_value": None}
        else:
            diffs = [tier_rets[tier][s] - ref_map[s] for s in sorted(set(tier_rets[tier]) & set(ref_map))]
            tier_reports[tier][diff_key] = {**ttest_1samp(diffs, 0.0).to_dict(), "bootstrap_ci": _bootstrap_dict(diffs, n_resamples=null_draws, seed=seed + 700)}

    cmp_tier = "5k" if "5k" in tier_reports else budgets[0]
    cmp_diff = tier_reports[cmp_tier][diff_key]
    n_sw = int(cmp_diff["n"]) if cmp_diff else 0
    ok = bool(canon_recs) and n_sw > 0
    return _envelope(
        status="ok" if ok else "insufficient_data", n=n_sw, spread=cmp_diff["mean"] if cmp_diff else None,
        threshold=threshold, noise_floor=_noise_floor_95(cmp_diff["std"] if cmp_diff else None, n_sw),
        limiter=("none" if source == "recorded_committee_decisions" else source) if ok else "no_evaluable_sessions_for_sweep",
        reference_tier=ref_tier, comparison_tier=cmp_tier, paired_diff_key=diff_key, tiers=tier_reports, **base_meta,
    )


def _hash_corpus_contents(corpus: AuditCorpus) -> dict[str, str]:
    """Compute compact deterministic SHA-256 digests of all DB corpus tables."""
    marks_h = hashlib.sha256()
    for tkr in sorted(corpus.closes):
        c_ser = corpus.closes[tkr]
        o_ser = corpus.opens.get(tkr, {})
        a_ser = corpus.mark_adjusted.get(tkr, {})
        for sess in sorted(c_ser):
            marks_h.update(f"{tkr}|{sess}|{c_ser[sess]!r}|{o_ser.get(sess)!r}|{a_ser.get(sess, 1)}\n".encode("utf-8"))

    act_h = hashlib.sha256()
    if corpus._actions_sha256:
        act_h.update(corpus._actions_sha256.encode("ascii"))
    for (tkr, sess), val in sorted(corpus._splits_dec.items()):
        act_h.update(f"S|{tkr}|{sess}|{val}\n".encode("utf-8"))
    for (tkr, sess), val in sorted(corpus._divs_dec.items()):
        act_h.update(f"D|{tkr}|{sess}|{val}\n".encode("utf-8"))
    for tkr, sess in sorted(corpus.blocked_actions):
        act_h.update(f"B|{tkr}|{sess}\n".encode("utf-8"))

    comm_h = hashlib.sha256()
    if corpus._committee_sha:
        for (cid, sess, eid, pid), sha in sorted(corpus._committee_sha.items()):
            comm_h.update(f"{cid}|{sess}|{eid}|{pid}|{sha}\n".encode("utf-8"))
    else:
        for rec in sorted(corpus.committee_records, key=lambda r: (r.cohort_id, r.session, r.epoch_id, r.policy_id)):
            row = (rec.cohort_id, rec.session, rec.epoch_id, rec.policy_id, rec.status, rec.degraded, rec.recommendations, sorted(rec.selected_signal_ids))
            comm_h.update(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8"))
            comm_h.update(b"\n")

    sig_h = hashlib.sha256()
    for s in corpus.signals:
        row = (
            s.signal_id, s.session, s.strategy, s.ticker, s.direction, s.raw_direction,
            s.event_key, s.score, s.raw_signal_score, s.confidence, s.llm_conviction,
            s.journal_only, s.sector, s.market_cap, s.market_cap_source, s.cap_tier,
            s.strategy_tags, s.risk_tags, s.metadata,
        )
        sig_h.update(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8"))
        sig_h.update(b"\n")

    return {
        "marks_sha256": marks_h.hexdigest(),
        "corporate_actions_sha256": act_h.hexdigest(),
        "benchmarks_sha256": corpus._benchmarks_sha256 or hashlib.sha256(b"").hexdigest(),
        "regimes_sha256": sha256_canonical(corpus.regimes)[1],
        "committee_decisions_sha256": comm_h.hexdigest(),
        "signals_sha256": sig_h.hexdigest(),
    }


def run_offline_audit(
    db_paths: Sequence[str | Path], *, horizons: Sequence[int] = (5, 20, 60), est_window: int = 60, est_gap: int = 5,
    min_est_obs: int = 20, null_draws: int = 1000, seed: int = 0, market_symbol: str = "SPY",
    sector_etf_map: Mapping[str, str] | None = None, daily_ff_factors: _FFSource | None = None,
    ff_values_in_percent: bool = True, historical_market_caps: Mapping[Any, Any] | None = None,
    external_prices: Mapping[str, Mapping[str, float]] | None = None, slippage_bps: float = 10.0,
    max_open_chase_pct: float = 0.05, budgets: Sequence[str] = ("5k", "10k", "50k", "100k"),
    decision_thresholds: Mapping[str, float] | None = None, ledger_path: str | Path | None = None,
    ledger_label: str = "offline_audit", git_commit: str = "unknown",
    cost_model: PaperCostModel | None = None, short_borrow_rate: float = 0.0,
) -> dict[str, Any]:
    """Run the full read-only offline diagnostic audit across one or more SQLite DBs."""
    if not db_paths:
        raise ValueError("db_paths must contain at least one database path")
    norm_h_list: list[int] = []
    seen_h: set[int] = set()
    for h in horizons:
        if isinstance(h, (bool, np.bool_)) or not isinstance(h, (int, np.integer)):
            raise ValueError(f"horizons must contain positive integers (not bool), got {h!r}")
        hi = int(h)
        if hi < 1:
            raise ValueError(f"horizons must contain positive integers, got {horizons!r}")
        if hi in seen_h:
            raise ValueError(f"horizons must not contain duplicates, got {horizons!r}")
        seen_h.add(hi)
        norm_h_list.append(hi)
    if not norm_h_list:
        raise ValueError(f"horizons must contain positive integers, got {horizons!r}")
    norm_h = tuple(norm_h_list)
    est_window_i = _as_int(est_window, "est_window", minimum=2)
    est_gap_i = _as_int(est_gap, "est_gap", minimum=1)
    min_est_obs_i = _as_int(min_est_obs, "min_est_obs", minimum=3)
    null_draws_i = _as_int(null_draws, "null_draws", minimum=1)
    seed_i = _as_int(seed, "seed", minimum=0)
    if est_window_i <= est_gap_i:
        raise ValueError("invalid causal estimation parameters or null_draws")
    slip_val = require_finite_float(slippage_bps, "slippage_bps")
    chase_val = require_finite_float(max_open_chase_pct, "max_open_chase_pct")
    borrow_val = require_finite_float(short_borrow_rate, "short_borrow_rate")
    assert slip_val is not None and chase_val is not None and borrow_val is not None
    if not (0.0 <= slip_val < 10_000.0) or not (0.0 < chase_val <= 0.50) or borrow_val < 0.0 or borrow_val > _MAX_BORROW_RATE:
        raise ValueError("invalid slippage_bps, max_open_chase_pct, or short_borrow_rate")
    norm_budgets = tuple(str(b) for b in budgets)
    if bad_b := [b for b in norm_budgets if b not in SIZE_PROFILES]:
        raise ValueError(f"unknown budget profile(s): {bad_b}")

    eff_cost = cost_model if cost_model is not None else PaperCostModel({"slippage_bps": str(slip_val)})
    if not eff_cost.slippage_bps.is_finite() or eff_cost.slippage_bps < Decimal("0") or eff_cost.slippage_bps >= Decimal("10000"):
        raise ValueError(f"cost_model.slippage_bps must be in [0, 10000), got {eff_cost.slippage_bps!r}")
    thresholds = {**DEFAULT_DECISION_THRESHOLDS, **{str(k): float(require_finite_float(v, f"decision_thresholds[{k!r}]")) for k, v in (decision_thresholds or {}).items()}}  # type: ignore[arg-type]
    mkt_sym = str(market_symbol).strip().upper()
    norm_sec = {str(k).strip().lower(): str(v).strip().upper() for k, v in (sector_etf_map or {}).items() if str(k).strip() and str(v).strip()}
    ff_table, ff_cols, ff_sentinels = _load_daily_ff_factors_with_meta(daily_ff_factors, values_in_percent=ff_values_in_percent) if daily_ff_factors is not None else (None, (), 0)
    hist_mcap = _normalize_historical_market_caps(historical_market_caps)
    norm_ext = {t: dict(sorted(c.items())) for rt, ser in (external_prices or {}).items() if (t := str(rt).strip().upper()) and (c := {_normalize_date_str(rs): px for rs, rp in ser.items() if (px := _parse_text_float(rp, positive=True)) is not None})}
    corpus = load_readonly_corpus(db_paths, historical_market_caps=hist_mcap, external_prices=norm_ext or None)
    grid = build_return_grid(corpus)

    dir_sigs = [s for s in corpus.signals if s.direction in {"long", "short"}]
    sigs_by_sess: dict[str, list[SignalEvent]] = defaultdict(list)
    replay_by_sess: dict[str, list[SignalEvent]] = defaultdict(list)
    for s in corpus.signals:
        if not s.journal_only:
            if s.direction in {"long", "short"} and not s.metadata.get("non_actionable_reason"):
                sigs_by_sess[s.session].append(s)
            if s.raw_direction in {"long", "short"}:
                replay_by_sess[s.session].append(s)
        elif (
            s.metadata.get("non_actionable_reason") in _LLM_NON_ACTIONABLE
            and s.raw_direction in {"long", "short"}
        ):
            clean_meta = {
                k: v for k, v in s.metadata.items()
                if k not in {"llm_analysis", "analysis_failure_reason", "non_actionable_reason"}
            }
            replay_by_sess[s.session].append(
                replace(s, journal_only=False, llm_conviction=None, metadata=clean_meta)
            )

    p_h = norm_h[0]
    car_sec, mkt_signed, mkt_car, bh_car = _car_section(dir_sigs, horizons=norm_h, est_window=est_window_i, est_gap=est_gap_i, min_est_obs=min_est_obs_i, null_draws=null_draws_i, seed=seed_i, mkt_sym=mkt_sym, sector_etf=norm_sec, ff_table=ff_table, ff_cols=ff_cols, ff_sentinels=ff_sentinels, grid=grid, threshold=thresholds["causal_car"])
    p_car = car_sec["models"]["market"][str(p_h)]
    null_sec = _matched_null_section(dir_sigs, horizons=norm_h, market_signed=mkt_signed, mkt_car=mkt_car, null_draws=null_draws_i, seed=seed_i, mkt_sym=mkt_sym, grid=grid, corpus=corpus, hist_mcap=hist_mcap, threshold=thresholds["matched_random_null"])
    track1_sec = _track1_section(dir_sigs, horizons=norm_h, market_signed=mkt_signed, primary_car=p_car, grid=grid, null_draws=null_draws_i, seed=seed_i, threshold=thresholds["track1_breakdown"], co_threshold=thresholds["co_occurrence"])
    pm_sec = _pm_spread_section(sigs_by_sess, corpus.committee_records, horizons=norm_h, market_signed=mkt_signed, null_draws=null_draws_i, seed=seed_i, threshold=thresholds["pm_selection_spread"])
    replay_sec, replayed = _rule_replay_section(replay_by_sess, corpus.committee_records, corpus.regimes, mkt_signed[p_h], primary_h=p_h, mkt_sym=mkt_sym, grid=grid, mkt_car=mkt_car, threshold=thresholds["rule_only_replay"])
    sweep_sec = _budget_sweep_section(corpus, grid, replayed, primary_h=p_h, budgets=norm_budgets, cost_model=eff_cost, short_borrow_rate=borrow_val, max_open_chase_pct=chase_val, null_draws=null_draws_i, seed=seed_i, threshold=thresholds["budget_sweep"])

    cfg_payload = {
        "horizons": list(norm_h), "est_window": est_window_i, "est_gap": est_gap_i, "min_est_obs": min_est_obs_i,
        "null_draws": null_draws_i, "seed": seed_i, "market_symbol": mkt_sym, "sector_etf_map": dict(sorted(norm_sec.items())),
        "has_daily_ff_factors": ff_table is not None, "ff_cols": list(ff_cols), "ff_values_in_percent": bool(ff_values_in_percent),
        "slippage_bps": float(eff_cost.slippage_bps), "commission_per_fill": float(eff_cost.commission_per_fill),
        "other_fee_per_fill": float(eff_cost.other_fee_per_fill), "margin_requirement": float(eff_cost.margin_requirement),
        "short_borrow_rate": float(borrow_val), "max_open_chase_pct": float(chase_val), "budgets": list(norm_budgets),
        "decision_thresholds": dict(sorted(thresholds.items())),
    }
    _, cfg_sha = sha256_canonical(cfg_payload)
    ds_payload = {
        "dbs": [{k: m[k] for k in ("schema_version", "signals", "marks", "corporate_actions", "benchmark_observations", "committee_decisions")} | {"name": Path(m["path"]).name} for m in corpus.db_meta],
        "signal_ids_sha256": hashlib.sha256("\n".join(s.signal_id for s in corpus.signals).encode("utf-8")).hexdigest(),
        **_hash_corpus_contents(corpus),
        "ff_table_sha256": sha256_canonical(ff_table)[1] if ff_table is not None else None,
        "external_prices_sha256": sha256_canonical(norm_ext)[1] if norm_ext else None,
        "historical_market_caps_sha256": sha256_canonical({f"{t}|{s}": v for (t, s), v in sorted(hist_mcap.items())})[1] if hist_mcap else None,
    }
    _, ds_fp = sha256_canonical(ds_payload)
    cohorts = {r.cohort_id: _parse_cohort_id(r.cohort_id, fallback_horizon=r.horizon, fallback_size=r.size_profile) for r in corpus.committee_records}
    generated_at = format_utc_iso(datetime.now(timezone.utc))

    report: dict[str, Any] = {
        "schema_version": 1, "generated_at": generated_at, "config_sha256": cfg_sha, "dataset_fingerprint": ds_fp,
        "pre_registered_thresholds": thresholds, "parameters": cfg_payload, "databases": corpus.db_meta,
        "corpus_summary": {
            "total_unique_signals": len(corpus.signals), "directional_signals": len(dir_sigs),
            "duplicate_signals_deduped": corpus.duplicate_signal_count, "calendar_sessions": len(grid.calendar),
            "tickers_with_returns": len(grid.returns), "committee_decision_rows": len(corpus.committee_records),
            "duplicate_committee_count": corpus.duplicate_committee_count,
            "unadjusted_marks_count": corpus.unadjusted_marks_count,
            "verified_splits_applied": grid.verified_splits_applied,
            "verified_dividends_applied": grid.verified_dividends_applied,
            "unadjusted_action_steps_skipped": grid.unadjusted_action_steps_skipped,
            "ff_sentinel_rows_skipped": ff_sentinels, "cohorts": dict(sorted(cohorts.items())),
        },
        "sections": {"causal_car": car_sec, "matched_random_null": null_sec, "track1_breakdown": track1_sec, "pm_selection_spread": pm_sec, "rule_only_replay": replay_sec, "budget_sweep": sweep_sec},
        "ledger_record": None,
    }
    if ledger_path is not None:
        pm, pn = p_car["mean"], int(p_car["n"])
        sr = p_car.get("sharpe") if pn >= 3 else None
        _, sfx = sha256_canonical((ledger_label, cfg_sha, ds_fp, p_h, "causal_car", generated_at, next(_TRIAL_SEQ), os.getpid(), secrets.token_hex(8)))
        rec = TrialRecord(
            trial_id=f"audit_causal_car_h{p_h}_{cfg_sha[:8]}_{ds_fp[:8]}_{sfx[:16]}", recorded_at=generated_at,
            experiment_kind="offline_audit", label=ledger_label, git_commit=git_commit, config_sha256=cfg_sha,
            dataset_fingerprint=ds_fp, n_obs=pn, primary_metric=pm, sharpe=sr, p_value=p_car["p_value"],
            hypothesis_count=max(1, sum(1 for r in bh_car if r.get("p_value") is not None)),
            metadata={"primary_horizon": p_h, "section": "causal_car", "horizons": list(norm_h), "db_count": len(db_paths), "null_draws": null_draws_i, "seed": seed_i},
        )
        append_trial_record(ledger_path, rec)
        report["ledger_record"] = rec.to_dict()
    return report


def format_audit_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize an offline audit report to strict JSON (``allow_nan=False``)."""
    return json.dumps(report, indent=indent, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def format_audit_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary of the offline diagnostic audit."""
    cs, secs = report["corpus_summary"], report["sections"]
    lines = [
        "# Offline Diagnostic Audit", "", f"- **Generated:** `{report['generated_at']}`",
        f"- **Databases:** {len(report['databases'])} | **Signals:** {cs['total_unique_signals']} ({cs['directional_signals']} directional) | **Sessions:** {cs['calendar_sessions']}",
        f"- **Config SHA-256:** `{report['config_sha256'][:12]}` | **Dataset:** `{report['dataset_fingerprint'][:12]}`",
        "", "## Section Overview", "",
        "| Section | Status | n | Spread | Threshold | Noise Floor (95%) | Limiter |", "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for name in ("causal_car", "matched_random_null", "track1_breakdown", "pm_selection_spread", "rule_only_replay", "budget_sweep"):
        s, pct = secs[name], name != "rule_only_replay"
        lines.append(f"| `{name}` | `{s['status']}` | {s['n']} | {fmt_num(s['spread'], pct=pct)} | {fmt_num(s['decision_threshold'], pct=pct)} | {fmt_num(s['noise_floor'], pct=pct)} | `{s['limiter']}` |")
    lines.extend(["", "## Causal CAR by Model & Horizon", "", "| Model | Horizon | Status | n | Mean CAR | t-stat | p-value | q-value | Limiter |", "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |"])
    for m_name, by_h in secs["causal_car"]["models"].items():
        for hk, row in by_h.items():
            lines.append(f"| `{m_name}` | `+{hk}` | `{row['status']}` | {row['n']} | {fmt_num(row['mean'], pct=True)} | {fmt_num(row['t_stat'], digits=2)} | {fmt_num(row['p_value'])} | {fmt_num(row.get('q_value'))} | `{row['limiter']}` |")
    sweep = secs["budget_sweep"]
    ref_tier = sweep.get("reference_tier") or "100k"
    diff_key = sweep.get("paired_diff_key") or f"paired_diff_vs_{ref_tier}"
    lines.extend(["", "## Budget Sweep", "", f"| Tier | Capital | Sessions | Mean Ret | Util | Executed | Zero-Share | Chase Rej | Diff vs {ref_tier} |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for tier, row in sweep["tiers"].items():
        diff = row.get(diff_key) or {}
        lines.append(f"| `{tier}` | ${row['capital']:,.0f} | {row['n_sessions']} | {fmt_num(row['mean_return'], pct=True)} | {fmt_num(row['mean_utilization_pct'], pct=True)} | {row['executed_trades']} | {row['zero_share_truncations']} | {row['open_chase_rejections']} | {fmt_num(diff.get('mean'), pct=True)} |")
    return "\n".join(lines) + "\n"


def write_audit_report(report: Mapping[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Atomically write ``audit_report.json`` and ``audit_report.md`` into ``out_dir``."""
    return {k: Path(v) for k, v in write_report_files(out_dir, "audit_report", report, format_audit_markdown(report)).items()}


__all__ = [
    "CAP_TIERS", "DEFAULT_DECISION_THRESHOLDS", "classify_cap_tier",
    "format_audit_json", "format_audit_markdown", "load_daily_ff_factors",
    "run_offline_audit", "write_audit_report",
]
