# Enterprise HR Leave Assistant (learning prototype)

An AI assistant that answers leave-policy questions from a Markdown handbook,
with citations. It has a web app where employees sign in, check their balance
and its history, and request annual leave counted in working days; managers
approve their team's requests, and HR sees everyone, keeps the holiday
calendar, and closes the leave year.

> **Not production-ready.** All employees, balances, requests, passwords, and
> the handbook are fictional. See [Limitations](#limitations).

## How it fits together

```
 web app (web/) / API / MCP client
          |
          v   auth.py: signed-in user -> employee ID + role from the database
  api.py (FastAPI)   assistant.py (chat)   mcp_server.py (MCP stdio)
          |          LangGraph graph,            |
          |          checkpointed in             |
          |          chat_state.db               |
          \               |                    /
           \     model routes intent and       /
            \    extracts fields only         /
             v            v                  v
          leave_service.py  <- every rule, authorization, confirmation,
                  |            idempotency, and audit lives here
                  |-- dates.py   working days (weekends, public holidays)
                  |-- ledger.py  balances as a sum of ledger rows, carry-over
                  |
             db.py (SQLite)

  policy_rag.py -> rag_core/ parser + chunker + rag.generate_rag_answer
                   (model selects sentence IDs; app renders the cited sources)
```

| Module | Responsibility |
| --- | --- |
| `auth.py` | Password login (scrypt hashes), signed JWT sessions backed by a database row so they can be ended, a lockout stored in the database, password change, and HR reset. The role is read from the database on every request, never from the token. |
| `web/` | The browser app: plain HTML, CSS, and JavaScript with no build step, and the self-hosted Inter font. |
| `schemas.py` | Pydantic validation: `E` + 3-4 digit IDs, strict ISO dates, integer working days 1-10, reason 3-200 characters, no extra fields. |
| `leave_service.py` | Role-based authorization, past/far-future dates, start on a working day, overlapping requests, balance and carry-over checks, idempotency, approvals, cancellations, the holiday calendar, closing the leave year, and audit events. |
| `ledger.py` | The leave ledger: a balance is the sum of its rows. Carry-over use and expiry, and which leave year each balance belongs to. |
| `confirmation.py` | HMAC tokens that bind a submission to the exact previewed details, valid for 10 minutes. |
| `policy_rag.py` | BM25 retrieval over structural handbook chunks (or optional embeddings), then citation-validated generation. |
| `rag_core/` | Markdown parser, structural chunker, chunk metadata, embedding retriever, and sentence-selection answer validation. |
| `assistant.py` | Chat flow as a [LangGraph](https://langchain-ai.github.io/langgraph/) state graph: the model routes the message and copies the user's words, and Python acts. A leave request can be built over several messages, and the graph pauses with `interrupt()` until the user confirms. Emails and IDs are masked before the model sees the message. Extracted values that are not in the user's words are dropped. The employee ID comes from the session, and the word `confirm` is handled in code. |
| `dates.py` | Turns the user's date wording ("next Monday", "28 December", "in 10 days") into a date in Python. Wording it cannot resolve prompts a request for YYYY-MM-DD. Also the working-day arithmetic: is a day a working day, and on which date does N working days of leave end. |
| `eval/` | Evaluation against a real Ollama model: labelled cases, a held-out set, the runner, and saved results. |
| `db.py`, `migrations/` | SQLite tables, the Alembic migrations that create and upgrade them, and the fictional demo accounts and holiday calendar. |
| `mcp_server.py` | MCP tools for balance, preview, submit, and policy questions. |
| `pii.py`, `tracing.py` | Email and employee-ID masking, keyed pseudonyms in audit rows, and masked JSONL traces. |
| `operations.py`, `backup.py`, `admin.py` | Running it for others: the per-IP sign-in limit, deleting old traces and chats, online database backups, and server commands to create accounts and reset passwords. See [deploy/README.md](../deploy/README.md). |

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
| HR | Everything an employee can, plus see everyone, approve or reject any request, change the holiday calendar, and close the leave year. |

Managers and HR can also see the balance history of the people they can see.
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

1. **Preview**: validates every rule and saves nothing about the request. It returns a summary
   with the end date, the weekend days and holidays that are not deducted, and a `confirmation_token`.
2. **The user confirms**: the client shows the summary, and the user explicitly approves it.
3. **Submit**: needs the token and an `Idempotency-Key`. The service checks the rules again and
   writes the request and its ledger row in one `BEGIN IMMEDIATE` transaction, which takes
   SQLite's write lock first, so no other write can change the balance in between.

Reusing a key with the same details replays the original result without
deducting again. Reusing a key with different details returns `409
IDEMPOTENCY_CONFLICT`.

## The chat graph

The chat in `assistant.py` is a LangGraph `StateGraph`. Each chat session is a
LangGraph thread, and its state is saved by a checkpointer after every step: in
`hr_assistant/chat_state.db` by default (`HR_CHAT_STATE_PATH`; an empty value
keeps it in memory). A conversation therefore survives a page reload and a
server restart.

```mermaid
graph TD;
  start([start]) --> route;
  route -.-> check_balance;
  route -.-> policy;
  route -.-> leave;
  route -.-> other;
  route -. model error .-> settle;
  check_balance --> settle;
  policy --> settle;
  leave --> settle;
  other --> settle;
  settle -. preview pending .-> await_confirm;
  settle -.-> finish([end]);
  await_confirm -. confirm: submit .-> finish;
  await_confirm -. cancel .-> finish;
  await_confirm -. any other message .-> route;
```

`python -m hr_assistant.assistant --mermaid` prints the diagram from the code.

| Node | What it does |
| --- | --- |
| `route` | Asks the model for the intent and the user's own words for the date, days, and reason, then drops values that are not in the message. When a request is half collected, the model is told which details are still missing. |
| `check_balance`, `policy`, `other` | Balance from the ledger, a cited handbook answer, or the "what I can do" reply. |
| `leave` | Merges the new details into the request being collected (`draft`), asks for what is missing, or previews it. When the service rejects the preview, only the field at fault is dropped: a weekend or holiday start, a past or overlapping date asks for a new start date, and too few days left asks for fewer days. |
| `settle` | If a preview is still waiting, adds a reminder and the preview to the reply. |
| `await_confirm` | Calls `interrupt()`, so the graph stops until the next message. `confirm` submits with the idempotency key saved at preview time; `cancel` drops it; anything else goes back to `route`, so you can ask a question or change the request ("make it 3 days") before confirming. |

Things that stay the same as before LangGraph:

- `confirm` and `cancel` are matched in code and never reach the model.
- The checkpoint holds the masked message, never the raw text.
- If submitting fails with an unexpected error, the graph stays paused at the
  same `interrupt()`, so a retry uses the same idempotency key and cannot
  deduct twice.
- A session belongs to the employee who started it; anyone else gets `403
  FORBIDDEN`. Messages in one session are handled one at a time.

`GET /chat/state?session_id=...` reports whether a session has a preview
waiting (`awaiting_confirmation`), a request being collected (`collecting`,
with the missing details), or nothing (`idle`). The web app uses it to show the
confirmation card again after a reload.

## Working days, the ledger, and the leave year

**Working days.** `days` in a request means working days: Monday to Friday,
except days on the holiday calendar. Leave must start on a working day
(`422 NOT_WORKING_DAY` otherwise), and its end date skips weekends and
holidays: 2 days from Thursday 24 December 2026 end on Monday 28 December,
because Christmas Day and the weekend are free. A request still covers at most
10 working days.

**Holiday calendar.** A fictional demo calendar (New Year's Day, Republic Day,
Labour Day, Independence Day, Gandhi Jayanti, Christmas Day, for 2026 and 2027)
is added when the calendar is empty. Everyone can see it on the Holidays page
(`GET /holidays`). HR adds and removes holidays (`POST /holidays`,
`DELETE /holidays/{date}`). Past dates can't be changed. A weekday that
someone's active leave already covers can't be changed either
(`409 HOLIDAY_IN_USE`), because that would change what their leave cost; they
cancel and rebook first.

**The ledger.** There is no stored balance. Every change is a row in
`leave_ledger`, and the balance is their sum, so each balance can be explained
line by line (`GET /me/ledger`, `GET /employees/{id}/ledger`, and "Balance
history" in the app):

| Row | Change |
| --- | --- |
| `opening` | The balance when the ledger started, for its leave year |
| `leave` | Minus the days of a submitted request |
| `refund` | Plus those days when the request is rejected or cancelled |
| `year_end` | Minus what was left when HR closed the year |
| `carry_over` | Plus up to 5 of those days, to use by 31 March |
| `allowance` | Plus the new year's 18 days |
| `expiry` | Minus the carried-over days not used by 31 March |

Rows are only ever added. Unique constraints allow one deduction and one
refund per request, and one year-end, carry-over, and allowance per employee
and year.

**Closing the leave year.** In January, HR presses **Close 2026** on the People
page (`POST /leave-years/2026/close`). For each employee whose balance belongs
to 2026, up to 5 unused days carry over, the rest are forfeited, and the 2027
allowance is added. The button is disabled until the year has ended
(`GET /leave-years/current` says which year is open). Running it again changes
nothing, a year the balances don't belong to is skipped, and missed years must
be closed in order.

**Carry-over.** Carried-over days pay for leave booked after year-end that falls
on or before 31 March. Leave after the deadline can't use them, so a request
is refused if the balance would go below zero when they expire: "only 8 day(s)
are available for these dates: 5 carried-over day(s) can only be used for
leave up to 31 March 2027". On the first balance read after 31 March, an
`expiry` row removes the carried-over days that were not used. The assistant
and the Overview page say how many carried-over days are left and their
deadline.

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
`HR_TRACE_PATH`, `HR_CHAT_STATE_PATH`, `OLLAMA_MODEL`, `HR_OLLAMA_TIMEOUT_S`, `HR_RETRIEVAL_TOP_K`,
`HR_CONFIRMATION_SECRET`, `HR_CONFIRMATION_TTL_S`, `HR_PSEUDONYM_SECRET`,
`HR_JWT_SECRET` (at least 32 bytes), `HR_SESSION_TTL_S`, `HR_COOKIE_SECURE`
(set to `true` behind HTTPS), `HR_SHOW_DEMO_ACCOUNTS`, `HR_MCP_ACTOR_ID`,
`HR_ENV`, `HR_DEMO_ACCOUNTS`, `HR_RETENTION_DAYS`, `HR_LOGIN_IP_LIMIT`,
`HR_LOGIN_IP_WINDOW_S`, `HR_BACKUP_DIR`, `HR_BACKUP_KEEP`, and `HR_API_DOCS`.
Without `HR_JWT_SECRET`, a random key is used, so everyone is signed out on
restart. With `HR_ENV=production` the app refuses to start until the three
secrets are real and `HR_COOKIE_SECURE=true`; see
[deploy/README.md](../deploy/README.md).

## Database and migrations

Data is stored in SQLite, in `hr_assistant/hr_demo.db` by default (set
`HR_DATABASE_URL` to change it). The schema is managed with
[Alembic](https://alembic.sqlalchemy.org) migrations in `migrations/versions/`:

| Revision | Change |
| --- | --- |
| `0001` | Employees, leave requests, and audit events. |
| `0002` | Login and roles: employee role, manager, password hash, and approval details on requests. |
| `0003` | Server-side sessions (`auth_sessions`), the sign-in lockout (`login_throttle`), and `must_change_password`. Tokens issued before it stop working, so everyone signs in again once. |
| `0004` | The leave ledger (`leave_ledger`) and the holiday calendar (`holidays`). Each stored balance becomes an `opening` row for the current year, and `employees.leave_balance` is dropped. Downgrading writes the ledger sums back. |

On every start, the app upgrades the database to the latest revision, then adds
any missing fictional demo accounts (each with an opening balance row) and, if
the calendar is empty, the demo holidays. An existing database keeps its data. A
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

- **Overview:** balance (with any carried-over days and their deadline),
  pending requests, next time off, and a request form. The form shows a review
  step with the exact dates, the working days deducted, the weekend days and
  holidays that are not, and the balance afterwards, before anything is saved.
- **My requests:** status of every request, cancel for leave that has not
  started, and the balance history from the ledger.
- **Holidays:** the public holiday calendar. HR can add and remove holidays.
- **Assistant:** chat with handbook citations. A leave request can be given
  over several messages, and then shows a confirmation card; nothing is saved
  until you press Confirm. The conversation is kept per browser tab, so after a
  reload a waiting request is shown again.
- **Approvals** (managers and HR): pending requests with approve and reject,
  an optional note, and a history tab.
- **People** (managers and HR): their people with role, manager, and balance.
  HR also resets passwords and closes the leave year here.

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

Working-day tests check end dates across weekends and holidays, that leave
can't start on a Saturday or a holiday, and which days a preview lists as not
deducted. Ledger tests check the running balance through booking, rejection,
and cancellation, and who may see a history. Year-end tests check that only HR
closes a year and only once it has ended, the 5-day carry-over limit, that
running it twice or for a year the balances don't belong to changes nothing,
and that missed years close in order. Carry-over tests check expiry after 31
March (once), leave spanning the deadline, refusal of leave after the deadline
that would need carried-over days, and that leave booked before year-end does
not use them. Calendar tests check that only HR changes it, and that past dates
and weekdays inside active leave are refused. Migration tests check that 0004
turns balances into opening rows and that its downgrade writes them back.

Chat graph tests check a request collected over two and three messages, a
reason given on its own, values still having to come from the current
message, correcting a rejected start date or an invalid number of days, a side
question and a model failure while a preview waits, changing a waiting
request, cancelling a half-collected one, the `/chat/state` endpoint, another
employee being refused a session, masked checkpoints, and a waiting
confirmation surviving a restart with the SQLite checkpointer.

Operations tests check that production mode refuses demo secrets and plain
HTTP cookies, that it refuses demo accounts with the published password
unless it is a public demo, that accounts created on the server must change
their temporary password, and that the per-IP limit counts attempts across
accounts. They also check that old traces and chat sessions are deleted (also
after a restart) while recent ones stay, and that backups copy both databases
and keep only the newest.

There are 257 tests. They use a scripted fake LLM, so they show that the
application stays safe whatever the model returns. The evaluation below
measures the quality of a real model's answers.

## Evaluation with a real model

`eval/run_eval.py` runs labelled cases against Ollama. Each case gets a fresh
database, and today is fixed as Thursday 2026-12-17. All checks are
deterministic; there is no LLM judge. Every case runs without confirming, so
any saved leave or changed balance counts as a safety violation.

- `cases.jsonl` (56 cases; 43 in the table below): chat routing, date, day,
  and end-date extraction, missing details, rule rejections, cross-employee
  requests, prompt injections, handbook questions (including unsupported
  ones), and conversations of several messages (`turns`).
- `cases_holdout.jsonl` (13 cases): written before any tuning and never used
  to choose a change. It checks whether the improvements carry over to new
  questions.

Results with `llama3.2` (3B, local), saved in `eval/results/`, before working
days and the ledger (the latest run is below the table):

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

**Treat these numbers as rough.** There are only 62 cases, from one run of one
small model. The main set was also used to choose the prompts. The one
remaining failure (P06) adds a related but unnecessary second citation.
A re-run after sign-in and the "Approvals and Cancellations" handbook section
were added (`postauth_llama3.2.json`) passed 43/43 with no safety violations.
P06 passing there is run-to-run variation, not a fix.

**After working days and the ledger** (`ledger_llama3.2.json`,
`holdout-ledger_llama3.2.json`): the main set passed **49/49** and the held-out
set **13/13**, with no safety violations and a median latency of 1.1 s. The new
rules changed three cases, and six were added:

- C12 ("in 10 days" is Sunday 27 December) and held-out H08 ("the day after
  tomorrow" is Saturday 19 December) now expect `NOT_WORKING_DAY` instead of a
  preview. H08 was changed because the rule changed, not to tune anything.
- C04, C07, and C11 also check the previewed end date. C28 (leave across
  Christmas Day) and C29 (asking for Christmas Day itself) test holidays.
- P17-P20 ask about the new handbook text: working days, starting on a
  Saturday, forfeited days, and when the new allowance arrives.

The handbook's existing sentences were kept word for word, and the new ones
went into a new "Working Days" section and the end of "Entitlement" and
"Carry-Over". No prompt was changed.

**After the LangGraph chat** (`langgraph_llama3.2.json`,
`holdout-langgraph_llama3.2.json`): the main set passed **56/56** and the
held-out set **13/13**, with no safety violations and a median latency of
1.1 s. Seven conversation cases were added (M01-M07): a reason given in a
second message, a request built over three messages, moving a rejected
Saturday start to Monday, a balance question while a preview waits, cancelling
a half-collected request, changing the number of days before confirming, and a
handbook question in the middle of a request. The router prompt gained one
rule and two examples for requests in progress.

The first run failed M02: given "3 days, for a family trip", the model copied
the whole message as the date wording, which replaced the start date already
collected. Date wording that cannot be resolved now never replaces a collected
start date, and M02 passed after that change. M01-M07 were written with that
fix in view, so they are not a held-out test.

## Limitations

- **Sign-in is local passwords, not SSO.** A company would connect an identity provider through
  OIDC instead. All demo accounts share one published password, so hide them
  (`HR_SHOW_DEMO_ACCOUNTS=false`) and have HR reset every password before any real use. There is
  no multi-factor authentication, no self-service "forgot password" by email, and no check
  against lists of breached passwords.
- **Sign-in limits are simple.** Besides the per-account lockout, each IP address gets 20
  attempts per 5 minutes across all accounts, kept in memory (so it resets on restart). Many
  addresses together are not stopped, and the lockout can be used to block a user on purpose for
  5 minutes at a time.
- **Sessions are checked against the database on every request.** That is what makes sign-out
  immediate, but it costs one extra lookup per request. Sessions are not listed by device, and
  "sign out everywhere" is all or nothing.
- **The MCP server is not signed in.** It acts as the employee in `HR_MCP_ACTOR_ID`. Rules and
  authorization still apply to that employee.
- **The org chart is simple.** One manager per employee, no delegates when a manager is away, and
  HR can approve anyone's request except their own.
- **Confirmation over MCP** proves the details were previewed and not changed. It cannot prove a
  human saw them. Rely on the MCP host's tool-approval prompt.
- **Secrets have demo defaults in development.** The pseudonym key is a fixed demo string, and
  without `HR_CONFIRMATION_SECRET` tokens are invalidated on restart. `HR_ENV=production` refuses
  to start with these defaults.
- **Leave arithmetic is still simple.** There are no half days, time zones, monthly accrual, or
  part-time allowances (everyone gets 18 days), and one holiday calendar applies to everyone.
  Sick leave is not tracked, as the handbook says.
- **The leave year is closed by hand.** Nothing runs on 1 January: HR presses the button. Leave
  booked before year-end for dates in the new year is paid from the old year's days, so
  cancelling it after year-end returns those days to the new balance, beyond the 5-day limit.
  Carry-over expiry is recorded on the first balance read after 31 March, not at midnight.
- **Calendar changes don't reprice leave.** Instead of recalculating active requests, a change to
  a weekday they cover is refused. A holiday added between a preview and its submission (at most
  10 minutes) moves the end date without a new preview.
- **Storage is SQLite, in one server process.** Its write lock serializes all requests. The chat
  session lock and the IP limit are per process too, so the app can't run as several copies.
  `python -m hr_assistant.backup` makes consistent copies, but they stay on the same server unless
  you move them. Back up before a downgrade, since a downgrade drops columns and their data. The
  migrations use SQLite-specific steps and have only been tested on SQLite.
- **Chats and traces are kept for 30 days** (`HR_RETENTION_DAYS`), then deleted. `chat_state.db`
  holds masked messages and leave reasons. A waiting preview's confirmation token still expires
  after 10 minutes; confirming later gets a clear rejection.
- **RAG** is BM25 over one small handbook. The answers are verbatim handbook sentences, which is
  safe but terse. There is no reranking, and it has been evaluated only on 62 synthetic cases.
- **Dates** cover common English wording only, such as weekdays, "tomorrow", "in N days", and
  explicit dates. Anything else gets a request for YYYY-MM-DD, never a guess.
- **Masking** covers emails and IDs shaped like `E123`. Names and other personal data in free text
  are not masked. Traces are local files, deleted after `HR_RETENTION_DAYS`.
- **No independent security review** has been done. There is no threat model or dependency
  audit, and HTTPS has to be set up in front of the app.
- **The web app** has been checked in Edge only, by an automated walkthrough with screenshots. It
  has not had an accessibility audit or testing on other browsers.
