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


def _iso_date_only(value: Any) -> Any:
    # Pydantic's lax mode would also accept timestamps and datetimes.
    if isinstance(value, date) and type(value) is date:
        return value
    if isinstance(value, str) and _ISO_DATE.match(value.strip()):
        return value.strip()
    raise ValueError("must be a calendar date in YYYY-MM-DD format")


def _plain_text(value: Any) -> Any:
    if not isinstance(value, str):
        raise ValueError("must be text")
    if _CONTROL_CHARS.search(value):
        raise ValueError("must not contain control characters")
    return " ".join(value.split())


IsoDate = Annotated[date, BeforeValidator(_iso_date_only)]
PlainText = BeforeValidator(_plain_text)


class LeaveRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: EmployeeId
    start_date: IsoDate = Field(description="First day of leave, a working day, YYYY-MM-DD")
    days: StrictInt = Field(ge=1, le=MAX_DAYS_PER_REQUEST,
                            description="Working days of leave (weekends and public holidays are not counted)")
    reason: Annotated[str, PlainText] = Field(min_length=3, max_length=200)


class LeaveSubmission(LeaveRequestIn):
    confirmation_token: str | None = Field(default=None, max_length=200)


class BalanceOut(BaseModel):
    employee_id: str
    name: str
    leave_balance: int
    carry_over_days: int = Field(0, description="Carried-over days in the balance that expire on carry_over_expires_on")
    carry_over_expires_on: date | None = None
    data_notice: str = DATA_NOTICE


class NonWorkingDay(BaseModel):
    date: date
    label: str  # "Weekend" or the holiday's name


class PreviewOut(BaseModel):
    employee_id: str
    start_date: date
    end_date: date
    days: int
    non_working_days: list[NonWorkingDay] = Field(description="Days between start and end that are not deducted")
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


class LedgerEntryOut(BaseModel):
    entry_id: int
    entry_type: str
    change: int
    balance_after: int
    description: str
    request_id: int | None
    expires_on: date | None
    created_at: datetime


class HolidayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: IsoDate
    name: Annotated[str, PlainText] = Field(min_length=2, max_length=100)


class HolidayOut(BaseModel):
    date: date
    name: str


class YearEndRow(BaseModel):
    employee_id: str
    name: str
    unused: int
    carried_over: int
    forfeited: int
    new_balance: int


class YearEndOut(BaseModel):
    year: int
    closed: int
    skipped: int = Field(description="Employees whose balance is not in this year: already closed, or started later")
    carry_over_expires_on: date
    employees: list[YearEndRow]


class LeaveYearOut(BaseModel):
    open_year: int | None = Field(description="The oldest leave year that balances still belong to")
    can_close: bool
    annual_allowance: int
    carry_over_limit: int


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
