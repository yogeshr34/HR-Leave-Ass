"""Leave business rules, enforced in Python regardless of what any model says.

Every read and write goes through this service. The API, chat assistant, and
MCP server only translate inputs and outputs. The acting employee comes from
an authenticated session (JWT) in the web API; roles are always read from the
database here, never trusted from a token or a model.

Access rules:
- employee: view their own balance, history, and requests; submit and cancel their own leave.
- manager: as employee, plus view and approve/reject their direct reports.
- hr: as employee, plus view everyone, approve/reject anyone's request, manage
  the holiday calendar, and close the leave year.
- Nobody approves or rejects their own request.

Leave is counted in working days (``dates.py``), and balances live in the leave
ledger (``ledger.py``).
"""

import json
import re
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Callable, Iterator

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from . import ledger
from .confirmation import ConfirmationSigner, request_fingerprint
from .dates import is_working_day, leave_end_date, working_days_between
from .db import AuditEvent, Employee, Holiday, LeaveRequest, LedgerEntry, utcnow
from .errors import LeaveError
from .ledger import ACTIVE_STATUSES, long_date
from .pii import mask_value, pseudonymize
from .schemas import (
    EMPLOYEE_ID_PATTERN, IDEMPOTENCY_KEY_PATTERN, MAX_DAYS_AHEAD,
    BalanceOut, EmployeeOut, HolidayIn, HolidayOut, LeaveRequestIn, LeaveRequestOut, LeaveYearOut,
    LedgerEntryOut, NonWorkingDay, PreviewOut, SubmitOut, YearEndOut, YearEndRow,
)


