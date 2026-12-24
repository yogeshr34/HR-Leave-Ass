"""Running the app for others: sign-in rate limiting and data retention.

- ``RateLimiter`` caps sign-in attempts per client IP address, across all
  accounts, so one address cannot try a password against many accounts. It
  lives in memory, which suits the single server process this app runs as.
- ``Maintenance`` deletes masked traces and chat sessions older than
  ``HR_RETENTION_DAYS``, at start-up and then at most every few hours, from
  inside ordinary requests (no background thread to manage).
"""

import logging
import threading
import time
from collections import OrderedDict, deque
from typing import Callable

logger = logging.getLogger("hr_assistant")


class RateLimiter:
    """At most ``limit`` attempts per key in any ``window_s`` seconds. ``limit=0`` disables it."""

    def __init__(self, limit: int, window_s: int, now: Callable[[], float] = time.time, max_keys: int = 10_000):
        self.limit, self.window_s = limit, window_s
        self._now = now
        self._hits: OrderedDict[str, deque] = OrderedDict()
        self._max_keys = max_keys
        self._lock = threading.Lock()

    def hit(self, key: str) -> int:
        """Record an attempt. Returns 0 if it is allowed, else the seconds to wait."""
        if self.limit <= 0:
            return 0
        now = self._now()
        with self._lock:
            hits = self._hits.pop(key, None) or deque()
            while hits and hits[0] <= now - self.window_s:
                hits.popleft()
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return max(1, int(hits[0] + self.window_s - now) + 1)
            hits.append(now)
            self._hits[key] = hits  # most recently used last
            while len(self._hits) > self._max_keys:
                self._hits.popitem(last=False)  # forget the address seen longest ago
            return 0


class Maintenance:
    """Delete traces and chat sessions older than the retention period."""

    def __init__(self, components, retention_days: int, now: Callable[[], float] = time.time,
                 every_s: int = 6 * 3600):
        self._components = components
        self._retention_s = retention_days * 86400
        self._now = now
        self._every_s = every_s
        self._last_run: float | None = None
        self._lock = threading.Lock()

    def run(self) -> dict:
        if self._retention_s <= 0:
            return {"traces_deleted": 0, "chats_deleted": 0}
        cutoff = self._now() - self._retention_s
        result = {"traces_deleted": self._components.tracer.prune(cutoff),
                  "chats_deleted": self._components.assistant.prune(cutoff)}
        self._last_run = self._now()
        if any(result.values()):
            logger.info("Retention clean-up: %s", result)
        return result

    def maybe_run(self) -> None:
        """Run if the last run was long enough ago. Never lets a failure break a request."""
        if self._last_run is not None and self._now() - self._last_run < self._every_s:
            return
        if not self._lock.acquire(blocking=False):
            return  # another request is already running it
        try:
            self.run()
        except Exception as error:  # pragma: no cover - logged, retried next time
            logger.warning("Retention clean-up failed: %s", error)
            self._last_run = self._now()
        finally:
            self._lock.release()
