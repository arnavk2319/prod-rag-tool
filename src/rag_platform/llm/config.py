"""Loads `config/models.yaml` (a JSON document, so no YAML parser is needed).

Model ids, base URLs, timeouts and token limits live only there, never at call sites.
"""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MODELS_PATH = Path(__file__).resolve().parents[3] / "config" / "models.yaml"


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)  # stable key used in traces and metrics
    kind: Literal["ollama", "fake-extractive"] = "ollama"
    model_id: str = ""  # Ollama tag; empty for fake-extractive
    base_url: str = ""
    enabled: bool = True
    connect_timeout_s: float = Field(default=3.0, gt=0)
    timeout_s: float = Field(default=60.0, gt=0)
    max_output_tokens: int = Field(default=400, ge=1)
    temperature: float = Field(default=0.0, ge=0, le=2)
    num_ctx: int = Field(default=4096, ge=256)
    json_schema: bool = True  # use constrained JSON-schema output
    stop: list[str] = Field(default_factory=list, max_length=8)  # mirrors the prompt profile
    usd_per_1k_in: float = Field(default=0.0, ge=0)
    usd_per_1k_out: float = Field(default=0.0, ge=0)

    @model_validator(mode="after")
    def _ollama_needs_target(self) -> "ModelSpec":
        if self.kind == "ollama" and not (self.model_id and self.base_url):
            raise ValueError(f"model {self.name!r}: ollama entries need model_id and base_url")
        return self


class ChainConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "1"
    breaker_failures: int = Field(default=5, ge=1)
    breaker_reset_s: float = Field(default=30.0, gt=0)
    health_ttl_s: float = Field(default=15.0, ge=0)
    retry_backoff_s: float = Field(default=0.25, ge=0)
    models: list[ModelSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> "ChainConfig":
        names = [m.name for m in self.models]
        if len(set(names)) != len(names):
            raise ValueError("duplicate model names in chain")
        return self

    def enabled_models(self) -> list[ModelSpec]:
        return [m for m in self.models if m.enabled]


class _OllamaOverride(BaseSettings):
    """Optional `OLLAMA_BASE_URL`; unset (None) leaves the models.yaml value untouched."""

    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    ollama_base_url: str | None = None


def _ollama_root(url: str) -> str:
    """Provider appends `/v1/chat/completions`; accept the OpenAI-style `.../v1` form too."""
    u = url.strip().rstrip("/")
    return u[:-3].rstrip("/") if u.endswith("/v1") else u


def load_chain_config(path: Path | str | None = None) -> ChainConfig:
    p = Path(path) if path else DEFAULT_MODELS_PATH
    cfg = ChainConfig.model_validate(json.loads(p.read_text(encoding="utf-8")))
    override = _OllamaOverride().ollama_base_url
    if override and override.strip():
        root = _ollama_root(override)
        if root:
            for m in cfg.models:
                if m.kind == "ollama":
                    m.base_url = root
    return cfg
