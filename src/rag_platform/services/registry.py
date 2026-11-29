"""Registry pointers for serving and sync (ADR-0009).

`PointerCache` is what the chat path reads: Postgres only (never MLflow), 15 s TTL, and the last
known good value is served when a refresh fails. The write path is `adapters.registry_sync`.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from rag_platform.domain.errors import ValidationFailed

log = logging.getLogger(__name__)
TTL_SECONDS = 15.0
MAX_NAME = 64
MAX_REF = 64

Fetch = Callable[[], Awaitable[dict[str, str]]]


class PointerCache:
    def __init__(
        self, fetch: Fetch, *, ttl: float = TTL_SECONDS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._clock = clock
        self._value: dict[str, str] = {}
        self._at: float | None = None
        self._lock = asyncio.Lock()

    async def get(self, name: str) -> str | None:
        """Pointer for `name`, or None when unknown. Never raises."""
        now = self._clock()
        if self._at is None or now - self._at >= self._ttl:
            async with self._lock:
                if self._at is None or self._clock() - self._at >= self._ttl:
                    await self._refresh()
        return self._value.get(name)

    async def _refresh(self) -> None:
        try:
            self._value = dict(await self._fetch())
        except Exception as e:  # noqa: BLE001 - serving keeps the last known good value
            log.warning("registry_pointer_refresh_failed: %s", type(e).__name__)
        # Failures also restart the TTL so a dead database is not hit on every request.
        self._at = self._clock()


def validate_ref(name: str, version: str) -> None:
    for label, value, cap in (("name", name, MAX_NAME), ("ref", version, MAX_REF)):
        if not value or len(value) > cap or not value.isascii() or not value.isprintable():
            raise ValidationFailed(f"pointer {label} is invalid")
