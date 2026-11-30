"""Per-user and per-tenant rate limits, the per-user daily token cap, and idempotency keys.

All three fail closed with a 429 (`rate_limited`, `Retry-After`, `details.reason`). When Redis is
down they do not turn into a 500 and do not turn off: rates fall back to an in-process bucket at
half the configured rate (stricter, per process), the token cap to an in-process counter, and
idempotency to an in-process store. Logs carry hashed user ids and reasons, never request text.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import structlog

from rag_platform.domain.errors import Conflict, RateLimited
from rag_platform.domain.kv import KV, ResilientKV
from rag_platform.metrics import LIMIT_REJECTED

log = structlog.get_logger()

IDEM_TTL_S = 24 * 3600  # the contract: valid 24 hours
_DEGRADED_FACTOR = 2  # in-process limits are this many times stricter


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


async def _incr(key: str, ex: int, r: KV) -> int:
    return await r.incrby(key, 1, ex)


async def _lock(key: str, until: str, ex: int, r: KV) -> bool:
    return await r.set(f"{key}:lock", until, ex)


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
        pending_lease_s: int = 60,
        login_max_failures_user: int = 5,
        login_max_failures_ip: int = 20,
        login_window_s: int = 300,
        login_lockout_s: int = 300,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._kv = kv
        self._user_rpm = user_rpm
        self._tenant_rpm = tenant_rpm
        self._cap = daily_token_cap
        self._now = now
        self._login_max = {"login_user": login_max_failures_user, "login_ip": login_max_failures_ip}
        self._login_window = login_window_s
        self._login_lockout = login_lockout_s
        self._lease = pending_lease_s
        self._proc = uuid.uuid4().hex[:8]
        self._inflight: dict[str, str] = {}  # idem key -> token of requests running here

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

    # --- login brute-force guard ---------------------------------------------------------------

    def _login_keys(self, client_ip: str, username: str) -> dict[str, str]:
        return {
            "login_ip": f"lg:ip:{_h(client_ip)}",
            "login_user": f"lg:u:{_h(username.strip().casefold())}",
        }

    async def _login_locked_until(self, key: str) -> float:
        ok, val = await self._kv.try_primary(lambda r: r.get(f"{key}:lock"))
        held = [val] if ok else []
        held.append(await self._kv.local.get(f"local:{key}:lock"))  # set only while Redis is down
        return max((float(v) for v in held if v), default=0.0)

    async def check_login(self, client_ip: str, username: str) -> None:
        """Raise RateLimited before any password work when this IP or username is locked out.

        Same answer whether or not the username exists: the buckets are keyed by a hash of the
        submitted text, and the lockout is checked before the user store is read."""
        now = self._now().timestamp()
        for reason, key in self._login_keys(client_ip, username).items():
            until = await self._login_locked_until(key)
            if until > now:
                self._log_login(reason, client_ip, username, int(until - now) + 1)
                LIMIT_REJECTED.labels(reason=reason).inc()
                raise RateLimited(
                    "too many requests",
                    retry_after=max(1, int(until - now) + 1),
                    details={"reason": reason},
                )

    async def record_login_failure(self, client_ip: str, username: str) -> None:
        """Count one failed attempt per bucket; at the threshold start a lockout. While Redis is
        down the in-process counters use half the threshold (stricter, never open)."""
        for reason, key in self._login_keys(client_ip, username).items():
            limit = self._login_max[reason]
            ok, n = await self._kv.try_primary(partial(_incr, key, self._login_window))
            store, prefix = (None, "") if ok else (self._kv.local, "local:")
            if store is not None:
                limit = max(1, limit // _DEGRADED_FACTOR)
                n = await store.incrby(f"{prefix}{key}", 1, self._login_window)
            if n >= limit:
                until = f"{self._now().timestamp() + self._login_lockout:.3f}"
                if ok:
                    await self._kv.try_primary(partial(_lock, key, until, self._login_lockout))
                else:
                    await self._kv.local.set(f"local:{key}:lock", until, self._login_lockout)

    async def clear_login_user(self, client_ip: str, username: str) -> None:
        """A correct password resets that username's failure count (never the IP's)."""
        key = self._login_keys(client_ip, username)["login_user"]
        await self._kv.try_primary(lambda r: r.delete(key))
        await self._kv.local.delete(f"local:{key}")

    def _log_login(self, reason: str, client_ip: str, username: str, retry_after: int) -> None:
        log.warning(
            "login_limited",
            reason=reason,
            ip_hash=_h(client_ip),
            user_hash=_h(username.strip().casefold()),
            retry_after=retry_after,
            degraded=self._kv.degraded,
        )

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

    def _pending_value(self, fingerprint: str, token: str) -> str:
        lease_until = self._now().timestamp() + self._lease
        return json.dumps(
            {"fp": fingerprint, "state": "pending", "owner": token, "lease_until": lease_until}
        )

    async def _reserve(self, k: str, fingerprint: str, *, nx: bool = True) -> bool:
        token = f"{self._proc}.{uuid.uuid4().hex}"
        pending = self._pending_value(fingerprint, token)
        if await self._kv_call("set", k, pending, self._lease, nx=nx):
            self._inflight[k] = token
            return True
        return False

    def _abandoned(self, stored: dict[str, Any]) -> bool:
        """A pending reservation nobody is working on: ours and no longer in flight (it failed or
        its completion could not be written during an outage), or any owner's expired lease."""
        owner = stored.get("owner")
        if not isinstance(owner, str):
            return False  # legacy record without a lease: wait for its TTL
        if owner in self._inflight.values():
            return False  # genuinely running in this process: never double-execute
        if owner.startswith(f"{self._proc}."):
            return True
        return float(stored.get("lease_until", float("inf"))) <= self._now().timestamp()

    async def _take_over(self, k: str, stored: dict[str, Any], fingerprint: str) -> bool:
        """At most one retrier wins a given stale reservation (nx lock keyed by its owner token)."""
        lock = f"idemtake:{stored['owner']}"
        if not await self._kv_call("set", lock, "1", self._lease, nx=True):
            return False
        log.warning("idempotency_takeover", key_hash=_h(k))
        return await self._reserve(k, fingerprint, nx=False)

    async def idem_begin(
        self, tenant_id: str, user_id: str, key: str, fingerprint: str
    ) -> dict[str, Any] | None:
        """None: first use (the key is now reserved). A dict: the stored response to replay.

        The reservation is a lease with an owner token. Same key with another body, or the same
        request still running (live lease), raises Conflict; an abandoned reservation is taken
        over by exactly one retry. A result written in-process during an outage is replayed.
        """
        k = self._idem_key(tenant_id, user_id, key)
        in_flight = Conflict("a request with this Idempotency-Key is in progress", retry_after=1)
        local = await self._kv.local.get(k)  # only filled by an outage-time completion
        if local is not None:
            held = json.loads(local)
            if held["state"] == "done":
                if held["fp"] != fingerprint:
                    raise Conflict("Idempotency-Key was used with a different request body")
                body: dict[str, Any] = held["body"]
                return body
        if await self._reserve(k, fingerprint):
            return None
        raw = await self._kv_call("get", k)
        if raw is None:  # expired between the two calls: take it
            if await self._reserve(k, fingerprint):
                return None
            raise in_flight
        stored = json.loads(raw)
        if stored["fp"] != fingerprint:
            raise Conflict("Idempotency-Key was used with a different request body")
        if stored["state"] == "done":
            replay: dict[str, Any] = stored["body"]
            return replay
        if self._abandoned(stored) and await self._take_over(k, stored, fingerprint):
            return None
        raise in_flight

    async def idem_done(
        self, tenant_id: str, user_id: str, key: str, fingerprint: str, body: dict[str, Any]
    ) -> None:
        k = self._idem_key(tenant_id, user_id, key)
        value = json.dumps({"fp": fingerprint, "state": "done", "body": body})
        try:
            await self._kv_call("set", k, value, IDEM_TTL_S)
        finally:  # still in flight while the write is pending: a retry must not take over
            self._inflight.pop(k, None)

    async def idem_abort(self, tenant_id: str, user_id: str, key: str) -> None:
        """Release a reserved key after a failure so the client's retry runs again.

        Only our own reservation is deleted (a taken-over one now belongs to someone else; the
        check is read-then-delete, not atomic, see the failure matrix). If
        Redis is down the marker stays, but it is no longer in flight, so the retry takes over."""
        k = self._idem_key(tenant_id, user_id, key)
        token = self._inflight.get(k)
        try:
            if token is None:
                return  # not ours (never reserved here): nothing to release
            raw = await self._kv_call("get", k)
            if raw is not None and json.loads(raw).get("owner") != token:
                return
            await self._kv_call("delete", k)
        finally:
            self._inflight.pop(k, None)
