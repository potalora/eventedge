"""An optional provider may recover next session without rewriting history."""
from datetime import date, datetime, timezone

from test_source_reliability_pipeline import (
    SESSION, pipeline, run_campaign,
)
from tradingagents.strategies.data_sources.cftc_source import CFTCSource
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


def test_cftc_failure_recovers_next_session_without_revising_accepted_evidence(pipeline, monkeypatch):
    fixture, owner, config, _ = pipeline
    original = CFTCSource._fetch_raw_report
    failed = True

    def acquire(self, *args, **kwargs):
        if failed:
            raise SourceFetchError('CFTC unavailable', reason_code='http_error', http_status=403)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CFTCSource, '_fetch_raw_report', acquire)
    first, wire, _ = run_campaign(pipeline)
    assert first['outcome'] == 'degraded' and not first['input_coverage_valid']
    assert first['execution_valid']
    assert all(row['execution_valid'] and row['staging_valid'] for row in wire.values())
    health = owner._metric_store.read_strategy_health(session=SESSION)
    commodity = [row for row in health if row.strategy == 'commodity_macro']
    assert len(commodity) == 4 and all(row.status == 'data_failure' for row in commodity)
    assert any(row.status == 'signals' for row in health if row.strategy == 'earnings_call')

    failed = False
    fixture.session = date(2026, 10, 5)
    fixture.now = datetime(2026, 10, 5, 22, tzinfo=timezone.utc)
    second, second_wire, _ = run_campaign(pipeline, fixture.session)
    assert second['outcome'] == 'clean'
    assert second['execution_valid']
    assert all(row['execution_valid'] and row['staging_valid'] for row in second_wire.values())
    recovered = [row for row in owner._metric_store.read_strategy_health(session=fixture.session)
                 if row.strategy == 'commodity_macro']
    assert len(recovered) == 4
    assert all(row.status in {'signals', 'legitimate_no_event'} for row in recovered)

    def ledgers():
        return {cohort['config'].name: tuple(cohort['ledger']._connection.iterdump())
                for cohort in owner.cohorts}

    before_replay = ledgers()
    calls, models = fixture.calls.copy(), fixture.model_calls.copy()
    fixture.block_all = True
    replay, _, _ = run_campaign(pipeline, fixture.session)
    assert replay['outcome'] == 'clean'
    assert replay['execution_valid']
    assert ledgers() == before_replay
    assert fixture.calls == calls and fixture.model_calls == models
    assert not fixture.blocked_calls
