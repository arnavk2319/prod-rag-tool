"""Edge and acceptance coverage for the llm module, all offline (mock transports, MockProvider)."""

import asyncio
import json
import random
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import structlog

from rag_platform.llm import (
    ChainConfig,
    LLMClient,
    MockProvider,
    OpenAICompatProvider,
    ProviderReply,
    build_llm_client,
    load_chain_config,
)
from rag_platform.llm.provider import (
    ProviderPermanent,
    ProviderTimeout,
    ProviderTransient,
    ProviderUnreachable,
)
from rag_platform.llm.settings import get_llm_settings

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


def cfg(models: list[dict[str, object]] | None = None, **kw: object) -> ChainConfig:
    def m(name: str, **extra: object) -> dict[str, object]:
        return {
            "name": name,
            "model_id": f"{name}:tag",
            "base_url": "http://ollama.test",
            "usd_per_1k_in": 1.0,
            "usd_per_1k_out": 2.0,
            **extra,
        }

    return ChainConfig.model_validate({"models": models or [m("a"), m("b")], **kw})


def mk(
    provider: object, config: ChainConfig | None = None, clock: Clock | None = None, seed: int = 1
) -> tuple[LLMClient, list[float], Clock]:
    sleeps: list[float] = []
    clk = clock or Clock()

    async def sleep(s: float) -> None:
        sleeps.append(s)

    c = LLMClient(
        config or cfg(),
        provider,  # type: ignore[arg-type]
        clock=clk,
        sleep=sleep,
        rng=random.Random(seed),  # noqa: S311
    )
    return c, sleeps, clk


def calls_to(p: MockProvider, name: str) -> int:
    return sum(1 for n, _ in p.calls if n == name)


# ---- retry policy, end to end through real httpx with a mock transport ----


def http_client(
    handler: Callable[[httpx.Request], httpx.Response], config: ChainConfig | None = None
) -> tuple[LLMClient, list[float], list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def h(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"models": []})
        seen.append(req)
        return handler(req)

    c, sleeps, _ = mk(OpenAICompatProvider(httpx.MockTransport(h)), config)
    return c, sleeps, seen


def ok_resp(usage: object = "default", text: str = GOOD) -> httpx.Response:
    body: dict[str, object] = {"choices": [{"message": {"content": text}}]}
    if usage == "default":
        body["usage"] = {"prompt_tokens": 5, "completion_tokens": 3}
    elif usage != "absent":
        body["usage"] = usage
    return httpx.Response(200, json=body)


def raising(exc_factory: Callable[[httpx.Request], Exception]) -> Callable[..., httpx.Response]:
    def h(req: httpx.Request) -> httpx.Response:
        raise exc_factory(req)

    return h


@pytest.mark.parametrize(
    ("handler", "requests_per_model", "retried"),
    [
        (lambda r: httpx.Response(500), 2, True),
        (lambda r: httpx.Response(502), 2, True),
        (lambda r: httpx.Response(429), 2, True),
        (raising(lambda r: httpx.ConnectError("refused", request=r)), 2, True),
        (raising(lambda r: httpx.ConnectTimeout("slow", request=r)), 2, True),
        (lambda r: httpx.Response(400), 1, False),
        (lambda r: httpx.Response(401), 1, False),
        (lambda r: httpx.Response(404), 1, False),
        (lambda r: httpx.Response(422), 1, False),
        (raising(lambda r: httpx.ReadTimeout("slow", request=r)), 1, False),
        (raising(lambda r: httpx.WriteTimeout("slow", request=r)), 1, False),
    ],
)
async def test_retry_only_on_connect_5xx_429(
    handler: Callable[..., httpx.Response], requests_per_model: int, retried: bool
) -> None:
    c, sleeps, seen = http_client(handler)
    r = await c.generate(MSG)
    assert r.served_model is None
    assert len(seen) == 2 * requests_per_model  # two models in the chain
    assert len(sleeps) == (2 if retried else 0)


async def test_backoff_is_jittered_within_bounds() -> None:
    delays: set[float] = set()
    for seed in range(20):
        p = MockProvider({"a": [ProviderTransient("x"), GOOD]})
        c, sleeps, _ = mk(p, cfg(retry_backoff_s=1.0), seed=seed)
        assert (await c.generate(MSG)).served_model == "a"
        assert len(sleeps) == 1 and 0.5 <= sleeps[0] < 1.5
        delays.add(sleeps[0])
    assert len(delays) > 10


