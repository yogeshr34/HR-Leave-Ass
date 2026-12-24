# HR Leave Assistant: the FastAPI app and web UI. See deploy/README.md.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt requirements.lock ./
# requirements.lock pins every package to the versions that were scanned for known
# vulnerabilities (pip-audit), so rebuilding gives the same image.
RUN pip install -r requirements.txt -c requirements.lock

COPY alembic.ini ./
COPY hr_assistant ./hr_assistant

# Run as an unprivileged user; all data lives in the /data volume.
RUN useradd --create-home --uid 10001 hr && mkdir /data && chown hr:hr /data
USER hr

ENV HR_ENV=production \
    HR_COOKIE_SECURE=true \
    HR_DATABASE_URL=sqlite:////data/hr.db \
    HR_CHAT_STATE_PATH=/data/chat_state.db \
    HR_TRACE_PATH=/data/logs/traces.jsonl \
    HR_BACKUP_DIR=/data/backups
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status != 200)"

# One process on purpose: SQLite and the in-memory sign-in rate limit assume a single server process.
# --forwarded-allow-ips="*" trusts X-Forwarded-For, which is safe only because port 8000 is
# reachable from the reverse proxy alone (docker-compose publishes no app port).
CMD ["uvicorn", "hr_assistant.api:app", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]
