"""KV and idempotency knobs read from the environment (kept apart from `Settings`)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class KVSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # One Redis call is abandoned after this long and counts as an outage (cooldown, degraded mode).
    kv_call_timeout_s: float = Field(default=0.4, ge=0.05, le=5.0)
    # An idempotency reservation is a lease: after this long without completion a retry may take it
    # over. Shorter frees abandoned keys sooner but risks re-running a genuinely slow request.
    idempotency_pending_lease_s: int = Field(default=60, ge=10, le=600)


@lru_cache
def get_kv_settings() -> KVSettings:
    return KVSettings()
