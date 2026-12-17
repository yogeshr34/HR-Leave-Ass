"""Signed confirmation tokens that bind a write to the exact details previewed.

A token proves the details passed through ``preview`` and were not changed
afterwards. It cannot prove that a human read them: the caller (API client,
chat UI, or MCP host) is responsible for showing the preview to the user.
"""

import hashlib
import hmac
import json
import secrets
import time
from typing import Callable

from .errors import LeaveError
from .schemas import LeaveRequestIn

_VERSION = "v1"


def request_fingerprint(req: LeaveRequestIn) -> str:
    canonical = json.dumps(
        {"employee_id": req.employee_id, "start_date": req.start_date.isoformat(),
         "days": req.days, "reason": req.reason},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ConfirmationSigner:
    def __init__(self, secret: str | None, ttl_s: int = 600, now: Callable[[], float] = time.time):
        self._key = (secret or secrets.token_hex(32)).encode()
        self._ttl_s = ttl_s
        self._now = now

    def _sign(self, fingerprint: str, expires_at: int) -> str:
        message = f"{_VERSION}.{expires_at}.{fingerprint}".encode()
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def issue(self, req: LeaveRequestIn) -> tuple[str, int]:
        expires_at = int(self._now()) + self._ttl_s
        return f"{_VERSION}.{expires_at}.{self._sign(request_fingerprint(req), expires_at)}", expires_at

    def verify(self, token: str | None, req: LeaveRequestIn) -> None:
        if not token:
            raise LeaveError("CONFIRMATION_REQUIRED",
                             "Preview the request and confirm it before submitting.", 428)
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _VERSION or not parts[1].isdigit():
            raise LeaveError("CONFIRMATION_INVALID", "The confirmation token is malformed.", 400)
        expires_at = int(parts[1])
        expected = self._sign(request_fingerprint(req), expires_at)
        if not hmac.compare_digest(expected, parts[2]):
            raise LeaveError("CONFIRMATION_INVALID",
                             "The confirmation does not match these request details. Preview again.", 400)
        if self._now() > expires_at:
            raise LeaveError("CONFIRMATION_EXPIRED", "The confirmation has expired. Preview again.", 400)
