"""Leave business rules, enforced in Python regardless of what any model says.

Every read and write goes through this service. The API, chat assistant, and
MCP server only translate inputs and outputs. Authorization is self-service:
the acting employee may only read or change their own leave. The acting
identity is supplied by the caller and is *simulated* in this prototype.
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
from .schemas import (
    EMPLOYEE_ID_PATTERN, IDEMPOTENCY_KEY_PATTERN, MAX_DAYS_AHEAD,
    BalanceOut, LeaveRequestIn, PreviewOut, SubmitOut,
)

ACTIVE_STATUSES = ("submitted",)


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
                employee = self._authorize(session, actor_id, employee_id)
                return BalanceOut(employee_id=employee.id, name=employee.name,
                                  leave_balance=employee.leave_balance)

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

    def _authorize(self, session: Session, actor_id: str, employee_id: str) -> Employee:
        actor_id = (actor_id or "").strip().upper()
        employee_id = (employee_id or "").strip().upper()
        if not re.fullmatch(EMPLOYEE_ID_PATTERN, actor_id) or session.get(Employee, actor_id) is None:
            raise LeaveError("UNAUTHENTICATED", "The acting employee is not recognised.", 401)
        # Check permission before existence so callers cannot probe for valid IDs.
        if actor_id != employee_id:
            raise LeaveError("FORBIDDEN", "Employees can only view or change their own leave.", 403)
        return session.get(Employee, employee_id)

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
