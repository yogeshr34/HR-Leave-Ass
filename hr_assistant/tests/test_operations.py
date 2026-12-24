"""Running it for others: production checks, operator commands, rate limits, retention, and backups."""

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from hr_assistant import admin
from hr_assistant.api import create_app
from hr_assistant.app_factory import ConfigurationError, build_components
from hr_assistant.backup import backup, sqlite_path
from hr_assistant.config import Settings
from hr_assistant.db import DEMO_EMPLOYEES, DEMO_PASSWORD
from hr_assistant.errors import LeaveError
from hr_assistant.operations import RateLimiter

from .conftest import TODAY, Clock

SECRET = "x" * 32
DAY = 86400


def file_settings(settings, tmp_path, **changes):
    return replace(settings, database_url=f"sqlite:///{(tmp_path / 'hr.db').as_posix()}", **changes)


def production(settings, tmp_path, **changes):
    return file_settings(settings, tmp_path, environment="production", jwt_secret=SECRET,
                         confirmation_secret=SECRET, pseudonym_secret=SECRET, cookie_secure=True, **changes)


def build(settings, fake_llm, clock=None, **kwargs):
    return build_components(settings, llm_client=fake_llm, today=lambda: TODAY, clock=clock or Clock(), **kwargs)


# ---------- production mode ----------

def test_production_lists_every_unsafe_default():
    problems = Settings(environment="production").production_problems()
    assert len(problems) == 4
    assert any("HR_JWT_SECRET" in p for p in problems) and any("HR_COOKIE_SECURE" in p for p in problems)
    assert any("HR_PSEUDONYM_SECRET" in p for p in problems)


def test_production_refuses_to_start_with_demo_secrets(settings, fake_llm, tmp_path):
    unsafe = replace(file_settings(settings, tmp_path), environment="production")
    with pytest.raises(ConfigurationError, match="HR_CONFIRMATION_SECRET"):
        build(unsafe, fake_llm)
    assert not (tmp_path / "hr.db").exists()  # refused before touching the database


def test_production_without_demo_accounts_starts_empty(settings, fake_llm, tmp_path):
    components = build(production(settings, tmp_path, demo_accounts=False), fake_llm)
    try:
        assert components.auth.accounts_with_demo_password() == []
        with pytest.raises(LeaveError):
            components.auth.authenticate("E101", DEMO_PASSWORD)
    finally:
        components.close()


def test_production_refuses_demo_passwords_unless_it_is_a_public_demo(settings, fake_llm, tmp_path):
    build(file_settings(settings, tmp_path), fake_llm).close()  # a demo database from development
    with pytest.raises(ConfigurationError, match="E101"):
        build(production(settings, tmp_path, demo_accounts=False), fake_llm)
    build(production(settings, tmp_path, demo_accounts=True), fake_llm).close()  # public demo: allowed

    # Resetting every demo password makes the database fit for production.
    tools = build(file_settings(settings, tmp_path), fake_llm, seed=False)
    for employee_id, *_ in DEMO_EMPLOYEES:
        tools.auth.operator_reset_password(employee_id)
    tools.close()
    build(production(settings, tmp_path, demo_accounts=False), fake_llm).close()


def test_demo_account_list_is_hidden_without_demo_accounts(settings, fake_llm, tmp_path):
    app = create_app(production(settings, tmp_path, demo_accounts=False), llm_client=fake_llm,
                     today=lambda: TODAY, clock=Clock())
    try:
        with TestClient(app) as client:
            assert client.get("/auth/demo-accounts").status_code == 404
            response = client.get("/health")
            assert response.json()["database"] == "ok"
            assert response.headers["Strict-Transport-Security"].startswith("max-age=")
            assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404
    finally:
        app.state.components.close()


# ---------- operator commands ----------

def test_created_account_must_change_its_temporary_password(components):
    temporary = components.auth.create_account("e401", "Asha", "Asha@Company.example", "hr", "E301", 18, 2026)
    principal = components.auth.authenticate("asha@company.example", temporary)
    assert principal.employee_id == "E401" and principal.role == "hr" and principal.must_change_password
    assert components.service.get_balance("E401", "E401").leave_balance == 18


@pytest.mark.parametrize("employee_id, email, role, manager, code", [
    ("E101", "new@company.example", "employee", None, "EMPLOYEE_EXISTS"),
    ("E402", "priya.demo@example.invalid", "employee", None, "EMPLOYEE_EXISTS"),
    ("E402", "new@company.example", "employee", "E999", "NOT_FOUND"),
    ("E402", "new@company.example", "owner", None, "VALIDATION_ERROR"),
])
def test_create_account_refuses_bad_input(components, employee_id, email, role, manager, code):
    with pytest.raises(LeaveError) as error:
        components.auth.create_account(employee_id, "New", email, role, manager, 18, 2026)
    assert error.value.code == code


def test_operator_reset_ends_sessions(components):
    principal = components.auth.authenticate("E101", DEMO_PASSWORD)
    token = components.auth.issue_token(principal)
    temporary = components.auth.operator_reset_password("e101")
    with pytest.raises(LeaveError):
        components.auth.principal_from_token(token)
    assert components.auth.authenticate("E101", temporary).must_change_password


