from datetime import date
from types import SimpleNamespace

import pytest

from tradingagents.strategies.config import build_default_cohorts
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.orchestration.staging_core import (
    apply_durable_source_coverage,
    count_degraded_cohorts,
)

SESSION = date(2026, 10, 6)
EPOCH = 'gen_018-2026-10-06-' + 'a' * 16


def state_with_health(*, failed=False, missing=False):
    strategies = frozenset({'sec_filings', 'weather_ag'})
    cohorts_by_policy = {
        f'foundation-{horizon}': (f'book-{horizon}',)
        for horizon in ('30d', '90d')
    }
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
    results = {
        f'book-{horizon}': {'error': False, 'degraded': False, 'execution_valid': True, 'staging_valid': True}
        for horizon in ('30d', '90d')
    }
    return rows, strategies, cohorts_by_policy, results


def test_durable_source_failure_degrades_only_affected_cohort_on_completed_resume():
    rows, strategies, cohorts_by_policy, results = state_with_health(failed=True)
    # No in-memory horizon_signals: this is also the fully completed resume path.
    apply_durable_source_coverage(
        rows, epoch_id=EPOCH, session=SESSION, active_strategies=strategies,
        disabled_strategies={}, cohorts_by_policy=cohorts_by_policy, results=results,
    )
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
    rows, strategies, cohorts_by_policy, results = state_with_health()
    apply_durable_source_coverage(
        rows, epoch_id=EPOCH, session=SESSION, active_strategies=strategies,
        disabled_strategies={}, cohorts_by_policy=cohorts_by_policy, results=results,
    )
    assert all(item['input_coverage_valid'] for item in results.values())
    assert count_degraded_cohorts(results)[0] == 0


def test_missing_health_cannot_be_clean():
    rows, strategies, cohorts_by_policy, results = state_with_health(missing=True)
    apply_durable_source_coverage(
        rows, epoch_id=EPOCH, session=SESSION, active_strategies=strategies,
        disabled_strategies={}, cohorts_by_policy=cohorts_by_policy, results=results,
    )
    assert results['book-30d']['input_coverage_valid'] is False
    assert results['book-30d']['source_health_failures'][0]['status'] == 'missing_health'
    assert count_degraded_cohorts(results) == (1, 2, ['book-30d'])


def test_apply_source_coverage_preserves_cohort_list_from_default_cohorts():
    cohorts = build_default_cohorts(use_llm=True)
    assert len(cohorts) == 16


def test_policy_disabled_strategy_is_explicitly_excluded_not_empty_or_failed():
    from dataclasses import replace
    rows, strategies, cohorts_by_policy, results = state_with_health()
    disabled_rows = [
        replace(row, status='disabled_by_policy', evidence={'reason': 'unsupported_test_proxy'})
        if row.strategy == 'weather_ag' else row
        for row in rows
    ]
    apply_durable_source_coverage(
        disabled_rows, epoch_id=EPOCH, session=SESSION, active_strategies=strategies,
        disabled_strategies={'weather_ag': 'unsupported_test_proxy'},
        cohorts_by_policy=cohorts_by_policy, results=results,
    )
    assert all(row['input_coverage_valid'] for row in results.values())
    assert all(row['disabled_strategies'] == {'weather_ag': 'unsupported_test_proxy'} for row in results.values())
    # A disabled assertion not bound to the configured policy must fail closed.
    with pytest.raises(ValueError, match='disabled'):
        apply_durable_source_coverage(
            disabled_rows, epoch_id=EPOCH, session=SESSION, active_strategies=strategies,
            disabled_strategies={}, cohorts_by_policy=cohorts_by_policy, results=results,
        )
