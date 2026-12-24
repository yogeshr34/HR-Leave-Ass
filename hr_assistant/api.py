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
- Every token has a server-side session row, so /auth/logout, /auth/logout-all,
  and password changes end sessions immediately.
- After an HR password reset, every endpoint except /auth/me, /auth/password,
  and the sign-out endpoints answers 403 PASSWORD_CHANGE_REQUIRED until the
  employee sets a new password.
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
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from . import DATA_NOTICE
from .app_factory import Components, build_components
from .auth import Principal
from .config import Settings
from .db import DEMO_EMPLOYEES, DEMO_PASSWORD
from .errors import LeaveError
from .schemas import (
    EMPLOYEE_ID_PATTERN, IDEMPOTENCY_KEY_PATTERN, BalanceOut, ChatConfirmIn, ChatIn, DecisionIn, EmployeeOut, HolidayIn, HolidayOut,
    LeaveRequestIn, LeaveRequestOut, LeaveSubmission, LeaveYearOut, LedgerEntryOut, LoginIn, PasswordChangeIn, PreviewOut,
    QuestionIn, SubmitOut, YearEndOut,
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
    # The interactive API docs list every endpoint; production serves them only when asked to.
    docs = not components.settings.is_production or os.getenv("HR_API_DOCS", "").lower() == "true"
    app = FastAPI(title="Enterprise HR Leave Assistant (learning prototype)", version="0.2",
                  description=DATA_NOTICE + " Not production-ready.",
                  docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
                  openapi_url="/openapi.json" if docs else None)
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
        else:
            # Revalidate every time (a cheap 304 when unchanged), so a new app.js is never hidden by a cached one.
            response.headers["Cache-Control"] = "no-cache"
        if components.settings.cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.middleware("http")
    async def retention(request: Request, call_next):
        # Cheap check; the clean-up itself runs at most every few hours.
        if components.maintenance is not None:
            await run_in_threadpool(components.maintenance.maybe_run)
        return await call_next(request)

    @app.exception_handler(LeaveError)
    async def leave_error_handler(_request: Request, error: LeaveError):
        return JSONResponse(status_code=error.http_status, content=error.to_dict())

    def get_components(request: Request) -> Components:
        return request.app.state.components

    Deps = Annotated[Components, Depends(get_components)]

    def request_token(request: Request) -> tuple[str | None, bool]:
        """The presented token, and whether it came from the cookie (which needs CSRF)."""
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip(), False
        return request.cookies.get(SESSION_COOKIE), True

    def signed_in(request: Request, c: Deps) -> Principal:
        """Any valid session, even one that must change its password first."""
        token, from_cookie = request_token(request)
        principal = c.auth.principal_from_token(token)
        if from_cookie and request.method not in SAFE_METHODS:
            cookie_csrf = request.cookies.get(CSRF_COOKIE, "")
            header_csrf = request.headers.get("X-CSRF-Token", "")
            if not cookie_csrf or not hmac.compare_digest(cookie_csrf, header_csrf):
                raise LeaveError("CSRF_FAILED", "Missing or invalid CSRF token. Reload the page.", 403)
        return principal

    def current_user(principal: Annotated[Principal, Depends(signed_in)]) -> Principal:
        if principal.must_change_password:
            raise LeaveError("PASSWORD_CHANGE_REQUIRED", "Set a new password to continue.", 403)
        return principal

    SignedIn = Annotated[Principal, Depends(signed_in)]
    User = Annotated[Principal, Depends(current_user)]

    def clear_cookies(response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")

    # ---------- pages ----------

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/health")
    def health(c: Deps):
        """For load balancers and Docker: the app is up and its database answers. The model is not checked."""
        try:
            with c.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse(status_code=503, content={"status": "unavailable", "database": "error"})
        return {"status": "ok", "database": "ok", "data_notice": DATA_NOTICE}

    # ---------- authentication ----------

    @app.get("/auth/demo-accounts")
    def demo_accounts(c: Deps) -> dict:
        """Fictional demo logins shown on the sign-in page. Disable for any real use."""
        if not (show_demo_accounts and c.settings.demo_accounts):
            raise LeaveError("NOT_FOUND", "Not available.", 404)
        return {"password": DEMO_PASSWORD, "accounts": [
            {"employee_id": i, "name": n, "role": r} for i, n, _e, _b, r, _m in DEMO_EMPLOYEES]}

    def limit_sign_ins(request: Request, c: Deps) -> None:
        """Cap sign-in attempts per client address, across every account."""
        address = request.client.host if request.client else "unknown"
        if c.login_limiter and (wait := c.login_limiter.hit(address)):
            raise LeaveError("RATE_LIMITED", f"Too many sign-in attempts from your network. "
                             f"Try again in {wait} seconds.", 429)

    SignInLimit = Depends(limit_sign_ins)

    @app.post("/auth/login", dependencies=[SignInLimit])
    def login(body: LoginIn, response: Response, c: Deps) -> dict:
        principal = c.auth.authenticate(body.username, body.password)
        cookie = {"max_age": c.auth.ttl_s, "secure": c.settings.cookie_secure, "samesite": "strict", "path": "/"}
        response.set_cookie(SESSION_COOKIE, c.auth.issue_token(principal, "browser"), httponly=True, **cookie)
        response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), httponly=False, **cookie)
        return {"user": principal.to_dict(), "session_ttl_s": c.auth.ttl_s}

    @app.post("/auth/token", dependencies=[SignInLimit])
    def token(body: LoginIn, c: Deps) -> dict:
        """For API clients: exchange credentials for a bearer token."""
        principal = c.auth.authenticate(body.username, body.password)
        return {"access_token": c.auth.issue_token(principal, "api"), "token_type": "bearer",
                "expires_in": c.auth.ttl_s, "must_change_password": principal.must_change_password}

    @app.post("/auth/logout")
    def logout(request: Request, response: Response, c: Deps) -> dict:
        """End this session on the server (not just in this browser) and clear the cookies."""
        c.auth.revoke_token(request_token(request)[0])
        clear_cookies(response)
        return {"status": "signed_out"}

    @app.post("/auth/logout-all")
    def logout_all(user: SignedIn, response: Response, c: Deps) -> dict:
        """End every session of this user, on every device, including this one."""
        ended = c.auth.revoke_all(user)
        clear_cookies(response)
        return {"status": "signed_out", "sessions_ended": ended}

    @app.get("/auth/me")
    def me(user: SignedIn) -> dict:
        return {"user": user.to_dict()}

    @app.post("/auth/password")
    def change_password(body: PasswordChangeIn, user: SignedIn, c: Deps) -> dict:
        """Change your own password. Your other sessions are signed out; this one continues."""
        updated = c.auth.change_password(user, body.current_password, body.new_password)
        return {"user": updated.to_dict()}

    @app.post("/employees/{employee_id}/reset-password")
    def reset_password(employee_id: Annotated[str, Path(pattern=EMPLOYEE_ID_PATTERN)], user: User,
                       c: Deps) -> dict:
        """HR only: give an employee a one-time temporary password. It is shown once, never stored."""
        temporary = c.auth.reset_password(user, employee_id)
        return {"employee_id": employee_id.upper(), "temporary_password": temporary,
                "must_change_password": True}

    # ---------- leave ----------

    @app.get("/me/balance", response_model=BalanceOut)
    def my_balance(user: User, c: Deps):
        return c.service.get_balance(user.employee_id, user.employee_id)

    @app.get("/employees/{employee_id}/leave-balance", response_model=BalanceOut)
    def leave_balance(employee_id: Annotated[str, Path(pattern=EMPLOYEE_ID_PATTERN)], user: User, c: Deps):
        return c.service.get_balance(user.employee_id, employee_id)

    @app.get("/me/ledger", response_model=list[LedgerEntryOut])
    def my_ledger(user: User, c: Deps):
        """Every change to your balance, newest first."""
        return c.service.get_ledger(user.employee_id, user.employee_id)

    @app.get("/employees/{employee_id}/ledger", response_model=list[LedgerEntryOut])
    def employee_ledger(employee_id: Annotated[str, Path(pattern=EMPLOYEE_ID_PATTERN)], user: User, c: Deps):
        return c.service.get_ledger(user.employee_id, employee_id)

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

    # ---------- holidays & leave year ----------

    @app.get("/holidays", response_model=list[HolidayOut])
    def holidays(user: User, c: Deps, year: int | None = Query(default=None, ge=2000, le=2100)):
        """Public holidays in ``year``, or from the start of this year onwards."""
        return c.service.list_holidays(user.employee_id, year)

    @app.post("/holidays", response_model=HolidayOut, status_code=status.HTTP_201_CREATED)
    def add_holiday(body: HolidayIn, user: User, c: Deps):
        """HR only. Refused for past dates and for weekdays inside active leave."""
        return c.service.add_holiday(user.employee_id, body)

    @app.delete("/holidays/{day}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_holiday(day: date, user: User, c: Deps) -> Response:
        """HR only. Refused for past dates and for weekdays inside active leave."""
        c.service.remove_holiday(user.employee_id, day)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/leave-years/current", response_model=LeaveYearOut)
    def leave_year(user: User, c: Deps):
        """HR only: the leave year balances belong to, and whether it can be closed yet."""
        return c.service.leave_year_status(user.employee_id)

    @app.post("/leave-years/{year}/close", response_model=YearEndOut)
    def close_year(year: Annotated[int, Path(ge=2000, le=2100)], user: User, c: Deps):
        """HR only: close an ended leave year (carry over up to 5 days, add the new allowance)."""
        return c.service.close_year(user.employee_id, year)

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

    @app.get("/chat/state")
    def chat_state(session_id: Annotated[str, Query(pattern=IDEMPOTENCY_KEY_PATTERN)], user: User, c: Deps) -> dict:
        """Where this chat session stands: a preview waiting for confirmation, or the details still missing."""
        return c.assistant.state(user.employee_id, session_id)

    return app


def __getattr__(name: str):
    # Build the default app lazily so importing this module (e.g. in tests)
    # does not create the demo database.
    if name == "app":
        show = os.getenv("HR_SHOW_DEMO_ACCOUNTS", "true").lower() == "true"
        globals()["app"] = create_app(show_demo_accounts=show)
        return globals()["app"]
    raise AttributeError(name)
