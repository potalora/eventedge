"""Zero-scipy statistical primitives shared across EventEdge experiment modules."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import math
from statistics import NormalDist, StatisticsError
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from tradingagents.strategies.experiments._common import require_finite_float

_EULER_MASCHERONI: float = 0.5772156649015329
_STD_NORMAL = NormalDist(0.0, 1.0)
_BETACF_MAX_ITER: int = 500
_BETACF_EPS: float = 1e-14
_BETACF_FPMIN: float = 1e-300
_RANK_TOL: float = 1e-12
_NORMAL_DF_CUTOFF: float = 1e8
_SCALE_HI: float = 1e100
_SCALE_LO: float = 1e-100
_T_ASYMP_HI: float = 1e150
_TINY_DF_LIMIT: float = 1e-25
_UNKNOWN_CAP_TIER: str = "etf_or_unknown"
_UNKNOWN_SECTOR: str = "unknown"
_MATCH_LEVELS: tuple[tuple[str | None, Callable[[str, str, str, str], tuple[str, ...]]], ...] = (
    (None, lambda s, c, sec, d: (s, c, sec, d)),
    ("session_cap_tier_direction", lambda s, c, sec, d: (s, c, d)),
    ("session_sector_direction", lambda s, c, sec, d: (s, sec, d)),
    ("session_direction", lambda s, c, sec, d: (s, d)),
)


def _as_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    out = int(value)
    if minimum is not None and out < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {out}")
    return out


def _contains_bool(values: Any) -> bool:
    """Iteratively detect bool/np.bool_ elements before ``np.asarray`` promotes mixed sequences."""
    stack: list[Any] = [values]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, (bool, np.bool_)):
            return True
        if isinstance(cur, np.ndarray):
            if cur.dtype == bool:
                return True
            if cur.dtype == object:
                cid = id(cur)
                if cid not in seen:
                    seen.add(cid)
                    stack.extend(cur.flat)
            continue
        if isinstance(cur, memoryview):
            if cur.format == "?":
                return True
            continue
        if cur is None or isinstance(
            cur, (int, float, complex, np.number, str, bytes, bytearray, range, Mapping, set, frozenset)
        ):
            continue
        cid = id(cur)
        if cid in seen:
            continue
        if isinstance(cur, (list, tuple)):
            seen.add(cid)
            stack.extend(cur)
        elif callable(getattr(type(cur), "__array__", None)):
            seen.add(cid)
            try:
                arr = np.asarray(cur)
            except (TypeError, ValueError):
                continue
            if arr is not cur:
                stack.append(arr)
        elif isinstance(cur, Sequence):
            seen.add(cid)
            stack.extend(cur)
        elif hasattr(cur, "__len__") and hasattr(cur, "__getitem__"):
            seen.add(cid)
            try:
                stack.extend(cur[i] for i in range(len(cur)))
            except (TypeError, KeyError, IndexError):
                continue
    return False


def _as_finite_array(values: Any, name: str, *, ndim: int = 1) -> np.ndarray:
    if not isinstance(values, np.ndarray) and _contains_bool(values):
        raise ValueError(f"{name} must contain real numbers, not booleans")
    raw = np.asarray(values)
    if raw.dtype == bool or (raw.dtype == object and _contains_bool(raw)):
        raise ValueError(f"{name} must contain real numbers, not booleans")
    if np.iscomplexobj(raw) or (raw.dtype == object and any(isinstance(v, (complex, np.complexfloating)) for v in raw.flat)):
        raise ValueError(f"{name} must contain real numbers, not complex values")
    try:
        arr = np.asarray(raw, dtype=float)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must contain finite numeric values") from exc
    if arr.size > 0 and not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains non-finite values (NaN or Inf)")
    if ndim == 1 and arr.ndim != 1:
        raise ValueError(f"{name} must be 1-dimensional, got shape {arr.shape}")
    if ndim == 2:
        if arr.ndim == 1:
            arr = arr.reshape(-1, 1)
        elif arr.ndim != 2:
            raise ValueError(f"{name} must be 1D or 2D, got shape {arr.shape}")
        if arr.shape[1] < 1:
            raise ValueError(f"{name} must have at least 1 factor column")
    return arr


def _req_float(value: Any, name: str) -> float:
    out = require_finite_float(value, name)
    assert out is not None
    return out


def _parse_df(df: Any) -> float | None:
    if isinstance(df, (bool, np.bool_)):
        raise ValueError("df must be a positive real number, not bool")
    if isinstance(df, (int, np.integer)):
        df_i = int(df)
        if df_i <= 0:
            raise ValueError(f"df must be > 0, got {df_i}")
        return None if df_i > int(_NORMAL_DF_CUTOFF) else float(df_i)
    df_f = _req_float(df, "df")
    if df_f <= 0.0:
        raise ValueError(f"df must be > 0, got {df_f}")
    return None if df_f > _NORMAL_DF_CUTOFF else df_f


def _extreme_scale(arr: np.ndarray) -> float:
    m = float(np.max(np.abs(arr)))
    return m if (m > _SCALE_HI or 0.0 < m < _SCALE_LO) else 1.0


@dataclass(frozen=True)
class OlsFactorModel:
    alpha: float
    betas: tuple[float, ...]
    r_squared: float
    residual_std: float
    n_obs: int

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "betas": list(self.betas)}


def fit_ols_factor_model(
    asset_returns: Sequence[float] | np.ndarray,
    factor_matrix: Sequence[Sequence[float]] | Sequence[float] | np.ndarray,
) -> OlsFactorModel:
    """Fit ``asset_returns = alpha + factor_matrix @ betas + eps`` via single-SVD ``lstsq``."""
    y = _as_finite_array(asset_returns, "asset_returns", ndim=1)
    x = _as_finite_array(factor_matrix, "factor_matrix", ndim=2)
    n_obs, n_factors = x.shape
    if y.shape[0] != n_obs:
        raise ValueError(f"asset_returns length ({y.shape[0]}) != factor_matrix rows ({n_obs})")
    n_params = n_factors + 1
    if n_obs <= n_params:
        raise ValueError(f"insufficient observations ({n_obs}) for {n_factors} factor(s); need >= {n_params + 1}")
    if np.any(np.all(x == x[0:1, :], axis=0)):
        raise ValueError("factor_matrix is rank-deficient (constant factor column)")
    x_shifted = x - x[0:1, :]
    x_centered = x_shifted - np.mean(x_shifted, axis=0, keepdims=True)
    col_norms = np.linalg.norm(x_centered, axis=0)
    if not np.all(np.isfinite(col_norms)) or np.any(col_norms <= 0.0):
        raise ValueError("factor_matrix is rank-deficient (constant factor column)")
    x_scaled = x_centered / col_norms
    x_mean, y_mean = np.mean(x, axis=0), float(np.mean(y))
    y_centered = y - y_mean
    scaled_betas, _, rank, s_vals = np.linalg.lstsq(x_scaled, y_centered, rcond=None)
    if (
        rank < n_factors
        or s_vals.size < n_factors
        or s_vals[-1] <= _RANK_TOL * max(float(s_vals[0]), 1.0)
        or not np.all(np.isfinite(scaled_betas))
    ):
        raise ValueError("factor_matrix is rank-deficient (collinear factor columns)")
    betas = scaled_betas / col_norms
    alpha = float(y_mean - float(x_mean @ betas))
    if not math.isfinite(alpha) or not np.all(np.isfinite(betas)):
        raise ValueError("OLS produced non-finite coefficients")
    residuals = y - (alpha + x @ betas)
    ss_res, ss_tot = float(np.dot(residuals, residuals)), float(np.dot(y_centered, y_centered))
    if not (math.isfinite(ss_res) and math.isfinite(ss_tot)):
        raise ValueError("OLS produced non-finite residual variance")
    r_sq = 0.0 if ss_tot <= 0.0 else max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    return OlsFactorModel(alpha, tuple(float(b) for b in betas), float(r_sq), float(math.sqrt(max(0.0, ss_res) / (n_obs - n_params))), int(n_obs))


def compute_abnormal_returns(
    asset_returns: Sequence[float] | np.ndarray,
    factor_matrix: Sequence[Sequence[float]] | Sequence[float] | np.ndarray,
    model: OlsFactorModel,
) -> np.ndarray:
    """Compute ``asset_returns - (alpha + factor_matrix @ betas)`` fail-closed."""
    y = _as_finite_array(asset_returns, "asset_returns", ndim=1)
    x = _as_finite_array(factor_matrix, "factor_matrix", ndim=2)
    if y.size == 0 or y.shape[0] != x.shape[0]:
        raise ValueError(f"asset_returns ({y.shape[0]}) must be non-empty and match factor_matrix ({x.shape[0]})")
    betas = _as_finite_array(model.betas, "model.betas", ndim=1)
    alpha = _req_float(model.alpha, "model.alpha")
    if x.shape[1] != betas.shape[0]:
        raise ValueError(f"factor_matrix columns ({x.shape[1]}) != model betas ({betas.shape[0]})")
    abnormal = y - (alpha + x @ betas)
    if not np.all(np.isfinite(abnormal)):
        raise ValueError("abnormal returns contain non-finite values")
    return abnormal


def sum_car(abnormal_returns: Sequence[float] | np.ndarray) -> float:
    """Sum event-window abnormal returns into a cumulative abnormal return (CAR)."""
    arr = _as_finite_array(abnormal_returns, "abnormal_returns", ndim=1)
    if arr.size == 0:
        raise ValueError("abnormal_returns must be non-empty")
    total = float(np.sum(arr))
    if not math.isfinite(total):
        raise ValueError("CAR sum is non-finite")
    return total


def _betacf(a: float, b: float, x: float) -> float:
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    h = d = 1.0 / (_BETACF_FPMIN if abs(d) < _BETACF_FPMIN else d)
    for m in range(1, _BETACF_MAX_ITER + 1):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)), -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + aa * d
            d = 1.0 / (_BETACF_FPMIN if abs(d) < _BETACF_FPMIN else d)
            c = 1.0 + aa / c
            c = _BETACF_FPMIN if abs(c) < _BETACF_FPMIN else c
            delta = d * c
            h *= delta
        if abs(delta - 1.0) < _BETACF_EPS:
            return h
    raise RuntimeError(f"incomplete beta continued fraction failed to converge ({a}, {b}, {x})")


def _regularized_incomplete_beta(a: float, b: float, x: float, *, one_minus_x: float | None = None) -> float:
    if x <= 0.0:
        return 0.0
    omx = (1.0 - x) if one_minus_x is None else one_minus_x
    if omx <= 0.0:
        return 1.0
    log_x = math.log1p(-omx) if omx <= 0.5 else math.log(x)
    log_omx = math.log(omx) if omx <= 0.5 else math.log1p(-x)
    log_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * log_x + b * log_omx
    bt = 0.0 if log_bt < -745.0 else math.exp(log_bt)
    val = (bt * _betacf(a, b, x) / a) if x < (a + 1.0) / (a + b + 2.0) else (1.0 - bt * _betacf(b, a, omx) / b)
    return max(0.0, min(1.0, val))


def student_t_two_sided_p(t_stat: float, df: float) -> float:
    """Exact two-sided Student-t p-value for real ``df > 0`` (pure stdlib)."""
    t_val = _req_float(t_stat, "t_stat")
    df_f = _parse_df(df)
    if t_val == 0.0:
        return 1.0
    abs_t = abs(t_val)
    if df_f is None:
        return max(0.0, min(1.0, math.erfc(abs_t / math.sqrt(2.0))))
    a = 0.5 * df_f
    if a <= 0.0 or df_f < _TINY_DF_LIMIT:
        return 1.0
    if abs_t > _T_ASYMP_HI:
        log_p = math.lgamma(a + 0.5) - math.lgamma(a + 1.0) - math.lgamma(0.5) + a * (math.log(df_f) - 2.0 * math.log(abs_t))
        return 0.0 if log_p < -745.0 else max(0.0, min(1.0, math.exp(log_p)))
    t2 = abs_t * abs_t
    denom = df_f + t2
    x = df_f / denom
    if x < 1e-300 and abs_t >= 1.0:
        log_p = math.lgamma(a + 0.5) - math.lgamma(a + 1.0) - math.lgamma(0.5) + a * (math.log(df_f) - 2.0 * math.log(abs_t))
        return 0.0 if log_p < -745.0 else max(0.0, min(1.0, math.exp(log_p)))
    return _regularized_incomplete_beta(a, 0.5, x, one_minus_x=t2 / denom)


def student_t_critical(alpha: float, df: float) -> float:
    """Two-sided Student-t critical quantile ``t*`` with ``P(|T_df| >= t*) = alpha``."""
    alpha_f = _req_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")
    df_f = _parse_df(df)
    half_alpha = alpha_f / 2.0
    if half_alpha <= 0.0:
        raise ValueError(f"alpha underflowed float64 half-tail: {alpha_f}")
    try:
        z = float(-_STD_NORMAL.inv_cdf(half_alpha))
    except (StatisticsError, ValueError, OverflowError) as exc:
        raise ValueError(f"alpha out of normal inverse-CDF range: {alpha_f}") from exc
    if not math.isfinite(z):
        raise ValueError(f"alpha out of normal inverse-CDF range: {alpha_f}")
    if df_f is None:
        return z
    lo, hi = 0.0, max(1.0, z)
    while student_t_two_sided_p(hi, df_f) > alpha_f:
        if hi > _T_ASYMP_HI:
            raise ValueError(f"student_t_critical overflow for alpha={alpha_f}, df={df_f}")
        lo, hi = hi, hi * 2.0
    for _ in range(128):
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            break
        if student_t_two_sided_p(mid, df_f) > alpha_f:
            lo = mid
        else:
            hi = mid
        if hi - lo <= 1e-13 * max(abs(hi), 1e-300):
            break
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class TTestResult:
    n: int
    mean: float | None
    std: float | None
    t_stat: float | None
    p_value: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def ttest_1samp(values: Sequence[float] | np.ndarray, popmean: float = 0.0) -> TTestResult:
    """Overflow-safe two-sided one-sample Student-t test (never reports bogus ``std=0``)."""
    arr = _as_finite_array(values, "values", ndim=1)
    mu0 = _req_float(popmean, "popmean")
    n = int(arr.size)
    if n == 0:
        return TTestResult(0, None, None, None, None)
    if n == 1:
        return TTestResult(1, float(arr[0]), None, None, None)
    if np.all(arr == arr[0]):
        return TTestResult(n, float(arr[0]), 0.0, None, None)
    scale = _extreme_scale(arr)
    work = arr / scale if scale != 1.0 else arr
    s_mean, s_std = float(np.mean(work)), float(np.std(work - work[0], ddof=1))
    mean, std = s_mean * scale, s_std * scale
    if not math.isfinite(mean):
        return TTestResult(n, None, None, None, None)
    if not math.isfinite(std):
        return TTestResult(n, mean, None, None, None)
    if s_std <= 0.0:
        return TTestResult(n, mean, 0.0, None, None)
    if std <= 0.0:
        return TTestResult(n, mean, None, None, None)
    t_stat = (s_mean - mu0 / scale) / (s_std / math.sqrt(n))
    if not math.isfinite(t_stat):
        return TTestResult(n, mean, std, None, None)
    return TTestResult(n, mean, std, float(t_stat), student_t_two_sided_p(t_stat, n - 1))


@dataclass(frozen=True)
class BootstrapCI:
    n: int
    estimate: float
    lower: float
    upper: float
    alpha: float
    n_resamples: int
    std_error: float
    seed: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def bootstrap_ci(
    values: Sequence[float] | np.ndarray,
    *,
    n_resamples: int = 1000,
    alpha: float = 0.05,
    seed: int = 0,
) -> BootstrapCI:
    """Overflow-safe deterministic percentile bootstrap CI for the sample mean."""
    arr = _as_finite_array(values, "values", ndim=1)
    if arr.size == 0:
        raise ValueError("bootstrap_ci requires at least 1 observation")
    resamples = _as_int(n_resamples, "n_resamples", minimum=1)
    alpha_f = _req_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")
    seed_i = _as_int(seed, "seed", minimum=0)
    n = int(arr.size)
    if n == 1 or np.all(arr == arr[0]):
        v = float(arr[0])
        return BootstrapCI(n, v, v, v, alpha_f, resamples, 0.0, seed_i)
    scale = _extreme_scale(arr)
    work = arr / scale if scale != 1.0 else arr
    rng = np.random.default_rng(seed_i)
    boot_means = np.empty(resamples, dtype=float)
    batch = max(1, min(resamples, 500_000 // n))
    for pos in range(0, resamples, batch):
        take = min(batch, resamples - pos)
        boot_means[pos : pos + take] = work[rng.integers(0, n, size=(take, n))].mean(axis=1)
    est = float(np.mean(work)) * scale
    lo = float(np.quantile(boot_means, alpha_f / 2.0)) * scale
    hi = float(np.quantile(boot_means, 1.0 - alpha_f / 2.0)) * scale
    se = (float(np.std(boot_means, ddof=1)) * scale) if resamples >= 2 else 0.0
    if not all(math.isfinite(v) for v in (est, lo, hi, se)):
        raise ValueError("bootstrap_ci produced non-finite output due to float64 overflow")
    return BootstrapCI(n, est, lo, hi, alpha_f, resamples, se, seed_i)


@dataclass(frozen=True)
class MatchedNullResult:
    status: str; n_events_input: int; n_events_matched: int; exact_matched_count: int
    fallback_count: int; fallback_breakdown: dict[str, int]; skipped_count: int
    n_draws: int; seed: int; observed_mean: float | None; null_mean: float | None
    null_std: float | None; null_ci_lower: float | None; null_ci_upper: float | None
    spread: float | None; p_value: float | None; limiter: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_stratum(item: Mapping[str, Any], label: str) -> tuple[str, str, str, str, str | None, float]:
    if not isinstance(item, Mapping):
        raise ValueError(f"{label} items must be mappings")
    rs, rd = item.get("session"), item.get("direction")
    if not isinstance(rs, str) or not rs.strip() or not isinstance(rd, str) or not rd.strip():
        raise ValueError(f"{label} item requires non-empty string 'session' and 'direction'")
    rc, rsec, rt = item.get("cap_tier"), item.get("sector"), item.get("ticker")
    cap = rc.strip().lower() if isinstance(rc, str) and rc.strip() else "etf_or_unknown"
    sec = rsec.strip().lower() if isinstance(rsec, str) and rsec.strip() else "unknown"
    tkr = rt.strip().upper() if isinstance(rt, str) and rt.strip() else None
    return rs.strip(), cap, sec, rd.strip().lower(), tkr, _req_float(item.get("value"), f"{label}.value")


def _stratum_level_allowed(level: str | None, cap: str, sec: str) -> bool:
    if level is None:
        return cap != _UNKNOWN_CAP_TIER and sec != _UNKNOWN_SECTOR
    if level == "session_cap_tier_direction":
        return cap != _UNKNOWN_CAP_TIER
    if level == "session_sector_direction":
        return sec != _UNKNOWN_SECTOR
    return True


def matched_random_null(
    events: Sequence[Mapping[str, Any]],
    peer_pool: Sequence[Mapping[str, Any]],
    *,
    n_draws: int = 1000,
    seed: int = 0,
    allow_fallback: bool = True,
    min_bucket_size: int = 2,
) -> MatchedNullResult:
    """Stratified Monte Carlo null matching ``session x cap_tier/sector x direction`` (self-excluding)."""
    draws, seed_i, min_peers = _as_int(n_draws, "n_draws", minimum=1), _as_int(seed, "seed", minimum=0), _as_int(min_bucket_size, "min_bucket_size", minimum=2)
    levels = _MATCH_LEVELS if allow_fallback else _MATCH_LEVELS[:1]
    raw_b: list[dict[tuple[str, ...], list[tuple[float, str | None]]]] = [defaultdict(list) for _ in levels]
    for peer in peer_pool:
        s, cap, sec, d, tkr, val = _extract_stratum(peer, "peer_pool")
        for bmap, (lvl, kfn) in zip(raw_b, levels):
            if _stratum_level_allowed(lvl, cap, sec):
                bmap[kfn(s, cap, sec, d)].append((val, tkr))
    buckets = [
        {
            k: (
                np.fromiter((v for v, _ in rows), dtype=float, count=len(rows)),
                np.asarray([t for _, t in rows], dtype=object) if any(t is not None for _, t in rows) else None,
            )
            for k, rows in bmap.items()
        }
        for bmap in raw_b
    ]
    exact_matched = skipped = unknown_strata_fb = 0
    fb_breakdown: dict[str, int] = {}
    matched_vals: list[float] = []
    matched_pools: list[np.ndarray] = []
    parsed_events = [_extract_stratum(e, "events") for e in events]
    for s, cap, sec, d, tkr, val in parsed_events:
        chosen = None
        for bmap, (lvl, kfn) in zip(buckets, levels):
            if not _stratum_level_allowed(lvl, cap, sec):
                continue
            entry = bmap.get(kfn(s, cap, sec, d))
            if entry is None:
                continue
            vals_arr, tkrs_arr = entry
            pool = vals_arr[tkrs_arr != tkr] if (tkr is not None and tkrs_arr is not None) else vals_arr
            if pool.size >= min_peers:
                chosen = (lvl, pool)
                break
        if chosen is None:
            skipped += 1
            continue
        if chosen[0] is None:
            exact_matched += 1
        else:
            fb_breakdown[chosen[0]] = fb_breakdown.get(chosen[0], 0) + 1
            if cap == _UNKNOWN_CAP_TIER or sec == _UNKNOWN_SECTOR:
                unknown_strata_fb += 1
        matched_vals.append(val)
        matched_pools.append(chosen[1])

    fb_count, n_in, n_m = sum(fb_breakdown.values()), len(parsed_events), len(matched_vals)
    if n_m == 0:
        return MatchedNullResult("insufficient_data", n_in, 0, 0, 0, {}, skipped, draws, seed_i, None, None, None, None, None, None, None, "no_events" if n_in == 0 else "no_stratum_with_min_peers")
    obs_arr = np.asarray(matched_vals, dtype=float)
    peak = max(float(np.max(np.abs(obs_arr))), max(float(np.max(np.abs(p))) for p in matched_pools))
    scale = _extreme_scale(np.array([peak], dtype=float))
    scaled_obs = obs_arr / scale if scale != 1.0 else obs_arr
    scaled_pools = [p / scale for p in matched_pools] if scale != 1.0 else matched_pools
    rng = np.random.default_rng(seed_i)
    draw_sums = np.zeros(draws, dtype=float)
    for pool_arr in scaled_pools:
        draw_sums += pool_arr[rng.integers(0, pool_arr.size, size=draws)]
    null_means_s = draw_sums / float(n_m)
    obs_mean_s, null_mean_s = float(np.mean(scaled_obs)), float(np.mean(null_means_s))
    null_std_s = (0.0 if np.all(null_means_s == null_means_s[0]) else float(np.std(null_means_s - null_means_s[0], ddof=1))) if draws >= 2 else 0.0
    spread_s = obs_mean_s - null_mean_s
    mag_s = max(abs(obs_mean_s), abs(null_mean_s), float(np.max(np.abs(null_means_s))))
    tol_s = 1e-12 * mag_s
    exceed = int(np.sum(np.abs(null_means_s - null_mean_s) >= abs(spread_s) - tol_s))
    raw_out = (
        obs_mean_s * scale,
        null_mean_s * scale,
        null_std_s * scale,
        float(np.quantile(null_means_s, 0.025)) * scale,
        float(np.quantile(null_means_s, 0.975)) * scale,
        spread_s * scale,
    )
    obs_mean, null_mean, null_std, ci_lo, ci_hi, spread = (v if math.isfinite(v) else None for v in raw_out)
    overflowed = any(v is None for v in (obs_mean, null_mean, null_std, ci_lo, ci_hi, spread))
    parts = (
        ([f"fallback_pooled={fb_count}"] if fb_count else [])
        + ([f"unknown_strata_fallback={unknown_strata_fb}"] if unknown_strata_fb else [])
        + ([f"skipped_lt_{min_peers}_peers={skipped}"] if skipped else [])
        + (["numeric_overflow"] if overflowed else [])
    )
    return MatchedNullResult(
        "ok_with_fallback" if parts else "ok", n_in, n_m, exact_matched, fb_count, dict(sorted(fb_breakdown.items())),
        skipped, draws, seed_i, obs_mean, null_mean, null_std, ci_lo, ci_hi,
        spread, float((exceed + 1) / (draws + 1)), ",".join(parts) if parts else "none",
    )


@dataclass(frozen=True)
class DeflatedSharpeResult:
    dsr: float | None; status: str; z_stat: float | None; expected_max_sr: float | None
    variance_factor: float | None; sr_std_error: float | None; per_period_sr: float | None
    n_obs: int; n_trials: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def deflated_sharpe_ratio(
    per_period_sr: float,
    n_obs: int,
    *,
    n_trials: int,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
    benchmark_sr: float = 0.0,
    trial_sr_std: float | None = None,
) -> DeflatedSharpeResult:
    """Bailey & Lopez de Prado (2014) DSR using per-period SR and Pearson kurtosis (``>= skew**2 + 1``)."""
    n_obs_i, n_trials_i = _as_int(n_obs, "n_obs", minimum=3), _as_int(n_trials, "n_trials", minimum=1)
    def _bad(sr_v: float | None = None, em: float | None = None, vf: float | None = None, se: float | None = None) -> DeflatedSharpeResult:
        return DeflatedSharpeResult(None, "invalid_variance", None, em, vf, se, sr_v, n_obs_i, n_trials_i)
    try:
        sr, skew, kurt, bench = _req_float(per_period_sr, "per_period_sr"), _req_float(skewness, "skewness"), _req_float(kurtosis, "kurtosis"), _req_float(benchmark_sr, "benchmark_sr")
        std_opt = require_finite_float(trial_sr_std, "trial_sr_std", allow_none=True)
    except ValueError:
        return _bad()
    if std_opt is not None and std_opt < 0.0:
        raise ValueError(f"trial_sr_std must be >= 0, got {std_opt}")
    if kurt < 1.0 or not math.isfinite(skew * skew) or kurt < (skew * skew + 1.0) - 1e-12:
        return _bad(sr)
    try:
        sr_scale = (1.0 / math.sqrt(n_obs_i - 1)) if std_opt is None else std_opt
        var_fac = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr * sr)
        if not math.isfinite(var_fac) or var_fac <= 0.0:
            return _bad(sr, vf=var_fac if math.isfinite(var_fac) else None)
        if n_trials_i == 1:
            exp_max = bench
        else:
            q1 = 1.0 / n_trials_i
            q2 = q1 / math.e
            if not (0.0 < q2 <= q1 < 1.0):
                return _bad(sr, vf=var_fac)
            try:
                z1, z2 = -_STD_NORMAL.inv_cdf(q1), -_STD_NORMAL.inv_cdf(q2)
            except (StatisticsError, ValueError, OverflowError):
                return _bad(sr, vf=var_fac)
            exp_max = bench + sr_scale * ((1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2)
        sr_se = math.sqrt(var_fac / float(n_obs_i - 1))
    except OverflowError:
        return _bad(sr)
    if not (math.isfinite(exp_max) and math.isfinite(sr_se) and sr_se > 0.0):
        return _bad(sr, exp_max if math.isfinite(exp_max) else None, var_fac)
    z_stat = (sr - exp_max) / sr_se
    if not math.isfinite(z_stat):
        return _bad(sr, exp_max, var_fac, sr_se)
    dsr_val = (0.5 * math.erfc(-z_stat / math.sqrt(2.0))) if z_stat < 0.0 else float(_STD_NORMAL.cdf(z_stat))
    return DeflatedSharpeResult(max(0.0, min(1.0, dsr_val)), "ok", float(z_stat), float(exp_max), float(var_fac), float(sr_se), sr, n_obs_i, n_trials_i)


@dataclass(frozen=True)
class BenjaminiHochbergResult:
    q_values: tuple[float, ...]
    rejected: tuple[bool, ...]
    alpha: float
    n_tests: int
    n_rejected: int

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "q_values": list(self.q_values), "rejected": list(self.rejected)}


def benjamini_hochberg(
    p_values: Sequence[float] | np.ndarray,
    *,
    alpha: float = 0.05,
    n_tests: int | None = None,
) -> BenjaminiHochbergResult:
    """Vectorized BH step-up FDR adjustment with optional ``n_tests >= len(p_values)``."""
    alpha_f = _req_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")
    ps = _as_finite_array(p_values, "p_values", ndim=1)
    if ps.size > 0 and np.any((ps < 0.0) | (ps > 1.0)):
        raise ValueError("p_values must lie in [0, 1]")
    k = int(ps.size)
    m = k if n_tests is None else _as_int(n_tests, "n_tests", minimum=k)
    if k == 0:
        return BenjaminiHochbergResult((), (), alpha_f, m, 0)
    order = np.argsort(ps, kind="mergesort")
    sorted_p = ps[order]
    try:
        raw_q = (float(m) * sorted_p) / np.arange(1, k + 1, dtype=float)
    except OverflowError:
        raw_q = np.where(sorted_p == 0.0, 0.0, 1.0)
    q_arr = np.empty(k, dtype=float)
    q_arr[order] = np.clip(np.minimum.accumulate(raw_q[::-1])[::-1], 0.0, 1.0)
    q_values = tuple(float(q) for q in q_arr)
    rejected = tuple(q <= alpha_f for q in q_values)
    return BenjaminiHochbergResult(q_values, rejected, alpha_f, m, sum(rejected))


def summarize_sample(
    values: Sequence[float] | np.ndarray,
    *,
    alpha: float = 0.05,
    seed: int = 0,
    n_resamples: int = 1000,
) -> dict[str, Any]:
    """Return a canonical JSON-safe sample summary with exact small-``n`` noise floor."""
    alpha_f = _req_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")
    seed_i, resamples = _as_int(seed, "seed", minimum=0), _as_int(n_resamples, "n_resamples", minimum=1)
    arr = _as_finite_array(values, "values", ndim=1)
    n = int(arr.size)
    if n == 0:
        return {
            "status": "insufficient_data", "n": 0, "mean": None, "median": None, "std": None,
            "hit_rate": None, "sharpe": None, "t_stat": None, "p_value": None,
            "bootstrap_ci": None, "noise_floor": None, "alpha": alpha_f, "limiter": "no_observations",
        }
    tt = ttest_1samp(arr, popmean=0.0)
    try:
        ci = bootstrap_ci(arr, n_resamples=resamples, alpha=alpha_f, seed=seed_i)
        ci_dict: dict[str, float] | None = {"lower": ci.lower, "upper": ci.upper, "std_error": ci.std_error}
    except ValueError as exc:
        if "overflow" not in str(exc):
            raise
        ci_dict = None
    med = float(np.median(arr))
    sharpe = float(tt.mean / tt.std) if (tt.mean is not None and tt.std is not None and tt.std > 0.0 and math.isfinite(tt.mean / tt.std)) else None
    nf = (student_t_critical(alpha_f, n - 1) * tt.std / math.sqrt(n)) if (n >= 2 and tt.std is not None) else None
    status, limiter = (
        ("insufficient_data", "n_lt_2") if n < 2
        else ("degenerate_variance", "numeric_underflow" if float(np.max(np.abs(arr))) < 1.0 else "numeric_overflow") if tt.std is None
        else ("degenerate_variance", "zero_sample_variance") if tt.t_stat is None
        else ("ok", "none")
    )
    return {
        "status": status, "n": n, "mean": tt.mean, "median": med if math.isfinite(med) else None,
        "std": tt.std, "hit_rate": float(np.mean(arr > 0.0)), "sharpe": sharpe,
        "t_stat": tt.t_stat, "p_value": tt.p_value, "bootstrap_ci": ci_dict,
        "noise_floor": float(nf) if (nf is not None and math.isfinite(nf)) else None,
        "alpha": alpha_f, "limiter": limiter,
    }


__all__ = [
    "BenjaminiHochbergResult", "BootstrapCI", "DeflatedSharpeResult", "MatchedNullResult",
    "OlsFactorModel", "TTestResult", "benjamini_hochberg", "bootstrap_ci",
    "compute_abnormal_returns", "deflated_sharpe_ratio", "fit_ols_factor_model",
    "matched_random_null", "student_t_critical", "student_t_two_sided_p",
    "sum_car", "summarize_sample", "ttest_1samp",
]
