"""LLM knobs read from the environment (kept apart from `Settings`; see `retrieval_settings`)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    llm_mock: bool = False  # deterministic mock provider for every model, no network
    llm_models_config: str = Field(default="")  # path override; empty = config/models.yaml


@lru_cache
def get_llm_settings() -> LLMSettings:
    return LLMSettings()
