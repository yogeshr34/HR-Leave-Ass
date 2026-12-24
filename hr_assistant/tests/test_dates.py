from datetime import date

import pytest

from hr_assistant.dates import is_working_day, leave_end_date, resolve_date, working_days_between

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


# ---------- working days ----------

CHRISTMAS = {date(2026, 12, 25)}


@pytest.mark.parametrize("start, days, holidays, end", [
    (THURSDAY, 1, set(), THURSDAY),
    (THURSDAY, 2, set(), date(2026, 12, 18)),             # Thu, Fri
    (THURSDAY, 3, set(), date(2026, 12, 21)),             # Thu, Fri, (weekend), Mon
    (date(2026, 12, 24), 2, CHRISTMAS, date(2026, 12, 28)),  # Thu, (Christmas, weekend), Mon
    (date(2026, 12, 21), 10, CHRISTMAS, date(2027, 1, 4)),   # two weeks, plus a day for the holiday
])
def test_leave_end_date_skips_weekends_and_holidays(start, days, holidays, end):
    assert leave_end_date(start, days, holidays) == end
    assert working_days_between(start, end, holidays) == days


def test_working_day_helpers():
    assert is_working_day(THURSDAY, set())
    assert not is_working_day(date(2026, 12, 19), set())     # Saturday
    assert not is_working_day(date(2026, 12, 25), CHRISTMAS)
    assert working_days_between(date(2026, 12, 19), date(2026, 12, 20), set()) == 0
    assert working_days_between(THURSDAY, date(2026, 12, 16), set()) == 0  # end before start
    with pytest.raises(ValueError):
        leave_end_date(THURSDAY, 0, set())
