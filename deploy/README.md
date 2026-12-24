# Deploying the HR Leave Assistant

This runs the app, a local Llama 3.2 model, HTTPS, and daily backups with
Docker Compose on one server. It is meant for a **public demo with fictional
data** or a small trial. Read [What this does not cover](#what-this-does-not-cover)
before using it with real employees.

## What runs

| Service | Image | Job |
| --- | --- | --- |
| `app` | built from `Dockerfile` | FastAPI app and web UI on port 8000, as a non-root user. Data is in the `hr-data` volume. |
| `ollama` | `ollama/ollama` | Serves the model to the app. Not reachable from outside. |
| `ollama-pull` | `ollama/ollama` | Downloads `llama3.2` (about 2 GB) once, then exits. |
| `caddy` | `caddy:2` | The only public service: HTTPS on 443, redirect from 80, automatic certificates. |
| `backup` | built from `Dockerfile` | Copies both databases to `/data/backups` every day. |

The server needs Docker, about 4 GB of RAM for the model (8 GB is
comfortable), and about 5 GB of disk. A GPU is not needed: answers take a few
seconds on a CPU.

## Steps

1. Copy `.env.example` to `.env` and fill in the three secrets. Make each one
   with `python -c "import secrets; print(secrets.token_hex(32))"`. Never commit `.env`.
2. Set `HR_DOMAIN` to your domain (for example `leave.example.com`), point its
   DNS at the server, and open ports 80 and 443. For a test on your own
   computer, keep `HR_DOMAIN=localhost` and accept the browser's certificate warning.
3. Start everything:

   ```sh
   docker compose up -d --build
   docker compose logs -f ollama-pull    # wait for the model download to finish
   ```

4. Open `https://<HR_DOMAIN>/`. The first start creates the database and runs
   the migrations.

**Already have Ollama with `llama3.2` on this computer?** Skip the Ollama
container and the 2 GB download:

```sh
docker compose -f docker-compose.yml -f deploy/compose.host-ollama.yml up -d --build app caddy backup
```

To update, pull the new code and run `docker compose up -d --build` again.
Migrations run when the app starts.

## Production mode

The image sets `HR_ENV=production`. In that mode the app **refuses to start**
until:

- `HR_JWT_SECRET`, `HR_CONFIRMATION_SECRET`, and `HR_PSEUDONYM_SECRET` are set
  to random values of at least 32 bytes, so sessions and confirmations
  survive restarts and audit pseudonyms can't be recomputed by others;
- `HR_COOKIE_SECURE=true`, so the session cookie is only sent over HTTPS.

The error lists every setting that is missing.

## Demo accounts or real accounts

`HR_DEMO_ACCOUNTS` decides which:

- `true`: a **public demo**. The six fictional accounts are created, share the
  published password `demo-leave-2026`, and are listed on the sign-in page.
  Anyone can sign in and change the data, so treat it as disposable.
- `false`: **real accounts**. No demo accounts are created, and the app refuses
  to start if an old database still has demo accounts with the published
  password. Create the first HR account on the server, then HR manages the rest:

  ```sh
  docker compose exec app python -m hr_assistant.admin add-employee --id E401 --name "Asha" --email asha@company.example --role hr
  docker compose exec app python -m hr_assistant.admin reset-password --id E401
  ```

  Each command prints a one-time temporary password, and the employee must
  choose a new one when they first sign in.

To reset a public demo: `docker compose down`, `docker volume rm
hr-leave-assistant_hr-data`, `docker compose up -d`.

## Protection and housekeeping

- **Sign-in rate limit:** at most `HR_LOGIN_IP_LIMIT` (20) sign-in attempts per
  client IP address every 5 minutes, across all accounts, on top of the
  per-account lockout. Caddy passes the real client address to the app.
- **Retention:** masked traces and chat sessions older than `HR_RETENTION_DAYS`
  (30) are deleted at start-up and then every 6 hours. `0` keeps them forever.
  Audit events are kept.
- **Backups:** the `backup` service copies `hr.db` and `chat_state.db` daily
  with SQLite's online backup API, keeping the newest `HR_BACKUP_KEEP` (7). To
  take one now: `docker compose exec app python -m hr_assistant.backup`.
  To restore: stop the app, copy a backup over `/data/hr.db`, and start it again.
  The backups are in the same volume as the data, so also copy them off the
  server (for example `docker compose cp app:/data/backups ./backups`).
- **Health:** `GET /health` checks that the app is up and its database answers.
  Docker uses it to restart a stuck app, and Caddy waits for it. It does not
  check the model.
- **Less to discover:** in production the interactive API docs (`/docs`,
  `/redoc`, `/openapi.json`) are off unless `HR_API_DOCS=true`, and the
  `Server` header is not sent.
- **Repeatable builds:** `requirements.lock` pins every package to the versions
  scanned with `pip-audit` (no known vulnerabilities on 24 December 2026).
  Scan again before each release, because new vulnerabilities are found all the time.

## Checked

The stack was run with Docker Compose (app, Caddy, backup) and tested through
HTTPS: health, HSTS, CSP, and frame headers; Secure, HttpOnly, SameSite=Strict
cookies; CSRF refusal; chat reaching the model; API docs and the app port not
reachable; a sign-in surviving an app restart; the per-IP limit stopping the
21st attempt through the proxy; and backups being written. The model download
(`ollama-pull`) was not run in that test; it used a model already on the host.

## What this does not cover

These need decisions or work beyond this repository:

- **Single sign-on and two-factor sign-in.** Sign-in is local passwords. A
  company would put the app behind its identity provider (OIDC/SAML) with MFA.
- **An independent security review** and a dependency audit have not been done.
- **One server process.** SQLite, the chat session lock, and the rate limit are
  per process, so this can't be scaled to several copies. That would need
  PostgreSQL and a shared store such as Redis.
- **Personal data.** Only emails and IDs like `E123` are masked; names typed
  into the chat are not. Check what your data-protection rules require before
  real employees use it.
- **Off-site backups and monitoring** (alerts when the health check fails) are
  up to the server you run it on.
- **Serverless hosts** such as Vercel or Netlify Functions. They can't run the
  local model, their disk is temporary, and each instance would have its own
  SQLite file, so sign-ins and leave data would not be shared. Use a server or
  VM that keeps running and has a disk that persists.
