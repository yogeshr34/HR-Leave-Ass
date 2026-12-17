"""FastAPI backend and web app for the HR leave assistant (fictional demo data).

Run from the project root:
    python -m uvicorn hr_assistant.api:app --reload
Web app: http://127.0.0.1:8000/        API docs: http://127.0.0.1:8000/docs

Authentication (see auth.py):
- Browser: POST /auth/login sets an HttpOnly, SameSite=Strict session cookie
  holding a JWT, plus a readable CSRF cookie. Every state-changing request that
  relies on the cookie must echo the CSRF value in the X-CSRF-Token header
  (double-submit), so other sites cannot forge requests.
- API clients: POST /auth/token returns a bearer token for
  ``Authorization: Bearer <token>``; those requests need no CSRF header.
"""

import hmac
import os
import secrets
from datetime import date
from pathlib import Path as FilePath
from typing import Annotated, Any, Callable, Literal

from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import DATA_NOTICE
from .app_factory import Components, build_components
from .auth import Principal
from .config import Settings
from .db import DEMO_EMPLOYEES, DEMO_PASSWORD
from .errors import LeaveError
from .schemas import (
    EMPLOYEE_ID_PATTERN, BalanceOut, ChatConfirmIn, ChatIn, DecisionIn, EmployeeOut, LeaveRequestIn,
    LeaveRequestOut, LeaveSubmission, LoginIn, PreviewOut, QuestionIn, SubmitOut,
)

WEB_DIR = FilePath(__file__).resolve().parent / "web"
SESSION_COOKIE = "hr_session"
CSRF_COOKIE = "hr_csrf"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")  # Swagger UI loads its own CDN assets


