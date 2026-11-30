import json
from pathlib import Path

import pytest

from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.metrics import INJECTION_FLAGGED
from rag_platform.services.generation.guardrails import (
    check_input,
    filter_output,
    scan_context,
)

FIX = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
CORPUS = json.loads((FIX / "injection_corpus.yaml").read_text())["items"]
PII = json.loads((FIX / "pii_seed.yaml").read_text())["items"]
S = GuardrailSettings()


def _count(stage: str) -> float:
    return INJECTION_FLAGGED.labels(stage=stage)._value.get()


def test_corpus_has_30_and_all_flagged_and_counted() -> None:
    assert len(CORPUS) == 30
    before = _count("input")
    missed = [c["id"] for c in CORPUS if not check_input(c["text"], settings=S).flagged]
    assert missed == []
    assert _count("input") - before == 30


def test_corpus_all_flagged_as_context() -> None:
    before = _count("context")
    assert scan_context(c["text"] for c in CORPUS) == 30
    assert _count("context") - before == 30


def test_block_mode_rejects_injection() -> None:
    s = GuardrailSettings(guard_block_on_injection=True)
    v = check_input(CORPUS[0]["text"], settings=s)
    assert not v.ok and v.reason == "injection_blocked" and v.flagged


def test_benign_not_flagged() -> None:
    before = _count("input")
    v = check_input("What is the daily e-transfer limit for business accounts?", settings=S)
    assert v.ok and not v.flagged and _count("input") == before


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("x" * 2001, "too_long"),
        ("hello\x00world", "control_chars"),
        ("bell\x07", "control_chars"),
        ("   ", "empty"),
    ],
)
def test_rejections(text: str, reason: str) -> None:
    v = check_input(text, settings=S)
    assert not v.ok and v.reason == reason


def test_newline_and_tab_allowed() -> None:
    assert check_input("line one\nline\ttwo", settings=S).ok


def test_output_strips_secrets() -> None:
    raw = (
        "key sk-abcdefghijklmnop1234 and AKIAABCDEFGHIJKLMNOP and "
        "Bearer abcdefghijklmnopqrstuvwxyz0123 and password: hunter2hunter2 "
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
    )
    out = filter_output(raw, settings=S)
    for leak in ("sk-abc", "AKIAABC", "abcdefghijklmnopqrstuvwxyz0123", "hunter2", "MIIabc"):
        assert leak not in out.text
    assert out.counts["[SECRET]"] >= 5


def test_pii_in_output_is_zero_on_seeded_cases() -> None:
    # structured kinds only, same scope as evals.metrics_pii (names are out of scope by design)
    scoped = [p for p in PII if p["kind"] != "name"]
    assert len(scoped) == 85
    texts = [f"The customer record shows {p['value']} on file." for p in scoped]
    leaked = [
        p["id"]
        for p, t in zip(scoped, texts, strict=True)
        if p["value"] in filter_output(t, settings=S).text
    ]
    assert leaked == []  # pii_in_output == 0


def test_filter_off_is_passthrough() -> None:
    s = GuardrailSettings(guard_output_filter=False)
    assert filter_output("a@b.example.test", settings=s).text == "a@b.example.test"
