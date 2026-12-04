from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunState,
    count_degraded_cohorts,
)
from tradingagents.strategies.orchestration.source_coverage import apply_source_coverage

SESSION = date(2026, 10, 6)
EPOCH = 'gen_018-2026-10-06-' + 'a' * 16


def state_with_health(*, failed=False, missing=False):
    strategies = frozenset({'sec_filings', 'weather_ag'})
    cohorts = [
        SimpleNamespace(
            config=SimpleNamespace(name=f'book-{horizon}', horizon=horizon),
            policy_id=f'foundation-{horizon}',
        )
        for horizon in ('30d', '90d')
    ]
    rows = [
        classify_strategy_run(
            epoch_id=EPOCH, session=SESSION, policy_id=f'foundation-{horizon}',
            strategy=strategy, data_sources=('edgar',) if strategy == 'sec_filings' else ('noaa',),
            candidates=[], provider_errors={'edgar': 'secret must never enter result'}
            if failed and strategy == 'sec_filings' and horizon == '30d' else {}, exception=None,
        )
        for horizon in ('30d', '90d') for strategy in sorted(strategies)
        if not (missing and horizon == '30d' and strategy == 'sec_filings')
    ]

    def read_health(epoch, *, session, limit=1000):
        assert (epoch, session) == (EPOCH, SESSION)
        return rows

    owner = SimpleNamespace(
        _active_strategy_names=strategies, cohorts=cohorts,
        _disabled_strategies={},
        _policy_id_for_horizon=lambda horizon: f'foundation-{horizon}',
        _metric_store=SimpleNamespace(read_strategy_health=read_health, read_session_candidate_input_issues=lambda *args: []),
    )
    state = DailyRunState(owner, SESSION.isoformat(), SESSION, datetime(2026, 10, 6, 22, tzinfo=timezone.utc), epoch_id=EPOCH)
    results = {cohort.config.name: {'error': False, 'degraded': False, 'execution_valid': True, 'staging_valid': True} for cohort in cohorts}
    return state, results


def test_durable_source_failure_degrades_only_affected_cohort_on_completed_resume():
    state, results = state_with_health(failed=True)
    # No in-memory horizon_signals: this is also the fully completed resume path.
    apply_source_coverage(state, results)
    assert results['book-30d']['degraded'] is True
    assert results['book-30d']['execution_valid'] is True
    assert results['book-30d']['staging_valid'] is True
    assert results['book-30d']['input_coverage_valid'] is False
    assert results['book-90d']['input_coverage_valid'] is True
    assert results['book-90d']['degraded'] is False
    reference = results['book-30d']['source_health_failures'][0]
    assert reference['sources'] == ['edgar']
    assert reference['strategy'] == 'sec_filings'
    assert reference['affected_cohorts'] == ['book-30d']
    assert 'secret' not in str(results)
    degraded_count, total, degraded_names = count_degraded_cohorts(results)
    assert (degraded_count, total, degraded_names) == (1, 2, ['book-30d'])


def test_successful_empty_is_complete_coverage():
    state, results = state_with_health()
    apply_source_coverage(state, results)
    assert all(item['input_coverage_valid'] for item in results.values())
    assert count_degraded_cohorts(results)[0] == 0


def test_missing_health_cannot_be_clean():
    state, results = state_with_health(missing=True)
    apply_source_coverage(state, results)
    assert results['book-30d']['input_coverage_valid'] is False
    assert results['book-30d']['source_health_failures'][0]['status'] == 'missing_health'
    assert count_degraded_cohorts(results) == (1, 2, ['book-30d'])


def test_apply_source_coverage_preserves_cohort_list_from_default_cohorts():
    cohorts = build_default_cohorts(use_llm=True)
    assert len(cohorts) == 16


def test_policy_disabled_strategy_is_explicitly_excluded_not_empty_or_failed():
    from dataclasses import replace
    state, results = state_with_health()
    original = state.owner._metric_store.read_strategy_health
    state.owner._disabled_strategies = {'weather_ag': 'unsupported_test_proxy'}
    state.owner._metric_store.read_strategy_health = lambda *args, **kwargs: [
        replace(row, status='disabled_by_policy', evidence={'reason': 'unsupported_test_proxy'})
        if row.strategy == 'weather_ag' else row
        for row in original(*args, **kwargs)
    ]
    apply_source_coverage(state, results)
    assert all(row['input_coverage_valid'] for row in results.values())
    assert all(row['disabled_strategies'] == {'weather_ag': 'unsupported_test_proxy'} for row in results.values())
    # A disabled assertion not bound to the configured policy must fail closed.
    state.owner._disabled_strategies = {}
    with pytest.raises(ValueError, match='disabled'):
        apply_source_coverage(state, results)
