"""T-028 admin registry pointer routes: roles, gate refusal mapping, duplicate names.

No database: the session is a fake connection and the SQL helper plus sync_pointer are patched.
"""

from typing import Annotated, Any

import httpx
import pytest
from fastapi import Depends, FastAPI

from rag_platform.adapters import sql_registry
from rag_platform.api.app import create_app
from rag_platform.api.security import TenantContext, get_current_principal, tenant_session
from rag_platform.auth.tokens import Principal
from rag_platform.domain.errors import Conflict
from rag_platform.services import registry

from ..auth_helpers import bearer

P = "/v1/admin/registry/pointers"


class FakeConn:
    async def execute(self, *_: Any, **__: Any) -> "FakeConn":
        return self


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    st: dict[str, Any] = {"pointers": {"rag-answer": "1"}, "synced": [], "refuse": False}

    async def list_pointers(conn: Any) -> dict[str, str]:
        return dict(st["pointers"])

    async def sync_pointer(conn: Any, **kw: Any) -> str | None:
        if st["refuse"]:
            raise Conflict("prompt version has no passing gate run")
        st["synced"].append(kw)
        st["pointers"][kw["name"]] = kw["version"]
        return None

    monkeypatch.setattr(sql_registry, "list_pointers", list_pointers)
    monkeypatch.setattr(registry, "sync_pointer", sync_pointer)
    return st


@pytest.fixture
def app(state: dict[str, Any]) -> FastAPI:
    application = create_app()

    async def fake_session(
        principal: Annotated[Principal, Depends(get_current_principal)],
    ) -> TenantContext:
        return TenantContext(FakeConn(), principal, frozenset())  # type: ignore[arg-type]

    application.dependency_overrides[tenant_session] = fake_session
    return application


@pytest.fixture
async def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def body(*pairs: tuple[str, str]) -> dict[str, Any]:
    return {"pointers": [{"name": n, "ref": r} for n, r in pairs]}


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("role", ["viewer", "analyst", "admin", "auditor"])
async def test_role_matrix_matches_other_admin_routes(
    client: httpx.AsyncClient, method: str, role: str
) -> None:
    payload = body(("rag-answer", "2")) if method == "PUT" else None
    r = await client.request(method, P, json=payload, headers=bearer(role))
    allowed = {"admin"}  # same as the flag and commit routes
    if role in allowed:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden"


async def test_anonymous_is_401(client: httpx.AsyncClient) -> None:
    assert (await client.get(P)).status_code == 401
    assert (await client.put(P, json=body())).status_code == 401


async def test_get_returns_pointers(client: httpx.AsyncClient) -> None:
    r = await client.get(P, headers=bearer("admin"))
    assert r.status_code == 200
    assert r.json() == {"pointers": [{"name": "rag-answer", "ref": "1"}]}


async def test_put_syncs_each_entry_with_actor_and_tenant(
    client: httpx.AsyncClient, state: dict[str, Any]
) -> None:
    r = await client.put(
        P, json=body(("rag-answer", "3"), ("rag-rewrite", "2")), headers=bearer("admin")
    )
    assert r.status_code == 200, r.text
    assert [(c["name"], c["version"]) for c in state["synced"]] == [
        ("rag-answer", "3"),
        ("rag-rewrite", "2"),
    ]
    assert all(c["tenant_id"] and c["actor"] for c in state["synced"])
    assert {p["name"]: p["ref"] for p in r.json()["pointers"]} == {
        "rag-answer": "3",
        "rag-rewrite": "2",
    }


async def test_put_duplicate_names_is_422_and_syncs_nothing(
    client: httpx.AsyncClient, state: dict[str, Any]
) -> None:
    r = await client.put(P, json=body(("a", "1"), ("a", "2")), headers=bearer("admin"))
    assert r.status_code == 422
    assert state["synced"] == []


async def test_put_gate_refusal_is_409(client: httpx.AsyncClient, state: dict[str, Any]) -> None:
    state["refuse"] = True
    r = await client.put(P, json=body(("rag-answer", "9")), headers=bearer("admin"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] != "not_implemented"


async def test_never_501(client: httpx.AsyncClient) -> None:
    for r in (
        await client.get(P, headers=bearer("admin")),
        await client.put(P, json=body(("x", "1")), headers=bearer("admin")),
    ):
        assert r.status_code != 501
