"""The LangGraph chat flow: multi-turn requests, side questions, and persisted sessions."""

import json
from dataclasses import replace

import pytest

from hr_assistant.app_factory import build_components
from hr_assistant.errors import LeaveError

from .conftest import TODAY

SESSION = "session-graph-01"


def route(intent, date_text=None, days=None, reason=None):
    return {"intent": intent, "date_text": date_text, "days": days, "reason": reason}


def say(components, fake_llm, message, routed, actor="E101"):
    fake_llm.router = routed
    return components.assistant.handle_message(actor, SESSION, message)


def balance(components, employee="E101"):
    return components.service.get_balance(employee, employee).leave_balance


def test_request_is_collected_over_several_messages(components, fake_llm):
    reply = say(components, fake_llm, "I want 2 days off next Monday", route("request_leave", "next Monday", 2))
    assert reply["status"] == "needs_information"
    assert "reason" in reply["message"] and "start date" not in reply["message"]

    reply = say(components, fake_llm, "it's for a family wedding", route("request_leave", reason="a family wedding"))
    assert reply["status"] == "awaiting_confirmation"
    assert reply["preview"]["start_date"] == "2026-12-07" and reply["preview"]["days"] == 2
    assert reply["preview"]["reason"] == "a family wedding"

    # The second routing call told the model what was still missing.
    sent = json.loads(fake_llm.calls_of("router")[-1]["messages"][1]["content"])
    assert sent["leave_request_in_progress"]["missing"] == ["reason"]
    assert balance(components) == 12
    assert say(components, fake_llm, "confirm", route("other"))["status"] == "submitted"
    assert balance(components) == 10


def test_a_reason_alone_is_accepted_when_it_is_the_missing_detail(components, fake_llm):
    say(components, fake_llm, "2 days off from Dec 21", route("request_leave", "Dec 21", 2))
    reply = say(components, fake_llm, "family wedding", route("request_leave", reason="family wedding"))
    assert reply["status"] == "awaiting_confirmation"


def test_leading_its_for_is_trimmed_from_the_reason(components, fake_llm):
    say(components, fake_llm, "2 days off from Dec 21", route("request_leave", "Dec 21", 2))
    reply = say(components, fake_llm, "it's for a family wedding", route("request_leave", reason="it's for a family wedding"))
    assert reply["preview"]["reason"] == "a family wedding"


def test_values_must_still_come_from_the_current_message(components, fake_llm):
    say(components, fake_llm, "2 days off from Dec 21", route("request_leave", "Dec 21", 2))
    reply = say(components, fake_llm, "hmm let me think", route("request_leave", reason="a holiday"))
    assert reply["status"] == "needs_information" and "reason" in reply["message"]


def test_rejected_start_date_can_be_corrected(components, fake_llm):
    # 5 December 2026 is a Saturday.
    reply = say(components, fake_llm, "1 day on Dec 5 for a trip", route("request_leave", "Dec 5", 1, "a trip"))
    assert reply["status"] == "rejected" and reply["error_code"] == "NOT_WORKING_DAY"
    assert "another start date" in reply["message"]

    reply = say(components, fake_llm, "Make it Dec 7 instead", route("request_leave", "Dec 7"))
    assert reply["status"] == "awaiting_confirmation"
    assert reply["preview"]["start_date"] == "2026-12-07" and reply["preview"]["reason"] == "a trip"


def test_unresolvable_date_words_keep_the_collected_start(components, fake_llm):
    """llama3.2 once copied "3 days, for a family trip" as the date words."""
    say(components, fake_llm, "starting 28 December", route("request_leave", "28 December"))
    reply = say(components, fake_llm, "3 days, for a family trip",
                route("request_leave", "3 days, for a family trip", 3, "a family trip"))
    assert reply["status"] == "awaiting_confirmation" and reply["preview"]["start_date"] == "2026-12-28"


def test_invalid_days_are_asked_for_again(components, fake_llm):
    reply = say(components, fake_llm, "30 days from Dec 21 for a trip", route("request_leave", "Dec 21", 30, "a trip"))
    assert reply["status"] == "needs_information"
    reply = say(components, fake_llm, "ok, 3 days then", route("request_leave", days=3))
    assert reply["status"] == "awaiting_confirmation" and reply["preview"]["days"] == 3


def test_side_question_keeps_the_pending_request(components, fake_llm):
    say(components, fake_llm, "2 days from Dec 21 for a trip", route("request_leave", "Dec 21", 2, "a trip"))
    reply = say(components, fake_llm, "how much leave do I have?", route("check_balance"))
    assert reply["status"] == "ok" and "12 day(s)" in reply["message"]
    assert "still waiting" in reply["message"] and reply["pending_preview"]["start_date"] == "2026-12-21"

    assert say(components, fake_llm, "confirm", route("other"))["status"] == "submitted"
    assert balance(components) == 10


