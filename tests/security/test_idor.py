# ruff: noqa: S608
"""IDOR and tenancy against a real Postgres (TEST_DATABASE_URL, skipped without it).

User A must not read user B's chats, messages' traces, documents or traces, in the same tenant
or another one: every miss is 404 (never reveals existence), and RLS backs the checks up.
"""

import asyncio
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from test_policy_tables import dsn
from tests.auth_helpers import TENANT_A, TENANT_B, bearer

from rag_platform.api.app import create_app
from rag_platform.api.security import bind_tenant, get_user_store, tenant_session
from rag_platform.auth.seed import seed
from rag_platform.settings import get_settings

__all__ = ["dsn"]
pytestmark = pytest.mark.integration


@pytest.fixture
def db(dsn: str) -> Iterator[str]:  # noqa: F811
    get_settings.cache_clear()
    get_user_store.cache_clear()
    seed(dsn)
    yield dsn
    get_settings.cache_clear()


@pytest.fixture
def client(db: str) -> TestClient:
    return TestClient(create_app(), raise_server_exceptions=False)


def _sql(dsn: str, q: str, *args: object) -> None:
    with psycopg.connect(dsn) as c:  # superuser: bypasses RLS to plant fixtures
        c.execute(q, args)  # type: ignore[call-overload]


def _plant(dsn: str, tenant: str, user: str, sid: str, mid: str, tid: str) -> None:
    _sql(dsn, "INSERT INTO chat_sessions (session_id, tenant_id, user_id) VALUES (%s,%s,%s)",
         sid, tenant, user)  # fmt: skip
    _sql(dsn, "INSERT INTO chat_messages (message_id, session_id, tenant_id, role, content) "
         "VALUES (%s,%s,%s,'user','q')", mid, sid, tenant)  # fmt: skip
    _sql(dsn, "INSERT INTO request_traces (trace_id, message_id, tenant_id, outcome) "
         "VALUES (%s,%s,%s,'answered')", tid, mid, tenant)  # fmt: skip


def _doc(dsn: str, tenant: str, doc: str, labels: str) -> None:
    _sql(dsn, "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, acl_labels) "
         "VALUES (%s,%s,'T',%s,%s::text[])", doc, tenant, f"h-{tenant}-{doc}", labels)  # fmt: skip


def test_chats_are_private_to_their_owner(client: TestClient) -> None:
    a = bearer("viewer", TENANT_A)
    r = client.post("/v1/chats", json={}, headers=a)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert client.get(f"/v1/chats/{cid}", headers=a).status_code == 200
    assert [c["id"] for c in client.get("/v1/chats", headers=a).json()["items"]] == [cid]
    same_tenant_other_user = bearer("viewer", TENANT_A, "viewer2-bank-a")
    other_tenant = bearer("viewer", TENANT_B)
    for h in (same_tenant_other_user, other_tenant, bearer("admin", TENANT_B)):
        assert client.get(f"/v1/chats/{cid}", headers=h).status_code == 404
        assert client.get("/v1/chats", headers=h).json()["items"] == []
    missing = client.get("/v1/chats/c-does-not-exist", headers=a)
    assert missing.status_code == 404  # same answer as for someone else's chat


def test_message_traces_are_private_to_the_chat_owner(db: str, client: TestClient) -> None:
    _plant(db, TENANT_A, "u-viewer-bank-a", "s1", "m1", "t1")
    _plant(db, TENANT_B, "u-viewer-bank-b", "s2", "m2", "t2")
    owner = bearer("viewer", TENANT_A)
    assert client.get("/v1/chats/s1/messages/m1/trace", headers=owner).status_code == 200
    peer = bearer("viewer", TENANT_A, "viewer2-bank-a")
    assert client.get("/v1/chats/s1/messages/m1/trace", headers=peer).status_code == 404
    assert client.get("/v1/chats/s2/messages/m2/trace", headers=owner).status_code == 404
    # right user, wrong pairing of chat and message
    assert client.get("/v1/chats/s1/messages/m2/trace", headers=owner).status_code == 404
    other = bearer("viewer", TENANT_B)
    assert client.get("/v1/chats/s1/messages/m1/trace", headers=other).status_code == 404


def test_trace_listing_is_tenant_scoped_for_admin_and_auditor(db: str, client: TestClient) -> None:
    _plant(db, TENANT_A, "u-viewer-bank-a", "s1", "m1", "t1")
    _plant(db, TENANT_B, "u-viewer-bank-b", "s2", "m2", "t2")
    for role in ("admin", "auditor"):
        assert client.get("/v1/traces/t1", headers=bearer(role, TENANT_A)).status_code == 200
        assert client.get("/v1/traces/t2", headers=bearer(role, TENANT_A)).status_code == 404
        assert client.get("/v1/traces/t1", headers=bearer(role, TENANT_B)).status_code == 404
    # T-024: a viewer reads their own traces only (t1 is theirs), never a colleague's
    assert client.get("/v1/traces/t1", headers=bearer("viewer", TENANT_A)).status_code == 200
    peer = bearer("viewer", TENANT_A, "viewer2-bank-a")
    assert client.get("/v1/traces/t1", headers=peer).status_code == 404
    assert client.get("/v1/traces/t2", headers=bearer("viewer", TENANT_A)).status_code == 404


