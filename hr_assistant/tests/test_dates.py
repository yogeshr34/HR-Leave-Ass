from datetime import date

import pytest

from hr_assistant.dates import resolve_date

THURSDAY = date(2026, 12, 17)


@pytest.mark.parametrize("text, expected", [
    ("2027-01-04", date(2027, 1, 4)),
    ("today", THURSDAY),
    ("tomorrow", date(2026, 12, 18)),
    ("the day after tomorrow", date(2026, 12, 19)),
    ("next Monday", date(2026, 12, 21)),
    ("this coming Friday", date(2026, 12, 18)),
    ("Wednesday", date(2026, 12, 23)),
    ("next Thursday", date(2026, 12, 24)),        # same weekday as today -> a week later
    ("in 10 days", date(2026, 12, 27)),
    ("in three days", date(2026, 12, 20)),
    ("5 days from now", date(2026, 12, 22)),
    ("28 December", date(2026, 12, 28)),
    ("the 4th of January 2027", date(2027, 1, 4)),
    ("January 15 2027", date(2027, 1, 15)),
    ("Jan 15, 2027", date(2027, 1, 15)),
    ("Monday 4 January 2027", date(2027, 1, 4)),  # explicit date beats the weekday
    ("1 December", date(2027, 12, 1)),            # already passed this year -> next year
    ("Christmas Eve", date(2026, 12, 24)),
    ("New Year's Day", date(2027, 1, 1)),
])
def test_resolves(text, expected):
    assert resolve_date(text, THURSDAY) == expected


@pytest.mark.parametrize("text", [None, "", "next month", "soon", "2027-02-30", "31 February", "sometime"])
def test_unresolvable_returns_none(text):
    assert resolve_date(text, THURSDAY) is None
