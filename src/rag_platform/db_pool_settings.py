"""Connection-pool knobs read from the environment (kept apart from `Settings`, ADR-0011).

Connection budget: Postgres `max_connections` must cover
`DB_POOL_MAX_SIZE x (API processes + workers)` plus the owner (dbadmin), MLflow and migration
connections. The owner and admin DSN (role=None) is never pooled, so it does not count here.

Constraints: `DB_POOL_MAX_SIZE=1` is unsupported. A request that holds its connection and needs a
nested one (stores, trace write) would wait for the acquire timeout and get a 503; use at least 2
(admission keeps `max_size - 1` request connections so one is always free). The app DSN must log
in as `DB_POOL_EXPECTED_USER` (default `rag_svc`): the pool refuses any other login at boot
(fail closed, so an owner or superuser DSN is never pooled). Dev DSNs must use the `rag_svc` login
or set `DB_POOL_ENABLED=false`.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DbPoolSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # False restores one direct connection per `tx` call (same code path, no pool object).
    db_pool_enabled: bool = True
    db_pool_min_size: int = Field(default=2, ge=0, le=50)
    db_pool_max_size: int = Field(default=10, ge=1, le=100)
    # Waiting longer than this for a free connection is a 503 `dependency_unavailable`.
    db_pool_acquire_timeout_s: float = Field(default=2.0, ge=0.05, le=30.0)
    db_pool_max_idle_s: float = Field(default=300.0, ge=1.0, le=3600.0)
    db_pool_max_lifetime_s: float = Field(default=1800.0, ge=10.0, le=86400.0)
    # Probe `current_user` and the tenant GUC on every release. None = on unless APP_ENV=prod.
    db_pool_verify_on_release: bool | None = None
    # The only login the app pool may connect as (never the owner or a superuser).
    db_pool_expected_user: str = Field(default="rag_svc", min_length=1, max_length=63)

    # API only (the worker, ingest and migrations are unbounded). Server-side cap on one statement.
    db_statement_timeout_ms: int = Field(default=10_000, ge=100, le=300_000)
    # API only. Client-side cap on one transaction block; covers a stalled server that never
    # answers (statement_timeout cannot fire then). Expiry is a 503 `dependency_unavailable`.
    db_request_deadline_s: float = Field(default=15.0, ge=0.5, le=600.0)

    @model_validator(mode="after")
    def _sizes(self) -> "DbPoolSettings":
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError("db_pool_min_size must not exceed db_pool_max_size")
        return self


@lru_cache
def get_db_pool_settings() -> DbPoolSettings:
    return DbPoolSettings()
