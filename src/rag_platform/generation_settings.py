"""Generation knobs read from the environment (kept apart from `Settings`; see T-018 findings)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class GenerationSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    generation_enabled: bool = True  # false: evidence-only (top passages + banner, no model call)
    retrieval_only: bool = False  # degraded mode switch; same behaviour as generation disabled


@lru_cache
def get_generation_settings() -> GenerationSettings:
    return GenerationSettings()
