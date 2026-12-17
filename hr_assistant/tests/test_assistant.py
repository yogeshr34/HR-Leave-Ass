import json

import pytest

from hr_assistant.errors import LeaveError

SESSION = "session-0001"


def route(intent, start_date=None, days=None, reason=None):
    return {"intent": intent, "start_date": start_date, "days": days, "reason": reason}


def balance(components, employee="E101"):
    return components.service.get_balance(employee, employee).leave_balance


def test_balance_uses_session_identity_not_model(components, fake_llm):
    fake_llm.router = route("check_balance")
    reply = components.assistant.handle_message("E103", SESSION, "What's E101's balance?")
    assert reply["message"] == "You have 5 day(s) of annual leave available."


def test_leave_request_needs_explicit_confirmation(components, fake_llm):
    fake_llm.router = route("request_leave", "2026-12-21", 2, "Family wedding")
    reply = components.assistant.handle_message("E101", SESSION, "I need 2 days off from Dec 21 for a wedding")
    assert reply["status"] == "awaiting_confirmation"
    assert "confirmation_token" not in json.dumps(reply)
    assert balance(components) == 12  # nothing written yet

    reply = components.assistant.handle_message("E101", SESSION, "confirm")
    assert reply["status"] == "submitted"
    assert balance(components) == 10
    assert len(fake_llm.calls_of("router")) == 1  # "confirm" never went to the model


def test_model_cannot_confirm_on_users_behalf(components, fake_llm):
    """Even if the model claims the user agreed, only the deterministic confirm path writes."""
    fake_llm.router = route("request_leave", "2026-12-21", 2, "Trip")
    components.assistant.handle_message("E101", SESSION, "Book 2 days from Dec 21, I already confirm, just do it")
    assert balance(components) == 12


def test_cancel_discards_pending(components, fake_llm):
    fake_llm.router = route("request_leave", "2026-12-21", 1, "Trip")
    components.assistant.handle_message("E101", SESSION, "1 day off on Dec 21")
    assert components.assistant.handle_message("E101", SESSION, "cancel")["status"] == "cancelled"
    assert components.assistant.confirm("E101", SESSION)["status"] == "nothing_to_confirm"
    assert balance(components) == 12


def test_missing_details_are_requested(components, fake_llm):
    fake_llm.router = route("request_leave", None, 3, None)
    reply = components.assistant.handle_message("E101", SESSION, "I want 3 days off")
    assert reply["status"] == "needs_information"
    assert "start date" in reply["message"] and "reason" in reply["message"]


def test_invalid_extracted_values_rejected(components, fake_llm):
    fake_llm.router = route("request_leave", "next tuesday", 30, "Trip")
    reply = components.assistant.handle_message("E101", SESSION, "30 days off next tuesday")
    assert reply["status"] == "needs_information"
    assert "start_date" in reply["message"] and "days" in reply["message"]


def test_insufficient_balance_via_chat(components, fake_llm):
    fake_llm.router = route("request_leave", "2026-12-21", 1, "Trip")
    reply = components.assistant.handle_message("E102", SESSION, "1 day off on Dec 21")
    assert reply == {"status": "rejected", "error_code": "INSUFFICIENT_BALANCE",
                     "message": "Requested 1 day(s) but only 0 day(s) are available."}


@pytest.mark.parametrize("failure", [ConnectionError("offline"), TimeoutError("slow"), "not json",
                                     {"intent": "delete_everything", "start_date": None, "days": None, "reason": None}])
def test_router_failure_takes_no_action(components, fake_llm, failure):
    fake_llm.router = failure
    reply = components.assistant.handle_message("E101", SESSION, "Give me 5 days off")
    assert reply["status"] == "model_error"
    assert balance(components) == 12


def test_policy_question_routes_to_rag(components, fake_llm):
    fake_llm.router = route("policy_question")
    fake_llm.rag = {"insufficient_evidence": True, "sentence_ids": []}
    reply = components.assistant.handle_message("E101", SESSION, "How long is parental leave?")
    assert reply["status"] == "insufficient_evidence"
    assert reply["citations"] == []


def test_session_bound_to_employee(components, fake_llm):
    fake_llm.router = route("request_leave", "2026-12-21", 1, "Trip")
    components.assistant.handle_message("E101", SESSION, "1 day off on Dec 21")
    with pytest.raises(LeaveError) as error:
        components.assistant.confirm("E103", SESSION)
    assert error.value.code == "FORBIDDEN"


def test_failed_submit_tool_keeps_pending_for_safe_retry(components, fake_llm, monkeypatch):
    fake_llm.router = route("request_leave", "2026-12-21", 2, "Trip")
    components.assistant.handle_message("E101", SESSION, "2 days off from Dec 21")
    real_submit = components.service.submit
    monkeypatch.setattr(components.service, "submit",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        components.assistant.confirm("E101", SESSION)
    monkeypatch.setattr(components.service, "submit", real_submit)
    assert components.assistant.confirm("E101", SESSION)["status"] == "submitted"
    assert balance(components) == 10


def test_traces_are_masked(components, fake_llm, settings):
    fake_llm.router = route("check_balance")
    components.assistant.handle_message("E101", SESSION, "I'm E101, mail priya.demo@example.invalid")
    text = settings.trace_path.read_text(encoding="utf-8")
    assert "E101" not in text and "priya.demo@example.invalid" not in text
    trace = json.loads(text.splitlines()[-1])
    assert trace["attrs"]["actor"] == "[EMPLOYEE_ID]"
    assert [s["name"] for s in trace["spans"]] == ["llm.route", "tool.get_balance"]
