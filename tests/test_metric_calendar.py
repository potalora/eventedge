from datetime import UTC, date, datetime

import pytest

from tradingagents.strategies.orchestration.trading_calendar import XNYSCalendar


def test_next_session_skips_mlk_holiday() -> None:
    calendar = XNYSCalendar()
    assert calendar.next_session(date(2026, 1, 16)) == date(2026, 1, 20)
    assert calendar.previous_session(date(2026, 1, 20)) == date(2026, 1, 16)


def test_held_session_counts_entry_as_first_held_session() -> None:
    calendar = XNYSCalendar()
    entry = date(2026, 1, 16)
    assert calendar.held_session(entry, 5) == date(2026, 1, 23)


def test_black_friday_close_is_early() -> None:
    calendar = XNYSCalendar()
    assert calendar.session_close(date(2026, 11, 27)) == datetime(
        2026, 11, 27, 18, 0, tzinfo=UTC
    )


def test_session_open_covers_regular_and_early_close_sessions() -> None:
    calendar = XNYSCalendar()

    assert calendar.session_open(date(2026, 8, 10)) == datetime(
        2026, 8, 10, 13, 30, tzinfo=UTC
    )
    assert calendar.session_open(date(2026, 11, 27)) == datetime(
        2026, 11, 27, 14, 30, tzinfo=UTC
    )


def test_held_session_rejects_nonpositive_window() -> None:
    with pytest.raises(ValueError, match="holding_sessions must be positive"):
        XNYSCalendar().held_session(date(2026, 1, 16), 0)


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        ("2026-10-10T00:30:00+00:00", "2026-10-09"),
        ("2026-01-10T01:30:00+00:00", "2026-01-09"),
        ("2026-07-03T15:00:00+00:00", "2026-07-03"),
        ("2026-11-27T18:01:00+00:00", "2026-11-27"),
    ],
)
def test_exchange_date_uses_new_york_without_silent_catchup(instant, expected):
    from tradingagents.strategies.orchestration import trading_calendar

    assert trading_calendar.exchange_date(datetime.fromisoformat(instant)).isoformat() == expected
