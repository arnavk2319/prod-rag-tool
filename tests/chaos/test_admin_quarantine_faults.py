"""F-81..F-85: admin stage and quarantine routes under failure (ROUTES-B).

Stage: a stopped or slow `dbadmin` changes nothing. Quarantine: a dead ingest queue, a repeated
click, a bad id or a still-unsafe file leave the item exactly where it was.
"""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from rag_platform.adapters.redis_privileged_rpc import ALIVE_KEY, PrivilegedClient
from rag_platform.api.admin_deps import Stager, get_stager
from rag_platform.domain.errors import UpstreamTimeout
from tests.api import test_admin as _admin
from tests.api import test_admin_quarantine_stage_db as _db
from tests.auth_helpers import bearer
from tests.privileged_fakes import FakeRedis
from tests.upload_helpers import Env, body

app = _admin.app  # re-exported fixtures: admin app with a fake session (no database)
client = _admin.client
env = _admin.env
db_env = _db.env
dsn = _db.dsn

STAGE = "/v1/admin/index/versions/new-1/stage"


class _Pipeline:
    def __init__(self, slow: bool = False) -> None:
        self.slow, self.calls = slow, 0

    async def stage_version(self, version: str, reason: str) -> None:
        self.calls += 1
        if self.slow:
            raise UpstreamTimeout("privileged worker did not reply in time")


def _stager(app: FastAPI, r: FakeRedis, pipe: _Pipeline) -> None:
    rpc = PrivilegedClient(r, "k" * 32, timeout_s=1)  # type: ignore[arg-type]
    app.dependency_overrides[get_stager] = lambda: Stager(pipe, rpc)  # type: ignore[arg-type]


async def test_stage_with_dbadmin_stopped_is_503_before_any_policy_is_declared(
    app: FastAPI, client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    pipe, r = _Pipeline(), FakeRedis()  # no heartbeat key: dbadmin is not running
    _stager(app, r, pipe)
    resp = await client.post(STAGE, headers=bearer("admin"))
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "5"
    assert resp.json()["error"]["code"] == "dependency_unavailable"
    assert pipe.calls == 0 and r.stream == [] and env["audit"] == []


async def test_stage_with_slow_dbadmin_is_504_and_not_audited(
    app: FastAPI, client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    pipe, r = _Pipeline(slow=True), FakeRedis()
    r.kv[ALIVE_KEY] = "1"
    _stager(app, r, pipe)
    resp = await client.post(STAGE, headers=bearer("admin"))
    assert resp.status_code == 504 and resp.json()["error"]["code"] == "dependency_unavailable"
    assert pipe.calls == 1 and env["audit"] == []


@pytest.mark.integration
def test_release_with_the_ingest_queue_down_is_503_and_the_item_stays_quarantined(
    db_env: Env,
) -> None:
    item = _db.plant(db_env, _db.GOOD)

    async def down(_job: object) -> str:
        raise ConnectionError("redis down")

    db_env.queue.publish = down  # type: ignore[method-assign]
    r = db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN)
    assert r.status_code == 503
    assert db_env.sql("SELECT status FROM quarantine_items") == [("pending",)]
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("quarantined",)]
    assert db_env.sql("SELECT status FROM raw_objects") == [("quarantined",)]


@pytest.mark.integration
def test_repeated_release_or_delete_changes_nothing_the_second_time(db_env: Env) -> None:
    a, b = _db.plant(db_env, _db.GOOD), _db.plant(db_env, _db.GOOD + b"2")
    for verb, item in (("release", a), ("delete", b)):
        first = db_env.client.post(f"/v1/admin/quarantine/{item}:{verb}", headers=_db.ADMIN)
        assert first.status_code == 200
        second = db_env.client.post(f"/v1/admin/quarantine/{item}:{verb}", headers=_db.ADMIN)
        assert second.status_code == 404
    assert len(db_env.queue._msgs) == 1
    assert _db.audit(db_env, "admin.quarantine.release") == 1
    assert _db.audit(db_env, "admin.quarantine.delete") == 1


@pytest.mark.integration
def test_release_of_a_file_that_is_still_unsafe_is_refused_and_nothing_moves(db_env: Env) -> None:
    item = _db.plant(db_env, _db.EVIL, reason="prompt_injection_suspected")
    r = db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN)
    assert r.status_code == 409
    assert db_env.queue._msgs == []
    assert db_env.sql("SELECT status FROM quarantine_items") == [("pending",)]
    assert db_env.sql("SELECT status FROM raw_objects") == [("quarantined",)]


@pytest.mark.integration
def test_other_tenant_probe_cannot_tell_a_real_item_from_a_missing_one(db_env: Env) -> None:
    theirs = _db.plant(db_env, _db.GOOD, tenant=_db.TENANT_B)
    h = bearer("admin")
    real = db_env.client.post(f"/v1/admin/quarantine/{theirs}:release", headers=h)
    fake = db_env.client.post("/v1/admin/quarantine/q-doesnotexist:release", headers=h)
    assert real.status_code == fake.status_code == 404
    assert real.json()["error"]["message"] == fake.json()["error"]["message"]
    assert db_env.sql("SELECT status FROM quarantine_items") == [("pending",)]


