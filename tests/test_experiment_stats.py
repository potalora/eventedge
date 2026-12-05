"""Behavioral tests for zero-scipy experiment statistics and append-only trial ledger."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from statistics import NormalDist

import numpy as np
import pytest

from tradingagents.strategies.experiments.stats import (
    OlsFactorModel,
    benjamini_hochberg,
    bootstrap_ci,
    compute_abnormal_returns,
    deflated_sharpe_ratio,
    fit_ols_factor_model,
    matched_random_null,
    student_t_two_sided_p,
    sum_car,
    ttest_1samp,
)
from tradingagents.strategies.experiments.trial_ledger import (
    TrialRecord,
    append_trial_record,
    read_trial_ledger,
)

# Published two-sided Student-t critical quantiles (p_two_sided, t_crit) across df.
PUBLISHED_T_QUANTILES: dict[int, tuple[tuple[float, float], ...]] = {
    1: (
        (0.50, 1.000000000000),
        (0.20, 3.077683537175),
        (0.10, 6.313751514675),
        (0.05, 12.706204736175),
        (0.01, 63.656741162872),
        (0.001, 636.619248768720),
    ),
    2: (
        (0.50, 0.816496580928),
        (0.20, 1.885618083164),
        (0.10, 2.919985580354),
        (0.05, 4.302652729749),
        (0.01, 9.924843200918),
        (0.001, 31.599054576444),
    ),
    5: (
        (0.50, 0.726686843800),
        (0.20, 1.475884048824),
        (0.10, 2.015048373333),
        (0.05, 2.570581835636),
        (0.01, 4.032142983555),
        (0.001, 6.868826625881),
    ),
    10: (
        (0.50, 0.699812061312),
        (0.20, 1.372183641110),
        (0.10, 1.812461122812),
        (0.05, 2.228138851986),
        (0.01, 3.169272672617),
        (0.001, 4.586893858703),
    ),
    30: (
        (0.50, 0.682755693321),
        (0.20, 1.310415025391),
        (0.10, 1.697260886594),
        (0.05, 2.042272456301),
        (0.01, 2.749995653567),
        (0.001, 3.645958635042),
    ),
    120: (
        (0.50, 0.676539724913),
        (0.20, 1.288646233656),
        (0.10, 1.657650899355),
        (0.05, 1.979930405082),
        (0.01, 2.617421145107),
        (0.001, 3.373453768563),
    ),
    1000: (
        (0.50, 0.674735164607),
        (0.20, 1.282398721461),
        (0.10, 1.646378817285),
        (0.05, 1.962339080826),
        (0.01, 2.580754698066),
        (0.001, 3.300282648424),
    ),
}


def test_student_t_two_sided_p_matches_published_quantiles() -> None:
    for df, pairs in PUBLISHED_T_QUANTILES.items():
        for expected_p, t_crit in pairs:
            got_pos = student_t_two_sided_p(t_crit, df)
            got_neg = student_t_two_sided_p(-t_crit, df)
            assert abs(got_pos - expected_p) <= 1e-7, (df, expected_p, got_pos)
            assert got_pos == pytest.approx(got_neg, abs=1e-15)


def test_student_t_closed_forms_and_validation() -> None:
    assert student_t_two_sided_p(0.0, 5) == 1.0
    assert student_t_two_sided_p(1e200, 10) == 0.0
    # Cauchy (df=1) and df=2 exact analytic formulas
    for t_val in (1e-6, 0.25, 1.75, 8.5):
        cauchy = 1.0 - (2.0 / math.pi) * math.atan(t_val)
        assert student_t_two_sided_p(t_val, 1) == pytest.approx(cauchy, abs=1e-12)
        df2 = 1.0 - t_val / math.sqrt(2.0 + t_val * t_val)
        assert student_t_two_sided_p(t_val, 2) == pytest.approx(df2, abs=1e-12)

    for bad_df in (0, -3, 1.5, True):
        with pytest.raises(ValueError):
            student_t_two_sided_p(1.5, bad_df)  # type: ignore[arg-type]
    for bad_t in (float("nan"), float("inf"), float("-inf"), False):
        with pytest.raises(ValueError):
            student_t_two_sided_p(bad_t, 5)  # type: ignore[arg-type]


def test_fit_ols_factor_model_recovers_parameters_and_abnormal_returns() -> None:
    rng = np.random.default_rng(42)
    x = rng.normal(0.0, 0.01, size=(60, 3))
    true_alpha = 0.0005
    true_betas = np.array([1.2, -0.4, 0.7])
    y_exact = true_alpha + x @ true_betas
    m_exact = fit_ols_factor_model(y_exact, x)
    assert m_exact.alpha == pytest.approx(true_alpha, abs=1e-12)
    assert np.allclose(m_exact.betas, true_betas, atol=1e-10)
    assert m_exact.r_squared == pytest.approx(1.0, abs=1e-12)
    assert m_exact.residual_std == pytest.approx(0.0, abs=1e-12)
    assert m_exact.n_obs == 60

    # Small-scale 1D factor input remains well-conditioned.
    f1 = rng.normal(0.0, 1e-4, size=40)
    y1 = 2e-5 + 1.5 * f1
    m1 = fit_ols_factor_model(y1, f1)
    assert m1.betas[0] == pytest.approx(1.5, rel=1e-9)

    # Noisy regression cross-checked against direct normal equations.
    noise = rng.normal(0.0, 0.003, size=60)
    y_noisy = y_exact + noise
    m_noisy = fit_ols_factor_model(y_noisy, x)
    design = np.column_stack([np.ones(60), x])
    coef_ref = np.linalg.solve(design.T @ design, design.T @ y_noisy)
    resid_ref = y_noisy - design @ coef_ref
    assert m_noisy.alpha == pytest.approx(coef_ref[0], abs=1e-12)
    assert np.allclose(m_noisy.betas, coef_ref[1:], atol=1e-10)
    assert m_noisy.residual_std == pytest.approx(
        math.sqrt(float(resid_ref @ resid_ref) / (60 - 4)), abs=1e-12
    )

    # Abnormal returns and CAR sum exact injected shocks.
    x_evt = np.array([[0.01, 0.0, -0.01], [-0.005, 0.002, 0.004]])
    shocks = np.array([0.015, -0.003])
    y_evt = true_alpha + x_evt @ true_betas + shocks
    ar = compute_abnormal_returns(y_evt, x_evt, m_exact)
    assert np.allclose(ar, shocks, atol=1e-12)
    assert sum_car(ar) == pytest.approx(0.012, abs=1e-12)


def test_ols_and_car_fail_closed_on_invalid_inputs() -> None:
    x = np.array([[0.01, 0.02], [0.02, 0.04], [0.03, 0.06], [0.04, 0.08], [0.05, 0.10]])
    y = np.array([0.01, 0.02, 0.03, 0.04, 0.05])
    with pytest.raises(ValueError, match="rank-deficient"):
        fit_ols_factor_model(y, x)
    with pytest.raises(ValueError, match="constant"):
        fit_ols_factor_model(y, np.ones((5, 1)) * 0.005)
    with pytest.raises(ValueError, match="constant"):
        fit_ols_factor_model(y, np.full((5, 1), 0.05))
    with pytest.raises(ValueError, match="insufficient"):
        fit_ols_factor_model([0.01, 0.02], [0.01, 0.03])
    with pytest.raises(ValueError, match="length"):
        fit_ols_factor_model([0.01, 0.02, 0.03, 0.04], [0.01, 0.02, 0.03])
    with pytest.raises(ValueError, match="non-finite"):
        fit_ols_factor_model([0.01, float("nan"), 0.03, 0.04], [0.01, 0.02, 0.03, 0.05])
    with pytest.raises(ValueError, match="booleans"):
        fit_ols_factor_model([True, False, True, False], [0.01, 0.02, 0.03, 0.04])

    model = OlsFactorModel(alpha=0.0, betas=(1.0,), r_squared=1.0, residual_std=0.0, n_obs=10)
    with pytest.raises(ValueError):
        compute_abnormal_returns([], np.empty((0, 1)), model)
    with pytest.raises(ValueError):
        compute_abnormal_returns([0.01], [[0.01, 0.02]], model)
    with pytest.raises(ValueError):
        sum_car([])
    with pytest.raises(ValueError):
        sum_car([0.01, float("inf")])


def test_ttest_1samp_and_bootstrap_ci() -> None:
    empty = ttest_1samp([])
    assert empty.n == 0 and empty.mean is None and empty.p_value is None

    single = ttest_1samp([0.02])
    assert single.n == 1 and single.mean == pytest.approx(0.02) and single.t_stat is None

    const = ttest_1samp([0.05, 0.05, 0.05], popmean=0.0)
    assert const.std == 0.0 and const.t_stat is None and const.p_value is None

    vals = [0.01, 0.02, 0.03, 0.04, 0.05, 0.06]
    res = ttest_1samp(vals, popmean=0.0)
    expected_mean = 0.035
    expected_std = math.sqrt(sum((v - expected_mean) ** 2 for v in vals) / 5)
    expected_t = expected_mean / (expected_std / math.sqrt(6))
    assert res.mean == pytest.approx(expected_mean)
    assert res.std == pytest.approx(expected_std)
    assert res.t_stat == pytest.approx(expected_t)
    assert res.p_value == pytest.approx(student_t_two_sided_p(expected_t, 5))
    assert res.p_value is not None and res.p_value < 0.01

    ci_a = bootstrap_ci(vals, n_resamples=500, seed=7)
    ci_b = bootstrap_ci(vals, n_resamples=500, seed=7)
    assert ci_a == ci_b
    assert ci_a.lower < ci_a.estimate < ci_a.upper
    assert bootstrap_ci([0.04], n_resamples=100, seed=0).lower == pytest.approx(0.04)

    with pytest.raises(ValueError):
        bootstrap_ci([])
    with pytest.raises(ValueError):
        bootstrap_ci([0.01, float("nan")])
    with pytest.raises(ValueError):
        bootstrap_ci([0.01, 0.02], alpha=1.0)


def test_matched_random_null_exact_fallback_and_skip_disclosure() -> None:
    peers = [
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": -0.002},
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.001},
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.000},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": -0.001},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.002},
        # Sparse sector bucket on 2026-01-07 (only 1 industrial, 2 total large longs)
        {"session": "2026-01-07", "cap_tier": "large", "sector": "industrials", "direction": "long", "value": 0.000},
        {"session": "2026-01-07", "cap_tier": "large", "sector": "energy", "direction": "long", "value": 0.001},
    ]
    exact_events = [
        {"session": "2026-01-05", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.08},
        {"session": "2026-01-06", "cap_tier": "large", "sector": "tech", "direction": "long", "value": 0.07},
    ]
    res_exact = matched_random_null(exact_events, peers, n_draws=500, seed=11)
    assert res_exact.status == "ok"
    assert res_exact.exact_matched_count == 2
    assert res_exact.fallback_count == 0
    assert res_exact.skipped_count == 0
    assert res_exact.spread is not None and res_exact.spread > 0.07
    assert res_exact.p_value == pytest.approx(1.0 / 501.0)
    assert res_exact == matched_random_null(exact_events, peers, n_draws=500, seed=11)

    sparse_events = exact_events + [
        {"session": "2026-01-07", "cap_tier": "large", "sector": "industrials", "direction": "long", "value": 0.05},
        {"session": "2026-01-08", "cap_tier": "micro", "sector": "tech", "direction": "short", "value": 0.02},
    ]
    res_fb = matched_random_null(sparse_events, peers, n_draws=200, seed=3, allow_fallback=True)
    assert res_fb.status == "ok_with_fallback"
    assert res_fb.exact_matched_count == 2
    assert res_fb.fallback_count == 1
    assert res_fb.fallback_breakdown == {"session_cap_tier_direction": 1}
    assert res_fb.skipped_count == 1

    res_strict = matched_random_null(sparse_events, peers, n_draws=200, seed=3, allow_fallback=False)
    assert res_strict.fallback_count == 0
    assert res_strict.skipped_count == 2

    res_none = matched_random_null(
        [{"session": "2026-01-09", "cap_tier": "micro", "sector": "tech", "direction": "long", "value": 0.01}],
        peers,
        n_draws=50,
    )
    assert res_none.status == "insufficient_data" and res_none.spread is None


def test_deflated_sharpe_ratio_monotonic_and_fail_closed() -> None:
    # Single trial matches exact Probabilistic Sharpe Ratio using per-period SR.
    sr, t_obs, skew, kurt = 0.15, 252, -0.3, 4.5
    r1 = deflated_sharpe_ratio(sr, t_obs, n_trials=1, skewness=skew, kurtosis=kurt)
    var_fac = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr
    expected_z = sr / math.sqrt(var_fac / (t_obs - 1))
    assert r1.status == "ok"
    assert r1.expected_max_sr == 0.0
    assert r1.dsr == pytest.approx(NormalDist().cdf(expected_z), abs=1e-12)

    # Strictly decreases as multiple-testing burden rises.
    r10 = deflated_sharpe_ratio(sr, t_obs, n_trials=10, skewness=skew, kurtosis=kurt)
    r100 = deflated_sharpe_ratio(sr, t_obs, n_trials=100, skewness=skew, kurtosis=kurt)
    r1000 = deflated_sharpe_ratio(sr, t_obs, n_trials=1000, skewness=skew, kurtosis=kurt)
    assert r1.dsr is not None and r10.dsr is not None and r100.dsr is not None and r1000.dsr is not None
    assert r1.dsr > r10.dsr > r100.dsr > r1000.dsr

    # Negative variance denominator fails closed (dsr=None, status="invalid_variance").
    bad_var = deflated_sharpe_ratio(1.0, 50, n_trials=5, skewness=5.0, kurtosis=1.5)
    assert bad_var.dsr is None and bad_var.status == "invalid_variance"

    # Non-finite continuous inputs fail closed without raising NaN into JSON.
    for bad in (float("nan"), float("inf"), float("-inf")):
        out = deflated_sharpe_ratio(bad, 50, n_trials=2)
        assert out.dsr is None and out.status == "invalid_variance"

    # Huge n_trials where 1 - 1/n_trials saturates to 1.0 in float64 fails closed (no StatisticsError).
    huge = deflated_sharpe_ratio(0.2, 50, n_trials=10**18)
    assert huge.dsr is None and huge.status == "invalid_variance"

    with pytest.raises(ValueError):
        deflated_sharpe_ratio(0.1, 2, n_trials=1)
    with pytest.raises(ValueError):
        deflated_sharpe_ratio(0.1, 10, n_trials=0)


def test_benjamini_hochberg_exact_and_fail_closed() -> None:
    # Unsorted textbook vector verifies ordering preservation & monotonicity clamp.
    ps = [0.23, 0.001, 0.041, 0.80, 0.008, 0.039]
    res = benjamini_hochberg(ps, alpha=0.05)
    # Sorted: [0.001(1), 0.008(2), 0.039(3), 0.041(4), 0.23(5), 0.80(6)]
    # Raw m*p/rank: [0.006, 0.024, 0.078, 0.0615, 0.276, 0.80]
    # Monotonic:    [0.006, 0.024, 0.0615, 0.0615, 0.276, 0.80]
    expected_q = [0.276, 0.006, 0.0615, 0.80, 0.024, 0.0615]
    assert np.allclose(res.q_values, expected_q, atol=1e-12)
    assert res.rejected == (False, True, False, False, True, False)
    assert res.n_rejected == 2

    assert benjamini_hochberg([]).n_tests == 0

    for bad_list in ([float("nan")], [float("inf")], [-0.001], [1.001], [True]):
        with pytest.raises(ValueError):
            benjamini_hochberg(bad_list)  # type: ignore[arg-type]


def _make_record(trial_id: str, *, sr: float | None = 0.15, p: float | None = 0.01, n_obs: int = 60, h: int = 1) -> TrialRecord:
    return TrialRecord(
        trial_id=trial_id,
        recorded_at="2026-06-01T20:00:00Z",
        experiment_kind="offline_audit",
        label=f"run_{trial_id}",
        git_commit="6d4fdee6",
        config_sha256="a" * 64,
        dataset_fingerprint="b" * 64,
        n_obs=n_obs,
        primary_metric=0.012,
        sharpe=sr,
        p_value=p,
        hypothesis_count=h,
        metadata={"horizon": 5},
    )


def test_trial_ledger_append_read_concurrent_and_cumulative_dsr(tmp_path: Path) -> None:
    ledger = tmp_path / "trial_ledger.jsonl"
    append_trial_record(ledger, _make_record("t1", sr=0.25, p=0.004, h=2))
    s1 = read_trial_ledger(ledger, alpha=0.05)
    assert s1.total_records == 1 and s1.total_trials == 2
    dsr_first = s1.entries[0].deflated_sharpe
    assert dsr_first is not None and dsr_first.dsr is not None

    append_trial_record(ledger, _make_record("t2", sr=0.02, p=0.45, h=8))
    append_trial_record(ledger, _make_record("t3", sr=0.30, p=None, n_obs=2, h=1))
    s2 = read_trial_ledger(ledger, alpha=0.05)
    assert s2.total_records == 3 and s2.total_trials == 11
    assert s2.n_p_values == 2
    assert s2.entries[0].deflated_sharpe is not None
    assert s2.entries[0].deflated_sharpe.dsr is not None
    assert s2.entries[0].deflated_sharpe.dsr < dsr_first.dsr
    assert s2.entries[0].bh_q_value == pytest.approx(0.008)
    assert s2.entries[0].bh_rejected is True
    assert s2.entries[1].bh_rejected is False
    assert s2.entries[2].deflated_sharpe is None and s2.entries[2].bh_q_value is None
    # Strictly JSON-serializable with allow_nan=False.
    json.dumps(s2.to_dict(), allow_nan=False)

    # Concurrent appends produce intact lines under flock.
    conc_ledger = tmp_path / "concurrent.jsonl"
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(
            pool.map(
                lambda i: append_trial_record(conc_ledger, _make_record(f"c{i}", p=0.2)),
                range(24),
            )
        )
    sc = read_trial_ledger(conc_ledger)
    assert sc.total_records == 24 and sc.total_trials == 24


def test_trial_ledger_rejects_symlinks_nan_and_corrupt_lines(tmp_path: Path) -> None:
    real = tmp_path / "real.jsonl"
    real.write_text("", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)

    with pytest.raises(ValueError, match="symlink"):
        append_trial_record(link, _make_record("sym"))
    with pytest.raises(ValueError, match="symlink"):
        read_trial_ledger(link)

    with pytest.raises(ValueError):
        _make_record("nan_sr", sr=float("nan"))
    with pytest.raises(ValueError):
        TrialRecord(
            trial_id="naive",
            recorded_at="2026-06-01T20:00:00",
            experiment_kind="offline_audit",
            label="x",
            git_commit="abc",
            config_sha256="a" * 64,
            dataset_fingerprint="b" * 64,
            n_obs=5,
            primary_metric=0.0,
            sharpe=None,
            p_value=None,
        )

    # Empty 0-byte file is valid empty ledger; blank line or corrupt JSON fails closed.
    assert read_trial_ledger(real).total_records == 0

    blank = tmp_path / "blank.jsonl"
    append_trial_record(blank, _make_record("ok1"))
    with blank.open("a", encoding="utf-8") as fh:
        fh.write("\n")
    with pytest.raises(ValueError, match="empty/blank"):
        read_trial_ledger(blank)

    nan_file = tmp_path / "nan.jsonl"
    raw = _make_record("bad").to_dict()
    nan_text = json.dumps(raw).replace("0.012", "NaN")
    nan_file.write_text(nan_text + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt"):
        read_trial_ledger(nan_file)

    trunc = tmp_path / "trunc.jsonl"
    trunc.write_text('{"trial_id": "cut"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt"):
        read_trial_ledger(trunc)

    # Lowercase 'z' UTC timestamp accepted (py3.10 compat).
    z_ledger = tmp_path / "lower_z.jsonl"
    z_rec = TrialRecord(
        trial_id="tz_lower",
        recorded_at="2026-06-01T20:00:00z",
        experiment_kind="offline_audit",
        label="z",
        git_commit="abc",
        config_sha256="a" * 64,
        dataset_fingerprint="b" * 64,
        n_obs=10,
        primary_metric=0.01,
        sharpe=0.1,
        p_value=0.2,
    )
    append_trial_record(z_ledger, z_rec)
    assert read_trial_ledger(z_ledger).total_records == 1

    # Poison-pill negative trial_sr_std rejected at construction and on raw tampered read.
    with pytest.raises(ValueError, match="trial_sr_std"):
        TrialRecord(
            trial_id="poison",
            recorded_at="2026-06-01T20:00:00Z",
            experiment_kind="offline_audit",
            label="p",
            git_commit="abc",
            config_sha256="a" * 64,
            dataset_fingerprint="b" * 64,
            n_obs=10,
            primary_metric=0.01,
            sharpe=0.2,
            p_value=0.1,
            metadata={"trial_sr_std": -1.0},
        )
    poison_file = tmp_path / "poison.jsonl"
    raw_ok = _make_record("p_raw").to_dict()
    raw_ok["metadata"] = {"trial_sr_std": -1.0}
    poison_file.write_text(json.dumps(raw_ok) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt trial ledger record.*:1"):
        read_trial_ledger(poison_file)

    # Non-numeric skewness override fails closed to status="invalid_variance" without crashing read.
    bad_skew = tmp_path / "bad_skew.jsonl"
    append_trial_record(
        bad_skew,
        TrialRecord(
            trial_id="bsk",
            recorded_at="2026-06-01T20:00:00Z",
            experiment_kind="offline_audit",
            label="b",
            git_commit="abc",
            config_sha256="a" * 64,
            dataset_fingerprint="b" * 64,
            n_obs=10,
            primary_metric=0.01,
            sharpe=0.2,
            p_value=0.1,
            metadata={"skewness": "not-a-number"},
        ),
    )
    bsk_dsr = read_trial_ledger(bad_skew).entries[0].deflated_sharpe
    assert bsk_dsr is not None and bsk_dsr.dsr is None and bsk_dsr.status == "invalid_variance"
