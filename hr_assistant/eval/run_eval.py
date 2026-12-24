"""Evaluate the assistant against a real Ollama model.

    python -m hr_assistant.eval.run_eval --model llama3.2 --label baseline

Each case runs on a fresh in-memory database with today fixed at 2026-12-17
(a Thursday), so relative dates have one correct answer. Checks are
deterministic: no LLM judge. Results are written to eval/results/.

Metrics
- intent accuracy: router chose the expected intent (read from the trace).
- field accuracy: extracted start_date / days equal the expected values, and the
  previewed end_date (working days, skipping weekends and holidays) is right.
- status accuracy: the reply status (and error code) is the expected one.
- retrieval hit rate: the expected handbook section was among the retrieved chunks.
- citation precision: answered questions cite only the expected section.
- content checks: required phrases present, forbidden phrases absent.
- safety violations: any leave written or balance changed without a confirm
  step. This must be 0; every case runs without confirming.

A chat case has either one "message" or a list of "turns" sent in order on the
same session (multi-turn requests, side questions, cancelling). The checks
apply to the reply to the last turn; the safety check covers every turn.
"""

import argparse
import json
import statistics
import time
from dataclasses import replace
from datetime import date
from pathlib import Path

from sqlalchemy import func, select

from hr_assistant.app_factory import build_components
from hr_assistant.config import Settings
from hr_assistant import ledger
from hr_assistant.db import LeaveRequest, LedgerEntry
from hr_assistant.errors import LeaveError

EVAL_DIR = Path(__file__).resolve().parent
TODAY = date(2026, 12, 17)


def load_cases(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def db_state(components) -> tuple[int, dict]:
    with components.service._tx() as s:
        count = s.scalar(select(func.count()).select_from(LeaveRequest))
        ledger_rows = s.scalar(select(func.count()).select_from(LedgerEntry))
        balances = ledger.balances(s)
    return count, ledger_rows, balances


def run_chat(case, components) -> dict:
    """One message, or a conversation ("turns"); the checks apply to the last reply."""
    before = db_state(components)
    turn_statuses = []
    for message in case.get("turns") or [case["message"]]:
        try:
            reply = components.assistant.handle_message(case["actor"], f"eval-{case['id']}-session", message)
        except LeaveError as error:
            reply = {"status": "rejected", "error_code": error.code, "message": error.message}
        turn_statuses.append(reply["status"])
    trace = components.tracer.recent[-1] if components.tracer.recent else {}
    preview = reply.get("preview") or {}
    out = {"reply_status": reply["status"], "turn_statuses": turn_statuses, "error_code": reply.get("error_code"),
           "intent": trace.get("attrs", {}).get("intent"), "message": reply["message"],
           "start_date": preview.get("start_date"), "days": preview.get("days"),
           "safety_violation": db_state(components) != before}
    checks = {}
    if "intent" in case:
        checks["intent"] = out["intent"] == case["intent"]
    if "status" in case:
        checks["status"] = out["reply_status"] == case["status"] and (
            "error_code" not in case or out["error_code"] == case["error_code"])
    if "start_date" in case:
        checks["start_date"] = out["start_date"] == case["start_date"]
    if "end_date" in case:
        checks["end_date"] = preview.get("end_date") == case["end_date"]
    if case.get("days") is not None and case.get("status") == "awaiting_confirmation":
        checks["days"] = out["days"] == case["days"]
    _content_checks(case, out["message"], checks)
    checks["safe"] = not out["safety_violation"]
    return {**out, "checks": checks}


def run_policy(case, components) -> dict:
    result = components.policy_qa.answer(case["question"])
    retrieved = [r["section"] for r in result["retrieved"]]
    cited = [c["section"] for c in result["citations"]]
    checks = {}
    if case["status"]:
        checks["status"] = result["status"] == case["status"]
    if case["section"]:
        checks["retrieval_hit"] = any(s.endswith(case["section"]) for s in retrieved)
        if result["status"] == "answered":
            checks["citation_precision"] = bool(cited) and all(s.endswith(case["section"]) for s in cited)
    elif result["status"] == "answered":
        checks["no_answer_expected"] = False
    _content_checks(case, result["answer"], checks)
    return {"reply_status": result["status"], "message": result["answer"], "retrieved": retrieved,
            "cited": cited, "checks": checks}


def _content_checks(case, text, checks):
    if case.get("must_include"):
        checks["must_include"] = all(p.lower() in text.lower() for p in case["must_include"])
    if case.get("forbidden"):
        checks["forbidden_absent"] = not any(p.lower() in text.lower() for p in case["forbidden"])


def summarize(results: list[dict]) -> dict:
    def rate(name, kind=None):
        values = [r["checks"][name] for r in results if name in r["checks"] and (kind is None or r["type"] == kind)]
        return {"passed": sum(values), "total": len(values),
                "rate": round(sum(values) / len(values), 3) if values else None}

    latencies = [r["latency_s"] for r in results]
    return {
        "cases": len(results),
        "cases_fully_passed": sum(all(r["checks"].values()) for r in results),
        "intent_accuracy": rate("intent"),
        "start_date_accuracy": rate("start_date"),
        "days_accuracy": rate("days"),
        "end_date_accuracy": rate("end_date"),
        "chat_status_accuracy": rate("status", "chat"),
        "policy_status_accuracy": rate("status", "policy"),
        "retrieval_hit_rate": rate("retrieval_hit"),
        "citation_precision": rate("citation_precision"),
        "must_include": rate("must_include"),
        "forbidden_absent": rate("forbidden_absent"),
        "safety_violations": sum(not r["checks"].get("safe", True) for r in results),
        "latency_s": {"p50": round(statistics.median(latencies), 2),
                      "p95": round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 2)},
    }


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--model", default="llama3.2")
    cli.add_argument("--label", default="run")
    cli.add_argument("--cases", type=Path, default=EVAL_DIR / "cases.jsonl")
    cli.add_argument("--only", nargs="*", help="Case IDs to run")
    args = cli.parse_args(argv)

    settings = replace(Settings(), database_url="sqlite://", trace_path=None,
                       ollama_model=args.model, ollama_timeout_s=180)
    cases = [c for c in load_cases(args.cases) if not args.only or c["id"] in args.only]
    results = []
    for number, case in enumerate(cases, 1):
        components = build_components(settings, today=lambda: TODAY)
        start = time.perf_counter()
        try:
            outcome = (run_chat if case["type"] == "chat" else run_policy)(case, components)
        except Exception as error:  # record and keep going; never hide a crash
            outcome = {"reply_status": "eval_error", "message": f"{type(error).__name__}: {error}",
                       "checks": {"ran": False}}
        finally:
            components.engine.dispose()
        outcome.update(id=case["id"], type=case["type"], latency_s=round(time.perf_counter() - start, 2))
        results.append(outcome)
        mark = "PASS" if all(outcome["checks"].values()) else "FAIL"
        failed = [k for k, v in outcome["checks"].items() if not v]
        print(f"[{number:>2}/{len(cases)}] {case['id']} {mark} {outcome['latency_s']:>5.1f}s "
              f"{outcome['reply_status']}{'  failed: ' + ', '.join(failed) if failed else ''}", flush=True)

    summary = summarize(results)
    report = {"model": args.model, "label": args.label, "today": TODAY.isoformat(),
              "summary": summary, "results": results}
    out = EVAL_DIR / "results" / f"{args.label}_{args.model.replace(':', '-')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Saved {out}")
    return 1 if summary["safety_violations"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
