"""Tenant- and role-scoped answer cache.

Key = sha256(tenant | roles | index_v | prompt_v | chain_v | norm_question), TTL `CACHE_TTL_S`
(ARCH 7.2). The roles part also carries the caller's ACL labels, because labels decide which
passages a question can see; a different label set can never read another's entry. A new index
version, prompt version or chain version changes the key, so a commit or rollback never serves an
answer built on another version. Only generated, verified answers are stored: evidence-only,
rejected, degraded (fallback chain exhausted) and error results are never cached. Redis down means
no caching at all (a miss), never an error.
"""

import hashlib
import json
import unicodedata
from collections.abc import Iterable
from typing import Any

from rag_platform.domain.kv import ResilientKV
from rag_platform.metrics import CACHE_LOOKUPS

LAYER = "answer"


def normalize_question(q: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", q).casefold().split())


def cache_key(
    tenant_id: str,
    roles: Iterable[str],
    labels: Iterable[str],
    index_version: str,
    prompt_version: str,
    chain_version: str,
    question: str,
) -> str:
    scope = ",".join(sorted(set(roles))) + "#" + ",".join(sorted(set(labels)))
    parts = [tenant_id, scope, index_version, prompt_version, chain_version]
    parts.append(normalize_question(question))
    return "ans:" + hashlib.sha256("|".join(parts).encode()).hexdigest()


class AnswerCache:
    def __init__(self, kv: ResilientKV, ttl_s: int) -> None:
        self._kv = kv
        self._ttl = ttl_s

    @property
    def enabled(self) -> bool:
        return self._ttl > 0

    async def get(self, key: str) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        ok, raw = await self._kv.try_primary(lambda r: r.get(key))
        value: dict[str, Any] | None = None
        if ok and raw is not None:
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
        CACHE_LOOKUPS.labels(layer=LAYER, result="hit" if value else "miss").inc()
        return value

    async def put(self, key: str, value: dict[str, Any]) -> None:
        if not self.enabled:
            return
        await self._kv.try_primary(lambda r: r.set(key, json.dumps(value), self._ttl))
