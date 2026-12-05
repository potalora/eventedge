"""Zero-scipy statistical primitives shared across EventEdge experiment modules.

Provides deterministic, fail-closed OLS factor models, abnormal return helpers,
exact Student-t two-sided p-values (modified Lentz regularized incomplete beta),
one-sample t-tests, percentile bootstrap confidence intervals, stratified
matched random null inference, Bailey & Lopez de Prado (2014) Deflated Sharpe
Ratio (per-period SR), and Benjamini-Hochberg FDR control.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import math
from statistics import NormalDist
from typing import Any, Mapping, Sequence

import numpy as np

_EULER_MASCHERONI: float = 0.5772156649015329
_STD_NORMAL = NormalDist(0.0, 1.0)
_BETACF_MAX_ITER: int = 500
_BETACF_EPS: float = 1e-14
_BETACF_FPMIN: float = 1e-300
_RANK_TOL: float = 1e-12


def _as_finite_float(value: Any, name: str) -> float:
    if isinstance(value, (bool, np.bool_)):
        raise ValueError(f"{name} must be a real finite number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a real finite number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return num


def _is_finite_real(value: Any) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _as_finite_1d_array(values: Sequence[float] | np.ndarray, name: str) -> np.ndarray:
    arr_raw = np.asarray(values)
    if arr_raw.dtype == bool:
        raise ValueError(f"{name} must contain real numbers, not booleans")
    if arr_raw.ndim == 1 and arr_raw.dtype == object:
        for item in arr_raw:
            if isinstance(item, (bool, np.bool_)):
                raise ValueError(f"{name} must contain real numbers, not booleans")
    try:
        arr = np.asarray(arr_raw, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must contain numeric values") from exc
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1-dimensional, got shape {arr.shape}")
    if arr.size > 0 and not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains non-finite values (NaN or Inf)")
    return arr


def _as_finite_2d_factors(
    factor_matrix: Sequence[Sequence[float]] | Sequence[float] | np.ndarray,
    name: str = "factor_matrix",
) -> np.ndarray:
    arr_raw = np.asarray(factor_matrix)
    if arr_raw.dtype == bool:
        raise ValueError(f"{name} must contain real numbers, not booleans")
    if arr_raw.dtype == object:
        for item in arr_raw.flat:
            if isinstance(item, (bool, np.bool_)):
                raise ValueError(f"{name} must contain real numbers, not booleans")
    try:
        arr = np.asarray(arr_raw, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must contain numeric values") from exc
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    elif arr.ndim != 2:
        raise ValueError(f"{name} must be 1D or 2D, got shape {arr.shape}")
    if arr.shape[1] < 1:
        raise ValueError(f"{name} must have at least 1 factor column")
    if arr.size > 0 and not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains non-finite values (NaN or Inf)")
    return arr


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return int(value)


@dataclass(frozen=True)
class OlsFactorModel:
    """Ordinary least squares linear factor model result (with intercept)."""

    alpha: float
    betas: tuple[float, ...]
    r_squared: float
    residual_std: float
    n_obs: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "betas": list(self.betas),
            "r_squared": self.r_squared,
            "residual_std": self.residual_std,
            "n_obs": self.n_obs,
        }


def fit_ols_factor_model(
    asset_returns: Sequence[float] | np.ndarray,
    factor_matrix: Sequence[Sequence[float]] | Sequence[float] | np.ndarray,
) -> OlsFactorModel:
    """Fit ``asset_returns = alpha + factor_matrix @ betas + eps`` via ``np.linalg.lstsq``.

    Fails closed with ``ValueError`` on non-finite inputs, mismatched lengths,
    insufficient degrees of freedom (``n_obs <= n_factors + 1``), or
    rank-deficient / constant / collinear factor columns.
    """
    y = _as_finite_1d_array(asset_returns, "asset_returns")
    x = _as_finite_2d_factors(factor_matrix, "factor_matrix")
    n_obs, n_factors = x.shape
    if y.shape[0] != n_obs:
        raise ValueError(
            f"asset_returns length ({y.shape[0]}) != factor_matrix rows ({n_obs})"
        )
    n_params = n_factors + 1
    if n_obs <= n_params:
        raise ValueError(
            f"insufficient observations ({n_obs}) for {n_factors} factor(s); "
            f"need at least {n_params + 1}"
        )

    # Scale-invariant rank check catches constant or collinear factor columns.
    # Shift by first row before centering so IEEE-754 constant arrays like [0.05]*n
    # yield exact zeros instead of ~1e-17 rounding noise.
    if np.any(np.all(x == x[0:1, :], axis=0)):
        raise ValueError("factor_matrix is rank-deficient (constant factor column)")
    x_shifted = x - x[0:1, :]
    x_centered = x_shifted - np.mean(x_shifted, axis=0, keepdims=True)
    col_norms = np.linalg.norm(x_centered, axis=0)
    if np.any(col_norms <= 0.0):
        raise ValueError("factor_matrix is rank-deficient (constant factor column)")
    x_scaled = x_centered / col_norms
    s_vals = np.linalg.svd(x_scaled, compute_uv=False)
    if s_vals.size < n_factors or s_vals[-1] <= _RANK_TOL * max(float(s_vals[0]), 1.0):
        raise ValueError("factor_matrix is rank-deficient (collinear factor columns)")

    # Centering improves conditioning when factor magnitudes are small.
    x_mean = np.mean(x, axis=0)
    y_mean = float(np.mean(y))
    y_centered = y - y_mean
    scaled_betas, _, rank, _ = np.linalg.lstsq(x_scaled, y_centered, rcond=None)
    if rank < n_factors or not np.all(np.isfinite(scaled_betas)):
        raise ValueError("factor_matrix is rank-deficient")

    betas = scaled_betas / col_norms
    alpha = float(y_mean - float(x_mean @ betas))
    if not math.isfinite(alpha) or not np.all(np.isfinite(betas)):
        raise ValueError("OLS produced non-finite coefficients")

    fitted = alpha + x @ betas
    residuals = y - fitted
    ss_res = float(np.dot(residuals, residuals))
    ss_tot = float(np.dot(y_centered, y_centered))
    if ss_tot <= 0.0:
        r_squared = 0.0
    else:
        r_squared = max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    df_resid = n_obs - n_params
    residual_std = math.sqrt(max(0.0, ss_res) / df_resid)

    return OlsFactorModel(
        alpha=alpha,
        betas=tuple(float(b) for b in betas),
        r_squared=float(r_squared),
        residual_std=float(residual_std),
        n_obs=int(n_obs),
    )


def compute_abnormal_returns(
    asset_returns: Sequence[float] | np.ndarray,
    factor_matrix: Sequence[Sequence[float]] | Sequence[float] | np.ndarray,
    model: OlsFactorModel,
) -> np.ndarray:
    """Compute ``asset_returns - (alpha + factor_matrix @ betas)`` fail-closed."""
    y = _as_finite_1d_array(asset_returns, "asset_returns")
    x = _as_finite_2d_factors(factor_matrix, "factor_matrix")
    if y.size == 0:
        raise ValueError("asset_returns must be non-empty")
    if y.shape[0] != x.shape[0]:
        raise ValueError(
            f"asset_returns length ({y.shape[0]}) != factor_matrix rows ({x.shape[0]})"
        )
    betas = _as_finite_1d_array(model.betas, "model.betas")
    alpha = _as_finite_float(model.alpha, "model.alpha")
    if x.shape[1] != betas.shape[0]:
        raise ValueError(
            f"factor_matrix columns ({x.shape[1]}) != model betas ({betas.shape[0]})"
        )
    expected = alpha + x @ betas
    abnormal = y - expected
    if not np.all(np.isfinite(abnormal)):
        raise ValueError("abnormal returns contain non-finite values")
    return abnormal


def sum_car(abnormal_returns: Sequence[float] | np.ndarray) -> float:
    """Sum event-window abnormal returns into a cumulative abnormal return (CAR)."""
    arr = _as_finite_1d_array(abnormal_returns, "abnormal_returns")
    if arr.size == 0:
        raise ValueError("abnormal_returns must be non-empty")
    total = float(np.sum(arr))
    if not math.isfinite(total):
        raise ValueError("CAR sum is non-finite")
    return total


def _betacf(a: float, b: float, x: float) -> float:
    """Evaluate continued fraction for incomplete beta via modified Lentz method."""
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _BETACF_FPMIN:
        d = _BETACF_FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, _BETACF_MAX_ITER + 1):
        m2 = 2 * m
        # Even step
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < _BETACF_FPMIN:
            d = _BETACF_FPMIN
        c = 1.0 + aa / c
        if abs(c) < _BETACF_FPMIN:
            c = _BETACF_FPMIN
        d = 1.0 / d
        h *= d * c
        # Odd step
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < _BETACF_FPMIN:
            d = _BETACF_FPMIN
        c = 1.0 + aa / c
        if abs(c) < _BETACF_FPMIN:
            c = _BETACF_FPMIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _BETACF_EPS:
            return h
    raise RuntimeError(
        f"incomplete beta continued fraction failed to converge for a={a}, b={b}, x={x}"
    )


def _regularized_incomplete_beta(
    a: float, b: float, x: float, *, one_minus_x: float | None = None
) -> float:
    """Compute regularized incomplete beta ``I_x(a, b)`` with high tail accuracy."""
    if x <= 0.0:
        return 0.0
    omx = (1.0 - x) if one_minus_x is None else one_minus_x
    if omx <= 0.0 or x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(omx)
    )
    bt = 0.0 if log_bt < -745.0 else math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        val = bt * _betacf(a, b, x) / a
    else:
        val = 1.0 - bt * _betacf(b, a, omx) / b
    return max(0.0, min(1.0, val))


def student_t_two_sided_p(t_stat: float, df: int) -> float:
    """Exact two-sided Student-t p-value via regularized incomplete beta (pure stdlib)."""
    t_val = _as_finite_float(t_stat, "t_stat")
    df_int = _as_int(df, "df")
    if df_int < 1:
        raise ValueError(f"df must be >= 1, got {df_int}")
    if t_val == 0.0:
        return 1.0
    df_f = float(df_int)
    abs_t = abs(t_val)
    # Use ratio form to prevent overflow when |t| is very large.
    if abs_t > 1e150:
        return 0.0
    t2 = abs_t * abs_t
    denom = df_f + t2
    x = df_f / denom
    one_minus_x = t2 / denom
    return _regularized_incomplete_beta(0.5 * df_f, 0.5, x, one_minus_x=one_minus_x)


@dataclass(frozen=True)
class TTestResult:
    """One-sample Student-t test summary (JSON-safe, never emits NaN/Inf)."""

    n: int
    mean: float | None
    std: float | None
    t_stat: float | None
    p_value: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def ttest_1samp(
    values: Sequence[float] | np.ndarray,
    popmean: float = 0.0,
) -> TTestResult:
    """Two-sided one-sample Student-t test with exact small-df p-values.

    Returns ``t_stat=None, p_value=None`` when ``n < 2`` or sample variance is
    zero (fail-closed against undefined/infinite statistics).
    """
    arr = _as_finite_1d_array(values, "values")
    mu0 = _as_finite_float(popmean, "popmean")
    n = int(arr.size)
    if n == 0:
        return TTestResult(n=0, mean=None, std=None, t_stat=None, p_value=None)
    mean = float(np.mean(arr))
    if n == 1:
        return TTestResult(n=1, mean=mean, std=None, t_stat=None, p_value=None)
    if np.all(arr == arr[0]):
        return TTestResult(n=n, mean=float(arr[0]), std=0.0, t_stat=None, p_value=None)
    std = float(np.std(arr - arr[0], ddof=1))
    if not math.isfinite(std) or std <= 0.0:
        return TTestResult(n=n, mean=mean, std=0.0, t_stat=None, p_value=None)
    se = std / math.sqrt(n)
    t_stat = (mean - mu0) / se
    if not math.isfinite(t_stat):
        return TTestResult(n=n, mean=mean, std=std, t_stat=None, p_value=None)
    p_val = student_t_two_sided_p(t_stat, n - 1)
    return TTestResult(n=n, mean=mean, std=std, t_stat=float(t_stat), p_value=p_val)


@dataclass(frozen=True)
class BootstrapCI:
    """Percentile bootstrap confidence interval for the sample mean."""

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
    """Deterministic percentile bootstrap CI for the mean using ``default_rng``."""
    arr = _as_finite_1d_array(values, "values")
    if arr.size == 0:
        raise ValueError("bootstrap_ci requires at least 1 observation")
    resamples = _as_int(n_resamples, "n_resamples")
    if resamples < 1:
        raise ValueError(f"n_resamples must be >= 1, got {resamples}")
    alpha_f = _as_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")
    seed_i = _as_int(seed, "seed")

    n = int(arr.size)
    estimate = float(np.mean(arr))
    if n == 1 or np.all(arr == arr[0]):
        val = float(arr[0])
        return BootstrapCI(
            n=n,
            estimate=val,
            lower=val,
            upper=val,
            alpha=alpha_f,
            n_resamples=resamples,
            std_error=0.0,
            seed=seed_i,
        )

    rng = np.random.default_rng(seed_i)
    boot_means = np.empty(resamples, dtype=float)
    batch_size = max(1, min(resamples, 500_000 // n))
    pos = 0
    while pos < resamples:
        take = min(batch_size, resamples - pos)
        idx = rng.integers(0, n, size=(take, n))
        boot_means[pos : pos + take] = arr[idx].mean(axis=1)
        pos += take

    lower = float(np.quantile(boot_means, alpha_f / 2.0))
    upper = float(np.quantile(boot_means, 1.0 - alpha_f / 2.0))
    se = float(np.std(boot_means, ddof=1)) if resamples >= 2 else 0.0
    return BootstrapCI(
        n=n,
        estimate=estimate,
        lower=lower,
        upper=upper,
        alpha=alpha_f,
        n_resamples=resamples,
        std_error=se,
        seed=seed_i,
    )


@dataclass(frozen=True)
class MatchedNullResult:
    """Stratified matched random null result with explicit fallback disclosure."""

    status: str
    n_events_input: int
    n_events_matched: int
    exact_matched_count: int
    fallback_count: int
    fallback_breakdown: dict[str, int]
    skipped_count: int
    n_draws: int
    seed: int
    observed_mean: float | None
    null_mean: float | None
    null_std: float | None
    null_ci_lower: float | None
    null_ci_upper: float | None
    spread: float | None
    p_value: float | None
    limiter: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "n_events_input": self.n_events_input,
            "n_events_matched": self.n_events_matched,
            "exact_matched_count": self.exact_matched_count,
            "fallback_count": self.fallback_count,
            "fallback_breakdown": dict(self.fallback_breakdown),
            "skipped_count": self.skipped_count,
            "n_draws": self.n_draws,
            "seed": self.seed,
            "observed_mean": self.observed_mean,
            "null_mean": self.null_mean,
            "null_std": self.null_std,
            "null_ci_lower": self.null_ci_lower,
            "null_ci_upper": self.null_ci_upper,
            "spread": self.spread,
            "p_value": self.p_value,
            "limiter": self.limiter,
        }


def _extract_stratum_record(item: Mapping[str, Any], label: str) -> tuple[str, str, str, str, float]:
    if not isinstance(item, Mapping):
        raise ValueError(f"{label} items must be mappings")
    session = str(item.get("session", "")).strip()
    direction = str(item.get("direction", "")).strip().lower()
    if not session or not direction:
        raise ValueError(f"{label} item requires non-empty 'session' and 'direction'")
    cap_tier = str(item.get("cap_tier") or "etf_or_unknown").strip().lower()
    sector = str(item.get("sector") or "unknown").strip().lower()
    value = _as_finite_float(item.get("value"), f"{label}.value")
    return session, cap_tier, sector, direction, value


def matched_random_null(
    events: Sequence[Mapping[str, Any]],
    peer_pool: Sequence[Mapping[str, Any]],
    *,
    n_draws: int = 1000,
    seed: int = 0,
    allow_fallback: bool = True,
    min_bucket_size: int = 2,
) -> MatchedNullResult:
    """Stratified Monte Carlo random null matching ``session x cap_tier/sector x direction``.

    Requires at least ``min_bucket_size`` (default 2) peers in a stratum.
    Never silently pools sparse buckets: every fallback match is disclosed in
    ``fallback_count`` and ``fallback_breakdown``; unmatched events are counted
    in ``skipped_count``. Empirical two-sided p-value uses ``(exceed + 1) / (n_draws + 1)``.
    """
    draws = _as_int(n_draws, "n_draws")
    if draws < 1:
        raise ValueError(f"n_draws must be >= 1, got {draws}")
    seed_i = _as_int(seed, "seed")
    min_peers = _as_int(min_bucket_size, "min_bucket_size")
    if min_peers < 2:
        raise ValueError(f"min_bucket_size must be >= 2, got {min_peers}")

    exact_buckets: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)
    cap_buckets: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    sector_buckets: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    session_dir_buckets: dict[tuple[str, str], list[float]] = defaultdict(list)

    for raw_peer in peer_pool:
        session, cap_tier, sector, direction, val = _extract_stratum_record(
            raw_peer, "peer_pool"
        )
        exact_buckets[(session, cap_tier, sector, direction)].append(val)
        cap_buckets[(session, cap_tier, direction)].append(val)
        sector_buckets[(session, sector, direction)].append(val)
        session_dir_buckets[(session, direction)].append(val)

    exact_matched = 0
    fallback_breakdown: dict[str, int] = {}
    skipped = 0
    matched_values: list[float] = []
    matched_pools: list[np.ndarray] = []

    parsed_events = [_extract_stratum_record(e, "events") for e in events]
    for session, cap_tier, sector, direction, val in parsed_events:
        pool = exact_buckets.get((session, cap_tier, sector, direction))
        if pool is not None and len(pool) >= min_peers:
            exact_matched += 1
            matched_values.append(val)
            matched_pools.append(np.asarray(pool, dtype=float))
            continue
        if allow_fallback:
            chosen_name: str | None = None
            chosen_pool: list[float] | None = None
            candidates = (
                ("session_cap_tier_direction", cap_buckets.get((session, cap_tier, direction))),
                ("session_sector_direction", sector_buckets.get((session, sector, direction))),
                ("session_direction", session_dir_buckets.get((session, direction))),
            )
            for level_name, level_pool in candidates:
                if level_pool is not None and len(level_pool) >= min_peers:
                    chosen_name = level_name
                    chosen_pool = level_pool
                    break
            if chosen_name is not None and chosen_pool is not None:
                fallback_breakdown[chosen_name] = fallback_breakdown.get(chosen_name, 0) + 1
                matched_values.append(val)
                matched_pools.append(np.asarray(chosen_pool, dtype=float))
                continue
        skipped += 1

    fallback_count = sum(fallback_breakdown.values())
    n_input = len(parsed_events)
    n_matched = len(matched_values)
    if n_matched == 0:
        limiter = "no_events" if n_input == 0 else "no_stratum_with_min_peers"
        return MatchedNullResult(
            status="insufficient_data",
            n_events_input=n_input,
            n_events_matched=0,
            exact_matched_count=0,
            fallback_count=0,
            fallback_breakdown={},
            skipped_count=skipped,
            n_draws=draws,
            seed=seed_i,
            observed_mean=None,
            null_mean=None,
            null_std=None,
            null_ci_lower=None,
            null_ci_upper=None,
            spread=None,
            p_value=None,
            limiter=limiter,
        )

    rng = np.random.default_rng(seed_i)
    draw_sums = np.zeros(draws, dtype=float)
    for pool_arr in matched_pools:
        picks = rng.integers(0, pool_arr.size, size=draws)
        draw_sums += pool_arr[picks]
    null_means = draw_sums / float(n_matched)

    observed_mean = float(np.mean(matched_values))
    null_mean = float(np.mean(null_means))
    null_std = float(np.std(null_means, ddof=1)) if draws >= 2 else 0.0
    ci_lower = float(np.quantile(null_means, 0.025))
    ci_upper = float(np.quantile(null_means, 0.975))
    spread = observed_mean - null_mean
    exceed = int(
        np.sum(np.abs(null_means - null_mean) >= abs(spread) - 1e-15)
    )
    p_value = float((exceed + 1) / (draws + 1))

    if fallback_count > 0 or skipped > 0:
        status = "ok_with_fallback"
        parts = []
        if fallback_count > 0:
            parts.append(f"fallback_pooled={fallback_count}")
        if skipped > 0:
            parts.append(f"skipped_lt_{min_peers}_peers={skipped}")
        limiter = ",".join(parts)
    else:
        status = "ok"
        limiter = "none"

    return MatchedNullResult(
        status=status,
        n_events_input=n_input,
        n_events_matched=n_matched,
        exact_matched_count=exact_matched,
        fallback_count=fallback_count,
        fallback_breakdown=dict(sorted(fallback_breakdown.items())),
        skipped_count=skipped,
        n_draws=draws,
        seed=seed_i,
        observed_mean=observed_mean,
        null_mean=null_mean,
        null_std=null_std,
        null_ci_lower=ci_lower,
        null_ci_upper=ci_upper,
        spread=spread,
        p_value=p_value,
        limiter=limiter,
    )


@dataclass(frozen=True)
class DeflatedSharpeResult:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio result (per-period SR)."""

    dsr: float | None
    status: str
    z_stat: float | None
    expected_max_sr: float | None
    variance_factor: float | None
    sr_std_error: float | None
    per_period_sr: float | None
    n_obs: int
    n_trials: int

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
    """Compute Deflated Sharpe Ratio using per-period (non-annualized) SR.

    ``kurtosis`` is raw Pearson kurtosis (3.0 for normal returns).
    Requires ``n_obs >= 3`` and ``n_trials >= 1``. Fails closed with
    ``dsr=None, status="invalid_variance"`` when any continuous input is
    non-finite or when the non-normal SR variance denominator is ``<= 0``.
    """
    n_obs_i = _as_int(n_obs, "n_obs")
    if n_obs_i < 3:
        raise ValueError(f"n_obs must be >= 3, got {n_obs_i}")
    n_trials_i = _as_int(n_trials, "n_trials")
    if n_trials_i < 1:
        raise ValueError(f"n_trials must be >= 1, got {n_trials_i}")

    def _invalid(
        *,
        sr_val: float | None = None,
        exp_max: float | None = None,
        var_fac: float | None = None,
        se_val: float | None = None,
    ) -> DeflatedSharpeResult:
        return DeflatedSharpeResult(
            dsr=None,
            status="invalid_variance",
            z_stat=None,
            expected_max_sr=exp_max,
            variance_factor=var_fac,
            sr_std_error=se_val,
            per_period_sr=sr_val,
            n_obs=n_obs_i,
            n_trials=n_trials_i,
        )

    continuous = (per_period_sr, skewness, kurtosis, benchmark_sr)
    if any(not _is_finite_real(v) for v in continuous) or (
        trial_sr_std is not None and not _is_finite_real(trial_sr_std)
    ):
        return _invalid()

    sr = float(per_period_sr)
    skew = float(skewness)
    kurt = float(kurtosis)
    bench = float(benchmark_sr)
    if trial_sr_std is not None:
        sr_scale = float(trial_sr_std)
        if sr_scale < 0.0:
            raise ValueError(f"trial_sr_std must be >= 0, got {sr_scale}")
    else:
        sr_scale = 1.0 / math.sqrt(n_obs_i - 1)

    variance_factor = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr * sr)
    if not math.isfinite(variance_factor) or variance_factor <= 0.0:
        return _invalid(
            sr_val=sr,
            var_fac=variance_factor if math.isfinite(variance_factor) else None,
        )

    if n_trials_i == 1:
        expected_max_sr = bench
    else:
        p1 = 1.0 - 1.0 / n_trials_i
        p2 = 1.0 - 1.0 / (n_trials_i * math.e)
        z_max = (1.0 - _EULER_MASCHERONI) * _STD_NORMAL.inv_cdf(
            p1
        ) + _EULER_MASCHERONI * _STD_NORMAL.inv_cdf(p2)
        expected_max_sr = bench + sr_scale * z_max

    sr_se = math.sqrt(variance_factor / float(n_obs_i - 1))
    if not math.isfinite(sr_se) or sr_se <= 0.0:
        return _invalid(sr_val=sr, exp_max=expected_max_sr, var_fac=variance_factor)

    z_stat = (sr - expected_max_sr) / sr_se
    if not math.isfinite(z_stat):
        return _invalid(
            sr_val=sr,
            exp_max=expected_max_sr,
            var_fac=variance_factor,
            se_val=sr_se,
        )

    dsr = max(0.0, min(1.0, float(_STD_NORMAL.cdf(z_stat))))
    return DeflatedSharpeResult(
        dsr=dsr,
        status="ok",
        z_stat=float(z_stat),
        expected_max_sr=float(expected_max_sr),
        variance_factor=float(variance_factor),
        sr_std_error=float(sr_se),
        per_period_sr=sr,
        n_obs=n_obs_i,
        n_trials=n_trials_i,
    )


