"""ADR-0010: client (503 vs 504) and server (drops, replay, error mapping, idempotency)."""

import asyncio
from typing import Any

import pytest
from redis.exceptions import ResponseError

from rag_platform.adapters.redis_privileged_rpc import (
    ALIVE_KEY,
    PrivilegedClient,
    PrivilegedServer,
)
from rag_platform.domain import privileged_ops as po
from rag_platform.domain.errors import (
    Conflict,
    NotFound,
    UpstreamTimeout,
    UpstreamUnavailable,
)
from tests.privileged_fakes import FakeRedis

KEY = "k" * 32
NOW = 1_800_000_000


def _server(r: FakeRedis, handlers: dict[str, Any]) -> PrivilegedServer:
    return PrivilegedServer(r, KEY, handlers, clock=lambda: NOW)  # type: ignore[arg-type]


def _client(r: FakeRedis, key: str = KEY) -> PrivilegedClient:
    return PrivilegedClient(r, key, timeout_s=1, clock=lambda: NOW)  # type: ignore[arg-type]


async def _call_with_server(r: FakeRedis, srv: PrivilegedServer, op: str = po.OP_VERIFY) -> Any:
    """Start the call, let it enqueue, let the server answer once, return the call's outcome."""
    task = asyncio.create_task(_client(r).call(op))
    await asyncio.sleep(0)
    await srv.run_once(0)
    return await task


async def test_no_heartbeat_is_503_with_retry_after_and_nothing_enqueued() -> None:
    r = FakeRedis()
    with pytest.raises(UpstreamUnavailable) as e:
        await _client(r).call(po.OP_VERIFY)
    assert e.value.retry_after == 5 and r.stream == []


async def test_redis_down_is_503() -> None:
    r = FakeRedis()
    r.down = True
    with pytest.raises(UpstreamUnavailable) as e:
        await _client(r).call(po.OP_VERIFY)
    assert e.value.retry_after == 5


async def test_alive_but_no_reply_is_504() -> None:
    r = FakeRedis()
    r.kv[ALIVE_KEY] = "1"
    with pytest.raises(UpstreamTimeout):
        await _client(r).call(po.OP_VERIFY)
    assert len(r.stream) == 1  # it was enqueued


async def test_missing_key_is_503() -> None:
    with pytest.raises(UpstreamUnavailable):
        await _client(FakeRedis(), key="").call(po.OP_VERIFY)


async def test_round_trip_through_server() -> None:
    r = FakeRedis()
    seen: list[po.PrivilegedRequest] = []

    async def verify(req: po.PrivilegedRequest) -> dict[str, object]:
        seen.append(req)
        return {"checked": 7, "first_bad": None}

    srv = _server(r, {po.OP_VERIFY: verify})
    await srv.beat()
    assert await _call_with_server(r, srv) == {"checked": 7, "first_bad": None}
    assert seen[0].actor == "api" and r.acked


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (NotFound("x"), NotFound),
        (Conflict("x"), Conflict),
        (RuntimeError("boom"), UpstreamUnavailable),
    ],
)
async def test_handler_errors_map_to_coded_errors_without_a_stack_trace(
    exc: Exception, expected: type[Exception]
) -> None:
    r = FakeRedis()

    async def bad(_: po.PrivilegedRequest) -> dict[str, object]:
        raise exc

    srv = _server(r, {po.OP_VERIFY: bad})
    await srv.beat()
    with pytest.raises(expected) as e:
        await _call_with_server(r, srv)
    assert "boom" not in str(e.value)


async def test_forged_expired_unknown_and_replayed_jobs_never_reach_a_handler() -> None:
    r = FakeRedis()
    calls: list[str] = []

    async def h(req: po.PrivilegedRequest) -> dict[str, object]:
        calls.append(req.op)
        return {}

    srv = _server(r, {op: h for op in po.OPS})

    def make(key: str = KEY, now: int = NOW) -> tuple[po.PrivilegedRequest, str]:
        return po.new_request(key, po.OP_VERIFY, actor="a", tenant_id="t", now=now)

    good = make()[1]
    unknown = po.envelope(KEY, {**make()[0].model_dump(), "op": "sql.run"})
    for raw in (make("evil" * 8)[1], make(now=NOW - 600)[1], unknown, "garbage", good, good):
        r.inject(raw)
    for _ in range(6):
        await srv.run_once(0)
    assert calls == [po.OP_VERIFY]  # only the first valid one ran; the replay was dropped
    assert len(r.acked) == 6  # everything is acked, nothing is redelivered forever
    assert sum(len(v) for v in r.lists.values()) == 1  # one reply only