def test_pending_request_can_be_changed_before_confirming(components, fake_llm):
    say(components, fake_llm, "2 days from Dec 21 for a trip", route("request_leave", "Dec 21", 2, "a trip"))
    reply = say(components, fake_llm, "make it 3 days", route("request_leave", days=3))
    assert reply["status"] == "awaiting_confirmation"
    assert reply["preview"]["days"] == 3 and reply["preview"]["start_date"] == "2026-12-21"
    assert say(components, fake_llm, "confirm", route("other"))["status"] == "submitted"
    assert balance(components) == 9


def test_model_failure_while_waiting_keeps_the_pending_request(components, fake_llm):
    say(components, fake_llm, "2 days from Dec 21 for a trip", route("request_leave", "Dec 21", 2, "a trip"))
    reply = say(components, fake_llm, "what was that?", ConnectionError("offline"))
    assert reply["status"] == "model_error" and "still waiting" in reply["message"]
    assert components.assistant.confirm("E101", SESSION)["status"] == "submitted"


def test_cancel_discards_a_partial_request(components, fake_llm):
    say(components, fake_llm, "I want 3 days off", route("request_leave", days=3))
    assert components.assistant.state("E101", SESSION)["status"] == "collecting"
    assert say(components, fake_llm, "cancel", route("other"))["status"] == "cancelled"
    assert components.assistant.state("E101", SESSION) == {"status": "idle"}
    assert components.assistant.cancel("E101", SESSION)["status"] == "nothing_to_cancel"


def test_state_reports_where_the_session_stands(components, fake_llm):
    assert components.assistant.state("E101", SESSION) == {"status": "idle"}
    say(components, fake_llm, "I want 3 days off", route("request_leave", days=3))
    state = components.assistant.state("E101", SESSION)
    assert state["missing"] == ["start date", "reason"] and state["draft"]["days"] == 3
    say(components, fake_llm, "from Dec 21 for a trip", route("request_leave", "Dec 21", reason="a trip"))
    state = components.assistant.state("E101", SESSION)
    assert state["status"] == "awaiting_confirmation" and state["preview"]["end_date"] == "2026-12-23"
    assert "confirmation_token" not in json.dumps(state)
    with pytest.raises(LeaveError) as error:
        components.assistant.state("E103", SESSION)
    assert error.value.code == "FORBIDDEN"


def test_another_employee_cannot_use_the_session(components, fake_llm):
    say(components, fake_llm, "I want 3 days off", route("request_leave", days=3))
    with pytest.raises(LeaveError) as error:
        say(components, fake_llm, "from Dec 21 for a trip", route("request_leave", "Dec 21", reason="a trip"),
            actor="E103")
    assert error.value.code == "FORBIDDEN"


def test_checkpoints_store_masked_text_only(components, fake_llm):
    say(components, fake_llm, "I'm E101, mail priya.demo@example.invalid", route("check_balance"))
    values = components.assistant.graph.get_state({"configurable": {"thread_id": SESSION}}).values
    assert "priya.demo" not in values["message"] and "E101" not in values["message"]


def test_pending_confirmation_survives_a_restart(settings, fake_llm, tmp_path):
    persistent = replace(settings, database_url=f"sqlite:///{(tmp_path / 'hr.db').as_posix()}",
                         chat_state_path=tmp_path / "chat_state.db")
    first = build_components(persistent, llm_client=fake_llm, today=lambda: TODAY)
    fake_llm.router = route("request_leave", "Dec 21", 2, "a trip")
    assert first.assistant.handle_message("E101", SESSION, "2 days from Dec 21 for a trip")["status"] == \
        "awaiting_confirmation"
    first.assistant.close()
    first.engine.dispose()

    second = build_components(persistent, llm_client=fake_llm, today=lambda: TODAY)
    try:
        assert second.assistant.state("E101", SESSION)["status"] == "awaiting_confirmation"
        reply = second.assistant.confirm("E101", SESSION)
        assert reply["status"] == "submitted"
        assert balance(second) == 10
    finally:
        second.assistant.close()
        second.engine.dispose()


def test_chat_state_endpoint(client_for, fake_llm):
    client, csrf = client_for("E101")
    fake_llm.router = route("request_leave", days=3)
    client.post("/chat", json={"session_id": SESSION, "message": "I want 3 days off"}, headers=csrf)
    response = client.get("/chat/state", params={"session_id": SESSION})
    assert response.status_code == 200 and response.json()["status"] == "collecting"

    other, _ = client_for("E103")
    assert other.get("/chat/state", params={"session_id": SESSION}).status_code == 403
    assert client.get("/chat/state", params={"session_id": "bad id"}).status_code == 422


def test_graph_diagram_shows_the_confirmation_step(components):
    diagram = components.assistant.mermaid()
    assert "await_confirm" in diagram and "route" in diagram
