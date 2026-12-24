"""The leave ledger: every change to a balance is a row, and a balance is their sum.

Entry types:
- ``opening``     the balance when the ledger started (demo seed or migration 0004), for its leave year
- ``leave``       days deducted by a submitted request (negative)
- ``refund``      days returned when that request is rejected or cancelled
- ``year_end``    removes what was left when HR closes a leave year (negative)
- ``carry_over``  up to CARRY_OVER_LIMIT of those days, usable until 31 March
- ``allowance``   the new year's ANNUAL_ALLOWANCE
- ``expiry``      carried-over days not used for leave by 31 March (negative or 0)

Carried-over days are used by leave that is booked after the carry-over and
falls on or before 31 March. Leave booked before year-end was already paid
from the old year's days, so it does not use them.

These helpers run inside the caller's transaction (``BEGIN IMMEDIATE``), so a
balance read and the row written after it cannot interleave with another write.
"""

from datetime import date

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from .dates import working_days_between
from .db import Holiday, LeaveRequest, LedgerEntry

ACTIVE_STATUSES = ("submitted", "approved")  # these hold days and block overlapping dates
ANNUAL_ALLOWANCE = 18                         # "Entitlement" in the handbook
CARRY_OVER_LIMIT = 5                          # "Carry-Over" in the handbook

OPENING, LEAVE, REFUND = "opening", "leave", "refund"
YEAR_END, CARRY_OVER, ALLOWANCE, EXPIRY = "year_end", "carry_over", "allowance", "expiry"


def carry_over_deadline(year: int) -> date:
    return date(year, 3, 31)


def long_date(day: date) -> str:
    return f"{day.day} {day:%B %Y}"  # 31 March 2027


def holidays(session: Session) -> dict[date, str]:
    return dict(session.execute(select(Holiday.day, Holiday.name)).all())


def balance(session: Session, employee_id: str) -> int:
    return session.scalar(select(func.coalesce(func.sum(LedgerEntry.delta), 0))
                          .where(LedgerEntry.employee_id == employee_id))


def balances(session: Session) -> dict[str, int]:
    return dict(session.execute(select(LedgerEntry.employee_id, func.sum(LedgerEntry.delta))
                                .group_by(LedgerEntry.employee_id)).all())


def leave_years(session: Session) -> dict[str, int]:
    """The leave year each employee's balance belongs to: their latest opening or allowance row."""
    return dict(session.execute(
        select(LedgerEntry.employee_id, func.max(LedgerEntry.year))
        .where(LedgerEntry.entry_type.in_((OPENING, ALLOWANCE)), LedgerEntry.year.is_not(None))
        .group_by(LedgerEntry.employee_id)).all())


def _unexpired_carry_overs(employee_id: str | None = None):
    ended = aliased(LedgerEntry)
    query = select(LedgerEntry).where(LedgerEntry.entry_type == CARRY_OVER,
                                      ~exists().where(ended.expires_entry_id == LedgerEntry.id))
    return query.where(LedgerEntry.employee_id == employee_id) if employee_id else query


def carry_over_used(session: Session, carry: LedgerEntry, holiday_days) -> int:
    """How many of ``carry``'s days are taken by active leave booked after it, up to the deadline."""
    first = date(carry.year, 1, 1)
    rows = session.execute(
        select(LeaveRequest.start_date, LeaveRequest.end_date, LeaveRequest.days)
        .join(LedgerEntry, (LedgerEntry.request_id == LeaveRequest.id) & (LedgerEntry.entry_type == LEAVE))
        .where(LeaveRequest.employee_id == carry.employee_id, LeaveRequest.status.in_(ACTIVE_STATUSES),
               LedgerEntry.id > carry.id, LeaveRequest.start_date <= carry.expires_on,
               LeaveRequest.end_date >= first))
    used = sum(min(days, working_days_between(max(start, first), min(end, carry.expires_on), holiday_days))
               for start, end, days in rows)
    return min(carry.delta, used)


def expire_carry_overs(session: Session, today: date, employee_id: str | None = None) -> None:
    """Record the expiry of every carry-over whose deadline has passed (once per carry-over)."""
    carries = session.scalars(_unexpired_carry_overs(employee_id)
                              .where(LedgerEntry.expires_on < today)).all()
    if not carries:
        return
    holiday_days = holidays(session)
    for carry in carries:
        unused = carry.delta - carry_over_used(session, carry, holiday_days)
        session.add(LedgerEntry(employee_id=carry.employee_id, entry_type=EXPIRY, delta=-unused,
                                expires_entry_id=carry.id,
                                note=f"Carried-over days not used by {long_date(carry.expires_on)}"))
    session.flush()


def open_carry_over(session: Session, employee_id: str) -> LedgerEntry | None:
    """The employee's carry-over that has not expired yet (call ``expire_carry_overs`` first)."""
    return session.scalars(_unexpired_carry_overs(employee_id).order_by(LedgerEntry.id)).first()
