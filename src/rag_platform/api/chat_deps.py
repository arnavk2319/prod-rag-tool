"""Wiring for the chat routes: the generation service (overridable in tests)."""

from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from rag_platform.adapters import sql_registry
from rag_platform.adapters._pg import tx
from rag_platform.adapters.embedders import build_embedder, build_reranker
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.adapters.sql_retrieval import SqlHybridSearch
from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.llm.factory import build_llm_client
from rag_platform.retrieval_settings import build_retrieval_config
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.registry import PointerCache
from rag_platform.services.retrieval.service import RetrievalService
from rag_platform.settings import get_settings


class _Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _pointer_cache(dsn: str) -> PointerCache:
    async def fetch() -> dict[str, str]:
        async with tx(dsn) as conn:
            return await sql_registry.list_pointers(conn)

    return PointerCache(fetch)


@lru_cache
def _service() -> GenerationService:
    s = get_settings()
    config = build_retrieval_config()
    retrieval = RetrievalService(
        SqlHybridSearch(s.database_url, config), build_embedder(s), build_reranker(s), _Clock(),
        config,
    )  # fmt: skip
    return GenerationService(
        retrieval,
        build_llm_client(provider_mode=s.provider),
        policies=SqlPolicyRepository(s.database_url),
        traces=SqlTraceWriter(s.database_url),
        pointers=_pointer_cache(s.database_url),
    )


def get_generation_service() -> GenerationService:
    return _service()


Generation = Annotated[GenerationService, Depends(get_generation_service)]
