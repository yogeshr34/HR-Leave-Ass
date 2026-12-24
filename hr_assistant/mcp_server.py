"""MCP server exposing the leave tools over stdio (fictional demo data).

Run from the project root:
    python -m hr_assistant.mcp_server

The MCP tools are thin adapters. Authorization, validation, confirmation, and
idempotency all stay in ``LeaveService``. MCP stdio has no user authentication,
so the acting employee is fixed by the ``HR_MCP_ACTOR_ID`` environment variable
(SIMULATED identity, default E101): tools refuse to act for anyone else.

Confirmation over MCP: ``submit_leave_request`` needs the token returned by
``preview_leave_request`` for the same details. The token proves the details
were previewed and unchanged; it cannot prove a human read them. Rely on the
MCP host's per-call approval prompt for that, and keep it enabled.
"""

import logging
import os
from typing import Any, Callable

from pydantic import ValidationError

from .errors import LeaveError
from .leave_service import LeaveService
from .pii import mask_text
from .policy_rag import PolicyQA
from .schemas import LeaveRequestIn
from .tracing import Tracer

logger = logging.getLogger("hr_assistant.mcp")


class LeaveTools:
    """Plain functions behind the MCP tools; each returns a JSON-safe dict, never raises."""

    def __init__(self, service: LeaveService, policy_qa: PolicyQA, tracer: Tracer, actor_id: str):
        self.service = service
        self.policy_qa = policy_qa
        self.tracer = tracer
        self.actor_id = actor_id

    def _run(self, tool: str, fn: Callable[[], Any]) -> dict:
        with self.tracer.trace(f"mcp.{tool}", actor=self.actor_id) as trace:
            try:
                result = fn()
            except ValidationError as error:
                trace.set(outcome="VALIDATION_ERROR")
                return {"status": "ERROR", "error_code": "VALIDATION_ERROR",
                        "details": [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                                    for e in error.errors()]}
            except LeaveError as error:
                trace.set(outcome=error.code)
                return error.to_dict()
            except Exception as error:  # never leak internals to the model
                trace.set(outcome="TOOL_FAILED", exception=type(error).__name__)
                logger.error("Tool %s failed: %s", tool, mask_text(str(error)))
                return {"status": "ERROR", "error_code": "TOOL_FAILED",
                        "message": "The tool failed unexpectedly. No change was made."}
            trace.set(outcome="SUCCESS")
            return {"status": "SUCCESS", **(result.model_dump(mode="json") if hasattr(result, "model_dump") else result)}

    def get_leave_balance(self, employee_id: str) -> dict:
        return self._run("get_leave_balance", lambda: self.service.get_balance(self.actor_id, employee_id))

    def preview_leave_request(self, employee_id: str, start_date: str, days: int, reason: str) -> dict:
        return self._run("preview_leave_request", lambda: self.service.preview(
            self.actor_id, LeaveRequestIn(employee_id=employee_id, start_date=start_date, days=days, reason=reason)))

    def submit_leave_request(self, employee_id: str, start_date: str, days: int, reason: str,
                             confirmation_token: str, idempotency_key: str) -> dict:
        return self._run("submit_leave_request", lambda: self.service.submit(
            self.actor_id,
            LeaveRequestIn(employee_id=employee_id, start_date=start_date, days=days, reason=reason),
            confirmation_token, idempotency_key))

    def ask_leave_policy(self, question: str) -> dict:
        def run():
            result = self.policy_qa.answer(question)
            # answer_status: answered | insufficient_evidence | model_unavailable | model_output_rejected
            return {"answer_status": result["status"], "answer": result["answer"],
                    "citations": result["citations"]}
        return self._run("ask_leave_policy", run)


def build_server(tools: LeaveTools):
    from fastmcp import FastMCP

    mcp = FastMCP(name="Enterprise HR Leave Assistant (demo)")
    read_only = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}

    @mcp.tool(annotations=read_only)
    def get_leave_balance(employee_id: str) -> dict:
        """[READ-ONLY] Return the signed-in employee's annual leave balance. Fictional demo data."""
        return tools.get_leave_balance(employee_id)

    @mcp.tool(annotations=read_only)
    def preview_leave_request(employee_id: str, start_date: str, days: int, reason: str) -> dict:
        """[NO WRITE] Check a leave request against all rules and return a confirmation_token.
        start_date must be a working day; days counts working days (weekends and public holidays
        are not deducted). Show the returned message to the user and get their explicit approval
        before submitting."""
        return tools.preview_leave_request(employee_id, start_date, days, reason)

    @mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True})
    def submit_leave_request(employee_id: str, start_date: str, days: int, reason: str,
                             confirmation_token: str, idempotency_key: str) -> dict:
        """[WRITE] Submit a previewed leave request ONLY after the user explicitly confirmed it.
        Pass the preview's confirmation_token and a unique idempotency_key (8-128 chars);
        reuse the same key when retrying so leave is never deducted twice."""
        return tools.submit_leave_request(employee_id, start_date, days, reason,
                                          confirmation_token, idempotency_key)

    @mcp.tool(annotations=read_only)
    def ask_leave_policy(question: str) -> dict:
        """[READ-ONLY] Answer a leave-policy question from the handbook, with citations."""
        return tools.ask_leave_policy(question)

    return mcp


def main() -> None:  # pragma: no cover - starts a stdio server
    from .app_factory import build_components
    components = build_components()
    actor = os.getenv("HR_MCP_ACTOR_ID", "E101").strip().upper()
    tools = LeaveTools(components.service, components.policy_qa, components.tracer, actor)
    build_server(tools).run()


if __name__ == "__main__":  # pragma: no cover
    main()
