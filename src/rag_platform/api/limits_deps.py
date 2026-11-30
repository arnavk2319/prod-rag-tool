"""Wiring for rate limits, the token cap, idempotency and the answer cache (tests override)."""

from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from rag_platform.adapters.kv import RedisKV
from rag_platform.api.security import get_current_principal
from rag_platform.auth.tokens import Principal
from rag_platform.domain.kv import KV, ResilientKV
from rag_platform.kv_settings import get_kv_settings
from rag_platform.services.answer_cache import AnswerCache
from rag_platform.services.request_limits import RequestLimits
from rag_platform.settings import get_settings


def build_limits(
    primary: KV | None, *, cooldown_s: float = 15.0
) -> tuple[RequestLimits, AnswerCache]:
    s = get_settings()
    ks = get_kv_settings()
    kv = ResilientKV(primary, cooldown_s=cooldown_s, call_timeout_s=ks.kv_call_timeout_s)
    limits = RequestLimits(
        kv,
        user_rpm=s.rate_limit_user_rpm,
        tenant_rpm=s.rate_limit_tenant_rpm,
        daily_token_cap=s.user_daily_token_cap,
        pending_lease_s=ks.idempotency_pending_lease_s,
        login_max_failures_user=s.login_max_failures_user,
        login_max_failures_ip=s.login_max_failures_ip,
        login_window_s=s.login_failure_window_s,
        login_lockout_s=s.login_lockout_s,
    )
    return limits, AnswerCache(kv, s.cache_ttl_s)


@lru_cache
def _state() -> tuple[RequestLimits, AnswerCache]:
    return build_limits(RedisKV.from_url(get_settings().redis_url))


def get_limits() -> RequestLimits:
    return _state()[0]


def get_answer_cache() -> AnswerCache:
    return _state()[1]


Limits = Annotated[RequestLimits, Depends(get_limits)]
Cache = Annotated[AnswerCache, Depends(get_answer_cache)]


async def enforce_rate_limit(
    principal: Annotated[Principal, Depends(get_current_principal)], limits: Limits
) -> None:
    """Route dependency: per-user then per-tenant token bucket (429 + Retry-After)."""
    await limits.check_rate(principal.tenant_id, principal.user_id)
