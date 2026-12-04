"""Computable diagnostics use declared scope and dependence-aware uncertainty."""
from datetime import date

import pytest


def series(count=40):
    from tradingagents.strategies.orchestration.trading_calendar import XNYSCalendar
    calendar = XNYSCalendar()
    day = date(2026, 8, 3)
    history, spy, bil = [], [], []
    equity = 100000.
    for index in range(count):
        if index:
            equity *= 1 + (.002 if index % 10 < 5 else -.001)
            day = calendar.next_session(day)
        history.append({'session': day.isoformat(), 'net_equity': equity,
            'gross_equity': equity + index * 10, 'net_exposure': equity * .5,
            'gross_exposure': equity * .5, 'cash': equity * .5,
            'cumulative_costs': {'slippage': index * 10, 'commission': 0, 'other_fees': 0, 'borrow': 0, 'financing': 0}})
        spy.append({'session': day.isoformat(), 'close': 100 * 1.001**index,
                    'return_basis': 'paired_total_return_index_v2'})
        bil.append({'session': day.isoformat(), 'close': 100 * 1.0001**index,
                    'return_basis': 'paired_total_return_index_v2'})
    return {'net_equity_history': history, 'benchmarks': {'SPY': spy, 'BIL': bil},
            'benchmark_unavailable_reason': None}


def test_missing_history_and_benchmarks_stay_unavailable():
    from tradingagents.strategies.metrics.research import research_diagnostics
    report = research_diagnostics({'net_equity_history': [], 'benchmarks': {}})
    for symbol in ('SPY', 'BIL', 'VTI', 'VT'):
        assert report['benchmark_excess_uncertainty'][symbol]['status'] == 'insufficient_evidence'


def test_paired_etf_uncertainty_cancels_identical_market_path():
    from tradingagents.strategies.metrics.research import research_diagnostics
    data = series(253)
    # Volatile but identical paths must cancel in each paired resample.
    for account, spy in zip(data['net_equity_history'], data['benchmarks']['SPY']):
        spy['close'] = account['net_equity'] / 1000
    result = research_diagnostics(data)['benchmark_excess_uncertainty']['SPY']
    assert result['return_count'] == 252
    assert result['annualized_excess_return'] == pytest.approx(0, abs=1e-12)
    assert result['decision'] == 'below_research_hurdle'
    assert result['annualized_hurdle'] == .05
    for block in result['block_lengths']:
        assert block['annualized_excess_confidence_interval'] == pytest.approx([0, 0], abs=1e-12)


def test_paired_etf_uncertainty_matches_compounded_hurdle():
    from tradingagents.strategies.metrics.research import research_diagnostics
    data = series(41)
    result = research_diagnostics(data)['benchmark_excess_uncertainty']
    p = data['net_equity_history'][-1]['net_equity'] / data['net_equity_history'][0]['net_equity']
    expected = p ** (252 / 40) - 1.001 ** 252
    assert result['SPY']['annualized_excess_return'] == pytest.approx(expected)
    assert result['SPY']['decision'] == 'inconclusive'
    assert result['SPY']['decision_reason'] == 'fewer_than_252_valid_returns'
    assert result['SPY']['pairing'] == 'same_session_same_resample_indices'


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'nan', 'legacy'])
def test_bad_etf_evidence_is_unavailable_without_erasing_healthy_comparison(fault):
    from tradingagents.strategies.metrics.research import research_diagnostics
    data = series(40)
    if fault == 'missing':
        data['benchmarks']['BIL'].pop(8)
    elif fault == 'duplicate':
        data['benchmarks']['BIL'].append(dict(data['benchmarks']['BIL'][8]))
    elif fault == 'nan':
        data['benchmarks']['BIL'][8]['close'] = float('nan')
    else:
        data['benchmarks']['BIL'][8]['return_basis'] = 'unpaired'
    report = research_diagnostics(data)
    result = report['benchmark_excess_uncertainty']
    assert result['SPY']['status'] == 'available'
    assert result['BIL']['status'] == 'insufficient_evidence'