async def test_ops_are_idempotent_a_second_call_is_a_new_job_with_the_same_result() -> None:
    r = FakeRedis()
    n = {"c": 0}

    async def verify(_: po.PrivilegedRequest) -> dict[str, object]:
        n["c"] += 1
        return {"checked": 1, "first_bad": None}

    srv = _server(r, {po.OP_VERIFY: verify})
    await srv.beat()
    for _ in range(2):
        assert await _call_with_server(r, srv) == {"checked": 1, "first_bad": None}
    assert n["c"] == 2


async def test_unsigned_reply_is_not_trusted() -> None:
    r = FakeRedis()
    r.kv[ALIVE_KEY] = "1"
    task = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    job_id = po.open_envelope(KEY, r.stream[0][1]["msg"])["job_id"]
    forged = po.reply_envelope("bad" * 11, po.PrivilegedReply(job_id=job_id, ok=True, result={}))
    r.lists[f"admin.reply.{job_id}"] = [forged]
    with pytest.raises(UpstreamUnavailable):
        await task


async def test_hung_handler_gets_a_coded_reply_and_the_next_call_works() -> None:
    r = FakeRedis()
    state = {"hang": True}

    async def verify(_: po.PrivilegedRequest) -> dict[str, object]:
        if state["hang"]:
            await asyncio.sleep(3600)  # e.g. DDL waiting on a lock
        return {"checked": 1, "first_bad": None}

    srv = PrivilegedServer(
        r, KEY, {po.OP_VERIFY: verify}, clock=lambda: NOW, handler_timeout_s=0.05
    )  # type: ignore[arg-type]
    await srv.beat()
    _, raw = po.new_request(KEY, po.OP_VERIFY, actor="a", tenant_id="t", now=NOW)
    r.inject(raw)
    await srv.run_once(0)  # the hung handler is cut off, the consumer is free again
    job_id = po.open_envelope(KEY, raw)["job_id"]
    reply = po.open_reply(KEY, r.lists[f"admin.reply.{job_id}"][0], job_id)
    assert not reply.ok and reply.code == "dependency_unavailable"
    state["hang"] = False
    assert await _call_with_server(r, srv) == {"checked": 1, "first_bad": None}


async def test_ensure_available_refuses_without_heartbeat_or_key_or_redis() -> None:
    from rag_platform.adapters.redis_privileged_rpc import ALIVE_KEY, PrivilegedClient  # noqa: PLC0415
    from rag_platform.domain.errors import UpstreamUnavailable  # noqa: PLC0415

    from ..privileged_fakes import FakeRedis  # noqa: PLC0415

    r = FakeRedis()
    client = PrivilegedClient(r, "k" * 40)  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable):
        await client.ensure_available()  # no dbadmin heartbeat
    r.kv[ALIVE_KEY] = "1"
    await client.ensure_available()
    assert r.stream == []  # a check only: nothing was queued
    r.down = True
    with pytest.raises(UpstreamUnavailable):
        await client.ensure_available()
    with pytest.raises(UpstreamUnavailable):
        await PrivilegedClient(FakeRedis(), "").ensure_available()  # type: ignore[arg-type]


async def _noop(_req: Any) -> dict[str, Any]:
    return {}


async def test_consumer_recreates_group_after_a_redis_restart() -> None:
    """R5b-5: the cached 'group exists' flag made the loop read a dropped group forever."""
    r = FakeRedis()
    srv = _server(r, {po.OP_VERIFY: _noop})
    assert await srv.run_once(0) is False and r.group
    r.restart()
    with pytest.raises(ResponseError, match="NOGROUP"):
        await srv.run_once(0)
    assert await srv.run_once(0) is False and r.group  # recreated, reading again


async def test_heartbeat_is_withheld_while_the_consumer_is_stuck() -> None:
    r = FakeRedis()
    srv = _server(r, {po.OP_VERIFY: _noop})
    await srv.beat()
    assert ALIVE_KEY in r.kv
    r.kv.clear()
    srv._failing = True
    await srv.beat()
    assert ALIVE_KEY not in r.kv