async def test_zero_backoff_config_still_retries_once() -> None:
    p = MockProvider({"a": [ProviderTransient("x"), GOOD]})
    c, sleeps, _ = mk(p, cfg(retry_backoff_s=0))
    assert (await c.generate(MSG)).served_model == "a"
    assert sleeps == [0.0] and calls_to(p, "a") == 2


async def test_permanent_4xx_is_not_a_breaker_failure_and_never_opens() -> None:
    p = MockProvider({"a": [ProviderPermanent("http 400")] * 10, "b": [GOOD] * 10})
    c, _, _ = mk(p)
    for _ in range(10):
        assert (await c.generate(MSG)).served_model == "b"
    assert c.breaker("a").state == "closed"
    assert calls_to(p, "a") == 10  # never skipped, never retried


async def test_retry_success_on_second_try_records_success_for_breaker() -> None:
    p = MockProvider({"a": [ProviderTransient("x"), GOOD] * 6})
    c, _, _ = mk(p)
    for _ in range(6):
        assert (await c.generate(MSG)).served_model == "a"
    assert c.breaker("a").state == "closed"


# ---- breaker through the client, injectable clock ----


async def test_breaker_open_skips_provider_then_half_open_probe_at_30s() -> None:
    p = MockProvider({"a": [ProviderTimeout("t")] * 5 + [GOOD], "b": [GOOD] * 20})
    c, _, clk = mk(p)
    for _ in range(5):
        await c.generate(MSG)
    assert c.breaker("a").state == "open"
    n = calls_to(p, "a")
    clk.t = 29.9
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "breaker_open" and calls_to(p, "a") == n
    clk.t = 30.0
    r = await c.generate(MSG)
    assert r.served_model == "a" and calls_to(p, "a") == n + 1
    assert c.breaker("a").state == "closed"


async def test_failed_probe_reopens_for_a_full_new_window() -> None:
    p = MockProvider({"a": [ProviderTimeout("t")] * 6 + [GOOD], "b": [GOOD] * 20})
    c, _, clk = mk(p)
    for _ in range(5):
        await c.generate(MSG)
    clk.t = 30.0
    assert (await c.generate(MSG)).attempts[0].outcome == "timeout"  # probe fails
    clk.t = 59.9
    assert (await c.generate(MSG)).attempts[0].outcome == "breaker_open"
    clk.t = 60.0
    assert (await c.generate(MSG)).served_model == "a"


async def test_breakers_are_per_model() -> None:
    p = MockProvider({"a": [ProviderTimeout("t")] * 5, "b": [GOOD] * 5})
    c, _, _ = mk(p)
    for _ in range(5):
        await c.generate(MSG)
    assert c.breaker("a").state == "open" and c.breaker("b").state == "closed"


async def test_concurrent_calls_share_one_breaker() -> None:
    class Slow(MockProvider):
        async def chat(self, spec, messages, schema):  # type: ignore[no-untyped-def]
            await asyncio.sleep(0)
            return await super().chat(spec, messages, schema)

    p = Slow({"a": [ProviderTimeout("t")] * 50, "b": [GOOD] * 50})
    c, _, _ = mk(p)
    results = await asyncio.gather(*(c.generate(MSG) for _ in range(12)))
    assert all(r.served_model == "b" for r in results)
    assert c.breaker("a").state == "open"
    later = await c.generate(MSG)
    assert later.attempts[0].outcome == "breaker_open"


# ---- schema repair ----


async def test_repair_call_has_only_paths_and_types_no_document_text() -> None:
    bad = json.dumps(
        {"answer": "DOC-CANARY-answer", "claims": [{"text": "DOC-CANARY-claim", "chunk_ids": []}]}
    )
    p = MockProvider({"a": [bad, GOOD]})
    c, _, _ = mk(p)
    r = await c.generate([{"role": "user", "content": "CTX-CANARY question"}])
    assert r.served_model == "a" and calls_to(p, "a") == 2
    repair = p.calls[1][1]
    assert repair[:-1] == [{"role": "user", "content": "CTX-CANARY question"}]
    extra = repair[-1]["content"]
    assert "DOC-CANARY" not in extra and "CTX-CANARY" not in extra
    assert "claims.0.chunk_ids: too_short" in extra
    assert "claims.0.quote: missing" in extra


