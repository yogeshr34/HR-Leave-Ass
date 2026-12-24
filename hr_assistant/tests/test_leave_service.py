import threading
from datetime import date, timedelta  # TODAY (conftest) is Tuesday 1 December 2026

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from hr_assistant.app_factory import build_components
from hr_assistant.confirmation import ConfirmationSigner
from hr_assistant.db import AuditEvent, LeaveRequest
from hr_assistant.errors import LeaveError
from hr_assistant.schemas import LeaveRequestIn

from .conftest import TODAY


def req(employee_id="E101", start=TODAY + timedelta(days=10), days=2, reason="Family visit"):
    return LeaveRequestIn(employee_id=employee_id, start_date=start, days=days, reason=reason)


def submit(service, request, key="key-00000001", actor="E101"):
    token = service.preview(actor, request).confirmation_token
    return service.submit(actor, request, token, key)


def count_requests(components):
    with components.service._tx() as s:
        return s.scalar(select(func.count()).select_from(LeaveRequest))


# ---------- normal requests ----------

def test_balance_lookup(components):
    balance = components.service.get_balance("E101", "e101")
    assert (balance.employee_id, balance.leave_balance) == ("E101", 12)
    assert "fictional" in balance.data_notice


def test_preview_does_not_write(components):
    # TODAY + 10 is Friday 11 December: 3 working days are Fri, Mon, and Tue.
    preview = components.service.preview("E101", req(days=3))
    assert (preview.balance_before, preview.balance_after) == (12, 9)
    assert (preview.start_date, preview.end_date) == (date(2026, 12, 11), date(2026, 12, 15))
    assert [(d.date, d.label) for d in preview.non_working_days] == [
        (date(2026, 12, 12), "Weekend"), (date(2026, 12, 13), "Weekend")]
    assert "not counting 2 weekend day(s)" in preview.message
    assert components.service.get_balance("E101", "E101").leave_balance == 12
    assert count_requests(components) == 0


def test_confirmed_submission_deducts_once(components):
    result = submit(components.service, req(days=3))
    assert result.idempotent_replay is False
    assert result.remaining_balance == 9
    assert components.service.get_balance("E101", "E101").leave_balance == 9


# ---------- invalid inputs (Pydantic) ----------

@pytest.mark.parametrize("field, value", [
    ("employee_id", "X101"), ("employee_id", "E1"), ("employee_id", ""),
    ("start_date", "2026-13-01"), ("start_date", "12/10/2026"), ("start_date", 1765000000),
    ("start_date", "2026-12-10T09:00:00"),
    ("days", 0), ("days", -1), ("days", 11), ("days", 2.5), ("days", "3"), ("days", True),
    ("reason", ""), ("reason", "   "), ("reason", "ok"), ("reason", "x" * 201), ("reason", "bad\x00text"),
])
def test_invalid_inputs_rejected(field, value):
    data = {"employee_id": "E101", "start_date": "2026-12-10", "days": 2, "reason": "Family visit"}
    data[field] = value
    with pytest.raises(ValidationError):
        LeaveRequestIn(**data)


def test_extra_fields_rejected():
    with pytest.raises(ValidationError):
        LeaveRequestIn(employee_id="E101", start_date="2026-12-10", days=1, reason="Trip", approved=True)


def test_reason_whitespace_normalized():
    assert LeaveRequestIn(employee_id=" e101 ", start_date="2026-12-10", days=1,
                          reason="  Family   visit ").reason == "Family visit"


# ---------- business rules ----------

def test_insufficient_balance(components):
    with pytest.raises(LeaveError) as error:
        components.service.preview("E102", req("E102", days=1))
    assert error.value.code == "INSUFFICIENT_BALANCE"
    with pytest.raises(LeaveError) as error:
        components.service.preview("E103", req("E103", days=6))
    assert error.value.code == "INSUFFICIENT_BALANCE"


def test_past_and_far_future_dates(components):
    with pytest.raises(LeaveError) as error:
        components.service.preview("E101", req(start=TODAY - timedelta(days=1)))
    assert error.value.code == "DATE_IN_PAST"
    with pytest.raises(LeaveError) as error:
        components.service.preview("E101", req(start=TODAY + timedelta(days=366)))
    assert error.value.code == "DATE_TOO_FAR_AHEAD"
    components.service.preview("E101", req(start=TODAY))  # today itself is allowed


def test_overlapping_request_rejected(components):
    submit(components.service, req(start=date(2026, 12, 11), days=3))  # Fri 11 to Tue 15 December
    with pytest.raises(LeaveError) as error:
        components.service.preview("E101", req(start=date(2026, 12, 14), days=1, reason="Other"))
    assert error.value.code == "OVERLAPPING_REQUEST"
    with pytest.raises(LeaveError) as error:  # ends inside the first request
        components.service.preview("E101", req(start=date(2026, 12, 10), days=2, reason="Other"))
    assert error.value.code == "OVERLAPPING_REQUEST"
    components.service.preview("E101", req(start=date(2026, 12, 16), days=1))  # adjacent is fine


# ---------- authorization ----------

def test_cannot_act_for_another_employee(components):
    for call in (lambda: components.service.get_balance("E101", "E103"),
                 lambda: components.service.preview("E101", req("E103"))):
        with pytest.raises(LeaveError) as error:
            call()
        assert error.value.code == "FORBIDDEN"
    # Unknown targets also get FORBIDDEN, so IDs cannot be probed.
    with pytest.raises(LeaveError) as error:
        components.service.get_balance("E101", "E999")
    assert error.value.code == "FORBIDDEN"


