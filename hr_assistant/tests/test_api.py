import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from hr_assistant.api import create_app
from hr_assistant.db import DEMO_PASSWORD, Employee

from .conftest import TODAY

BODY = {"employee_id": "E101", "start_date": "2026-12-14", "days": 3, "reason": "Family visit"}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def app(settings, fake_llm, clock):
    application = create_app(settings, llm_client=fake_llm, today=lambda: TODAY, clock=clock)
    yield application
    application.state.components.engine.dispose()


@pytest.fixture
def client_for(app):
    """Return a signed-in TestClient (own cookie jar) and its CSRF header."""
    clients = []

    def make(username=None, password=DEMO_PASSWORD):
        client = TestClient(app)
        clients.append(client)
        if username is None:
            return client, {}
        response = client.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return client, {"X-CSRF-Token": client.cookies.get("hr_csrf")}

    yield make
    for client in clients:
        client.close()


def submit_leave(client, csrf, body=BODY, key="api-key-0001"):
    token = client.post("/leave-requests/preview", json=body, headers=csrf).json()["confirmation_token"]
    return client.post("/leave-requests", json={**body, "confirmation_token": token},
                       headers={**csrf, "Idempotency-Key": key})


# ---------- authentication ----------

def test_cannot_claim_identity_with_a_header(client_for):
    client, _ = client_for()
    response = client.get("/me/balance", headers={"X-Demo-Employee-Id": "E101"})
    assert response.status_code == 401
    assert response.json()["error_code"] == "UNAUTHENTICATED"


def test_login_sets_secure_cookies(client_for):
    client, _ = client_for()
    response = client.post("/auth/login", json={"username": "priya.demo@example.invalid", "password": DEMO_PASSWORD})
    assert response.status_code == 200
    assert response.json()["user"] == {"employee_id": "E101", "name": "Priya (fictional)",
                                       "email": "priya.demo@example.invalid", "role": "employee",
                                       "manager_id": "E201"}
    cookies = response.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith("hr_session="))
    assert "HttpOnly" in session and "SameSite=strict" in session
    assert "token" not in response.json()  # the JWT is never exposed to page scripts
    assert client.get("/auth/me").json()["user"]["employee_id"] == "E101"


@pytest.mark.parametrize("username, password", [("E101", "wrong"), ("E999", DEMO_PASSWORD), ("", "x")])
def test_bad_credentials_get_one_generic_error(client_for, username, password):
    client, _ = client_for()
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code in (401, 422)
    if response.status_code == 401:
        assert response.json() == {"status": "ERROR", "error_code": "INVALID_CREDENTIALS",
                                   "message": "Incorrect employee ID/email or password."}


def test_lockout_after_repeated_failures(client_for, clock):
    client, _ = client_for()
    for _ in range(5):
        client.post("/auth/login", json={"username": "E101", "password": "wrong"})
    locked = client.post("/auth/login", json={"username": "E101", "password": DEMO_PASSWORD})
    assert locked.status_code == 429 and locked.json()["error_code"] == "ACCOUNT_LOCKED"
    clock.now += 301
    assert client.post("/auth/login", json={"username": "E101", "password": DEMO_PASSWORD}).status_code == 200


def test_state_changes_need_csrf_header(client_for):
    client, csrf = client_for("E101")
    response = client.post("/leave-requests/preview", json=BODY)
    assert response.status_code == 403 and response.json()["error_code"] == "CSRF_FAILED"
    bad = client.post("/leave-requests/preview", json=BODY, headers={"X-CSRF-Token": "forged"})
    assert bad.status_code == 403
    assert client.post("/leave-requests/preview", json=BODY, headers=csrf).status_code == 200


def test_session_expires(client_for, clock, app):
    client, _ = client_for("E101")
    clock.now += app.state.components.auth.ttl_s + 1
    response = client.get("/me/balance")
    assert response.status_code == 401 and response.json()["error_code"] == "SESSION_EXPIRED"


