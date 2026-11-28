import json
import random
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from rag_platform.llm import (
    ChainConfig,
    GenerationOutput,
    LLMClient,
    MockProvider,
    OpenAICompatProvider,
    build_llm_client,
    load_chain_config,
)
from rag_platform.llm.provider import ProviderTimeout, ProviderTransient, ProviderUnreachable
from rag_platform.llm.settings import LLMSettings
from tests.evals_paths import ACTIVE_GOLD

ROOT = Path(__file__).resolve().parents[2]
MSG = [{"role": "user", "content": "What is the limit?"}]
GOOD = json.dumps(
    {"answer": "ten", "claims": [{"text": "ten", "chunk_ids": ["c1"], "quote": "ten"}]}
)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def config(**kw: object) -> ChainConfig:
    def m(name: str, **extra: object) -> dict[str, object]:
        return {
            "name": name,
            "model_id": f"{name}:tag",
            "base_url": "http://ollama.test",
            "usd_per_1k_in": 1.0,
            "usd_per_1k_out": 2.0,
            **extra,
        }

    return ChainConfig.model_validate(
        {
            "models": [m("a"), m("b"), {"name": "fake-extractive", "kind": "fake-extractive"}],
            **kw,
        }
    )


def client(
    provider: MockProvider, cfg: ChainConfig | None = None, clock: Clock | None = None
) -> tuple[LLMClient, list[float]]:
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)

    return (
        LLMClient(
            cfg or config(),
            provider,
            clock=clock or Clock(),
            sleep=sleep,
            rng=random.Random(1),  # noqa: S311
        ),
        sleeps,
    )


async def test_ok_logs_tokens_and_usd() -> None:
    c, _ = client(MockProvider([GOOD]))
    r = await c.generate(MSG)
    assert r.served_model == "a" and r.output is not None
    a = r.attempts[0]
    assert a.outcome == "ok" and a.tokens_in == 4 and a.tokens_out == 8
    assert a.usd == pytest.approx(0.004 + 0.016)


async def test_timeout_falls_to_next_model_without_retry() -> None:
    p = MockProvider([ProviderTimeout("slow"), GOOD])
    c, sleeps = client(p)
    r = await c.generate(MSG)
    assert [a.outcome for a in r.attempts] == ["timeout", "ok"]
    assert r.served_model == "b" and sleeps == []


async def test_one_jittered_retry_on_transient_then_success() -> None:
    c, sleeps = client(MockProvider([ProviderTransient("http 503"), GOOD]))
    r = await c.generate(MSG)
    assert r.served_model == "a"
    assert len(sleeps) == 1 and 0.125 <= sleeps[0] <= 0.375


async def test_retry_is_only_one() -> None:
    p = MockProvider([ProviderTransient("1"), ProviderTransient("2"), GOOD])
    c, sleeps = client(p)
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "error" and r.served_model == "b"
    assert len(sleeps) == 1


async def test_unreachable_after_retry_marks_model_down() -> None:
    p = MockProvider([ProviderUnreachable("x"), ProviderUnreachable("x"), GOOD])
    c, _ = client(p)
    r = await c.generate(MSG)
    assert [a.outcome for a in r.attempts] == ["unreachable", "ok"]
    r2 = await c.generate(MSG)  # health cache says a is down: skipped without a call
    assert r2.attempts[0].outcome == "unreachable"
    assert [name for name, _ in p.calls].count("a") == 2


async def test_breaker_opens_after_five_failures_and_recovers() -> None:
    clock = Clock()
    p = MockProvider({"a": [ProviderTimeout("t")] * 5})
    c, _ = client(p, clock=clock)
    for _ in range(5):
        await c.generate(MSG)  # a times out, b answers the default abstention
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "breaker_open"
    assert [n for n, _ in p.calls].count("a") == 5
    clock.t = 31  # half-open probe goes through and succeeds (default reply)
    r = await c.generate(MSG)
    assert r.served_model == "a"


async def test_schema_invalid_gets_one_repair_then_ok() -> None:
    p = MockProvider(["not json", GOOD])
    c, _ = client(p)
    r = await c.generate(MSG)
    assert r.served_model == "a" and len(p.calls) == 2
    repair = p.calls[1][1][-1]["content"]
    assert "not json" not in repair and "schema" in repair


async def test_schema_invalid_twice_moves_on() -> None:
    p = MockProvider(["nope", '{"claims": [{"text": "x"}]}', GOOD])
    c, _ = client(p)
    r = await c.generate(MSG)
    assert [a.outcome for a in r.attempts] == ["schema_invalid", "ok"]
    assert r.attempts[0].tokens_out == 16  # both calls counted


async def test_verify_failure_goes_to_next_model_without_repair() -> None:
    p = MockProvider([GOOD, GOOD])
    c, _ = client(p)
    seen: list[GenerationOutput] = []

    def verify(o: GenerationOutput) -> bool:
        seen.append(o)
        return len(seen) > 1

    r = await c.generate(MSG, verify=verify)
    assert [a.outcome for a in r.attempts] == ["verify_failed", "ok"]
    assert len(p.calls) == 2


