"""Schema migrations: fresh databases, upgrades of older databases, and downgrades."""

from datetime import date, datetime, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select, text

from hr_assistant import ledger
from hr_assistant.auth import AuthService
from hr_assistant.db import (
    DEMO_PASSWORD, Base, Employee, Holiday, LeaveRequest, LedgerEntry, current_revision, init_db, make_engine,
    make_session_factory, migration_connection, run_alembic,
)
from sqlalchemy.exc import IntegrityError

HEAD = "0004"


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'hr.db').as_posix()}")
    yield engine
    engine.dispose()


_alembic = run_alembic


def _schema_diff(engine):
    with engine.connect() as connection:
        return compare_metadata(MigrationContext.configure(connection), Base.metadata)


def _make_pre_login_database(engine):
    """What the version before login left behind: the 0001 tables, data, and no version row."""
    _alembic(engine, "upgrade", "0001")
    with engine.begin() as c:
        c.execute(text("INSERT INTO employees VALUES ('E101', 'Priya (fictional)', "
                       "'priya.demo@example.invalid', 9, 1)"))
        c.execute(text("INSERT INTO leave_requests (employee_id, start_date, end_date, days, reason, status, "
                       "idempotency_key, request_fingerprint, created_at, is_fictional) VALUES ('E101', "
                       "'2027-01-11', '2027-01-13', 3, 'Family wedding', 'submitted', 'key-0001', 'fp', "
                       "'2026-12-01 10:00:00', 1)"))
        c.execute(text("DROP TABLE alembic_version"))


def test_fresh_database_matches_the_models(engine):
    init_db(engine)
    assert current_revision(engine) == HEAD
    assert _schema_diff(engine) == []


def test_starting_twice_changes_nothing(engine):
    init_db(engine)
    with make_session_factory(engine).begin() as s:
        s.get(Employee, "E101").role = "manager"  # an admin change after the first start
    init_db(engine)
    with make_session_factory(engine)() as s:
        assert s.scalar(select(Employee.role).where(Employee.id == "E101")) == "manager"
        assert len(s.scalars(select(Employee)).all()) == 6


def test_pre_login_database_is_upgraded_and_keeps_its_data(engine):
    _make_pre_login_database(engine)

    init_db(engine)

    assert current_revision(engine) == HEAD
    assert _schema_diff(engine) == []
    with make_session_factory(engine)() as s:
        priya = s.get(Employee, "E101")
        assert (ledger.balance(s, "E101"), priya.role, priya.manager_id) == (9, "employee", "E201")
        request = s.scalars(select(LeaveRequest)).one()
        assert (request.start_date, request.reason, request.decided_by) == (date(2027, 1, 11),
                                                                           "Family wedding", None)
        assert {e.id for e in s.scalars(select(Employee))} == {"E101", "E102", "E103", "E201", "E202", "E301"}
    auth = AuthService(make_session_factory(engine), "migration-test-secret-at-least-32-bytes")
    assert auth.authenticate("E101", DEMO_PASSWORD).role == "employee"


def test_database_created_before_migrations_with_login_is_stamped_not_rebuilt(engine):
    # How the login version (before migrations) left things: the 0002 tables, data, no version row.
    _alembic(engine, "upgrade", "0002")
    with engine.begin() as c:
        c.execute(text("INSERT INTO employees (id, name, email, leave_balance, is_fictional, role, password_hash) "
                       "VALUES ('E301', 'Kavya (fictional)', 'kavya.demo@example.invalid', 18, 1, 'hr', 'kept')"))
        c.execute(text("DROP TABLE alembic_version"))

    init_db(engine)

    assert current_revision(engine) == HEAD
    assert _schema_diff(engine) == []
    with make_session_factory(engine)() as s:
        kavya = s.get(Employee, "E301")
        assert (kavya.password_hash, kavya.must_change_password) == ("kept", False)