async def test_repair_for_unparseable_json_uses_root_path() -> None:
    p = MockProvider({"a": ["not json CANARY{", GOOD]})
    c, _, _ = mk(p)
    await c.generate(MSG)
    extra = p.calls[1][1][-1]["content"]
    assert "root: json_invalid" in extra and "CANARY" not in extra


async def test_repair_summary_is_capped_at_five_errors() -> None:
    bad = json.dumps({"claims": [{"text": "", "chunk_ids": [], "quote": ""}] * 3})
    p = MockProvider({"a": [bad, GOOD]})
    c, _, _ = mk(p)
    await c.generate(MSG)
    extra = p.calls[1][1][-1]["content"]
    assert extra.count(": ") - extra.count("schema (") <= 6  # <=5 entries, plus prose colon


async def test_at_most_one_repair_per_model_then_next_model() -> None:
    p = MockProvider({"a": ["{}x"] * 5, "b": [GOOD]})
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert calls_to(p, "a") == 2 and r.served_model == "b"
    assert [a.outcome for a in r.attempts] == ["schema_invalid", "ok"]


async def test_schema_invalid_is_not_a_breaker_failure() -> None:
    p = MockProvider({"a": ["{bad"] * 40, "b": [GOOD] * 40})
    c, _, _ = mk(p)
    for _ in range(20):
        await c.generate(MSG)
    assert c.breaker("a").state == "closed"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "null",
        "[]",
        '"just a string"',
        "{",
        json.dumps({"answer": "x" * 5000}),
        json.dumps({"answer": "x", "unexpected": 1}),
        "x" * 2_000_000,
    ],
)
async def test_malformed_empty_huge_model_output_is_schema_invalid(text: str) -> None:
    p = MockProvider({"a": [text, text], "b": [GOOD]})
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "schema_invalid" and r.served_model == "b"
    extra = p.calls[1][1][-1]["content"]
    assert len(extra) < 600  # huge output never echoed back


# ---- verify hook ----


async def test_verify_false_next_model_no_repair_on_same_model() -> None:
    p = MockProvider({"a": [GOOD] * 3, "b": [GOOD] * 3})
    c, _, _ = mk(p)
    seen: list[str] = []

    def verify(out: object) -> bool:
        seen.append("x")
        return len(seen) > 1

    r = await c.generate(MSG, verify=verify)
    assert calls_to(p, "a") == 1 and calls_to(p, "b") == 1
    assert [a.outcome for a in r.attempts] == ["verify_failed", "ok"]
    assert r.served_model == "b"


async def test_verify_false_everywhere_exhausts_chain() -> None:
    p = MockProvider([GOOD] * 4)
    c, _, _ = mk(p)
    r = await c.generate(MSG, verify=lambda _o: False)
    assert r.served_model is None and r.output is None
    assert [a.outcome for a in r.attempts] == ["verify_failed", "verify_failed"]
    assert c.breaker("a").state == "closed"  # verify is not a transport failure


async def test_verify_not_called_for_schema_invalid_output() -> None:
    p = MockProvider(["{bad", "{bad", "{bad", "{bad"])
    c, _, _ = mk(p)
    called: list[int] = []
    r = await c.generate(MSG, verify=lambda _o: called.append(1) or True)
    assert called == [] and r.served_model is None


# ---- chain shape ----


async def test_chain_exhausted_when_all_providers_fail() -> None:
    p = MockProvider([ProviderTimeout("t")] * 4)
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert r.served_model is None and r.output is None
    assert [a.outcome for a in r.attempts] == ["timeout", "timeout"]


async def test_disabled_and_fake_extractive_never_touched() -> None:
    models = [
        {"name": "fake-extractive", "kind": "fake-extractive"},
        {"name": "off", "model_id": "o", "base_url": "http://x.test", "enabled": False},
        {"name": "a", "model_id": "a", "base_url": "http://x.test"},
        {"name": "fake2", "kind": "fake-extractive"},
    ]
    p = MockProvider([ProviderTimeout("t")])
    c, _, _ = mk(p, cfg(models))
    r = await c.generate(MSG)
    assert r.served_model is None
    assert [a.model for a in r.attempts] == ["a"]
    assert {n for n, _ in p.calls} == {"a"}