class LeaveService:
    def __init__(self, session_factory: sessionmaker, signer: ConfirmationSigner,
                 pseudonym_secret: str, today: Callable[[], date] = date.today):
        self._sessions = session_factory
        self._signer = signer
        self._pseudonym_secret = pseudonym_secret
        self._today = today

    # ---------- balances ----------

    def get_balance(self, actor_id: str, employee_id: str) -> BalanceOut:
        with self._audited("leave_balance.read", actor_id, employee_id):
            with self._tx() as session:
                employee = self._authorize_view(session, actor_id, employee_id)
                ledger.expire_carry_overs(session, self._today(), employee.id)
                carry_days, expires_on = 0, None
                carry = ledger.open_carry_over(session, employee.id)
                if carry is not None:
                    carry_days = carry.delta - ledger.carry_over_used(session, carry, ledger.holidays(session))
                    expires_on = carry.expires_on if carry_days else None
                return BalanceOut(employee_id=employee.id, name=employee.name,
                                  leave_balance=ledger.balance(session, employee.id),
                                  carry_over_days=carry_days, carry_over_expires_on=expires_on)

    def get_ledger(self, actor_id: str, employee_id: str) -> list[LedgerEntryOut]:
        """Every change to the balance, newest first, with the balance after each one."""
        with self._audited("leave_ledger.read", actor_id, employee_id):
            with self._tx() as session:
                employee = self._authorize_view(session, actor_id, employee_id)
                ledger.expire_carry_overs(session, self._today(), employee.id)
                rows = session.scalars(select(LedgerEntry).where(LedgerEntry.employee_id == employee.id)
                                       .order_by(LedgerEntry.id)).all()
                running, out = 0, []
                for row in rows:
                    running += row.delta
                    out.append(LedgerEntryOut(
                        entry_id=row.id, entry_type=row.entry_type, change=row.delta, balance_after=running,
                        description=row.note, request_id=row.request_id, expires_on=row.expires_on,
                        created_at=row.created_at))
                return out[::-1]

    # ---------- requests ----------

    def list_requests(self, actor_id: str, scope: str = "mine") -> list[LeaveRequestOut]:
        """``mine``: the actor's own requests. ``team``: requests the actor may review
        (a manager's direct reports; everyone else's for HR)."""
        if scope not in ("mine", "team"):
            raise LeaveError("INVALID_SCOPE", "scope must be 'mine' or 'team'.", 400)
        with self._audited(f"leave_request.list_{scope}", actor_id, None):
            with self._tx() as session:
                actor = self._actor(session, actor_id)
                query = select(LeaveRequest, Employee).join(Employee, LeaveRequest.employee_id == Employee.id)
                if scope == "mine":
                    query = query.where(LeaveRequest.employee_id == actor.id)
                elif actor.role == "manager":
                    query = query.where(Employee.manager_id == actor.id)
                elif actor.role == "hr":
                    query = query.where(LeaveRequest.employee_id != actor.id)
                else:
                    raise LeaveError("FORBIDDEN", "Only managers and HR can view team requests.", 403)
                rows = session.execute(query.order_by(LeaveRequest.created_at.desc(), LeaveRequest.id.desc()))
                return [self._request_out(actor, record, owner) for record, owner in rows]

    def list_employees(self, actor_id: str) -> list[EmployeeOut]:
        with self._audited("employee.list", actor_id, None):
            with self._tx() as session:
                actor = self._actor(session, actor_id)
                query = select(Employee).order_by(Employee.id)
                if actor.role == "manager":
                    query = query.where(Employee.manager_id == actor.id)
                elif actor.role != "hr":
                    raise LeaveError("FORBIDDEN", "Only managers and HR can view employee lists.", 403)
                ledger.expire_carry_overs(session, self._today())
                balances = ledger.balances(session)
                return [EmployeeOut(employee_id=e.id, name=e.name, email=e.email, role=e.role,
                                    manager_id=e.manager_id, leave_balance=balances.get(e.id, 0))
                        for e in session.scalars(query)]

    def decide(self, actor_id: str, request_id: int, approve: bool, note: str | None = None) -> LeaveRequestOut:
        """Approve or reject a submitted request. Rejection refunds the days."""
        event = "leave_request.approve" if approve else "leave_request.reject"
        with self._audited(event, actor_id, None) as audit:
            with self._tx() as session:
                actor = self._actor(session, actor_id)
                record = session.get(LeaveRequest, request_id)
                owner = session.get(Employee, record.employee_id) if record else None
                if record is None or not _can_view(actor, owner):
                    raise LeaveError("NOT_FOUND", "Leave request not found.", 404)
                if not _can_decide(actor, owner):
                    raise LeaveError("FORBIDDEN", "You cannot approve or reject this request.", 403)
                if record.status != "submitted":
                    raise LeaveError("INVALID_STATE", f"This request is already {record.status}.", 409)
                record.status = "approved" if approve else "rejected"
                record.decided_by, record.decided_at, record.decision_note = actor.id, utcnow(), note
                if not approve:
                    _refund(session, record, "rejected")
                session.flush()
                audit["detail"] = {"request_id": record.id, "days": record.days}
                self._add_audit(session, event, "success", actor_id, owner.id, audit["detail"])
                audit["written"] = True
                return self._request_out(actor, record, owner)

    def cancel(self, actor_id: str, request_id: int) -> LeaveRequestOut:
        """Employees cancel their own leave before it starts; the days are refunded."""
        with self._audited("leave_request.cancel", actor_id, actor_id) as audit:
            with self._tx() as session:
                actor = self._actor(session, actor_id)
                record = session.get(LeaveRequest, request_id)
                if record is None or record.employee_id != actor.id:
                    raise LeaveError("NOT_FOUND", "Leave request not found.", 404)
                if record.status not in ACTIVE_STATUSES:
                    raise LeaveError("INVALID_STATE", f"This request is already {record.status}.", 409)
                if record.start_date <= self._today():
                    raise LeaveError("ALREADY_STARTED", "Leave that has already started cannot be cancelled here. "
                                     "Please contact HR.", 409)
                record.status = "cancelled"
                _refund(session, record, "cancelled")
                session.flush()
                audit["detail"] = {"request_id": record.id, "days": record.days}
                self._add_audit(session, "leave_request.cancel", "success", actor_id, actor_id, audit["detail"])
                audit["written"] = True
                return self._request_out(actor, record, actor)

    def preview(self, actor_id: str, req: LeaveRequestIn) -> PreviewOut:
        """Validate every rule and issue a confirmation token. The request is not saved."""
        with self._audited("leave_request.preview", actor_id, req.employee_id):
            with self._tx() as session:
                employee = self._authorize(session, actor_id, req.employee_id)
                end, skipped, balance = self._check_rules(session, employee, req)
                token, expires_at = self._signer.issue(req)
                return PreviewOut(
                    employee_id=employee.id, start_date=req.start_date, end_date=end, days=req.days,
                    non_working_days=skipped, reason=req.reason, balance_before=balance,
                    balance_after=balance - req.days,
                    confirmation_token=token, confirmation_expires_at=expires_at,
                    message=(f"Please confirm: {req.days} working day(s) of annual leave from "
                             f"{req.start_date.isoformat()} to {end.isoformat()}"
                             f"{_skipped_text(skipped)} (reason: {req.reason}). "
                             f"Balance after submission: {balance - req.days} day(s)."),
                )

    def submit(self, actor_id: str, req: LeaveRequestIn, confirmation_token: str | None,
               idempotency_key: str | None) -> SubmitOut:
        """Submit a confirmed request exactly once per idempotency key.

        Order matters: a replay of an already-processed key is answered before
        the confirmation check because it does not write anything.
        """
        if not idempotency_key or not re.fullmatch(IDEMPOTENCY_KEY_PATTERN, idempotency_key):
            raise LeaveError("IDEMPOTENCY_KEY_REQUIRED",
                             "An Idempotency-Key of 8-128 letters, digits, '_' or '-' is required.", 400)
        with self._audited("leave_request.submit", actor_id, req.employee_id) as audit:
            try:
                with self._tx() as session:
                    employee = self._authorize(session, actor_id, req.employee_id)
                    fingerprint = request_fingerprint(req)
                    existing = session.scalar(select(LeaveRequest).where(
                        LeaveRequest.employee_id == employee.id,
                        LeaveRequest.idempotency_key == idempotency_key))
                    if existing is not None:
                        if existing.request_fingerprint != fingerprint:
                            raise LeaveError(
                                "IDEMPOTENCY_CONFLICT",
                                "This idempotency key was already used for a different request.", 409)
                        audit["outcome"] = "replayed"
                        audit["detail"] = {"request_id": existing.id}
                        return _submit_out(existing, ledger.balance(session, employee.id), replay=True)

                    self._signer.verify(confirmation_token, req)
                    # The rules are checked again inside this BEGIN IMMEDIATE transaction, so no other
                    # write can change the balance between the check and the deduction.
                    end, _skipped, balance = self._check_rules(session, employee, req)
                    record = LeaveRequest(
                        employee_id=employee.id, start_date=req.start_date, end_date=end,
                        days=req.days, reason=req.reason, status="submitted",
                        idempotency_key=idempotency_key, request_fingerprint=fingerprint)
                    session.add(record)
                    session.flush()
                    session.add(LedgerEntry(employee_id=employee.id, entry_type=ledger.LEAVE, delta=-req.days,
                                            request_id=record.id, note=_request_note(record)))
                    audit["detail"] = {"request_id": record.id, "days": req.days}
                    # Commit the audit row in the same transaction as the state change.
                    self._add_audit(session, "leave_request.submit", "success", actor_id,
                                    req.employee_id, audit["detail"])
                    audit["written"] = True
                    return _submit_out(record, balance - req.days, replay=False)
            except IntegrityError:
                # Defence in depth: the unique key caught a duplicate the checks missed.
                raise LeaveError("IDEMPOTENCY_CONFLICT", "A request with this idempotency key already exists.", 409)

    # ---------- holidays ----------

    def list_holidays(self, actor_id: str, year: int | None = None) -> list[HolidayOut]:
        """Holidays in ``year``, or from the start of this year onwards."""
        with self._tx() as session:
            self._actor(session, actor_id)
            query = select(Holiday).order_by(Holiday.day)
            if year is not None:
                query = query.where(Holiday.day >= date(year, 1, 1), Holiday.day <= date(year, 12, 31))
            else:
                query = query.where(Holiday.day >= date(self._today().year, 1, 1))
            return [HolidayOut(date=h.day, name=h.name) for h in session.scalars(query)]

    def add_holiday(self, actor_id: str, holiday: HolidayIn) -> HolidayOut:
        with self._audited("holiday.add", actor_id, None) as audit:
            audit["detail"] = {"date": holiday.date.isoformat()}
            with self._tx() as session:
                self._require_hr(session, actor_id, "change the holiday calendar")
                self._check_calendar_change(session, holiday.date)
                if session.get(Holiday, holiday.date) is not None:
                    raise LeaveError("HOLIDAY_EXISTS", f"{long_date(holiday.date)} is already a holiday.", 409)
                session.add(Holiday(day=holiday.date, name=holiday.name))
                return HolidayOut(date=holiday.date, name=holiday.name)

    def remove_holiday(self, actor_id: str, day: date) -> None:
        with self._audited("holiday.remove", actor_id, None) as audit:
            audit["detail"] = {"date": day.isoformat()}
            with self._tx() as session:
                self._require_hr(session, actor_id, "change the holiday calendar")
                existing = session.get(Holiday, day)
                if existing is None:
                    raise LeaveError("NOT_FOUND", f"{long_date(day)} is not a holiday.", 404)
                self._check_calendar_change(session, day)
                session.delete(existing)

    def _check_calendar_change(self, session: Session, day: date) -> None:
        """Refuse changes to the past, and to weekdays inside active leave (they would change what it cost)."""
        if day < self._today():
            raise LeaveError("DATE_IN_PAST", "Past holidays cannot be changed.", 422)
        if day.weekday() < 5:
            covered = session.scalars(select(LeaveRequest.id).where(
                LeaveRequest.status.in_(ACTIVE_STATUSES),
                LeaveRequest.start_date <= day, LeaveRequest.end_date >= day)).all()
            if covered:
                raise LeaveError(
                    "HOLIDAY_IN_USE",
                    f"{len(covered)} active leave request(s) include {long_date(day)}, and changing the "
                    "calendar would change what they cost. Ask the employees to cancel and rebook first.", 409)

    # ---------- leave year ----------

    def leave_year_status(self, actor_id: str) -> LeaveYearOut:
        with self._tx() as session:
            self._require_hr(session, actor_id, "close the leave year")
            years = ledger.leave_years(session).values()
            open_year = min(years) if years else None
            return LeaveYearOut(open_year=open_year,
                                can_close=open_year is not None and open_year < self._today().year,
                                annual_allowance=ledger.ANNUAL_ALLOWANCE, carry_over_limit=ledger.CARRY_OVER_LIMIT)

    def close_year(self, actor_id: str, year: int) -> YearEndOut:
        """Close a leave year that has ended: carry over up to the limit and add the new allowance.

        Only employees whose balance belongs to ``year`` are closed, so running it
        again, or for a year the ledger never had, changes nothing. Missed years
        are closed in order.
        """
        with self._audited("leave_year.close", actor_id, None) as audit:
            audit["detail"] = {"year": year}
            with self._tx() as session:
                self._require_hr(session, actor_id, "close the leave year")
                today = self._today()
                if year >= today.year:
                    raise LeaveError("YEAR_NOT_CLOSABLE", f"The {year} leave year has not ended yet.", 409)
                ledger.expire_carry_overs(session, today)
                years = ledger.leave_years(session)
                behind = sorted({y for y in years.values() if y < year})
                if behind:
                    raise LeaveError("YEAR_NOT_CLOSABLE",
                                     f"Close {behind[0]} first: some balances still belong to {behind[0]}.", 409)
                deadline = ledger.carry_over_deadline(year + 1)
                rows, skipped = [], 0
                for employee in session.scalars(select(Employee).order_by(Employee.id)):
                    if years.get(employee.id) != year:  # already closed, or their ledger started later
                        skipped += 1
                        continue
                    unused = ledger.balance(session, employee.id)
                    carried = min(ledger.CARRY_OVER_LIMIT, max(unused, 0))
                    session.add(LedgerEntry(employee_id=employee.id, entry_type=ledger.YEAR_END, delta=-unused,
                                            year=year, note=f"{year} leave year closed"))
                    if carried:
                        session.add(LedgerEntry(
                            employee_id=employee.id, entry_type=ledger.CARRY_OVER, delta=carried, year=year + 1,
                            expires_on=deadline, note=f"Carried over from {year}, use by {long_date(deadline)}"))
                    session.add(LedgerEntry(employee_id=employee.id, entry_type=ledger.ALLOWANCE,
                                            delta=ledger.ANNUAL_ALLOWANCE, year=year + 1,
                                            note=f"{year + 1} annual allowance"))
                    session.flush()
                    rows.append(YearEndRow(employee_id=employee.id, name=employee.name, unused=unused,
                                           carried_over=carried, forfeited=unused - carried,
                                           new_balance=carried + ledger.ANNUAL_ALLOWANCE))
                audit["detail"] = {"year": year, "closed": len(rows), "skipped": skipped}
                self._add_audit(session, "leave_year.close", "success", actor_id, None, audit["detail"])
                audit["written"] = True
                return YearEndOut(year=year, closed=len(rows), skipped=skipped,
                                  carry_over_expires_on=deadline, employees=rows)

    # ---------- rules ----------

    def _actor(self, session: Session, actor_id: str) -> Employee:
        actor_id = (actor_id or "").strip().upper()
        actor = session.get(Employee, actor_id) if re.fullmatch(EMPLOYEE_ID_PATTERN, actor_id) else None
        if actor is None:
            raise LeaveError("UNAUTHENTICATED", "The acting employee is not recognised.", 401)
        return actor

    def _require_hr(self, session: Session, actor_id: str, action: str) -> Employee:
        actor = self._actor(session, actor_id)
        if actor.role != "hr":
            raise LeaveError("FORBIDDEN", f"Only HR can {action}.", 403)
        return actor

    def _authorize(self, session: Session, actor_id: str, employee_id: str) -> Employee:
        """Writes: employees only submit leave for themselves."""
        actor = self._actor(session, actor_id)
        # Check permission before existence so callers cannot probe for valid IDs.
        if actor.id != (employee_id or "").strip().upper():
            raise LeaveError("FORBIDDEN", "Employees can only request leave for themselves.", 403)
        return actor

    def _authorize_view(self, session: Session, actor_id: str, employee_id: str) -> Employee:
        actor = self._actor(session, actor_id)
        employee_id = (employee_id or "").strip().upper()
        target = session.get(Employee, employee_id) if re.fullmatch(EMPLOYEE_ID_PATTERN, employee_id) else None
        if target is not None and _can_view(actor, target):
            return target
        if target is None and actor.role == "hr":
            raise LeaveError("NOT_FOUND", "Employee not found.", 404)
        raise LeaveError("FORBIDDEN", "You can only view your own leave or your team's.", 403)

    def _request_out(self, actor: Employee, record: LeaveRequest, owner: Employee) -> LeaveRequestOut:
        return LeaveRequestOut(
            request_id=record.id, employee_id=owner.id, employee_name=owner.name, start_date=record.start_date,
            end_date=record.end_date, days=record.days, reason=record.reason, status=record.status,
            created_at=record.created_at, decided_by=record.decided_by, decided_at=record.decided_at,
            decision_note=record.decision_note,
            can_decide=record.status == "submitted" and _can_decide(actor, owner),
            can_cancel=(owner.id == actor.id and record.status in ACTIVE_STATUSES
                        and record.start_date > self._today()))

    def _check_rules(self, session: Session, employee: Employee,
                     req: LeaveRequestIn) -> tuple[date, list[NonWorkingDay], int]:
        """Check every rule. Returns the end date, the days in between that are not deducted, and the balance."""
        today = self._today()
        if req.start_date < today:
            raise LeaveError("DATE_IN_PAST", "Leave cannot be requested for dates in the past.", 422)
        if req.start_date > today + timedelta(days=MAX_DAYS_AHEAD):
            raise LeaveError("DATE_TOO_FAR_AHEAD",
                             f"Leave can be requested at most {MAX_DAYS_AHEAD} days in advance.", 422)
        holidays = ledger.holidays(session)
        if not is_working_day(req.start_date, holidays):
            what = (f"a public holiday ({holidays[req.start_date]})" if req.start_date in holidays
                    else f"a {req.start_date:%A}")
            raise LeaveError("NOT_WORKING_DAY", f"{long_date(req.start_date)} is {what}. "
                             "Leave must start on a working day (Monday to Friday, not a public holiday).", 422)
        end = leave_end_date(req.start_date, req.days, holidays)
        overlap = session.scalar(select(LeaveRequest.id).where(
            LeaveRequest.employee_id == employee.id,
            LeaveRequest.status.in_(ACTIVE_STATUSES),
            LeaveRequest.start_date <= end,
            LeaveRequest.end_date >= req.start_date).limit(1))
        if overlap is not None:
            raise LeaveError("OVERLAPPING_REQUEST",
                             "These dates overlap an existing leave request.", 409)

        ledger.expire_carry_overs(session, today, employee.id)
        balance = ledger.balance(session, employee.id)
        if balance < req.days:
            raise _insufficient(balance, req.days)
        carry = ledger.open_carry_over(session, employee.id)
        if carry is not None:
            # Carried-over days only pay for leave up to the deadline. Those this request
            # cannot use must still be in the balance afterwards, or it would go negative
            # when they expire.
            used = ledger.carry_over_used(session, carry, holidays)
            before_deadline = min(req.days, working_days_between(
                max(req.start_date, date(carry.year, 1, 1)), min(end, carry.expires_on), holidays))
            stranded = carry.delta - min(carry.delta, used + before_deadline)
            if balance - req.days < stranded:
                raise LeaveError(
                    "INSUFFICIENT_BALANCE",
                    f"Requested {req.days} day(s) but only {balance - stranded} day(s) are available for these "
                    f"dates: {stranded} carried-over day(s) can only be used for leave up to "
                    f"{long_date(carry.expires_on)}.", 422)

        skipped = [NonWorkingDay(date=day, label=holidays.get(day, "Weekend"))
                   for day in (req.start_date + timedelta(days=n) for n in range((end - req.start_date).days + 1))
                   if not is_working_day(day, holidays)]
        return end, skipped, balance

    # ---------- infrastructure ----------

    @contextmanager
    def _tx(self) -> Iterator[Session]:
        with self._sessions() as session, session.begin():
            yield session

    @contextmanager
    def _audited(self, event_type: str, actor_id: str, subject_id: str) -> Iterator[dict]:
        """Record success or rejection. Rejections are written after rollback."""
        audit: dict = {"outcome": "success", "detail": {}, "written": False}
        try:
            yield audit
        except LeaveError as error:
            self._write_audit(event_type, "rejected", actor_id, subject_id,
                              {**audit["detail"], "error_code": error.code})
            raise
        except Exception as error:
            self._write_audit(event_type, "error", actor_id, subject_id,
                              {"exception": type(error).__name__})
            raise
        else:
            if not audit["written"]:
                self._write_audit(event_type, audit["outcome"], actor_id, subject_id, audit["detail"])

    def _write_audit(self, event_type, outcome, actor_id, subject_id, detail) -> None:
        with self._tx() as session:
            self._add_audit(session, event_type, outcome, actor_id, subject_id, detail)

    def _add_audit(self, session, event_type, outcome, actor_id, subject_id, detail) -> None:
        session.add(AuditEvent(
            event_type=event_type, outcome=outcome,
            actor=pseudonymize(actor_id, self._pseudonym_secret),
            subject=pseudonymize(subject_id, self._pseudonym_secret),
            detail=json.dumps(mask_value(detail), default=str)))


