import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from hr_assistant.api import create_app
from hr_assistant.app_factory import build_components
from hr_assistant.config import Settings
from hr_assistant.db import DEMO_PASSWORD

TODAY = date(2026, 12, 1)


class FakeLLM:
    """Stands in for ``ollama.Client``. Script it per test with ``router`` / ``rag``.

    Each attribute is a dict to return as JSON, an Exception to raise, or a raw
    string to return unparsed (to simulate malformed model output).
    """

    def __init__(self):
        self.router = {"intent": "other", "date_text": None, "days": None, "reason": None}
        self.rag = {"sentence_ids": []}
        self.calls = []

    def chat(self, model, messages, format=None, options=None, **_):
        kind = "router" if format and "intent" in format.get("properties", {}) else "rag"
        self.calls.append({"kind": kind, "messages": messages})
        value = getattr(self, kind)
        if callable(value) and not isinstance(value, dict):
            value = value(messages)
        if isinstance(value, Exception):
            raise value
        return {"message": {"content": value if isinstance(value, str) else json.dumps(value)}}

    def calls_of(self, kind):
        return [c for c in self.calls if c["kind"] == kind]


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def settings(tmp_path):
    return Settings(database_url="sqlite://", trace_path=tmp_path / "traces.jsonl",
                    confirmation_secret="test-secret", ollama_model="fake-model",
                    jwt_secret="test-jwt-secret-at-least-32-bytes-long")


@pytest.fixture
def components(settings, fake_llm):
    built = build_components(settings, llm_client=fake_llm, today=lambda: TODAY)
    yield built
    built.engine.dispose()


class Clock:
    """A clock tests can move forward: ``clock.now += 301``."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def app(settings, fake_llm, clock):
    application = create_app(settings, llm_client=fake_llm, today=lambda: TODAY, clock=clock)
    yield application
    application.state.components.engine.dispose()


@pytest.fixture
def client_for(app):
    """Return a signed-in TestClient (own cookie jar) and its CSRF header."""
    clients = []

    def make(username=None, password=DEMO_PASSWORD):
        client = TestClient(app)
        clients.append(client)
        if username is None:
            return client, {}
        response = client.post("/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return client, {"X-CSRF-Token": client.cookies.get("hr_csrf")}

    yield make
    for client in clients:
        client.close()
