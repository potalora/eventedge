"""Behavioral & regression tests for ``experiments/{_common,stats,trial_ledger}.py``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import NormalDist
import threading
from types import MappingProxyType
from typing import Any

import numpy as np
import pytest

from tests.conftest import assert_worktree_import
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_budget,
)
from tradingagents.strategies.execution.models import CorporateAction, MarketBar
from tradingagents.strategies.experiments._common import (
    BENCHMARK_RETURN_BASIS,
    AuditCorpus,
    _assert_finite_numbers,
    _parse_text_float,
    assert_not_tier1_db,
    assert_sqlite_quick_check,
    build_return_grid,
    classify_cap_tier,
    classify_sqlite_error,
    compute_total_return,
    compute_total_return_components,
    fetch_strict_json,
    fmt_num,
    format_utc_iso,
    from_epoch_us,
    load_readonly_corpus,
    loads_json_strict,
    parse_epoch_ms_utc,
    parse_utc_timestamp,
    require_finite_float,
    to_epoch_us,
    write_report_files,
    xnys_sessions_between,
)
from tradingagents.strategies.experiments.stats import (
    OlsFactorModel,
    benjamini_hochberg,
    bootstrap_ci,
    compute_abnormal_returns,
    deflated_sharpe_ratio,
    fit_ols_factor_model,
    matched_random_null,
    student_t_critical,
    student_t_two_sided_p,
    sum_car,
    summarize_sample,
    ttest_1samp,
)
from tradingagents.strategies.experiments.trial_ledger import (
    TrialRecord,
    append_trial_record,
    export_trial_ledger_jsonl,
    read_trial_ledger,
)
from tradingagents.strategies.metrics.models import SignalMetricRecord
from tradingagents.strategies.metrics.outcomes import OutcomeCalculator
from tradingagents.strategies.state.generation_db import GenerationDB

pytestmark = pytest.mark.usefixtures("block_live_sockets")

PUBLISHED_T_QUANTILES: dict[int, tuple[tuple[float, float], ...]] = {
    1: ((0.50, 1.0), (0.20, 3.077683537175), (0.10, 6.313751514675), (0.05, 12.706204736175), (0.01, 63.656741162872), (0.001, 636.619248768720)),
    2: ((0.50, 0.816496580928), (0.20, 1.885618083164), (0.10, 2.919985580354), (0.05, 4.302652729749), (0.01, 9.924843200918), (0.001, 31.599054576444)),
    5: ((0.50, 0.726686843800), (0.20, 1.475884048824), (0.10, 2.015048373333), (0.05, 2.570581835636), (0.01, 4.032142983555), (0.001, 6.868826625881)),
    10: ((0.50, 0.699812061312), (0.20, 1.372183641110), (0.10, 1.812461122812), (0.05, 2.228138851986), (0.01, 3.169272672617), (0.001, 4.586893858703)),
    30: ((0.50, 0.682755693321), (0.20, 1.310415025391), (0.10, 1.697260886594), (0.05, 2.042272456301), (0.01, 2.749995653567), (0.001, 3.645958635042)),
    120: ((0.50, 0.676539724913), (0.20, 1.288646233656), (0.10, 1.657650899355), (0.05, 1.979930405082), (0.01, 2.617421145107), (0.001, 3.373453768563)),
    1000: ((0.50, 0.674735164607), (0.20, 1.282398721461), (0.10, 1.646378817285), (0.05, 1.962339080826), (0.01, 2.580754698066), (0.001, 3.300282648424)),
}


def test_worktree_import_resolution() -> None:
    assert_worktree_import()


# ---------------------------------------------------------------------------
# stats.py tests
# ---------------------------------------------------------------------------


def test_student_t_p_and_critical_quantiles_float_df_and_large_df() -> None:
    for df, pairs in PUBLISHED_T_QUANTILES.items():
        for expected_p, t_crit in pairs:
            got_pos = student_t_two_sided_p(t_crit, df)
            got_neg = student_t_two_sided_p(-t_crit, df)
            assert abs(got_pos - expected_p) <= 1e-7, (df, expected_p, got_pos)
            assert got_pos == pytest.approx(got_neg, abs=1e-15)
            assert student_t_critical(expected_p, df) == pytest.approx(t_crit, rel=1e-8)

    # Closed forms: Cauchy (df=1) and df=2
    assert student_t_two_sided_p(0.0, 5) == 1.0
    assert student_t_two_sided_p(1e200, 10) == 0.0
    for t_val in (1e-6, 0.25, 1.75, 8.5):
        assert student_t_two_sided_p(t_val, 1) == pytest.approx(1.0 - (2.0 / math.pi) * math.atan(t_val), abs=1e-12)
        assert student_t_two_sided_p(t_val, 2) == pytest.approx(1.0 - t_val / math.sqrt(2.0 + t_val * t_val), abs=1e-12)

    # Continuous float df (reproduces Welch audit case a=[0,1], b=[4,4.9] -> df~1.978, p~0.028513)
    a, b = np.array([0.0, 1.0]), np.array([4.0, 4.9])
    va, vb = float(np.var(a, ddof=1)), float(np.var(b, ddof=1))
    se2 = va / 2.0 + vb / 2.0
    welch_t = float(np.mean(a) - np.mean(b)) / math.sqrt(se2)
    welch_df = (se2 * se2) / ((va / 2.0) ** 2 + (vb / 2.0) ** 2)
    assert student_t_two_sided_p(welch_t, welch_df) == pytest.approx(0.02851326, abs=1e-6)
    c_frac = student_t_critical(0.05, 1.978)
    assert student_t_two_sided_p(c_frac, 1.978) == pytest.approx(0.05, abs=1e-12)
    assert student_t_critical(0.05, 2) > 2.0 * 1.96

    # Large-df catastrophic cancellation & 1.0 saturation regression (P0-8)
    norm_p_196 = 2.0 * NormalDist().cdf(-1.96)
    for huge_df in (1e8, 10**16, 10**17, 10**19, 10**400):
        assert student_t_two_sided_p(1.96, huge_df) == pytest.approx(norm_p_196, abs=1e-7)
    expected_tail_10 = math.erfc(10.0 / math.sqrt(2.0))
    assert expected_tail_10 > 0.0
    assert student_t_two_sided_p(10.0, 10**19) == pytest.approx(expected_tail_10, rel=1e-12)
    assert student_t_two_sided_p(10.0, 1.01e8) == pytest.approx(expected_tail_10, rel=1e-12)
    crit_1e20 = student_t_critical(1e-20, 1e9)
    p_1e20 = student_t_two_sided_p(crit_1e20, 1e9)
    assert p_1e20 > 0.0 and p_1e20 == pytest.approx(1e-20, rel=1e-12)
    assert student_t_critical(0.05, 10**400) == pytest.approx(NormalDist().inv_cdf(0.975), abs=1e-12)

    for bad_df in (0, -3, 0.0, -0.5, float("nan"), float("inf"), True, np.bool_(True)):
        with pytest.raises(ValueError):
            student_t_two_sided_p(1.5, bad_df)  # type: ignore[arg-type]
    for bad_t in (float("nan"), float("inf"), float("-inf"), False, 10**400):
        with pytest.raises(ValueError):
            student_t_two_sided_p(bad_t, 5)  # type: ignore[arg-type]
    for bad_alpha in (0.0, 1.0, -0.1, float("nan"), True):
        with pytest.raises(ValueError):
            student_t_critical(bad_alpha, 5)  # type: ignore[arg-type]


def test_fit_ols_factor_model_recovers_parameters_and_fails_closed() -> None:
    rng = np.random.default_rng(42)
    x = rng.normal(0.0, 0.01, size=(60, 3))
    true_alpha, true_betas = 0.0005, np.array([1.2, -0.4, 0.7])
    y_exact = true_alpha + x @ true_betas
    m_exact = fit_ols_factor_model(y_exact, x)
    assert m_exact.alpha == pytest.approx(true_alpha, abs=1e-12)
    assert np.allclose(m_exact.betas, true_betas, atol=1e-10)
    assert m_exact.r_squared == pytest.approx(1.0, abs=1e-12)
    assert m_exact.residual_std == pytest.approx(0.0, abs=1e-12)
    assert m_exact.n_obs == 60

    f1 = rng.normal(0.0, 1e-4, size=40)
    assert fit_ols_factor_model(2e-5 + 1.5 * f1, f1).betas[0] == pytest.approx(1.5, rel=1e-9)

    y_noisy = y_exact + rng.normal(0.0, 0.003, size=60)
    m_noisy = fit_ols_factor_model(y_noisy, x)
    design = np.column_stack([np.ones(60), x])
    coef_ref = np.linalg.solve(design.T @ design, design.T @ y_noisy)
    resid_ref = y_noisy - design @ coef_ref
    assert m_noisy.alpha == pytest.approx(coef_ref[0], abs=1e-12)
    assert np.allclose(m_noisy.betas, coef_ref[1:], atol=1e-10)
    assert m_noisy.residual_std == pytest.approx(math.sqrt(float(resid_ref @ resid_ref) / 56), abs=1e-12)

    x_evt = np.array([[0.01, 0.0, -0.01], [-0.005, 0.002, 0.004]])
    shocks = np.array([0.015, -0.003])
    ar = compute_abnormal_returns(true_alpha + x_evt @ true_betas + shocks, x_evt, m_exact)
    assert np.allclose(ar, shocks, atol=1e-12)
    assert sum_car(ar) == pytest.approx(0.012, abs=1e-12)

    collinear = np.array([[0.01, 0.02], [0.02, 0.04], [0.03, 0.06], [0.04, 0.08], [0.05, 0.10]])
    y5 = np.array([0.01, 0.02, 0.03, 0.04, 0.05])
    with pytest.raises(ValueError, match="rank-deficient"):
        fit_ols_factor_model(y5, collinear)
    with pytest.raises(ValueError, match="constant"):
        fit_ols_factor_model(y5, np.full((5, 1), 0.05))
    with pytest.raises(ValueError, match="insufficient"):
        fit_ols_factor_model([0.01, 0.02], [0.01, 0.03])
    with pytest.raises(ValueError, match="length"):
        fit_ols_factor_model([0.01, 0.02, 0.03, 0.04], [0.01, 0.02, 0.03])
    with pytest.raises(ValueError, match="non-finite"):
        fit_ols_factor_model([0.01, float("nan"), 0.03, 0.04], [0.01, 0.02, 0.03, 0.05])
    with pytest.raises(ValueError, match="booleans"):
        fit_ols_factor_model([True, False, True, False], [0.01, 0.02, 0.03, 0.04])

    model = OlsFactorModel(0.0, (1.0,), 1.0, 0.0, 10)
    with pytest.raises(ValueError):
        compute_abnormal_returns([], np.empty((0, 1)), model)
    with pytest.raises(ValueError):
        compute_abnormal_returns([0.01], [[0.01, 0.02]], model)
    with pytest.raises(ValueError):
        sum_car([])
    with pytest.raises(ValueError):
        sum_car([0.01, float("inf")])


def test_ttest_bootstrap_and_summarize_sample_including_overflow() -> None:
    assert ttest_1samp([]).mean is None
    assert ttest_1samp([0.02]).t_stat is None
    const = ttest_1samp([0.05, 0.05, 0.05])
    assert const.std == 0.0 and const.t_stat is None

    vals = [0.01, 0.02, 0.03, 0.04, 0.05, 0.06]
    res = ttest_1samp(vals)
    exp_std = math.sqrt(sum((v - 0.035) ** 2 for v in vals) / 5)
    exp_t = 0.035 / (exp_std / math.sqrt(6))
    assert res.mean == pytest.approx(0.035) and res.std == pytest.approx(exp_std)
    assert res.t_stat == pytest.approx(exp_t) and res.p_value == pytest.approx(student_t_two_sided_p(exp_t, 5))

    # Overflow regressions: never report bogus std=0.0 or emit inf/nan.
    ext = ttest_1samp([-1e308, 1e308])
    assert ext.mean == 0.0 and ext.std is not None and math.isfinite(ext.std) and ext.std > 1e308
    assert ext.t_stat == 0.0 and ext.p_value == 1.0
    ext_ovf = ttest_1samp([-1.5e308, 1.5e308])
    assert ext_ovf.std is None and ext_ovf.t_stat is None and ext_ovf.p_value is None

    ci_a = bootstrap_ci(vals, n_resamples=500, seed=7)
    assert ci_a == bootstrap_ci(vals, n_resamples=500, seed=7)
    assert ci_a.lower < ci_a.estimate < ci_a.upper
    assert bootstrap_ci([0.04], n_resamples=100, seed=0).lower == pytest.approx(0.04)

    ci_ext = bootstrap_ci([1e308, 1e308, -1e308], n_resamples=200, seed=5)
    assert all(math.isfinite(x) for x in (ci_ext.estimate, ci_ext.lower, ci_ext.upper, ci_ext.std_error))
    json.dumps(ci_ext.to_dict(), allow_nan=False)

    # summarize_sample exact small-n noise floor & JSON safety
    s_empty = summarize_sample([])
    assert s_empty["status"] == "insufficient_data" and s_empty["limiter"] == "no_observations"
    s_one = summarize_sample([0.05], n_resamples=50)
    assert s_one["status"] == "insufficient_data" and s_one["limiter"] == "n_lt_2" and s_one["noise_floor"] is None
    s_const = summarize_sample([0.05, 0.05, 0.05], n_resamples=50)
    assert s_const["status"] == "degenerate_variance" and s_const["limiter"] == "zero_sample_variance"
    s_small = summarize_sample([0.01, 0.03, 0.05], alpha=0.05, seed=1, n_resamples=200)
    assert s_small["status"] == "ok"
    assert s_small["noise_floor"] == pytest.approx(student_t_critical(0.05, 2) * s_small["std"] / math.sqrt(3))
    assert s_small["sharpe"] == pytest.approx(s_small["mean"] / s_small["std"])
    s_ovf = summarize_sample([-1.5e308, 1.5e308], n_resamples=50, seed=0)
    assert s_ovf["status"] == "degenerate_variance" and s_ovf["limiter"] == "numeric_overflow"
    json.dumps(s_ovf, allow_nan=False)


def test_matched_random_null_fallback_none_rejection_and_self_exclusion() -> None:
    peers = [
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": -0.002},
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.001},
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.000},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": -0.001},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.002},
        {"session": "2026-01-07", "cap_tier": "large", "sector": "industrials", "direction": "long", "value": 0.000},
        {"session": "2026-01-07", "cap_tier": "large", "sector": "energy", "direction": "long", "value": 0.001},
    ]
    exact = [
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.08},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.07},
    ]
    res_ex = matched_random_null(exact, peers, n_draws=300, seed=11)
    assert res_ex.status == "ok" and res_ex.exact_matched_count == 2 and res_ex.p_value == pytest.approx(1.0 / 301.0)
    assert res_ex == matched_random_null(exact, peers, n_draws=300, seed=11)

    sparse = exact + [
        {"session": "2026-01-07", "cap_tier": "large", "sector": "industrials", "direction": "long", "value": 0.05},
        {"session": "2026-01-08", "cap_tier": "micro", "sector": "tech", "direction": "short", "value": 0.02},
    ]
    res_fb = matched_random_null(sparse, peers, n_draws=100, seed=3, allow_fallback=True)
    assert res_fb.status == "ok_with_fallback" and res_fb.fallback_breakdown == {"session_cap_tier_direction": 1} and res_fb.skipped_count == 1
    assert matched_random_null(sparse, peers, n_draws=100, seed=3, allow_fallback=False).skipped_count == 2

    # Reject None / non-string session & direction (never stringify "None").
    for bad_item in (
        {"session": None, "direction": "long", "value": 0.01},
        {"session": "2026-01-05", "direction": None, "value": 0.01},
        {"session": 20260105, "direction": "long", "value": 0.01},
    ):
        with pytest.raises(ValueError):
            matched_random_null([bad_item], peers, n_draws=10)

    # Self-ticker exclusion: 2-ticker bucket shrinks to 1 peer after removing self -> skipped!
    two_ticker_peers = [
        {"session": "2026-01-05", "ticker": "AAPL", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 10.0},
        {"session": "2026-01-05", "ticker": "MSFT", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.0},
    ]
    evt_aapl = [{"session": "2026-01-05", "ticker": "AAPL", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 10.0}]
    assert matched_random_null(evt_aapl, two_ticker_peers, n_draws=50, min_bucket_size=2).status == "insufficient_data"

    # 3-ticker bucket excludes AAPL's extreme value 10.0 from null draws.
    three_ticker_peers = two_ticker_peers + [
        {"session": "2026-01-05", "ticker": "GOOG", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.0},
    ]
    res_self = matched_random_null(evt_aapl, three_ticker_peers, n_draws=100, seed=1, min_bucket_size=2)
    assert res_self.status == "ok" and res_self.null_mean == 0.0 and res_self.spread == pytest.approx(10.0)


def test_deflated_sharpe_and_benjamini_hochberg() -> None:
    sr, t_obs, skew, kurt = 0.15, 252, -0.3, 4.5
    r1 = deflated_sharpe_ratio(sr, t_obs, n_trials=1, skewness=skew, kurtosis=kurt)
    var_fac = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    assert r1.status == "ok" and r1.dsr == pytest.approx(NormalDist().cdf(sr / math.sqrt(var_fac / (t_obs - 1))), abs=1e-12)
    r10 = deflated_sharpe_ratio(sr, t_obs, n_trials=10, skewness=skew, kurtosis=kurt)
    r100 = deflated_sharpe_ratio(sr, t_obs, n_trials=100, skewness=skew, kurtosis=kurt)
    assert r1.dsr is not None and r10.dsr is not None and r100.dsr is not None and r1.dsr > r10.dsr > r100.dsr

    # Impossible Pearson kurtosis (< 1.0 or < skew^2 + 1) and huge n_trials / n_obs (no OverflowError).
    assert deflated_sharpe_ratio(0.0, 50, n_trials=2, kurtosis=-10.0).status == "invalid_variance"
    assert deflated_sharpe_ratio(0.0, 50, n_trials=2, kurtosis=0.5).status == "invalid_variance"
    assert deflated_sharpe_ratio(0.1, 50, n_trials=2, skewness=1.0, kurtosis=1.5).status == "invalid_variance"
    assert deflated_sharpe_ratio(0.1, 50, n_trials=2, skewness=0.0, kurtosis=1.0).status == "ok"
    assert deflated_sharpe_ratio(0.2, 50, n_trials=10**400).status == "invalid_variance"
    assert deflated_sharpe_ratio(0.2, 10**400, n_trials=2).status == "invalid_variance"
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert deflated_sharpe_ratio(bad, 50, n_trials=2).status == "invalid_variance"

    ps = [0.23, 0.001, 0.041, 0.80, 0.008, 0.039]
    bh = benjamini_hochberg(ps, alpha=0.05)
    assert np.allclose(bh.q_values, [0.276, 0.006, 0.0615, 0.80, 0.024, 0.0615], atol=1e-12)
    assert bh.rejected == (False, True, False, False, True, False)

    # n_tests family scaling
    bh_fam = benjamini_hochberg([0.01], alpha=0.05, n_tests=10)
    assert bh_fam.q_values == (pytest.approx(0.10),) and bh_fam.rejected == (False,) and bh_fam.n_tests == 10
    assert benjamini_hochberg([0.0, 0.01], alpha=0.05, n_tests=10**400).q_values == (0.0, 1.0)
    with pytest.raises(ValueError):
        benjamini_hochberg([0.01, 0.02], n_tests=1)
    for bad_list in ([float("nan")], [float("inf")], [-0.001], [1.001], [True]):
        with pytest.raises(ValueError):
            benjamini_hochberg(bad_list)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# trial_ledger.py (SQLite append-only) tests
# ---------------------------------------------------------------------------


def _make_record(
    trial_id: str,
    *,
    sr: float | None = 0.15,
    p: float | None = 0.01,
    n_obs: int = 60,
    h: int = 1,
    recorded_at: str = "2026-06-01T20:00:00Z",
    metadata: dict[str, Any] | None = None,
) -> TrialRecord:
    return TrialRecord(
        trial_id=trial_id,
        recorded_at=recorded_at,
        experiment_kind="offline_audit",
        label=f"run_{trial_id}",
        git_commit="09b2763e",
        config_sha256="a" * 64,
        dataset_fingerprint="b" * 64,
        n_obs=n_obs,
        primary_metric=0.012,
        sharpe=sr,
        p_value=p,
        hypothesis_count=h,
        metadata={"horizon": 5} if metadata is None else metadata,
    )


def test_sqlite_trial_ledger_append_read_bh_total_trials_and_concurrency(tmp_path: Path) -> None:
    ledger = tmp_path / "trial_ledger.sqlite3"
    append_trial_record(ledger, _make_record("t1", sr=0.25, p=0.004, h=2))
    s1 = read_trial_ledger(ledger, alpha=0.05)
    assert s1.total_records == 1 and s1.total_trials == 2
    dsr_first = s1.entries[0].deflated_sharpe
    assert dsr_first is not None and dsr_first.dsr is not None

    append_trial_record(ledger, _make_record("t2", sr=0.02, p=0.45, h=8))
    append_trial_record(ledger, _make_record("t3", sr=0.30, p=None, n_obs=2, h=1))
    s2 = read_trial_ledger(ledger, alpha=0.05)
    assert s2.total_records == 3 and s2.total_trials == 11 and s2.n_p_values == 2
    assert s2.entries[0].deflated_sharpe is not None and s2.entries[0].deflated_sharpe.dsr is not None
    assert s2.entries[0].deflated_sharpe.dsr < dsr_first.dsr
    # BH-FDR scales by total_trials=11 (11 * 0.004 / 1 = 0.044), not len(p_vals)=2!
    assert s2.entries[0].bh_q_value == pytest.approx(0.044)
    assert s2.entries[0].bh_rejected is True
    assert s2.entries[1].bh_rejected is False
    assert s2.entries[2].deflated_sharpe is None and s2.entries[2].bh_q_value is None
    json.dumps(s2.to_dict(), allow_nan=False)

    # Single record with hypothesis_count=10, p=0.01 -> q=0.10, NOT rejected!
    h10 = tmp_path / "h10.sqlite3"
    append_trial_record(h10, _make_record("single10", p=0.01, h=10))
    sh = read_trial_ledger(h10, alpha=0.05)
    assert sh.entries[0].bh_q_value == pytest.approx(0.10) and sh.entries[0].bh_rejected is False

    # Duplicate trial_id rejected without inflating total_trials.
    with pytest.raises(ValueError, match="duplicate trial_id: t1"):
        append_trial_record(ledger, _make_record("t1", p=0.01, h=5))
    assert read_trial_ledger(ledger).total_trials == 11

    # Export to strict JSONL round-trips cleanly.
    exported = tmp_path / "export.jsonl"
    export_trial_ledger_jsonl(ledger, exported)
    lines = exported.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3 and [TrialRecord.from_dict(loads_json_strict(l)).trial_id for l in lines] == ["t1", "t2", "t3"]

    # Concurrent appends to a brand-new SQLite ledger succeed cleanly.
    conc = tmp_path / "concurrent.sqlite3"
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: append_trial_record(conc, _make_record(f"c{i}", p=0.2)), range(24)))
    sc = read_trial_ledger(conc)
    assert sc.total_records == 24 and sc.total_trials == 24


def test_sqlite_trial_ledger_triggers_immutability_isolation_and_fail_closed(tmp_path: Path) -> None:
    # Deep metadata immutability (MappingProxyType + tuples).
    rec = _make_record("imm", metadata={"trial_sr_std": 0.1, "nested": {"x": [1, 2]}})
    assert isinstance(rec.metadata, MappingProxyType)
    assert isinstance(rec.metadata["nested"], MappingProxyType)
    assert isinstance(rec.metadata["nested"]["x"], tuple)
    with pytest.raises(TypeError):
        rec.metadata["trial_sr_std"] = -99.0  # type: ignore[index]
    with pytest.raises(TypeError):
        rec.metadata["nested"]["x"] = 99  # type: ignore[index]

    # Explicit None values in DSR metadata fall back cleanly to defaults.
    none_meta_db = tmp_path / "none_meta.sqlite3"
    append_trial_record(
        none_meta_db,
        _make_record("nm", sr=0.2, metadata={"skewness": None, "kurtosis": None, "benchmark_sr": None, "trial_sr_std": None}),
    )
    nm_dsr = read_trial_ledger(none_meta_db).entries[0].deflated_sharpe
    assert nm_dsr is not None and nm_dsr.status == "ok" and nm_dsr.dsr is not None

    # Non-numeric skewness still fails closed to status="invalid_variance" without crashing read.
    bad_skew_db = tmp_path / "bad_skew.sqlite3"
    append_trial_record(bad_skew_db, _make_record("bsk", sr=0.2, metadata={"skewness": "not-a-number"}))
    bsk_dsr = read_trial_ledger(bad_skew_db).entries[0].deflated_sharpe
    assert bsk_dsr is not None and bsk_dsr.dsr is None and bsk_dsr.status == "invalid_variance"

    # Append-only triggers abort UPDATE and DELETE.
    with sqlite3.connect(str(none_meta_db)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE trials SET label = 'tampered' WHERE trial_id = 'nm'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM trials WHERE trial_id = 'nm'")

    # Tier-1 DB isolation: generation.sqlite3 basename, dangling symlink, Tier-1 table overlap.
    with pytest.raises(ValueError, match="Tier-1"):
        append_trial_record(tmp_path / "generation.sqlite3", _make_record("g1"))
    dangling = tmp_path / "sneaky_link.sqlite3"
    dangling.symlink_to(tmp_path / "generation.sqlite3")
    with pytest.raises(ValueError, match="symlink"):
        append_trial_record(dangling, _make_record("g2"))
    with pytest.raises(ValueError, match="Tier-1"):
        assert_not_tier1_db(dangling, reject_symlink=False)

    tier1_copy = tmp_path / "disguised.sqlite3"
    with sqlite3.connect(str(tier1_copy)) as conn:
        conn.execute("CREATE TABLE lots (lot_id TEXT PRIMARY KEY)")
    with pytest.raises(ValueError, match="Tier-1"):
        append_trial_record(tier1_copy, _make_record("g3"))

    # Reject symlinks, legacy JSONL text files, FIFOs, and missing trials table.
    legacy = tmp_path / "legacy.jsonl"
    legacy.write_text('{"trial_id":"old"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="not a SQLite"):
        read_trial_ledger(legacy)
    with pytest.raises(ValueError, match="not a SQLite"):
        append_trial_record(legacy, _make_record("new"))

    fifo = tmp_path / "pipe.sqlite3"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="not a regular file"):
        read_trial_ledger(fifo)

    empty = tmp_path / "empty.sqlite3"
    empty.write_bytes(b"")
    assert read_trial_ledger(empty).total_records == 0

    wrong_db = tmp_path / "other.sqlite3"
    with sqlite3.connect(str(wrong_db)) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(ValueError, match="missing trials table"):
        read_trial_ledger(wrong_db)

    # Lowercase 'z' accepted and canonicalized.
    z_db = tmp_path / "lower_z.sqlite3"
    append_trial_record(z_db, _make_record("tz", recorded_at="2026-06-01T20:00:00z"))
    assert read_trial_ledger(z_db).entries[0].record.recorded_at == "2026-06-01T20:00:00.000000Z"

    # Negative trial_sr_std rejected at construction and raw-SQL tampered row fails closed on read.
    with pytest.raises(ValueError, match="trial_sr_std"):
        _make_record("neg", metadata={"trial_sr_std": -1.0})
    with sqlite3.connect(str(z_db)) as conn:
        conn.execute(
            "INSERT INTO trials VALUES ('bad', 1, 0, '2026-06-01T20:00:00.000000Z', 'k', 'l', 'g', 'c', 'd', 5, 0.1, 0.1, 0.1, 1, '{\"trial_sr_std\": -1.0}')"
        )
    with pytest.raises(ValueError, match="corrupt trial ledger record"):
        read_trial_ledger(z_db)


# ---------------------------------------------------------------------------
# _common.py tests (timestamps, JSON, HTTP budget/rate-limit, corpus & returns)
# ---------------------------------------------------------------------------


def test_common_timestamps_epoch_us_and_json_helpers(tmp_path: Path) -> None:
    expected = datetime(2026, 5, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
    for raw in (
        "2026-05-01T12:00:00.123456Z",
        "2026-05-01t12:00:00.123456z",
        "2026-05-01 12:00:00.123456+00",
        "2026-05-01T12:00:00.123456+0000",
        "2026-05-01T07:00:00.123456-05",
        "2026-05-01T06:30:00.123456-0530",
        "2026-05-01T12:00:00.123456789Z",
    ):
        assert parse_utc_timestamp(raw) == expected
    assert parse_utc_timestamp("20260501T120000Z") == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_timestamp("2026-05-01T12:00:00.5Z").microsecond == 500_000
    assert format_utc_iso(datetime(42, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)) == "0042-01-02T03:04:05.000006Z"

    for bad_ts in (
        "2026-05-01T12:00:00",
        "2026-05-01",
        "2026-13-01T00:00:00Z",
        "2026-02-30T00:00:00Z",
        "9999-12-31T23:00:00-02:00",
        "0001-01-01T00:00:00+02:00",
        "20260501T12:00:00Z",
        True,
        123,
        datetime(2026, 5, 1, 12, 0),
    ):
        with pytest.raises(ValueError):
            parse_utc_timestamp(bad_ts)  # type: ignore[arg-type]

    # Exact integer epoch-us round-trip (including pre-1970 and sub-ms beyond float53 precision).
    for iso in ("0001-01-01T00:00:00.000000Z", "1969-12-31T23:59:59.999999Z", "1970-01-01T00:00:00.000000Z", "2026-05-01T12:00:00.123457Z", "9999-12-31T23:59:59.999999Z"):
        assert from_epoch_us(to_epoch_us(iso)) == iso
    assert to_epoch_us("1969-12-31T23:59:59.999999Z") == -1
    for bad_us in (True, 1.5, "0", 10**20, -10**20):
        with pytest.raises(ValueError):
            from_epoch_us(bad_us)  # type: ignore[arg-type]

    # Polymarket CLOB epoch-ms parser
    ms_dt = parse_epoch_ms_utc(1714564800123)
    assert parse_epoch_ms_utc("1714564800123") == ms_dt
    assert parse_epoch_ms_utc(1714564800123.0) == ms_dt
    assert ms_dt == datetime(2024, 5, 1, 12, 0, 0, 123000, tzinfo=timezone.utc)
    for bad_ms in (True, float("nan"), float("inf"), "abc", "1e999999", 10**20):
        with pytest.raises(ValueError):
            parse_epoch_ms_utc(bad_ms)  # type: ignore[arg-type]

    # require_finite_float & loads_json_strict & write_report_files & fmt_num
    assert require_finite_float(None, "x", allow_none=True) is None
    assert require_finite_float(np.float64(2.5), "x") == 2.5
    for bad_f in (None, True, np.bool_(False), float("nan"), float("inf"), 10**400, "1.5"):
        with pytest.raises(ValueError):
            require_finite_float(bad_f, "x")
    assert loads_json_strict(b'{"a":1}') == {"a": 1}
    for bad_j in (b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e400}', b'{"a":1,"a":2}', b"\xff"):
        with pytest.raises(ValueError):
            loads_json_strict(bad_j)
    secret_file = tmp_path / "secret.json"
    secret_file.write_text('{"secret":true}', encoding="utf-8")
    with pytest.raises(ValueError):
        loads_json_strict(str(secret_file))  # must never read disk paths!

    out = write_report_files(tmp_path / "rep", "summary", {"x": 1.25}, "# Hi\n")
    assert Path(out["json"]).is_file() and Path(out["markdown"]).is_file()
    with pytest.raises(ValueError):
        write_report_files(tmp_path, "../escape", {}, "")
    assert fmt_num(None) == "n/a" and fmt_num(float("nan")) == "n/a"
    assert fmt_num(0.12345, pct=True) == "12.35%" and fmt_num(0.12345, digits=3) == "0.123"


def test_fetch_strict_json_uses_provider_budget_retries_bounds_and_strips_query(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        def __init__(self, status: int, chunks: list[bytes], *, provider: str, seen_deadlines: list[float | None]) -> None:
            self.status_code = status
            self.headers: dict[str, str] = {}
            self._chunks = chunks
            self._provider = provider
            self._seen = seen_deadlines
            self.closed = False

        def iter_bytes(self, chunk_size: int | None = None):
            self._seen.append(current_provider_deadline(self._provider))
            yield from self._chunks

        def close(self) -> None:
            self.closed = True

    seen_deadlines: list[float | None] = []
    attempts = 0
    now = [100.0]

    def _transport(url: str, **opts: Any) -> _FakeResp:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _FakeResp(503, [b"retry"], provider="sec_edgar", seen_deadlines=seen_deadlines)
        return _FakeResp(200, [b'{"ok": ', b"true}"], provider="sec_edgar", seen_deadlines=seen_deadlines)

    with provider_budget(
        "sec_edgar", 102.0, clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        random_fn=lambda: 0.0, max_attempts=3, limits=((8, 1),), base_backoff=0.1, jitter=0.0,
    ) as diags:
        data = fetch_strict_json("sec_edgar", "https://data.sec.gov/test?api_key=TOPSECRET", timeout=10.0, transport=_transport)
    assert data == {"ok": True} and attempts == 2
    assert len(seen_deadlines) == 1 and seen_deadlines[0] == pytest.approx(102.0)  # tighter caller budget preserved!
    assert diags[-1]["recovered"] is True

    # Auto-created budget is active during read_bounded_response (fixes 15s leak).
    auto_dl: list[float | None] = []
    fetch_strict_json(
        "prediction_markets", "https://example.com/m", timeout=1.5,
        transport=lambda u, **o: _FakeResp(200, [b"[1,2]"], provider="prediction_markets", seen_deadlines=auto_dl),
    )
    assert auto_dl[0] is not None

    # Query-string stripped on HTTP error, oversize body, and NaN/dup-key JSON.
    with pytest.raises(SourceFetchError) as exc_http:
        fetch_strict_json(
            "prediction_markets", "https://example.com/m?token=SECRET123", timeout=1.0,
            transport=lambda u, **o: _FakeResp(404, [b"{}"], provider="prediction_markets", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_http.value) and exc_http.value.http_status == 404

    with pytest.raises(SourceFetchError) as exc_big:
        fetch_strict_json(
            "prediction_markets", "https://example.com/m?token=SECRET123", max_bytes=4, timeout=1.0,
            transport=lambda u, **o: _FakeResp(200, [b'{"k":"toolong"}'], provider="prediction_markets", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_big.value) and exc_big.value.reason_code == "invalid_response"

    with pytest.raises(SourceFetchError) as exc_dup:
        fetch_strict_json(
            "prediction_markets", "https://example.com/m?token=SECRET123", timeout=1.0,
            transport=lambda u, **o: _FakeResp(200, [b'{"a":1,"a":2}'], provider="prediction_markets", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_dup.value) and exc_dup.value.reason_code == "invalid_response"


def _init_db(path: Path) -> GenerationDB:
    db = GenerationDB(path)
    db.initialize()
    return db


def test_readonly_corpus_splits_dividends_gaps_and_multidb_integrity(tmp_path: Path) -> None:
    db1_path, db2_path = tmp_path / "g1.sqlite3", tmp_path / "g2.sqlite3"
    # Official XNYS sessions around early May 2026:
    # 2026-05-01 (Fri), 2026-05-04 (Mon), 2026-05-05 (Tue), 2026-05-06 (Wed), 2026-05-07 (Thu), 2026-05-08 (Fri)
    days = xnys_sessions_between("2026-05-01", "2026-05-08")
    assert days == ("2026-05-01", "2026-05-04", "2026-05-05", "2026-05-06", "2026-05-07", "2026-05-08")

    payload_comm = json.dumps({"status": {"status": "ok", "selected_signal_ids": ["s1"]}, "recommendations": []}, sort_keys=True)
    payload_sha = hashlib.sha256(payload_comm.encode("utf-8")).hexdigest()

    db1 = _init_db(db1_path)
    with db1.connect() as conn:
        marks = [
            # SPLT: verified 10:1 split on 2026-05-04 (100 -> 10)
            ("m1", "SPLT", "2026-05-01", "100", "100", 0),
            ("m2", "SPLT", "2026-05-04", "10", "10", 0),
            # DIVD: verified $10 cash dividend on 2026-05-04 (100 -> 90)
            ("m3", "DIVD", "2026-05-01", "100", "100", 0),
            ("m4", "DIVD", "2026-05-04", "90", "90", 0),
            # BOTH: same-day 2:1 split + $1 post-split div on 2026-05-04 (100 -> 49)
            ("m5", "BOTH", "2026-05-01", "100", "100", 0),
            ("m6", "BOTH", "2026-05-04", "49", "49", 0),
            # GAPU: missed session 2026-05-05 with UNVERIFIED 10:1 split
            ("m7", "GAPU", "2026-05-04", "100", "100", 0),
            ("m8", "GAPU", "2026-05-06", "10", "10", 0),
            # GAPV: missed session 2026-05-05 with VERIFIED 10:1 split
            ("m9", "GAPV", "2026-05-04", "100", "100", 0),
            ("m10", "GAPV", "2026-05-06", "10", "10", 0),
            # WKND: split on Saturday 2026-05-02 (non-XNYS) -> fail closed!
            ("m11", "WKND", "2026-05-01", "100", "100", 0),
            ("m12", "WKND", "2026-05-04", "50", "50", 0),
            # SPIN: unsupported spinoff action -> fail closed!
            ("m13", "SPIN", "2026-05-01", "100", "100", 0),
            ("m14", "SPIN", "2026-05-04", "80", "80", 0),
            # FLIP: intermediate adjusted flag flip 0 -> 1 -> 0
            ("m15", "FLIP", "2026-05-04", "100", "100", 0),
            ("m16", "FLIP", "2026-05-05", "100", "100", 1),
            ("m17", "FLIP", "2026-05-06", "100", "100", 0),
            # OVER: atomic mark overwrite test (DB1 open=100, close=100, adj=0)
            ("m18", "OVER", "2026-05-01", "100", "100", 0),
            # MOVE: action_id moved from 2026-05-04 (DB1) to 2026-05-06 (DB2) -> block BOTH!
            ("m19", "MOVE", "2026-05-01", "100", "100", 0),
            ("m20", "MOVE", "2026-05-04", "50", "50", 0),
            ("m21", "MOVE", "2026-05-05", "50", "50", 0),
            ("m22", "MOVE", "2026-05-06", "25", "25", 0),
            # DUPS: two distinct action_ids with identical split ratio=2 -> ratio=2 (NOT 4!)
            ("m23", "DUPS", "2026-05-01", "100", "100", 0),
            ("m24", "DUPS", "2026-05-04", "50", "50", 0),
            # CONF: two distinct action_ids with conflicting split ratios 2 vs 3 -> blocked!
            ("m25", "CONF", "2026-05-01", "100", "100", 0),
            ("m26", "CONF", "2026-05-04", "50", "50", 0),
            # DUPD: two distinct cash_dividend action_ids on same date -> blocked (matches outcomes.py:83)!
            ("m27", "DUPD", "2026-05-01", "100", "100", 0),
            ("m28", "DUPD", "2026-05-04", "95", "95", 0),
        ]
        conn.executemany(
            "INSERT INTO marks (mark_id, ticker, session, open, close, source, observed_at, adjusted) VALUES (?,?,?,?,?,'alpaca','2026-05-08T21:00:00Z',?)",
            marks,
        )
        actions = [
            ("a_splt", "SPLT", "2026-05-04", "split", "10", None, "yf", 1),
            ("a_divd", "DIVD", "2026-05-04", "cash_dividend", None, "10", "yf", 1),
            ("a_both_s", "BOTH", "2026-05-04", "split", "2", None, "yf", 1),
            ("a_both_d", "BOTH", "2026-05-04", "cash_dividend", None, "1", "yf", 1),
            ("a_gapu", "GAPU", "2026-05-05", "split", "10", None, "yf", 0),
            ("a_gapv", "GAPV", "2026-05-05", "split", "10", None, "yf", 1),
            ("a_wknd", "WKND", "2026-05-02", "split", "2", None, "yf", 1),
            ("a_spin", "SPIN", "2026-05-04", "spinoff", "1.2", None, "yf", 1),
            ("a_move", "MOVE", "2026-05-04", "split", "2", None, "yf", 1),
            ("a_dups1", "DUPS", "2026-05-04", "split", "2", None, "yf", 1),
            ("a_dups2", "DUPS", "2026-05-04", "split", "2.0", None, "yf", 1),
            ("a_conf1", "CONF", "2026-05-04", "split", "2", None, "yf", 1),
            ("a_conf2", "CONF", "2026-05-04", "split", "3", None, "yf", 1),
            ("a_dupd1", "DUPD", "2026-05-04", "cash_dividend", None, "5", "yf", 1),
            ("a_dupd2", "DUPD", "2026-05-04", "cash_dividend", None, "5", "yf", 1),
        ]
        conn.executemany(
            "INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES (?,?,?,?,?,?,?,'2026-05-08T21:00:00Z',?)",
            actions,
        )
        # Benchmarks: one wrong return_basis ignored, two epochs tie-broken deterministically.
        conn.executemany(
            "INSERT INTO benchmark_observations (observation_id, epoch_id, session, symbol, close, return_basis, source, observed_at, valid) VALUES (?,?,?,?,?,?,'yf',?,1)",
            [
                ("b_bad", "e9", "2026-05-01", "SPY", "999", "price_only_v1", "2026-05-08T21:00:00Z"),
                ("b_e1", "e1", "2026-05-01", "SPY", "500", BENCHMARK_RETURN_BASIS, "2026-05-01T21:00:00Z"),
                ("b_e2", "e2", "2026-05-01", "SPY", "501", BENCHMARK_RETURN_BASIS, "2026-05-01T22:00:00Z"),
            ],
        )
        # Two signals on same (ticker, session): first has known metadata, second lacks it -> preserved!
        for sid, ctx in (
            ("s1", json.dumps({"signal": {"score": 0.8, "market_cap": 50_000_000_000, "sector": "tech"}})),
            ("s2", json.dumps({"signal": {"score": 0.6}})),
        ):
            conn.execute(
                "INSERT INTO signals VALUES (?, 'e1', 'p1', 'ek', 'earnings_call', 'AAPL', 'long', NULL, '2026-05-01T20:00:00Z', '2026-05-01', '100', '2026-05-01T20:00:00Z', 'h')",
                (sid,),
            )
            conn.execute("INSERT INTO signal_candidate_contexts VALUES (?, ?, 'ph', '2026-05-01T20:00:00Z')", (sid, ctx))
        conn.execute(
            "INSERT INTO committee_decisions VALUES ('horizon_3m_size_50k', '2026-05-01', 'e1', 'p1', ?, ?, '2026-05-01T20:00:00Z')",
            (payload_comm, payload_sha),
        )

    db2 = _init_db(db2_path)
    with db2.connect() as conn:
        # DB2 overwrites OVER with open=NULL, close=25, adjusted=1 -> stale open=100 must vanish!
        conn.execute("INSERT INTO marks (mark_id, ticker, session, open, close, source, observed_at, adjusted) VALUES ('m18b','OVER','2026-05-01',NULL,'25','alpaca','2026-05-08T21:00:00Z',1)")
        # DB2 moves action a_move to 2026-05-06 -> BOTH 2026-05-04 and 2026-05-06 must be blocked!
        conn.execute("INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES ('a_move','MOVE','2026-05-06','split','2',NULL,'yf','2026-05-08T21:00:00Z',1)")
        # DB2 duplicates identical committee_decision -> deduped cleanly to 1!
        conn.execute(
            "INSERT INTO committee_decisions VALUES ('horizon_3m_size_50k', '2026-05-01', 'e1', 'p1', ?, ?, '2026-05-01T20:00:00Z')",
            (payload_comm, payload_sha),
        )

    sha1_before = hashlib.sha256(db1_path.read_bytes()).hexdigest()
    corpus = load_readonly_corpus([db1_path, db2_path])
    assert hashlib.sha256(db1_path.read_bytes()).hexdigest() == sha1_before  # zero mutation!

    # Atomic marks overwrite, benchmark filter + tie-break, committee dedupe, metadata preservation.
    assert corpus.closes["OVER"]["2026-05-01"] == 25.0
    assert corpus.mark_adjusted["OVER"]["2026-05-01"] == 1
    assert "2026-05-01" not in corpus.opens.get("OVER", {})
    assert corpus.closes["SPY"]["2026-05-01"] == 501.0
    assert len(corpus.committee_records) == 1 and corpus.duplicate_committee_count == 1
    assert corpus.ticker_context_meta[("AAPL", "2026-05-01")] == ("large", "tech")

    # Cross-check exact total returns against metrics/outcomes.py OutcomeCalculator!
    calc = OutcomeCalculator()
    fetched = datetime(2026, 5, 8, tzinfo=timezone.utc)
    for tkr, exit_px, acts in (
        ("SPLT", "10", (CorporateAction("a_splt", "SPLT", date(2026, 5, 4), "split", Decimal("10"), None, "yf", fetched, True),)),
        ("DIVD", "90", (CorporateAction("a_divd", "DIVD", date(2026, 5, 4), "cash_dividend", None, Decimal("10"), "yf", fetched, True),)),
        ("BOTH", "49", (
            CorporateAction("a_both_s", "BOTH", date(2026, 5, 4), "split", Decimal("2"), None, "yf", fetched, True),
            CorporateAction("a_both_d", "BOTH", date(2026, 5, 4), "cash_dividend", None, Decimal("1"), "yf", fetched, True),
        )),
    ):
        sig = SignalMetricRecord(
            event_key="ek", signal_id=f"sig_{tkr}", epoch_id="e1", policy_id="p1",
            strategy="s", ticker=tkr, direction="long",
            decision_at=datetime(2026, 4, 30, 20, tzinfo=timezone.utc),
            reference_session=date(2026, 4, 30),
        )
        bars = {
            (tkr, date(2026, 5, 1)): MarketBar(tkr, date(2026, 5, 1), Decimal("100"), Decimal("100"), Decimal("100"), Decimal("100"), "alpaca", datetime(2026, 5, 1, 20, tzinfo=timezone.utc), False),
            (tkr, date(2026, 5, 4)): MarketBar(tkr, date(2026, 5, 4), Decimal(exit_px), Decimal(exit_px), Decimal(exit_px), Decimal(exit_px), "alpaca", datetime(2026, 5, 4, 20, tzinfo=timezone.utc), False),
        }
        oc = calc.build(sig, 2, bars, corporate_actions=acts)
        got, err = compute_total_return(corpus, tkr, "2026-05-01", "2026-05-04")
        assert oc.status == "valid" and err is None and got == pytest.approx(float(oc.raw_return), abs=1e-12) == 0.0

    # Missed session, weekend split, unsupported action, flag flip, moved action_id, dup/conflicting actions.
    assert compute_total_return(corpus, "GAPU", "2026-05-04", "2026-05-06") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "GAPV", "2026-05-04", "2026-05-06") == (pytest.approx(0.0), None)
    assert compute_total_return(corpus, "WKND", "2026-05-01", "2026-05-04") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "SPIN", "2026-05-01", "2026-05-04") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "FLIP", "2026-05-04", "2026-05-06") == (None, "adjusted_flag_mismatch")
    assert compute_total_return(corpus, "MOVE", "2026-05-01", "2026-05-04") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "MOVE", "2026-05-05", "2026-05-06") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "DUPS", "2026-05-01", "2026-05-04") == (pytest.approx(0.0), None)
    assert compute_total_return(corpus, "CONF", "2026-05-01", "2026-05-04") == (None, "unadjusted_corporate_action")
    assert compute_total_return(corpus, "DUPD", "2026-05-01", "2026-05-04") == (None, "unadjusted_corporate_action")

    grid = build_return_grid(corpus)
    assert grid.returns["SPLT"]["2026-05-04"] == pytest.approx(0.0)
    assert grid.returns["DIVD"]["2026-05-04"] == pytest.approx(0.0)
    assert grid.returns["BOTH"]["2026-05-04"] == pytest.approx(0.0)
    assert grid.returns["DUPS"]["2026-05-04"] == pytest.approx(0.0)
    assert "GAPU" not in grid.returns and ("GAPU", "2026-05-05") in grid.blocked_steps and ("GAPU", "2026-05-06") in grid.blocked_steps
    assert "GAPV" not in grid.returns  # 2-session gap is never emitted as a 1-day return step
    assert "WKND" not in grid.returns and ("WKND", "2026-05-04") in grid.blocked_steps
    assert grid.unadjusted_marks_count == corpus.unadjusted_marks_count > 0
    assert grid.verified_splits_applied == 3  # SPLT, BOTH, DUPS
    assert grid.verified_dividends_applied == 2  # DIVD, BOTH
    assert grid.unadjusted_action_steps_skipped >= 6

    # Empty payload_sha256 in committee_decisions MUST fail closed (never skipped!).
    bad_sha_db = tmp_path / "bad_sha.sqlite3"
    db_bad = _init_db(bad_sha_db)
    with db_bad.connect() as conn:
        conn.execute(
            "INSERT INTO committee_decisions VALUES ('horizon_3m_size_50k', '2026-05-01', 'e1', 'p1', ?, '', '2026-05-01T20:00:00Z')",
            (payload_comm,),
        )
    with pytest.raises(ValueError, match="digest mismatch"):
        load_readonly_corpus([bad_sha_db])

    # Conflicting committee_decisions across DBs for the same PK fail closed.
    conf_comm_db = tmp_path / "conf_comm.sqlite3"
    alt_payload = json.dumps({"status": {"status": "abstained"}, "recommendations": []}, sort_keys=True)
    alt_sha = hashlib.sha256(alt_payload.encode("utf-8")).hexdigest()
    db_cc = _init_db(conf_comm_db)
    with db_cc.connect() as conn:
        conn.execute(
            "INSERT INTO committee_decisions VALUES ('horizon_3m_size_50k', '2026-05-01', 'e1', 'p1', ?, ?, '2026-05-01T20:00:00Z')",
            (alt_payload, alt_sha),
        )
    with pytest.raises(ValueError, match="conflicting committee_decisions"):
        load_readonly_corpus([db1_path, conf_comm_db])

    assert classify_cap_tier(None) == "etf_or_unknown" and classify_cap_tier(0.0) == "etf_or_unknown"
    assert classify_cap_tier(1e8) == "micro" and classify_cap_tier(5e11) == "mega"


# ---------------------------------------------------------------------------
# Round 2 regression tests (#69 Bugs #1, #5, #6, #7, #8, #9, #67 #2, Mats #1/#2/#4a)
# ---------------------------------------------------------------------------


def test_r2_tier1_sidecars_and_raw_sidecar_paths_rejected(tmp_path: Path) -> None:
    # Active WAL-mode generation.sqlite3 must survive attempts to target its sidecars.
    gen_db = tmp_path / "generation.sqlite3"
    with sqlite3.connect(str(gen_db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE lots (lot_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO lots VALUES ('l1')")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    for sfx in ("-wal", "-shm", "-journal", "-WAL"):
        with pytest.raises(ValueError, match="Tier-1"):
            append_trial_record(tmp_path / f"generation.sqlite3{sfx}", _make_record(f"g_{sfx}"))
    with sqlite3.connect(str(gen_db)) as conn:
        assert conn.execute("SELECT lot_id FROM lots").fetchall() == [("l1",)]

    # Renamed Tier-1 copy: sidecars rejected as Tier-1 even when absent or 0-byte or stacked.
    renamed = tmp_path / "disguised_prod.sqlite3"
    with sqlite3.connect(str(renamed)) as conn:
        conn.execute("CREATE TABLE order_intents (id TEXT PRIMARY KEY)")
    (tmp_path / "disguised_prod.sqlite3-wal").write_bytes(b"")
    for name in (
        "disguised_prod.sqlite3-wal",
        "disguised_prod.sqlite3-shm",
        "disguised_prod.sqlite3-journal",
        "disguised_prod.sqlite3-wal-journal",
    ):
        with pytest.raises(ValueError, match="Tier-1"):
            append_trial_record(tmp_path / name, _make_record(f"r_{name}"))

    # Symlink to generation.sqlite3-wal caught even with reject_symlink=False.
    link_wal = tmp_path / "alias.sqlite3"
    link_wal.symlink_to(tmp_path / "generation.sqlite3-wal")
    with pytest.raises(ValueError, match="Tier-1"):
        assert_not_tier1_db(link_wal, reject_symlink=False)

    # Non-Tier-1 raw sidecar writes also rejected completely.
    for raw_sidecar in ("ledger.sqlite3-wal", "ledger.sqlite3-shm", "ledger.sqlite3-journal", "-wal"):
        with pytest.raises(ValueError, match="sidecar"):
            append_trial_record(tmp_path / raw_sidecar, _make_record(f"s_{raw_sidecar}"))


def test_r2_deep_nested_json_no_recursion_error_and_iterative_finite_check() -> None:
    # Moderate nesting (1000): either succeeds (iterative _assert_finite_numbers avoids Python stack overflow)
    # or raises ValueError on older CPython _json limits — NEVER RecursionError!
    mid_deep = b"[" * 1000 + b"]" * 1000
    try:
        loads_json_strict(mid_deep)
    except ValueError:
        pass

    # Extreme nesting (20000 = 40 KB << max_bytes): hits C _json RecursionError -> converted cleanly.
    deep = b"[" * 20_000 + b"]" * 20_000
    with pytest.raises(ValueError, match="nesting depth"):
        loads_json_strict(deep)

    class _DeepResp:
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self, chunk_size: int | None = None):
            yield deep

        def close(self) -> None:
            pass

    with pytest.raises(SourceFetchError) as exc_info:
        fetch_strict_json(
            "prediction_markets",
            "https://example.com/deep?token=TOPSECRET",
            timeout=1.0,
            transport=lambda u, **o: _DeepResp(),
        )
    assert exc_info.value.reason_code == "invalid_response"
    assert "TOPSECRET" not in str(exc_info.value)

    # Iterative _assert_finite_numbers handles depth > recursion limit without RecursionError.
    nested_ok: Any = 1.5
    nested_bad: Any = float("nan")
    for _ in range(2500):
        nested_ok = [nested_ok]
        nested_bad = {"k": nested_bad}
    _assert_finite_numbers(nested_ok)
    with pytest.raises(ValueError, match="non-finite"):
        _assert_finite_numbers(nested_bad)


def test_r2_fetch_strict_json_retries_mid_stream_read_timeout_and_diagnostics() -> None:
    import httpx

    class _StreamResp:
        def __init__(self, *, fail_mid: bool = False, body: bytes = b'{"ok":true}') -> None:
            self.status_code = 200
            self.headers: dict[str, str] = {}
            self._fail_mid = fail_mid
            self._body = body
            self.closed = False

        def iter_bytes(self, chunk_size: int | None = None):
            if self._fail_mid:
                yield b'{"partial":'
                raise httpx.ReadTimeout("mid-stream timeout")
            yield self._body

        def close(self) -> None:
            self.closed = True

    # Recover on attempt 2 after mid-stream ReadTimeout.
    resps: list[_StreamResp] = []
    now = [200.0]

    def _flaky(url: str, **opts: Any) -> _StreamResp:
        r = _StreamResp(fail_mid=len(resps) == 0)
        resps.append(r)
        return r

    with provider_budget(
        "prediction_markets", 210.0, clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        random_fn=lambda: 0.0, max_attempts=3, limits=((10, 1),), base_backoff=0.05, jitter=0.0,
    ) as diags:
        out = fetch_strict_json("prediction_markets", "https://example.com/stream", timeout=5.0, transport=_flaky)
    assert out == {"ok": True}
    assert len(resps) == 2 and all(r.closed for r in resps)
    assert len(diags) == 1 and diags[0]["reason_code"] is None and diags[0]["attempts"] == 2 and diags[0]["recovered"] is True

    # Exhaust all 3 attempts on mid-stream ReadTimeout -> NO false http_status=200/reason_code=None!
    fail_resps: list[_StreamResp] = []
    now2 = [300.0]

    def _always_timeout(url: str, **opts: Any) -> _StreamResp:
        r = _StreamResp(fail_mid=True)
        fail_resps.append(r)
        return r

    with provider_budget(
        "prediction_markets", 310.0, clock=lambda: now2[0],
        sleep=lambda dt: now2.__setitem__(0, now2[0] + dt),
        random_fn=lambda: 0.0, max_attempts=3, limits=((10, 1),), base_backoff=0.05, jitter=0.0,
    ) as diags2:
        with pytest.raises(SourceFetchError) as exc_to:
            fetch_strict_json("prediction_markets", "https://example.com/stream", timeout=5.0, transport=_always_timeout)
    assert exc_to.value.reason_code == "timeout" and exc_to.value.attempts == 3
    assert len(fail_resps) == 3 and all(r.closed for r in fail_resps)
    assert len(diags2) == 1 and diags2[0]["reason_code"] == "timeout" and diags2[0]["http_status"] is None and diags2[0]["attempts"] == 3

    # Oversize body inside response_validator fails immediately (no retry) and records invalid_response.
    big_resps: list[_StreamResp] = []
    now3 = [400.0]
    with provider_budget(
        "prediction_markets", 410.0, clock=lambda: now3[0],
        sleep=lambda dt: now3.__setitem__(0, now3[0] + dt),
        random_fn=lambda: 0.0, max_attempts=3, limits=((10, 1),), base_backoff=0.05, jitter=0.0,
    ) as diags3:
        with pytest.raises(SourceFetchError) as exc_big:
            fetch_strict_json(
                "prediction_markets", "https://example.com/big", max_bytes=4, timeout=5.0,
                transport=lambda u, **o: (big_resps.append(r := _StreamResp(body=b'{"x":12345}')), r)[1],
            )
    assert exc_big.value.reason_code == "invalid_response" and exc_big.value.attempts == 1
    assert len(big_resps) == 1 and big_resps[0].closed
    assert len(diags3) == 1 and diags3[0]["reason_code"] == "invalid_response"


def test_r2_trial_ledger_rejects_foreign_tables_blocks_insert_or_replace_and_atomic_ddl(tmp_path: Path) -> None:
    # Unrelated SQLite DB (e.g. prediction_lab.sqlite3) rejected with zero bytes modified.
    foreign = tmp_path / "prediction_lab.sqlite3"
    with sqlite3.connect(str(foreign)) as conn:
        conn.execute("CREATE TABLE pm_markets (market_id TEXT PRIMARY KEY)")
    before = foreign.read_bytes()
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        append_trial_record(foreign, _make_record("f1"))
    assert foreign.read_bytes() == before
    assert not (tmp_path / "prediction_lab.sqlite3-wal").exists()

    # Foreign view also rejected.
    foreign_view = tmp_path / "view_only.sqlite3"
    with sqlite3.connect(str(foreign_view)) as conn:
        conn.execute("CREATE VIEW v_other AS SELECT 1 AS x")
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        append_trial_record(foreign_view, _make_record("fv1"))

    # INSERT OR REPLACE blocked even with recursive_triggers=OFF AND foreign_keys=OFF (#67 Bug #2)!
    ledger = tmp_path / "append_only.sqlite3"
    append_trial_record(ledger, _make_record("t1", p=0.42))
    with sqlite3.connect(str(ledger)) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="duplicate trial_id: trials ledger is append-only"):
            conn.execute(
                "INSERT OR REPLACE INTO trials VALUES "
                "('t1', 1, 0, '2026-06-01T20:00:00.000000Z', 'offline_audit', 'tampered', "
                "'deadbeef', 'a', 'b', 60, 0.99, 5.0, 0.001, 1, '{}')"
            )
    assert read_trial_ledger(ledger).entries[0].record.p_value == pytest.approx(0.42)

    # Legacy trials DB without BEFORE INSERT trigger is upgraded seamlessly on append.
    legacy = tmp_path / "legacy_trials.sqlite3"
    with sqlite3.connect(str(legacy)) as conn:
        conn.execute(
            "CREATE TABLE trials (trial_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, "
            "recorded_at_us INTEGER NOT NULL, recorded_at_utc TEXT NOT NULL, experiment_kind TEXT NOT NULL, "
            "label TEXT NOT NULL, git_commit TEXT NOT NULL, config_sha256 TEXT NOT NULL, "
            "dataset_fingerprint TEXT NOT NULL, n_obs INTEGER NOT NULL, primary_metric REAL, "
            "sharpe REAL, p_value REAL, hypothesis_count INTEGER NOT NULL, metadata_json TEXT NOT NULL)"
        )
    append_trial_record(legacy, _make_record("leg1", p=0.33))
    with sqlite3.connect(str(legacy)) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="duplicate trial_id"):
            conn.execute(
                "INSERT OR REPLACE INTO trials VALUES "
                "('leg1', 1, 0, '2026-06-01T20:00:00.000000Z', 'k', 'l', 'g', 'c', 'd', 10, 0.1, 0.1, 0.001, 1, '{}')"
            )

    # Atomic DDL rollback on failed first write: no half-initialized trials table left behind.
    import tradingagents.strategies.experiments.trial_ledger as tl_mod
    atomic_db = tmp_path / "atomic.sqlite3"
    orig_ddl = tl_mod._DDL_STATEMENTS
    bad_ddl = orig_ddl + ("CREATE TABLE bad_syntax(((",)
    tl_mod._DDL_STATEMENTS = bad_ddl  # type: ignore[misc]
    try:
        with pytest.raises(ValueError, match="corrupt trial ledger"):
            append_trial_record(atomic_db, _make_record("a1"))
    finally:
        tl_mod._DDL_STATEMENTS = orig_ddl  # type: ignore[misc]
    with sqlite3.connect(str(atomic_db)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall() == []
    # Subsequent valid append initializes table + all 3 triggers cleanly.
    append_trial_record(atomic_db, _make_record("a1"))
    with sqlite3.connect(str(atomic_db)) as conn:
        trgs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"trg_trials_no_duplicate", "trg_trials_no_update", "trg_trials_no_delete"} <= trgs


def test_r2_stats_tail_precision_complex_subnormal_and_unknown_strata() -> None:
    import warnings

    # Bug #7: student_t_critical cancellation loss & StatisticsError for tiny alpha.
    expected_z = -NormalDist().inv_cdf(0.5e-15)
    assert student_t_critical(1e-15, 1e9) == pytest.approx(expected_z, rel=1e-12)
    for tiny_a in (1e-16, 1e-20):
        tc = student_t_critical(tiny_a, 10)
        assert math.isfinite(tc) and tc > 0.0
        assert student_t_two_sided_p(tc, 10) == pytest.approx(tiny_a, rel=1e-8)
    with pytest.raises(ValueError, match="underflow"):
        student_t_critical(math.nextafter(0.0, 1.0), 10)

    # Bug #8 minor: tiny subnormal df never throws lgamma(0) ValueError and returns limit 1.0.
    for tiny_df in (math.nextafter(0.0, 1.0), 1e-323, 1e-300):
        for tv in (1.0, 1e10, 1e200):
            assert student_t_two_sided_p(tv, tiny_df) == 1.0

    # Bug #8 minor: subnormal spread [1e-149, 1e-149 + 1e-163] does NOT return bogus std=0.0.
    sub = ttest_1samp([1e-149, 1e-149 + 1e-163])
    assert sub.std is not None and sub.std > 0.0 and math.isfinite(sub.std)
    assert sub.t_stat is not None and math.isfinite(sub.t_stat)
    assert sub.p_value is not None and 0.0 <= sub.p_value <= 1.0

    # Bug #8: complex numbers explicitly rejected with ValueError and zero ComplexWarning.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for bad_c in ([1 + 0j, 2 + 3j], np.array([1.0, 2 + 1j], dtype=object)):
            with pytest.raises(ValueError, match="complex"):
                ttest_1samp(bad_c)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="complex"):
                sum_car(bad_c)  # type: ignore[arg-type]

    # Bug #8: matched_random_null extreme 1e308 inputs are JSON-safe (no inf/nan).
    ext_peers = [
        {"session": "2026-01-05", "ticker": "A", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 1e308},
        {"session": "2026-01-05", "ticker": "B", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.5e308},
    ]
    ext_evts = [
        {"session": "2026-01-05", "ticker": "C", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 1e308},
    ]
    r_ext = matched_random_null(ext_evts, ext_peers, n_draws=50, seed=7)
    json.dumps(r_ext.to_dict(), allow_nan=False)
    assert r_ext.observed_mean == pytest.approx(1e308) and r_ext.null_mean is not None and math.isfinite(r_ext.null_mean)

    # Opposite-sign 1.5e308 vs -1.5e308 whose spread exceeds DBL_MAX stays JSON-safe (spread=None).
    opp_peers = [
        {"session": "2026-01-05", "ticker": "A", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": -1.5e308},
        {"session": "2026-01-05", "ticker": "B", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": -1.5e308},
    ]
    opp_evts = [
        {"session": "2026-01-05", "ticker": "C", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 1.5e308},
    ]
    r_opp = matched_random_null(opp_evts, opp_peers, n_draws=20, seed=1)
    json.dumps(r_opp.to_dict(), allow_nan=False)
    assert r_opp.spread is None and "numeric_overflow" in r_opp.limiter

    # Material #4a: unknown cap_tier / sector sentinels NEVER count as exact match!
    unk_peers = [
        {"session": "2026-01-05", "ticker": "P1", "cap_tier": "etf_or_unknown", "sector": "unknown", "direction": "long", "value": 0.01},
        {"session": "2026-01-05", "ticker": "P2", "cap_tier": "etf_or_unknown", "sector": "unknown", "direction": "long", "value": 0.02},
        {"session": "2026-01-05", "ticker": "E1", "cap_tier": "large", "sector": "energy", "direction": "long", "value": 0.03},
        {"session": "2026-01-05", "ticker": "E2", "cap_tier": "mid", "sector": "energy", "direction": "long", "value": 0.04},
        {"session": "2026-01-05", "ticker": "M1", "cap_tier": "mid", "sector": "healthcare", "direction": "long", "value": 0.05},
    ]
    evt_both_unk = [{"session": "2026-01-05", "ticker": "U", "cap_tier": "etf_or_unknown", "sector": "unknown", "direction": "long", "value": 0.10}]
    r_unk = matched_random_null(evt_both_unk, unk_peers, n_draws=50, seed=2)
    assert r_unk.status == "ok_with_fallback" and r_unk.exact_matched_count == 0
    assert r_unk.fallback_count == 1 and r_unk.fallback_breakdown == {"session_direction": 1}
    assert "unknown_strata_fallback=1" in r_unk.limiter
    assert matched_random_null(evt_both_unk, unk_peers, n_draws=50, allow_fallback=False).skipped_count == 1

    evt_cap_unk = [{"session": "2026-01-05", "ticker": "U2", "cap_tier": "etf_or_unknown", "sector": "energy", "direction": "long", "value": 0.10}]
    r_sec = matched_random_null(evt_cap_unk, unk_peers, n_draws=50, seed=2)
    assert r_sec.exact_matched_count == 0 and r_sec.fallback_breakdown == {"session_sector_direction": 1}

    evt_sec_unk = [{"session": "2026-01-05", "ticker": "U3", "cap_tier": "mid", "sector": "unknown", "direction": "long", "value": 0.10}]
    r_cap = matched_random_null(evt_sec_unk, unk_peers, n_draws=50, seed=2)
    assert r_cap.exact_matched_count == 0 and r_cap.fallback_breakdown == {"session_cap_tier_direction": 1}


def test_r2_historical_mcap_validation_return_components_and_adj_transitions(tmp_path: Path) -> None:
    db_path = tmp_path / "mcap_comp.sqlite3"
    db = _init_db(db_path)
    with db.connect() as conn:
        for i, bad_tkr in enumerate(("NEG", "ZERO", "NAN", "INF", "BOOL", "STR", "GOOD")):
            conn.execute(
                "INSERT INTO signals VALUES (?, 'e1', 'p1', 'ek', 'earnings_call', ?, 'long', NULL, '2026-05-01T20:00:00Z', '2026-05-01', '100', '2026-05-01T20:00:00Z', 'h')",
                (f"s_{i}", bad_tkr),
            )
        conn.executemany(
            "INSERT INTO marks (mark_id, ticker, session, open, close, source, observed_at, adjusted) VALUES (?,?,?,?,?,'alpaca','2026-05-08T21:00:00Z',0)",
            [("m1", "BOTH", "2026-05-01", "100", "100"), ("m2", "BOTH", "2026-05-04", "49", "49")],
        )
        conn.executemany(
            "INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES (?,?,?,?,?,?,?,'2026-05-08T21:00:00Z',1)",
            [
                ("a_s", "BOTH", "2026-05-04", "split", "2", None, "yf"),
                ("a_d", "BOTH", "2026-05-04", "cash_dividend", None, "1", "yf"),
            ],
        )

    corpus = load_readonly_corpus(
        [db_path],
        historical_market_caps={
            ("NEG", "2026-05-01"): -100.0,
            ("ZERO", "2026-05-01"): 0.0,
            ("NAN", "2026-05-01"): float("nan"),
            ("INF", "2026-05-01"): float("inf"),
            ("BOOL", "2026-05-01"): True,  # type: ignore[dict-item]
            ("STR", "2026-05-01"): "bad",  # type: ignore[dict-item]
            ("GOOD", "2026-05-01"): 5_000_000_000.0,
        },
    )
    by_tkr = {s.ticker: s for s in corpus.signals}
    for bad_tkr in ("NEG", "ZERO", "NAN", "INF", "BOOL", "STR"):
        assert by_tkr[bad_tkr].market_cap is None and by_tkr[bad_tkr].market_cap_source == "missing"
    assert by_tkr["GOOD"].market_cap == pytest.approx(5e9) and by_tkr["GOOD"].market_cap_source == "historical_mapping"

    ret, shares, dist, rsn = compute_total_return_components(corpus, "BOTH", "2026-05-01", "2026-05-04")
    assert rsn is None and ret == pytest.approx(0.0) and shares == pytest.approx(2.0) and dist == pytest.approx(2.0)
    assert compute_total_return_components(corpus, "MISSING", "2026-05-01", "2026-05-04") == (None, None, None, "missing_mark")

    # Material #1 transition-index edge cases: uniform adj=0 with missing endpoints (default adj=1), and mixed flips.
    manual = AuditCorpus(
        [], [], 0,
        {"UNIF": {}, "MIX": {"2026-05-01": 100.0, "2026-05-04": 100.0, "2026-05-05": 100.0, "2026-05-06": 100.0}},
        {},
        {"UNIF": {"2026-05-04": 0}, "MIX": {"2026-05-01": 0, "2026-05-04": 0, "2026-05-05": 1, "2026-05-06": 0}},
        4, {}, {}, set(), {}, {}, [], 0, {},
    )
    assert compute_total_return(manual, "UNIF", "2026-05-01", "2026-05-05", entry_price=100.0, exit_price=100.0) == (None, "adjusted_flag_mismatch")
    assert compute_total_return(manual, "MIX", "2026-05-01", "2026-05-04") == (pytest.approx(0.0), None)
    assert compute_total_return(manual, "MIX", "2026-05-01", "2026-05-06") == (None, "adjusted_flag_mismatch")
    assert compute_total_return(manual, "MIX", "2026-05-04", "2026-05-05") == (None, "adjusted_flag_mismatch")


# ---------------------------------------------------------------------------
# Round 3 regression tests (#82 Bugs #1, #2, #4, #5, #6, #8, #9, Material #3)
# ---------------------------------------------------------------------------


def test_r3_stats_erfc_tails_dsr_subnormal_null_tol_and_critical_precision() -> None:
    # P1 #5: erfc tail in deflated_sharpe_ratio (no flush to 0.0 for z <= -8.5) and -inv_cdf(1/n_trials).
    neg_dsr = deflated_sharpe_ratio(-1.0, 200, n_trials=1)
    assert neg_dsr.status == "ok" and neg_dsr.z_stat is not None and neg_dsr.z_stat < -10.0
    exp_neg = 0.5 * math.erfc(-neg_dsr.z_stat / math.sqrt(2.0))
    assert neg_dsr.dsr is not None and neg_dsr.dsr > 0.0 and neg_dsr.dsr == pytest.approx(exp_neg, rel=1e-12)

    euler_gamma = 0.5772156649015329
    nd = NormalDist()
    for nt in (10**15, 10**16, 10**50):
        res_nt = deflated_sharpe_ratio(0.2, 50, n_trials=nt)
        assert res_nt.status == "ok" and res_nt.expected_max_sr is not None
        q1 = 1.0 / nt
        ref_em = (1.0 / math.sqrt(49)) * ((1.0 - euler_gamma) * (-nd.inv_cdf(q1)) + euler_gamma * (-nd.inv_cdf(q1 / math.e)))
        assert res_nt.expected_max_sr == pytest.approx(ref_em, rel=1e-12)
    assert deflated_sharpe_ratio(0.2, 50, n_trials=10**325).status == "invalid_variance"

    # P2 #8: subnormal std underflow in ttest_1samp never emits contradictory std=0.0 with finite t_stat.
    tiny_arr = [0.0] * 999 + [5e-324]
    tt_tiny = ttest_1samp(tiny_arr)
    assert tt_tiny.n == 1000 and tt_tiny.std is None and tt_tiny.t_stat is None and tt_tiny.p_value is None
    sm_tiny = summarize_sample(tiny_arr, n_resamples=20, seed=0)
    assert sm_tiny["status"] == "degenerate_variance" and sm_tiny["limiter"] == "numeric_underflow"
    assert sm_tiny["std"] is None and sm_tiny["t_stat"] is None and sm_tiny["p_value"] is None and sm_tiny["noise_floor"] is None
    json.dumps(sm_tiny, allow_nan=False)

    # P2 #8: matched_random_null scale-invariant relative tol_s across [1e-300, 1e-16].
    zero_peers = [
        {"session": "2026-01-05", "ticker": "P1", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.0},
        {"session": "2026-01-05", "ticker": "P2", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.0},
    ]
    for obs_v in (1e-16, 1e-20, 1e-100, 1e-101, 1e-300):
        evt = [{"session": "2026-01-05", "ticker": "E", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": obs_v}]
        r_null = matched_random_null(evt, zero_peers, n_draws=99, seed=0)
        assert r_null.p_value == pytest.approx(0.01), (obs_v, r_null.p_value)
    r_zero = matched_random_null(
        [{"session": "2026-01-05", "ticker": "E", "cap_tier": "mega", "sector": "tech", "direction": "long", "value": 0.0}],
        zero_peers, n_draws=99, seed=0,
    )
    assert r_zero.p_value == pytest.approx(1.0)

    # P2 #8 + R5 Material #1: student_t_critical relative tolerance near alpha -> 1 (abs=0.0 so 0.0 cannot pass).
    alpha_1e8 = 1.0 - 1e-8
    exact_1e8 = math.tan(0.5 * math.pi * (1.0 - alpha_1e8))
    got_1e8 = student_t_critical(alpha_1e8, 1)
    assert got_1e8 > 0.0 and got_1e8 == pytest.approx(exact_1e8, rel=1e-7, abs=0.0)

    alpha_near_1 = 1.0 - 1e-14
    exact_cauchy = math.tan(0.5 * math.pi * (1.0 - alpha_near_1))
    got_1e14 = student_t_critical(alpha_near_1, 1)
    assert got_1e14 > 0.0 and got_1e14 == pytest.approx(exact_cauchy, rel=1e-2, abs=0.0)
    assert 0.0 != pytest.approx(exact_cauchy, rel=1e-2, abs=0.0)


def test_r3_trial_ledger_rowid_replace_view_shadow_corrupt_page2_export_and_int64(tmp_path: Path) -> None:
    # P1 #1: NOT NULL on trial_id + rowid INSERT OR REPLACE blocked with recursive_triggers=OFF & foreign_keys=OFF.
    ledger = tmp_path / "r3_ledger.sqlite3"
    append_trial_record(ledger, _make_record("t1", p=0.42))
    with sqlite3.connect(str(ledger)) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        conn.execute("PRAGMA foreign_keys = OFF")
        tamper_sqls = (
            (1, "t_forged_1"),
            (0, "t_forged_0"),
            (-1, "t_forged_neg1"),
            (-2, "t_forged_neg2"),
            (999, "t1"),
        )
        for rid, tid in tamper_sqls:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(
                    "INSERT OR REPLACE INTO trials (rowid, trial_id, schema_version, recorded_at_us, recorded_at_utc, "
                    "experiment_kind, label, git_commit, config_sha256, dataset_fingerprint, n_obs, primary_metric, "
                    "sharpe, p_value, hypothesis_count, metadata_json) "
                    "VALUES (?, ?, 1, 0, '2026-06-01T20:00:00.000000Z', 'k', 'tampered', 'g', 'c', 'd', 10, 0.1, 0.1, 0.0001, 1, '{}')",
                    (rid, tid),
                )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO trials (trial_id, schema_version, recorded_at_us, recorded_at_utc, "
                "experiment_kind, label, git_commit, config_sha256, dataset_fingerprint, n_obs, primary_metric, "
                "sharpe, p_value, hypothesis_count, metadata_json) "
                "VALUES (NULL, 1, 0, '2026-06-01T20:00:00.000000Z', 'k', 'l', 'g', 'c', 'd', 10, 0.1, 0.1, 0.1, 1, '{}')"
            )
    # Normal auto-assigned insert still succeeds after all tamper attempts.
    append_trial_record(ledger, _make_record("t2", p=0.11))
    summary = read_trial_ledger(ledger)
    assert [(e.record.trial_id, e.record.p_value) for e in summary.entries] == [("t1", pytest.approx(0.42)), ("t2", pytest.approx(0.11))]

    # Legacy DB upgrade installs rowid triggers under IF NOT EXISTS.
    legacy = tmp_path / "legacy_r3.sqlite3"
    with sqlite3.connect(str(legacy)) as conn:
        conn.execute(
            "CREATE TABLE trials (trial_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, "
            "recorded_at_us INTEGER NOT NULL, recorded_at_utc TEXT NOT NULL, experiment_kind TEXT NOT NULL, "
            "label TEXT NOT NULL, git_commit TEXT NOT NULL, config_sha256 TEXT NOT NULL, "
            "dataset_fingerprint TEXT NOT NULL, n_obs INTEGER NOT NULL, primary_metric REAL, "
            "sharpe REAL, p_value REAL, hypothesis_count INTEGER NOT NULL, metadata_json TEXT NOT NULL)"
        )
    append_trial_record(legacy, _make_record("leg1", p=0.33))
    with sqlite3.connect(str(legacy)) as conn:
        conn.execute("PRAGMA recursive_triggers = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "INSERT OR REPLACE INTO trials (rowid, trial_id, schema_version, recorded_at_us, recorded_at_utc, "
                "experiment_kind, label, git_commit, config_sha256, dataset_fingerprint, n_obs, primary_metric, "
                "sharpe, p_value, hypothesis_count, metadata_json) "
                "VALUES (1, 'forged', 1, 0, '2026-06-01T20:00:00.000000Z', 'k', 'tampered', 'g', 'c', 'd', 10, 0.1, 0.1, 0.0001, 1, '{}')"
            )

    # VIEW shadowing `trials` rejected on both append and read; extra table/view alongside `trials` also rejected.
    view_shadow = tmp_path / "view_shadow.sqlite3"
    with sqlite3.connect(str(view_shadow)) as conn:
        conn.execute("CREATE VIEW trials AS SELECT 'fake' AS trial_id")
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        append_trial_record(view_shadow, _make_record("vs1"))
    with pytest.raises(ValueError, match="missing trials table"):
        read_trial_ledger(view_shadow)

    extra_obj = tmp_path / "extra_obj.sqlite3"
    append_trial_record(extra_obj, _make_record("eo1"))
    with sqlite3.connect(str(extra_obj)) as conn:
        conn.execute("CREATE VIEW v_extra AS SELECT 1 AS x")
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        append_trial_record(extra_obj, _make_record("eo2"))
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        read_trial_ledger(extra_obj)

    # Non-writable existing corrupt page-2 WAL DB rejected cleanly with ValueError (zero stray sidecars).
    corrupt_dir = tmp_path / "corrupt_ro_dir"
    corrupt_dir.mkdir()
    corrupt_db = corrupt_dir / "corrupt_p2.sqlite3"
    append_trial_record(corrupt_db, _make_record("cp1"))
    raw = bytearray(corrupt_db.read_bytes())
    assert len(raw) >= 8192
    raw[4096:8192] = b"\xff" * 4096
    corrupt_db.write_bytes(bytes(raw))
    corrupt_db.chmod(0o444)
    corrupt_dir.chmod(0o555)
    try:
        with pytest.raises(ValueError, match="corrupt trial ledger"):
            read_trial_ledger(corrupt_db)
        with pytest.raises(ValueError, match="corrupt trial ledger"):
            append_trial_record(corrupt_db, _make_record("cp2"))
        assert sorted(p.name for p in corrupt_dir.iterdir()) == ["corrupt_p2.sqlite3"]
    finally:
        corrupt_dir.chmod(0o755)
        corrupt_db.chmod(0o644)

    # P2 #6: export_trial_ledger_jsonl rejects Tier-1 DBs, sidecars, symlinks, and self-overwrite.
    gen_db = tmp_path / "generation.sqlite3"
    gen_db.write_bytes(b"sentinel-gen")
    with pytest.raises(ValueError, match="Tier-1"):
        export_trial_ledger_jsonl(ledger, gen_db)
    assert gen_db.read_bytes() == b"sentinel-gen"

    disguised_t1 = tmp_path / "copy_prod.sqlite3"
    with sqlite3.connect(str(disguised_t1)) as conn:
        conn.execute("CREATE TABLE fills (fill_id TEXT PRIMARY KEY)")
    disg_before = disguised_t1.read_bytes()
    with pytest.raises(ValueError, match="Tier-1"):
        export_trial_ledger_jsonl(ledger, disguised_t1)
    assert disguised_t1.read_bytes() == disg_before

    ledger_before = ledger.read_bytes()
    with pytest.raises(ValueError, match="overwrite trial ledger"):
        export_trial_ledger_jsonl(ledger, ledger)
    for sfx in ("-wal", "-shm", "-journal"):
        with pytest.raises(ValueError, match="sidecar"):
            export_trial_ledger_jsonl(ledger, tmp_path / f"r3_ledger.sqlite3{sfx}")
    sym_out = tmp_path / "out_link.jsonl"
    sym_out.symlink_to(tmp_path / "real_out.jsonl")
    with pytest.raises(ValueError, match="symlink"):
        export_trial_ledger_jsonl(ledger, sym_out)
    assert ledger.read_bytes() == ledger_before

    # Material #3: SQLite signed 64-bit integer bounds validated in TrialRecord.
    max_i64 = (1 << 63) - 1
    with pytest.raises(ValueError, match="n_obs"):
        _make_record("big_n", n_obs=max_i64 + 1)
    with pytest.raises(ValueError, match="hypothesis_count"):
        _make_record("big_h", h=max_i64 + 1)
    big_ok_db = tmp_path / "max_i64.sqlite3"
    append_trial_record(big_ok_db, _make_record("ok_i64", n_obs=max_i64, h=max_i64, sr=None, p=0.5))
    loaded_i64 = read_trial_ledger(big_ok_db)
    assert loaded_i64.entries[0].record.n_obs == max_i64 and loaded_i64.total_trials == max_i64


def test_r3_readonly_wal_no_sidecars_0555_live_wal_fetch_json_and_tags(tmp_path: Path) -> None:
    # P1 #2: cleanly-closed WAL DBs leave zero -wal/-shm sidecars and work in 0555 dirs.
    t1_dir = tmp_path / "t1_wal"
    t1_dir.mkdir()
    disg_wal = t1_dir / "disguised.sqlite3"
    conn = sqlite3.connect(str(disg_wal))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE lots (lot_id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    assert sorted(p.name for p in t1_dir.iterdir()) == ["disguised.sqlite3"]
    with pytest.raises(ValueError, match="Tier-1"):
        assert_not_tier1_db(disg_wal)
    assert sorted(p.name for p in t1_dir.iterdir()) == ["disguised.sqlite3"]

    for_dir = tmp_path / "foreign_wal"
    for_dir.mkdir()
    f_wal = for_dir / "prediction_lab.sqlite3"
    fconn = sqlite3.connect(str(f_wal))
    fconn.execute("PRAGMA journal_mode=WAL")
    fconn.execute("CREATE TABLE pm_markets (market_id TEXT PRIMARY KEY)")
    fconn.commit()
    fconn.close()
    with pytest.raises(ValueError, match="unrelated SQLite database"):
        append_trial_record(f_wal, _make_record("fw1"))
    assert sorted(p.name for p in for_dir.iterdir()) == ["prediction_lab.sqlite3"]

    # Live uncheckpointed WAL: Tier-1 `lots` table written in -wal is STILL detected!
    live_dir = tmp_path / "live_wal"
    live_dir.mkdir()
    live_db = live_dir / "live.sqlite3"
    holder = sqlite3.connect(str(live_db), isolation_level=None)
    try:
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("PRAGMA wal_autocheckpoint=0")
        holder.execute("CREATE TABLE benign (id INTEGER PRIMARY KEY)")
        holder.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        holder.execute("CREATE TABLE lots (lot_id TEXT PRIMARY KEY)")
        assert (live_dir / "live.sqlite3-wal").stat().st_size > 0
        with pytest.raises(ValueError, match="Tier-1"):
            assert_not_tier1_db(live_db)
    finally:
        holder.close()

    # 0555 read-only parent directory for both read_trial_ledger and load_readonly_corpus (with P2 #9 tags check!).
    ro_dir = tmp_path / "ro_parent"
    ro_dir.mkdir()
    ldb = ro_dir / "ledger.sqlite3"
    append_trial_record(ldb, _make_record("ro1", p=0.05))
    gdb = ro_dir / "gen.sqlite3"
    db = _init_db(gdb)
    with db.connect() as c:
        for sid, ctx in (
            ("s_null", json.dumps({"signal": {"score": 0.5, "strategy_tags": None, "risk_tags": None}})),
            ("s_str", json.dumps({"signal": {"score": 0.5, "strategy_tags": "earnings_call", "risk_tags": "high_vol"}})),
            ("s_int", json.dumps({"signal": {"score": 0.5, "strategy_tags": 123, "risk_tags": {"a": 1}}})),
            ("s_ok", json.dumps({"signal": {"score": 0.5, "strategy_tags": ["ec", "", 99, "sc"], "risk_tags": ["gap"]}})),
        ):
            c.execute(
                "INSERT INTO signals VALUES (?, 'e1', 'p1', 'ek', 'earnings_call', 'AAPL', 'long', NULL, '2026-05-01T20:00:00Z', '2026-05-01', '100', '2026-05-01T20:00:00Z', 'h')",
                (sid,),
            )
            c.execute("INSERT INTO signal_candidate_contexts VALUES (?, ?, 'ph', '2026-05-01T20:00:00Z')", (sid, ctx))
    db.close()
    assert sorted(p.name for p in ro_dir.iterdir()) == ["gen.sqlite3", "ledger.sqlite3"]
    ro_dir.chmod(0o555)
    try:
        assert read_trial_ledger(ldb).total_records == 1
        corpus = load_readonly_corpus([gdb])
        assert sorted(p.name for p in ro_dir.iterdir()) == ["gen.sqlite3", "ledger.sqlite3"]
    finally:
        ro_dir.chmod(0o755)
    by_sid = {s.signal_id: s for s in corpus.signals}
    assert by_sid["s_null"].strategy_tags == () and by_sid["s_null"].risk_tags == ()
    assert by_sid["s_str"].strategy_tags == () and by_sid["s_str"].risk_tags == ()
    assert by_sid["s_int"].strategy_tags == () and by_sid["s_int"].risk_tags == ()
    assert by_sid["s_ok"].strategy_tags == ("ec", "sc") and by_sid["s_ok"].risk_tags == ("gap",)

    # P1 #4: 503 retry followed by 200 invalid JSON reports invalid_response, recovered=False, attempts=2 (no 3rd retry).
    class _Resp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status_code = status
            self.headers: dict[str, str] = {}
            self._body = body
            self.closed = False

        def iter_bytes(self, chunk_size: int | None = None):
            yield self._body

        def close(self) -> None:
            self.closed = True

    seen_resps: list[_Resp] = []
    now = [500.0]

    def _retry_then_bad_json(url: str, **opts: Any) -> _Resp:
        r = _Resp(503, b"retry") if not seen_resps else _Resp(200, b"{not json")
        seen_resps.append(r)
        return r

    with provider_budget(
        "prediction_markets", 510.0, clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        random_fn=lambda: 0.0, max_attempts=3, limits=((10, 1),), base_backoff=0.05, jitter=0.0,
    ) as diags:
        with pytest.raises(SourceFetchError) as exc_bad:
            fetch_strict_json(
                "prediction_markets", "https://example.com/m?secret=HIDE_ME", timeout=5.0,
                transport=_retry_then_bad_json,
            )
    assert exc_bad.value.reason_code == "invalid_response"
    assert exc_bad.value.attempts == 2
    assert "HIDE_ME" not in str(exc_bad.value)
    assert len(seen_resps) == 2 and all(r.closed for r in seen_resps)
    assert len(diags) == 1
    assert diags[0]["reason_code"] == "invalid_response"
    assert diags[0]["recovered"] is False
    assert diags[0]["attempts"] == 2

    # Valid JSON false / null / 0 still returned faithfully through captured list.
    for raw_b, expected in ((b"null", None), (b"false", False), (b"0", 0)):
        got = fetch_strict_json("prediction_markets", "https://example.com/v", timeout=1.0, transport=lambda u, _b=raw_b, **o: _Resp(200, _b))
        assert got is expected if expected in (None, False) else got == expected


def test_r4_wal_retry_sqlite_error_classification_quick_check_seed_and_np_bool(tmp_path: Path) -> None:
    """Round 4 regressions (#99 Bugs #1, #4, #6 + #97 Material #1)."""
    from tradingagents.strategies.orchestration import _io as io_mod

    assert_worktree_import(io_mod)

    # P1 #1: _configure_writable_wal skips PRAGMA journal_mode=WAL when already WAL and retries transient locks.
    class _FakeCursor:
        def __init__(self, row: tuple[str, ...] | None = ("wal",)) -> None:
            self._row = row

        def fetchone(self) -> tuple[str, ...] | None:
            return self._row

    class _FakeConn:
        def __init__(self, modes: list[str], fail_wal_times: int = 0) -> None:
            self.calls: list[str] = []
            self._modes = list(modes)
            self._fail_wal_times = fail_wal_times

        def execute(self, sql: str) -> _FakeCursor:
            self.calls.append(sql)
            if sql == "PRAGMA journal_mode":
                mode = self._modes.pop(0) if len(self._modes) > 1 else self._modes[0]
                return _FakeCursor((mode,))
            if sql == "PRAGMA journal_mode=WAL":
                if self._fail_wal_times > 0:
                    self._fail_wal_times -= 1
                    raise sqlite3.OperationalError("database is locked")
                return _FakeCursor(("wal",))
            return _FakeCursor(None)

    already_wal = _FakeConn(["wal"])
    io_mod._configure_writable_wal(already_wal, 1000)  # type: ignore[arg-type]
    assert already_wal.calls == ["PRAGMA journal_mode", "PRAGMA synchronous=FULL"]

    raced_wal = _FakeConn(["delete", "wal"], fail_wal_times=1)
    io_mod._configure_writable_wal(raced_wal, 2000)  # type: ignore[arg-type]
    non_bt_calls = [c for c in raced_wal.calls if not c.startswith("PRAGMA busy_timeout=")]
    bt_vals = [int(c.split("=", 1)[1]) for c in raced_wal.calls if c.startswith("PRAGMA busy_timeout=")]
    assert non_bt_calls == [
        "PRAGMA journal_mode",
        "PRAGMA journal_mode=WAL",
        "PRAGMA journal_mode",
        "PRAGMA synchronous=FULL",
    ]
    assert len(bt_vals) >= 2 and all(1 <= v < 2000 for v in bt_vals[:-1]) and bt_vals[-1] == 2000
    assert raced_wal.calls[-1] == "PRAGMA busy_timeout=2000"

    no_retry = _FakeConn(["delete"], fail_wal_times=1)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(no_retry, 0)  # type: ignore[arg-type]
    assert no_retry.calls == ["PRAGMA journal_mode", "PRAGMA journal_mode=WAL"]

    # Simultaneous 6-thread Barrier opens & appends on brand-new SQLite files hit 0 lock errors.
    for trial in range(10):
        db_open = tmp_path / f"barrier_open_{trial}.sqlite3"
        barrier_o = threading.Barrier(6)
        errs_o: list[BaseException] = []

        def _worker_open() -> None:
            try:
                barrier_o.wait(timeout=5.0)
                with io_mod.open_sqlite(db_open, readonly=False) as c:
                    assert str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            except BaseException as exc:
                errs_o.append(exc)

        ts_o = [threading.Thread(target=_worker_open) for _ in range(6)]
        for t in ts_o:
            t.start()
        for t in ts_o:
            t.join(timeout=15.0)
        assert not errs_o, errs_o

        db_led = tmp_path / f"barrier_led_{trial}.sqlite3"
        barrier_l = threading.Barrier(6)
        errs_l: list[BaseException] = []

        def _worker_led(idx: int) -> None:
            try:
                barrier_l.wait(timeout=5.0)
                append_trial_record(db_led, _make_record(f"b{trial}_{idx}", p=0.2))
            except BaseException as exc:
                errs_l.append(exc)

        ts_l = [threading.Thread(target=_worker_led, args=(i,)) for i in range(6)]
        for t in ts_l:
            t.start()
        for t in ts_l:
            t.join(timeout=15.0)
        assert not errs_l, errs_l
        assert read_trial_ledger(db_led).total_records == 6

    # P1 #1: classify_sqlite_error preserves non-corruption OperationalErrors (even inside a path containing "corrupt").
    tricky_path = tmp_path / "corrupt_named_dir" / "ledger.sqlite3"
    for msg in (
        "database is locked",
        "database is busy",
        "attempt to write a readonly database",
        "unable to open database file",
        "disk I/O error",
        "access permission denied",
    ):
        raw_err = sqlite3.OperationalError(msg)
        classified = classify_sqlite_error(raw_err, tricky_path, label="trial ledger database")
        assert isinstance(classified, sqlite3.OperationalError), (msg, classified)
        assert not str(classified).startswith("corrupt "), classified
        # Re-classifying an already-classified OperationalError neither flips to ValueError nor double-prefixes.
        re_classified = classify_sqlite_error(classified, tricky_path, label="trial ledger database")
        assert isinstance(re_classified, sqlite3.OperationalError)
        assert str(re_classified) == str(classified)

    for corrupt_err in (
        sqlite3.DatabaseError("database disk image is malformed"),
        sqlite3.DatabaseError("file is not a database"),
        sqlite3.DatabaseError("file is encrypted or is not a database"),
        sqlite3.OperationalError("malformed database schema (trials)"),
    ):
        classified = classify_sqlite_error(corrupt_err, tricky_path, label="trial ledger database")
        assert isinstance(classified, ValueError) and str(classified).startswith("corrupt trial ledger database ")

    # Appending to a VALID ledger inside a 0555 dir raises OperationalError (never "corrupt trial ledger database").
    ro_dir = tmp_path / "valid_ro_dir"
    ro_dir.mkdir()
    ro_ledger = ro_dir / "ledger.sqlite3"
    append_trial_record(ro_ledger, _make_record("ok1", p=0.1))
    ro_ledger.chmod(0o444)
    ro_dir.chmod(0o555)
    try:
        with pytest.raises(sqlite3.OperationalError) as exc_ro:
            append_trial_record(ro_ledger, _make_record("ok2", p=0.2))
        assert "corrupt" not in str(exc_ro.value).lower()
    finally:
        ro_dir.chmod(0o755)
        ro_ledger.chmod(0o644)

    # Material #1: shared assert_sqlite_quick_check checks healthy, corrupt page-2, and transient lock error.
    with io_mod.open_sqlite(ro_ledger, readonly=True) as ok_conn:
        assert_sqlite_quick_check(ok_conn, ro_ledger, label="trial ledger database")
    bad_qc = tmp_path / "bad_qc.sqlite3"
    append_trial_record(bad_qc, _make_record("qc1"))
    raw_bytes = bytearray(bad_qc.read_bytes())
    raw_bytes[4096:8192] = b"\xff" * 4096
    bad_qc.write_bytes(bytes(raw_bytes))
    with io_mod.open_sqlite(bad_qc, readonly=True, immutable=True) as bad_conn:
        with pytest.raises(ValueError, match="corrupt custom lab"):
            assert_sqlite_quick_check(bad_conn, bad_qc, label="custom lab")

    class _LockedConn:
        def execute(self, _sql: str) -> Any:
            raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="busy/locked"):
        assert_sqlite_quick_check(_LockedConn(), ro_ledger, label="custom lab")  # type: ignore[arg-type]

    # P2 #4: negative seed raises ValueError everywhere (including constant arrays & summarize_sample).
    for fn in (
        lambda: bootstrap_ci([1.0, 1.0], n_resamples=10, seed=-1),
        lambda: bootstrap_ci([1.0, 2.0, 3.0], n_resamples=10, seed=-1),
        lambda: matched_random_null([], [], n_draws=10, seed=-1),
        lambda: summarize_sample([0.01, 0.02, 0.03], n_resamples=20, seed=-1),
    ):
        with pytest.raises(ValueError, match="seed must be >= 0"):
            fn()
    assert bootstrap_ci([1.0, 1.0], n_resamples=10, seed=0).seed == 0
    assert summarize_sample([0.01, 0.02, 0.03], n_resamples=20, seed=0)["bootstrap_ci"] is not None

    # P2 #6: _parse_text_float and classify_cap_tier reject np.bool_ while keeping np.float64/np.int64/Decimal/bytes.
    assert _parse_text_float(np.bool_(True)) is None
    assert _parse_text_float(np.bool_(False)) is None
    assert _parse_text_float(True) is None
    assert _parse_text_float(1 + 2j) is None
    assert _parse_text_float(object()) is None
    assert classify_cap_tier(np.bool_(True)) == "etf_or_unknown"  # type: ignore[arg-type]
    assert _parse_text_float(np.float64(2.5)) == pytest.approx(2.5)
    assert _parse_text_float(np.int64(7)) == pytest.approx(7.0)
    assert _parse_text_float(Decimal("3.25")) == pytest.approx(3.25)
    assert _parse_text_float(b"1.5") == pytest.approx(1.5)
    assert _parse_text_float(bytearray(b"4.5")) == pytest.approx(4.5)