async def test_unreachable_model_skipped_without_chat_and_counts_for_breaker() -> None:
    class Down(MockProvider):
        async def health(self, spec):  # type: ignore[no-untyped-def]
            return spec.name != "a"

    p = Down({"b": [GOOD] * 10})
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert [a.outcome for a in r.attempts] == ["unreachable", "ok"]
    assert calls_to(p, "a") == 0


async def test_unreachable_chat_marks_health_down_for_ttl() -> None:
    p = MockProvider({"a": [ProviderUnreachable("x")] * 2 + [GOOD], "b": [GOOD] * 5})
    c, _, clk = mk(p)
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "unreachable" and r.served_model == "b"
    clk.t = 5
    r = await c.generate(MSG)  # cached unhealthy: no chat to a
    assert r.attempts[0].outcome == "unreachable" and calls_to(p, "a") == 2


# ---- health cache ----


async def test_health_cached_for_15s_then_rechecked() -> None:
    class Counting(MockProvider):
        n = 0

        async def health(self, spec):  # type: ignore[no-untyped-def]
            self.n += 1
            return True

    p = Counting([GOOD] * 10)
    c, _, clk = mk(p, cfg([{"name": "a", "model_id": "a", "base_url": "http://x.test"}]))
    for _ in range(3):
        await c.generate(MSG)
    assert p.n == 1
    clk.t = 14.9
    await c.generate(MSG)
    assert p.n == 1
    clk.t = 15.0
    await c.generate(MSG)
    assert p.n == 2


async def test_health_recovery_seen_after_ttl() -> None:
    p = MockProvider([GOOD] * 5, healthy=False)
    c, _, clk = mk(p)
    assert (await c.generate(MSG)).served_model is None
    p.healthy = True
    assert (await c.generate(MSG)).served_model is None  # still cached down
    clk.t = 15.0
    assert (await c.generate(MSG)).served_model == "a"


async def test_health_report_bypasses_cache() -> None:
    p = MockProvider(healthy=True)
    c, _, _ = mk(p)
    assert await c.health_report() == {"a": True, "b": True}
    p.healthy = False
    assert await c.health_report() == {"a": False, "b": False}


# ---- token and USD accounting ----


async def test_usage_present_is_priced_per_attempt() -> None:
    c, _, seen = http_client(lambda r: ok_resp({"prompt_tokens": 2000, "completion_tokens": 500}))
    r = await c.generate(MSG)
    a = r.attempts[0]
    assert (a.tokens_in, a.tokens_out) == (2000, 500) and a.usd == 3.0 and len(seen) == 1


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ("absent", (0, 0)),
        (None, (0, 0)),
        ({}, (0, 0)),
        ({"prompt_tokens": 9}, (9, 0)),
        ({"completion_tokens": 4}, (0, 4)),
    ],
)
async def test_missing_usage_fields_default_to_zero(
    usage: object, expected: tuple[int, int]
) -> None:
    c, _, _ = http_client(lambda r: ok_resp(usage))
    r = await c.generate(MSG)
    a = r.attempts[0]
    assert r.served_model == "a" and (a.tokens_in, a.tokens_out) == expected


async def test_absent_usage_costs_zero_usd() -> None:
    c, _, _ = http_client(lambda r: ok_resp("absent"))
    assert (await c.generate(MSG)).attempts[0].usd == 0.0


async def test_repair_tokens_accumulate_in_one_attempt() -> None:
    p = MockProvider({"a": ["{bad", GOOD]}, tokens_out=10)
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert len(r.attempts) == 1
    a = r.attempts[0]
    first_in = len(MSG[0]["content"].split())
    repair_in = len(p.calls[1][1][0]["content"].split()) + len(p.calls[1][1][1]["content"].split())
    assert a.tokens_out == 20 and a.tokens_in == first_in + repair_in
    assert a.usd == round(a.tokens_in / 1000 * 1.0 + 20 / 1000 * 2.0, 6)


