"""Ingest worker knobs, read from the environment.

Kept apart from `Settings` (like `chunk_settings`) so a new optional knob does not require an
`.env.example` edit before it can merge; each variable is listed in the T-010 findings for the
human to add. All have safe defaults.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class IngestSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    max_upload_bytes: int = Field(default=20 * 1024 * 1024, ge=1)
    ingest_stream: str = "rag:ingest:jobs"
    ingest_group: str = "ingest-workers"
    ingest_claim_idle_ms: int = Field(default=60_000, ge=0)
    embed_batch_size: int = Field(default=64, ge=1)
    # privileged-ops channel (ADR-0010): shared HMAC key and the API's bounded wait
    admin_job_hmac_key: str = ""
    admin_rpc_timeout_s: float = Field(default=20.0, gt=0, le=25)
    # admin stage route: upper bound for the whole stage (declare, partition, copy, verify, and
    # a re-embed when the embedder or chunker changed). A resumed call continues where it stopped.
    admin_stage_timeout_s: float = Field(default=120.0, gt=0, le=600)
    # dbadmin bounds: a hung handler must not block the single consumer (ADR-0010)
    admin_handler_timeout_s: float = Field(default=25.0, gt=0, le=120)
    admin_statement_timeout_ms: int = Field(default=15_000, ge=1000, le=120_000)
    admin_lock_timeout_ms: int = Field(default=5_000, ge=100, le=60_000)
    # MLflow registry mirror (ADR-0006): per-call timeout, bounded attempts, and how often the
    # worker retries versions still unsynced (0 turns the periodic retry off).
    mlflow_timeout_s: float = Field(default=5.0, gt=0, le=120)
    mlflow_attempts: int = Field(default=2, ge=1, le=5)
    mlflow_resync_interval_s: float = Field(default=60.0, ge=0, le=86_400)
    # wall-clock cap per resync cycle: no new policy is started after it (ADR-0014)
    mlflow_resync_budget_s: float = Field(default=30.0, ge=1, le=600)


@lru_cache
def get_ingest_settings() -> IngestSettings:
    return IngestSettings()
