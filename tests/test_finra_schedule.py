"""Official publication cycles govern usability; arbitrary age does not."""
from datetime import date, datetime

import pytest


def at(value='2026-10-22T12:00:00+00:00'):
    return datetime.fromisoformat(value)


def test_september_thirtieth_is_current_before_october_publication():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    result = validate_current_settlement('2026-09-30', acquired_at=at())
    assert result['status'] == 'current'
    assert result['required_settlement_date'] == '2026-09-30'
    assert result['publication_date'] == '2026-10-09'


@pytest.mark.parametrize('acquired', ['2026-10-26T04:01:00+00:00', '2026-10-27T03:59:00+00:00'])
def test_date_only_publication_evidence_cannot_certify_midnight_or_intraday_release(acquired):
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    result = validate_current_settlement('2026-09-30', acquired_at=at(acquired))
    assert result['status'] == 'current' and result['publication_day_ambiguous'] is True
    assert validate_current_settlement('2026-10-15', acquired_at=at(acquired))['status'] == 'not_yet_available'


def test_next_new_york_day_requires_new_cycle_and_rejects_old_symbol():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    acquired = at('2026-10-27T04:00:00+00:00')
    assert validate_current_settlement('2026-10-15', acquired_at=acquired)['status'] == 'current'
    result = validate_current_settlement('2026-09-30', acquired_at=acquired)
    assert result['status'] == 'stale' and result['required_settlement_date'] == '2026-10-15'


def test_reference_session_and_actual_acquisition_both_cap_publication_visibility():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    after = at('2026-10-28T12:00:00+00:00')
    result = validate_current_settlement('2026-09-30', acquired_at=after, as_of=date(2026, 10, 22))
    assert result['status'] == 'current' and result['acquired_at'] == after.isoformat()
    result = validate_current_settlement('2026-09-30', acquired_at=at(), as_of=after)
    assert result['status'] == 'current'


def test_missing_symbol_reports_missing_status():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    assert validate_current_settlement(None, acquired_at=at())['status'] == 'missing'


@pytest.mark.parametrize('settlement', ['2026-10-01', 'bad'])
def test_unreviewed_or_invalid_settlement_cannot_be_current(settlement):
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    with pytest.raises(SourceFetchError):
        validate_current_settlement(settlement, acquired_at=at())


def test_naive_clock_cannot_certify_freshness():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
    with pytest.raises(SourceFetchError):
        validate_current_settlement('2026-09-30', acquired_at=datetime(2026, 10, 22))


def test_2027_and_beyond_derive_dynamic_semi_monthly_freshness():
    from tradingagents.strategies.data_sources.finra_schedule import (
        DYNAMIC_PUBLICATION_POLICY,
        validate_current_settlement,
    )
    # Jan 2, 2027 run: 2026-12-15 is 18 days old (current); 2026-11-30 is 33 days old (stale).
    jan2 = at('2027-01-02T12:00:00+00:00')
    current_dec = validate_current_settlement('2026-12-15', acquired_at=jan2)
    assert current_dec['status'] == 'current'
    assert current_dec['publication_policy'] == DYNAMIC_PUBLICATION_POLICY
    assert validate_current_settlement('2026-11-30', acquired_at=jan2)['status'] == 'stale'
    # Feb 1, 2027 run: 2027-01-15 is 17 days old (current), 2026-12-15 is 48 days old (stale).
    feb1 = at('2027-02-01T12:00:00+00:00')
    assert validate_current_settlement('2027-01-15', acquired_at=feb1)['status'] == 'current'
    assert validate_current_settlement('2026-12-15', acquired_at=feb1)['status'] == 'stale'
    assert validate_current_settlement('2027-02-15', acquired_at=feb1)['status'] == 'not_yet_available'
    # 2028 leap-year check: 2028-02-15 on 2028-03-01 is 15 days old (current).
    mar1_2028 = at('2028-03-01T12:00:00+00:00')
    assert validate_current_settlement('2028-02-15', acquired_at=mar1_2028)['status'] == 'current'


def test_old_reference_date_in_2026_remains_valid_for_2027_clock():
    from tradingagents.strategies.data_sources.finra_schedule import validate_current_settlement
    res = validate_current_settlement('2026-12-15', acquired_at=at('2027-01-02T12:00:00+00:00'),
                                      as_of=date(2026, 12, 31))
    assert res['status'] == 'current'
    assert res['required_settlement_date'] == '2026-12-15'