def test_forged_and_tampered_tokens_rejected(client_for, clock):
    client, _ = client_for()
    claims = {"sub": "E301", "role": "hr", "iat": int(clock.now), "exp": int(clock.now) + 600}
    forged = jwt.encode(claims, "attacker-chosen-secret-of-32-bytes!!", algorithm="HS256")
    unsigned = jwt.encode(claims, None, algorithm="none")
    for token in (forged, unsigned, "not-a-jwt"):
        response = client.get("/me/balance", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401, token


def test_bearer_token_for_api_clients(client_for):
    client, _ = client_for()
    token = client.post("/auth/token", json={"username": "E101", "password": DEMO_PASSWORD}).json()["access_token"]
    auth = {"Authorization": f"Bearer {token}"}
    assert client.get("/me/balance", headers=auth).json()["leave_balance"] == 12
    assert client.post("/leave-requests/preview", json=BODY, headers=auth).status_code == 200  # no CSRF needed


def test_logout(client_for):
    client, csrf = client_for("E101")
    assert client.post("/auth/logout", headers=csrf).status_code == 200
    assert client.get("/auth/me").status_code == 401


def test_role_change_applies_to_existing_sessions(client_for, app):
    client, _ = client_for("E201")
    assert client.get("/leave-requests?scope=team").status_code == 200
    with app.state.components.service._tx() as s:
        s.execute(update(Employee).where(Employee.id == "E201").values(role="employee"))
    assert client.get("/leave-requests?scope=team").status_code == 403


# ---------- employee flows ----------

def test_full_leave_flow_and_duplicate(client_for):
    client, csrf = client_for("E101")
    first = submit_leave(client, csrf)
    assert first.status_code == 201 and first.json()["remaining_balance"] == 9
    replay = client.post("/leave-requests", json=BODY, headers={**csrf, "Idempotency-Key": "api-key-0001"})
    assert replay.status_code == 200 and replay.json()["idempotent_replay"] is True
    other = {**BODY, "start_date": "2027-01-04"}
    token = client.post("/leave-requests/preview", json=other, headers=csrf).json()["confirmation_token"]
    conflict = client.post("/leave-requests", json={**other, "confirmation_token": token},
                           headers={**csrf, "Idempotency-Key": "api-key-0001"})
    assert conflict.status_code == 409 and conflict.json()["error_code"] == "IDEMPOTENCY_CONFLICT"
    assert client.get("/me/balance").json()["leave_balance"] == 9


def test_cannot_request_or_view_for_others(client_for):
    client, csrf = client_for("E101")
    assert client.post("/leave-requests/preview", json={**BODY, "employee_id": "E103"}, headers=csrf).status_code == 403
    assert client.get("/employees/E103/leave-balance").status_code == 403
    assert client.get("/employees").status_code == 403
    assert client.get("/leave-requests?scope=team").status_code == 403


def test_submit_without_confirmation_or_key(client_for):
    client, csrf = client_for("E101")
    no_token = client.post("/leave-requests", json=BODY, headers={**csrf, "Idempotency-Key": "api-key-0002"})
    assert no_token.status_code == 428
    token = client.post("/leave-requests/preview", json=BODY, headers=csrf).json()["confirmation_token"]
    no_key = client.post("/leave-requests", json={**BODY, "confirmation_token": token}, headers=csrf)
    assert no_key.status_code == 400 and no_key.json()["error_code"] == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.parametrize("change", [{"days": 0}, {"days": "two"}, {"start_date": "tomorrow"},
                                    {"reason": ""}, {"employee_id": "101"}, {"extra": 1}])
def test_invalid_body_returns_422(client_for, change):
    client, csrf = client_for("E101")
    assert client.post("/leave-requests/preview", json={**BODY, **change}, headers=csrf).status_code == 422


def test_insufficient_balance(client_for):
    client, csrf = client_for("E102")
    response = client.post("/leave-requests/preview", json={**BODY, "employee_id": "E102"}, headers=csrf)
    assert response.status_code == 422 and response.json()["error_code"] == "INSUFFICIENT_BALANCE"


def test_cancel_returns_days(client_for):
    client, csrf = client_for("E101")
    request_id = submit_leave(client, csrf).json()["request_id"]
    cancelled = client.post(f"/leave-requests/{request_id}/cancel", headers=csrf)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert client.get("/me/balance").json()["leave_balance"] == 12
    again = client.post(f"/leave-requests/{request_id}/cancel", headers=csrf)
    assert again.status_code == 409


# ---------- manager & HR ----------

def test_manager_approves_direct_report(client_for):
    employee, e_csrf = client_for("E101")
    request_id = submit_leave(employee, e_csrf).json()["request_id"]
    manager, m_csrf = client_for("E201")
    team = manager.get("/leave-requests?scope=team").json()
    assert [(r["request_id"], r["can_decide"]) for r in team] == [(request_id, True)]
    approved = manager.post(f"/leave-requests/{request_id}/approve", json={"note": "Enjoy!"}, headers=m_csrf)
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    mine = employee.get("/leave-requests").json()[0]
    assert (mine["status"], mine["decided_by"], mine["decision_note"]) == ("approved", "E201", "Enjoy!")
    again = manager.post(f"/leave-requests/{request_id}/reject", json={}, headers=m_csrf)
    assert again.status_code == 409


def test_reject_returns_days(client_for):
    employee, e_csrf = client_for("E101")
    request_id = submit_leave(employee, e_csrf).json()["request_id"]
    manager, m_csrf = client_for("E201")
    assert manager.post(f"/leave-requests/{request_id}/reject", json={"note": "Busy week"},
                        headers=m_csrf).json()["status"] == "rejected"
    assert employee.get("/me/balance").json()["leave_balance"] == 12


def test_manager_scope_is_direct_reports_only(client_for):
    anita, a_csrf = client_for("E103")  # reports to E202, not E201
    body = {**BODY, "employee_id": "E103", "days": 1}
    request_id = submit_leave(anita, a_csrf, body).json()["request_id"]
    meera, m_csrf = client_for("E201")
    assert meera.get("/leave-requests?scope=team").json() == []
    assert meera.post(f"/leave-requests/{request_id}/approve", json={}, headers=m_csrf).status_code == 404
    assert meera.get("/employees/E103/leave-balance").status_code == 403
    assert {e["employee_id"] for e in meera.get("/employees").json()} == {"E101", "E102"}
    assert meera.get("/employees/E101/leave-balance").json()["leave_balance"] == 12


def test_employee_cannot_approve(client_for):
    employee, e_csrf = client_for("E101")
    request_id = submit_leave(employee, e_csrf).json()["request_id"]
    response = employee.post(f"/leave-requests/{request_id}/approve", json={}, headers=e_csrf)
    assert response.status_code == 403


def test_nobody_approves_their_own_request(client_for):
    meera, m_csrf = client_for("E201")
    body = {**BODY, "employee_id": "E201"}
    request_id = submit_leave(meera, m_csrf, body).json()["request_id"]
    assert meera.post(f"/leave-requests/{request_id}/approve", json={}, headers=m_csrf).status_code == 403
    hr, h_csrf = client_for("E301")
    assert hr.post(f"/leave-requests/{request_id}/approve", json={}, headers=h_csrf).json()["status"] == "approved"


def test_hr_sees_everyone(client_for):
    hr, _ = client_for("E301")
    assert len(hr.get("/employees").json()) == 6
    assert hr.get("/employees/E103/leave-balance").json()["leave_balance"] == 5
    assert hr.get("/employees/E999/leave-balance").status_code == 404


# ---------- assistant & pages ----------

def test_policy_endpoint_requires_login_and_handles_model_failure(client_for, fake_llm):
    anonymous, _ = client_for()
    assert anonymous.post("/policy/ask", json={"question": "Carry over?"}).status_code == 401
    client, csrf = client_for("E101")
    fake_llm.rag = ConnectionError("offline")
    response = client.post("/policy/ask", json={"question": "Can I carry over unused leave?"}, headers=csrf)
    assert response.status_code == 200 and response.json()["status"] == "model_unavailable"


def test_chat_endpoints(client_for, fake_llm):
    fake_llm.router = {"intent": "request_leave", "date_text": "Dec 21", "days": 1, "reason": "Trip"}
    client, csrf = client_for("E101")
    reply = client.post("/chat", json={"session_id": "chat-session-1", "message": "1 day off Dec 21 for a trip"},
                        headers=csrf)
    assert reply.json()["status"] == "awaiting_confirmation"
    assert client.post("/chat/confirm", json={"session_id": "chat-session-1"}, headers=csrf).json()["status"] == "submitted"
    other, o_csrf = client_for("E103")
    assert other.post("/chat/confirm", json={"session_id": "chat-session-1"}, headers=o_csrf).status_code == 403


def test_web_app_served_with_security_headers(client_for):
    client, _ = client_for()
    page = client.get("/")
    assert page.status_code == 200 and "<div id=\"app\"" in page.text
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/fonts/inter-latin-wght.woff2").status_code == 200


def test_demo_accounts_can_be_disabled(settings, fake_llm):
    app = create_app(settings, llm_client=fake_llm, show_demo_accounts=False)
    with TestClient(app) as client:
        assert client.get("/auth/demo-accounts").status_code == 404
    app.state.components.engine.dispose()
