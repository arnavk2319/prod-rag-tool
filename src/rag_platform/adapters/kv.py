"""Redis implementation of the `KV` port (redis-py asyncio, already a pinned dependency).

Short socket timeouts: a stopped Redis fails a call within `timeout_s`, and `ResilientKV` then
skips Redis for its cooldown, so requests never wait on a dead Redis.
"""

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

# Atomic token bucket on the Redis clock: allowed flag and seconds until one token is available.
_BUCKET_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local d = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local cap, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local tokens, ts = tonumber(d[1]), tonumber(d[2])
if tokens == nil then tokens = cap; ts = now end
tokens = math.min(cap, tokens + math.max(0, now - ts) / 1000 * rate)
local allowed, retry = 0, 0
if tokens >= 1 then tokens = tokens - 1; allowed = 1
else retry = math.ceil((1 - tokens) / rate) end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil(cap / rate) + 1)
return {allowed, retry}
"""


class RedisKV:
    def __init__(self, client: Redis) -> None:
        self._r = client
        self._bucket = client.register_script(_BUCKET_LUA)

    @classmethod
    def from_url(cls, url: str, *, timeout_s: float = 0.25) -> "RedisKV":
        return cls(
            Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=timeout_s,
                socket_timeout=max(timeout_s, 0.5),
                retry=Retry(NoBackoff(), 0),  # no hidden retries: fail once, then cool down
            )
        )

    async def get(self, key: str) -> str | None:
        value = await self._r.get(key)
        return None if value is None else str(value)

    async def set(self, key: str, value: str, ex: int, *, nx: bool = False) -> bool:
        return bool(await self._r.set(key, value, ex=ex, nx=nx))

    async def delete(self, key: str) -> None:
        await self._r.delete(key)

    async def incrby(self, key: str, n: int, ex: int) -> int:
        pipe = self._r.pipeline(transaction=True)
        pipe.incrby(key, n)
        pipe.expire(key, ex, nx=True)
        total, _ = await pipe.execute()
        return int(total)

    async def take(self, key: str, capacity: int, per_minute: int) -> tuple[bool, int]:
        allowed, retry = await self._bucket(keys=[key], args=[capacity, per_minute / 60])
        return bool(allowed), int(retry)