async def test_each_model_gets_its_own_attempt_accounting() -> None:
    p = MockProvider({"a": [GOOD], "b": [GOOD]}, tokens_out=3)
    c, _, _ = mk(p)
    r = await c.generate(MSG, verify=lambda _o: False)
    assert [(a.model, a.tokens_out) for a in r.attempts] == [("a", 3), ("b", 3)]


async def test_failed_call_without_reply_costs_zero() -> None:
    p = MockProvider([ProviderTimeout("t")] * 2)
    c, _, _ = mk(p)
    r = await c.generate(MSG)
    assert all(a.tokens_in == a.tokens_out == 0 and a.usd == 0 for a in r.attempts)


async def test_latency_uses_injected_clock() -> None:
    clk = Clock()

    class Ticking(MockProvider):
        async def chat(self, spec, messages, schema):  # type: ignore[no-untyped-def]
            clk.t += 1.5
            return await super().chat(spec, messages, schema)

    c, _, _ = mk(Ticking([GOOD]), clock=clk)
    assert (await c.generate(MSG)).attempts[0].latency_ms == 1500


# ---- logs ----


async def test_logs_every_attempt_without_prompt_or_output_text() -> None:
    bad = json.dumps({"answer": "OUT-CANARY", "extra": 1})
    p = MockProvider({"a": ["OUT-CANARY{", bad], "b": [GOOD]})
    c, _, _ = mk(p)
    with structlog.testing.capture_logs() as logs:
        await c.generate([{"role": "user", "content": "PROMPT-CANARY"}], verify=lambda _o: False)
    dumped = json.dumps(logs)
    assert "PROMPT-CANARY" not in dumped and "OUT-CANARY" not in dumped
    assert [entry["model"] for entry in logs] == ["a", "b"]
    assert [entry["outcome"] for entry in logs] == ["schema_invalid", "verify_failed"]
    assert all(entry["event"] == "llm_call" for entry in logs)


# ---- request shape ----


async def test_json_schema_flag_selects_response_format() -> None:
    models = [
        {"name": "s", "model_id": "s", "base_url": "http://x.test", "json_schema": True},
        {"name": "o", "model_id": "o", "base_url": "http://x.test", "json_schema": False},
    ]
    c, _, seen = http_client(lambda r: httpx.Response(400), cfg(models))
    await c.generate(MSG)
    bodies = {b["model"]: b for b in (json.loads(r.content) for r in seen)}
    rf_s = bodies["s"]["response_format"]
    assert rf_s["type"] == "json_schema" and rf_s["json_schema"]["schema"]["type"] == "object"
    assert bodies["o"]["response_format"] == {"type": "json_object"}


async def test_no_schema_means_no_response_format() -> None:
    seen: list[dict[str, object]] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(json.loads(r.content))
        return ok_resp()

    p = OpenAICompatProvider(httpx.MockTransport(h))
    reply = await p.chat(cfg().models[0], MSG, None)
    assert isinstance(reply, ProviderReply) and "response_format" not in seen[0]
    assert seen[0]["stream"] is False


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(200, content=b"<html>nope</html>"),
        httpx.Response(200, content=b""),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{}]}),
        httpx.Response(200, json=["x"]),
        httpx.Response(
            200, json={"choices": [{"message": {"content": "x"}}], "usage": {"prompt_tokens": "x"}}
        ),
    ],
)
async def test_malformed_provider_body_is_transient_and_chain_survives(
    resp: httpx.Response,
) -> None:
    p = OpenAICompatProvider(httpx.MockTransport(lambda r: resp))
    with pytest.raises(ProviderTransient):
        await p.chat(cfg().models[0], MSG, None)


async def test_null_content_becomes_schema_invalid_not_crash() -> None:
    body = {"choices": [{"message": {"content": None}}]}
    c, _, _ = http_client(lambda r: httpx.Response(200, json=body))
    r = await c.generate(MSG)
    assert r.served_model is None and r.attempts[0].outcome == "schema_invalid"


async def test_huge_http_body_is_handled() -> None:
    c, _, _ = http_client(lambda r: ok_resp(text="y" * 3_000_000))
    r = await c.generate(MSG)
    assert r.attempts[0].outcome == "schema_invalid"


