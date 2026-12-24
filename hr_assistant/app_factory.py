"""Wire settings, storage, service, RAG, and assistant together once."""

import time
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from typing import Any, Callable

from sqlalchemy.engine import Engine

from .assistant import HRAssistant
from .auth import AuthService
from .config import Settings
from .confirmation import ConfirmationSigner
from .db import init_db, make_engine, make_session_factory
from .leave_service import LeaveService
from .policy_rag import PolicyQA
from .tracing import Tracer


@dataclass
class Components:
    settings: Settings
    engine: Engine
    service: LeaveService
    policy_qa: PolicyQA
    assistant: HRAssistant
    tracer: Tracer
    auth: AuthService


def build_components(settings: Settings | None = None, *, llm_client: Any = None,
                     today: Callable[[], date] = date.today, seed: bool = True,
                     clock: Callable[[], float] = time.time) -> Components:
    settings = settings or Settings.from_env()
    engine = make_engine(settings.database_url)
    init_db(engine, seed=seed, today=today())

    if llm_client is not None:
        client_factory = lambda: llm_client  # noqa: E731 - injected (tests, alternative backends)
    else:
        @lru_cache(maxsize=1)
        def client_factory():
            import ollama
            return ollama.Client(timeout=settings.ollama_timeout_s)

    tracer = Tracer(settings.trace_path)
    service = LeaveService(make_session_factory(engine),
                           ConfirmationSigner(settings.confirmation_secret, settings.confirmation_ttl_s),
                           settings.pseudonym_secret, today=today)
    policy_qa = PolicyQA(settings.handbook_path, settings.ollama_model, client_factory,
                         top_k=settings.retrieval_top_k)
    checkpointer = (HRAssistant.sqlite_checkpointer(settings.chat_state_path)
                    if settings.chat_state_path else None)  # None: in memory
    assistant = HRAssistant(service, policy_qa, client_factory, settings.ollama_model, tracer, today=today,
                            checkpointer=checkpointer)
    auth = AuthService(make_session_factory(engine), settings.jwt_secret, settings.session_ttl_s, now=clock,
                       pseudonym_secret=settings.pseudonym_secret)
    return Components(settings, engine, service, policy_qa, assistant, tracer, auth)
