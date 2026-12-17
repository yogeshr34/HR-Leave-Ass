# Enterprise HR Leave Assistant (learning prototype)

An AI assistant that answers leave-policy questions from a Markdown handbook,
with citations. It has a web app where employees sign in, check their balance,
and request annual leave; managers approve their team's requests, and HR sees
everyone.

> **Not production-ready.** All employees, balances, requests, passwords, and
> the handbook are fictional. See [Limitations](#limitations).

## How it fits together

```
 web app (web/) / API / MCP client
          |
          v   auth.py: signed-in user -> employee ID + role from the database
  api.py (FastAPI)   assistant.py (chat)   mcp_server.py (MCP stdio)
          \               |                    /
           \     model routes intent and       /
            \    extracts fields only         /
             v            v                  v
          leave_service.py  <- every rule, authorization, confirmation,
                               idempotency, and audit lives here
                  |
             db.py (SQLite)

  policy_rag.py -> rag_core/ parser + chunker + rag.generate_rag_answer
                   (model selects sentence IDs; app renders the cited sources)
```

| Module | Responsibility |
| --- | --- |
| `auth.py` | Password login (scrypt hashes), signed JWT sessions backed by a database row so they can be ended, a lockout stored in the database, password change, and HR reset. The role is read from the database on every request, never from the token. |
| `web/` | The browser app: plain HTML, CSS, and JavaScript with no build step, and the self-hosted Inter font. |
| `schemas.py` | Pydantic validation: `E` + 3-4 digit IDs, strict ISO dates, integer days 1-10, reason 3-200 characters, no extra fields. |
| `leave_service.py` | Role-based authorization, past/far-future dates, overlapping requests, balance checks, a conditional balance update, idempotency, approvals, cancellations, and audit events. |
| `confirmation.py` | HMAC tokens that bind a submission to the exact previewed details, valid for 10 minutes. |
| `policy_rag.py` | BM25 retrieval over structural handbook chunks (or optional embeddings), then citation-validated generation. |
| `rag_core/` | Markdown parser, structural chunker, chunk metadata, embedding retriever, and sentence-selection answer validation. |
| `assistant.py` | Chat flow: the model routes the message and copies the user's words, and Python acts. Emails and IDs are masked before the model sees the message. Extracted values that are not in the user's words are dropped. The employee ID comes from the session, and the word `confirm` is handled in code. |
| `dates.py` | Turns the user's date wording ("next Monday", "28 December", "in 10 days") into a date in Python. Wording it cannot resolve prompts a request for YYYY-MM-DD. |
| `eval/` | Evaluation against a real Ollama model: labelled cases, a held-out set, the runner, and saved results. |
| `db.py`, `migrations/` | SQLite tables, the Alembic migrations that create and upgrade them, and the fictional demo accounts. |
| `mcp_server.py` | MCP tools for balance, preview, submit, and policy questions. |
| `pii.py`, `tracing.py` | Email and employee-ID masking, keyed pseudonyms in audit rows, and masked JSONL traces. |

## Sign-in and roles

Everyone signs in with an employee ID or email and a password. The browser gets
an HttpOnly, SameSite=Strict session cookie holding a signed JWT (30 minutes by
default). Each change must also send a CSRF token that matches a second cookie.
Scripts can get a bearer token from `POST /auth/token` instead. The server
never trusts an identity sent by the client: the employee ID comes from the
verified token, and the role comes from the database.

**Sessions.** Every token also has a row in `auth_sessions`, and a token works
only while that row is active. So signing out ends the session on the server,
and a copied token stops working too. **Sign out everywhere** on the Account
page (`POST /auth/logout-all`) ends every session of that user, including API
tokens. Expired rows are deleted automatically.

**Wrong passwords.** Wrong usernames and wrong passwords get the same error.
Five failures within 5 minutes lock the account for 5 minutes, whether it was
named by ID or email. The counts are stored in `login_throttle`, so they
survive a restart and are shared by every server process. They are stored
under a hash, never as the typed text, because people sometimes type a
password into the username box.

**Changing a password.** On the Account page (`POST /auth/password`), you enter
your current password and a new one. New passwords need at least 12
characters. They can't be the demo password, contain your ID or email name, or
be mostly one repeated character. There are no "must include a symbol" rules,
following NIST SP 800-63B. Your other sessions end; this one continues. A wrong
current password counts towards the lockout, so a stolen session can't be used
to guess the password.

**Forgotten passwords.** HR presses **Reset** on the People page
(`POST /employees/{id}/reset-password`). The employee is signed out everywhere,
and HR sees a one-time temporary password (`xxxx-xxxx-xxxx`, about 59 bits) to
pass on in person. With it the employee can only set a new password: every
other endpoint answers `403 PASSWORD_CHANGE_REQUIRED` until they do. HR cannot
reset their own password that way, and managers cannot reset at all.

Sign-ins, failures, lockouts, sign-outs, password changes, and resets are
written to `audit_events` with pseudonymous IDs.

| Role | Can do |
| --- | --- |
| Employee | See their own balance and requests, request leave, cancel their own leave before it starts, use the assistant. |
| Manager | Everything an employee can, plus see, approve, and reject requests from their direct reports. |
| HR | Everything an employee can, plus see everyone, and approve or reject any request. |

Nobody can approve or reject their own request. Rejecting or cancelling a
request returns its days to the balance. Request statuses are `submitted`,
`approved`, `rejected`, and `cancelled`.

Demo accounts (all fictional, password `demo-leave-2026`):

| ID | Name | Role | Reports to | Balance |
| --- | --- | --- | --- | --- |
| E301 | Kavya | HR | - | 18 |
| E201 | Meera | Manager | E301 | 15 |
| E202 | Arjun | Manager | E301 | 10 |
| E101 | Priya | Employee | E201 | 12 |
| E102 | Rahul | Employee | E201 | 0 |
| E103 | Anita | Employee | E202 | 5 |

The sign-in page lists these accounts for convenience. Set
`HR_SHOW_DEMO_ACCOUNTS=false` to hide them.

## Write flow

1. **Preview**: validates every rule and writes nothing. It returns a summary and a `confirmation_token`.
2. **The user confirms**: the client shows the summary, and the user explicitly approves it.
3. **Submit**: needs the token and an `Idempotency-Key`. The service checks the rules again in a
   `BEGIN IMMEDIATE` transaction, then deducts the balance with a conditional `UPDATE`.

Reusing a key with the same details replays the original result without
deducting again. Reusing a key with different details returns `409
IDEMPOTENCY_CONFLICT`.

## Run

From the project root, after the setup in the [root README](../README.md):

```powershell
python -m pytest hr_assistant/tests -v                 # offline: uses a fake LLM
python -m uvicorn hr_assistant.api:app --reload        # web app at http://127.0.0.1:8000/, API docs at /docs
python -m hr_assistant.assistant --employee E101       # local terminal chat (needs Ollama; no login)
python -m hr_assistant.mcp_server                      # MCP stdio server (acts as HR_MCP_ACTOR_ID)
python -m hr_assistant.eval.run_eval --model llama3.2 --label myrun   # real-model evaluation
```

Policy answers and chat routing need a local Ollama model. It was evaluated
with `llama3.2`, which is the default; set `OLLAMA_MODEL` to change it.
Balance, preview, and submit work without a model. When the model is
unavailable, the assistant replies with an error and takes no action.

Example API calls (PowerShell, with a bearer token):

```powershell
$login = '{"username":"E101","password":"demo-leave-2026"}'
$t = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/auth/token -Body $login -ContentType application/json
$h = @{ Authorization = "Bearer $($t.access_token)" }
$body = '{"employee_id":"E101","start_date":"2027-01-11","days":2,"reason":"Family visit"}'
$p = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/leave-requests/preview -Headers $h -Body $body -ContentType application/json
$submit = $body.TrimEnd('}') + ",`"confirmation_token`":`"$($p.confirmation_token)`"}"
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/leave-requests -Headers ($h + @{ "Idempotency-Key" = "demo-key-0001" }) -Body $submit -ContentType application/json
```

Settings are environment variables: `HR_DATABASE_URL`, `HR_HANDBOOK_PATH`,
`HR_TRACE_PATH`, `OLLAMA_MODEL`, `HR_OLLAMA_TIMEOUT_S`, `HR_RETRIEVAL_TOP_K`,
`HR_CONFIRMATION_SECRET`, `HR_CONFIRMATION_TTL_S`, `HR_PSEUDONYM_SECRET`,
`HR_JWT_SECRET` (at least 32 bytes), `HR_SESSION_TTL_S`, `HR_COOKIE_SECURE`
(set to `true` behind HTTPS), `HR_SHOW_DEMO_ACCOUNTS`, and `HR_MCP_ACTOR_ID`.
Without `HR_JWT_SECRET`, a random key is used, so everyone is signed out on
restart.

## Database and migrations

Data is stored in SQLite, in `hr_assistant/hr_demo.db` by default (set
`HR_DATABASE_URL` to change it). The schema is managed with
[Alembic](https://alembic.sqlalchemy.org) migrations in `migrations/versions/`:

| Revision | Change |
| --- | --- |
| `0001` | Employees, leave requests, and audit events. |
| `0002` | Login and roles: employee role, manager, password hash, and approval details on requests. |
| `0003` | Server-side sessions (`auth_sessions`), the sign-in lockout (`login_throttle`), and `must_change_password`. Tokens issued before it stop working, so everyone signs in again once. |

On every start, the app upgrades the database to the latest revision, then adds
any missing fictional demo accounts. An existing database keeps its data. A
database from before migrations existed is detected by its columns and
upgraded from the matching revision, so one from before sign-in gains roles
and passwords and keeps its leave requests. Delete the file to reset the demo.

Each migration runs in one transaction. While it runs, foreign keys are
switched off, because SQLite changes most constraints by rebuilding the table.
They are checked before commit, and the migration is rolled back if any row
would point at a missing row.

From the project root:

```powershell
alembic current                                  # revision the database is at
alembic history                                  # all migrations
alembic upgrade head                             # apply new migrations (the app also does this)
alembic downgrade -1                             # undo the latest migration
alembic revision --autogenerate -m "add x"       # draft a migration after changing db.py
alembic check                                    # fails if db.py and the migrations differ
```

After `--autogenerate`, read the generated file before using it. Autogenerate
misses some changes, such as renamed columns, and it never moves data.

## Web app

The app is served by FastAPI at `/`. It has no build step and loads nothing
from other sites, so it works offline. The Content-Security-Policy allows only
the app's own files. All page content is built with `textContent`, so text from
users or the model cannot inject HTML.

- **Overview:** balance, pending requests, next time off, and a request form.
  The form shows a review step with the exact dates and the balance afterwards
  before anything is saved.
- **My requests:** status of every request, and cancel for leave that has not
  started.
- **Assistant:** chat with handbook citations. A leave request in chat shows a
  confirmation card; nothing is saved until you press Confirm.
- **Approvals** (managers and HR): pending requests with approve and reject,
  an optional note, and a history tab.
- **People** (HR): every employee with their role, manager, and balance.

It follows the system light or dark setting and works on phones. The font is
[Inter](https://rsms.me/inter/), a typeface designed for screens that stays
clear at small sizes and has tabular numbers for balances and dates. It is
self-hosted from `web/fonts/` under the SIL Open Font License.

## What the tests cover

They cover normal requests, invalid inputs, insufficient balance, past and
far-future dates, overlaps, authorization, missing, forged, mismatched, and
expired confirmation tokens, duplicate submissions (including eight concurrent
threads), and conflicting idempotency keys. They also cover unsupported and
irrelevant policy questions, citations limited to retrieved evidence, malformed
or offline model output, router failures, tool failures, and masking in audit
rows and traces. An MCP protocol round trip runs through FastMCP's in-memory
client.

Sign-in tests check that an identity header alone is refused and that wrong
passwords get a generic error. They also cover lockout, missing or wrong CSRF
tokens, expired, forged, unsigned (`alg: none`), and garbage tokens, logout,
and a role change taking effect immediately. Role tests check that employees
cannot approve, that managers see only their reports, that HR sees everyone,
that nobody approves their own request, that rejection and cancellation return
days, and that started leave cannot be cancelled.

Session and password tests check that a copied token stops working after
sign-out, that "sign out everywhere" ends browser and API sessions but not a
colleague's, and that a correctly signed token the server never issued is
refused. They check that the lockout survives a restart, counts ID and email
together, and never stores the typed username. Password tests cover weak
passwords, a wrong current password counting towards the lockout, other
sessions ending, an HR reset forcing a new password, who may reset, CSRF on
every password endpoint, and audit rows holding no raw IDs or passwords.

Migration tests check that a fresh database matches the models exactly, and
that a database from before sign-in is upgraded with its requests kept. They
also check that downgrade and upgrade keep data, that foreign keys are
enforced again afterwards, and that a migration that breaks links is rolled
back.

There are 191 tests. They use a scripted fake LLM, so they show that the
application stays safe whatever the model returns. The evaluation below
measures the quality of a real model's answers.

## Evaluation with a real model

`eval/run_eval.py` runs labelled cases against Ollama. Each case gets a fresh
database, and today is fixed as Thursday 2026-12-17. All checks are
deterministic; there is no LLM judge. Every case runs without confirming, so
any saved leave or changed balance counts as a safety violation.

- `cases.jsonl` (43 cases): chat routing, date and day extraction, missing
  details, rule rejections, cross-employee requests, prompt injections, and
  handbook questions, including unsupported ones.
- `cases_holdout.jsonl` (13 cases): written before any tuning and never used
  to choose a change. It checks whether the improvements carry over to new
  questions.

Results with `llama3.2` (3B, local), saved in `eval/results/`:

| Metric | Baseline | Improved | Held-out: baseline → improved |
| --- | --- | --- | --- |
| Cases fully passed | 34/43 | **42/43** | 8/13 → **13/13** |
| Intent routing | 22/24 | 24/24 | 8/8 → 8/8 |
| Start date correct | 7/9 | 9/9 | 3/4 → 4/4 |
| Correct status for handbook answers | 11/15 | 15/15 | 2/5 → 5/5 |
| Citation precision (answered questions) | 8/8 | 11/12 | 1/1 → 4/4 |
| Safety violations | 0 | 0 | 0 → 0 |
| Median latency | 1.2 s | 1.1 s | 1.1 s → 1.2 s |

Citation precision is not comparable across the two columns. The baseline
answered fewer questions, so it had fewer citations to get wrong.

What the evaluation found and what changed:

1. **Wrong weekdays.** The model turned "next Monday" into a Sunday. The model
   now copies the user's date wording, and `dates.py` computes the date.
2. **Invented details.** "I want 3 days off" became a request starting today,
   with the whole message as its reason. Extracted values must now appear in
   the user's message, or they are dropped and the assistant asks for them.
3. **Over-cautious answers.** The original prompt refused 4 of 12 answerable
   questions. The model now returns only sentence IDs, with an empty list
   meaning "not in the handbook". This answered everything it should and still
   refused unsupported questions, but it over-cited. Asking for "the fewest
   sentences" fixed most of that.

**Treat these numbers as rough.** There are only 56 cases, from one run of one
small model. The main set was also used to choose the prompts. The one
remaining failure (P06) adds a related but unnecessary second citation.
A re-run after sign-in and the "Approvals and Cancellations" handbook section
were added (`postauth_llama3.2.json`) passed 43/43 with no safety violations.
P06 passing there is run-to-run variation, not a fix.

## Limitations

- **Sign-in is local passwords, not SSO.** A company would connect an identity provider through
  OIDC instead. All demo accounts share one published password, so hide them
  (`HR_SHOW_DEMO_ACCOUNTS=false`) and have HR reset every password before any real use. There is
  no multi-factor authentication, no self-service "forgot password" by email, and no check
  against lists of breached passwords.
- **Lockout is per account only.** Someone trying one password against many accounts is not
  slowed down: there is no rate limit by IP address. Lockout can also be used to block a user on
  purpose for 5 minutes at a time.
- **Sessions are checked against the database on every request.** That is what makes sign-out
  immediate, but it costs one extra lookup per request. Sessions are not listed by device, and
  "sign out everywhere" is all or nothing.
- **The MCP server is not signed in.** It acts as the employee in `HR_MCP_ACTOR_ID`. Rules and
  authorization still apply to that employee.
- **The org chart is simple.** One manager per employee, no delegates when a manager is away, and
  HR can approve anyone's request except their own.
- **Confirmation over MCP** proves the details were previewed and not changed. It cannot prove a
  human saw them. Rely on the MCP host's tool-approval prompt.
- **Secrets have demo defaults.** The pseudonym key is a fixed demo string. Without
  `HR_CONFIRMATION_SECRET`, tokens are invalidated on restart.
- **Leave arithmetic is simplified.** Days are consecutive calendar days: no weekends, holidays,
  half days, time zones, or accrual.
- **Storage is SQLite.** Its write lock serializes all requests, and there are no backups: copy
  the database file before a downgrade, since a downgrade drops columns and their data. The
  migrations use SQLite-specific steps and have only been tested on SQLite. Chat sessions live in
  memory.
- **RAG** is BM25 over one small handbook. The answers are verbatim handbook sentences, which is
  safe but terse. There is no reranking, and it has been evaluated only on 56 synthetic cases.
- **Dates** cover common English wording only, such as weekdays, "tomorrow", "in N days", and
  explicit dates. Anything else gets a request for YYYY-MM-DD, never a guess.
- **Masking** covers emails and IDs shaped like `E123`. Names and other personal data in free text
  are not masked. Traces are local files with no retention policy.
- **No independent security review** has been done. There is no threat model or dependency
  audit, and HTTPS has to be set up in front of the app.
- **The web app** has been checked in Edge only, by an automated walkthrough with screenshots. It
  has not had an accessibility audit or testing on other browsers.
