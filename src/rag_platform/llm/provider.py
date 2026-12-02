"""Providers: the Ollama OpenAI-compatible HTTP client and a deterministic mock."""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from rag_platform.llm.config import ModelSpec
from rag_platform.llm.schemas import GenerationOutput

Message = dict[str, str]


class ProviderError(Exception):
    """Base for failures a provider reports to the wrapper."""


class ProviderTimeout(ProviderError):
    pass


class ProviderUnreachable(ProviderError):
    """Connection refused or reset; retried once, then the model is marked unreachable."""


class ProviderTransient(ProviderError):
    """5xx or 429; retried once."""


class ProviderPermanent(ProviderError):
    """4xx other than 429; never retried."""


@dataclass(frozen=True)
class ProviderReply:
    text: str
    tokens_in: int
    tokens_out: int


class LLMProvider(Protocol):
    async def chat(
        self, spec: ModelSpec, messages: Sequence[Message], schema: dict[str, Any] | None
    ) -> ProviderReply: ...

    async def health(self, spec: ModelSpec) -> bool: ...


class OpenAICompatProvider:
    """POSTs to `{base_url}/v1/chat/completions` (Ollama's OpenAI-compatible API) with httpx."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self, spec: ModelSpec) -> httpx.AsyncClient:
        timeout = httpx.Timeout(spec.timeout_s, connect=spec.connect_timeout_s)
        return httpx.AsyncClient(base_url=spec.base_url, timeout=timeout, transport=self._transport)

    async def chat(
        self, spec: ModelSpec, messages: Sequence[Message], schema: dict[str, Any] | None
    ) -> ProviderReply:
        body: dict[str, Any] = {
            "model": spec.model_id,
            "messages": list(messages),
            "stream": False,
            "temperature": spec.temperature,
            "max_tokens": spec.max_output_tokens,
            "options": {"num_ctx": spec.num_ctx},
        }
        if spec.stop:
            body["stop"] = list(spec.stop)
        if schema is not None and spec.json_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "generation", "schema": schema, "strict": True},
            }
        elif schema is not None:
            body["response_format"] = {"type": "json_object"}
        try:
            async with self._client(spec) as client:
                resp = await client.post("/v1/chat/completions", json=body)
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                raise ProviderUnreachable("connect timeout") from exc
            raise ProviderTimeout("request timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderUnreachable(type(exc).__name__) from exc
        if resp.status_code >= 500 or resp.status_code == 429:
            raise ProviderTransient(f"http {resp.status_code}")
        if resp.status_code >= 400:
            raise ProviderPermanent(f"http {resp.status_code}")
        try:
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
            if not isinstance(usage, dict):
                raise TypeError("usage")
            return ProviderReply(
                text=str(text),
                tokens_in=int(usage.get("prompt_tokens", 0)),
                tokens_out=int(usage.get("completion_tokens", 0)),
            )
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderTransient("malformed response") from exc

    async def health(self, spec: ModelSpec) -> bool:
        try:
            async with self._client(spec) as client:
                resp = await client.get("/api/tags", timeout=spec.connect_timeout_s)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200


async def fetch_ollama_tags(base_url: str, timeout_s: float) -> tuple[int, object] | None:
    """GET /api/tags: (status, parsed JSON or None); None when the server is unreachable."""
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout_s) as client:
            resp = await client.get("/api/tags")
    except httpx.HTTPError:
        return None
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


Scripted = str | Exception | Callable[[Sequence[Message]], str]


class MockProvider:
    """Deterministic, offline. Default reply is a schema-valid abstention derived from the input.

    `script` replies are consumed first, in order (strings, exceptions to raise, or callables);
    a mapping scripts each model name separately.
    """

    def __init__(
        self,
        script: Sequence[Scripted] | Mapping[str, Sequence[Scripted]] = (),
        *,
        healthy: bool = True,
        tokens_out: int = 8,
    ) -> None:
        self._script: dict[str | None, list[Scripted]] = (
            {k: list(v) for k, v in script.items()}
            if isinstance(script, Mapping)
            else {None: list(script)}
        )
        self.healthy = healthy
        self._tokens_out = tokens_out
        self.calls: list[tuple[str, list[Message]]] = []

    async def chat(
        self, spec: ModelSpec, messages: Sequence[Message], schema: dict[str, Any] | None
    ) -> ProviderReply:
        self.calls.append((spec.name, list(messages)))
        tokens_in = sum(len(m.get("content", "").split()) for m in messages)
        queue = self._script.get(spec.name) or self._script.get(None)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            text = item(messages) if callable(item) else item
        else:
            last = messages[-1].get("content", "") if messages else ""
            digest = hashlib.sha256(last.encode()).hexdigest()[:8]
            text = GenerationOutput(
                answer=f"I don't know. [mock {digest}]", claims=[], abstain=True
            ).model_dump_json()
        return ProviderReply(text=text, tokens_in=tokens_in, tokens_out=self._tokens_out)

    async def health(self, spec: ModelSpec) -> bool:
        return self.healthy


def schema_for_output() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(json.dumps(GenerationOutput.model_json_schema()))
    return schema