@pytest.mark.parametrize("url", ["file", "sqlite://"])
def test_foreign_keys_are_enforced_again_after_migrating(tmp_path, url):
    engine = make_engine(f"sqlite:///{(tmp_path / 'hr.db').as_posix()}" if url == "file" else url)
    init_db(engine)
    with pytest.raises(IntegrityError):
        with make_session_factory(engine).begin() as s:
            s.add(LeaveRequest(employee_id="E999", start_date=date(2027, 1, 11), end_date=date(2027, 1, 11),
                               days=1, reason="nobody", idempotency_key="k", request_fingerprint="fp"))
    engine.dispose()


def test_migration_that_breaks_links_is_rolled_back(engine):
    init_db(engine)
    with pytest.raises(RuntimeError, match="pointing at missing rows"):
        with migration_connection(engine) as c:
            c.exec_driver_sql("UPDATE employees SET manager_id = 'E999' WHERE id = 'E101'")
    with make_session_factory(engine)() as s:
        assert s.get(Employee, "E101").manager_id == "E201"


def test_downgrade_and_upgrade_keep_requests(engine):
    init_db(engine)
    with make_session_factory(engine).begin() as s:
        s.add(LeaveRequest(employee_id="E101", start_date=date(2027, 1, 11), end_date=date(2027, 1, 13), days=3,
                           reason="Family wedding", idempotency_key="key-0001", request_fingerprint="fp",
                           decided_by="E201", decided_at=datetime(2026, 12, 2), decision_note="ok"))

    _alembic(engine, "downgrade", "0001")
    assert "role" not in {c["name"] for c in inspect(engine).get_columns("employees")}
    _alembic(engine, "upgrade", "head")

    with make_session_factory(engine)() as s:
        request = s.scalars(select(LeaveRequest)).one()
        assert (request.reason, request.decided_by) == ("Family wedding", None)
    with engine.connect() as c:
        assert c.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []


def _balances_column(engine):
    with engine.connect() as c:
        return dict(c.exec_driver_sql("SELECT id, leave_balance FROM employees").fetchall())


def test_0004_turns_stored_balances_into_opening_ledger_rows(engine):
    _alembic(engine, "upgrade", "0003")
    with engine.begin() as c:
        c.execute(text("INSERT INTO employees (id, name, email, leave_balance, is_fictional, role) "
                       "VALUES ('E101', 'Priya (fictional)', 'priya.demo@example.invalid', 7, 1, 'employee')"))

    _alembic(engine, "upgrade", "0004")

    assert "leave_balance" not in {c["name"] for c in inspect(engine).get_columns("employees")}
    with make_session_factory(engine)() as s:
        row = s.scalars(select(LedgerEntry)).one()
        year = datetime.now(timezone.utc).year  # SQLite's 'now' is UTC
        assert (row.employee_id, row.entry_type, row.delta, row.year, row.note) == (
            "E101", "opening", 7, year, f"Opening balance for {year}")
        assert s.scalars(select(Holiday)).all() == []  # the demo calendar is seed data, not part of the schema


def test_0004_downgrade_writes_ledger_sums_back(engine):
    init_db(engine)
    with make_session_factory(engine).begin() as s:
        s.add(LedgerEntry(employee_id="E101", entry_type="leave", delta=-3, note="test leave"))

    _alembic(engine, "downgrade", "0003")

    assert _balances_column(engine) == {"E101": 9, "E102": 0, "E103": 5, "E201": 15, "E202": 10, "E301": 18}
    assert not inspect(engine).has_table("leave_ledger") and not inspect(engine).has_table("holidays")
    _alembic(engine, "upgrade", "head")
    with make_session_factory(engine)() as s:
        assert ledger.balance(s, "E101") == 9
    assert _schema_diff(engine) == []


def test_demo_seed_adds_opening_rows_and_holidays_once(engine):
    init_db(engine)
    init_db(engine)
    with make_session_factory(engine)() as s:
        assert ledger.balances(s) == {"E101": 12, "E102": 0, "E103": 5, "E201": 15, "E202": 10, "E301": 18}
        assert len(s.scalars(select(LedgerEntry)).all()) == 6
        assert s.get(Holiday, date(2026, 12, 25)).name == "Christmas Day"
        assert len(s.scalars(select(Holiday)).all()) == 12
