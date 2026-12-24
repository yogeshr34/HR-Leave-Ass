"""Working-day leave, the leave ledger, year-end carry-over, and the holiday calendar.

TODAY (conftest) is Tuesday 1 December 2026. The demo calendar has Christmas Day
on Friday 25 December 2026 and New Year's Day on Friday 1 January 2027.
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from hr_assistant.api import create_app
from hr_assistant.app_factory import build_components
from hr_assistant.db import DEMO_PASSWORD, AuditEvent
from hr_assistant.errors import LeaveError
from hr_assistant.schemas import HolidayIn, LeaveRequestIn

from .conftest import TODAY

_keys = iter(range(1, 10_000))


def req(start, days, employee_id="E101", reason="Family visit"):
    return LeaveRequestIn(employee_id=employee_id, start_date=start, days=days, reason=reason)


def book(service, start, days, actor="E101"):
    request = req(start, days, actor)
    token = service.preview(actor, request).confirmation_token
    return service.submit(actor, request, token, f"key-{next(_keys):08d}")


def error_of(call):
    with pytest.raises(LeaveError) as error:
        call()
    return error.value


@pytest.fixture
def world(settings, fake_llm):
    """Components whose 'today' a test can move: ``day["today"] = date(...)``."""
    day = {"today": TODAY}
    built = build_components(settings, llm_client=fake_llm, today=lambda: day["today"])
    yield built.service, day, built
    built.engine.dispose()


def close_2026(service, day):
    day["today"] = date(2027, 1, 5)
    return service.close_year("E301", 2026)


# ---------- working days ----------

def test_public_holidays_and_weekends_are_not_deducted(components):
    preview = components.service.preview("E101", req(date(2026, 12, 24), 2))
    assert (preview.end_date, preview.balance_after) == (date(2026, 12, 28), 10)
    assert [(d.date, d.label) for d in preview.non_working_days] == [
        (date(2026, 12, 25), "Christmas Day"), (date(2026, 12, 26), "Weekend"), (date(2026, 12, 27), "Weekend")]
    assert "not counting 2 weekend day(s) and Christmas Day on 2026-12-25" in preview.message


@pytest.mark.parametrize("start, expected", [
    (date(2026, 12, 12), "12 December 2026 is a Saturday."),
    (date(2026, 12, 25), "25 December 2026 is a public holiday (Christmas Day)."),
])
def test_leave_must_start_on_a_working_day(components, start, expected):
    error = error_of(lambda: components.service.preview("E101", req(start, 1)))
    assert error.code == "NOT_WORKING_DAY" and error.message.startswith(expected)


# ---------- ledger ----------

def test_ledger_records_every_change_with_running_balance(components):
    service = components.service
    first = book(service, date(2026, 12, 11), 3)
    service.decide("E201", first.request_id, approve=False, note="Busy week")
    second = book(service, date(2026, 12, 14), 2)
    service.cancel("E101", second.request_id)

    history = service.get_ledger("E101", "E101")
    assert [(e.entry_type, e.change, e.balance_after) for e in history] == [
        ("refund", 2, 12), ("leave", -2, 10), ("refund", 3, 12), ("leave", -3, 9), ("opening", 12, 12)]
    assert history[2].description == f"Leave request #{first.request_id} rejected"
    assert history[3].description == f"Leave request #{first.request_id}: 2026-12-11 to 2026-12-15"
    assert service.get_balance("E101", "E101").leave_balance == 12


def test_ledger_visibility_follows_balance_rules(components):
    service = components.service
    assert service.get_ledger("E201", "E101")  # manager of E101
    assert service.get_ledger("E301", "E101")  # HR
    assert error_of(lambda: service.get_ledger("E103", "E101")).code == "FORBIDDEN"
    assert error_of(lambda: service.get_ledger("E202", "E101")).code == "FORBIDDEN"


# ---------- year-end ----------

def test_only_hr_can_close_and_only_a_year_that_has_ended(world):
    service, day, _ = world
    assert error_of(lambda: service.close_year("E301", 2026)).code == "YEAR_NOT_CLOSABLE"  # still 2026
    status = service.leave_year_status("E301")
    assert (status.open_year, status.can_close) == (2026, False)
    day["today"] = date(2027, 1, 5)
    assert service.leave_year_status("E301").can_close is True
    assert error_of(lambda: service.leave_year_status("E201")).code == "FORBIDDEN"
    assert error_of(lambda: service.close_year("E201", 2026)).code == "FORBIDDEN"
    assert error_of(lambda: service.close_year("E301", 2027)).code == "YEAR_NOT_CLOSABLE"


def test_closing_a_year_the_balances_do_not_belong_to_changes_nothing(world):
    """The demo balances are for 2026, so "closing 2025" must not zero them or add a 2026 allowance."""
    service, day, _ = world
    result = service.close_year("E301", 2025)
    assert (result.closed, result.skipped) == (0, 6)
    assert service.get_balance("E101", "E101").leave_balance == 12
    assert [e.entry_type for e in service.get_ledger("E101", "E101")] == ["opening"]


def test_missed_years_are_closed_in_order(world):
    service, day, _ = world
    day["today"] = date(2028, 1, 4)
    error = error_of(lambda: service.close_year("E301", 2027))
    assert (error.code, error.message) == ("YEAR_NOT_CLOSABLE", "Close 2026 first: some balances still belong to 2026.")
    assert service.close_year("E301", 2026).closed == 6
    assert service.close_year("E301", 2027).closed == 6
    # E101: 12 -> (2026 closed) 5 carried + 18 = 23 -> 5 carried days expired unused -> 18
    #       -> (2027 closed) 5 carried + 18 = 23
    assert service.get_balance("E101", "E101").leave_balance == 23
    assert service.leave_year_status("E301").open_year == 2028


def test_year_end_carries_over_at_most_five_days_and_adds_the_allowance(world):
    service, day, _ = world
    result = close_2026(service, day)

    rows = {r.employee_id: (r.unused, r.carried_over, r.forfeited, r.new_balance) for r in result.employees}
    assert rows == {"E101": (12, 5, 7, 23), "E102": (0, 0, 0, 18), "E103": (5, 5, 0, 23),
                    "E201": (15, 5, 10, 23), "E202": (10, 5, 5, 23), "E301": (18, 5, 13, 23)}
    assert (result.closed, result.skipped, result.carry_over_expires_on) == (6, 0, date(2027, 3, 31))
    assert [(e.entry_type, e.change, e.expires_on) for e in service.get_ledger("E101", "E101")][:3] == [
        ("allowance", 18, None), ("carry_over", 5, date(2027, 3, 31)), ("year_end", -12, None)]
    balance = service.get_balance("E101", "E101")
    assert (balance.leave_balance, balance.carry_over_days, balance.carry_over_expires_on) == \
        (23, 5, date(2027, 3, 31))

    again = service.close_year("E301", 2026)  # running it twice changes nothing
    assert (again.closed, again.skipped) == (0, 6)
    assert service.get_balance("E101", "E101").leave_balance == 23


def test_unused_carried_over_days_expire_after_31_march(world):
    service, day, _ = world
    close_2026(service, day)
    book(service, date(2027, 2, 1), 3)  # uses 3 of the 5 carried-over days
    balance = service.get_balance("E101", "E101")
    assert (balance.leave_balance, balance.carry_over_days) == (20, 2)

    day["today"] = date(2027, 4, 1)
    assert service.get_balance("E101", "E101").leave_balance == 18
    newest = service.get_ledger("E101", "E101")[0]
    assert (newest.entry_type, newest.change, newest.description) == (
        "expiry", -2, "Carried-over days not used by 31 March 2027")
    day["today"] = date(2027, 4, 2)
    assert service.get_balance("E101", "E101").leave_balance == 18  # expired once, not twice
    assert service.get_balance("E101", "E101").carry_over_days == 0


def test_leave_spanning_the_deadline_uses_carried_over_days_only_until_31_march(world):
    service, day, _ = world
    close_2026(service, day)
    book(service, date(2027, 3, 29), 4)  # Mon 29 March to Thu 1 April: 3 days before the deadline
    day["today"] = date(2027, 4, 2)
    assert service.get_balance("E101", "E101").leave_balance == 23 - 4 - 2


def test_carried_over_days_cannot_pay_for_leave_after_the_deadline(world):
    service, day, _ = world
    close_2026(service, day)
    book(service, date(2027, 6, 7), 10)  # balance 13, of which 5 are carried over
    error = error_of(lambda: service.preview("E101", req(date(2027, 7, 5), 10)))
    assert error.code == "INSUFFICIENT_BALANCE"
    assert error.message == ("Requested 10 day(s) but only 8 day(s) are available for these dates: "
                             "5 carried-over day(s) can only be used for leave up to 31 March 2027.")
    book(service, date(2027, 7, 5), 8)   # balance 5: exactly the carried-over days
    book(service, date(2027, 2, 1), 5)   # ...which leave before the deadline can still use
    day["today"] = date(2027, 4, 1)
    assert service.get_balance("E101", "E101").leave_balance == 0  # nothing expired, nothing negative


def test_leave_booked_before_year_end_does_not_use_carried_over_days(world):
    service, day, _ = world
    day["today"] = date(2026, 12, 2)
    book(service, date(2027, 1, 4), 3, actor="E103")  # paid from the 2026 balance (5 -> 2)
    close_2026(service, day)
    assert service.get_balance("E103", "E103").carry_over_days == 2
    day["today"] = date(2027, 4, 1)
    assert service.get_balance("E103", "E103").leave_balance == 18


# ---------- holiday calendar ----------

def test_hr_manages_the_holiday_calendar(components):
    service = components.service
    founders = HolidayIn(date="2027-01-15", name="Founders' Day")
    assert error_of(lambda: service.add_holiday("E101", founders)).code == "FORBIDDEN"
    assert service.add_holiday("E301", founders).name == "Founders' Day"
    assert error_of(lambda: service.add_holiday("E301", founders)).code == "HOLIDAY_EXISTS"
    assert error_of(lambda: service.add_holiday("E301", HolidayIn(date="2026-11-30", name="Too late"))).code \
        == "DATE_IN_PAST"
    assert len(service.list_holidays("E101", 2027)) == 7

    assert service.preview("E101", req(date(2027, 1, 14), 2)).end_date == date(2027, 1, 18)
    service.remove_holiday("E301", date(2027, 1, 15))
    assert service.preview("E101", req(date(2027, 1, 14), 2)).end_date == date(2027, 1, 15)
    assert error_of(lambda: service.remove_holiday("E301", date(2027, 1, 15))).code == "NOT_FOUND"


def test_calendar_changes_that_would_reprice_active_leave_are_refused(components):
    service = components.service
    record = book(service, date(2026, 12, 24), 2)  # Thu 24 to Mon 28 December
    assert error_of(lambda: service.remove_holiday("E301", date(2026, 12, 25))).code == "HOLIDAY_IN_USE"
    assert error_of(lambda: service.add_holiday("E301", HolidayIn(date="2026-12-28", name="Extra"))).code \
        == "HOLIDAY_IN_USE"
    service.add_holiday("E301", HolidayIn(date="2026-12-26", name="Boxing Day"))  # a Saturday: costs nothing
    service.cancel("E101", record.request_id)
    service.remove_holiday("E301", date(2026, 12, 25))


def test_holidays_list_defaults_to_this_year_onwards(components):
    days = [h.date for h in components.service.list_holidays("E101")]
    assert days[0] == date(2026, 1, 1) and days[-1] == date(2027, 12, 25) and len(days) == 12
    assert error_of(lambda: components.service.list_holidays("E999")).code == "UNAUTHENTICATED"


def test_calendar_and_year_end_are_audited_with_pseudonyms(world):
    service, day, built = world
    service.add_holiday("E301", HolidayIn(date="2027-01-15", name="Founders' Day"))
    close_2026(service, day)
    with service._tx() as s:
        events = [(e.event_type, e.outcome, e.actor) for e in s.scalars(select(AuditEvent))
                  if e.event_type in ("holiday.add", "leave_year.close")]
    assert [(t, o) for t, o, _ in events] == [("holiday.add", "success"), ("leave_year.close", "success")]
    assert all(actor.startswith("emp_") for _, _, actor in events)


# ---------- assistant ----------

def test_assistant_mentions_carried_over_days(world, fake_llm):
    service, day, built = world
    close_2026(service, day)
    fake_llm.router = {"intent": "check_balance", "date_text": None, "days": None, "reason": None}
    reply = built.assistant.handle_message("E101", "session-0001", "What is my balance?")
    assert reply["message"] == ("You have 23 day(s) of annual leave available, including 5 carried-over "
                                "day(s) to use for leave by 31 March 2027.")


# ---------- API ----------

def test_holiday_and_ledger_endpoints(client_for):
    employee, e_csrf = client_for("E101")
    assert {"date": "2026-12-25", "name": "Christmas Day"} in employee.get("/holidays").json()
    assert len(employee.get("/holidays?year=2027").json()) == 6
    body = {"date": "2027-01-15", "name": "Founders' Day"}
    assert employee.post("/holidays", json=body, headers=e_csrf).status_code == 403

    hr, h_csrf = client_for("E301")
    assert hr.post("/holidays", json=body).status_code == 403  # no CSRF header
    assert hr.post("/holidays", json=body, headers=h_csrf).status_code == 201
    assert hr.post("/holidays", json=body, headers=h_csrf).json()["error_code"] == "HOLIDAY_EXISTS"
    assert hr.post("/holidays", json={**body, "date": "15/01/2027"}, headers=h_csrf).status_code == 422
    assert hr.delete("/holidays/2027-01-15", headers=h_csrf).status_code == 204
    assert hr.delete("/holidays/2027-01-15", headers=h_csrf).status_code == 404

    preview = employee.post("/leave-requests/preview", headers=e_csrf, json={
        "employee_id": "E101", "start_date": "2026-12-24", "days": 2, "reason": "Family visit"}).json()
    assert preview["end_date"] == "2026-12-28" and len(preview["non_working_days"]) == 3
    assert employee.get("/me/ledger").json()[0]["entry_type"] == "opening"
    manager, _ = client_for("E201")
    other_manager, _ = client_for("E202")
    assert manager.get("/employees/E101/ledger").status_code == 200
    assert other_manager.get("/employees/E101/ledger").status_code == 403


def test_year_end_endpoint(client_for, settings, fake_llm, clock):
    employee, e_csrf = client_for("E101")
    assert employee.post("/leave-years/2026/close", headers=e_csrf).status_code == 403
    assert employee.get("/leave-years/current").status_code == 403
    hr, h_csrf = client_for("E301")
    assert hr.get("/leave-years/current").json() == {"open_year": 2026, "can_close": False,
                                                     "annual_allowance": 18, "carry_over_limit": 5}
    assert hr.post("/leave-years/2026/close", headers=h_csrf).json()["error_code"] == "YEAR_NOT_CLOSABLE"

    # A server started in 2026 (so its balances are for 2026) that is still running in January 2027.
    day = {"today": TODAY}
    app = create_app(settings, llm_client=fake_llm, today=lambda: day["today"], clock=clock)
    day["today"] = date(2027, 1, 4)
    with TestClient(app) as client:
        client.post("/auth/login", json={"username": "E301", "password": DEMO_PASSWORD})
        csrf = {"X-CSRF-Token": client.cookies.get("hr_csrf")}
        result = client.post("/leave-years/2026/close", headers=csrf).json()
        assert (result["closed"], result["carry_over_expires_on"]) == (6, "2027-03-31")
        hr_balance = client.get("/me/balance").json()
        assert (hr_balance["leave_balance"], hr_balance["carry_over_days"]) == (23, 5)
    app.state.components.engine.dispose()
