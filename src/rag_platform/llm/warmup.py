"""Warm the local Ollama models so the first user request does not pay the model load (R4-11).

Bounded and non-fatal: every failure is logged and the process exits 0.
Run: `uv run python -m rag_platform.llm.warmup` (called by `make up-llm`).
"""

import asyncio
import logging
import sys
from pathlib import Path

import httpx

from rag_platform.llm.config import ChainConfig, ModelSpec, load_chain_config

log = logging.getLogger("rag.llm.warmup")
WARMUP_TIMEOUT_S = 180.0
KEEP_ALIVE = "30m"


def warmup_payload(spec: ModelSpec) -> dict[str, object]:
    """Tiny generate request that loads the model and keeps it resident."""
    return {
        "model": spec.model_id,
        "prompt": "ok",
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": {"num_predict": 1, "num_ctx": spec.num_ctx},
    }


async def warm_model(spec: ModelSpec, transport: httpx.AsyncBaseTransport | None = None) -> bool:
    timeout = httpx.Timeout(WARMUP_TIMEOUT_S, connect=spec.connect_timeout_s)
    try:
        async with httpx.AsyncClient(
            base_url=spec.base_url, timeout=timeout, transport=transport
        ) as c:
            r = await c.post("/api/generate", json=warmup_payload(spec))
            r.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("warmup failed model=%s error=%s", spec.name, type(exc).__name__)
        return False
    log.info("warmup ok model=%s", spec.name)
    return True


async def warm_all(
    config: ChainConfig, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for spec in config.enabled_models():
        if spec.kind == "ollama":
            out[spec.name] = await warm_model(spec, transport)
    return out


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = argv if argv is not None else sys.argv[1:]
    config = load_chain_config(Path(args[0]) if args else None)
    results = asyncio.run(warm_all(config))
    print(f"warmup: {results}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
