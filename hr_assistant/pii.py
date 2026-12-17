"""Mask employee IDs and email addresses before anything is logged.

Extends the Day16 regexes: matching is case-insensitive, emails are masked
before IDs (so ``e101@example.com`` is one email, not an ID plus a fragment),
and structured values are masked recursively.
"""

import hashlib
import hmac
import re
from typing import Any

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
EMPLOYEE_ID_RE = re.compile(r"\b[Ee]\d{3,4}\b")
EMAIL_MASK = "[EMAIL]"
EMPLOYEE_ID_MASK = "[EMPLOYEE_ID]"


def mask_text(text: str) -> str:
    text = EMAIL_RE.sub(EMAIL_MASK, text)
    return EMPLOYEE_ID_RE.sub(EMPLOYEE_ID_MASK, text)


def mask_value(value: Any) -> Any:
    """Return a copy of ``value`` with every string masked, including dict keys."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {mask_value(k) if isinstance(k, str) else k: mask_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_value(v) for v in value]
    return value


def pseudonymize(employee_id: str | None, secret: str) -> str | None:
    """Stable keyed pseudonym so audit events can be correlated without raw IDs."""
    if not employee_id:
        return None
    digest = hmac.new(secret.encode(), employee_id.strip().upper().encode(), hashlib.sha256)
    return "emp_" + digest.hexdigest()[:12]
