"""SQLite storage for fictional demo employees, leave requests, and audit events."""

from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
    create_engine, event, func, inspect, select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


ROLES = ("employee", "manager", "hr")


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    leave_balance: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="employee")
    manager_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(300), nullable=True)
    is_fictional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class LeaveRequest(Base):
    __tablename__ = "leave_requests"
    __table_args__ = (UniqueConstraint("employee_id", "idempotency_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    days: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="submitted")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    is_fictional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AuditEvent(Base):
    """Audit rows hold pseudonyms and masked details, never raw IDs or emails."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    outcome: Mapped[str] = mapped_column(String(50), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(20))
    subject: Mapped[str | None] = mapped_column(String(20))
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


# All fictional. Every demo account uses DEMO_PASSWORD, shown on the login page.
DEMO_PASSWORD = "demo-leave-2026"
DEMO_EMPLOYEES = [
    # id, name, email, annual leave balance, role, manager
    ("E301", "Kavya (fictional)", "kavya.demo@example.invalid", 18, "hr", None),
    ("E201", "Meera (fictional)", "meera.demo@example.invalid", 15, "manager", "E301"),
    ("E202", "Arjun (fictional)", "arjun.demo@example.invalid", 10, "manager", "E301"),
    ("E101", "Priya (fictional)", "priya.demo@example.invalid", 12, "employee", "E201"),
    ("E102", "Rahul (fictional)", "rahul.demo@example.invalid", 0, "employee", "E201"),
    ("E103", "Anita (fictional)", "anita.demo@example.invalid", 5, "employee", "E202"),
]


def make_engine(database_url: str) -> Engine:
    """Create an engine whose transactions take SQLite's write lock up front.

    ``BEGIN IMMEDIATE`` serializes read-check-write sequences, so two concurrent
    submissions cannot both pass the balance or idempotency checks.
    """
    kwargs = {"connect_args": {"check_same_thread": False}}
    if database_url in ("sqlite://", "sqlite:///:memory:"):
        kwargs["poolclass"] = StaticPool
    engine = create_engine(database_url, **kwargs)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None  # let SQLAlchemy emit BEGIN itself
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _on_begin(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine: Engine, seed: bool = True) -> None:
    columns = {c["name"] for c in inspect(engine).get_columns("employees")} \
        if inspect(engine).has_table("employees") else None
    if columns is not None and "role" not in columns:
        raise RuntimeError("The demo database was created by an older version (no login or roles). "
                           "It holds only fictional demo data: delete hr_assistant/hr_demo.db and restart.")
    Base.metadata.create_all(engine)
    if not seed:
        return
    from .auth import demo_password_hash  # local import: auth imports this module
    with make_session_factory(engine).begin() as session:
        if session.scalar(select(func.count()).select_from(Employee)):
            return
        password_hash = demo_password_hash()
        for i, n, e, b, role, manager in DEMO_EMPLOYEES:  # managers are listed before their reports
            session.add(Employee(id=i, name=n, email=e, leave_balance=b, role=role, manager_id=manager,
                                 password_hash=password_hash, is_fictional=True))
            session.flush()
