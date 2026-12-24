"""Local JSONL traces. Every string is masked when the trace is written."""

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .pii import mask_value

logger = logging.getLogger("hr_assistant")


class Trace:
    def __init__(self, name: str, attrs: dict[str, Any], started: float | None = None):
        self.trace_id = uuid.uuid4().hex
        self.name = name
        self.attrs = dict(attrs)
        self.spans: list[dict[str, Any]] = []
        self.status = "ok"
        self.error: str | None = None
        self.started_at = datetime.fromtimestamp(time.time() if started is None else started,
                                                 timezone.utc).isoformat(timespec="seconds")
        self._start = time.perf_counter()

    def set(self, **attrs: Any) -> None:
        self.attrs.update(attrs)

    @contextmanager
    def span(self, name: str, **attrs: Any) -> Iterator[dict[str, Any]]:
        record = {"name": name, "attrs": dict(attrs), "status": "ok"}
        start = time.perf_counter()
        try:
            yield record["attrs"]
        except Exception as error:
            record.update(status="error", error=f"{type(error).__name__}: {error}")
            raise
        finally:
            record["duration_ms"] = round((time.perf_counter() - start) * 1000, 2)
            self.spans.append(record)

    def to_dict(self) -> dict[str, Any]:
        return mask_value({
            "trace_id": self.trace_id, "started_at": self.started_at, "name": self.name, "status": self.status,
            "error": self.error, "attrs": self.attrs, "spans": self.spans,
            "duration_ms": round((time.perf_counter() - self._start) * 1000, 2),
        })


class Tracer:
    """Write one masked JSON line per trace. ``path=None`` keeps traces in memory only."""

    def __init__(self, path: Path | None = None, keep_last: int = 50, now: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.recent: list[dict[str, Any]] = []
        self._keep_last = keep_last
        self._now = now
        self._lock = threading.Lock()

    @contextmanager
    def trace(self, name: str, **attrs: Any) -> Iterator[Trace]:
        trace = Trace(name, attrs, started=self._now())
        try:
            yield trace
        except Exception as error:
            trace.status, trace.error = "error", f"{type(error).__name__}: {error}"
            raise
        finally:
            self._write(trace.to_dict())

    def _write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, default=str, ensure_ascii=False)
        with self._lock:
            self.recent = (self.recent + [record])[-self._keep_last:]
            if self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
                except OSError as error:  # tracing must never break a request
                    logger.warning("Could not write trace: %s", error)

    def prune(self, cutoff: float) -> int:
        """Delete traces that started before ``cutoff`` (Unix seconds). Returns how many."""
        if not self.path or not self.path.exists():
            return 0
        with self._lock:
            kept, deleted = [], 0
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    started = datetime.fromisoformat(json.loads(line)["started_at"]).timestamp()
                except (ValueError, KeyError, TypeError):
                    started = 0.0  # unreadable, or written before traces had a time: treat as old
                if started >= cutoff:
                    kept.append(line)
                else:
                    deleted += 1
            if deleted:
                temporary = self.path.with_suffix(".tmp")
                temporary.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
                temporary.replace(self.path)
            return deleted
