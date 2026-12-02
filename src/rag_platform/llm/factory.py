"""Builds the client from env settings; `LLM_MOCK=true` swaps every model for the mock provider."""

from pathlib import Path

from rag_platform.llm.config import ChainConfig, load_chain_config
from rag_platform.llm.provider import LLMProvider, MockProvider, OpenAICompatProvider
from rag_platform.llm.settings import LLMSettings, get_llm_settings
from rag_platform.llm.wrapper import LLMClient


def select_chain(config: ChainConfig, provider_mode: str | None) -> ChainConfig:
    """PROVIDER=fake keeps only fake-extractive entries (no unused real models); real or None
    keeps the models.yaml order unchanged."""
    if provider_mode != "fake":
        return config
    fakes = [m for m in config.models if m.kind == "fake-extractive"]
    return config.model_copy(update={"models": fakes}) if fakes else config


def build_llm_client(
    settings: LLMSettings | None = None,
    provider: LLMProvider | None = None,
    provider_mode: str | None = None,
) -> LLMClient:
    s = settings or get_llm_settings()
    config = load_chain_config(Path(s.llm_models_config) if s.llm_models_config else None)
    config = select_chain(config, provider_mode)
    if provider is None:
        provider = MockProvider() if s.llm_mock else OpenAICompatProvider()
    return LLMClient(config, provider, total_budget_s=s.request_total_budget_s)
