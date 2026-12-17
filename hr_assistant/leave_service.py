"""Leave business rules, enforced in Python regardless of what any model says.

Every read and write goes through this service. The API, chat assistant, and
MCP server only translate inputs and outputs. The acting employee comes from
an authenticated session (JWT) in the web API; roles are always read from the
database here, never trusted from a token or a model.

Access rules:
- employee: view their own balance and requests; submit and cancel their own leave.
- manager: as employee, plus view and approve/reject their direct reports.
- hr: as employee, plus view everyone and approve/reject anyone's request.
- Nobody approves or rejects their own request.
"""

import json
import re
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Callable, Iterator

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .confirmation import ConfirmationSigner, request_fingerprint
from .db import AuditEvent, Employee, LeaveRequest
from .errors import LeaveError
from .pii import mask_value, pseudonymize
from .db import utcnow
from .schemas import (
    EMPLOYEE_ID_PATTERN, IDEMPOTENCY_KEY_PATTERN, MAX_DAYS_AHEAD,
    BalanceOut, EmployeeOut, LeaveRequestIn, LeaveRequestOut, PreviewOut, SubmitOut,
)

ACTIVE_STATUSES = ("submitted", "approved")  # these hold days and block overlapping dates


class LeaveService:
    def __init__(self, session_factory: sessionmaker, signer: ConfirmationSigner,
                 pseudonym_secret: str, today: Callable[[], date] = date.today):
        self._sessions = session_factory
        self._signer = signer
        self._pseudonym_secret = pseudonym_secret
        self._today = today

    # ---------- public operations ----------

    def get_balance(self, actor_id: str, employee_id: str) -> BalanceOut:
        with self._audited("leave_balance.read", actor_id, employee_id):
            with self._tx() as session:
                employee = self._authorize_view(session, actor_id, employee_id)
                return BalanceOut(employee_id=employee.id, name=employee.name,
                                  leave_balance=employee.leave_balance)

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
                return [EmployeeOut(employee_id=e.id, name=e.name, email=e.email, role=e.role,
                                    manager_id=e.manager_id, leave_balance=e.leave_balance)
                        for e in session.scalars(query)]

    def decide(self, actor_id: str, request_id: int, approve: bool, note: str | None = None) -> LeaveRequestOut:
        """Approve or reject a submitted request. Rejection returns the days to the balance."""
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
                    _restore_days(session, owner.id, record.days)
                session.flush()
                session.refresh(owner)
                audit["detail"] = {"request_id": record.id, "days": record.days}
                self._add_audit(session, event, "success", actor_id, owner.id, audit["detail"])
                audit["written"] = True
                return self._request_out(actor, record, owner)

    def cancel(self, actor_id: str, request_id: int) -> LeaveRequestOut:
        """Employees cancel their own leave before it starts; the days are returned."""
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
                _restore_days(session, actor.id, record.days)
                session.flush()
                audit["detail"] = {"request_id": record.id, "days": record.days}
                self._add_audit(session, "leave_request.cancel", "success", actor_id, actor_id, audit["detail"])
                audit["written"] = True
                return self._request_out(actor, record, actor)

    def preview(self, actor_id: str, req: LeaveRequestIn) -> PreviewOut:
        """Validate every rule without writing, and issue a confirmation token."""
        with self._audited("leave_request.preview", actor_id, req.employee_id):
            with self._tx() as session:
                employee = self._authorize(session, actor_id, req.employee_id)
                self._check_rules(session, employee, req)
                token, expires_at = self._signer.issue(req)
                end = _end_date(req)
                return PreviewOut(
                    employee_id=employee.id, start_date=req.start_date, end_date=end,
                    days=req.days, reason=req.reason, balance_before=employee.leave_balance,
                    balance_after=employee.leave_balance - req.days,
                    confirmation_token=token, confirmation_expires_at=expires_at,
                    message=(f"Please confirm: {req.days} day(s) of annual leave from "
                             f"{req.start_date.isoformat()} to {end.isoformat()} "
                             f"(reason: {req.reason}). Balance after submission: "
                             f"{employee.leave_balance - req.days} day(s)."),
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
                        return _submit_out(existing, employee.leave_balance, replay=True)

                    self._signer.verify(confirmation_token, req)
                    self._check_rules(session, employee, req)
                    # Conditional update: the deduction cannot take the balance below zero.
                    result = session.execute(
                        update(Employee)
                        .where(Employee.id == employee.id, Employee.leave_balance >= req.days)
                        .values(leave_balance=Employee.leave_balance - req.days))
                    if result.rowcount != 1:
                        raise _insufficient(employee.leave_balance, req.days)
                    record = LeaveRequest(
                        employee_id=employee.id, start_date=req.start_date, end_date=_end_date(req),
                        days=req.days, reason=req.reason, status="submitted",
                        idempotency_key=idempotency_key, request_fingerprint=fingerprint)
                    session.add(record)
                    session.flush()
                    session.refresh(employee)
                    audit["detail"] = {"request_id": record.id, "days": req.days}
                    # Commit the audit row in the same transaction as the state change.
                    self._add_audit(session, "leave_request.submit", "success", actor_id,
                                    req.employee_id, audit["detail"])
                    audit["written"] = True
                    return _submit_out(record, employee.leave_balance, replay=False)
            except IntegrityError:
                # Defence in depth: the unique key caught a duplicate the checks missed.
                raise LeaveError("IDEMPOTENCY_CONFLICT", "A request with this idempotency key already exists.", 409)

    # ---------- rules ----------

    def _actor(self, session: Session, actor_id: str) -> Employee:
        actor_id = (actor_id or "").strip().upper()
        actor = session.get(Employee, actor_id) if re.fullmatch(EMPLOYEE_ID_PATTERN, actor_id) else None
        if actor is None:
            raise LeaveError("UNAUTHENTICATED", "The acting employee is not recognised.", 401)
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

    def _check_rules(self, session: Session, employee: Employee, req: LeaveRequestIn) -> None:
        today = self._today()
        if req.start_date < today:
            raise LeaveError("DATE_IN_PAST", "Leave cannot be requested for dates in the past.", 422)
        if req.start_date > today + timedelta(days=MAX_DAYS_AHEAD):
            raise LeaveError("DATE_TOO_FAR_AHEAD",
                             f"Leave can be requested at most {MAX_DAYS_AHEAD} days in advance.", 422)
        end = _end_date(req)
        overlap = session.scalar(select(LeaveRequest.id).where(
            LeaveRequest.employee_id == employee.id,
            LeaveRequest.status.in_(ACTIVE_STATUSES),
            LeaveRequest.start_date <= end,
            LeaveRequest.end_date >= req.start_date).limit(1))
        if overlap is not None:
            raise LeaveError("OVERLAPPING_REQUEST",
                             "These dates overlap an existing leave request.", 409)
        if employee.leave_balance < req.days:
            raise _insufficient(employee.leave_balance, req.days)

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
            self._write_audit(event_type, "rejected", actor_id, subject_id, {"error_code": error.code})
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


def _restore_days(session: Session, employee_id: str, days: int) -> None:
    session.execute(update(Employee).where(Employee.id == employee_id)
                    .values(leave_balance=Employee.leave_balance + days))


def _end_date(req: LeaveRequestIn) -> date:
    # Simplification: consecutive calendar days. Weekends and holidays are not excluded.
    return req.start_date + timedelta(days=req.days - 1)


def _insufficient(balance: int, requested: int) -> LeaveError:
    return LeaveError("INSUFFICIENT_BALANCE",
                      f"Requested {requested} day(s) but only {balance} day(s) are available.", 422)


def _submit_out(record: LeaveRequest, balance: int, replay: bool) -> SubmitOut:
    return SubmitOut(request_id=record.id, status=record.status, employee_id=record.employee_id,
                     start_date=record.start_date, end_date=record.end_date, days=record.days,
                     reason=record.reason, remaining_balance=balance, idempotent_replay=replay)
