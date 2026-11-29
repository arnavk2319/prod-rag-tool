"""T-020: the LLM metric names and labels the spec promises are exposed on /metrics."""

import httpx

from rag_platform.api.app import create_app
from rag_platform.generation_settings import GenerationSettings
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.generation.trace import InMemoryTraceWriter
from rag_platform.services.retrieval.service import RetrievalResult


class WeakRetriever:
    async def retrieve(self, query, *, tenant_id, user_labels, as_of=None):  # type: ignore[no-untyped-def]
        return RetrievalResult("weak", (), {}, "iv1", None, ())


async def test_llm_metrics_on_metrics_endpoint() -> None:
    from prometheus_client import Counter

    from rag_platform import metrics

    metrics.LLM_REQUESTS.labels("m", "ok").inc()
    metrics.LLM_FALLBACK.labels("m", "n", "timeout").inc()
    metrics.LLM_LATENCY.labels("m").observe(0.2)
    metrics.LLM_TOKENS.labels("m", "in").inc(3)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        text = (await c.get("/metrics")).text
    assert 'rag_llm_requests_total{model="m",outcome="ok"}' in text
    assert 'rag_llm_fallback_total{from="m",reason="timeout",to="n"}' in text
    assert 'rag_llm_latency_seconds_bucket{le="0.25",model="m"}' in text
    assert 'rag_llm_tokens_total{dir="in",model="m"}' in text
    assert isinstance(metrics.TRACE_WRITE_FAILED, Counter)


async def test_service_with_writer_emits_one_record_for_abstain() -> None:
    chain = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )
    w = InMemoryTraceWriter()
    svc = GenerationService(
        WeakRetriever(), LLMClient(chain, MockProvider()),
        settings=GenerationSettings(), traces=w,
    )  # fmt: skip
    await svc.answer("q?", tenant_id="t", user_labels=frozenset())
    (rec,) = w.records
    assert rec.outcome == "abstained" and rec.llm["served_model"] == "none"