async def test_chain_exhausted_returns_none_for_fake_extractive() -> None:
    c, _ = client(MockProvider(healthy=False))
    r = await c.generate(MSG)
    assert r.output is None and r.served_model is None
    assert [a.outcome for a in r.attempts] == ["unreachable", "unreachable"]


async def test_disabled_model_skipped() -> None:
    cfg = config()
    cfg.models[0].enabled = False
    c, _ = client(MockProvider(), cfg)
    r = await c.generate(MSG)
    assert r.served_model == "b"


async def test_health_report() -> None:
    p = MockProvider(healthy=False)
    c, _ = client(p)
    assert await c.health_report() == {"a": False, "b": False, "fake-extractive": False}


async def test_logs_have_no_prompt_text(capsys: pytest.CaptureFixture[str]) -> None:
    import structlog

    with structlog.testing.capture_logs() as logs:
        c, _ = client(MockProvider([GOOD]))
        await c.generate([{"role": "user", "content": "SECRET-CANARY"}])
    assert logs and "SECRET-CANARY" not in json.dumps(logs)
    assert {"model", "outcome", "tokens_in", "tokens_out", "usd", "latency_ms"} <= set(logs[0])


# ---- OpenAICompatProvider over a fake transport ----


def transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def reply(text: str = GOOD) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


async def test_http_request_shape_and_usage() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return reply()

    cfg = config()
    c, _ = client(MockProvider(), cfg)
    c = LLMClient(
        cfg,
        OpenAICompatProvider(
            transport(lambda r: handler(r) if r.method == "POST" else httpx.Response(200, json={}))
        ),
    )
    r = await c.generate(MSG)
    assert r.attempts[0].tokens_in == 11 and r.attempts[0].tokens_out == 7
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/chat/completions"
    assert body["model"] == "a:tag" and body["response_format"]["type"] == "json_schema"
    assert body["temperature"] == 0 and body["max_tokens"] == 400


async def test_http_status_mapping() -> None:
    p = OpenAICompatProvider(transport(lambda r: httpx.Response(503)))
    spec = config().models[0]
    with pytest.raises(ProviderTransient):
        await p.chat(spec, MSG, None)

    def boom(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=r)

    with pytest.raises(ProviderTimeout):
        await OpenAICompatProvider(transport(boom)).chat(spec, MSG, None)

    def refused(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=r)

    with pytest.raises(ProviderUnreachable):
        await OpenAICompatProvider(transport(refused)).chat(spec, MSG, None)
    assert await OpenAICompatProvider(transport(refused)).health(spec) is False


async def test_http_malformed_body_is_transient() -> None:
    p = OpenAICompatProvider(transport(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(ProviderTransient):
        await p.chat(config().models[0], MSG, None)


async def test_http_health_ok() -> None:
    p = OpenAICompatProvider(transport(lambda r: httpx.Response(200, json={"models": []})))
    assert await p.health(config().models[0]) is True


# ---- mock mode and config ----


async def test_mock_default_is_deterministic_and_valid() -> None:
    p = MockProvider()
    spec = config().models[0]
    r1 = await p.chat(spec, MSG, None)
    r2 = await p.chat(spec, MSG, None)
    assert r1.text == r2.text
    assert GenerationOutput.model_validate_json(r1.text).abstain is True


def test_factory_mock_mode_uses_mock_provider() -> None:
    c = build_llm_client(LLMSettings(llm_mock=True))
    assert isinstance(c._provider, MockProvider)  # noqa: SLF001


async def test_mock_schema_valid_rate_on_smoke_questions() -> None:
    cases = json.loads((ACTIVE_GOLD / "smoke.yaml").read_text())["cases"]
    c = build_llm_client(LLMSettings(llm_mock=True))
    ok = 0
    for case in cases:
        r = await c.generate([{"role": "user", "content": case["question"]}])
        ok += r.output is not None
    assert ok / len(cases) == 1.0


def test_shipped_models_yaml_loads_in_order() -> None:
    cfg = load_chain_config()
    assert [m.name for m in cfg.models] == ["qwen", "gemma", "llama", "fake-extractive"]
    assert cfg.breaker_failures == 5 and cfg.breaker_reset_s == 30


def test_ollama_entry_requires_target() -> None:
    with pytest.raises(ValueError):
        ChainConfig.model_validate({"models": [{"name": "x", "kind": "ollama"}]})
    with pytest.raises(ValueError):
        ChainConfig.model_validate({"models": [{"name": "x", "kind": "fake-extractive"}] * 2})


def test_network_is_blocked_in_tests() -> None:
    import socket

    with pytest.raises(RuntimeError, match="blocked"):
        socket.create_connection(("127.0.0.1", 9), timeout=0.1)


async def test_repair_prompt_masks_model_controlled_keys() -> None:
    bad = '{"answer": "x", "SECRET-KEY-NAME": 1}'
    p = MockProvider([bad, GOOD])
    c, _ = client(p)
    await c.generate(MSG)
    repair = p.calls[1][1][-1]["content"]
    assert "SECRET-KEY-NAME" not in repair and "<unknown_key>" in repair
