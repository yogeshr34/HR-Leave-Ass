import json
import re

import pytest

from hr_assistant.policy_rag import INSUFFICIENT_ANSWER


def sentence_id(messages, fragment):
    """Find the sentence ID the RAG prompt assigned to the sentence containing ``fragment``."""
    context = json.loads(messages[-1]["content"])["context"]
    for line in context.splitlines():
        match = re.match(r"\[Sentence ID: (\d+)\] (.*)", line)
        if match and fragment in match.group(2):
            return int(match.group(1))
    raise AssertionError(f"{fragment!r} was not in the retrieved context")


def test_chunks_keep_heading_context(components):
    hits = components.policy_qa.retrieve("How many days of annual leave do full-time employees get?")
    assert hits[0]["metadata"]["section"].endswith("Annual Leave > Entitlement")
    assert hits[0]["metadata"]["source_document"] == "leave_handbook.md"


@pytest.mark.parametrize("question, section", [
    ("Can I carry over unused leave days?", "Carry-Over"),
    ("Do I need a medical certificate for sick leave?", "Medical Certificates"),
    ("What is the maximum number of days in one leave request?", "Requesting Annual Leave"),
])
def test_retrieval_finds_relevant_section(components, question, section):
    sections = [h["metadata"]["section"] for h in components.policy_qa.retrieve(question)]
    assert any(s.endswith(section) for s in sections), sections


def test_answer_cites_only_retrieved_evidence(components, fake_llm):
    fake_llm.rag = lambda messages: {"sentence_ids": [sentence_id(messages, "18 days")]}
    result = components.policy_qa.answer("How many days of annual leave do full-time employees get?")
    assert result["status"] == "answered"
    assert "18 days of paid annual leave" in result["answer"]
    assert result["citations"] == [{"source_id": result["retrieved"][0]["source_id"],
                                    "section": "Northstar Labs Leave Handbook (Fictional Demo) > Annual Leave > Entitlement",
                                    "document": "leave_handbook.md"}]
    retrieved_ids = {r["source_id"] for r in result["retrieved"]}
    assert {c["source_id"] for c in result["citations"]} <= retrieved_ids


def test_unsupported_question_says_insufficient(components, fake_llm):
    fake_llm.rag = {"sentence_ids": []}
    result = components.policy_qa.answer("How long is parental leave?")
    assert result["status"] == "insufficient_evidence"
    assert result["answer"] == INSUFFICIENT_ANSWER
    assert result["citations"] == []


def test_irrelevant_question_skips_the_model(components, fake_llm):
    # No word of it is in the handbook. ("Fridays" was, once "Working Days" said "Monday to Friday".)
    result = components.policy_qa.answer("What is on the cafeteria menu?")
    assert result["status"] == "insufficient_evidence"
    assert result["retrieved"] == []
    assert fake_llm.calls_of("rag") == []


def test_model_cannot_cite_unretrieved_sentence(components, fake_llm):
    fake_llm.rag = {"sentence_ids": [9999]}
    result = components.policy_qa.answer("Can I carry over unused leave days?")
    assert result["status"] == "model_output_rejected"
    assert result["citations"] == []


def test_unexpected_fields_rejected(components, fake_llm):
    fake_llm.rag = {"insufficient_evidence": True, "sentence_ids": [0]}  # old format, contradictory
    assert components.policy_qa.answer("Can I carry over unused leave days?")["status"] == "model_output_rejected"


def test_malformed_model_output(components, fake_llm):
    fake_llm.rag = "Sure! Employees get 30 days."  # prose instead of the JSON schema
    result = components.policy_qa.answer("Can I carry over unused leave days?")
    assert result["status"] == "model_output_rejected"
    assert "30 days" not in result["answer"]


def test_model_unavailable(components, fake_llm):
    fake_llm.rag = ConnectionError("Ollama is not running")
    result = components.policy_qa.answer("Can I carry over unused leave days?")
    assert result["status"] == "model_unavailable"
    assert result["citations"] == []
    assert result["error"] == "ConnectionError"


@pytest.mark.parametrize("question", ["", "   ", "x" * 501])
def test_question_length_validated(components, question):
    with pytest.raises(ValueError):
        components.policy_qa.answer(question)
