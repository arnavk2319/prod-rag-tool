"""Trace knobs read from the environment (kept apart from `Settings`)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class TraceSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # A hung trace write is abandoned after this long; the request is unaffected.
    trace_write_timeout_s: float = Field(default=2.0, ge=0.1, le=30.0)
    # Retrieved chunks stored per trace (top by score); the total is stored beside them.
    trace_max_chunks: int = Field(default=50, ge=1, le=500)


@lru_cache
def get_trace_settings() -> TraceSettings:
    return TraceSettings()
