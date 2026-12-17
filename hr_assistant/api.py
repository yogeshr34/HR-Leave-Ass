"""FastAPI backend for the HR leave assistant (fictional demo data).

Run from the project root:
    python -m uvicorn hr_assistant.api:app --reload
Docs: http://127.0.0.1:8000/docs

Authentication is SIMULATED: the caller states who they are in the
``X-Demo-Employee-Id`` header. Anyone can claim any identity. Replace it with
real authentication (e.g. OIDC/SSO tokens) before any real use.
"""

from datetime import date
from typing import Annotated, Any, Callable

from fastapi import Depends, FastAPI, Header, Path, Request, Response, status
from fastapi.responses import JSONResponse

from . import DATA_NOTICE
from .app_factory import Components, build_components
from .config import Settings
from .errors import LeaveError
from .schemas import (
    EMPLOYEE_ID_PATTERN, BalanceOut, ChatConfirmIn, ChatIn, LeaveRequestIn, LeaveSubmission,
    PreviewOut, QuestionIn, SubmitOut,
)

ActorHeader = Annotated[str, Header(alias="X-Demo-Employee-Id", pattern=EMPLOYEE_ID_PATTERN,
                                    description="SIMULATED identity of the signed-in employee")]


def create_app(settings: Settings | None = None, *, llm_client: Any = None,
               today: Callable[[], date] = date.today) -> FastAPI:
    components = build_components(settings, llm_client=llm_client, today=today)
    app = FastAPI(title="Enterprise HR Leave Assistant (learning prototype)", version="0.1",
                  description=DATA_NOTICE + " Authentication is simulated; not production-ready.")
    app.state.components = components

    def get_components(request: Request) -> Components:
        return request.app.state.components

    Deps = Annotated[Components, Depends(get_components)]

    @app.exception_handler(LeaveError)
    async def leave_error_handler(_request: Request, error: LeaveError):
        return JSONResponse(status_code=error.http_status, content=error.to_dict())

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "data_notice": DATA_NOTICE}

    @app.get("/employees/{employee_id}/leave-balance", response_model=BalanceOut)
    def leave_balance(employee_id: Annotated[str, Path(pattern=EMPLOYEE_ID_PATTERN)],
                      actor: ActorHeader, c: Deps):
        return c.service.get_balance(actor, employee_id)

    @app.post("/leave-requests/preview", response_model=PreviewOut)
    def preview_leave(body: LeaveRequestIn, actor: ActorHeader, c: Deps):
        """Validate a request without writing; returns the token needed to submit it."""
        return c.service.preview(actor, body)

    @app.post("/leave-requests", response_model=SubmitOut, status_code=status.HTTP_201_CREATED)
    def submit_leave(body: LeaveSubmission, actor: ActorHeader, c: Deps, response: Response,
                     idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
        """Submit a previewed request. Requires the preview's token and an Idempotency-Key."""
        request = LeaveRequestIn(**body.model_dump(exclude={"confirmation_token"}))
        result = c.service.submit(actor, request, body.confirmation_token, idempotency_key)
        if result.idempotent_replay:
            response.status_code = status.HTTP_200_OK
        return result

    @app.post("/policy/ask")
    def ask_policy(body: QuestionIn, c: Deps) -> dict:
        with c.tracer.trace("api.policy_ask") as trace:
            return c.policy_qa.answer(body.question, trace)

    @app.post("/chat")
    def chat(body: ChatIn, actor: ActorHeader, c: Deps) -> dict:
        return c.assistant.handle_message(actor, body.session_id, body.message)

    @app.post("/chat/confirm")
    def chat_confirm(body: ChatConfirmIn, actor: ActorHeader, c: Deps) -> dict:
        return c.assistant.confirm(actor, body.session_id)

    @app.post("/chat/cancel")
    def chat_cancel(body: ChatConfirmIn, actor: ActorHeader, c: Deps) -> dict:
        return c.assistant.cancel(actor, body.session_id)

    return app


def __getattr__(name: str):
    # Build the default app lazily so importing this module (e.g. in tests)
    # does not create the demo database.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
