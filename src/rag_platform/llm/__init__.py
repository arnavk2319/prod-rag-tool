"""The one module that calls a language model. Everything else imports from here."""

from rag_platform.llm.breaker import CircuitBreaker
from rag_platform.llm.config import ChainConfig, ModelSpec, load_chain_config
from rag_platform.llm.factory import build_llm_client
from rag_platform.llm.provider import (
    LLMProvider,
    MockProvider,
    OpenAICompatProvider,
    ProviderReply,
)
from rag_platform.llm.schemas import Claim, GenerationOutput
from rag_platform.llm.wrapper import Attempt, LLMClient, LLMResult

__all__ = [
    "Attempt",
    "ChainConfig",
    "CircuitBreaker",
    "Claim",
    "GenerationOutput",
    "LLMClient",
    "LLMProvider",
    "LLMResult",
    "MockProvider",
    "ModelSpec",
    "OpenAICompatProvider",
    "ProviderReply",
    "build_llm_client",
    "load_chain_config",
]
