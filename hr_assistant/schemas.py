"""Pydantic models for leave inputs and outputs."""

import re
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, field_validator

from . import DATA_NOTICE

MAX_DAYS_PER_REQUEST = 10   # matches "Requesting Annual Leave" in the handbook
MAX_DAYS_AHEAD = 365
EMPLOYEE_ID_PATTERN = r"^E\d{3,4}$"
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9_-]{8,128}$"
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _normalize_employee_id(value: Any) -> Any:
    return value.strip().upper() if isinstance(value, str) else value


EmployeeId = Annotated[str, BeforeValidator(_normalize_employee_id), Field(pattern=EMPLOYEE_ID_PATTERN)]


class LeaveRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: EmployeeId
    start_date: date = Field(description="First day of leave, YYYY-MM-DD")
    days: StrictInt = Field(ge=1, le=MAX_DAYS_PER_REQUEST)
    reason: str = Field(min_length=3, max_length=200)

    @field_validator("start_date", mode="before")
    @classmethod
    def iso_date_only(cls, value: Any) -> Any:
        # Pydantic's lax mode would also accept timestamps and datetimes.
        if isinstance(value, date) and type(value) is date:
            return value
        if isinstance(value, str) and _ISO_DATE.match(value.strip()):
            return value.strip()
        raise ValueError("start_date must be a calendar date in YYYY-MM-DD format")

    @field_validator("reason", mode="before")
    @classmethod
    def clean_reason(cls, value: Any) -> Any:
        if not isinstance(value, str):
            raise ValueError("reason must be text")
        if _CONTROL_CHARS.search(value):
            raise ValueError("reason must not contain control characters")
        return " ".join(value.split())


class LeaveSubmission(LeaveRequestIn):
    confirmation_token: str | None = Field(default=None, max_length=200)


class BalanceOut(BaseModel):
    employee_id: str
    name: str
    leave_balance: int
    data_notice: str = DATA_NOTICE


class PreviewOut(BaseModel):
    employee_id: str
    start_date: date
    end_date: date
    days: int
    reason: str
    balance_before: int
    balance_after: int
    confirmation_token: str
    confirmation_expires_at: int
    message: str
    data_notice: str = DATA_NOTICE


class SubmitOut(BaseModel):
    request_id: int
    status: str
    employee_id: str
    start_date: date
    end_date: date
    days: int
    reason: str
    remaining_balance: int
    idempotent_replay: bool
    data_notice: str = DATA_NOTICE


class LeaveRequestOut(BaseModel):
    request_id: int
    employee_id: str
    employee_name: str
    start_date: date
    end_date: date
    days: int
    reason: str
    status: str
    created_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    can_decide: bool
    can_cancel: bool


class EmployeeOut(BaseModel):
    employee_id: str
    name: str
    email: str
    role: str
    manager_id: str | None
    leave_balance: int


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=300)

    @field_validator("note", mode="before")
    @classmethod
    def clean_note(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, str) or _CONTROL_CHARS.search(value):
            raise ValueError("note must be plain text")
        return " ".join(value.split()) or None


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=200, description="Employee ID or email")
    password: str = Field(min_length=1, max_length=200)


class PasswordChangeIn(BaseModel):
    """The strength rules live in auth.check_new_password, so they can name the problem."""
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=1, max_length=200)


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=500)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(pattern=IDEMPOTENCY_KEY_PATTERN)
    message: str = Field(min_length=1, max_length=1000)


class ChatConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(pattern=IDEMPOTENCY_KEY_PATTERN)