def test_admin_command_line(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HR_DATABASE_URL", f"sqlite:///{(tmp_path / 'hr.db').as_posix()}")
    monkeypatch.setenv("HR_CHAT_STATE_PATH", "")
    monkeypatch.setenv("HR_TRACE_PATH", str(tmp_path / "traces.jsonl"))
    assert admin.main(["add-employee", "--id", "E401", "--name", "Asha", "--email", "asha@company.example",
                       "--role", "hr"]) == 0
    printed = capsys.readouterr().out
    assert "Created E401 (hr)" in printed and "Temporary password" in printed
    assert admin.main(["add-employee", "--id", "E401", "--name", "Asha", "--email", "a2@company.example"]) == 1
    assert admin.main(["reset-password", "--id", "E401"]) == 0


# ---------- sign-in rate limit ----------

def test_rate_limiter_window():
    clock = Clock()
    limiter = RateLimiter(3, 60, now=clock)
    assert [limiter.hit("a") for _ in range(3)] == [0, 0, 0]
    assert limiter.hit("a") > 0 and limiter.hit("b") == 0
    clock.now += 61
    assert limiter.hit("a") == 0
    assert RateLimiter(0, 60).hit("a") == 0  # 0 turns it off


def test_sign_ins_are_limited_per_address_across_accounts(settings, fake_llm):
    app = create_app(replace(settings, login_ip_limit=3), llm_client=fake_llm, today=lambda: TODAY, clock=Clock())
    try:
        with TestClient(app) as client:
            for username in ("E101", "E102", "E103"):
                assert client.post("/auth/token", json={"username": username, "password": "wrong-pass"}).status_code == 401
            response = client.post("/auth/login", json={"username": "E201", "password": DEMO_PASSWORD})
            assert response.status_code == 429 and response.json()["error_code"] == "RATE_LIMITED"
    finally:
        app.state.components.close()


# ---------- retention ----------

def test_old_traces_are_deleted(fake_llm, settings):
    clock = Clock()
    components = build(settings, fake_llm, clock=clock)
    components.assistant.handle_message("E101", "session-old-0001", "hello")
    with settings.trace_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"name": "from before traces had a time"}) + "\n")
    clock.now += 31 * DAY
    components.assistant.handle_message("E101", "session-new-0001", "hello")
    result = components.maintenance.run()
    assert result["traces_deleted"] == 2
    lines = settings.trace_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["attrs"]["session"] == "session-new-0001"
    components.close()


def test_old_chat_sessions_are_deleted(settings, fake_llm, tmp_path):
    clock = Clock()
    stored = file_settings(settings, tmp_path, chat_state_path=tmp_path / "chat.db")
    components = build(stored, fake_llm, clock=clock)
    fake_llm.router = {"intent": "request_leave", "date_text": None, "days": 3, "reason": None}
    components.assistant.handle_message("E101", "session-old-0001", "I want 3 days off")
    clock.now += 29 * DAY
    components.assistant.handle_message("E101", "session-new-0001", "I want 3 days off")
    clock.now += 2 * DAY
    assert components.maintenance.run()["chats_deleted"] == 1
    assert components.assistant.state("E101", "session-old-0001") == {"status": "idle"}
    assert components.assistant.state("E101", "session-new-0001")["status"] == "collecting"
    components.close()

    # The activity table is in the chat file, so the remaining session is still tracked after a restart.
    clock.now += 30 * DAY
    restarted = build(stored, fake_llm, clock=clock)  # start-up runs the clean-up
    assert restarted.assistant.state("E101", "session-new-0001") == {"status": "idle"}
    restarted.close()


def test_clean_up_runs_at_most_every_few_hours(settings, fake_llm):
    clock = Clock()
    components = build(settings, fake_llm, clock=clock)
    calls = []
    components.tracer.prune = lambda cutoff: calls.append(cutoff) or 0
    components.maintenance.maybe_run()
    assert calls == []
    clock.now += 7 * 3600
    components.maintenance.maybe_run()
    components.maintenance.maybe_run()
    assert len(calls) == 1
    components.close()


def test_zero_retention_keeps_everything(settings, fake_llm):
    components = build(replace(settings, retention_days=0), fake_llm)
    assert components.maintenance.run() == {"traces_deleted": 0, "chats_deleted": 0}
    components.close()


# ---------- backups ----------

def test_backup_copies_both_databases_and_keeps_the_newest(settings, fake_llm, tmp_path):
    stored = file_settings(settings, tmp_path, chat_state_path=tmp_path / "chat.db")
    build(stored, fake_llm).close()
    out = tmp_path / "backups"
    for hour in range(3):
        written = backup(stored, out, keep=2, now=datetime(2026, 12, 24, hour, tzinfo=timezone.utc))
        assert [p.name.split("-")[0] for p in written] == ["hr", "chat"]
    assert sorted(p.name for p in out.glob("hr-*.db")) == ["hr-20261224T010000Z.db", "hr-20261224T020000Z.db"]
    with sqlite3.connect(out / "hr-20261224T020000Z.db") as copy:
        assert copy.execute("SELECT count(*) FROM employees").fetchone()[0] == len(DEMO_EMPLOYEES)
    copy.close()


def test_backup_skips_databases_that_are_not_files(settings):
    assert sqlite_path("sqlite://") is None and sqlite_path("sqlite:///:memory:") is None
    assert backup(settings) == []
