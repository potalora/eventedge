"""Eligibility membership must survive a profitable provisional outcome."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

from tradingagents.strategies.execution.models import MarketBar, SignalRecord
from tradingagents.strategies.metrics.models import SignalMetricRecord
from tradingagents.strategies.metrics.outcomes import OutcomeCalculator, directional_accuracy


def signal():
    return SignalMetricRecord('event', 'signal', 'epoch', 'policy', 'earnings_call', 'AAPL', 'long',
        datetime(2026, 8, 3, 20, tzinfo=timezone.utc), date(2026, 8, 3))


def outcome(record):
    def bar(session, opening, close):
        return MarketBar('AAPL', session, Decimal(opening), Decimal('120'), Decimal('90'), Decimal(close),
            'fixture', datetime(2026, 8, 10, 20, tzinfo=timezone.utc), False)
    return OutcomeCalculator().build(record, 5, {
        ('AAPL', date(2026, 8, 4)): bar(date(2026, 8, 4), '100', '101'),
        ('AAPL', date(2026, 8, 10)): bar(date(2026, 8, 10), '109', '110')})


def test_profitable_failed_required_analysis_is_not_actionable_accuracy():
    failed = replace(signal(), analysis_status='failed', analysis_valid=False,
        journal_only=True, non_actionable_reason='required_analysis_failed')
    result = outcome(failed)
    assert result.signed_return == Decimal('.1')
    assert result.analysis_valid is False and result.journal_only is True
    assert directional_accuracy([result]).actionable_count == 0
    assert directional_accuracy([result]).rate is None


def test_immutable_journal_eligibility_and_optional_analysis_are_distinct():
    from tradingagents.strategies.metrics.populations import signal_eligibility
    required = signal_eligibility({'status': 'timely'}, {'signal': {'journal_only': True,
        'metadata': {'needs_llm_analysis': True, 'analysis_status': 'failed',
                     'non_actionable_reason': 'required_analysis_failed'}}})
    assert required['analysis_valid'] is False
    optional = signal_eligibility({'signal': {'journal_only': False, 'metadata': {
        'needs_llm_analysis': True, 'analysis_type': 'insider_activity',
        'deterministic_evidence_complete': True, 'analysis_status': 'failed'}}})
    assert optional['analysis_valid'] is True
    assert signal_eligibility(None)['analysis_status'] == 'legacy_unknown'
    assert signal_eligibility(None)['analysis_valid'] is False


def test_native_failed_analysis_journal_survives_executor_conversion(tmp_path):
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor
    from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
    now = datetime(2026, 8, 3, 20, tzinfo=timezone.utc)
    ledger = PortfolioLedger(tmp_path/'ledger.db', 'cohort', Decimal('100000'))
    try:
        record = SignalRecord(
            signal_id='signal-1',
            epoch_id='epoch',
            policy_id='policy',
            event_key='event',
            strategy='earnings_call',
            ticker='AAPL',
            direction='long',
            event_at=now,
            observed_at=now,
            reference_session=date(2026, 8, 3),
            reference_close=Decimal('100'),
            decision_at=now,
            evidence_hash='hash',
        )
        journal = {'signal': {'journal_only': True, 'metadata': {
            'needs_llm_analysis': True, 'analysis_status': 'failed',
            'non_actionable_reason': 'required_analysis_failed', 'discovery_id': 'found'}}}
        ledger.record_signal_with_journal(record, {'status': 'timely'}, now, journal)
        metric = SessionExecutor(ledger, {'autoresearch': {}})._metric_signal(record)
        assert metric.analysis_valid is False and metric.journal_only is True
        assert metric.analysis_status == 'failed' and metric.discovery_id == 'found'
        assert directional_accuracy([outcome(metric)]).rate is None
    finally:
        ledger.close()


def test_retained_required_failure_reason_cannot_default_to_no_analysis_required():
    from tradingagents.strategies.metrics.populations import signal_eligibility
    flags = signal_eligibility({'signal': {'journal_only': True, 'metadata': {
        'analysis_status': 'failed', 'non_actionable_reason': 'required_analysis_failed'}}})
    assert flags['analysis_valid'] is False
