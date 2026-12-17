import pytest
from fastapi.testclient import TestClient

from hr_assistant.api import create_app

from .conftest import TODAY

E101 = {"X-Demo-Employee-Id": "E101"}
BODY = {"employee_id": "E101", "start_date": "2026-12-14", "days": 3, "reason": "Family visit"}


@pytest.fixture
def client(settings, fake_llm):
    app = create_app(settings, llm_client=fake_llm, today=lambda: TODAY)
    with TestClient(app) as test_client:
        yield test_client
    app.state.components.engine.dispose()


def preview_and_submit(client, body=BODY, key="api-key-0001"):
    token = client.post("/leave-requests/preview", json=body, headers=E101).json()["confirmation_token"]
    return client.post("/leave-requests", json={**body, "confirmation_token": token},
                       headers={**E101, "Idempotency-Key": key})


def test_balance_endpoint(client):
    response = client.get("/employees/E101/leave-balance", headers=E101)
    assert response.status_code == 200
    assert response.json()["leave_balance"] == 12


def test_identity_header_required_and_enforced(client):
    assert client.get("/employees/E101/leave-balance").status_code == 422
    response = client.get("/employees/E103/leave-balance", headers=E101)
    assert response.status_code == 403
    assert response.json()["error_code"] == "FORBIDDEN"


def test_full_leave_flow_and_duplicate(client):
    first = preview_and_submit(client)
    assert first.status_code == 201
    assert first.json()["remaining_balance"] == 9
    token = client.post("/leave-requests/preview", json={**BODY, "start_date": "2027-01-04"},
                        headers=E101).json()["confirmation_token"]
    # Same key, same body: replayed, 200, no second deduction.
    replay = client.post("/leave-requests", json=BODY, headers={**E101, "Idempotency-Key": "api-key-0001"})
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    # Same key, different body: conflict.
    conflict = client.post("/leave-requests", json={**BODY, "start_date": "2027-01-04", "confirmation_token": token},
                           headers={**E101, "Idempotency-Key": "api-key-0001"})
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "IDEMPOTENCY_CONFLICT"
    assert client.get("/employees/E101/leave-balance", headers=E101).json()["leave_balance"] == 9


def test_submit_without_confirmation(client):
    response = client.post("/leave-requests", json=BODY, headers={**E101, "Idempotency-Key": "api-key-0002"})
    assert response.status_code == 428
    assert response.json()["error_code"] == "CONFIRMATION_REQUIRED"


def test_submit_without_idempotency_key(client):
    token = client.post("/leave-requests/preview", json=BODY, headers=E101).json()["confirmation_token"]
    response = client.post("/leave-requests", json={**BODY, "confirmation_token": token}, headers=E101)
    assert response.status_code == 400
    assert response.json()["error_code"] == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.parametrize("change", [{"days": 0}, {"days": "two"}, {"start_date": "tomorrow"},
                                    {"reason": ""}, {"employee_id": "101"}, {"extra": 1}])
def test_invalid_body_returns_422(client, change):
    response = client.post("/leave-requests/preview", json={**BODY, **change}, headers=E101)
    assert response.status_code == 422


def test_insufficient_balance(client):
    response = client.post("/leave-requests/preview", json={**BODY, "employee_id": "E102"},
                           headers={"X-Demo-Employee-Id": "E102"})
    assert response.status_code == 422
    assert response.json()["error_code"] == "INSUFFICIENT_BALANCE"


def test_policy_endpoint_handles_model_failure(client, fake_llm):
    fake_llm.rag = ConnectionError("offline")
    response = client.post("/policy/ask", json={"question": "Can I carry over unused leave?"})
    assert response.status_code == 200
    assert response.json()["status"] == "model_unavailable"


def test_chat_endpoints(client, fake_llm):
    fake_llm.router = {"intent": "request_leave", "date_text": "Dec 21", "days": 1, "reason": "Trip"}
    reply = client.post("/chat", json={"session_id": "chat-session-1", "message": "1 day off Dec 21 for a trip"},
                        headers=E101)
    assert reply.json()["status"] == "awaiting_confirmation"
    confirmed = client.post("/chat/confirm", json={"session_id": "chat-session-1"}, headers=E101)
    assert confirmed.json()["status"] == "submitted"
    other = client.post("/chat/confirm", json={"session_id": "chat-session-1"}, headers={"X-Demo-Employee-Id": "E103"})
    assert other.status_code == 403