def test_r5_mixed_bool_sidecar_wal_deadline_and_sqlite_code_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 5 regressions (#113 P2 #2, #3, #4, #6)."""
    from collections import deque
    import time

    from tradingagents.strategies.experiments import _common as common_mod
    from tradingagents.strategies.experiments import stats as stats_mod
    from tradingagents.strategies.orchestration import _io as io_mod

    assert_worktree_import(io_mod)
    assert_worktree_import(common_mod)
    assert_worktree_import(stats_mod)

    # P2 #2: Mixed bool / np.bool_ sequences rejected before np.asarray promotion.
    with pytest.raises(ValueError, match="not booleans"):
        benjamini_hochberg([False, 0.04])
    for bad_seq in (
        [True, 2.0, 3.0],
        (np.bool_(True), 2.0, 3.0),
        deque([False, 1.0, 2.0]),
        memoryview(np.array([True, False])),
        True,
        np.bool_(False),
    ):
        with pytest.raises(ValueError, match="not booleans"):
            ttest_1samp(bad_seq)  # type: ignore[arg-type]

    class _SeqLike:
        def __len__(self) -> int:
            return 3

        def __getitem__(self, idx: int) -> Any:
            return [np.bool_(False), 1.0, 2.0][idx]

    with pytest.raises(ValueError, match="not booleans"):
        ttest_1samp(_SeqLike())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not booleans"):
        fit_ols_factor_model([1, 2, 3, 4], [[True, 1], [False, 2], [True, 4], [False, 3]])
    with pytest.raises(ValueError, match="not booleans"):
        fit_ols_factor_model(
            [1, 2],
            [np.array([True, False]), np.array([1.0, 2.0])],  # type: ignore[arg-type]
        )
    obj_nested = np.empty(2, dtype=object)
    obj_nested[0] = [True, 1.0]
    obj_nested[1] = [2.0, 3.0]
    with pytest.raises(ValueError, match="not booleans"):
        ttest_1samp(obj_nested)

    deep: Any = True
    for _ in range(1500):
        deep = [deep]
    with pytest.raises(ValueError, match="not booleans"):
        ttest_1samp(deep)

    cyclic: list[Any] = []
    cyclic.append(cyclic)
    cyclic.append(True)
    with pytest.raises(ValueError, match="not booleans"):
        ttest_1samp(cyclic)

    assert benjamini_hochberg([0.01, 0.04]).rejected == (True, True)
    assert ttest_1samp(range(1, 5)).mean == pytest.approx(2.5)
    assert ttest_1samp(np.array([1.0, 2.0, 3.0])).mean == pytest.approx(2.0)

    # P2 #3: assert_not_tier1_db sidecar branch catches DatabaseError and uses short 100ms timeout.
    ro_dir = tmp_path / "ro_wal_dir"
    ro_dir.mkdir()
    ro_db = ro_dir / "other.sqlite3"
    c_ro = sqlite3.connect(str(ro_db))
    c_ro.execute("PRAGMA journal_mode=WAL")
    c_ro.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    c_ro.execute("INSERT INTO notes VALUES (1)")
    c_ro.commit()
    # Leave an uncheckpointed -wal sibling while closing via companion file check.
    wal_file = ro_dir / "other.sqlite3-wal"
    if not wal_file.exists():
        wal_file.write_bytes(b"wal-bytes")
    c_ro.close()
    wal_file.write_bytes(b"wal-bytes")
    ro_dir.chmod(0o555)
    try:
        with pytest.raises(ValueError, match="refusing SQLite sidecar path"):
            assert_not_tier1_db(wal_file)
    finally:
        ro_dir.chmod(0o755)

    excl_db = tmp_path / "excl_wal.sqlite3"
    excl_conn = sqlite3.connect(str(excl_db))
    try:
        excl_conn.execute("PRAGMA journal_mode=WAL")
        excl_conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        excl_conn.execute("BEGIN EXCLUSIVE")
        excl_conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
        excl_conn.execute("INSERT INTO notes VALUES (1)")
        t0 = time.monotonic()
        with pytest.raises(ValueError, match="refusing SQLite sidecar path"):
            assert_not_tier1_db(tmp_path / "excl_wal.sqlite3-wal")
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"sidecar check stalled {elapsed:.2f}s instead of ~0.1s"
    finally:
        excl_conn.rollback()
        excl_conn.close()

    t1_db = tmp_path / "disguised_t1.sqlite3"
    with sqlite3.connect(str(t1_db)) as tc:
        tc.execute("CREATE TABLE fills (id INTEGER PRIMARY KEY)")
    with pytest.raises(ValueError, match="refusing Tier-1 database sidecar"):
        assert_not_tier1_db(tmp_path / "disguised_t1.sqlite3-wal")

    t1_named_dir = tmp_path / "Tier-1"
    t1_named_dir.mkdir()
    corrupt_comp = t1_named_dir / "bad.sqlite3"
    corrupt_comp.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4080)
    with pytest.raises(ValueError, match="refusing SQLite sidecar path"):
        assert_not_tier1_db(t1_named_dir / "bad.sqlite3-wal")

    # P2 #4: _configure_writable_wal bounds retries strictly by deadline and clamps busy_timeout.
    class _Cur:
        def __init__(self, row: tuple[str, ...] | None) -> None:
            self._row = row

        def fetchone(self) -> tuple[str, ...] | None:
            return self._row

    # (a) 995ms lock inside 1000ms timeout must NOT sleep 5ms and start a second 1000ms attempt.
    now = [0.0]
    sleeps: list[float] = []
    monkeypatch.setattr(io_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(io_mod.time, "sleep", lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + dt)))
    monkeypatch.setattr(io_mod.random, "random", lambda: 0.5)

    class _SlowLockConn:
        def __init__(self, first_wait_s: float, initial_timeout_ms: int) -> None:
            self.attempts = 0
            self.first_wait_s = first_wait_s
            self.timeout_ms = initial_timeout_ms
            self.pragmas: list[str] = []

        def execute(self, sql: str) -> _Cur:
            self.pragmas.append(sql)
            if sql.startswith("PRAGMA busy_timeout="):
                self.timeout_ms = int(sql.split("=", 1)[1])
                return _Cur(None)
            if sql == "PRAGMA journal_mode":
                return _Cur(("delete",))
            if sql == "PRAGMA journal_mode=WAL":
                self.attempts += 1
                wait_s = self.first_wait_s if self.attempts == 1 else self.timeout_ms / 1000.0
                now[0] += wait_s
                raise sqlite3.OperationalError("database is locked")
            return _Cur(None)

    slow_995 = _SlowLockConn(0.995, 1000)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(slow_995, 1000)  # type: ignore[arg-type]
    assert slow_995.attempts == 1 and sleeps == [] and now[0] == pytest.approx(0.995)

    # (b) 400ms first lock retries with clamped busy_timeout (total <= 1000ms) and restores 1000ms in finally.
    now[0] = 0.0
    sleeps.clear()
    slow_400 = _SlowLockConn(0.400, 1000)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(slow_400, 1000)  # type: ignore[arg-type]
    assert slow_400.attempts == 2
    assert now[0] <= 1.0 + 1e-9
    bt_calls = [int(p.split("=", 1)[1]) for p in slow_400.pragmas if p.startswith("PRAGMA busy_timeout=")]
    assert bt_calls[0] == 585 and bt_calls[-1] == 1000

    # (c) Instant deadlocks retry across the full 10_000ms window (not capped at 20 attempts / ~1.86s).
    now[0] = 0.0
    sleeps.clear()
    instant = _SlowLockConn(0.0, 10000)

    def _instant_exec(sql: str) -> _Cur:
        instant.pragmas.append(sql)
        if sql == "PRAGMA journal_mode":
            return _Cur(("delete",))
        if sql == "PRAGMA journal_mode=WAL":
            instant.attempts += 1
            raise sqlite3.OperationalError("database is locked")
        return _Cur(None)

    instant.execute = _instant_exec  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(instant, 10000)  # type: ignore[arg-type]
    assert instant.attempts > 100
    assert max(sleeps) <= 0.08 + 1e-12
    assert 9.9 <= now[0] <= 10.0
    assert instant.pragmas[-1] == "PRAGMA busy_timeout=10000"

    # (d) OS oversleep past deadline aborts immediately without launching a post-deadline retry.
    now[0] = 0.0
    monkeypatch.setattr(io_mod.time, "sleep", lambda _dt: now.__setitem__(0, 1.05))
    over_conn = _SlowLockConn(0.100, 1000)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(over_conn, 1000)  # type: ignore[arg-type]
    assert over_conn.attempts == 1

    # (e) If PRAGMA journal_mode consumes 350ms of a 500ms budget (EXCLUSIVE->SHARED handoff),
    # PRAGMA journal_mode=WAL is clamped to the remaining 150ms instead of stacking another 500ms.
    now[0] = 0.0
    monkeypatch.setattr(io_mod.time, "sleep", lambda dt: now.__setitem__(0, now[0] + dt))

    class _HandoffConn:
        def __init__(self) -> None:
            self.bt = 500
            self.pragmas: list[str] = []

        def execute(self, sql: str) -> _Cur:
            self.pragmas.append(sql)
            if sql.startswith("PRAGMA busy_timeout="):
                self.bt = int(sql.split("=", 1)[1])
                return _Cur(None)
            if sql == "PRAGMA journal_mode":
                now[0] += 0.350
                return _Cur(("delete",))
            if sql == "PRAGMA journal_mode=WAL":
                now[0] += self.bt / 1000.0
                raise sqlite3.OperationalError("database is locked")
            return _Cur(None)

    handoff = _HandoffConn()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(handoff, 500)  # type: ignore[arg-type]
    assert now[0] == pytest.approx(0.500)
    assert "PRAGMA busy_timeout=150" in handoff.pragmas
    assert handoff.pragmas[-1] == "PRAGMA busy_timeout=500"

    # P2 #6: classify_sqlite_error numeric code precedence + sqlite_errorcode/sqlite_errorname preservation.
    locked_corrupt_name = sqlite3.OperationalError("database table is locked: corrupt_audit")
    locked_corrupt_name.sqlite_errorcode = 6
    locked_corrupt_name.sqlite_errorname = "SQLITE_LOCKED"
    cls_lock = classify_sqlite_error(locked_corrupt_name, Path("/tmp/a.db"))
    assert isinstance(cls_lock, sqlite3.OperationalError)
    assert getattr(cls_lock, "sqlite_errorcode", None) == 6
    assert getattr(cls_lock, "sqlite_errorname", None) == "SQLITE_LOCKED"

    cantopen_corrupt_path = sqlite3.OperationalError("unable to open /tmp/corrupt/a.db")
    cantopen_corrupt_path.sqlite_errorcode = 14
    cantopen_corrupt_path.sqlite_errorname = "SQLITE_CANTOPEN"
    cls_open = classify_sqlite_error(cantopen_corrupt_path, Path("/tmp/corrupt/a.db"))
    assert isinstance(cls_open, sqlite3.OperationalError)
    assert getattr(cls_open, "sqlite_errorcode", None) == 14
    assert getattr(cls_open, "sqlite_errorname", None) == "SQLITE_CANTOPEN"

    ext_busy = sqlite3.OperationalError("corrupt table snapshot busy")
    ext_busy.sqlite_errorcode = 517  # SQLITE_BUSY_SNAPSHOT (primary 5)
    cls_ext = classify_sqlite_error(ext_busy, Path("/tmp/corrupt_backup/ledger.sqlite3"), label="SQLite database")
    assert isinstance(cls_ext, sqlite3.OperationalError)
    assert getattr(cls_ext, "sqlite_errorcode", None) == 517

    rewrapped = classify_sqlite_error(cls_ext, Path("/tmp/corrupt_backup/ledger.sqlite3"), label="trial ledger database")
    assert isinstance(rewrapped, sqlite3.OperationalError)
    assert getattr(rewrapped, "sqlite_errorcode", None) == 517

    codeless_busy = sqlite3.OperationalError("database is locked")
    cls_cl = classify_sqlite_error(codeless_busy, Path("/tmp/corrupt_backup/ledger.sqlite3"), label="SQLite database")
    rewrapped_cl = classify_sqlite_error(cls_cl, Path("/tmp/corrupt_backup/ledger.sqlite3"), label="trial ledger database")
    assert isinstance(rewrapped_cl, sqlite3.OperationalError)

    explicit_corrupt = sqlite3.OperationalError("database is locked")
    explicit_corrupt.sqlite_errorcode = 11  # SQLITE_CORRUPT beats lock token
    cls_corrupt = classify_sqlite_error(explicit_corrupt, Path("/tmp/a.db"))
    assert isinstance(cls_corrupt, ValueError) and str(cls_corrupt).startswith("corrupt SQLite database ")

    schema_corrupt = sqlite3.OperationalError("malformed database schema (trials)")
    schema_corrupt.sqlite_errorcode = 1  # SQLITE_ERROR falls back to token check
    assert isinstance(classify_sqlite_error(schema_corrupt, Path("/tmp/a.db")), ValueError)
