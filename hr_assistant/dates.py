"""Date wording and working-day arithmetic, done in Python, never by the model.

The evaluation showed the language model gets weekday arithmetic wrong (it
turned "next Monday" into a Sunday), so the model only copies the words the
user wrote and ``resolve_date`` computes the date. Anything it cannot resolve
returns ``None`` and the assistant asks for a YYYY-MM-DD date instead of guessing.

Conventions (shown to the user in the preview before anything is submitted):
- A weekday, with or without "next" / "this" / "coming", means the first such
  day *after* today.
- A day and month without a year means the next occurrence on or after today.

Leave is counted in working days: Monday to Friday, except public holidays
(see "Working Days" in the handbook).
"""

import re
from collections.abc import Container
from datetime import date, timedelta

WEEKEND = frozenset({5, 6})  # Saturday, Sunday


def is_working_day(day: date, holidays: Container[date]) -> bool:
    return day.weekday() not in WEEKEND and day not in holidays


def leave_end_date(start: date, working_days: int, holidays: Container[date]) -> date:
    """The last day of leave that starts on ``start`` (a working day) and lasts ``working_days``."""
    if working_days < 1:
        raise ValueError("working_days must be at least 1")
    day, remaining = start, working_days - 1
    while remaining:
        day += timedelta(days=1)
        if is_working_day(day, holidays):
            remaining -= 1
    return day


def working_days_between(first: date, last: date, holidays: Container[date]) -> int:
    """Working days from ``first`` to ``last``, both included; 0 when ``last`` is before ``first``."""
    return sum(is_working_day(first + timedelta(days=offset), holidays)
               for offset in range((last - first).days + 1))

MONTHS = {name: number for number, names in enumerate([
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
    ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
    ("oct", "october"), ("nov", "november"), ("dec", "december")], 1) for name in names}
WEEKDAYS = {name: index for index, names in enumerate([
    ("mon", "monday"), ("tue", "tues", "tuesday"), ("wed", "wednesday"), ("thu", "thur", "thurs", "thursday"),
    ("fri", "friday"), ("sat", "saturday"), ("sun", "sunday")]) for name in names}
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                "eight": 8, "nine": 9, "ten": 10, "a": 1}
FIXED_HOLIDAYS = {"christmas eve": (12, 24), "christmas day": (12, 25), "christmas": (12, 25),
                  "new year's eve": (12, 31), "new years eve": (12, 31),
                  "new year's day": (1, 1), "new years day": (1, 1)}

_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_ORD = r"(?:st|nd|rd|th)?"
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}}){_ORD}\s+(?:of\s+)?({_MONTH})\b\.?(?:,?\s+(\d{{4}}))?")
_MONTH_DAY = re.compile(rf"\b({_MONTH})\.?\s+(\d{{1,2}}){_ORD}\b(?:,?\s+(\d{{4}}))?")
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_IN_DAYS = re.compile(r"\bin\s+(\d{1,3}|" + "|".join(NUMBER_WORDS) + r")\s+days?\b|\b(\d{1,3})\s+days?\s+from\s+(?:now|today)\b")
_WEEKDAY = re.compile(r"\b(" + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + r")\b")


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _next_occurrence(month: int, day: int, today: date) -> date | None:
    candidate = _safe_date(today.year, month, day)
    if candidate is None or candidate < today:
        candidate = _safe_date(today.year + 1, month, day)
    return candidate


def resolve_date(text: str | None, today: date) -> date | None:
    if not text:
        return None
    t = " ".join(text.lower().replace("’", "'").split())

    if m := _ISO.search(t):
        return _safe_date(int(m[1]), int(m[2]), int(m[3]))
    for pattern, day_group, month_group in ((_DAY_MONTH, 1, 2), (_MONTH_DAY, 2, 1)):
        if m := pattern.search(t):
            month, day = MONTHS[m[month_group]], int(m[day_group])
            return _safe_date(int(m[3]), month, day) if m[3] else _next_occurrence(month, day, today)
    for name, (month, day) in FIXED_HOLIDAYS.items():
        if re.search(rf"\b{re.escape(name)}\b", t):
            return _next_occurrence(month, day, today)
    if re.search(r"\bday after tomorrow\b", t):
        return today + timedelta(days=2)
    if re.search(r"\btomorrow\b", t):
        return today + timedelta(days=1)
    if re.search(r"\btoday\b", t):
        return today
    if m := _IN_DAYS.search(t):
        raw = m[1] or m[2]
        return today + timedelta(days=int(raw) if raw.isdigit() else NUMBER_WORDS[raw])
    if m := _WEEKDAY.search(t):
        ahead = (WEEKDAYS[m[1]] - today.weekday()) % 7 or 7
        return today + timedelta(days=ahead)
    return None
