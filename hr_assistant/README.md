# Enterprise HR Leave Assistant (learning prototype)

An AI assistant that answers leave-policy questions from a Markdown handbook,
with citations, and lets an employee check their balance and request annual
leave.

> **Not production-ready.** All employees, balances, requests, and the handbook
> are fictional. Authentication is simulated. See [Limitations](#limitations).

## How it fits together

```
 chat / API / MCP client
          |
          v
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
| `schemas.py` | Pydantic validation: `E` + 3-4 digit IDs, strict ISO dates, integer days 1-10, reason 3-200 characters, no extra fields. |
| `leave_service.py` | Self-service authorization, past/far-future dates, overlapping requests, balance checks, a conditional balance update, idempotency, and audit events. |
| `confirmation.py` | HMAC tokens that bind a submission to the exact previewed details, valid for 10 minutes. |
| `policy_rag.py` | BM25 retrieval over structural handbook chunks (or optional embeddings), then citation-validated generation. |
| `rag_core/` | Markdown parser, structural chunker, chunk metadata, embedding retriever, and sentence-selection answer validation. |
| `assistant.py` | Chat flow: the model routes the message, Python acts. The employee ID comes from the session. The word `confirm` is handled in code. |
| `mcp_server.py` | MCP tools for balance, preview, submit, and policy questions. |
| `pii.py`, `tracing.py` | Email and employee-ID masking, keyed pseudonyms in audit rows, and masked JSONL traces. |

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
python -m uvicorn hr_assistant.api:app --reload        # http://127.0.0.1:8000/docs
python -m hr_assistant.assistant --employee E101       # interactive chat (needs Ollama)
python -m hr_assistant.mcp_server                      # MCP stdio server (acts as HR_MCP_ACTOR_ID)
```

Policy answers and chat routing need a local Ollama with `llama3`, or set
`OLLAMA_MODEL`. Balance, preview, and submit work without a model. When the
model is unavailable, the assistant replies with an error and takes no action.

Example API calls (PowerShell; the identity header is simulated):

```powershell
$h = @{ "X-Demo-Employee-Id" = "E101" }
$body = '{"employee_id":"E101","start_date":"2027-01-11","days":2,"reason":"Family visit"}'
$p = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/leave-requests/preview -Headers $h -Body $body -ContentType application/json
$submit = $body.TrimEnd('}') + ",`"confirmation_token`":`"$($p.confirmation_token)`"}"
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/leave-requests -Headers ($h + @{ "Idempotency-Key" = "demo-key-0001" }) -Body $submit -ContentType application/json
```

Settings are environment variables: `HR_DATABASE_URL`, `HR_HANDBOOK_PATH`,
`HR_TRACE_PATH`, `OLLAMA_MODEL`, `HR_OLLAMA_TIMEOUT_S`, `HR_RETRIEVAL_TOP_K`,
`HR_CONFIRMATION_SECRET`, `HR_CONFIRMATION_TTL_S`, `HR_PSEUDONYM_SECRET`, and
`HR_MCP_ACTOR_ID`. The demo database `hr_assistant/hr_demo.db` is created and
seeded on first start. Delete it to reset the demo.

Demo employees: E101 has 12 days, E102 has 0 days, and E103 has 5 days.

## What the tests cover

They cover normal requests, invalid inputs, insufficient balance, past and
far-future dates, overlaps, authorization, missing, forged, mismatched, and
expired confirmation tokens, duplicate submissions (including eight concurrent
threads), and conflicting idempotency keys. They also cover unsupported and
irrelevant policy questions, citations limited to retrieved evidence, malformed
or offline model output, router failures, tool failures, and masking in audit
rows and traces. An MCP protocol round trip runs through FastMCP's in-memory
client.

The tests use a scripted fake LLM. They show that the application stays safe
whatever the model returns. **They do not measure the quality of the real
model's answers or routing.** That needs an evaluation run against Ollama
with a labelled set of real questions.

## Limitations

- **Authentication is simulated.** Anyone can send any `X-Demo-Employee-Id`, and the MCP actor is
  an environment variable. A real deployment needs SSO/OIDC, server-side sessions, and roles such
  as manager or HR admin.
- **Authorization is self-service only.** There are no manager approvals, HR overrides, or
  cancellations, and no request status lifecycle beyond `submitted`.
- **Confirmation over MCP** proves the details were previewed and not changed. It cannot prove a
  human saw them. Rely on the MCP host's tool-approval prompt.
- **Secrets have demo defaults.** The pseudonym key is a fixed demo string. Without
  `HR_CONFIRMATION_SECRET`, tokens are invalidated on restart.
- **Leave arithmetic is simplified.** Days are consecutive calendar days: no weekends, holidays,
  half days, time zones, or accrual.
- **Storage is SQLite.** It has no migrations or backups, and its write lock serializes all
  requests. Chat sessions live in memory.
- **RAG** is BM25 over one small handbook. The answers are verbatim handbook sentences, which is
  safe but terse. There is no reranking and no evaluation against real questions yet.
- **Masking** covers emails and IDs shaped like `E123`. Names and other personal data in free text
  are not masked. Traces are local files with no retention policy.
- **No security review** has been done: no rate limiting, CORS policy, threat model, or
  dependency audit.
