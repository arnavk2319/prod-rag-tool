import json

import httpx

from rag_platform.llm.config import DEFAULT_MODELS_PATH, load_chain_config
from rag_platform.llm.warmup import KEEP_ALIVE, warm_all

CPU_TOK_PER_S = 4.6  # documented CPU reference (docs/e2e/round-4/bugs.md R4-11)


def test_models_config_timeout_covers_cpu_decode() -> None:
    cfg = load_chain_config(DEFAULT_MODELS_PATH)
    ollama = [m for m in cfg.models if m.kind == "ollama"]
    assert ollama
    for m in ollama:
        assert m.timeout_s >= m.max_output_tokens / CPU_TOK_PER_S, m.name


async def test_models_config_warmup_payload() -> None:
    seen: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/generate"
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"done": True})

    cfg = load_chain_config(DEFAULT_MODELS_PATH)
    res = await warm_all(cfg, httpx.MockTransport(handler))
    assert all(res.values()) and len(seen) == len(res) == 3
    assert all(p["keep_alive"] == KEEP_ALIVE and p["stream"] is False for p in seen)


async def test_models_config_warmup_failure_non_fatal() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    cfg = load_chain_config(DEFAULT_MODELS_PATH)
    res = await warm_all(cfg, httpx.MockTransport(handler))
    assert not any(res.values())
