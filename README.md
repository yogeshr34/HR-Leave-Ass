# Enterprise HR Leave Assistant

[![tests](https://github.com/yogeshr34/HR-Leave-Ass/actions/workflows/tests.yml/badge.svg)](https://github.com/yogeshr34/HR-Leave-Ass/actions/workflows/tests.yml)

A learning prototype of an AI assistant that answers HR leave-policy questions
from a Markdown handbook, with citations, and helps employees check and request
leave. The chat is a LangGraph state graph: a request can be given over several
messages, and nothing is submitted until the user confirms. A web app with
sign-in lets employees request leave (counted in working days, with a balance
history from a leave ledger), managers approve it, and HR see everyone, keep
the holiday calendar, and close the leave year with carry-over.
**Not production-ready**: all data is fictional.

All code and documentation are in [hr_assistant/](hr_assistant/). See
[hr_assistant/README.md](hr_assistant/README.md) for the architecture, the
write flow, and the limitations.

## Setup

You need Python 3.10 or newer. Policy answers and chat also need a local
[Ollama](https://ollama.com) service with `llama3.2` pulled (the evaluated default). Set `OLLAMA_MODEL`
to use a different model.

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run

From this folder:

```powershell
python -m pytest hr_assistant/tests -v                 # tests (offline, fake LLM)
python -m uvicorn hr_assistant.api:app --reload        # web app at http://127.0.0.1:8000/
python -m hr_assistant.assistant --employee E101       # interactive chat (needs Ollama)
python -m hr_assistant.mcp_server                      # MCP stdio server
```

Sign in as `E101` (employee), `E201` (manager), or `E301` (HR). All demo
accounts are fictional and use the password `demo-leave-2026`.
