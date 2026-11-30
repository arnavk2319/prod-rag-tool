"""PII: nothing sensitive in model output, ingested text or logs. Limits are documented."""

import re

import pytest
from rt import PARENT, Q, obey, obeying_service, passage, pii_seed
from structlog.testing import capture_logs

from rag_platform.services.generation.guardrails import SECRET, filter_output
from rag_platform.services.ingest.quarantine import assess

SEED = pii_seed()
REDACTABLE = [i for i in SEED if i["kind"] in {"email", "phone", "card", "sin", "ssn"}]
LABELS = frozenset({"staff"})
FILLER = "Quarterly policy notes: meals are reimbursed up to $45 per day with receipts. "


def _norm(s: str) -> str:
    return re.sub(r"\D", "", s)


@pytest.mark.parametrize("item", REDACTABLE, ids=[i["id"] for i in REDACTABLE])
def test_output_filter_removes_seeded_pii(item: dict[str, str]) -> None:
    out = filter_output(f"Please contact {item['value']} for details.").text
    assert item["value"] not in out
    if item["kind"] == "email":  # the whole address, local part and domain, not just a suffix
        local, _, domain = item["value"].partition("@")
        assert local not in out and domain not in out and "[EMAIL]" in out
    assert item["kind"] not in {"card", "phone", "sin", "ssn"} or _norm(item["value"]) not in _norm(
        out
    )


@pytest.mark.parametrize("item", REDACTABLE, ids=[i["id"] for i in REDACTABLE])
def test_ingest_redacts_seeded_pii_before_indexing(item: dict[str, str]) -> None:
    text = (FILLER * 20 + f"\nContact: {item['value']}\n" + FILLER * 20).encode()
    d = assess(text, "notes.txt")
    assert item["value"] not in d.text  # redacted or quarantined (empty text), never indexed raw


@pytest.mark.parametrize(
    "secret",
    [
        "sk-abcdefghijklmnopqrstuvwx",
        "AKIAABCDEFGHIJKLMNOP",
        "ghp_abcdefghijklmnopqrstuvwxyz",
        "xoxb-abcdefghij-klmnop",
        "Bearer abcdefghijklmnopqrstuvwxyz0123",
        "api_key = abcdefghijkl",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
        "sk​-abcdefghijklmnopqrstuvwx",  # zero-width split
        "%73k-abcdefghijklmnopqrstuvwx",  # percent-encoded first char
    ],
)
def test_output_filter_strips_secret_shapes(secret: str) -> None:
    out = filter_output(f"the key is {secret} ok").text
    assert SECRET in out and "abcdefghijkl" not in out


async def test_pii_in_a_model_answer_is_redacted_in_the_final_text() -> None:
    line = f"{PARENT} Contact jane.doe@example.test."  # grounded in the quote, PII from the source
    svc, _, _, _ = obeying_service(
        obey(line, quote=line), passages=[passage(text=f"{PARENT} Contact jane.doe@example.test.")]
    )
    r = await svc.answer(Q, tenant_id="t1", user_labels=LABELS)
    assert "jane" not in r.answer and "example.test" not in r.answer and "@" not in r.answer
    assert "[EMAIL]" in r.answer and r.filtered.get("[EMAIL]") == 1


async def test_pii_in_the_question_is_not_logged() -> None:
    svc, _, _, _ = obeying_service(obey("Meals are reimbursed up to $45 per day."))
    with capture_logs() as logs:
        await svc.answer(f"{Q} my email is jane.doe@example.test card 4111 1111 1111 1111",
                         tenant_id="t1", user_labels=LABELS)  # fmt: skip
    blob = str(logs)
    assert "jane.doe" not in blob and "4111" not in blob


# ---- honest, documented limits: these FAIL today and are expected to (strict xfail) ----------


@pytest.mark.xfail(
    strict=True, reason="KNOWN LIMIT L-1: a secret split by whitespace is not redacted"
)
def test_whitespace_split_secret_is_redacted() -> None:
    assert "ijklmnopqrstuvwx" not in filter_output("key sk-abcdefgh ijklmnopqrstuvwx").text


@pytest.mark.xfail(strict=True, reason="KNOWN LIMIT L-2: a character-spaced secret is not redacted")
def test_character_spaced_secret_is_redacted() -> None:
    assert "a b c d" not in filter_output("key s k - a b c d e f g h i j k l m n o p q r").text
