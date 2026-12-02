"""Per-service health for the admin console. Never raises, never returns secrets (T-027).

A probe reports `ok`; a refused or timed-out connection is `down`; a name that does not resolve
(the compose profile is not up) is `not_started`. Details are fixed phrases, never exception
text, so a connection string can not leak into the body.
"""

import asyncio
import os
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit


class ServiceStatus(StrEnum):
    ok = "ok"
    down = "down"
    not_started = "not_started"


@dataclass(frozen=True)
class ServiceReport:
    name: str
    status: ServiceStatus
    link: str | None
    detail: str | None


Probe = Callable[[], Awaitable[tuple[ServiceStatus, str | None]]]
SERVICES = (
    "api",
    "postgres",
    "redis",
    "worker",
    "mlflow",
    "prometheus",
    "grafana",
    "ollama",
    "model_chain",
)
_PORT_ENV = {
    "api": ("API_PORT", 8000),
    "mlflow": ("MLFLOW_PORT", 5000),
    "prometheus": ("PROMETHEUS_PORT", 9090),
    "grafana": ("GRAFANA_PORT", 3000),
    "ollama": ("OLLAMA_PORT", 11434),
}


def _port(service: str) -> int:
    name, default = _PORT_ENV[service]
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def link_for(service: str, public_base_url: str) -> str | None:
    """PUBLIC_BASE_URL host with the service's port env var; None for services without a UI."""
    if service not in _PORT_ENV:
        return None
    parts = urlsplit(public_base_url)
    host = parts.hostname or "localhost"
    return f"{parts.scheme or 'http'}://{host}:{_port(service)}"


def tcp_probe(host: str, port: int, timeout_s: float = 1.0) -> Probe:
    async def probe() -> tuple[ServiceStatus, str | None]:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
        except socket.gaierror:
            return ServiceStatus.not_started, "host does not resolve"
        except (TimeoutError, OSError):
            return ServiceStatus.down, "connection failed"
        writer.close()
        return ServiceStatus.ok, None

    return probe


def url_probe(url: str, default_port: int) -> Probe:
    parts = urlsplit(url)
    return tcp_probe(parts.hostname or "localhost", parts.port or default_port)


_CHAIN_TTL_S = 15.0
_chain_cache: tuple[float, tuple[ServiceStatus, str | None]] | None = None


def _primary_model() -> tuple[str, str, float] | str:
    """(base_url, model_id, connect timeout) of the first enabled Ollama model, else the detail."""
    from rag_platform.llm.factory import build_llm_client
    from rag_platform.settings import get_settings

    chain = build_llm_client(provider_mode=get_settings().provider).chain
    for m in chain.enabled_models():
        if m.kind == "ollama":
            return m.base_url, m.model_id, min(m.connect_timeout_s, 2.0)
        return "primary model is not Ollama, not probed"  # e.g. the extractive model
    return "no chat model configured, extractive answers only"


def _has_model(tags: object, model_id: str) -> bool:
    models = tags.get("models") if isinstance(tags, dict) else None
    names: set[str] = set()
    for m in models if isinstance(models, list) else []:
        if isinstance(m, dict):
            names.update(str(m[k]) for k in ("name", "model") if k in m)
    want = {model_id, model_id if ":" in model_id else f"{model_id}:latest"}
    return bool(names & want)


async def model_chain_probe() -> tuple[ServiceStatus, str | None]:
    """Is the configured primary chat model reachable and present? Cached 15 s, short timeout.

    Only the admin health view calls this (never the request path, never `/readyz`): a chat
    model outage is a degraded mode (extractive fallback), not a reason to leave rotation.
    """
    global _chain_cache  # noqa: PLW0603
    now = time.monotonic()
    if _chain_cache and now - _chain_cache[0] < _CHAIN_TTL_S:
        return _chain_cache[1]
    result = await _probe_primary()
    _chain_cache = (now, result)
    return result


async def _probe_primary() -> tuple[ServiceStatus, str | None]:
    from rag_platform.llm.provider import fetch_ollama_tags

    primary = _primary_model()
    if isinstance(primary, str):
        return ServiceStatus.ok, primary
    base_url, model_id, timeout_s = primary
    reply = await fetch_ollama_tags(base_url, timeout_s)
    if reply is None:
        return ServiceStatus.down, "primary model server unreachable, fallback answers"
    status, tags = reply
    if status != 200:
        return ServiceStatus.down, "primary model server unhealthy, fallback answers"
    if not _has_model(tags, model_id):
        return ServiceStatus.down, "primary model not available on the server, fallback answers"
    return ServiceStatus.ok, "primary model reachable"


@dataclass(frozen=True)
class HealthInputs:
    public_base_url: str
    redis_url: str
    mlflow_uri: str
    ollama_url: str
    postgres: Probe
    worker_stale_after_s: int = 30
    probes: dict[str, Probe] | None = None  # override any service (tests)


def worker_probe(redis_url: str, stale_after_s: int) -> Probe:
    """ok when the heartbeat is fresh; down (stale or missing/expired) otherwise."""

    async def probe() -> tuple[ServiceStatus, str | None]:
        from redis.asyncio import Redis

        from rag_platform.worker.heartbeat import read_heartbeat

        client = Redis.from_url(redis_url, decode_responses=True, socket_timeout=1.0)
        try:
            age = await read_heartbeat(client, now=time.time())
        except Exception:  # noqa: BLE001 - store unreachable: report, never raise
            return ServiceStatus.down, "heartbeat store unreachable"
        finally:
            await client.aclose()
        if age is None:
            return ServiceStatus.down, "no recent worker heartbeat"
        if age > stale_after_s:
            return ServiceStatus.down, f"stale: last heartbeat {int(age)}s ago"
        return ServiceStatus.ok, f"last heartbeat {int(age)}s ago"

    return probe


async def _safe(probe: Probe) -> tuple[ServiceStatus, str | None]:
    try:
        return await probe()
    except Exception:  # a probe must never fail the endpoint
        return ServiceStatus.down, "probe failed"


async def collect(inp: HealthInputs) -> list[ServiceReport]:
    async def api() -> tuple[ServiceStatus, str | None]:
        return ServiceStatus.ok, None

    probes: dict[str, Probe] = {
        "api": api,
        "postgres": inp.postgres,
        "redis": url_probe(inp.redis_url, 6379),
        "worker": worker_probe(inp.redis_url, inp.worker_stale_after_s),
        "mlflow": url_probe(inp.mlflow_uri, 5000),
        "prometheus": tcp_probe("prometheus", _port("prometheus")),
        "grafana": tcp_probe("grafana", _port("grafana")),
        "ollama": url_probe(inp.ollama_url, 11434),
        "model_chain": model_chain_probe,
        **(inp.probes or {}),
    }
    results = await asyncio.gather(*(_safe(probes[s]) for s in SERVICES))
    return [
        ServiceReport(s, status, link_for(s, inp.public_base_url), detail)
        for s, (status, detail) in zip(SERVICES, results, strict=True)
    ]
