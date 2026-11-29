"""Per-user and per-tenant rate limits, the per-user daily token cap, and idempotency keys.

All three fail closed with a 429 (`rate_limited`, `Retry-After`, `details.reason`). When Redis is
down they do not turn into a 500 and do not turn off: rates fall back to an in-process bucket at
half the configured rate (stricter, per process), the token cap to an in-process counter, and
idempotency to an in-process store. Logs carry hashed user ids and reasons, never request text.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from rag_platform.domain.errors import Conflict, RateLimited
from rag_platform.domain.kv import ResilientKV
from rag_platform.metrics import LIMIT_REJECTED

log = structlog.get_logger()

IDEM_TTL_S = 24 * 3600  # the contract: valid 24 hours
IDEM_PENDING_TTL_S = 120  # a crashed request must not block its key for a day
_DEGRADED_FACTOR = 2  # in-process limits are this many times stricter


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class RequestLimits:
    def __init__(
        self,
        kv: ResilientKV,
        *,
        user_rpm: int,
        tenant_rpm: int,
        daily_token_cap: int,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._kv = kv
        self._user_rpm = user_rpm
        self._tenant_rpm = tenant_rpm
        self._cap = daily_token_cap
        self._now = now

    @property
    def kv(self) -> ResilientKV:
        return self._kv

    def _reject(self, reason: str, tenant: str, user: str, retry_after: int) -> RateLimited:
        LIMIT_REJECTED.labels(reason=reason).inc()
        log.warning(
            "request_limited",
            reason=reason,
            tenant_id=tenant,
            user_hash=_h(user),
            retry_after=retry_after,
            degraded=self._kv.degraded,
        )
        text = "daily token cap reached" if reason == "token_cap" else "too many requests"
        return RateLimited(text, retry_after=max(1, retry_after), details={"reason": reason})

    async def _take(self, key: str, rpm: int) -> tuple[bool, int]:
        ok, res = await self._kv.try_primary(lambda r: r.take(key, rpm, rpm))
        if ok:
            return res  # type: ignore[no-any-return]
        local = max(1, rpm // _DEGRADED_FACTOR)
        return await self._kv.local.take(f"local:{key}", local, local)

    async def check_rate(self, tenant_id: str, user_id: str) -> None:
        """Raise RateLimited when the user's or the tenant's bucket is empty."""
        allowed, wait = await self._take(f"rl:u:{tenant_id}:{user_id}", self._user_rpm)
        if not allowed:
            raise self._reject("user_rate", tenant_id, user_id, wait)
        allowed, wait = await self._take(f"rl:t:{tenant_id}", self._tenant_rpm)
        if not allowed:
            raise self._reject("tenant_rate", tenant_id, user_id, wait)

    # --- daily token cap ---------------------------------------------------------------------

    def _cap_key(self, tenant_id: str, user_id: str) -> str:
        return f"tok:{tenant_id}:{user_id}:{self._now():%Y%m%d}"

    def _until_midnight(self) -> int:
        n = self._now()
        nxt = (n + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1, int((nxt - n).total_seconds()))

    async def _used(self, key: str) -> tuple[int, int]:
        """(tokens used today, cap that applies). While Redis is down the in-process counter
        starts from zero, so the cap is halved: stricter, never open. It is a soft cap: tokens are
        added after the answer, so concurrent requests can overshoot it slightly."""
        ok, val = await self._kv.try_primary(lambda r: r.get(key))
        if ok:
            return int(val or 0), self._cap
        val = await self._kv.local.get(f"local:{key}")
        return int(val or 0), self._cap // _DEGRADED_FACTOR

    async def check_token_cap(self, tenant_id: str, user_id: str) -> None:
        """Raise RateLimited(reason=token_cap) before any model call when today's use is at cap."""
        used, cap = await self._used(self._cap_key(tenant_id, user_id))
        if used >= cap:
            raise self._reject("token_cap", tenant_id, user_id, self._until_midnight())

    async def add_tokens(self, tenant_id: str, user_id: str, tokens: int) -> None:
        if tokens <= 0:
            return
        key = self._cap_key(tenant_id, user_id)
        ok, _ = await self._kv.try_primary(lambda r: r.incrby(key, tokens, 2 * 86400))
        if not ok:
            await self._kv.local.incrby(f"local:{key}", tokens, 2 * 86400)

    # --- idempotency -------------------------------------------------------------------------

    @staticmethod
    def fingerprint(*parts: str) -> str:
        return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()

    def _idem_key(self, tenant_id: str, user_id: str, key: str) -> str:
        return f"idem:{tenant_id}:{user_id}:{_h(key)}"

    async def _kv_call(self, name: str, *args: Any, **kw: Any) -> Any:
        ok, val = await self._kv.try_primary(lambda r: getattr(r, name)(*args, **kw))
        if ok:
            return val
        return await getattr(self._kv.local, name)(*args, **kw)

    async def idem_begin(
        self, tenant_id: str, user_id: str, key: str, fingerprint: str
    ) -> dict[str, Any] | None:
        """None: first use (the key is now reserved). A dict: the stored response to replay.

        Same key with another body, or the same request still running, raises Conflict.
        """
        k = self._idem_key(tenant_id, user_id, key)
        pending = json.dumps({"fp": fingerprint, "state": "pending"})
        if await self._kv_call("set", k, pending, IDEM_PENDING_TTL_S, nx=True):
            return None
        raw = await self._kv_call("get", k)
        if raw is None:  # expired between the two calls: take it
            if await self._kv_call("set", k, pending, IDEM_PENDING_TTL_S, nx=True):
                return None
            raise Conflict("a request with this Idempotency-Key is in progress", retry_after=1)
        stored = json.loads(raw)
        if stored["fp"] != fingerprint:
            raise Conflict("Idempotency-Key was used with a different request body")
        if stored["state"] != "done":
            raise Conflict("a request with this Idempotency-Key is in progress", retry_after=1)
        body: dict[str, Any] = stored["body"]
        return body

    async def idem_done(
        self, tenant_id: str, user_id: str, key: str, fingerprint: str, body: dict[str, Any]
    ) -> None:
        value = json.dumps({"fp": fingerprint, "state": "done", "body": body})
        await self._kv_call("set", self._idem_key(tenant_id, user_id, key), value, IDEM_TTL_S)

    async def idem_abort(self, tenant_id: str, user_id: str, key: str) -> None:
        """Release a reserved key after a failure so the client's retry runs again."""
        await self._kv_call("delete", self._idem_key(tenant_id, user_id, key))
