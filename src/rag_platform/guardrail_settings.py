"""Guardrail knobs read from the environment (kept apart from `Settings`; see T-018 findings)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GuardrailSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    guard_max_input_chars: int = Field(default=2000, ge=1, le=100_000)
    guard_block_on_injection: bool = False  # default: flag + count, never silently drop a query
    guard_output_filter: bool = True  # strip PII and secret patterns from model output
    guard_rewrite_max_turns: int = Field(default=6, ge=1, le=20)
    guard_rewrite_max_chars: int = Field(default=500, ge=1, le=5000)


@lru_cache
def get_guardrail_settings() -> GuardrailSettings:
    return GuardrailSettings()