async def test_stage_that_outlives_its_time_bound_is_504_and_not_audited(
    app: FastAPI,
    client: httpx.AsyncClient,
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio  # noqa: PLC0415

    from rag_platform.ingest_settings import get_ingest_settings  # noqa: PLC0415

    monkeypatch.setenv("ADMIN_STAGE_TIMEOUT_S", "0.05")
    get_ingest_settings.cache_clear()

    class Slow:
        async def stage(self, version: str) -> None:
            await asyncio.sleep(5)

    app.dependency_overrides[get_stager] = lambda: Slow()
    try:
        resp = await client.post(STAGE, headers=bearer("admin"))
    finally:
        get_ingest_settings.cache_clear()
    assert resp.status_code == 504 and resp.json()["error"]["code"] == "dependency_unavailable"
    assert env["audit"] == []


@pytest.mark.integration
def test_release_whose_message_was_taken_before_the_failure_report_is_a_success(
    db_env: Env,
    dsn: str,  # noqa: F811
) -> None:
    import asyncio  # noqa: PLC0415

    from ingest_helpers import make_stack  # noqa: PLC0415

    stack = make_stack(dsn)
    item = _db.plant(db_env, _db.GOOD)

    async def publish_then_fail(job: Any) -> str:  # delivered and consumed, then a timeout
        await stack.queue.publish(job)
        await stack.run_all()
        raise TimeoutError("reply lost")

    db_env.queue.publish = publish_then_fail  # type: ignore[method-assign]
    r = db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN)
    assert r.status_code == 200, r.text
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("done",)]
    assert db_env.sql("SELECT status FROM quarantine_items") == [("released",)]
    assert db_env.sql("SELECT status FROM raw_objects") == [("raw",)]
    assert _db.audit(db_env, "admin.quarantine.release_reverted") == 0
    assert asyncio.run(stack.run_all()) == 0


@pytest.mark.integration
def test_live_message_for_a_reverted_release_is_a_no_op_for_the_worker(
    db_env: Env,
    dsn: str,  # noqa: F811
) -> None:
    import asyncio  # noqa: PLC0415

    from ingest_helpers import make_stack  # noqa: PLC0415

    stack = make_stack(dsn)
    item = _db.plant(db_env, _db.GOOD)

    async def publish_then_fail(job: Any) -> str:  # the message is live but the caller saw failure
        await stack.queue.publish(job)
        raise TimeoutError("reply lost")

    db_env.queue.publish = publish_then_fail  # type: ignore[method-assign]
    r = db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN)
    assert r.status_code == 503
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("quarantined",)]
    assert asyncio.run(stack.run_all()) == 1  # the late message is taken and acked
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("quarantined",)]
    assert db_env.count("documents") == 0 and db_env.count("index_versions") == 0
    assert db_env.sql("SELECT status FROM quarantine_items") == [("pending",)]
    assert db_env.sql("SELECT status FROM raw_objects") == [("quarantined",)]


@pytest.mark.integration
def test_duplicate_message_for_a_released_job_indexes_it_once(
    db_env: Env,
    dsn: str,  # noqa: F811
) -> None:
    import asyncio  # noqa: PLC0415

    from ingest_helpers import make_stack  # noqa: PLC0415

    stack = make_stack(dsn)
    item = _db.plant(db_env, _db.GOOD)
    assert (
        db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN).status_code
        == 200
    )
    ((_, job),) = db_env.queue._msgs
    asyncio.run(stack.queue.publish(job))
    asyncio.run(stack.queue.publish(job))  # a duplicate delivery
    assert asyncio.run(stack.run_all()) == 2
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("done",)]
    assert db_env.count("documents") == 1 and db_env.count("index_versions") == 1


@pytest.mark.integration
def test_release_revert_failure_is_503_logged_with_ids_only_and_recoverable(
    db_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from structlog.testing import capture_logs  # noqa: PLC0415

    from rag_platform.adapters import sql_quarantine  # noqa: PLC0415

    item = _db.plant(db_env, _db.GOOD)

    async def down(_job: object) -> str:
        raise ConnectionError("redis down")

    async def broken(*_a: object, **_k: object) -> bool:
        raise ConnectionError("postgres gone")

    db_env.queue.publish = down  # type: ignore[method-assign]
    monkeypatch.setattr(sql_quarantine, "revert_release", broken)
    with capture_logs() as logs:
        r = db_env.client.post(f"/v1/admin/quarantine/{item}:release", headers=_db.ADMIN)
    assert r.status_code == 503
    crit = [x for x in logs if x["log_level"] == "critical"]
    assert crit and crit[0]["item_id"] == item and "postgres gone" not in str(crit)
    assert "refunds" not in str(crit).lower()
    # stranded: released item, queued job, no message; the same bytes uploaded again republish it
    assert db_env.sql("SELECT status FROM ingest_jobs") == [("queued",)]
    delivered: list[object] = []

    async def ok(job: object) -> str:
        delivered.append(job)
        return "1-0"

    db_env.queue.publish = ok  # type: ignore[method-assign]
    up = db_env.client.post("/v1/documents", json=body(_db.GOOD), headers=_db.ADMIN)
    assert up.status_code == 202 and len(delivered) == 1
