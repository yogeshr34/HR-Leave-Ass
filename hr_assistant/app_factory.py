"""Wire settings, storage, service, RAG, and assistant together once."""

import logging
import time
from dataclasses import dataclass, field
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
from .operations import Maintenance, RateLimiter
from .policy_rag import PolicyQA
from .tracing import Tracer

logger = logging.getLogger("hr_assistant")


class ConfigurationError(RuntimeError):
    """The settings are not safe for HR_ENV=production."""


@dataclass
class Components:
    settings: Settings
    engine: Engine
    service: LeaveService
    policy_qa: PolicyQA
    assistant: HRAssistant
    tracer: Tracer
    auth: AuthService
    login_limiter: RateLimiter | None = None
    maintenance: Maintenance | None = field(default=None, repr=False)

    def close(self) -> None:
        self.assistant.close()
        self.engine.dispose()


def build_components(settings: Settings | None = None, *, llm_client: Any = None,
                     today: Callable[[], date] = date.today, seed: bool | None = None,
                     clock: Callable[[], float] = time.time, check_demo_passwords: bool = True) -> Components:
    """``check_demo_passwords=False`` is for the admin command, which is how those passwords get reset."""
    settings = settings or Settings.from_env()
    if settings.is_production and (problems := settings.production_problems()):
        raise ConfigurationError("Refusing to start with HR_ENV=production:\n- " + "\n- ".join(problems))
    engine = make_engine(settings.database_url)
    init_db(engine, seed=settings.demo_accounts if seed is None else seed, today=today())

    if llm_client is not None:
        client_factory = lambda: llm_client  # noqa: E731 - injected (tests, alternative backends)
    else:
        @lru_cache(maxsize=1)
        def client_factory():
            import ollama  # reads OLLAMA_HOST, e.g. http://ollama:11434 in docker-compose
            return ollama.Client(timeout=settings.ollama_timeout_s)

    tracer = Tracer(settings.trace_path, now=clock)
    service = LeaveService(make_session_factory(engine),
                           ConfirmationSigner(settings.confirmation_secret, settings.confirmation_ttl_s),
                           settings.pseudonym_secret, today=today)
    policy_qa = PolicyQA(settings.handbook_path, settings.ollama_model, client_factory,
                         top_k=settings.retrieval_top_k)
    checkpointer = (HRAssistant.sqlite_checkpointer(settings.chat_state_path)
                    if settings.chat_state_path else None)  # None: in memory
    assistant = HRAssistant(service, policy_qa, client_factory, settings.ollama_model, tracer, today=today,
                            checkpointer=checkpointer, now=clock)
    auth = AuthService(make_session_factory(engine), settings.jwt_secret, settings.session_ttl_s, now=clock,
                       pseudonym_secret=settings.pseudonym_secret)
    components = Components(settings, engine, service, policy_qa, assistant, tracer, auth,
                            login_limiter=RateLimiter(settings.login_ip_limit, settings.login_ip_window_s, now=clock))

    if settings.is_production and check_demo_passwords:
        demo = auth.accounts_with_demo_password()
        if demo and not settings.demo_accounts:
            components.close()
            raise ConfigurationError(
                f"Refusing to start with HR_ENV=production: {', '.join(demo)} still use the published demo "
                "password. Reset them (python -m hr_assistant.admin reset-password --id ...), or set "
                "HR_DEMO_ACCOUNTS=true if this is meant to be a public demo.")
        if demo:
            logger.warning("Public demo mode: %d demo accounts use the published password.", len(demo))

    components.maintenance = Maintenance(components, settings.retention_days, now=clock)
    components.maintenance.run()
    return components
