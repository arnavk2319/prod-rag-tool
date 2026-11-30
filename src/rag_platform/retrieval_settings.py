"""Retrieval knobs, read from the environment.

Kept apart from `Settings` (like `ingest_settings` and `chunk_settings`) so an optional knob does
not need an `.env.example` edit before it can merge; each variable is listed in the T-012
findings. `CONTEXT_TOKEN_BUDGET` and `RERANK_MIN_SCORE` live in `Settings`, `PARENT_TOP_N` in
`ChunkSettings`; `build_retrieval_config` joins the three.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from rag_platform.chunk_settings import get_chunk_settings
from rag_platform.services.retrieval.service import RetrievalConfig
from rag_platform.settings import get_settings


class RetrievalSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    retrieval_vector_top_k: int = Field(default=30, ge=1, le=200)
    retrieval_text_top_k: int = Field(default=30, ge=1, le=200)
    retrieval_rrf_k: int = Field(default=60, ge=1)
    retrieval_rrf_keep: int = Field(default=20, ge=1, le=100)
    retrieval_rerank_top_n: int = Field(default=5, ge=1, le=50)
    retrieval_hnsw_ef_search: int = Field(default=100, ge=10, le=1000)
    retrieval_max_query_chars: int = Field(default=2000, ge=1)

    @model_validator(mode="after")
    def _keep_covers_rerank(self) -> "RetrievalSettings":
        if self.retrieval_rrf_keep < self.retrieval_rerank_top_n:
            raise ValueError("RETRIEVAL_RRF_KEEP must be at least RETRIEVAL_RERANK_TOP_N")
        return self


@lru_cache
def get_retrieval_settings() -> RetrievalSettings:
    return RetrievalSettings()


def build_retrieval_config() -> RetrievalConfig:
    r, s = get_retrieval_settings(), get_settings()
    return RetrievalConfig(
        vector_top_k=r.retrieval_vector_top_k,
        text_top_k=r.retrieval_text_top_k,
        rrf_k=r.retrieval_rrf_k,
        rrf_keep=r.retrieval_rrf_keep,
        rerank_top_n=r.retrieval_rerank_top_n,
        parent_top_n=get_chunk_settings().parent_top_n,
        token_budget=s.context_token_budget,
        min_score=s.rerank_min_score,
        max_query_chars=r.retrieval_max_query_chars,
        hnsw_ef_search=r.retrieval_hnsw_ef_search,
    )
