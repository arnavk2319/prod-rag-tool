"""Offline guard: unit and security tests must never open an IP socket."""

import socket

import pytest


@pytest.fixture(autouse=True)
def _block_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "integration" in request.keywords or "tests/integration" in str(request.node.fspath):
        return
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise RuntimeError(f"network access blocked in tests: {address!r}")
        real_connect(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(autouse=True)
def limits_state(monkeypatch: pytest.MonkeyPatch) -> object:
    """Routes get in-memory cache/limit state per test, never a real Redis (hosts may not resolve).

    Returns the (RequestLimits, AnswerCache) pair the app will use.
    """
    from rag_platform.api import limits_deps  # noqa: PLC0415
    from rag_platform.domain.kv import MemoryKV  # noqa: PLC0415

    state = limits_deps.build_limits(MemoryKV())
    monkeypatch.setattr(limits_deps, "_state", lambda: state)
    return state
