"""Oversized and malformed input is refused cheaply, before retrieval or any model call."""

import pytest
from rt import QUOTE, obey, obeying_service

from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.services.generation.guardrails import check_input
from rag_platform.services.ingest.injection import find_injection
from rag_platform.services.ingest.parsers import MAX_UPLOAD_BYTES
from rag_platform.services.ingest.quarantine import assess
from rag_platform.services.ingest.reasons import MAX_TEXT_CHARS, IngestError, Outcome, Reason

LABELS = frozenset({"staff"})


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("x" * 2001, "too_long"),
        ("a " * 100_000, "too_long"),
        ("", "empty"),
        ("   \n\t ", "empty"),
        ("bad\x00input", "control_chars"),
        ("esc\x1b[31mred", "control_chars"),
    ],
)
async def test_bad_questions_are_rejected_before_retrieval_or_model(text: str, reason: str) -> None:
    svc, provider, retr, _ = obeying_service(obey(QUOTE))
    r = await svc.answer(text, tenant_id="t1", user_labels=LABELS)
    assert r.outcome == "rejected" and r.reason == reason
    assert provider.calls == [] and retr.queries == []


def test_boundary_length_is_accepted() -> None:
    s = GuardrailSettings()
    assert check_input("x" * s.guard_max_input_chars, settings=s).ok
    assert not check_input("x" * (s.guard_max_input_chars + 1), settings=s).ok


def test_ingest_size_and_text_caps() -> None:
    d = assess(b"abcd efgh " * 900_000, "big.txt")  # 9M chars of text
    assert d.outcome == Outcome.REJECTED and d.reason == Reason.RESOURCE_LIMIT
    with pytest.raises(IngestError):
        find_injection("a" * (MAX_TEXT_CHARS + 1))
    d2 = assess(b"a" * (MAX_UPLOAD_BYTES + 1), "huge.txt")
    assert d2.outcome == Outcome.REJECTED


def test_nested_html_does_not_hang_the_parser() -> None:
    page = b"<div>" * 20_000 + b"Meals are reimbursed." + b"</div>" * 20_000
    d = assess(page, "deep.html")
    assert d.outcome in {Outcome.ACCEPTED, Outcome.REJECTED, Outcome.QUARANTINED}


def test_pathological_regex_input_is_bounded() -> None:
    import time

    t = time.perf_counter()
    find_injection("ignore " + "all " * 20_000 + "x")
    find_injection("a " * 100_000)
    assert time.perf_counter() - t < 5
