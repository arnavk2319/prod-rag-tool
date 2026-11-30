"""Chat-message PII knobs read from the environment (ADR-0013)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ChatPiiSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # Redact PII from question and answer text before it is written to chat_messages.
    chat_redact_before_store: bool = True
    # The retention job deletes messages older than this many days (and the sessions left empty).
    chat_retention_days: int = Field(default=30, ge=1, le=3650)


@lru_cache
def get_chat_pii_settings() -> ChatPiiSettings:
    return ChatPiiSettings()
