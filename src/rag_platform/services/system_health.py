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
SERVICES = ("api", "postgres", "redis", "worker", "mlflow", "prometheus", "grafana", "ollama")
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
        **(inp.probes or {}),
    }
    results = await asyncio.gather(*(_safe(probes[s]) for s in SERVICES))
    return [
        ServiceReport(s, status, link_for(s, inp.public_base_url), detail)
        for s, (status, detail) in zip(SERVICES, results, strict=True)
    ]