def _can_view(actor: Employee, target: Employee | None) -> bool:
    if target is None:
        return False
    return (actor.id == target.id or actor.role == "hr"
            or (actor.role == "manager" and target.manager_id == actor.id))


def _can_decide(actor: Employee, owner: Employee) -> bool:
    if actor.id == owner.id:
        return False
    return actor.role == "hr" or (actor.role == "manager" and owner.manager_id == actor.id)


def _request_note(record: LeaveRequest) -> str:
    dates = record.start_date.isoformat() if record.start_date == record.end_date else \
        f"{record.start_date.isoformat()} to {record.end_date.isoformat()}"
    return f"Leave request #{record.id}: {dates}"


def _refund(session: Session, record: LeaveRequest, why: str) -> None:
    session.add(LedgerEntry(employee_id=record.employee_id, entry_type=ledger.REFUND, delta=record.days,
                            request_id=record.id, note=f"Leave request #{record.id} {why}"))


def _skipped_text(skipped: list[NonWorkingDay]) -> str:
    if not skipped:
        return ""
    holidays = [f"{d.label} on {d.date.isoformat()}" for d in skipped if d.label != "Weekend"]
    weekend = sum(d.label == "Weekend" for d in skipped)
    parts = ([f"{weekend} weekend day(s)"] if weekend else []) + holidays
    return f", not counting {' and '.join(parts)}"


def _insufficient(balance: int, requested: int) -> LeaveError:
    return LeaveError("INSUFFICIENT_BALANCE",
                      f"Requested {requested} day(s) but only {balance} day(s) are available.", 422)


def _submit_out(record: LeaveRequest, balance: int, replay: bool) -> SubmitOut:
    return SubmitOut(request_id=record.id, status=record.status, employee_id=record.employee_id,
                     start_date=record.start_date, end_date=record.end_date, days=record.days,
                     reason=record.reason, remaining_balance=balance, idempotent_replay=replay)
