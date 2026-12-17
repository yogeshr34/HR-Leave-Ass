import asyncio
import json
import re

import pytest

from hr_assistant.mcp_server import LeaveTools, build_server
from hr_assistant.pii import mask_text, mask_value, pseudonymize


@pytest.fixture
def tools(components):
    return LeaveTools(components.service, components.policy_qa, components.tracer, actor_id="E101")


def test_mcp_flow_with_confirmation_and_replay(tools):
    assert tools.get_leave_balance("E101")["leave_balance"] == 12
    preview = tools.preview_leave_request("E101", "2026-12-21", 2, "Trip")
    assert preview["status"] == "SUCCESS"
    args = ("E101", "2026-12-21", 2, "Trip", preview["confirmation_token"], "mcp-key-0001")
    first, second = tools.submit_leave_request(*args), tools.submit_leave_request(*args)
    assert (first["idempotent_replay"], second["idempotent_replay"]) == (False, True)
    assert tools.get_leave_balance("E101")["leave_balance"] == 10


def test_mcp_rejects_unconfirmed_and_foreign_requests(tools):
    assert tools.submit_leave_request("E101", "2026-12-21", 1, "Trip", "", "mcp-key-0002")["error_code"] \
        == "CONFIRMATION_REQUIRED"
    assert tools.get_leave_balance("E103")["error_code"] == "FORBIDDEN"
    assert tools.preview_leave_request("E101", "21/12/2026", 1, "Trip")["error_code"] == "VALIDATION_ERROR"


def test_mcp_tool_failure_is_contained(tools, monkeypatch):
    monkeypatch.setattr(tools.service, "get_balance",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("secret internal detail E101")))
    result = tools.get_leave_balance("E101")
    assert result == {"status": "ERROR", "error_code": "TOOL_FAILED",
                      "message": "The tool failed unexpectedly. No change was made."}


def test_mcp_policy_tool_model_failure(tools, fake_llm):
    fake_llm.rag = TimeoutError("model timeout")
    result = tools.ask_leave_policy("Can I carry over unused leave days?")
    assert result["status"] == "SUCCESS"  # the tool itself ran...
    assert result["answer_status"] == "model_unavailable"  # ...but no grounded answer was produced
    assert result["citations"] == []


def test_mcp_server_registers_tools_over_protocol(tools):
    fastmcp = pytest.importorskip("fastmcp")

    async def run():
        async with fastmcp.Client(build_server(tools)) as client:
            names = {t.name for t in await client.list_tools()}
            result = await client.call_tool("get_leave_balance", {"employee_id": "E101"})
            return names, result

    names, result = asyncio.run(run())
    assert names == {"get_leave_balance", "preview_leave_request", "submit_leave_request", "ask_leave_policy"}
    payload = getattr(result, "data", None) or json.loads(result.content[0].text)
    assert payload["leave_balance"] == 12


@pytest.mark.parametrize("raw, expected", [
    ("I am E101", "I am [EMPLOYEE_ID]"),
    ("id e1023 here", "id [EMPLOYEE_ID] here"),
    ("mail priya.demo@example.invalid now", "mail [EMAIL] now"),
    ("e101@corp.example.com", "[EMAIL]"),
    ("Ticket OPS-123 and E12345", "Ticket OPS-123 and E12345"),  # not an employee-ID shape
])
def test_mask_text(raw, expected):
    assert mask_text(raw) == expected


def test_mask_value_recursive():
    assert mask_value({"E101": ["a@b.co", {"x": "E102"}], "n": 3}) == \
        {"[EMPLOYEE_ID]": ["[EMAIL]", {"x": "[EMPLOYEE_ID]"}], "n": 3}


def test_pseudonym_is_stable_and_keyed():
    assert pseudonymize("e101", "k") == pseudonymize("E101", "k") != pseudonymize("E101", "other")
    assert re.fullmatch(r"emp_[0-9a-f]{12}", pseudonymize("E101", "k"))
    assert pseudonymize(None, "k") is None
