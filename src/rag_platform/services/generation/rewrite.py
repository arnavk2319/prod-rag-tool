"""Follow-up rewrite: a standalone query from the last turns, through the one LLM wrapper.

Any failure (chain exhausted, abstain, invalid or unsafe rewrite) returns the original question,
so retrieval always has a query. Turns are untrusted data and are defanged before rendering.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from rag_platform.guardrail_settings import GuardrailSettings, get_guardrail_settings
from rag_platform.llm.wrapper import LLMClient
from rag_platform.metrics import REWRITE_FAILED
from rag_platform.services.generation.guardrails import check_input
from rag_platform.services.generation.prompts import (
    PromptProfile,
    PromptTemplate,
    build_messages,
    defang,
    load_prompt,
)

log = structlog.get_logger("rewrite")


def _failed(reason: str, question: str) -> str:
    """Count the fallback (reason only, never text) and use the original question."""
    REWRITE_FAILED.labels(reason=reason).inc()
    log.warning("rewrite_failed", reason=reason)
    return question


@dataclass(frozen=True)
class Turn:
    role: str  # user | assistant
    text: str


async def rewrite_query(
    client: LLMClient,
    question: str,
    history: Sequence[Turn],
    profile: PromptProfile,
    *,
    template: PromptTemplate | None = None,
    settings: GuardrailSettings | None = None,
) -> str:
    s = settings or get_guardrail_settings()
    turns = list(history)[-s.guard_rewrite_max_turns :]
    if not turns:
        return question
    tpl = template or load_prompt("rag-rewrite")
    blocks = {
        "turn": [
            {
                "role": "assistant" if t.role == "assistant" else "user",
                "text": defang(t.text[: s.guard_rewrite_max_chars]),
            }
            for t in turns
        ]
    }
    messages = build_messages(tpl, profile, {"question": defang(question)}, blocks)
    try:
        result = await client.generate(messages)
    except Exception:  # noqa: BLE001 - a rewrite must never fail the request; use the question
        return _failed("error", question)
    out = result.output
    if out is None:
        return _failed("chain_exhausted", question)
    if out.abstain:
        return _failed("abstain", question)
    rewritten = " ".join(out.answer.split())
    verdict = check_input(rewritten, stage="history", settings=s)
    if not verdict.ok or verdict.flagged:
        return _failed("unsafe", question)
    return rewritten
