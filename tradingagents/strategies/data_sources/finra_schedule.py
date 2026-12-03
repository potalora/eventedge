"""Reviewed FINRA publication dates, separate from cache and symbol coverage.

The source provides dates, not release timestamps. A cycle is eligible only on
the following New York calendar day. This intentionally conservative boundary
cannot turn a midnight or ambiguous same-day observation into publication proof.
Refresh this reviewed calendar before using it outside calendar year 2026.
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from .fetch_errors import SourceFetchError

SCHEDULE_SOURCE = 'https://www.finra.org/filing-reporting/regulatory-filing-systems/short-interest'
SCHEDULE_VERSION = 'finra_publication_dates_reviewed_2026-10-22'
DYNAMIC_SCHEDULE_VERSION = 'finra_dynamic_settlement_v1'
PUBLICATION_POLICY = 'date_only_following_new_york_day_v1'
DYNAMIC_PUBLICATION_POLICY = 'dynamic_settlement_window_v1'
MAX_SETTLEMENT_AGE_DAYS = 28
_REVIEWED_END_DATE = date(2026, 12, 31)
_NEW_YORK = ZoneInfo('America/New_York')
# Late 2025 carryover plus the published 2026 table. No extrapolated holidays.
_PUBLICATIONS = dict(pair.split() for pair in '''
2025-11-14 2025-11-25
2025-11-28 2025-12-09
2025-12-15 2025-12-24
2025-12-31 2026-01-12
2026-01-15 2026-01-27
2026-01-30 2026-02-10
2026-02-13 2026-02-25
2026-02-27 2026-03-10
2026-03-13 2026-03-24
2026-03-31 2026-04-10
2026-04-15 2026-04-24
2026-04-30 2026-05-11
2026-05-15 2026-05-27
2026-05-29 2026-06-09
2026-06-15 2026-06-25
2026-06-30 2026-07-10
2026-07-15 2026-07-24
2026-07-31 2026-08-11
2026-08-14 2026-08-25
2026-08-31 2026-09-10
2026-09-15 2026-09-24
2026-09-30 2026-10-09
2026-10-15 2026-10-26
2026-10-30 2026-11-10
2026-11-13 2026-11-24
2026-11-30 2026-12-09
2026-12-15 2026-12-24
2026-12-31 2027-01-12
'''.strip().splitlines())


def _invalid():
    return SourceFetchError('Unsupported or invalid FINRA publication evidence', reason_code='invalid_response')


def _aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise _invalid()
    return value


def _is_valid_semi_monthly_settlement(day: date) -> bool:
    """FINRA short interest settles semi-monthly on business days mid-month or month-end."""
    return day.weekday() < 5 and (11 <= day.day <= 15 or day.day >= 25)


def _context(*, acquired_at, as_of=None):
    acquired_at = _aware(acquired_at)
    observed_day = acquired_at.astimezone(_NEW_YORK).date()
    if as_of is None:
        reference_day = observed_day
    elif isinstance(as_of, datetime):
        reference_day = _aware(as_of).astimezone(_NEW_YORK).date()
    elif type(as_of) is date:
        reference_day = as_of
    else:
        raise _invalid()
    effective = min(observed_day, reference_day)
    if effective <= _REVIEWED_END_DATE:
        eligible = sorted(day for day, published in _PUBLICATIONS.items() if published < effective.isoformat())
        if eligible:
            required = eligible[-1]
            return {
                'required_settlement_date': required,
                'publication_date': _PUBLICATIONS[required],
                'effective_as_of': effective.isoformat(),
                'acquired_at': acquired_at.isoformat(),
                'publication_day_ambiguous': effective.isoformat() in _PUBLICATIONS.values(),
                'publication_policy': PUBLICATION_POLICY,
                'schedule_version': SCHEDULE_VERSION,
                'schedule_source': SCHEDULE_SOURCE,
            }
    return {
        'required_settlement_date': None,
        'publication_date': None,
        'effective_as_of': effective.isoformat(),
        'acquired_at': acquired_at.isoformat(),
        'publication_day_ambiguous': False,
        'publication_policy': DYNAMIC_PUBLICATION_POLICY,
        'schedule_version': DYNAMIC_SCHEDULE_VERSION,
        'schedule_source': SCHEDULE_SOURCE,
    }


def validate_current_settlement(settlement_date: str | date | None, *, acquired_at: datetime,
                                as_of: date | datetime | None = None) -> dict:
    """Classify missing/stale/current rows without treating old rows as zero."""
    context = _context(acquired_at=acquired_at, as_of=as_of)
    if settlement_date is None:
        return {**context, 'status': 'missing'}
    try:
        parsed_day = date.fromisoformat(str(settlement_date))
        day = parsed_day.isoformat()
    except (ValueError, TypeError):
        raise _invalid() from None
    if context['publication_policy'] == PUBLICATION_POLICY:
        if day >= min(_PUBLICATIONS) and day not in _PUBLICATIONS:
            raise _invalid()
        required = context['required_settlement_date']
        status = 'current' if day == required else 'stale' if day < required else 'not_yet_available'
        return {**context, 'status': status}
    effective = date.fromisoformat(context['effective_as_of'])
    if day not in _PUBLICATIONS and not _is_valid_semi_monthly_settlement(parsed_day):
        raise _invalid()
    if parsed_day > effective:
        status = 'not_yet_available'
    elif (effective - parsed_day).days <= MAX_SETTLEMENT_AGE_DAYS:
        status = 'current'
    else:
        status = 'stale'
    return {**context, 'status': status}