def create_app(settings: Settings | None = None, *, llm_client: Any = None,
               today: Callable[[], date] = date.today, clock: Callable[[], float] | None = None,
               show_demo_accounts: bool = True) -> FastAPI:
    kwargs = {"clock": clock} if clock else {}
    components = build_components(settings, llm_client=llm_client, today=today, **kwargs)
    app = FastAPI(title="Enterprise HR Leave Assistant (learning prototype)", version="0.2",
                  description=DATA_NOTICE + " Not production-ready.")
    app.state.components = components

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith(DOCS_PATHS):
            response.headers["Content-Security-Policy"] = CSP
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(LeaveError)
    async def leave_error_handler(_request: Request, error: LeaveError):
        return JSONResponse(status_code=error.http_status, content=error.to_dict())

    def get_components(request: Request) -> Components:
        return request.app.state.components

    Deps = Annotated[Components, Depends(get_components)]

    def current_user(request: Request, c: Deps) -> Principal:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return c.auth.principal_from_token(header[7:].strip())
        token = request.cookies.get(SESSION_COOKIE)
        principal = c.auth.principal_from_token(token)
        if request.method not in SAFE_METHODS:
            cookie_csrf = request.cookies.get(CSRF_COOKIE, "")
            header_csrf = request.headers.get("X-CSRF-Token", "")
            if not cookie_csrf or not hmac.compare_digest(cookie_csrf, header_csrf):
                raise LeaveError("CSRF_FAILED", "Missing or invalid CSRF token. Reload the page.", 403)
        return principal

    User = Annotated[Principal, Depends(current_user)]

    # ---------- pages ----------

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "data_notice": DATA_NOTICE}

    # ---------- authentication ----------

    @app.get("/auth/demo-accounts")
    def demo_accounts() -> dict:
        """Fictional demo logins shown on the sign-in page. Disable for any real use."""
        if not show_demo_accounts:
            raise LeaveError("NOT_FOUND", "Not available.", 404)
        return {"password": DEMO_PASSWORD, "accounts": [
            {"employee_id": i, "name": n, "role": r} for i, n, _e, _b, r, _m in DEMO_EMPLOYEES]}

    @app.post("/auth/login")
    def login(body: LoginIn, response: Response, c: Deps) -> dict:
        principal = c.auth.authenticate(body.username, body.password)
        cookie = {"max_age": c.auth.ttl_s, "secure": c.settings.cookie_secure, "samesite": "strict", "path": "/"}
        response.set_cookie(SESSION_COOKIE, c.auth.issue_token(principal), httponly=True, **cookie)
        response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), httponly=False, **cookie)
        return {"user": principal.to_dict(), "session_ttl_s": c.auth.ttl_s}

    @app.post("/auth/token")
    def token(body: LoginIn, c: Deps) -> dict:
        """For API clients: exchange credentials for a bearer token."""
        principal = c.auth.authenticate(body.username, body.password)
        return {"access_token": c.auth.issue_token(principal), "token_type": "bearer",
                "expires_in": c.auth.ttl_s}

    @app.post("/auth/logout")
    def logout(response: Response) -> dict:
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")
        return {"status": "signed_out"}

    @app.get("/auth/me")
    def me(user: User) -> dict:
        return {"user": user.to_dict()}

    # ---------- leave ----------

    @app.get("/me/balance", response_model=BalanceOut)
    def my_balance(user: User, c: Deps):
        return c.service.get_balance(user.employee_id, user.employee_id)

    @app.get("/employees/{employee_id}/leave-balance", response_model=BalanceOut)
    def leave_balance(employee_id: Annotated[str, Path(pattern=EMPLOYEE_ID_PATTERN)], user: User, c: Deps):
        return c.service.get_balance(user.employee_id, employee_id)

    @app.get("/employees", response_model=list[EmployeeOut])
    def employees(user: User, c: Deps):
        return c.service.list_employees(user.employee_id)

    @app.get("/leave-requests", response_model=list[LeaveRequestOut])
    def leave_requests(user: User, c: Deps, scope: Literal["mine", "team"] = Query(default="mine")):
        return c.service.list_requests(user.employee_id, scope)

    @app.post("/leave-requests/preview", response_model=PreviewOut)
    def preview_leave(body: LeaveRequestIn, user: User, c: Deps):
        """Validate a request without writing; returns the token needed to submit it."""
        return c.service.preview(user.employee_id, body)

    @app.post("/leave-requests", response_model=SubmitOut, status_code=status.HTTP_201_CREATED)
    def submit_leave(body: LeaveSubmission, user: User, c: Deps, response: Response,
                     idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
        """Submit a previewed request. Requires the preview's token and an Idempotency-Key."""
        request = LeaveRequestIn(**body.model_dump(exclude={"confirmation_token"}))
        result = c.service.submit(user.employee_id, request, body.confirmation_token, idempotency_key)
        if result.idempotent_replay:
            response.status_code = status.HTTP_200_OK
        return result

    @app.post("/leave-requests/{request_id}/approve", response_model=LeaveRequestOut)
    def approve(request_id: int, body: DecisionIn, user: User, c: Deps):
        return c.service.decide(user.employee_id, request_id, approve=True, note=body.note)

    @app.post("/leave-requests/{request_id}/reject", response_model=LeaveRequestOut)
    def reject(request_id: int, body: DecisionIn, user: User, c: Deps):
        return c.service.decide(user.employee_id, request_id, approve=False, note=body.note)

    @app.post("/leave-requests/{request_id}/cancel", response_model=LeaveRequestOut)
    def cancel(request_id: int, user: User, c: Deps):
        return c.service.cancel(user.employee_id, request_id)

    # ---------- assistant ----------

    @app.post("/policy/ask")
    def ask_policy(body: QuestionIn, user: User, c: Deps) -> dict:
        with c.tracer.trace("api.policy_ask", actor=user.employee_id) as trace:
            return c.policy_qa.answer(body.question, trace)

    @app.post("/chat")
    def chat(body: ChatIn, user: User, c: Deps) -> dict:
        return c.assistant.handle_message(user.employee_id, body.session_id, body.message)

    @app.post("/chat/confirm")
    def chat_confirm(body: ChatConfirmIn, user: User, c: Deps) -> dict:
        return c.assistant.confirm(user.employee_id, body.session_id)

    @app.post("/chat/cancel")
    def chat_cancel(body: ChatConfirmIn, user: User, c: Deps) -> dict:
        return c.assistant.cancel(user.employee_id, body.session_id)

    return app


def __getattr__(name: str):
    # Build the default app lazily so importing this module (e.g. in tests)
    # does not create the demo database.
    if name == "app":
        show = os.getenv("HR_SHOW_DEMO_ACCOUNTS", "true").lower() == "true"
        globals()["app"] = create_app(show_demo_accounts=show)
        return globals()["app"]
    raise AttributeError(name)
