"""Builds the client from env settings; `LLM_MOCK=true` swaps every model for the mock provider."""

from pathlib import Path

from rag_platform.llm.config import load_chain_config
from rag_platform.llm.provider import LLMProvider, MockProvider, OpenAICompatProvider
from rag_platform.llm.settings import LLMSettings, get_llm_settings
from rag_platform.llm.wrapper import LLMClient


def build_llm_client(
    settings: LLMSettings | None = None, provider: LLMProvider | None = None
) -> LLMClient:
    s = settings or get_llm_settings()
    config = load_chain_config(Path(s.llm_models_config) if s.llm_models_config else None)
    if provider is None:
        provider = MockProvider() if s.llm_mock else OpenAICompatProvider()
    return LLMClient(config, provider)
