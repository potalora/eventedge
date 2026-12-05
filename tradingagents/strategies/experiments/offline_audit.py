"""Read-only Track 1 & full offline diagnostic audit over generation SQLite DBs.

Strictly zero live network I/O. Reads v2 and v3 SQLite generation databases via
``GenerationDB.open_readonly()``, never back-fills today's live ``marketCap``,
and never mixes monthly Ken French factors into daily CAR estimation.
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
from typing import Any, Mapping, Sequence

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

CAP_TIERS: tuple[str, ...] = (
    "micro",
    "small",
    "mid",
    "large",
    "mega",
    "etf_or_unknown",
)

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
    if market_cap is None or isinstance(market_cap, bool):
        return "etf_or_unknown"
    try:
        val = float(market_cap)
    except (TypeError, ValueError):
        return "etf_or_unknown"
    if not math.isfinite(val) or val <= 0.0:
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


def _parse_pos_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0.0 else None


def _parse_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _normalize_date_str(raw: Any) -> str:
    if isinstance(raw, pd.Timestamp):
        if pd.isna(raw):
            raise ValueError("daily FF factor date is NaT")
        return raw.date().isoformat()
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = str(raw).strip()
    if _DATE_MONTHLY_RE.fullmatch(text):
        raise ValueError(
            f"monthly Ken French date {text!r} rejected; daily FF3/FF5 factors required"
        )
    if _DATE_COMPACT_RE.fullmatch(text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if _DATE_ISO_RE.fullmatch(text):
        return text
    raise ValueError(f"unsupported factor date format: {text!r}")


def _verify_daily_spacing(sessions: list[str]) -> None:
    if len(sessions) < 2:
        return
    ordered = sorted(date.fromisoformat(s) for s in sessions)
    gaps = [(b - a).days for a, b in zip(ordered, ordered[1:])]
    if gaps and float(np.median(gaps)) > 10.0:
        raise ValueError(
            "monthly or low-frequency factor table rejected; daily FF3/FF5 factors required"
        )


def load_daily_ff_factors(
    source: str | Path | pd.DataFrame | Mapping[str, Mapping[str, float]],
    *,
    values_in_percent: bool = False,
) -> tuple[dict[str, dict[str, float]], tuple[str, ...]]:
    """Load and validate pre-fetched daily FF3/FF5 factors (rejects monthly inputs)."""
    scale = 0.01 if values_in_percent else 1.0
    rows_raw: list[tuple[str, dict[str, float]]] = []

    def _canon_cols(mapping: Mapping[str, Any]) -> dict[str, float]:
        parsed: dict[str, float] = {}
        for k, v in mapping.items():
            canon = _FF_ALIASES.get(str(k).strip().lower())
            if canon is None:
                continue
            num = _parse_finite_float(v)
            if num is None:
                raise ValueError(f"non-finite FF factor value for {k!r}: {v!r}")
            parsed[canon] = num * scale
        return parsed

    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(path)
        with path.open("r", encoding="utf-8", newline="") as handle:
            lines = handle.readlines()
        header_idx: int | None = None
        for idx, line in enumerate(lines):
            low = line.lower()
            if "mkt-rf" in low or "mkt_rf" in low or "mktrf" in low:
                header_idx = idx
                break
        if header_idx is None:
            raise ValueError(f"no FF3/FF5 header found in {path}")
        reader = csv.DictReader(lines[header_idx:])
        for row in reader:
            if not row:
                continue
            first_key = next(iter(row.keys()))
            raw_date = (
                row.get("date")
                or row.get("Date")
                or row.get("session")
                or row.get("Session")
                or row.get(first_key)
                or ""
            ).strip()
            if not raw_date:
                continue
            if not (
                _DATE_ISO_RE.fullmatch(raw_date)
                or _DATE_COMPACT_RE.fullmatch(raw_date)
                or _DATE_MONTHLY_RE.fullmatch(raw_date)
            ):
                # Stop at Ken French trailing copyright/annual footer sections.
                if rows_raw:
                    break
                continue
            sess = _normalize_date_str(raw_date)
            rows_raw.append((sess, _canon_cols(row)))
    elif isinstance(source, pd.DataFrame):
        df = source.copy()
        date_col = next(
            (c for c in df.columns if str(c).strip().lower() in {"date", "session"}),
            None,
        )
        for idx_val, rec in df.iterrows():
            raw_date = rec[date_col] if date_col is not None else idx_val
            sess = _normalize_date_str(raw_date)
            rows_raw.append((sess, _canon_cols(rec.to_dict())))
    elif isinstance(source, Mapping):
        for raw_date, rec in source.items():
            if not isinstance(rec, Mapping):
                raise ValueError("daily_ff_factors mapping values must be dicts")
            sess = _normalize_date_str(raw_date)
            rows_raw.append((sess, _canon_cols(rec)))
    else:
        raise TypeError(f"unsupported daily_ff_factors type: {type(source).__name__}")

    if not rows_raw:
        raise ValueError("daily_ff_factors contains no valid observations")

    table: dict[str, dict[str, float]] = {}
    for sess, vals in rows_raw:
        if not all(col in vals for col in _FF3_COLS):
            raise ValueError(
                f"daily FF factors row {sess} missing required FF3 columns {_FF3_COLS}"
            )
        table[sess] = vals

    _verify_daily_spacing(list(table.keys()))
    has_ff5 = all(all(col in vals for col in _FF5_COLS) for vals in table.values())
    factor_cols = _FF5_COLS if has_ff5 else _FF3_COLS
    return table, factor_cols


def _normalize_historical_market_caps(
    raw: Mapping[Any, Any] | None,
) -> dict[tuple[str, str], float]:
    """Normalize point-in-time ``{(ticker, session): mcap}`` or ``{session: {ticker: mcap}}``.

    Rejects undated ``{ticker: mcap}`` mappings fail-closed to prevent live lookahead.
    """
    if raw is None:
        return {}
    out: dict[tuple[str, str], float] = {}
    for key, val in raw.items():
        if isinstance(key, tuple) and len(key) == 2:
            ticker = str(key[0]).strip().upper()
            sess = _normalize_date_str(key[1])
            mcap = _parse_pos_float(val)
            if ticker and mcap is not None:
                out[(ticker, sess)] = mcap
        elif isinstance(key, str) and isinstance(val, Mapping):
            sess = _normalize_date_str(key)
            for raw_ticker, raw_mcap in val.items():
                ticker = str(raw_ticker).strip().upper()
                mcap = _parse_pos_float(raw_mcap)
                if ticker and mcap is not None:
                    out[(ticker, sess)] = mcap
        else:
            raise ValueError(
                "historical_market_caps must be point-in-time keyed by "
                "(ticker, session) or {session: {ticker: market_cap}}; "
                "undated {ticker: market_cap} maps are forbidden"
            )
    return out


@dataclass(frozen=True)
class _SignalEvent:
    signal_id: str
    db_index: int
    session: str
    strategy: str
    ticker: str
    direction: str
    raw_direction: str
    event_key: str
    reference_close: float | None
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
    db_index: int
    cohort_id: str
    horizon: str
    size_profile: str
    session: str
    status: dict[str, Any]
    recommendations: tuple[dict[str, Any], ...]
    selected_signal_ids: frozenset[str]


def _extract_context_fields(
    context_json: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    candidate_ctx, journal_payload = _unpack_signal_context(context_json)
    c_dict = candidate_ctx if isinstance(candidate_ctx, dict) else {}
    j_dict = journal_payload if isinstance(journal_payload, dict) else {}
    sig_blob = c_dict.get("signal") if isinstance(c_dict.get("signal"), dict) else c_dict
    return dict(sig_blob), dict(j_dict)


def _extract_market_cap_from_context(
    sig_blob: Mapping[str, Any],
    journal_blob: Mapping[str, Any],
) -> float | None:
    meta = sig_blob.get("metadata") if isinstance(sig_blob.get("metadata"), Mapping) else {}
    j_meta = (
        journal_blob.get("metadata")
        if isinstance(journal_blob.get("metadata"), Mapping)
        else {}
    )
    for container in (sig_blob, meta, journal_blob, j_meta):
        for key in ("pre_session_market_cap", "market_cap", "marketCap"):
            val = _parse_pos_float(container.get(key))
            if val is not None:
                return val
    return None


def _extract_sector_from_context(
    sig_blob: Mapping[str, Any],
    journal_blob: Mapping[str, Any],
) -> str:
    meta = sig_blob.get("metadata") if isinstance(sig_blob.get("metadata"), Mapping) else {}
    j_meta = (
        journal_blob.get("metadata")
        if isinstance(journal_blob.get("metadata"), Mapping)
        else {}
    )
    for container in (sig_blob, meta, journal_blob, j_meta):
        raw = container.get("sector")
        if isinstance(raw, str) and raw.strip() and raw.strip().lower() != "unknown":
            return raw.strip().lower()
    return "unknown"


def _parse_cohort_id(cohort_id: str) -> tuple[str, str]:
    match = _COHORT_RE.fullmatch(cohort_id)
    if match:
        return match.group(1), match.group(2)
    return "unknown", "unknown"


def _noise_floor_95(std: float | None, n: int) -> float | None:
    if std is None or n < 2 or not math.isfinite(std):
        return None
    return float(1.96 * std / math.sqrt(n))


def _welch_ttest(a: Sequence[float], b: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    """Return ``(spread, t_stat, p_value)`` for ``mean(a) - mean(b)`` (conservative floor df)."""
    if len(a) < 2 or len(b) < 2:
        spread = (
            float(np.mean(a)) - float(np.mean(b)) if (len(a) >= 1 and len(b) >= 1) else None
        )
        return spread, None, None
    arr_a = np.asarray(a, dtype=float)
    arr_b = np.asarray(b, dtype=float)
    spread = float(np.mean(arr_a) - np.mean(arr_b))
    va = 0.0 if np.all(arr_a == arr_a[0]) else float(np.var(arr_a - arr_a[0], ddof=1))
    vb = 0.0 if np.all(arr_b == arr_b[0]) else float(np.var(arr_b - arr_b[0], ddof=1))
    na, nb = len(arr_a), len(arr_b)
    se2 = va / na + vb / nb
    if not math.isfinite(se2) or se2 <= 0.0:
        return spread, None, None
    t_stat = spread / math.sqrt(se2)
    denom = ((va / na) ** 2) / (na - 1) + ((vb / nb) ** 2) / (nb - 1)
    if denom <= 0.0 or not math.isfinite(denom):
        return spread, None, None
    df_int = max(1, int(math.floor((se2 * se2) / denom)))
    return spread, float(t_stat), student_t_two_sided_p(t_stat, df_int)


def _unavailable_summary(
    *,
    decision_threshold: float,
    limiter: str,
    status: str = "unavailable",
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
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
    }
    row.update(extra)
    return row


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
            decision_threshold=decision_threshold,
            limiter=empty_limiter,
            status="insufficient_data",
        )
    tt = ttest_1samp(values, popmean=0.0)
    ci = bootstrap_ci(values, n_resamples=n_resamples, seed=seed)
    median = float(np.median(values))
    hit_rate = float(sum(1 for v in values if v > 0.0) / n)
    nf = _noise_floor_95(tt.std, n)
    if n < 2:
        status = "insufficient_data"
        limiter = "n_lt_2"
    elif tt.t_stat is None:
        status = "degenerate_variance"
        limiter = "zero_sample_variance"
    else:
        status = "ok"
        limiter = "none"
    return {
        "status": status,
        "n": n,
        "spread": tt.mean,
        "mean": tt.mean,
        "median": median,
        "std": tt.std,
        "hit_rate": hit_rate,
        "t_stat": tt.t_stat,
        "p_value": tt.p_value,
        "bootstrap_ci": {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error},
        "decision_threshold": decision_threshold,
        "noise_floor": nf,
        "limiter": limiter,
    }


def _load_readonly_corpus(
    db_paths: Sequence[str | Path],
    hist_mcap: Mapping[tuple[str, str], float],
    external_prices: Mapping[str, Mapping[str, float]] | None,
) -> dict[str, Any]:
    db_meta: list[dict[str, Any]] = []
    signals_by_id: dict[str, _SignalEvent] = {}
    duplicate_signal_count = 0
    closes: dict[str, dict[str, float]] = defaultdict(dict)
    opens: dict[str, dict[str, float]] = defaultdict(dict)
    regimes: dict[str, dict[str, Any]] = {}
    committee_records: list[_CommitteeRecord] = []
    ticker_context_meta: dict[tuple[str, str], tuple[str, str]] = {}

    for db_idx, raw_path in enumerate(db_paths):
        path = Path(raw_path)
        with GenerationDB.open_readonly(path) as db:
            schema_ver = db.schema_version()
            with db.connect(readonly=True) as conn:
                sig_rows = conn.execute(
                    """SELECT s.signal_id, s.event_key, s.strategy, s.ticker, s.direction,
                              s.reference_session, s.reference_close, c.payload_json AS context_json
                       FROM signals s
                       LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id
                       ORDER BY s.reference_session, s.signal_id"""
                ).fetchall()
                mark_rows = conn.execute(
                    "SELECT ticker, session, open, close FROM marks ORDER BY ticker, session"
                ).fetchall()
                bench_rows = conn.execute(
                    """SELECT symbol, session, close FROM benchmark_observations
                       WHERE valid = 1 ORDER BY symbol, session"""
                ).fetchall()
                regime_rows = conn.execute(
                    "SELECT session, payload_json FROM regime_snapshots ORDER BY session"
                ).fetchall()
                comm_rows = conn.execute(
                    """SELECT cohort_id, session, epoch_id, policy_id, payload_json, payload_sha256
                       FROM committee_decisions
                       ORDER BY session, cohort_id"""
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

        for row in mark_rows:
            tkr = str(row["ticker"]).strip().upper()
            sess = str(row["session"]).strip()
            c_val = _parse_pos_float(row["close"])
            if tkr and sess and c_val is not None:
                closes[tkr][sess] = c_val
            o_val = _parse_pos_float(row["open"])
            if tkr and sess and o_val is not None:
                opens[tkr][sess] = o_val

        for row in bench_rows:
            sym = str(row["symbol"]).strip().upper()
            sess = str(row["session"]).strip()
            c_val = _parse_pos_float(row["close"])
            if sym and sess and c_val is not None and sess not in closes[sym]:
                closes[sym][sess] = c_val

        for row in regime_rows:
            sess = str(row["session"]).strip()
            if sess and row["payload_json"]:
                parsed = json.loads(row["payload_json"])
                if isinstance(parsed, dict):
                    regimes[sess] = parsed

        for row in sig_rows:
            sig_id = str(row["signal_id"])
            if sig_id in signals_by_id:
                duplicate_signal_count += 1
                continue
            sig_blob, journal_blob = _extract_context_fields(row["context_json"])
            tkr = str(row["ticker"]).strip().upper()
            sess = str(row["reference_session"]).strip()
            direction = str(row["direction"]).strip().lower()
            meta = (
                dict(sig_blob["metadata"])
                if isinstance(sig_blob.get("metadata"), Mapping)
                else {}
            )
            raw_dir = str(meta.get("raw_direction") or direction).strip().lower()
            if raw_dir not in {"long", "short"}:
                raw_dir = direction
            ctx_mcap = _extract_market_cap_from_context(sig_blob, journal_blob)
            if ctx_mcap is not None:
                mcap = ctx_mcap
                mcap_src = "signal_context"
            elif (tkr, sess) in hist_mcap:
                mcap = hist_mcap[(tkr, sess)]
                mcap_src = "historical_mapping"
            else:
                mcap = None
                mcap_src = "missing"
            cap_tier = classify_cap_tier(mcap)
            sector = _extract_sector_from_context(sig_blob, journal_blob)
            ticker_context_meta[(tkr, sess)] = (cap_tier, sector)

            score = _parse_finite_float(sig_blob.get("score"))
            if score is None:
                score = _parse_finite_float(journal_blob.get("score")) or 0.0
            raw_score = _parse_finite_float(sig_blob.get("raw_signal_score"))
            if raw_score is None:
                raw_score = score
            confidence = _parse_finite_float(sig_blob.get("confidence")) or score
            llm_conv = _parse_finite_float(sig_blob.get("llm_conviction"))
            if llm_conv is None and isinstance(meta.get("llm_analysis"), Mapping):
                la = meta["llm_analysis"]
                llm_conv = _parse_finite_float(la.get("conviction", la.get("score")))
            journal_only = bool(sig_blob.get("journal_only", False))
            st_tags = tuple(
                str(t) for t in sig_blob.get("strategy_tags", ()) if isinstance(t, str) and t
            )
            rk_tags = tuple(
                str(t) for t in sig_blob.get("risk_tags", ()) if isinstance(t, str) and t
            )

            signals_by_id[sig_id] = _SignalEvent(
                signal_id=sig_id,
                db_index=db_idx,
                session=sess,
                strategy=str(row["strategy"]).strip(),
                ticker=tkr,
                direction=direction,
                raw_direction=raw_dir,
                event_key=str(row["event_key"] or ""),
                reference_close=_parse_pos_float(row["reference_close"]),
                score=float(score),
                raw_signal_score=float(raw_score),
                confidence=float(confidence),
                llm_conviction=llm_conv,
                journal_only=journal_only,
                sector=sector,
                market_cap=mcap,
                market_cap_source=mcap_src,
                cap_tier=cap_tier,
                strategy_tags=st_tags,
                risk_tags=rk_tags,
                metadata=meta,
            )

        for row in comm_rows:
            payload_json = str(row["payload_json"])
            expected_sha = str(row["payload_sha256"] or "")
            if expected_sha:
                actual_sha = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
                if actual_sha != expected_sha:
                    raise ValueError(
                        f"committee_decisions digest mismatch in {path} for "
                        f"{row['cohort_id']}/{row['session']}"
                    )
            payload = json.loads(payload_json)
            if not isinstance(payload, dict):
                continue
            status = payload.get("status") if isinstance(payload.get("status"), dict) else {}
            recs_raw = payload.get("recommendations")
            recs = tuple(r for r in recs_raw if isinstance(r, dict)) if isinstance(recs_raw, list) else ()
            sel_ids_raw = status.get("selected_signal_ids")
            sel_ids = (
                frozenset(str(x) for x in sel_ids_raw)
                if isinstance(sel_ids_raw, list)
                else frozenset()
            )
            cohort_id = str(row["cohort_id"])
            horizon, size_prof = _parse_cohort_id(cohort_id)
            committee_records.append(
                _CommitteeRecord(
                    db_index=db_idx,
                    cohort_id=cohort_id,
                    horizon=horizon,
                    size_profile=size_prof,
                    session=str(row["session"]).strip(),
                    status=status,
                    recommendations=recs,
                    selected_signal_ids=sel_ids,
                )
            )

    if external_prices:
        for raw_tkr, series in external_prices.items():
            tkr = str(raw_tkr).strip().upper()
            for raw_sess, raw_px in series.items():
                sess = _normalize_date_str(raw_sess)
                px = _parse_pos_float(raw_px)
                if tkr and px is not None and sess not in closes[tkr]:
                    closes[tkr][sess] = px

    signals = sorted(signals_by_id.values(), key=lambda e: (e.session, e.signal_id))
    return {
        "db_meta": db_meta,
        "signals": signals,
        "duplicate_signal_count": duplicate_signal_count,
        "closes": closes,
        "opens": opens,
        "regimes": regimes,
        "committee_records": committee_records,
        "ticker_context_meta": ticker_context_meta,
    }


def _build_return_series(
    closes: Mapping[str, Mapping[str, float]],
    market_symbol: str,
) -> tuple[tuple[str, ...], dict[str, int], dict[str, dict[str, float]]]:
    all_sessions = sorted({s for series in closes.values() for s in series})
    if market_symbol in closes and len(closes[market_symbol]) >= 2:
        calendar = tuple(sorted(set(all_sessions) | set(closes[market_symbol].keys())))
    else:
        calendar = tuple(all_sessions)
    sess_idx = {s: i for i, s in enumerate(calendar)}

    returns: dict[str, dict[str, float]] = {}
    for tkr, series in closes.items():
        tkr_ret: dict[str, float] = {}
        ordered = sorted(series.keys())
        for prev_s, cur_s in zip(ordered, ordered[1:]):
            if sess_idx[cur_s] != sess_idx[prev_s] + 1:
                continue
            prev_px = series[prev_s]
            cur_px = series[cur_s]
            if prev_px > 0.0 and cur_px > 0.0:
                ret = (cur_px - prev_px) / prev_px
                if math.isfinite(ret):
                    tkr_ret[cur_s] = ret
        if tkr_ret:
            returns[tkr] = tkr_ret
    return calendar, sess_idx, returns


def _compute_car_for_model(
    *,
    ticker: str,
    t0: int,
    horizon: int,
    est_window: int,
    est_gap: int,
    min_est_obs: int,
    calendar: tuple[str, ...],
    returns: Mapping[str, Mapping[str, float]],
    factor_getter: Any,
    excess_getter: Any = None,
    model_cache: dict[tuple[Any, ...], OlsFactorModel | str] | None = None,
    cache_key: tuple[Any, ...] | None = None,
) -> tuple[float | None, str]:
    """Compute unsigned causal CAR over ``[t0 + 1, t0 + horizon]`` from ``[t0 - est_window, t0 - est_gap]``."""
    tkr_ret = returns.get(ticker)
    if not tkr_ret:
        return None, "missing_ticker_returns"
    est_start = t0 - est_window
    est_end = t0 - est_gap
    if est_start < 0 or est_end < est_start:
        return None, "insufficient_estimation_obs"
    if t0 + horizon >= len(calendar):
        return None, "insufficient_event_obs"

    model: OlsFactorModel | None = None
    if model_cache is not None and cache_key is not None and cache_key in model_cache:
        cached = model_cache[cache_key]
        if isinstance(cached, str):
            return None, cached
        model = cached
    else:
        y_est: list[float] = []
        x_est: list[list[float]] = []
        for idx in range(est_start, est_end + 1):
            sess = calendar[idx]
            r_i = tkr_ret.get(sess)
            f_vec = factor_getter(sess)
            if r_i is None or f_vec is None:
                continue
            rf = excess_getter(sess) if excess_getter is not None else 0.0
            if rf is None:
                continue
            y_est.append(r_i - rf)
            x_est.append(f_vec)
        if len(y_est) < min_est_obs:
            if model_cache is not None and cache_key is not None:
                model_cache[cache_key] = "insufficient_estimation_obs"
            return None, "insufficient_estimation_obs"
        try:
            model = fit_ols_factor_model(y_est, x_est)
        except ValueError:
            if model_cache is not None and cache_key is not None:
                model_cache[cache_key] = "rank_deficient"
            return None, "rank_deficient"
        if model_cache is not None and cache_key is not None:
            model_cache[cache_key] = model

    y_evt: list[float] = []
    x_evt: list[list[float]] = []
    for idx in range(t0 + 1, t0 + horizon + 1):
        sess = calendar[idx]
        r_i = tkr_ret.get(sess)
        f_vec = factor_getter(sess)
        if r_i is None or f_vec is None:
            return None, "insufficient_event_obs"
        rf = excess_getter(sess) if excess_getter is not None else 0.0
        if rf is None:
            return None, "insufficient_event_obs"
        y_evt.append(r_i - rf)
        x_evt.append(f_vec)

    ar = compute_abnormal_returns(y_evt, x_evt, model)
    return sum_car(ar), "ok"


def _apply_bh_to_rows(rows: list[dict[str, Any]], alpha: float = 0.05) -> None:
    indexed = [
        (i, float(r["p_value"]))
        for i, r in enumerate(rows)
        if r.get("p_value") is not None
    ]
    for r in rows:
        r["q_value"] = None
        r["bh_rejected"] = None
    if not indexed:
        return
    bh = benjamini_hochberg([p for _, p in indexed], alpha=alpha)
    for pos, (row_idx, _) in enumerate(indexed):
        rows[row_idx]["q_value"] = bh.q_values[pos]
        rows[row_idx]["bh_rejected"] = bh.rejected[pos]


def _signal_is_selected(sig: _SignalEvent, rec: _CommitteeRecord) -> bool:
    if sig.signal_id in rec.selected_signal_ids:
        return True
    for item in rec.recommendations:
        if (
            str(item.get("ticker", "")).strip().upper() == sig.ticker
            and str(item.get("direction", "")).strip().lower() == sig.direction
        ):
            contribs = item.get("contributing_strategies")
            if not contribs or sig.strategy in contribs:
                return True
    return False


def _canonical_session_recs(
    committee_records: Sequence[_CommitteeRecord],
    rule_replay_recs: Mapping[str, list[TradeRecommendation]],
) -> tuple[dict[str, list[TradeRecommendation]], str]:
    """Select one canonical ranked recommendation list per session for budget sweep."""
    size_rank = {"100k": 4, "50k": 3, "10k": 2, "5k": 1}
    by_session: dict[str, list[_CommitteeRecord]] = defaultdict(list)
    for rec in committee_records:
        if rec.recommendations:
            by_session[rec.session].append(rec)

    if by_session:
        out: dict[str, list[TradeRecommendation]] = {}
        for sess in sorted(by_session):
            best = max(
                by_session[sess],
                key=lambda r: (
                    size_rank.get(r.size_profile, 0),
                    len(r.recommendations),
                    r.cohort_id,
                ),
            )
            parsed: list[TradeRecommendation] = []
            for item in best.recommendations:
                tkr = str(item.get("ticker", "")).strip().upper()
                direction = str(item.get("direction", "")).strip().lower()
                if not tkr or direction not in {"long", "short"}:
                    continue
                conf = _parse_finite_float(item.get("confidence")) or 0.5
                contribs = item.get("contributing_strategies") or []
                parsed.append(
                    TradeRecommendation(
                        ticker=tkr,
                        direction=direction,
                        position_size_pct=0.0,
                        confidence=max(0.0, min(1.0, conf)),
                        rationale=str(item.get("rationale", "")),
                        contributing_strategies=[str(c) for c in contribs],
                        event_key=str(item.get("event_key", f"{sess}:{tkr}:{direction}")),
                        strategy_tags=tuple(
                            str(t) for t in (item.get("strategy_tags") or contribs)
                        ),
                        risk_tags=tuple(str(t) for t in (item.get("risk_tags") or ())),
                        journal_only=bool(item.get("journal_only", False)),
                    )
                )
            if parsed:
                out[sess] = parsed
        if out:
            return out, "recorded_committee_decisions"

    fallback = {s: list(recs) for s, recs in rule_replay_recs.items() if recs}
    return fallback, "rule_replay_fallback"


def _trailing_annualized_vol(
    ticker: str,
    t0: int,
    calendar: tuple[str, ...],
    returns: Mapping[str, Mapping[str, float]],
    lookback: int,
    floor: float,
) -> float:
    tkr_ret = returns.get(ticker, {})
    vals = [
        tkr_ret[calendar[i]]
        for i in range(max(0, t0 - lookback + 1), t0 + 1)
        if calendar[i] in tkr_ret
    ]
    if len(vals) < 2:
        return floor
    vol = float(np.std(vals, ddof=1) * math.sqrt(252.0))
    return max(floor, vol) if math.isfinite(vol) else floor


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
    norm_horizons = tuple(int(h) for h in horizons)
    if not norm_horizons or any(h < 1 for h in norm_horizons):
        raise ValueError(f"horizons must contain positive integers, got {horizons!r}")
    if est_gap < 1 or est_window <= est_gap:
        raise ValueError(
            f"causal estimation requires est_window > est_gap >= 1, got ({est_window}, {est_gap})"
        )
    if min_est_obs < 3:
        raise ValueError(f"min_est_obs must be >= 3, got {min_est_obs}")
    if null_draws < 1:
        raise ValueError(f"null_draws must be >= 1, got {null_draws}")
    if not math.isfinite(slippage_bps) or slippage_bps < 0.0:
        raise ValueError(f"slippage_bps must be finite and >= 0, got {slippage_bps}")
    if not math.isfinite(max_open_chase_pct) or not (0.0 < max_open_chase_pct <= 0.50):
        raise ValueError(
            f"max_open_chase_pct must lie in (0, 0.50], got {max_open_chase_pct}"
        )
    norm_budgets = tuple(str(b) for b in budgets)
    unknown_budgets = [b for b in norm_budgets if b not in SIZE_PROFILES]
    if unknown_budgets:
        raise ValueError(f"unknown budget profile(s): {unknown_budgets}")

    thresholds = dict(DEFAULT_DECISION_THRESHOLDS)
    if decision_thresholds:
        for k, v in decision_thresholds.items():
            num = _parse_finite_float(v)
            if num is None:
                raise ValueError(f"non-finite decision threshold for {k!r}")
            thresholds[str(k)] = num

    mkt_sym = str(market_symbol).strip().upper()
    norm_sector_etf = {
        str(k).strip().lower(): str(v).strip().upper()
        for k, v in (sector_etf_map or {}).items()
        if str(k).strip() and str(v).strip()
    }
    ff_table: dict[str, dict[str, float]] | None = None
    ff_cols: tuple[str, ...] = ()
    if daily_ff_factors is not None:
        ff_table, ff_cols = load_daily_ff_factors(
            daily_ff_factors, values_in_percent=ff_values_in_percent
        )

    hist_mcap = _normalize_historical_market_caps(historical_market_caps)
    corpus = _load_readonly_corpus(db_paths, hist_mcap, external_prices)
    signals: list[_SignalEvent] = corpus["signals"]
    closes: dict[str, dict[str, float]] = corpus["closes"]
    opens: dict[str, dict[str, float]] = corpus["opens"]
    regimes: dict[str, dict[str, Any]] = corpus["regimes"]
    committee_records: list[_CommitteeRecord] = corpus["committee_records"]
    ticker_context_meta: dict[tuple[str, str], tuple[str, str]] = corpus["ticker_context_meta"]

    calendar, sess_idx, returns = _build_return_series(closes, mkt_sym)
    mkt_ret = returns.get(mkt_sym, {})
    directional_signals = [s for s in signals if s.direction in {"long", "short"}]

    # ------------------------------------------------------------------
    # 1. Causal CAR (market, optional sector ETF, optional daily FF3/FF5)
    # ------------------------------------------------------------------
    mkt_model_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}
    sector_model_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}
    ff_model_cache: dict[tuple[Any, ...], OlsFactorModel | str] = {}

    market_signed_cars: dict[int, dict[str, float]] = {h: {} for h in norm_horizons}
    car_models: dict[str, dict[str, Any]] = {"market": {}, "sector_etf": {}, "fama_french": {}}
    bh_car_rows: list[dict[str, Any]] = []

    def _mkt_getter(sess: str) -> list[float] | None:
        val = mkt_ret.get(sess)
        return None if val is None else [val]

    for h in norm_horizons:
        h_key = str(h)
        # Market model (SPY)
        mkt_vals: list[float] = []
        mkt_skips: dict[str, int] = defaultdict(int)
        if not mkt_ret:
            mkt_summary = _unavailable_summary(
                decision_threshold=thresholds["causal_car"],
                limiter=f"missing_market_symbol_{mkt_sym}",
                skipped={"missing_market_symbol": len(directional_signals)},
            )
        else:
            for sig in directional_signals:
                t0 = sess_idx.get(sig.session)
                if t0 is None:
                    mkt_skips["missing_session"] += 1
                    continue
                raw_car, reason = _compute_car_for_model(
                    ticker=sig.ticker,
                    t0=t0,
                    horizon=h,
                    est_window=est_window,
                    est_gap=est_gap,
                    min_est_obs=min_est_obs,
                    calendar=calendar,
                    returns=returns,
                    factor_getter=_mkt_getter,
                    model_cache=mkt_model_cache,
                    cache_key=("mkt", sig.ticker, t0),
                )
                if raw_car is None:
                    mkt_skips[reason] += 1
                    continue
                signed = raw_car if sig.direction == "long" else -raw_car
                market_signed_cars[h][sig.signal_id] = signed
                mkt_vals.append(signed)
            mkt_summary = _summarize_values(
                mkt_vals,
                decision_threshold=thresholds["causal_car"],
                seed=seed + h,
                n_resamples=null_draws,
            )
            mkt_summary["skipped"] = dict(sorted(mkt_skips.items()))
        car_models["market"][h_key] = mkt_summary
        bh_car_rows.append(mkt_summary)

        # Sector ETF 2-factor model ([market, sector_etf])
        if not norm_sector_etf or not mkt_ret:
            sec_summary = _unavailable_summary(
                decision_threshold=thresholds["causal_car"],
                limiter="sector_etf_map_not_provided"
                if not norm_sector_etf
                else f"missing_market_symbol_{mkt_sym}",
                skipped={},
            )
        else:
            sec_vals: list[float] = []
            sec_skips: dict[str, int] = defaultdict(int)
            for sig in directional_signals:
                etf = norm_sector_etf.get(sig.sector)
                if not etf or etf == mkt_sym or etf not in returns:
                    sec_skips["missing_sector_etf"] += 1
                    continue
                t0 = sess_idx.get(sig.session)
                if t0 is None:
                    sec_skips["missing_session"] += 1
                    continue
                etf_ret = returns[etf]

                def _sec_getter(sess: str, _etf_ret: Mapping[str, float] = etf_ret) -> list[float] | None:
                    rm = mkt_ret.get(sess)
                    rs = _etf_ret.get(sess)
                    return None if (rm is None or rs is None) else [rm, rs]

                raw_car, reason = _compute_car_for_model(
                    ticker=sig.ticker,
                    t0=t0,
                    horizon=h,
                    est_window=est_window,
                    est_gap=est_gap,
                    min_est_obs=min_est_obs,
                    calendar=calendar,
                    returns=returns,
                    factor_getter=_sec_getter,
                    model_cache=sector_model_cache,
                    cache_key=("sec", sig.ticker, etf, t0),
                )
                if raw_car is None:
                    sec_skips[reason] += 1
                    continue
                sec_vals.append(raw_car if sig.direction == "long" else -raw_car)
            sec_summary = _summarize_values(
                sec_vals,
                decision_threshold=thresholds["causal_car"],
                seed=seed + 100 + h,
                n_resamples=null_draws,
                empty_limiter="sector_etf_history_unavailable",
            )
            sec_summary["skipped"] = dict(sorted(sec_skips.items()))
        car_models["sector_etf"][h_key] = sec_summary
        bh_car_rows.append(sec_summary)

        # Daily Fama-French FF3/FF5 factor model (never mixes monthly Ken French factors!)
        if ff_table is None:
            ff_summary = _unavailable_summary(
                decision_threshold=thresholds["causal_car"],
                limiter="daily_ff_factors_not_provided",
                factor_set=None,
                skipped={},
            )
        else:
            ff_vals: list[float] = []
            ff_skips: dict[str, int] = defaultdict(int)

            def _ff_getter(sess: str) -> list[float] | None:
                row = ff_table.get(sess)
                return None if row is None else [row[c] for c in ff_cols]

            def _rf_getter(sess: str) -> float | None:
                row = ff_table.get(sess)
                return None if row is None else row.get("rf", 0.0)

            for sig in directional_signals:
                t0 = sess_idx.get(sig.session)
                if t0 is None:
                    ff_skips["missing_session"] += 1
                    continue
                raw_car, reason = _compute_car_for_model(
                    ticker=sig.ticker,
                    t0=t0,
                    horizon=h,
                    est_window=est_window,
                    est_gap=est_gap,
                    min_est_obs=min_est_obs,
                    calendar=calendar,
                    returns=returns,
                    factor_getter=_ff_getter,
                    excess_getter=_rf_getter,
                    model_cache=ff_model_cache,
                    cache_key=("ff", sig.ticker, t0),
                )
                if raw_car is None:
                    ff_skips[reason] += 1
                    continue
                ff_vals.append(raw_car if sig.direction == "long" else -raw_car)
            ff_summary = _summarize_values(
                ff_vals,
                decision_threshold=thresholds["causal_car"],
                seed=seed + 200 + h,
                n_resamples=null_draws,
                empty_limiter="insufficient_daily_ff_overlap",
            )
            ff_summary["factor_set"] = "ff5" if len(ff_cols) == 5 else "ff3"
            ff_summary["skipped"] = dict(sorted(ff_skips.items()))
        car_models["fama_french"][h_key] = ff_summary
        bh_car_rows.append(ff_summary)

    _apply_bh_to_rows(bh_car_rows)
    primary_h = norm_horizons[0]
    primary_car = car_models["market"][str(primary_h)]
    causal_car_section = {
        "status": primary_car["status"],
        "n": primary_car["n"],
        "spread": primary_car["spread"],
        "decision_threshold": thresholds["causal_car"],
        "noise_floor": primary_car["noise_floor"],
        "limiter": primary_car["limiter"],
        "primary_horizon": primary_h,
        "estimation_window": [-est_window, -est_gap],
        "event_entry": "T+1",
        "market_symbol": mkt_sym,
        "models": car_models,
    }

    # ------------------------------------------------------------------
    # 2. Stratified Matched Random Null (1,000 draws)
    # ------------------------------------------------------------------
    signal_sessions = sorted({s.session for s in directional_signals if s.session in sess_idx})
    peer_tickers = sorted(t for t in returns if t != mkt_sym)
    null_by_horizon: dict[str, Any] = {}
    for h in norm_horizons:
        evt_rows: list[dict[str, Any]] = []
        for sig in directional_signals:
            car_val = market_signed_cars[h].get(sig.signal_id)
            if car_val is None:
                continue
            evt_rows.append(
                {
                    "session": sig.session,
                    "cap_tier": sig.cap_tier,
                    "sector": sig.sector,
                    "direction": sig.direction,
                    "ticker": sig.ticker,
                    "value": car_val,
                }
            )
        peer_rows: list[dict[str, Any]] = []
        if evt_rows and mkt_ret:
            needed_dirs_by_session: dict[str, set[str]] = defaultdict(set)
            for e in evt_rows:
                needed_dirs_by_session[e["session"]].add(e["direction"])
            for sess in signal_sessions:
                dirs = needed_dirs_by_session.get(sess)
                if not dirs:
                    continue
                t0 = sess_idx[sess]
                for tkr in peer_tickers:
                    raw_car, _ = _compute_car_for_model(
                        ticker=tkr,
                        t0=t0,
                        horizon=h,
                        est_window=est_window,
                        est_gap=est_gap,
                        min_est_obs=min_est_obs,
                        calendar=calendar,
                        returns=returns,
                        factor_getter=_mkt_getter,
                        model_cache=mkt_model_cache,
                        cache_key=("mkt", tkr, t0),
                    )
                    if raw_car is None:
                        continue
                    if (tkr, sess) in ticker_context_meta:
                        p_cap, p_sec = ticker_context_meta[(tkr, sess)]
                    elif (tkr, sess) in hist_mcap:
                        p_cap, p_sec = classify_cap_tier(hist_mcap[(tkr, sess)]), "unknown"
                    else:
                        p_cap, p_sec = "etf_or_unknown", "unknown"
                    for d in sorted(dirs):
                        peer_rows.append(
                            {
                                "session": sess,
                                "cap_tier": p_cap,
                                "sector": p_sec,
                                "direction": d,
                                "ticker": tkr,
                                "value": raw_car if d == "long" else -raw_car,
                            }
                        )
        null_res = matched_random_null(
            evt_rows, peer_rows, n_draws=null_draws, seed=seed + 300 + h
        )
        entry = null_res.to_dict()
        entry["n"] = null_res.n_events_matched
        entry["decision_threshold"] = thresholds["matched_random_null"]
        entry["noise_floor"] = (
            float(1.96 * null_res.null_std) if null_res.null_std is not None else None
        )
        null_by_horizon[str(h)] = entry

    primary_null = null_by_horizon[str(primary_h)]
    matched_null_section = {
        "status": primary_null["status"],
        "n": primary_null["n"],
        "spread": primary_null["spread"],
        "decision_threshold": thresholds["matched_random_null"],
        "noise_floor": primary_null["noise_floor"],
        "limiter": primary_null["limiter"],
        "primary_horizon": primary_h,
        "by_horizon": null_by_horizon,
    }

    # ------------------------------------------------------------------
    # 3. Track 1 Breakdown: per-feeder, co-occurrence (k=0, k=5), cap tier
    # ------------------------------------------------------------------
    by_feeder_h: dict[str, dict[str, Any]] = {}
    co_occurrence_h: dict[str, dict[str, Any]] = {}
    by_cap_tier_h: dict[str, dict[str, Any]] = {}

    # Pre-index causal feeder presence by (ticker, direction) -> [(t_idx, strategy)]
    td_history: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for sig in directional_signals:
        t0 = sess_idx.get(sig.session)
        if t0 is not None:
            td_history[(sig.ticker, sig.direction)].append((t0, sig.strategy))

    mcap_source_counts: dict[str, int] = defaultdict(int)
    for sig in directional_signals:
        mcap_source_counts[sig.market_cap_source] += 1

    all_strategies = sorted({s.strategy for s in directional_signals})
    for h in norm_horizons:
        h_key = str(h)
        h_cars = market_signed_cars[h]

        feeder_map: dict[str, Any] = {}
        feeder_rows: list[dict[str, Any]] = []
        for strat in all_strategies:
            strat_sigs = [s for s in directional_signals if s.strategy == strat]
            vals = [h_cars[s.signal_id] for s in strat_sigs if s.signal_id in h_cars]
            row = _summarize_values(
                vals,
                decision_threshold=thresholds["track1_breakdown"],
                seed=seed + 400 + h,
                n_resamples=null_draws,
            )
            row["n_signals"] = len(strat_sigs)
            feeder_map[strat] = row
            feeder_rows.append(row)
        _apply_bh_to_rows(feeder_rows)
        by_feeder_h[h_key] = feeder_map

        # Deduplicate to unique (session, ticker, direction) event units for co-occurrence.
        unit_car: dict[tuple[str, str, str], float] = {}
        unit_same_day: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for sig in directional_signals:
            key = (sig.session, sig.ticker, sig.direction)
            unit_same_day[key].add(sig.strategy)
            if sig.signal_id in h_cars and key not in unit_car:
                unit_car[key] = h_cars[sig.signal_id]

        co_for_h: dict[str, Any] = {}
        for k_val in (0, 5):
            single_vals: list[float] = []
            multi_vals: list[float] = []
            for key, car_val in sorted(unit_car.items()):
                sess, tkr, direction = key
                if k_val == 0:
                    feeders = unit_same_day[key]
                else:
                    t0 = sess_idx[sess]
                    # Strictly causal trailing [t0 - k, t0] window — never looks forward.
                    feeders = {
                        st
                        for t_prev, st in td_history[(tkr, direction)]
                        if t0 - k_val <= t_prev <= t0
                    }
                if len(feeders) >= 2:
                    multi_vals.append(car_val)
                else:
                    single_vals.append(car_val)
            spread, t_stat, p_val = _welch_ttest(multi_vals, single_vals)
            se_diff = (
                math.sqrt(
                    float(np.var(multi_vals, ddof=1)) / len(multi_vals)
                    + float(np.var(single_vals, ddof=1)) / len(single_vals)
                )
                if len(multi_vals) >= 2 and len(single_vals) >= 2
                else None
            )
            nf = float(1.96 * se_diff) if se_diff is not None and math.isfinite(se_diff) else None
            if len(multi_vals) >= 2 and len(single_vals) >= 2 and t_stat is not None:
                c_status, c_limiter = "ok", "none"
            else:
                c_status = "insufficient_data"
                c_limiter = (
                    f"single_n={len(single_vals)},multi_n={len(multi_vals)}"
                )
            co_for_h[f"k{k_val}"] = {
                "status": c_status,
                "window": "same_session" if k_val == 0 else f"trailing_[t-{k_val},t]",
                "n": len(single_vals) + len(multi_vals),
                "single_feeder": {
                    "n": len(single_vals),
                    "mean": float(np.mean(single_vals)) if single_vals else None,
                    "std": float(np.std(single_vals, ddof=1)) if len(single_vals) >= 2 else None,
                },
                "multi_feeder": {
                    "n": len(multi_vals),
                    "mean": float(np.mean(multi_vals)) if multi_vals else None,
                    "std": float(np.std(multi_vals, ddof=1)) if len(multi_vals) >= 2 else None,
                },
                "spread": spread,
                "t_stat": t_stat,
                "p_value": p_val,
                "decision_threshold": thresholds["co_occurrence"],
                "noise_floor": nf,
                "limiter": c_limiter,
            }
        co_occurrence_h[h_key] = co_for_h

        tier_map: dict[str, Any] = {}
        tier_rows: list[dict[str, Any]] = []
        for tier in CAP_TIERS:
            t_sigs = [s for s in directional_signals if s.cap_tier == tier]
            vals = [h_cars[s.signal_id] for s in t_sigs if s.signal_id in h_cars]
            row = _summarize_values(
                vals,
                decision_threshold=thresholds["track1_breakdown"],
                seed=seed + 500 + h,
                n_resamples=null_draws,
                empty_limiter=f"no_evaluated_events_in_{tier}",
            )
            row["n_signals"] = len(t_sigs)
            tier_map[tier] = row
            tier_rows.append(row)
        _apply_bh_to_rows(tier_rows)
        by_cap_tier_h[h_key] = tier_map

    primary_co_k0 = co_occurrence_h[str(primary_h)]["k0"]
    track1_section = {
        "status": "ok" if primary_car["n"] >= 2 else primary_car["status"],
        "n": primary_car["n"],
        "spread": primary_co_k0["spread"],
        "decision_threshold": thresholds["track1_breakdown"],
        "noise_floor": primary_co_k0["noise_floor"],
        "limiter": primary_co_k0["limiter"]
        if primary_car["n"] >= 2
        else primary_car["limiter"],
        "primary_horizon": primary_h,
        "by_feeder": by_feeder_h,
        "co_occurrence": co_occurrence_h,
        "by_cap_tier": by_cap_tier_h,
        "market_cap_coverage": {
            "known_count": sum(1 for s in directional_signals if s.market_cap is not None),
            "unknown_count": sum(1 for s in directional_signals if s.market_cap is None),
            "source_breakdown": dict(sorted(mcap_source_counts.items())),
        },
    }

    # ------------------------------------------------------------------
    # 4. PM Selection Spread (selected - rejected, incl. paired same-session)
    # ------------------------------------------------------------------
    signals_by_session: dict[str, list[_SignalEvent]] = defaultdict(list)
    for sig in directional_signals:
        if not sig.journal_only:
            signals_by_session[sig.session].append(sig)

    decisions_by_session: dict[str, list[_CommitteeRecord]] = defaultdict(list)
    for rec in committee_records:
        decisions_by_session[rec.session].append(rec)

    pm_by_horizon: dict[str, Any] = {}
    for h in norm_horizons:
        h_cars = market_signed_cars[h]
        selected_vals: list[float] = []
        rejected_vals: list[float] = []
        paired_diffs: list[float] = []
        paired_sessions: list[str] = []

        for sess in sorted(decisions_by_session):
            sess_sigs = signals_by_session.get(sess, [])
            if not sess_sigs:
                continue
            sess_recs = decisions_by_session[sess]
            s_sel: list[float] = []
            s_rej: list[float] = []
            for sig in sess_sigs:
                car_val = h_cars.get(sig.signal_id)
                if car_val is None:
                    continue
                if any(_signal_is_selected(sig, rec) for rec in sess_recs):
                    s_sel.append(car_val)
                    selected_vals.append(car_val)
                else:
                    s_rej.append(car_val)
                    rejected_vals.append(car_val)
            if s_sel and s_rej:
                paired_diffs.append(float(np.mean(s_sel) - np.mean(s_rej)))
                paired_sessions.append(sess)

        unpaired_spread, u_t, u_p = _welch_ttest(selected_vals, rejected_vals)
        if not committee_records:
            pm_entry = {
                "status": "unavailable",
                "n": 0,
                "n_paired_sessions": 0,
                "spread": None,
                "paired_spread": None,
                "unpaired_spread": None,
                "selected": {"n": 0, "mean": None, "std": None},
                "rejected": {"n": 0, "mean": None, "std": None},
                "t_stat": None,
                "p_value": None,
                "unpaired_t_stat": None,
                "unpaired_p_value": None,
                "bootstrap_ci": None,
                "decision_threshold": thresholds["pm_selection_spread"],
                "noise_floor": None,
                "limiter": "no_committee_decisions_recorded",
            }
        else:
            p_tt = ttest_1samp(paired_diffs, popmean=0.0)
            p_ci = (
                bootstrap_ci(paired_diffs, n_resamples=null_draws, seed=seed + 600 + h)
                if paired_diffs
                else None
            )
            nf = _noise_floor_95(p_tt.std, p_tt.n)
            if p_tt.n >= 2 and p_tt.t_stat is not None:
                pm_status, pm_limiter = "ok", "none"
            elif p_tt.n == 1:
                pm_status, pm_limiter = "insufficient_data", "only_1_paired_session"
            elif selected_vals or rejected_vals:
                pm_status, pm_limiter = "insufficient_data", "no_same_session_selected_and_rejected_pairs"
            else:
                pm_status, pm_limiter = "insufficient_data", "no_evaluated_committee_signals"
            pm_entry = {
                "status": pm_status,
                "n": p_tt.n,
                "n_paired_sessions": len(paired_sessions),
                "spread": p_tt.mean,
                "paired_spread": p_tt.mean,
                "unpaired_spread": unpaired_spread,
                "selected": {
                    "n": len(selected_vals),
                    "mean": float(np.mean(selected_vals)) if selected_vals else None,
                    "std": float(np.std(selected_vals, ddof=1)) if len(selected_vals) >= 2 else None,
                },
                "rejected": {
                    "n": len(rejected_vals),
                    "mean": float(np.mean(rejected_vals)) if rejected_vals else None,
                    "std": float(np.std(rejected_vals, ddof=1)) if len(rejected_vals) >= 2 else None,
                },
                "t_stat": p_tt.t_stat,
                "p_value": p_tt.p_value,
                "unpaired_t_stat": u_t,
                "unpaired_p_value": u_p,
                "bootstrap_ci": (
                    {"lower": p_ci.lower, "upper": p_ci.upper, "std_error": p_ci.std_error}
                    if p_ci is not None
                    else None
                ),
                "decision_threshold": thresholds["pm_selection_spread"],
                "noise_floor": nf,
                "limiter": pm_limiter,
            }
        pm_by_horizon[str(h)] = pm_entry

    primary_pm = pm_by_horizon[str(primary_h)]
    pm_section = {
        "status": primary_pm["status"],
        "n": primary_pm["n"],
        "spread": primary_pm["spread"],
        "decision_threshold": thresholds["pm_selection_spread"],
        "noise_floor": primary_pm["noise_floor"],
        "limiter": primary_pm["limiter"],
        "primary_horizon": primary_h,
        "by_horizon": pm_by_horizon,
    }

    # ------------------------------------------------------------------
    # 5. Rule-only Replay (PortfolioCommittee(cfg, enabled=False)) + Jaccard
    # ------------------------------------------------------------------
    rule_committee = PortfolioCommittee(None, enabled=False)
    replayed_recs_by_session: dict[str, list[TradeRecommendation]] = {}

    for sess in sorted(signals_by_session):
        replay_inputs: list[dict[str, Any]] = []
        for sig in signals_by_session[sess]:
            clean_meta = {k: v for k, v in sig.metadata.items() if k != "llm_analysis"}
            replay_inputs.append(
                {
                    "ticker": sig.ticker,
                    "strategy": sig.strategy,
                    "direction": sig.raw_direction,
                    "score": sig.raw_signal_score,
                    "raw_signal_score": sig.raw_signal_score,
                    "confidence": sig.confidence,
                    "llm_conviction": None,
                    "event_key": sig.event_key or f"{sess}:{sig.ticker}:{sig.raw_direction}",
                    "strategy_tags": sig.strategy_tags or (sig.strategy,),
                    "risk_tags": sig.risk_tags,
                    "journal_only": False,
                    "metadata": clean_meta,
                }
            )
        recs = rule_committee.synthesize_horizon(
            "3m", replay_inputs, regime=regimes.get(sess, {})
        )
        replayed_recs_by_session[sess] = recs

    active_jaccards: list[float] = []
    all_jaccards: list[float] = []
    both_abstained = 0
    total_recorded_picks = 0
    total_replayed_picks = 0
    total_inter = 0
    total_union = 0
    car_diff_recorded_minus_rule: list[float] = []
    h0_cars = market_signed_cars[primary_h]

    # Compare deduplicated (session, horizon) scopes when committee decisions exist.
    recorded_by_scope: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for rec in committee_records:
        scope = (rec.session, rec.horizon)
        if scope not in recorded_by_scope:
            recorded_by_scope[scope] = set()
        for item in rec.recommendations:
            tkr = str(item.get("ticker", "")).strip().upper()
            direction = str(item.get("direction", "")).strip().lower()
            if tkr and direction in {"long", "short"}:
                recorded_by_scope[scope].add((tkr, direction))

    for (sess, _horizon), rec_set in sorted(recorded_by_scope.items()):
        rule_set = {
            (r.ticker, r.direction) for r in replayed_recs_by_session.get(sess, [])
        }
        total_recorded_picks += len(rec_set)
        total_replayed_picks += len(rule_set)
        inter = len(rec_set & rule_set)
        union = len(rec_set | rule_set)
        total_inter += inter
        total_union += union
        if union == 0:
            both_abstained += 1
            all_jaccards.append(1.0)
        else:
            j = inter / float(union)
            active_jaccards.append(j)
            all_jaccards.append(j)
        # Forward CAR diff on primary horizon when both sets have evaluated picks.
        sess_pair_car: dict[tuple[str, str], float] = {}
        for sig in signals_by_session.get(sess, []):
            if sig.signal_id in h0_cars:
                signed_val = h0_cars[sig.signal_id]
                sess_pair_car[(sig.ticker, sig.direction)] = signed_val
                opp = "short" if sig.direction == "long" else "long"
                sess_pair_car.setdefault((sig.ticker, opp), -signed_val)
        rec_cars = [sess_pair_car[p] for p in rec_set if p in sess_pair_car]
        rule_cars = [sess_pair_car[p] for p in rule_set if p in sess_pair_car]
        if rec_cars and rule_cars:
            car_diff_recorded_minus_rule.append(
                float(np.mean(rec_cars) - np.mean(rule_cars))
            )

    if not recorded_by_scope:
        rule_replay_section = {
            "status": "unavailable",
            "n": 0,
            "spread": None,
            "mean_jaccard_active": None,
            "mean_jaccard_all": None,
            "pooled_jaccard": None,
            "both_abstained_sessions": 0,
            "replayed_sessions": len(replayed_recs_by_session),
            "replayed_total_picks": sum(len(v) for v in replayed_recs_by_session.values()),
            "recorded_total_picks": 0,
            "intersection_count": 0,
            "union_count": 0,
            "car_diff_recorded_minus_rule": None,
            "decision_threshold": thresholds["rule_only_replay"],
            "noise_floor": None,
            "limiter": "no_committee_decisions_recorded",
        }
    else:
        mean_j_active = float(np.mean(active_jaccards)) if active_jaccards else None
        std_j_active = (
            float(np.std(active_jaccards, ddof=1)) if len(active_jaccards) >= 2 else None
        )
        mean_j_all = float(np.mean(all_jaccards)) if all_jaccards else None
        pooled_j = (total_inter / float(total_union)) if total_union > 0 else None
        car_cmp = (
            ttest_1samp(car_diff_recorded_minus_rule, 0.0).to_dict()
            if car_diff_recorded_minus_rule
            else None
        )
        r_status = "ok" if active_jaccards else "insufficient_data"
        r_limiter = "none" if active_jaccards else "all_scopes_abstained"
        rule_replay_section = {
            "status": r_status,
            "n": len(active_jaccards),
            "n_scopes_total": len(recorded_by_scope),
            "spread": mean_j_active,
            "mean_jaccard_active": mean_j_active,
            "mean_jaccard_all": mean_j_all,
            "pooled_jaccard": pooled_j,
            "both_abstained_sessions": both_abstained,
            "replayed_sessions": len(replayed_recs_by_session),
            "replayed_total_picks": total_replayed_picks,
            "recorded_total_picks": total_recorded_picks,
            "intersection_count": total_inter,
            "union_count": total_union,
            "car_diff_recorded_minus_rule": car_cmp,
            "decision_threshold": thresholds["rule_only_replay"],
            "noise_floor": _noise_floor_95(std_j_active, len(active_jaccards)),
            "limiter": r_limiter,
        }

    # ------------------------------------------------------------------
    # 6. Offline Budget Sweep ($5k / $10k / $50k / $100k)
    # ------------------------------------------------------------------
    canon_recs, sweep_source = _canonical_session_recs(
        committee_records, replayed_recs_by_session
    )
    policy = PortfolioPolicy()
    slip = slippage_bps / 10_000.0
    policy_settings_dict = {
        "version": "portfolio_policy_v2",
        "volatility_lookback_sessions": 60,
        "annualized_volatility_floor": 0.15,
        "max_open_chase_pct": max_open_chase_pct,
    }
    tier_session_returns: dict[str, dict[str, float]] = {b: {} for b in norm_budgets}
    tier_reports: dict[str, Any] = {}

    for tier in norm_budgets:
        profile = SIZE_PROFILES[tier]
        capital = float(profile.total_capital)
        p_cfg = PortfolioPolicyConfig.from_size_profile(profile, policy_settings_dict)

        sess_rets: list[float] = []
        deployed_rets: list[float] = []
        utils: list[float] = []
        accepted_cnt = 0
        executed_cnt = 0
        zero_share_cnt = 0
        chase_reject_cnt = 0
        policy_reject_cnt = 0
        open_basis_cnt = 0
        close_fallback_cnt = 0

        for sess, recs in sorted(canon_recs.items()):
            t0 = sess_idx.get(sess)
            if t0 is None or t0 + primary_h >= len(calendar):
                continue
            entry_sess = calendar[t0 + 1]
            exit_sess = calendar[t0 + primary_h]

            sectors_map = {
                r.ticker: ticker_context_meta.get((r.ticker, sess), ("etf_or_unknown", "unknown"))[1]
                for r in recs
            }
            vol_map = {
                r.ticker: _trailing_annualized_vol(
                    r.ticker,
                    t0,
                    calendar,
                    returns,
                    p_cfg.volatility_lookback_sessions,
                    p_cfg.annualized_volatility_floor,
                )
                for r in recs
            }
            ctx = build_portfolio_risk_context(
                portfolio_value=capital,
                cash=capital,
                current_positions=(),
                pending_positions=(),
                annualized_volatility_evidence=vol_map,
                earnings_dates={},
                short_interest={},
                borrow_available={r.ticker: True for r in recs},
                margin_used=0.0,
                consumed_event_keys=(),
                config=p_cfg,
                sectors=sectors_map,
                require_borrow=False,
            )
            approved, decisions = policy.evaluate(list(recs), ctx)
            accepted_cnt += len(approved)
            policy_reject_cnt += sum(1 for d in decisions if d.decision == "rejected")

            free_cash = capital * (1.0 - profile.cash_reserve_pct)
            total_pnl = 0.0
            deployed = 0.0
            for rec in approved:
                ref_close = closes.get(rec.ticker, {}).get(sess)
                entry_open = opens.get(rec.ticker, {}).get(entry_sess)
                if entry_open is not None:
                    entry_raw = entry_open
                    used_open = True
                else:
                    entry_raw = closes.get(rec.ticker, {}).get(entry_sess)
                    used_open = False
                exit_raw = closes.get(rec.ticker, {}).get(exit_sess)
                if entry_raw is None or exit_raw is None:
                    continue

                # 5% adverse open-chase guard (mirrors execution_bridge.py).
                if ref_close is not None and ref_close > 0.0:
                    adverse_gap = (
                        (entry_raw - ref_close) / ref_close
                        if rec.direction == "long"
                        else (ref_close - entry_raw) / ref_close
                    )
                    if adverse_gap > max_open_chase_pct + 1e-9:
                        chase_reject_cnt += 1
                        continue

                if rec.direction == "long":
                    entry_fill = entry_raw * (1.0 + slip)
                    exit_fill = exit_raw * (1.0 - slip)
                else:
                    entry_fill = entry_raw * (1.0 - slip)
                    exit_fill = exit_raw * (1.0 + slip)

                target_notional = min(rec.position_size_pct * capital, free_cash)
                qty = int(math.floor(target_notional / entry_fill)) if entry_fill > 0.0 else 0
                if qty <= 0:
                    zero_share_cnt += 1
                    continue

                notional = qty * entry_fill
                if rec.direction == "long":
                    free_cash = max(0.0, free_cash - notional)
                    pnl = qty * (exit_fill - entry_fill)
                else:
                    margin_dep = notional * max(p_cfg.margin_requirement - 1.0, 0.0)
                    free_cash = max(0.0, free_cash - margin_dep)
                    pnl = qty * (entry_fill - exit_fill)

                deployed += notional
                total_pnl += pnl
                executed_cnt += 1
                if used_open:
                    open_basis_cnt += 1
                else:
                    close_fallback_cnt += 1

            port_ret = total_pnl / capital
            tier_session_returns[tier][sess] = port_ret
            sess_rets.append(port_ret)
            utils.append(deployed / capital)
            if deployed > 0.0:
                deployed_rets.append(total_pnl / deployed)

        tier_reports[tier] = {
            "capital": capital,
            "n_sessions": len(sess_rets),
            "mean_return": float(np.mean(sess_rets)) if sess_rets else None,
            "std_return": float(np.std(sess_rets, ddof=1)) if len(sess_rets) >= 2 else None,
            "mean_deployed_return": (
                float(np.mean(deployed_rets)) if deployed_rets else None
            ),
            "mean_utilization_pct": float(np.mean(utils)) if utils else None,
            "accepted_trades": accepted_cnt,
            "executed_trades": executed_cnt,
            "zero_share_truncations": zero_share_cnt,
            "open_chase_rejections": chase_reject_cnt,
            "policy_rejections": policy_reject_cnt,
            "entry_price_basis": {
                "next_open": open_basis_cnt,
                "next_close_fallback": close_fallback_cnt,
            },
            "paired_diff_vs_100k": None,
        }

    ref_tier = "100k" if "100k" in tier_session_returns else norm_budgets[-1]
    ref_map = tier_session_returns[ref_tier]
    for tier in norm_budgets:
        if tier == ref_tier:
            tier_reports[tier]["paired_diff_vs_100k"] = {
                "n": len(ref_map),
                "mean": 0.0 if ref_map else None,
                "std": 0.0 if len(ref_map) >= 2 else None,
                "t_stat": None,
                "p_value": None,
            }
            continue
        common = sorted(set(tier_session_returns[tier]) & set(ref_map))
        diffs = [tier_session_returns[tier][s] - ref_map[s] for s in common]
        tt = ttest_1samp(diffs, 0.0)
        diff_dict = tt.to_dict()
        if diffs:
            ci = bootstrap_ci(diffs, n_resamples=null_draws, seed=seed + 700)
            diff_dict["bootstrap_ci"] = {
                "lower": ci.lower,
                "upper": ci.upper,
                "std_error": ci.std_error,
            }
        else:
            diff_dict["bootstrap_ci"] = None
        tier_reports[tier]["paired_diff_vs_100k"] = diff_dict

    smallest_tier = "5k" if "5k" in tier_reports else norm_budgets[0]
    smallest_diff = tier_reports[smallest_tier]["paired_diff_vs_100k"]
    sweep_n = int(smallest_diff["n"]) if smallest_diff else 0
    if not canon_recs or sweep_n == 0:
        sweep_status = "insufficient_data"
        sweep_limiter = "no_evaluable_sessions_for_sweep"
    else:
        sweep_status = "ok"
        sweep_limiter = "none" if sweep_source == "recorded_committee_decisions" else sweep_source

    budget_sweep_section = {
        "status": sweep_status,
        "n": sweep_n,
        "spread": smallest_diff["mean"] if smallest_diff else None,
        "decision_threshold": thresholds["budget_sweep"],
        "noise_floor": _noise_floor_95(
            smallest_diff["std"] if smallest_diff else None, sweep_n
        ),
        "limiter": sweep_limiter,
        "horizon": primary_h,
        "reference_tier": ref_tier,
        "comparison_tier": smallest_tier,
        "recommendation_source": sweep_source,
        "slippage_bps": float(slippage_bps),
        "max_open_chase_pct": float(max_open_chase_pct),
        "tiers": tier_reports,
    }

    # Fingerprints (for reproducibility and trial ledger tracking)
    cfg_payload = {
        "horizons": list(norm_horizons),
        "est_window": est_window,
        "est_gap": est_gap,
        "min_est_obs": min_est_obs,
        "null_draws": null_draws,
        "seed": seed,
        "market_symbol": mkt_sym,
        "sector_etf_map": dict(sorted(norm_sector_etf.items())),
        "has_daily_ff_factors": ff_table is not None,
        "ff_cols": list(ff_cols),
        "slippage_bps": float(slippage_bps),
        "max_open_chase_pct": float(max_open_chase_pct),
        "budgets": list(norm_budgets),
    }
    config_sha = hashlib.sha256(
        json.dumps(cfg_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    dataset_payload = {
        "dbs": [
            {
                "name": Path(m["path"]).name,
                "schema_version": m["schema_version"],
                "signals": m["signals"],
                "marks": m["marks"],
                "committee_decisions": m["committee_decisions"],
            }
            for m in corpus["db_meta"]
        ],
        "signal_ids_sha256": hashlib.sha256(
            "\n".join(s.signal_id for s in signals).encode("utf-8")
        ).hexdigest(),
    }
    dataset_fp = hashlib.sha256(
        json.dumps(dataset_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_sha256": config_sha,
        "dataset_fingerprint": dataset_fp,
        "pre_registered_thresholds": thresholds,
        "parameters": cfg_payload,
        "databases": corpus["db_meta"],
        "corpus_summary": {
            "total_unique_signals": len(signals),
            "directional_signals": len(directional_signals),
            "duplicate_signals_deduped": corpus["duplicate_signal_count"],
            "calendar_sessions": len(calendar),
            "tickers_with_returns": len(returns),
            "committee_decision_rows": len(committee_records),
        },
        "sections": {
            "causal_car": causal_car_section,
            "matched_random_null": matched_null_section,
            "track1_breakdown": track1_section,
            "pm_selection_spread": pm_section,
            "rule_only_replay": rule_replay_section,
            "budget_sweep": budget_sweep_section,
        },
        "ledger_record": None,
    }

    if ledger_path is not None:
        p_mean = primary_car["mean"]
        p_std = primary_car["std"]
        p_n = int(primary_car["n"])
        per_period_sr = (
            float(p_mean / p_std)
            if (p_mean is not None and p_std is not None and p_std > 0.0 and p_n >= 3)
            else None
        )
        hyp_count = max(
            1, sum(1 for row in bh_car_rows if row.get("p_value") is not None)
        )
        recorded_at = report["generated_at"]
        trial_id = (
            "audit_"
            + hashlib.sha256(
                f"{ledger_label}:{config_sha}:{dataset_fp}:{recorded_at}".encode("utf-8")
            ).hexdigest()[:16]
        )
        record = TrialRecord(
            trial_id=trial_id,
            recorded_at=recorded_at,
            experiment_kind="offline_audit",
            label=ledger_label,
            git_commit=git_commit,
            config_sha256=config_sha,
            dataset_fingerprint=dataset_fp,
            n_obs=p_n,
            primary_metric=p_mean,
            sharpe=per_period_sr,
            p_value=primary_car["p_value"],
            hypothesis_count=hyp_count,
            metadata={
                "primary_horizon": primary_h,
                "horizons": list(norm_horizons),
                "db_count": len(db_paths),
                "null_draws": null_draws,
                "seed": seed,
            },
        )
        append_trial_record(ledger_path, record)
        report["ledger_record"] = record.to_dict()

    return report


def _fmt_num(val: Any, *, pct: bool = False, digits: int = 4) -> str:
    if val is None:
        return "n/a"
    num = float(val)
    return f"{num * 100:.2f}%" if pct else f"{num:.{digits}f}"


def format_audit_json(report: Mapping[str, Any], *, indent: int = 2) -> str:
    """Serialize an offline audit report to strict JSON (``allow_nan=False``)."""
    return (
        json.dumps(
            report,
            indent=indent,
            sort_keys=True,
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    )


def format_audit_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise, human-scannable Markdown summary of the offline audit."""
    summary = report["corpus_summary"]
    sections = report["sections"]
    lines = [
        "# Offline Diagnostic Audit",
        "",
        f"- **Generated:** `{report['generated_at']}`",
        f"- **Databases:** {len(report['databases'])} | **Signals:** {summary['total_unique_signals']} ({summary['directional_signals']} directional) | **Sessions:** {summary['calendar_sessions']}",
        f"- **Config SHA-256:** `{report['config_sha256'][:12]}` | **Dataset:** `{report['dataset_fingerprint'][:12]}`",
        "",
        "## Section Overview",
        "",
        "| Section | Status | n | Spread | Threshold | Noise Floor (95%) | Limiter |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for name in (
        "causal_car",
        "matched_random_null",
        "track1_breakdown",
        "pm_selection_spread",
        "rule_only_replay",
        "budget_sweep",
    ):
        sec = sections[name]
        is_pct = name != "rule_only_replay"
        lines.append(
            f"| `{name}` | `{sec['status']}` | {sec['n']} | "
            f"{_fmt_num(sec['spread'], pct=is_pct)} | "
            f"{_fmt_num(sec['decision_threshold'], pct=is_pct)} | "
            f"{_fmt_num(sec['noise_floor'], pct=is_pct)} | `{sec['limiter']}` |"
        )

    lines.extend(["", "## Causal CAR by Model & Horizon", ""])
    lines.append("| Model | Horizon | Status | n | Mean CAR | t-stat | p-value | q-value | Limiter |")
    lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |")
    for model_name, by_h in sections["causal_car"]["models"].items():
        for h_key, row in by_h.items():
            lines.append(
                f"| `{model_name}` | `+{h_key}` | `{row['status']}` | {row['n']} | "
                f"{_fmt_num(row['mean'], pct=True)} | {_fmt_num(row['t_stat'], digits=2)} | "
                f"{_fmt_num(row['p_value'])} | {_fmt_num(row.get('q_value'))} | `{row['limiter']}` |"
            )

    lines.extend(["", "## Budget Sweep", ""])
    lines.append("| Tier | Capital | Sessions | Mean Ret | Util | Executed | Zero-Share | Chase Rej | Diff vs Ref |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for tier, row in sections["budget_sweep"]["tiers"].items():
        diff = row.get("paired_diff_vs_100k") or {}
        lines.append(
            f"| `{tier}` | ${row['capital']:,.0f} | {row['n_sessions']} | "
            f"{_fmt_num(row['mean_return'], pct=True)} | "
            f"{_fmt_num(row['mean_utilization_pct'], pct=True)} | "
            f"{row['executed_trades']} | {row['zero_share_truncations']} | "
            f"{row['open_chase_rejections']} | {_fmt_num(diff.get('mean'), pct=True)} |"
        )

    return "\n".join(lines) + "\n"


def write_audit_report(
    report: Mapping[str, Any],
    out_dir: str | Path,
) -> dict[str, Path]:
    """Atomically write ``audit_report.json`` and ``audit_report.md`` into ``out_dir``."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    json_path = atomic_write_text(base / "audit_report.json", format_audit_json(report))
    md_path = atomic_write_text(base / "audit_report.md", format_audit_markdown(report))
    return {"json": json_path, "markdown": md_path}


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
