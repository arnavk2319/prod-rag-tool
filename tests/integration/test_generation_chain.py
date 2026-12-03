"""One test per generation policy row. MockProvider and in-memory retrieval: no network, no DB."""

import json
from datetime import date

import pytest
from evals.metrics_leak import InMemorySource, Rec

from rag_platform.domain.ports import ChildMatch, RetrievedPassage
from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.llm.provider import ProviderTimeout, ProviderUnreachable
from rag_platform.services.generation.service import (
    ABSTAIN_TEXT,
    GenerationService,
)
from rag_platform.services.retrieval.service import (
    RetrievalConfig,
    RetrievalResult,
    RetrievalService,
    Source,
)

PARENT = "Meals during business travel are reimbursed up to $45 per day. Receipts are required."
QUOTE = "reimbursed up to $45 per day"
Q = "How much are meals reimbursed per day?"
LABELS = frozenset({"staff"})


def reply(text: str = "Meals are reimbursed up to $45 per day.", quote: str = QUOTE) -> str:
    claim = {"text": text, "chunk_ids": ["p1", "c1"], "quote": quote}
    return json.dumps({"answer": "ignored free text", "claims": [claim], "abstain": False})


GOOD = reply()
BAD = reply(quote="a quote that is nowhere in the context")


def passage(pid: str = "p1", text: str = PARENT) -> RetrievedPassage:
    kids = (ChildMatch("c1" if pid == "p1" else f"c-{pid}", 0.9, (0, len(text))),)
    return RetrievedPassage(pid, f"doc-{pid}", text, 20, 0.9, kids)


class FixedRetriever:
    def __init__(self, passages: list[RetrievedPassage], weak: bool = False) -> None:
        self.passages, self.weak, self.calls = passages, weak, 0

    async def retrieve(self, query, *, tenant_id, user_labels, as_of=None):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.weak:
            return RetrievalResult("weak", (), {}, "iv1", None, ())
        src = {
            p.parent_id: Source(
                p.parent_id, p.doc_id, 1, (), (0, len(p.text)), date(2024, 1, 1), None, "iv1"
            )
            for p in self.passages
        }
        return RetrievalResult("ok", tuple(self.passages), src, "iv1", 0.9, ())


class Policies:
    """Active-policy stub. Pass the retrieval query embedder's id/version when the retriever
    embeds for real (the generation service refuses a policy built with a different embedder)."""

    def __init__(self, embedder_id: str = "bge-small", embedder_version: str = "1.5") -> None:
        self._id, self._version = embedder_id, embedder_version

    async def get_for_version(self, index_version):  # type: ignore[no-untyped-def]
        me = self

        class P:
            policy_hash = "h" * 64
            embedder_id = me._id
            embedder_version = me._version

        return P()


def chain(fake: bool = True) -> ChainConfig:
    def m(name: str) -> dict[str, object]:
        return {"name": name, "model_id": f"{name}:t", "base_url": "http://ollama.test"}

    models = [m("a"), m("b")]
    if fake:
        models.append({"name": "fake-extractive", "kind": "fake-extractive"})
    return ChainConfig.model_validate({"models": models, "breaker_failures": 2})


async def _nosleep(_: float) -> None:
    return None


def make(script, *, retriever=None, fake=True, gen=True, **kw):  # type: ignore[no-untyped-def]
    provider = MockProvider(script)
    client = LLMClient(chain(fake), provider, sleep=_nosleep)
    retr = retriever or FixedRetriever([passage()])
    svc = GenerationService(
        retr,
        client,
        policies=Policies(),
        settings=GenerationSettings(generation_enabled=gen, **kw),
        guard_settings=GuardrailSettings(),
    )
    return svc, provider, retr, client


async def ask(svc, **kw):  # type: ignore[no-untyped-def]
    return await svc.answer(Q, tenant_id="t1", user_labels=LABELS, **kw)


def called(provider: MockProvider) -> list[str]:
    return [name for name, _ in provider.calls]