@dataclass(frozen=True)
class BenjaminiHochbergResult:
    """Benjamini-Hochberg step-up FDR adjustment output."""

    q_values: tuple[float, ...]
    rejected: tuple[bool, ...]
    alpha: float
    n_tests: int
    n_rejected: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "q_values": list(self.q_values),
            "rejected": list(self.rejected),
            "alpha": self.alpha,
            "n_tests": self.n_tests,
            "n_rejected": self.n_rejected,
        }


def benjamini_hochberg(
    p_values: Sequence[float] | np.ndarray,
    *,
    alpha: float = 0.05,
) -> BenjaminiHochbergResult:
    """Adjust p-values using Benjamini-Hochberg FDR control.

    Rejects booleans, ``NaN``, ``Inf``, or any ``p`` outside ``[0, 1]`` fail-closed
    with ``ValueError``.
    """
    alpha_f = _as_finite_float(alpha, "alpha")
    if not (0.0 < alpha_f < 1.0):
        raise ValueError(f"alpha must lie in (0, 1), got {alpha_f}")

    ps: list[float] = []
    for idx, raw_p in enumerate(p_values):
        p = _as_finite_float(raw_p, f"p_values[{idx}]")
        if p < 0.0 or p > 1.0:
            raise ValueError(f"p_values[{idx}] must be in [0, 1], got {p}")
        ps.append(p)

    m = len(ps)
    if m == 0:
        return BenjaminiHochbergResult(
            q_values=(),
            rejected=(),
            alpha=alpha_f,
            n_tests=0,
            n_rejected=0,
        )

    order = sorted(range(m), key=lambda i: ps[i])
    q_sorted = [0.0] * m
    running_min = 1.0
    for rev_rank in range(m, 0, -1):
        idx = order[rev_rank - 1]
        raw_q = (m * ps[idx]) / float(rev_rank)
        running_min = min(running_min, raw_q)
        q_sorted[rev_rank - 1] = max(0.0, min(1.0, running_min))

    q_values = [0.0] * m
    for pos, orig_idx in enumerate(order):
        q_values[orig_idx] = q_sorted[pos]
    rejected = tuple(q <= alpha_f for q in q_values)
    return BenjaminiHochbergResult(
        q_values=tuple(q_values),
        rejected=rejected,
        alpha=alpha_f,
        n_tests=m,
        n_rejected=sum(1 for flag in rejected if flag),
    )


__all__ = [
    "BenjaminiHochbergResult",
    "BootstrapCI",
    "DeflatedSharpeResult",
    "MatchedNullResult",
    "OlsFactorModel",
    "TTestResult",
    "benjamini_hochberg",
    "bootstrap_ci",
    "compute_abnormal_returns",
    "deflated_sharpe_ratio",
    "fit_ols_factor_model",
    "matched_random_null",
    "student_t_two_sided_p",
    "sum_car",
    "ttest_1samp",
]
