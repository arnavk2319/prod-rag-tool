"""LLM knobs read from the environment (kept apart from `Settings`; see `retrieval_settings`)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    llm_mock: bool = False  # deterministic mock provider for every model, no network
    # total seconds one request may spend walking the model chain; 0 disables the cap. The
    # per-attempt timeout_s in models.yaml is capped by what is left of it. Default 150 s is
    # above one warm CPU call (about 100 s observed) yet bounded.
    request_total_budget_s: float = Field(default=150.0, ge=0, le=3600)
    llm_models_config: str = Field(default="")  # path override; empty = config/models.yaml


@lru_cache
def get_llm_settings() -> LLMSettings:
    return LLMSettings()
