"""Password login, server-side JWT sessions, and password management.

- Passwords are hashed with scrypt (standard library), salted per hash and
  compared in constant time. Unknown accounts still run a hash so response
  times do not reveal which IDs exist.
- Tokens are HS256 JWTs carrying ``sub`` (employee ID), ``role``, ``iat``,
  ``exp``, and ``jti``. Every token also has a row in ``auth_sessions``, and a
  token is accepted only while its row exists and is not revoked. That makes
  sign-out, "sign out everywhere", and password changes end sessions at once,
  even for a copied token.
- The role in a token is only a hint for the UI: every authorization decision
  re-reads the role from the database, so a demotion takes effect immediately.
- Repeated failures lock an account for a while. Counts live in
  ``login_throttle`` (so they survive restarts and are shared by every server
  process), keyed by a hash rather than the typed username.
- HR can reset a password to a one-time temporary password. The employee must
  then choose a new one before doing anything else.
- Sign-ins, failures, lockouts, sign-outs, and password changes are written to
  ``audit_events`` with pseudonymous IDs.

A production system would use the organization's identity provider (OIDC/SAML
SSO) with MFA instead of local passwords.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

import jwt
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from .db import DEMO_PASSWORD, AuditEvent, AuthSession, Employee, LoginThrottle
from .errors import LeaveError
from .pii import pseudonymize

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
_ALGORITHM = "HS256"
MIN_PASSWORD_LENGTH = 12
# No 0/O or 1/l/i, so a temporary password can be read out or copied by hand.
_TEMP_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

_BAD_CREDENTIALS = ("INVALID_CREDENTIALS", "Incorrect employee ID/email or password.", 401)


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


def check_new_password(password: str, employee_id: str, email: str) -> None:
    """Length-based rules, as NIST SP 800-63B recommends, plus a few obvious bad choices.

    There are no "one uppercase, one symbol" rules: they make passwords harder
    to remember without making them much harder to guess.
    """
    def reject(message: str):
        raise LeaveError("WEAK_PASSWORD", message, 400)

    if len(password) < MIN_PASSWORD_LENGTH:
        reject(f"Use at least {MIN_PASSWORD_LENGTH} characters. A few unrelated words work well.")
    if len(password) > 200:
        reject("Use at most 200 characters.")
    lowered = password.lower()
    if lowered == DEMO_PASSWORD:
        reject("That is the published demo password. Choose your own.")
    if employee_id.lower() in lowered or email.split("@")[0].lower() in lowered:
        reject("Don't include your employee ID or email in your password.")
    if len(set(lowered)) < 5:
        reject("That password repeats too few characters. Try a few unrelated words.")


def new_temporary_password() -> str:
    """12 random characters (about 59 bits), shown as xxxx-xxxx-xxxx."""
    chars = "".join(secrets.choice(_TEMP_ALPHABET) for _ in range(12))
    return "-".join(chars[i:i + 4] for i in range(0, 12, 4))


@dataclass(frozen=True)
class Principal:
    employee_id: str
    name: str
    email: str
    role: str
    manager_id: str | None
    must_change_password: bool = False
    session_id: str | None = None  # the token's jti; not sent to the browser

    def to_dict(self) -> dict:
        return {"employee_id": self.employee_id, "name": self.name, "email": self.email,
                "role": self.role, "manager_id": self.manager_id,
                "must_change_password": self.must_change_password}


class AuthService:
    def __init__(self, session_factory: sessionmaker, secret: str | None, ttl_s: int = 1800,
                 max_failures: int = 5, lockout_s: int = 300, now: Callable[[], float] = time.time,
                 pseudonym_secret: str = "demo-auth-pseudonyms"):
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
        self._pseudonym_secret = pseudonym_secret

    def _clock(self) -> int:
        return int(self._now())

    # ---------- sign-in ----------

    def authenticate(self, username: str, password: str) -> Principal:
        typed = (username or "").strip().lower()
        if not typed or not password or len(typed) > 200 or len(password) > 200:
            raise LeaveError(*_BAD_CREDENTIALS)

        with self._sessions.begin() as session:
            employee = session.scalar(select(Employee).where(
                (func.lower(Employee.id) == typed) | (func.lower(Employee.email) == typed)))
            employee_id = employee.id if employee else None
            stored_hash = employee.password_hash if employee else None
            # One counter per account, whether it is named by ID or email.
            key = self._throttle_key(employee_id, typed)
            wait = self._seconds_locked(session, key)
            if wait:
                self._audit(session, "auth.login", "locked", subject_id=employee_id)
        if wait:
            raise LeaveError("ACCOUNT_LOCKED", f"Too many failed attempts. Try again in {wait} seconds.", 429)

        ok = verify_password(password, stored_hash)  # slow on purpose: outside the write transaction

        with self._sessions.begin() as session:
            if not ok or employee_id is None:
                self._record_failure(session, key)
                self._audit(session, "auth.login", "rejected", subject_id=employee_id,
                            detail={"reason": "bad_password" if employee_id else "unknown_account"})
            else:
                session.execute(delete(LoginThrottle).where(LoginThrottle.key_hash == key))
                self._audit(session, "auth.login", "success", actor_id=employee_id)
                return _principal(session.get(Employee, employee_id))
        raise LeaveError(*_BAD_CREDENTIALS)

    def _throttle_key(self, employee_id: str | None, typed: str) -> str:
        raw = f"employee:{employee_id.lower()}" if employee_id else f"unknown:{typed}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def _seconds_locked(self, session: Session, key: str) -> int:
        row = session.get(LoginThrottle, key)
        now = self._clock()
        if row is None or row.locked_until is None or row.locked_until <= now:
            return 0
        return row.locked_until - now

    def _record_failure(self, session: Session, key: str) -> None:
        now = self._clock()
        row = session.get(LoginThrottle, key)
        if row is None:
            session.add(LoginThrottle(key_hash=key, failures=1, window_started_at=now))
            return
        if now - row.window_started_at >= self._lockout_s or (row.locked_until and row.locked_until <= now):
            row.failures, row.window_started_at, row.locked_until = 1, now, None  # start a new window
            return
        row.failures += 1
        if row.failures >= self._max_failures:
            row.locked_until = now + self._lockout_s

    # ---------- sessions ----------

    def issue_token(self, principal: Principal, kind: str = "browser") -> str:
        now = self._clock()
        session_id = uuid.uuid4().hex
        with self._sessions.begin() as session:
            session.execute(delete(AuthSession).where(AuthSession.expires_at <= now))  # keep the table small
            session.add(AuthSession(id=session_id, employee_id=principal.employee_id, kind=kind,
                                    created_at=now, expires_at=now + self.ttl_s))
        return jwt.encode({"sub": principal.employee_id, "role": principal.role, "iat": now,
                           "exp": now + self.ttl_s, "jti": session_id}, self._secret, algorithm=_ALGORITHM)

    def _claims(self, token: str | None) -> dict:
        if not token:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        try:
            # Signature, algorithm, and required claims are checked by PyJWT;
            # time claims are checked below against this service's clock.
            claims = jwt.decode(token, self._secret, algorithms=[_ALGORITHM],
                                options={"require": ["sub", "exp", "iat", "jti"], "verify_exp": False,
                                         "verify_iat": False})
        except jwt.InvalidTokenError:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        if not isinstance(claims.get("jti"), str) or not isinstance(claims.get("sub"), str):
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        return claims

    def principal_from_token(self, token: str | None) -> Principal:
        claims = self._claims(token)
        now = self._now()
        if not isinstance(claims.get("iat"), int) or claims["iat"] > now + 30:
            raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
        if not isinstance(claims.get("exp"), int) or claims["exp"] <= now:
            raise LeaveError("SESSION_EXPIRED", "Your session has expired. Please sign in again.", 401)
        with self._sessions() as session:
            row = session.get(AuthSession, claims["jti"])
            if row is None or row.employee_id != claims["sub"] or row.expires_at <= now:
                raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
            if row.revoked_at is not None:
                raise LeaveError("SESSION_ENDED", "You were signed out. Please sign in again.", 401)
            employee = session.get(Employee, claims["sub"])
            if employee is None:
                raise LeaveError("UNAUTHENTICATED", "Please sign in.", 401)
            return _principal(employee, session_id=row.id)  # role always from the database

    def revoke_token(self, token: str | None) -> bool:
        """Sign out one token. Expired or unknown tokens are ignored."""
        try:
            claims = self._claims(token)
        except LeaveError:
            return False
        with self._sessions.begin() as session:
            ended = session.execute(update(AuthSession).where(
                AuthSession.id == claims["jti"], AuthSession.employee_id == claims["sub"],
                AuthSession.revoked_at.is_(None)).values(revoked_at=self._clock())).rowcount
            if ended:
                self._audit(session, "auth.logout", "success", actor_id=claims["sub"])
        return bool(ended)

    def revoke_all(self, principal: Principal) -> int:
        """Sign out every session of this user, including the current one."""
        with self._sessions.begin() as session:
            ended = self._end_sessions(session, principal.employee_id)
            self._audit(session, "auth.logout_all", "success", actor_id=principal.employee_id,
                        detail={"sessions_ended": ended})
        return ended

    def _end_sessions(self, session: Session, employee_id: str, keep: str | None = None) -> int:
        query = update(AuthSession).where(AuthSession.employee_id == employee_id,
                                          AuthSession.revoked_at.is_(None))
        if keep:
            query = query.where(AuthSession.id != keep)
        return session.execute(query.values(revoked_at=self._clock())).rowcount

    # ---------- passwords ----------

    def change_password(self, principal: Principal, current: str, new: str) -> Principal:
        """Change your own password. Other sessions end; this one continues."""
        key = self._throttle_key(principal.employee_id, "")
        with self._sessions.begin() as session:
            wait = self._seconds_locked(session, key)
            stored_hash = session.get(Employee, principal.employee_id).password_hash
        if wait:
            raise LeaveError("ACCOUNT_LOCKED", f"Too many failed attempts. Try again in {wait} seconds.", 429)

        # A wrong current password counts towards the lockout, so a stolen
        # session cannot be used to guess the password.
        if not verify_password(current, stored_hash):
            with self._sessions.begin() as session:
                self._record_failure(session, key)
                self._audit(session, "auth.password_change", "rejected", actor_id=principal.employee_id,
                            detail={"reason": "wrong_current_password"})
            raise LeaveError("WRONG_PASSWORD", "Your current password is incorrect.", 400)
        if new == current:
            raise LeaveError("WEAK_PASSWORD", "Choose a password different from your current one.", 400)
        check_new_password(new, principal.employee_id, principal.email)
        new_hash = hash_password(new)

        with self._sessions.begin() as session:
            employee = session.get(Employee, principal.employee_id)
            employee.password_hash, employee.must_change_password = new_hash, False
            ended = self._end_sessions(session, employee.id, keep=principal.session_id)
            session.execute(delete(LoginThrottle).where(LoginThrottle.key_hash == key))
            self._audit(session, "auth.password_change", "success", actor_id=employee.id,
                        detail={"other_sessions_ended": ended})
            return _principal(employee, session_id=principal.session_id)

    def reset_password(self, actor: Principal, employee_id: str) -> str:
        """HR only: set a one-time temporary password and end the employee's sessions."""
        temporary = new_temporary_password()
        new_hash = hash_password(temporary)
        with self._sessions.begin() as session:
            actor_row = session.get(Employee, actor.employee_id)
            if actor_row is None or actor_row.role != "hr":
                self._audit(session, "auth.password_reset", "rejected", actor_id=actor.employee_id,
                            subject_id=employee_id, detail={"reason": "not_hr"})
                error = LeaveError("FORBIDDEN", "Only HR can reset passwords.", 403)
            elif employee_id.upper() == actor.employee_id.upper():
                error = LeaveError("OWN_ACCOUNT", "Use Change password for your own account.", 400)
            elif (target := session.get(Employee, employee_id.upper())) is None:
                error = LeaveError("NOT_FOUND", "No employee with that ID.", 404)
            else:
                error = None
                target.password_hash, target.must_change_password = new_hash, True
                ended = self._end_sessions(session, target.id)
                session.execute(delete(LoginThrottle).where(
                    LoginThrottle.key_hash == self._throttle_key(target.id, "")))
                self._audit(session, "auth.password_reset", "success", actor_id=actor.employee_id,
                            subject_id=target.id, detail={"sessions_ended": ended})
        if error:
            raise error
        return temporary

    # ---------- operator commands (python -m hr_assistant.admin) ----------

    def create_account(self, employee_id: str, name: str, email: str, role: str,
                       manager_id: str | None, opening_balance: int, year: int) -> str:
        """Add a real (non-demo) employee with a temporary password they must change."""
        from .db import ROLES, LedgerEntry  # local import keeps auth's dependencies small
        employee_id, email = employee_id.strip().upper(), email.strip().lower()
        if role not in ROLES:
            raise LeaveError("VALIDATION_ERROR", f"Role must be one of {', '.join(ROLES)}.", 400)
        temporary = new_temporary_password()
        new_hash = hash_password(temporary)
        with self._sessions.begin() as session:
            if session.get(Employee, employee_id) is not None:
                raise LeaveError("EMPLOYEE_EXISTS", f"{employee_id} already exists.", 409)
            if session.scalar(select(Employee.id).where(func.lower(Employee.email) == email)):
                raise LeaveError("EMPLOYEE_EXISTS", "That email is already used.", 409)
            if manager_id and session.get(Employee, manager_id.upper()) is None:
                raise LeaveError("NOT_FOUND", f"No manager with ID {manager_id.upper()}.", 404)
            session.add(Employee(id=employee_id, name=name.strip(), email=email, role=role,
                                 manager_id=manager_id.upper() if manager_id else None,
                                 password_hash=new_hash, must_change_password=True, is_fictional=False))
            session.flush()
            session.add(LedgerEntry(employee_id=employee_id, entry_type="opening", delta=opening_balance,
                                    year=year, note=f"Opening balance for {year}"))
            self._audit(session, "admin.create_account", "success", subject_id=employee_id,
                        detail={"role": role, "via": "cli"})
        return temporary

    def operator_reset_password(self, employee_id: str) -> str:
        """Reset any password from the server console, e.g. when no HR account can sign in."""
        temporary = new_temporary_password()
        new_hash = hash_password(temporary)
        with self._sessions.begin() as session:
            target = session.get(Employee, employee_id.strip().upper())
            if target is None:
                raise LeaveError("NOT_FOUND", "No employee with that ID.", 404)
            target.password_hash, target.must_change_password = new_hash, True
            ended = self._end_sessions(session, target.id)
            session.execute(delete(LoginThrottle).where(LoginThrottle.key_hash == self._throttle_key(target.id, "")))
            self._audit(session, "auth.password_reset", "success", subject_id=target.id,
                        detail={"sessions_ended": ended, "via": "cli"})
        return temporary

    def accounts_with_demo_password(self) -> list[str]:
        """Demo account IDs whose password is still the published demo password."""
        from .db import DEMO_EMPLOYEES
        with self._sessions() as session:
            rows = session.execute(select(Employee.id, Employee.password_hash).where(
                Employee.id.in_([row[0] for row in DEMO_EMPLOYEES]))).all()
        return [i for i, stored in rows if stored and verify_password(DEMO_PASSWORD, stored)]

    # ---------- audit ----------

    def _audit(self, session: Session, event_type: str, outcome: str, *, actor_id: str | None = None,
               subject_id: str | None = None, detail: dict | None = None) -> None:
        session.add(AuditEvent(event_type=event_type, outcome=outcome,
                               actor=pseudonymize(actor_id, self._pseudonym_secret),
                               subject=pseudonymize(subject_id or actor_id, self._pseudonym_secret),
                               detail=json.dumps(detail or {})))


def _principal(employee: Employee, session_id: str | None = None) -> Principal:
    return Principal(employee.id, employee.name, employee.email, employee.role, employee.manager_id,
                     bool(employee.must_change_password), session_id)
