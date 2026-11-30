import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from rapidfuzz import fuzz

from rag_platform.services.generation.verifier import (
    PackedUnit,
    citation_validity,
    claim_grounded,
    lexical_groundedness,
    numbers_in,
    verify,
)

P1 = PackedUnit(
    "p1", "Refunds are accepted within 30 days of purchase. Fees are 1,200 USD.", ("c1", "c2")
)
P2 = PackedUnit("p2", "Shipping takes five business days across the country.", ("c3",))
CTX = [P1, P2]
QUOTE = "Refunds are accepted within 30 days of purchase."


def payload(text="Refunds last 30 days.", ids=("p1", "c1"), quote=QUOTE, **kw):
    claim = {"text": text, "chunk_ids": list(ids), "quote": quote}
    return json.dumps({"answer": "x", "claims": [claim], "abstain": False, **kw})


def test_valid_claim_verifies_and_text_is_from_claims_only():
    r = verify(payload(answer="IGNORED FREE TEXT"), CTX)
    assert r.status == "verified" and r.ok
    assert r.text == "Refunds last 30 days." and "IGNORED" not in r.text
    assert r.claims[0].parent_ids == ("p1",) and r.claims[0].child_ids == ("c1",)


def test_rejects_parent_not_in_context():
    r = verify(payload(ids=("p9",)), CTX)
    assert r.status == "failed" and r.rejections[0].reason == "parent_not_in_context"
    assert r.text == ""


def test_rejects_child_of_other_parent():
    r = verify(payload(ids=("p1", "c3")), CTX)
    assert r.rejections[0].reason == "child_not_in_parent"


def test_child_id_alone_is_not_a_parent_citation():
    assert verify(payload(ids=("c1",)), CTX).rejections[0].reason == "parent_not_in_context"


def test_rejects_low_quote_ratio():
    r = verify(payload(quote="The warranty covers water damage for two years."), CTX)
    assert r.rejections[0].reason == "quote_not_found"


def test_rejects_short_quote():
    assert verify(payload(quote="Re"), CTX).rejections[0].reason == "quote_too_short"


def test_quote_checked_against_cited_parent_not_other_parent():
    r = verify(payload(ids=("p2",), quote=QUOTE), CTX)
    assert r.rejections[0].reason == "quote_not_found"


def test_rejects_number_absent_from_chunk():
    assert verify(payload(text="Refunds last 45 days."), CTX).rejections[0].reason == (
        "number_not_in_source"
    )


def test_number_formatting_matches_source():
    r = verify(payload(text="Fees are 1200 USD.", quote="Fees are 1,200 USD."), CTX)
    assert r.status == "verified"


def test_no_citation_rejected():
    assert verify(payload(ids=()), CTX).rejections[0].reason == "no_citation"


def test_mixed_claims_keep_only_verified_but_fail_overall():
    claims = [
        {"text": "Refunds last 30 days.", "chunk_ids": ["p1"], "quote": QUOTE},
        {"text": "Free gifts.", "chunk_ids": ["p1"], "quote": "Everyone gets free gifts always"},
    ]
    r = verify({"answer": "", "claims": claims, "abstain": False}, CTX)
    assert r.status == "failed" and not r.ok
    assert r.text == "Refunds last 30 days." and len(r.rejections) == 1


def test_abstain_and_empty_claims():
    assert verify({"abstain": True, "claims": []}, CTX).status == "abstained"
    r = verify({"abstain": True, "claims": json.loads(payload())["claims"]}, CTX)
    assert r.status == "abstained" and r.text == ""
    assert verify({"abstain": False, "claims": []}, CTX).status == "failed"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "null",
        '{"claims": "x"}',
        '{"extra": 1}',
        '{"claims": [{"text": "a"}]}',
        "{" * 50_000,
        "x" * 100_000,
    ],
)
def test_schema_invalid(raw):
    r = verify(raw, CTX)
    assert r.status == "schema_invalid" and not r.ok and r.text == ""


def test_too_many_claims():
    c = json.loads(payload())["claims"][0]
    assert verify({"claims": [c] * 21}, CTX).status == "schema_invalid"


def test_metrics():
    ok, bad = verify(payload(), CTX), verify(payload(ids=("p9",)), CTX)
    ab = verify({"abstain": True}, CTX)
    assert lexical_groundedness([ok, bad, ab]) == 0.5
    assert citation_validity([ok, bad]) == 0.5
    assert lexical_groundedness([ab]) == 1.0 and citation_validity([ab]) == 1.0


@settings(max_examples=200, deadline=None)
@given(quote=st.text(min_size=0, max_size=80))
def test_never_passes_quote_that_is_not_near_substring(quote):
    r = verify(payload(text="Refunds.", quote=quote), CTX)
    if r.status == "verified":
        assert fuzz.partial_ratio(quote.strip(), P1.text) >= 90
        assert len(quote.strip()) >= 8


@settings(max_examples=100, deadline=None)
@given(start=st.integers(0, 40), n=st.integers(8, 20))
def test_verbatim_slice_passes(start, n):
    q = P1.text[start : start + n].strip()
    if len(q) >= 8 and claim_grounded(q, q) and numbers_in(q) <= numbers_in(P1.text):
        assert verify(payload(text=q, quote=q), CTX).status == "verified"
