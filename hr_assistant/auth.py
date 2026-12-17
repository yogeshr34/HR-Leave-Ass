"""Password login and JWT sessions.

- Passwords are hashed with scrypt (standard library), salted per hash and
  compared in constant time. Unknown accounts still run a hash so response
  times do not reveal which IDs exist.
- Repeated failures lock an account for a while (in memory: resets on restart
  and is per process).
- Tokens are HS256 JWTs carrying ``sub`` (employee ID), ``role``, ``iat``,
  ``exp``, and ``jti``. The role in a token is only a hint for the UI: every
  authorization decision re-reads the role from the database, so a demotion
  takes effect immediately.
- In the browser the token lives in an HttpOnly, SameSite=Strict cookie that
  scripts cannot read. API clients may send ``Authorization: Bearer <token>``.

This is real authentication for a demo. A production system would use the
organization's identity provider (OIDC/SAML SSO), MFA, token revocation, and
persistent lockout storage.
"""

import base64
import hashlib
import hmac
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from .db import DEMO_PASSWORD, Employee
from .errors import LeaveError

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
_ALGORITHM = "HS256"


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        hash_password(password)  # spend the same time as a real check
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), dklen=32,
                                n=int(n), r=int(r), p=int(p))
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


@lru_cache(maxsize=1)
def demo_password_hash() -> str:
    """One hash shared by the seeded demo accounts (computed once per process)."""
    return hash_password(DEMO_PASSWORD)


@dataclass(frozen=True)
class Principal:
    employee_id: str
    name: str
    email: str
    role: str
    manager_id: str | None

    def to_dict(self) -> dict:
        return {"employee_id": self.employee_id, "name": self.name, "email": self.email,
                "role": self.role, "manager_id": self.manager_id}


class AuthService:
    def __init__(self, session_factory: sessionmaker, secret: str | None, ttl_s: int = 1800,
                 max_failures: int = 5, lockout_s: int = 300, now: Callable[[], float] = time.time):
        self._sessions = session_factory
        if secret is not None and len(secret.encode()) < 32:
            raise ValueError("HR_JWT_SECRET must be at least 32 bytes (e.g. python -c \"import secrets; "
                             "print(secrets.token_hex(32))\").")
        # No configured secret: random per process, so sessions end on restart.
        self._secret = secret or secrets.token_hex(32)
        self.ttl_s = ttl_s
        self._max_failures = max_failures
        self._lockout_s = lockout_s
        self._now = now
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    # ---------- login ----------

    def authenticate(self, username: str, password: str) -> Principal:
        key = (username or "").strip().lower()
        if not key or not password or len(key) > 200 or len(password) > 200:
            raise LeaveError("INVALID_CREDENTIALS", "Incorrect employee ID/email or password.", 401)
        self._check_lockout(key)
        with self._sessions() as session:
            employee = session.scalar(select(Employee).where(
                (func.lower(Employee.id) == key) | (func.lower(Employee.email) == key)))
            ok = verify_password(password, employee.password_hash if employee else None)
            if not ok or employee is None:
                self._record_failure(key)
                raise LeaveError("INVALID_CREDENTIALS", "Incorrect employee ID/email or password.", 401)
            with self._lock:
                self._failures.pop(key, None)
            return _principal(employee)

    def _check_lockout(self, key: str) -> None:
        with self._lock:
            recent = [t for t in self._failures.get(key, []) if self._now() - t < self._lockout_s]
            self._failures[key] = recent
            if len(recent) >= self._max_failures:
                wait = int(self._lockout_s - (self._now() - recent[0])) + 1
                raise LeaveError("ACCOUNT_LOCKED",
                                 f"Too many failed attempts. Try again in {wait} seconds.", 429)

    def _record_failure(self, key: str) -> None:
        with self._lock:
            self._failures.setdefault(key, []).append(self._now())

    # ---------- tokens ----------

    def issue_token(self, principal: Principal) -> str:
        now = int(self._now())
        return jwt.encode({"sub": principal.employee_id, "role": principal.role, "iat": now,
                           "exp": now + self.ttl_s, "jti": uuid.uuid4().hex}, self._secret, algorithm=_ALGORITHM)

    def principal_from_token(self, token: str | None) -> Principal:
        if not token:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        try:
            # Signature, algorithm, and required claims are checked by PyJWT;
            # time claims are checked below against this service's clock.
            claims = jwt.decode(token, self._secret, algorithms=[_ALGORITHM],
                                options={"require": ["sub", "exp", "iat"], "verify_exp": False,
                                         "verify_iat": False})
        except jwt.InvalidTokenError:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        now = self._now()
        if not isinstance(claims.get("iat"), int) or claims["iat"] > now + 30:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        if not isinstance(claims.get("exp"), int) or claims["exp"] <= now:
            raise LeaveError("SESSION_EXPIRED", "Your session has expired. Please sign in again.", 401)
        with self._sessions() as session:
            employee = session.get(Employee, claims["sub"])
            if employee is None:
                raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
            return _principal(employee)  # role always from the database


def _principal(employee: Employee) -> Principal:
    return Principal(employee.id, employee.name, employee.email, employee.role, employee.manager_id)
