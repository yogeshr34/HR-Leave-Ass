"""Local JSONL traces. Every string is masked when the trace is written."""

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .pii import mask_value

logger = logging.getLogger("hr_assistant")


class Trace:
    def __init__(self, name: str, attrs: dict[str, Any]):
        self.trace_id = uuid.uuid4().hex
        self.name = name
        self.attrs = dict(attrs)
        self.spans: list[dict[str, Any]] = []
        self.status = "ok"
        self.error: str | None = None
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
            "trace_id": self.trace_id, "name": self.name, "status": self.status,
            "error": self.error, "attrs": self.attrs, "spans": self.spans,
            "duration_ms": round((time.perf_counter() - self._start) * 1000, 2),
        })


class Tracer:
    """Write one masked JSON line per trace. ``path=None`` keeps traces in memory only."""

    def __init__(self, path: Path | None = None, keep_last: int = 50):
        self.path = Path(path) if path else None
        self.recent: list[dict[str, Any]] = []
        self._keep_last = keep_last
        self._lock = threading.Lock()

    @contextmanager
    def trace(self, name: str, **attrs: Any) -> Iterator[Trace]:
        trace = Trace(name, attrs)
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