def test_unknown_actor(components):
    with pytest.raises(LeaveError) as error:
        components.service.get_balance("E999", "E999")
    assert error.value.code == "UNAUTHENTICATED"


# ---------- confirmation ----------

def test_submit_without_confirmation_rejected(components):
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", req(), None, "key-00000001")
    assert error.value.code == "CONFIRMATION_REQUIRED"
    assert components.service.get_balance("E101", "E101").leave_balance == 12


def test_token_bound_to_previewed_details(components):
    token = components.service.preview("E101", req(days=1)).confirmation_token
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", req(days=5), token, "key-00000001")
    assert error.value.code == "CONFIRMATION_INVALID"
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", req(days=1), "v1.123.forged", "key-00000001")
    assert error.value.code == "CONFIRMATION_INVALID"
    assert count_requests(components) == 0


def test_expired_token_rejected():
    clock = {"now": 1000.0}
    signer = ConfirmationSigner("s", ttl_s=60, now=lambda: clock["now"])
    token, _ = signer.issue(req())
    clock["now"] += 61
    with pytest.raises(LeaveError) as error:
        signer.verify(token, req())
    assert error.value.code == "CONFIRMATION_EXPIRED"


def test_rules_rechecked_at_submit(components):
    """A valid preview does not bypass rules that changed before submission."""
    first, second = req(days=8, reason="Trip one"), req(start=date(2027, 1, 11), days=8, reason="Trip two")
    token_one = components.service.preview("E101", first).confirmation_token
    token_two = components.service.preview("E101", second).confirmation_token
    components.service.submit("E101", first, token_one, "key-00000001")
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", second, token_two, "key-00000002")
    assert error.value.code == "INSUFFICIENT_BALANCE"
    assert components.service.get_balance("E101", "E101").leave_balance == 4


# ---------- idempotency ----------

def test_duplicate_submission_replays_without_second_deduction(components):
    request = req(days=2)
    token = components.service.preview("E101", request).confirmation_token
    first = components.service.submit("E101", request, token, "key-00000001")
    second = components.service.submit("E101", request, token, "key-00000001")
    assert second.idempotent_replay is True
    assert second.request_id == first.request_id
    assert second.remaining_balance == 10
    assert count_requests(components) == 1


def test_replay_needs_no_fresh_token(components):
    request = req()
    submit(components.service, request)
    assert components.service.submit("E101", request, None, "key-00000001").idempotent_replay


def test_conflicting_reuse_of_idempotency_key(components):
    submit(components.service, req(days=2))
    other = req(start=TODAY + timedelta(days=30), days=1, reason="Different")
    token = components.service.preview("E101", other).confirmation_token
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", other, token, "key-00000001")
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert components.service.get_balance("E101", "E101").leave_balance == 10


@pytest.mark.parametrize("key", [None, "", "short", "has space!", "x" * 129])
def test_invalid_idempotency_key(components, key):
    with pytest.raises(LeaveError) as error:
        components.service.submit("E101", req(), "token", key)
    assert error.value.code == "IDEMPOTENCY_KEY_REQUIRED"


def test_concurrent_duplicates_deduct_once(tmp_path, settings):
    from dataclasses import replace
    file_settings = replace(settings, database_url=f"sqlite:///{(tmp_path / 'c.db').as_posix()}")
    built = build_components(file_settings, llm_client=object(), today=lambda: TODAY)
    request = req(days=2)
    token = built.service.preview("E101", request).confirmation_token
    results, errors = [], []

    def worker():
        try:
            results.append(built.service.submit("E101", request, token, "key-concurrent"))
        except Exception as error:  # pragma: no cover - would fail the assertion below
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    built.engine.dispose()
    assert not errors
    assert sum(not r.idempotent_replay for r in results) == 1
    assert {r.remaining_balance for r in results} == {10}


# ---------- approvals & cancellation ----------

def test_started_leave_cannot_be_cancelled(components):
    record = submit(components.service, req(start=TODAY, days=1))
    with pytest.raises(LeaveError) as error:
        components.service.cancel("E101", record.request_id)
    assert error.value.code == "ALREADY_STARTED"


def test_cannot_cancel_someone_elses_request(components):
    record = submit(components.service, req())
    with pytest.raises(LeaveError) as error:
        components.service.cancel("E201", record.request_id)  # even their manager
    assert error.value.code == "NOT_FOUND"


def test_cancelled_dates_can_be_requested_again(components):
    record = submit(components.service, req(days=2))
    components.service.cancel("E101", record.request_id)
    assert submit(components.service, req(days=2, reason="Rebooked"), key="key-00000002").remaining_balance == 10


def test_short_jwt_secret_refused(settings):
    from dataclasses import replace
    with pytest.raises(ValueError):
        build_components(replace(settings, jwt_secret="too-short"), llm_client=object())


# ---------- audit ----------

def test_audit_events_are_pseudonymized(components):
    submit(components.service, req())
    with pytest.raises(LeaveError):
        components.service.preview("E102", req("E102"))
    with components.service._tx() as s:
        events = s.scalars(select(AuditEvent).order_by(AuditEvent.id)).all()
    assert [(e.event_type, e.outcome) for e in events] == [
        ("leave_request.preview", "success"), ("leave_request.submit", "success"),
        ("leave_request.preview", "rejected")]
    for event in events:
        blob = f"{event.actor} {event.subject} {event.detail}"
        assert "E10" not in blob and "@" not in blob
        assert event.actor.startswith("emp_")
