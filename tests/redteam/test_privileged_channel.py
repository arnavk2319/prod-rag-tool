"""T-36: privileged-ops channel abuse (ADR-0010). Someone with Redis write access tries to make
dbadmin run something it should not: forged, replayed, expired, unknown-op and path-like jobs."""

from typing import Any

from tests.privileged_fakes import FakeRedis

from rag_platform.adapters.redis_privileged_rpc import PrivilegedServer
from rag_platform.domain import privileged_ops as po

KEY = "k" * 32
NOW = 1_800_000_000


def _make(
    key: str = KEY, op: str = po.OP_PARTITION, version: str | None = "iv-1", now: int = NOW
) -> str:
    return po.new_request(
        key, op, actor="attacker", tenant_id="platform", now=now, index_version=version
    )[1]


async def test_forged_replayed_expired_unknown_and_path_like_jobs_are_all_dropped() -> None:
    r = FakeRedis()
    ran: list[str] = []

    async def handler(req: po.PrivilegedRequest) -> dict[str, Any]:
        ran.append(f"{req.op}:{req.index_version}")
        return {}

    server = PrivilegedServer(r, KEY, {op: handler for op in po.OPS}, clock=lambda: NOW)  # type: ignore[arg-type]
    valid = _make()
    unknown = po.envelope(
        KEY,
        {
            **po.PrivilegedRequest.model_validate(po.open_envelope(KEY, valid)).model_dump(),
            "op": "sql.run",
        },
    )
    attacks = [
        _make(key="guess" * 8),  # forged signature
        _make(now=NOW - 3600),  # expired
        unknown,  # off the allow-list
        _make(version="../../etc/passwd"),  # path-like version
        _make(version="iv-1; select 1"),  # statement smuggled into the version
        '{"body": {"op": "audit.verify"}, "sig": ""}',  # unsigned
        valid,  # one legitimate job...
        valid,  # ...replayed
    ]
    for raw in attacks:
        r.inject(raw)
    for _ in attacks:
        await server.run_once(0)
    assert ran == [f"{po.OP_PARTITION}:iv-1"]  # only the single valid, first-seen job ran