def test_documents_respect_tenant_and_label_subset(db: str, client: TestClient) -> None:
    _doc(db, TENANT_A, "pub", "{public}")
    _doc(db, TENANT_A, "int", "{public,internal}")
    _doc(db, TENANT_A, "cred", "{restricted-credit}")
    _doc(db, TENANT_A, "none", "{}")
    _doc(db, TENANT_B, "other", "{public}")
    viewer, analyst, admin = (bearer(r, TENANT_A) for r in ("viewer", "analyst", "admin"))

    def ids(h: dict[str, str]) -> set[str]:
        return {d["id"] for d in client.get("/v1/documents", headers=h).json()["items"]}

    assert ids(viewer) == {"pub"}
    assert ids(analyst) == {"pub", "int"}
    assert ids(admin) == {"pub", "int", "cred"}  # empty labels stay unreadable for everyone
    assert client.get("/v1/documents/pub", headers=viewer).status_code == 200
    for doc in ("int", "cred", "none", "other", "ghost"):
        assert client.get(f"/v1/documents/{doc}", headers=viewer).status_code == 404
    assert client.get("/v1/documents/none", headers=admin).status_code == 404
    assert client.get("/v1/documents/other", headers=admin).status_code == 404
    b_viewer = bearer("viewer", TENANT_B)
    assert client.get("/v1/documents/other", headers=b_viewer).status_code == 200
    assert client.get("/v1/documents/pub", headers=b_viewer).status_code == 404


def test_tightened_newer_version_is_not_bypassed_by_older_one(db: str, client: TestClient) -> None:
    _doc(db, TENANT_A, "pol", "{public}")  # v1, public
    _sql(db, "INSERT INTO documents (doc_id, tenant_id, version, title, doc_hash, acl_labels) "
         "VALUES ('pol', %s, 2, 'T', 'h-pol-v2', '{restricted-credit}')", TENANT_A)  # fmt: skip
    viewer, admin = bearer("viewer", TENANT_A), bearer("admin", TENANT_A)
    assert client.get("/v1/documents/pol", headers=viewer).status_code == 404
    assert "pol" not in {
        d["id"] for d in client.get("/v1/documents", headers=viewer).json()["items"]
    }
    got = client.get("/v1/documents/pol", headers=admin)
    assert got.status_code == 200 and got.json()["acl_labels"] == ["restricted-credit"]


def test_me_reports_labels_from_role_labels(client: TestClient) -> None:
    me = client.get("/v1/me", headers=bearer("analyst", TENANT_B)).json()
    assert me["tenant_id"] == TENANT_B and me["roles"] == ["analyst"]
    assert me["labels"] == ["internal", "public"]


def test_roles_without_seeded_labels_read_nothing(db: str, client: TestClient) -> None:
    _doc(db, TENANT_A, "pub", "{public}")
    _sql(db, "DELETE FROM role_labels")
    assert client.get("/v1/documents", headers=bearer("admin")).json()["items"] == []


def test_set_local_tenant_does_not_leak_across_connection_reuse(db: str) -> None:
    async def run() -> list[str | None]:
        seen: list[str | None] = []
        async with await psycopg.AsyncConnection.connect(db) as conn:
            for tenant in (TENANT_A, TENANT_B, None):
                async with conn.transaction():
                    if tenant:
                        await bind_tenant(conn, tenant)  # type: ignore[arg-type]
                    cur = await conn.execute(
                        "SELECT nullif(current_setting('app.tenant_id', true), '')"
                    )
                    row = await cur.fetchone()
                    seen.append(row[0] if row else "?")
        return seen

    assert asyncio.run(run()) == [TENANT_A, TENANT_B, None]


def test_tenant_session_binds_the_callers_tenant(db: str) -> None:
    _doc(db, TENANT_A, "pub", "{public}")
    _doc(db, TENANT_B, "other", "{public}")
    from tests.auth_helpers import principal

    async def run(tenant: str) -> list[str]:
        gen = tenant_session(principal("viewer", tenant))
        ctx = await anext(gen)
        cur = await ctx.conn.execute("SELECT doc_id FROM documents")  # no WHERE: RLS only
        rows = [r["doc_id"] for r in await cur.fetchall()]
        await gen.aclose()
        return rows

    assert asyncio.run(run(TENANT_A)) == ["pub"]
    assert asyncio.run(run(TENANT_B)) == ["other"]
