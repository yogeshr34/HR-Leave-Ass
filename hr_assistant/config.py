"""Runtime settings, read from environment variables with demo defaults.

``HR_ENV=production`` turns the demo defaults into errors: the app refuses to
start until the secrets are set and cookies are HTTPS-only (see
``Settings.production_problems``).
"""

import os
from dataclasses import dataclass
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent
DEMO_PSEUDONYM_SECRET = "demo-only-pseudonym-key"
MIN_SECRET_BYTES = 32


def _flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None or value == "" else value.strip().lower() == "true"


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
    pseudonym_secret: str = DEMO_PSEUDONYM_SECRET
    # JWT signing key. Missing means a random key per process: everyone is
    # signed out when the server restarts.
    jwt_secret: str | None = None
    session_ttl_s: int = 1800
    # Set True when served over HTTPS so the session cookie is never sent in clear text.
    cookie_secure: bool = False
    # "development" or "production".
    environment: str = "development"
    # Seed the fictional demo accounts (shared published password) and demo holidays.
    demo_accounts: bool = True
    # Masked traces and chat sessions older than this are deleted. 0 keeps them forever.
    retention_days: int = 30
    # Sign-in attempts allowed per client IP address in each window (all accounts together).
    login_ip_limit: int = 20
    login_ip_window_s: int = 300
    backup_dir: Path = PACKAGE_DIR / "backups"
    backup_keep: int = 7

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def production_problems(self) -> list[str]:
        """What must change before this configuration may run with HR_ENV=production."""
        problems = []
        for name, value in (("HR_JWT_SECRET", self.jwt_secret), ("HR_CONFIRMATION_SECRET", self.confirmation_secret),
                            ("HR_PSEUDONYM_SECRET", self.pseudonym_secret)):
            if not value or value == DEMO_PSEUDONYM_SECRET or len(value.encode()) < MIN_SECRET_BYTES:
                problems.append(f"Set {name} to a random value of at least {MIN_SECRET_BYTES} bytes "
                                "(python -c \"import secrets; print(secrets.token_hex(32))\").")
        if not self.cookie_secure:
            problems.append("Set HR_COOKIE_SECURE=true and serve the app over HTTPS.")
        return problems

    @classmethod
    def from_env(cls) -> "Settings":
        defaults = cls()
        environment = os.getenv("HR_ENV", defaults.environment).strip().lower()
        if environment not in ("development", "production"):
            raise ValueError("HR_ENV must be 'development' or 'production'.")
        production = environment == "production"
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
            cookie_secure=_flag("HR_COOKIE_SECURE", False),
            environment=environment,
            # Production starts without the demo accounts unless asked for (a public demo).
            demo_accounts=_flag("HR_DEMO_ACCOUNTS", not production),
            retention_days=int(os.getenv("HR_RETENTION_DAYS", defaults.retention_days)),
            login_ip_limit=int(os.getenv("HR_LOGIN_IP_LIMIT", defaults.login_ip_limit)),
            login_ip_window_s=int(os.getenv("HR_LOGIN_IP_WINDOW_S", defaults.login_ip_window_s)),
            backup_dir=Path(os.getenv("HR_BACKUP_DIR", defaults.backup_dir)),
            backup_keep=int(os.getenv("HR_BACKUP_KEEP", defaults.backup_keep)),
        )
