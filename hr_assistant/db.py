"""SQLite storage for fictional demo employees, leave, the leave ledger, holidays, and audit events."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import (
    Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint,
    create_engine, event, false, inspect, select,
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
    email: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    # No balance column: the balance is the sum of the employee's leave_ledger rows.
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="employee",
                                      server_default="employee")
    manager_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(300), nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                       server_default=false())
    is_fictional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AuthSession(Base):
    """One row per issued token, so a token can be ended before it expires.

    Times are Unix seconds from the auth service's clock.
    """

    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # the token's jti
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # browser | api
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    revoked_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


class LoginThrottle(Base):
    """Failed sign-in counts, keyed by a hash so typed usernames (or passwords
    typed into the username box) are never stored."""

    __tablename__ = "login_throttle"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, nullable=False)
    window_started_at: Mapped[int] = mapped_column(Integer, nullable=False)
    locked_until: Mapped[int | None] = mapped_column(Integer, nullable=True)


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


class LedgerEntry(Base):
    """One change to an employee's annual leave balance. The balance is the sum of ``delta``.

    Rows are only ever added, never changed or deleted, so the history explains
    every balance. ``entry_type`` is one of the constants in ``ledger.py``.
    """

    __tablename__ = "leave_ledger"
    __table_args__ = (
        UniqueConstraint("employee_id", "entry_type", "year"),  # one year-end, carry-over, allowance per year
        UniqueConstraint("request_id", "entry_type"),           # one deduction and one refund per request
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[str] = mapped_column(ForeignKey("employees.id"), nullable=False, index=True)
    entry_type: Mapped[str] = mapped_column(String(20), nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(String(200), nullable=False)
    # The leave year an opening, year-end, carry-over, or allowance row belongs to.
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("leave_requests.id"), nullable=True)
    expires_on: Mapped[date | None] = mapped_column(Date, nullable=True)  # carry-over rows only
    # On an expiry row: the carry-over row it ends.
    expires_entry_id: Mapped[int | None] = mapped_column(ForeignKey("leave_ledger.id"), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Holiday(Base):
    """Public holidays: they are not working days, so leave never deducts them."""

    __tablename__ = "holidays"

    day: Mapped[date] = mapped_column("date", Date, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)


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
# A fictional office calendar. HR can change it in the app.
DEMO_HOLIDAYS = [
    (date(year, month, day), name) for year in (2026, 2027) for month, day, name in [
        (1, 1, "New Year's Day"), (1, 26, "Republic Day"), (5, 1, "Labour Day"),
        (8, 15, "Independence Day"), (10, 2, "Gandhi Jayanti"), (12, 25, "Christmas Day")]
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


MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _alembic_config(connection):
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = connection
    return config


@contextmanager
def migration_connection(engine: Engine):
    """A connection for schema changes, in one transaction, with foreign keys checked at the end.

    SQLite can only change most constraints by copying a table, dropping the
    original, and renaming the copy. With foreign keys enforced, dropping a
    table that other rows point at fails, so SQLite's documented procedure is
    to switch enforcement off for the change and run ``foreign_key_check``
    before committing. The switch only works outside a transaction, so it is
    set on the raw connection before SQLAlchemy begins one.
    """
    with engine.connect() as connection:
        raw = connection.connection.dbapi_connection
        raw.execute("PRAGMA foreign_keys=OFF")
        try:
            with connection.begin():
                yield connection
                broken = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if broken:
                    raise RuntimeError(f"Migration would leave {len(broken)} rows pointing at missing rows; "
                                       "nothing was changed.")
        finally:
            raw.execute("PRAGMA foreign_keys=ON")


def run_alembic(engine: Engine, action: str, revision: str) -> None:
    """Run an Alembic command (``upgrade``, ``downgrade``, or ``stamp``) on this engine."""
    from alembic import command

    with migration_connection(engine) as connection:
        getattr(command, action)(_alembic_config(connection), revision)


def migrate(engine: Engine) -> None:
    """Bring the database schema up to the latest migration.

    A database made before migrations existed has tables but no
    ``alembic_version`` row. It is stamped with the revision its columns match,
    so only the missing steps run.
    """
    from alembic import command

    with migration_connection(engine) as connection:
        config = _alembic_config(connection)
        inspector = inspect(connection)
        if inspector.has_table("employees") and not inspector.has_table("alembic_version"):
            columns = {c["name"] for c in inspector.get_columns("employees")}
            command.stamp(config, "0002" if "role" in columns else "0001")
        command.upgrade(config, "head")


def current_revision(engine: Engine) -> str | None:
    from alembic.migration import MigrationContext

    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def seed_demo(engine: Engine, today: date | None = None) -> None:
    """Add the fictional demo accounts that are missing, and the demo holidays to an empty calendar.

    A new demo account gets an opening balance row in the ledger for the leave
    year that ``today`` (default: the real date) falls in. Demo accounts
    without a password (left by an upgrade from the version before login) get
    their role, manager, and the demo password. Accounts that already have a
    password are left alone, so role changes persist.
    """
    from .auth import demo_password_hash  # local import: auth imports this module

    year = (today or date.today()).year
    with make_session_factory(engine).begin() as session:
        for i, n, e, b, role, manager in DEMO_EMPLOYEES:  # managers are listed before their reports
            employee = session.get(Employee, i)
            if employee is None:
                session.add(Employee(id=i, name=n, email=e, role=role, manager_id=manager,
                                     password_hash=demo_password_hash(), is_fictional=True))
                session.flush()
                session.add(LedgerEntry(employee_id=i, entry_type="opening", delta=b, year=year,
                                        note=f"Opening balance for {year}"))
            elif employee.password_hash is None and employee.is_fictional:
                employee.role, employee.manager_id = role, manager
                employee.password_hash = demo_password_hash()
            session.flush()
        if session.scalar(select(Holiday.day).limit(1)) is None:
            session.add_all(Holiday(day=day, name=name) for day, name in DEMO_HOLIDAYS)


def init_db(engine: Engine, seed: bool = True, today: date | None = None) -> None:
    migrate(engine)
    if seed:
        seed_demo(engine, today)
