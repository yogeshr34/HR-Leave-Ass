"""Runtime settings, read from environment variables with demo defaults."""

import os
from dataclasses import dataclass
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent


@dataclass(frozen=True)
class Settings:
    database_url: str = f"sqlite:///{(PACKAGE_DIR / 'hr_demo.db').as_posix()}"
    handbook_path: Path = PACKAGE_DIR / "data" / "leave_handbook.md"
    trace_path: Path | None = PACKAGE_DIR / "logs" / "traces.jsonl"
    # LangGraph checkpoints of chat sessions. None keeps them in memory (lost on
    # restart); from_env() defaults to a SQLite file next to the demo database.
    chat_state_path: Path | None = None
    ollama_model: str = "llama3.2"
    ollama_timeout_s: float = 60.0
    retrieval_top_k: int = 3
    # Demo-only defaults. A missing confirmation secret means a random one per
    # process, so confirmation tokens stop working after a restart.
    confirmation_secret: str | None = None
    confirmation_ttl_s: int = 600
    pseudonym_secret: str = "demo-only-pseudonym-key"
    # JWT signing key. Missing means a random key per process: everyone is
    # signed out when the server restarts.
    jwt_secret: str | None = None
    session_ttl_s: int = 1800
    # Set True when served over HTTPS so the session cookie is never sent in clear text.
    cookie_secure: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        defaults = cls()
        trace = os.getenv("HR_TRACE_PATH")
        chat_state = os.getenv("HR_CHAT_STATE_PATH", str(PACKAGE_DIR / "chat_state.db"))
        return cls(
            database_url=os.getenv("HR_DATABASE_URL", defaults.database_url),
            handbook_path=Path(os.getenv("HR_HANDBOOK_PATH", defaults.handbook_path)),
            trace_path=Path(trace) if trace else defaults.trace_path,
            # HR_CHAT_STATE_PATH="" keeps chat sessions in memory only.
            chat_state_path=Path(chat_state) if chat_state else None,
            ollama_model=os.getenv("OLLAMA_MODEL", defaults.ollama_model),
            ollama_timeout_s=float(os.getenv("HR_OLLAMA_TIMEOUT_S", defaults.ollama_timeout_s)),
            retrieval_top_k=int(os.getenv("HR_RETRIEVAL_TOP_K", defaults.retrieval_top_k)),
            confirmation_secret=os.getenv("HR_CONFIRMATION_SECRET") or None,
            confirmation_ttl_s=int(os.getenv("HR_CONFIRMATION_TTL_S", defaults.confirmation_ttl_s)),
            pseudonym_secret=os.getenv("HR_PSEUDONYM_SECRET", defaults.pseudonym_secret),
            jwt_secret=os.getenv("HR_JWT_SECRET") or None,
            session_ttl_s=int(os.getenv("HR_SESSION_TTL_S", defaults.session_ttl_s)),
            cookie_secure=os.getenv("HR_COOKIE_SECURE", "false").lower() == "true",
        )
