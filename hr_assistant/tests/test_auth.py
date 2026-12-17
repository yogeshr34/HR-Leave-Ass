"""Server-side sessions, persistent lockout, password changes, and HR resets."""

import dataclasses
import re
import uuid

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from hr_assistant.api import create_app
from hr_assistant.db import DEMO_PASSWORD, AuditEvent, AuthSession, LoginThrottle, make_session_factory

from .conftest import TODAY

NEW_PASSWORD = "correct horse battery staple"
JWT_SECRET = "test-jwt-secret-at-least-32-bytes-long"  # the conftest settings' secret


def rows(app, model):
    with make_session_factory(app.state.components.engine)() as s:
        return s.scalars(select(model)).all()


def bearer(client, username="E101", password=DEMO_PASSWORD):
    response = client.post("/auth/token", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def login(client, username, password):
    return client.post("/auth/login", json={"username": username, "password": password})


def change(client, csrf, current, new):
    return client.post("/auth/password", json={"current_password": current, "new_password": new}, headers=csrf)


# ---------- sessions ----------

def test_sign_out_ends_a_copied_token(client_for):
    client, csrf = client_for("E101")
    copied = client.cookies.get("hr_session")
    assert client.post("/auth/logout", headers=csrf).status_code == 200
    response = client.get("/me/balance", headers={"Authorization": f"Bearer {copied}"})
    assert response.status_code == 401 and response.json()["error_code"] == "SESSION_ENDED"


def test_bearer_token_sign_out(client_for):
    client, _ = client_for()
    auth = bearer(client)
    assert client.post("/auth/logout", headers=auth).status_code == 200
    assert client.get("/me/balance", headers=auth).status_code == 401


def test_sign_out_everywhere(client_for):
    laptop, laptop_csrf = client_for("E101")
    phone, _ = client_for("E101")
    script = bearer(phone)
    colleague, _ = client_for("E102")

    response = laptop.post("/auth/logout-all", headers=laptop_csrf)

    assert response.status_code == 200 and response.json()["sessions_ended"] == 3
    assert laptop.get("/auth/me").status_code == 401
    assert phone.get("/auth/me").status_code == 401
    assert phone.get("/auth/me", headers=script).status_code == 401
    assert colleague.get("/auth/me").status_code == 200


def test_sign_out_everywhere_needs_csrf(client_for):
    client, _ = client_for("E101")
    assert client.post("/auth/logout-all").status_code == 403
    assert client.get("/auth/me").status_code == 200


@pytest.mark.parametrize("claims", [
    {"jti": "0" * 32},  # correctly signed, but the server never issued it
    {},                 # no session ID at all
])
def test_signed_token_without_a_server_session_is_refused(client_for, clock, claims):
    client, _ = client_for()
    token = jwt.encode({"sub": "E301", "role": "hr", "iat": int(clock.now), "exp": int(clock.now) + 600, **claims},
                       JWT_SECRET, algorithm="HS256")
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_token_for_another_employees_session_is_refused(client_for, clock):
    client, _ = client_for()
    real = jwt.decode(bearer(client)["Authorization"][7:], options={"verify_signature": False})
    swapped = jwt.encode({**real, "sub": "E301"}, JWT_SECRET, algorithm="HS256")
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {swapped}"}).status_code == 401


def test_expired_session_rows_are_cleaned_up(client_for, clock, app):
    client, _ = client_for("E101")
    clock.now += app.state.components.auth.ttl_s + 1
    client_for("E102")
    assert [r.employee_id for r in rows(app, AuthSession)] == ["E102"]


# ---------- lockout ----------

def test_lockout_survives_a_restart(settings, fake_llm, clock, tmp_path):
    settings = dataclasses.replace(settings, database_url=f"sqlite:///{(tmp_path / 'hr.db').as_posix()}")
    first = create_app(settings, llm_client=fake_llm, today=lambda: TODAY, clock=clock)
    with TestClient(first) as client:
        for _ in range(5):
            login(client, "E101", "wrong")
    first.state.components.engine.dispose()

    restarted = create_app(settings, llm_client=fake_llm, today=lambda: TODAY, clock=clock)
    with TestClient(restarted) as client:
        assert login(client, "E101", DEMO_PASSWORD).status_code == 429
        clock.now += 301
        assert login(client, "E101", DEMO_PASSWORD).status_code == 200
    restarted.state.components.engine.dispose()


def test_id_and_email_share_one_counter(client_for):
    client, _ = client_for()
    for name in ("E101", "e101", "priya.demo@example.invalid", "PRIYA.DEMO@example.invalid", "E101"):
        assert login(client, name, "wrong").status_code == 401
    assert login(client, "priya.demo@example.invalid", DEMO_PASSWORD).status_code == 429


def test_failures_spread_out_do_not_lock(client_for, clock):
    client, _ = client_for()
    for _ in range(2):
        for _ in range(4):
            login(client, "E101", "wrong")
        clock.now += 301
    assert login(client, "E101", DEMO_PASSWORD).status_code == 200


def test_success_resets_the_counter(client_for):
    client, _ = client_for()
    for _ in range(4):
        login(client, "E101", "wrong")
    assert login(client, "E101", DEMO_PASSWORD).status_code == 200
    for _ in range(4):
        login(client, "E101", "wrong")
    assert login(client, "E101", DEMO_PASSWORD).status_code == 200


def test_typed_usernames_are_never_stored(client_for, app):
    client, _ = client_for()
    typed = "my-real-password-typed-in-the-wrong-box"
    login(client, typed, "x")
    stored = [r.key_hash for r in rows(app, LoginThrottle)]
    stored += [f"{a.actor} {a.subject} {a.detail}" for a in rows(app, AuditEvent)]
    assert stored and not any(typed in s for s in stored)


# ---------- changing your password ----------

def test_change_password(client_for):
    client, csrf = client_for("E101")
    other_device, _ = client_for("E101")

    response = change(client, csrf, DEMO_PASSWORD, NEW_PASSWORD)

    assert response.status_code == 200, response.text
    assert client.get("/me/balance").status_code == 200           # this session continues
    assert other_device.get("/me/balance").status_code == 401     # other sessions end
    assert login(other_device, "E101", DEMO_PASSWORD).status_code == 401
    assert login(other_device, "E101", NEW_PASSWORD).status_code == 200


@pytest.mark.parametrize("new, message", [
    ("short words", "at least 12"),
    (DEMO_PASSWORD, "different from your current"),
    ("DEMO-LEAVE-2026", "demo password"),
    ("my id is e101 ok", "employee ID or email"),
    ("priya.demo rocks!", "employee ID or email"),
    ("aaaabbbbaaaabbbb", "too few characters"),
])
def test_weak_new_passwords_are_refused(client_for, new, message):
    client, csrf = client_for("E101")
    response = change(client, csrf, DEMO_PASSWORD, new)
    assert response.status_code == 400 and response.json()["error_code"] == "WEAK_PASSWORD"
    assert message in response.json()["message"]
    assert login(client, "E101", DEMO_PASSWORD).status_code == 200  # nothing changed


def test_wrong_current_password_counts_towards_lockout(client_for):
    client, csrf = client_for("E101")
    for _ in range(5):
        response = change(client, csrf, "not my password", NEW_PASSWORD)
        assert response.status_code == 400 and response.json()["error_code"] == "WRONG_PASSWORD"
    assert change(client, csrf, DEMO_PASSWORD, NEW_PASSWORD).status_code == 429
    assert login(client, "E101", DEMO_PASSWORD).status_code == 429


def test_change_password_needs_csrf(client_for):
    client, _ = client_for("E101")
    assert change(client, {}, DEMO_PASSWORD, NEW_PASSWORD).status_code == 403


# ---------- HR password reset ----------

def test_hr_reset_forces_a_new_password(client_for):
    hr, hr_csrf = client_for("E301")
    priya, _ = client_for("E101")

    response = hr.post("/employees/E101/reset-password", headers=hr_csrf)

    assert response.status_code == 200, response.text
    temporary = response.json()["temporary_password"]
    assert re.fullmatch(r"[a-z2-9]{4}-[a-z2-9]{4}-[a-z2-9]{4}", temporary)
    assert priya.get("/auth/me").status_code == 401                       # old sessions end
    assert login(priya, "E101", DEMO_PASSWORD).status_code == 401         # old password gone

    signed_in = login(priya, "E101", temporary)
    assert signed_in.json()["user"]["must_change_password"] is True
    csrf = {"X-CSRF-Token": priya.cookies.get("hr_csrf")}
    blocked = priya.get("/me/balance")
    assert blocked.status_code == 403 and blocked.json()["error_code"] == "PASSWORD_CHANGE_REQUIRED"
    assert priya.post("/leave-requests/preview", headers=csrf, json={
        "employee_id": "E101", "start_date": "2026-12-14", "days": 1, "reason": "test"}).status_code == 403
    assert priya.get("/auth/me").status_code == 200

    assert change(priya, csrf, temporary, NEW_PASSWORD).status_code == 200
    assert priya.get("/me/balance").status_code == 200
    assert priya.get("/auth/me").json()["user"]["must_change_password"] is False


def test_temporary_password_also_works_for_api_clients_only_to_change_it(client_for):
    hr, hr_csrf = client_for("E301")
    temporary = hr.post("/employees/E101/reset-password", headers=hr_csrf).json()["temporary_password"]
    client, _ = client_for()
    token = client.post("/auth/token", json={"username": "E101", "password": temporary}).json()
    auth = {"Authorization": f"Bearer {token['access_token']}"}
    assert token["must_change_password"] is True
    assert client.get("/me/balance", headers=auth).status_code == 403
    assert client.post("/auth/password", headers=auth, json={
        "current_password": temporary, "new_password": NEW_PASSWORD}).status_code == 200


@pytest.mark.parametrize("who, target, status, code", [
    ("E101", "E102", 403, "FORBIDDEN"),     # employee
    ("E201", "E101", 403, "FORBIDDEN"),     # manager, even for a direct report
    ("E301", "E301", 400, "OWN_ACCOUNT"),
    ("E301", "E999", 404, "NOT_FOUND"),
])
def test_only_hr_can_reset_other_peoples_passwords(client_for, who, target, status, code):
    client, csrf = client_for(who)
    response = client.post(f"/employees/{target}/reset-password", headers=csrf)
    assert response.status_code == status and response.json()["error_code"] == code


def test_reset_unlocks_the_account(client_for):
    hr, hr_csrf = client_for("E301")
    client, _ = client_for()
    for _ in range(5):
        login(client, "E101", "wrong")
    assert login(client, "E101", DEMO_PASSWORD).status_code == 429
    temporary = hr.post("/employees/E101/reset-password", headers=hr_csrf).json()["temporary_password"]
    assert login(client, "E101", temporary).status_code == 200


def test_reset_needs_csrf(client_for):
    hr, _ = client_for("E301")
    assert hr.post("/employees/E101/reset-password").status_code == 403


# ---------- audit ----------

def test_sign_in_events_are_audited_without_raw_ids(client_for, app):
    client, csrf = client_for()
    login(client, "E101", "wrong")
    login(client, "E101", DEMO_PASSWORD)
    client.post("/auth/logout", headers={"X-CSRF-Token": client.cookies.get("hr_csrf")})
    hr, hr_csrf = client_for("E301")
    hr.post("/employees/E101/reset-password", headers=hr_csrf)

    events = [(a.event_type, a.outcome) for a in rows(app, AuditEvent)]
    assert ("auth.login", "rejected") in events and ("auth.login", "success") in events
    assert ("auth.logout", "success") in events and ("auth.password_reset", "success") in events
    for a in rows(app, AuditEvent):
        text = f"{a.actor} {a.subject} {a.detail}"
        assert "E101" not in text and "E301" not in text and "@" not in text
        assert DEMO_PASSWORD not in text


def test_unknown_session_id_formats_do_not_crash(client_for, clock):
    client, _ = client_for()
    for jti in (uuid.uuid4().hex, "x" * 500, 123):
        token = jwt.encode({"sub": "E101", "iat": int(clock.now), "exp": int(clock.now) + 60, "jti": jti},
                           JWT_SECRET, algorithm="HS256")
        assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