async def test_happy_path_response_shape_and_versions() -> None:
    svc, _, _, _ = make({"a": [GOOD]})
    r = await ask(svc)
    assert r.outcome == "answered" and r.mode == "generated" and r.cacheable
    assert r.answer == "Meals are reimbursed up to $45 per day."
    (c,) = r.citations
    assert (c.document_id, c.parent_id, c.chunk_ids) == ("doc-p1", "p1", ("c1",))
    assert PARENT[c.span[0] : c.span[1]] == QUOTE  # span locates the quote in the parent (D-27)
    v = r.versions
    assert v.served_model == "a" and v.policy_hash == "h" * 64
    assert v.index_version == "iv1" and v.embedding_model == "bge-small@1.5"
    assert v.prompt.startswith("rag-answer@")
    assert [(a.model, a.outcome) for a in r.attempts] == [("a", "ok")]


async def test_schema_invalid_gets_one_repair_on_same_model() -> None:
    svc, provider, _, _ = make({"a": ["not json", GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "a"]
    assert r.versions.served_model == "a" and r.outcome == "answered"


async def test_schema_invalid_twice_moves_to_next_model() -> None:
    svc, provider, _, _ = make({"a": ["x", "y"], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "a", "b"]
    assert [a.outcome for a in r.attempts] == ["schema_invalid", "ok"]
    assert r.versions.served_model == "b"


async def test_verification_failure_goes_to_next_model() -> None:
    svc, provider, _, _ = make({"a": [BAD], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "b"]
    assert [a.outcome for a in r.attempts] == ["verify_failed", "ok"]
    assert r.versions.served_model == "b"


async def test_timeout_goes_to_next_model() -> None:
    svc, _, _, _ = make({"a": [ProviderTimeout("t")], "b": [GOOD]})
    r = await ask(svc)
    assert [a.outcome for a in r.attempts] == ["timeout", "ok"]
    assert r.versions.served_model == "b"


async def test_unreachable_goes_to_next_model() -> None:
    svc, _, _, _ = make({"a": [ProviderUnreachable("x"), ProviderUnreachable("x")], "b": [GOOD]})
    r = await ask(svc)
    assert [a.outcome for a in r.attempts] == ["unreachable", "ok"]


async def test_breaker_open_goes_to_next_model() -> None:
    svc, provider, _, client = make({"b": [GOOD]})
    for _ in range(2):
        client.breaker("a").record_failure()
    r = await ask(svc)
    assert called(provider) == ["b"]
    assert [a.outcome for a in r.attempts] == ["breaker_open", "ok"]


async def test_end_of_chain_reaches_fake_extractive() -> None:
    svc, _, _, _ = make({"a": [BAD], "b": [BAD]})
    r = await ask(svc)
    assert r.mode == "fallback" and r.versions.served_model == "fake-extractive"
    assert r.outcome == "answered" and not r.cacheable
    assert [a.model for a in r.attempts] == ["a", "b", "fake-extractive"]
    assert r.answer in PARENT and r.citations[0].parent_id == "p1"


async def test_end_of_chain_without_fake_tier_abstains() -> None:
    svc, _, _, _ = make({"a": [BAD], "b": [BAD]}, fake=False)
    r = await ask(svc)
    assert r.outcome == "abstained" and r.reason == "chain_exhausted" and r.answer == ABSTAIN_TEXT


@pytest.mark.parametrize("how", ["setting", "retrieval_only_setting", "per_call"])
async def test_evidence_only_modes_never_call_a_model_and_are_not_cacheable(how: str) -> None:
    kw: dict[str, object] = {}
    retr = FixedRetriever([passage(f"p{i}", f"{PARENT} {i}") for i in range(1, 6)])
    if how == "setting":
        svc, provider, _, _ = make([], retriever=retr, gen=False)
    elif how == "retrieval_only_setting":
        svc, provider, _, _ = make([], retriever=retr, retrieval_only=True)
    else:
        svc, provider, _, _ = make([], retriever=retr)
        kw["retrieval_only"] = True
    r = await ask(svc, **kw)
    assert provider.calls == []
    assert r.outcome == "evidence_only" and r.banner and not r.cacheable
    assert len(r.evidence) == 3 and r.answer == "" and r.versions.served_model is None


async def test_weak_retrieval_abstains_with_no_model_call() -> None:
    svc, provider, _, _ = make([], retriever=FixedRetriever([], weak=True))
    r = await ask(svc)
    assert provider.calls == []
    assert r.outcome == "abstained" and r.reason == "weak_evidence"
    assert "no supporting context" in r.answer and r.citations == []


async def test_weak_via_real_retrieval_service_and_tenant_filter() -> None:
    from evals.metrics_retrieval import LexicalReranker, terms

    recs = (
        Rec("p1", "c1", "t1", LABELS, PARENT),
        Rec("p2", "c2", "t2", LABELS, "Secret roadmap codename is Falcon."),
    )

    class Emb:
        model_id, dim = "fake", 1

        async def embed_query(self, text):  # type: ignore[no-untyped-def]
            return (0.0,)

    class Clock:
        def now(self):  # type: ignore[no-untyped-def]
            raise AssertionError

    real = RetrievalService(
        InMemorySource(recs, tokenize=terms),
        Emb(),  # type: ignore[arg-type]
        LexicalReranker([r.text for r in recs]),
        Clock(),  # type: ignore[arg-type]
        RetrievalConfig(min_score=0.2),
    )
    svc, provider, _, _ = make({"a": [GOOD]}, retriever=real)
    r = await svc.answer(Q, tenant_id="t1", user_labels=LABELS, as_of=date(2026, 6, 1))
    assert r.outcome == "answered" and "Falcon" not in r.answer
    other = await svc.answer(
        "What is the secret roadmap codename?", tenant_id="t1", user_labels=LABELS,
        as_of=date(2026, 6, 1),
    )  # fmt: skip
    assert other.outcome == "abstained" and other.reason == "weak_evidence"
    assert called(provider) == ["a"]  # only the first question reached a model


async def test_unverified_model_output_never_reaches_the_response() -> None:
    evil = json.dumps(
        {
            "answer": "INJECTED free text",
            "claims": [{"text": "INJECTED claim", "chunk_ids": ["p1"], "quote": "made up quote!!"}],
            "abstain": False,
        }
    )
    svc, _, _, _ = make({"a": [evil], "b": [evil]})
    r = await ask(svc)
    assert "INJECTED" not in r.answer and r.versions.served_model == "fake-extractive"
    svc2, _, _, _ = make({"a": [GOOD]})
    mixed = await ask(svc2)  # the model's free-form `answer` is ignored, claim text is used
    assert "ignored free text" not in mixed.answer


async def test_model_abstain_is_an_abstained_response() -> None:
    abstain = json.dumps({"answer": "", "claims": [], "abstain": True})
    svc, provider, _, _ = make({"a": [abstain]})
    r = await ask(svc)
    assert called(provider) == ["a"]
    assert r.outcome == "abstained" and r.reason == "model_abstained" and r.answer == ABSTAIN_TEXT


async def test_input_guard_rejects_before_retrieval_and_model() -> None:
    svc, provider, retr, _ = make([])
    r = await svc.answer("bad\x00input", tenant_id="t1", user_labels=LABELS)
    assert r.outcome == "rejected" and r.reason == "control_chars"
    assert provider.calls == [] and retr.calls == 0 and not r.cacheable


async def test_output_filter_redacts_answer_text() -> None:
    contact = "Mail bob@example.com for approval."
    text = f"{PARENT} {contact}"
    claim = {"text": contact, "chunk_ids": ["p1"], "quote": contact}
    out = json.dumps({"answer": "", "claims": [claim], "abstain": False})
    svc, _, _, _ = make({"a": [out]}, retriever=FixedRetriever([passage(text=text)]))
    r = await ask(svc)
    assert "bob@example.com" not in r.answer and r.filtered


async def test_chain_exception_keeps_attempts_and_falls_back() -> None:
    svc, _, _, client = make([])

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("chain broke")

    client.generate = boom  # type: ignore[method-assign,assignment]
    r = await ask(svc)
    assert r.versions.served_model == "fake-extractive"
    assert [(a.model, a.outcome) for a in r.attempts] == [
        ("chain", "error"),
        ("fake-extractive", "ok"),
    ]