async def test_health_non_200_and_error_are_false() -> None:
    spec = cfg().models[0]
    assert (
        await OpenAICompatProvider(httpx.MockTransport(lambda r: httpx.Response(503))).health(spec)
        is False
    )
    assert (
        await OpenAICompatProvider(
            httpx.MockTransport(raising(lambda r: httpx.ConnectTimeout("t", request=r)))
        ).health(spec)
        is False
    )


# ---- cancellation ----


async def test_cancellation_propagates_and_client_stays_usable() -> None:
    started = asyncio.Event()

    class Hang(MockProvider):
        async def chat(self, spec, messages, schema):  # type: ignore[no-untyped-def]
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    c, _, _ = mk(Hang())
    task = asyncio.create_task(c.generate(MSG))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.breaker("a").state == "closed"
    c._provider = MockProvider([GOOD])  # noqa: SLF001
    assert (await c.generate(MSG)).served_model == "a"


# ---- defects found (strict xfail documents them; flips to a failure once fixed) ----


async def test_half_open_probe_with_permanent_error_does_not_wedge_breaker() -> None:
    p = MockProvider(
        {"a": [ProviderTimeout("t")] * 5 + [ProviderPermanent("http 400")] + [GOOD] * 3},
        healthy=True,
    )
    p._script["b"] = [GOOD] * 20  # noqa: SLF001
    c, _, clk = mk(p)
    for _ in range(5):
        await c.generate(MSG)
    clk.t = 30.0
    await c.generate(MSG)  # probe hits a 400
    clk.t = 100.0
    assert (await c.generate(MSG)).attempts[0].outcome != "breaker_open"


async def test_half_open_probe_cancelled_does_not_wedge_breaker() -> None:
    started = asyncio.Event()

    class Hang(MockProvider):
        hang = False

        async def chat(self, spec, messages, schema):  # type: ignore[no-untyped-def]
            if self.hang and spec.name == "a":
                started.set()
                await asyncio.Event().wait()
            return await super().chat(spec, messages, schema)

    p = Hang({"a": [ProviderTimeout("t")] * 5 + [GOOD] * 5, "b": [GOOD] * 20})
    c, _, clk = mk(p)
    for _ in range(5):
        await c.generate(MSG)
    clk.t = 30.0
    p.hang = True
    task = asyncio.create_task(c.generate(MSG))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    p.hang = False
    clk.t = 100.0
    assert (await c.generate(MSG)).attempts[0].outcome != "breaker_open"


# ---- models.yaml validation ----


def write(tmp_path: Path, doc: object) -> Path:
    f = tmp_path / "models.yaml"
    f.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return f


def model(**kw: object) -> dict[str, object]:
    return {"name": "a", "model_id": "a:1", "base_url": "http://x.test", **kw}


@pytest.mark.parametrize(
    "doc",
    [
        "{not json",
        "",
        {},
        {"models": []},
        {"models": [{"model_id": "a", "base_url": "http://x"}]},  # missing name
        {"models": [model(name="")]},
        {"models": [model(model_id="")]},
        {"models": [model(base_url="")]},
        {"models": [model(timeout_s=-1)]},
        {"models": [model(timeout_s=0)]},
        {"models": [model(connect_timeout_s=-0.5)]},
        {"models": [model(max_output_tokens=0)]},
        {"models": [model(temperature=3)]},
        {"models": [model(usd_per_1k_in=-1)]},
        {"models": [model(kind="openai")]},
        {"models": [model(surprise=1)]},
        {"models": [model(), model()]},  # duplicate ids
        {"surprise": 1, "models": [model()]},
        {"breaker_failures": 0, "models": [model()]},
        {"breaker_reset_s": 0, "models": [model()]},
        {"health_ttl_s": -1, "models": [model()]},
        {"retry_backoff_s": -1, "models": [model()]},
    ],
)
def test_invalid_models_file_is_rejected(tmp_path: Path, doc: object) -> None:
    with pytest.raises(ValueError):
        load_chain_config(write(tmp_path, doc))


def test_missing_models_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_chain_config(tmp_path / "nope.yaml")


def test_minimal_valid_file_gets_defaults(tmp_path: Path) -> None:
    c = load_chain_config(write(tmp_path, {"models": [model()]}))
    m = c.models[0]
    assert m.enabled and m.timeout_s > 0 and c.breaker_failures == 5 and c.health_ttl_s == 15


