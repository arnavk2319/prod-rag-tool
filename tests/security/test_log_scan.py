"""Log scan: seeded PII, sentinel question/answer and JWTs never appear in logs or /metrics."""

import os
import re
from pathlib import Path

import httpx
import pytest
import structlog

from rag_platform.api.app import create_app
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.llm.provider import ProviderTimeout
from rag_platform.logging_setup import configure_logging
from rag_platform.services.generation.prompts import PromptProfile
from rag_platform.services.generation.rewrite import Turn, rewrite_query

SENTINELS = [
    "SENTINEL-QUESTION-7f3a9c",
    "SENTINEL-ANSWER-b81d42",
    "jane.doe.seed@example.com",
    "123-45-6789",
    "+1-555-010-7788",
    ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJzZWVkIn0", "c2VlZHNpZw")),  # built at runtime
]
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _assert_clean(text: str, where: str) -> None:
    for s in SENTINELS:
        assert s not in text, f"{where}: leaked {s[:12]}..."
    assert not JWT_RE.search(text), f"{where}: JWT-shaped token in output"


async def test_demo_path_logs_and_metrics_are_clean(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    log = structlog.get_logger("scan")
    q, a, email, ssn, phone, jwt = (SENTINELS[i] for i in (0, 1, 2, 3, 4, 5))

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t")
    r = await client.get("/healthz", headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200

    # log calls shaped like the services' (sensitive keys, nested payloads, lists)
    log.info("chat", question=q, answer=a, token=jwt, authorization=f"Bearer {jwt}")
    log.info("ingest", document={"text": f"{email} {ssn}", "meta": {"content": phone}})
    log.info("trace", turns=[{"content": q, "text": a}], prompt=q, completion=a)

    # a real service path: rewrite falls back after chain exhaustion and must not log the text
    cfg = ChainConfig.model_validate(
        {"models": [{"name": "m", "model_id": "m:t", "base_url": "http://x.test"}]}
    )

    async def nosleep(_: float) -> None:
        return None

    llm = LLMClient(cfg, MockProvider({"m": [ProviderTimeout("t")]}), sleep=nosleep)
    await rewrite_query(llm, q, [Turn("user", f"{email} {ssn}")], PromptProfile(name="default"))

    out = capsys.readouterr()
    _assert_clean(out.out + out.err, "stdout/stderr logs")
    _assert_clean((await client.get("/metrics")).text, "/metrics")


def test_container_log_fixtures_are_clean() -> None:
    """Scan captured container logs (`docker compose logs --no-color > dir/x.log`) if provided."""
    d = os.environ.get("CONTAINER_LOG_DIR")
    if not d or not Path(d).is_dir():
        pytest.skip("CONTAINER_LOG_DIR not set; no container-log fixtures to scan")
    files = list(Path(d).glob("*.log"))
    assert files, f"no *.log files in {d}"
    for f in files:
        _assert_clean(f.read_text(errors="replace"), f.name)