def test_shipped_models_file_has_positive_timeouts_and_unique_names() -> None:
    c = load_chain_config()
    names = [m.name for m in c.models]
    assert len(set(names)) == len(names)
    assert all(m.timeout_s > 0 and m.connect_timeout_s > 0 for m in c.models if m.kind == "ollama")


# ---- mock mode ----


async def test_mock_default_differs_by_input_and_is_stable_across_instances() -> None:
    spec = cfg().models[0]
    r1 = await MockProvider().chat(spec, [{"role": "user", "content": "q1"}], None)
    r2 = await MockProvider().chat(spec, [{"role": "user", "content": "q1"}], None)
    r3 = await MockProvider().chat(spec, [{"role": "user", "content": "q2"}], None)
    assert r1 == r2 and r1.text != r3.text


async def test_mock_empty_messages_does_not_crash() -> None:
    r = await MockProvider().chat(cfg().models[0], [], None)
    assert r.tokens_in == 0 and json.loads(r.text)["abstain"] is True


async def test_mock_script_order_callable_and_exception() -> None:
    p = MockProvider([ProviderTimeout("t"), lambda m: GOOD, "last"])
    spec = cfg().models[0]
    with pytest.raises(ProviderTimeout):
        await p.chat(spec, MSG, None)
    assert (await p.chat(spec, MSG, None)).text == GOOD
    assert (await p.chat(spec, MSG, None)).text == "last"
    assert "abstain" in (await p.chat(spec, MSG, None)).text  # script drained: default


def test_env_llm_mock_selects_mock_and_models_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    f = write(tmp_path, {"models": [model(name="only")]})
    monkeypatch.setenv("LLM_MOCK", "true")
    monkeypatch.setenv("LLM_MODELS_CONFIG", str(f))
    get_llm_settings.cache_clear()
    try:
        c = build_llm_client()
        assert isinstance(c._provider, MockProvider)  # noqa: SLF001
        assert [m.name for m in c._config.models] == ["only"]  # noqa: SLF001
        monkeypatch.setenv("LLM_MOCK", "false")
        get_llm_settings.cache_clear()
        c2 = build_llm_client()
        assert isinstance(c2._provider, OpenAICompatProvider)  # noqa: SLF001
    finally:
        get_llm_settings.cache_clear()


async def test_mock_mode_end_to_end_serves_first_model_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_MOCK", "1")
    get_llm_settings.cache_clear()
    try:
        r = await build_llm_client().generate(MSG)
    finally:
        get_llm_settings.cache_clear()
    assert r.served_model == "qwen" and r.output is not None and r.output.abstain


# ---- socket block ----


async def test_real_http_client_cannot_reach_network_in_unit_tests() -> None:
    import traceback

    spec = cfg([model(base_url="http://127.0.0.1:9")]).models[0]  # IP literal: no DNS
    with pytest.raises(Exception) as ei:  # noqa: PT011 - type varies by anyio/httpcore version
        await OpenAICompatProvider().chat(spec, MSG, None)
    assert "network access blocked" in "".join(traceback.format_exception(ei.value))


async def test_non_object_usage_field_is_treated_as_malformed() -> None:
    resp = httpx.Response(200, json={"choices": [{"message": {"content": "x"}}], "usage": "bad"})
    p = OpenAICompatProvider(httpx.MockTransport(lambda r: resp))
    with pytest.raises(ProviderTransient):
        await p.chat(cfg().models[0], MSG, None)


def test_socket_block_spares_integration_tests(tmp_path: Path) -> None:
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    (tmp_path / "conftest.py").write_text((ROOT / "tests" / "conftest.py").read_text())
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    integration: x\n")
    (tmp_path / "test_probe.py").write_text(
        textwrap.dedent(
            f"""
            import socket
            import pytest

            def test_unit_blocked():
                with pytest.raises(RuntimeError, match="blocked"):
                    socket.create_connection(("127.0.0.1", {port}), timeout=1)

            @pytest.mark.integration
            def test_integration_allowed():
                socket.create_connection(("127.0.0.1", {port}), timeout=1).close()

            def test_unix_sockets_unaffected():
                a, b = socket.socketpair()
                a.close(); b.close()
            """
        )
    )
    try:
        out = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_probe.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        srv.close()
    assert out.returncode == 0, out.stdout + out.stderr
    assert "3 passed" in out.stdout
