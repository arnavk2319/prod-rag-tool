"""Route x role matrix: every operation is guarded, wrong roles get 403, unauth gets 401."""

import re

import pytest
from fastapi.testclient import TestClient
from tests.auth_helpers import bearer

from rag_platform.api.app import create_app
from rag_platform.auth.rbac import ROLES, ROUTE_ROLES, allows

_APP = create_app()
_OPS = [
    (m.upper(), p, o["operationId"])
    for p, item in _APP.openapi()["paths"].items()
    for m, o in item.items()
    if m in {"get", "post", "put", "patch", "delete"}
]
_GUARDED = [(m, p, o) for m, p, o in _OPS if o in ROUTE_ROLES]
_PUBLIC = {"get_config", "login", "healthz", "readyz", "metrics"}


def _client() -> TestClient:
    return TestClient(_APP, raise_server_exceptions=False)


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "abc12345", path)


def test_every_authenticated_operation_is_in_the_matrix() -> None:
    ids = {o for _, _, o in _OPS}
    assert ids - _PUBLIC == set(ROUTE_ROLES)


def test_matrix_only_names_known_roles() -> None:
    for roles in ROUTE_ROLES.values():
        assert set(roles or ()) <= set(ROLES)


@pytest.mark.parametrize("method,path,op", _GUARDED, ids=[o for _, _, o in _GUARDED])
def test_unauthenticated_is_401(method: str, path: str, op: str) -> None:
    assert _client().request(method, _fill(path), json={}).status_code == 401


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("method,path,op", _GUARDED, ids=[o for _, _, o in _GUARDED])
def test_role_matrix(method: str, path: str, op: str, role: str) -> None:
    roles = ROUTE_ROLES[op]
    r = _client().request(method, _fill(path), headers=bearer(role), json={})
    if roles is None or allows({role}, roles):
        # reached the handler: 501 stub, 422 body, 404 miss or 500 without a database
        assert r.status_code not in (401, 403), (op, role, r.status_code)
    else:
        assert r.status_code == 403, (op, role, r.status_code)
        assert r.json()["error"]["code"] == "forbidden"


def test_spot_checks_of_the_documented_matrix() -> None:
    assert allows({"viewer"}, ROUTE_ROLES["create_chat"] or ())
    assert not allows({"viewer"}, ROUTE_ROLES["create_document"] or ())
    assert allows({"analyst"}, ROUTE_ROLES["create_document"] or ())
    assert not allows({"analyst"}, ROUTE_ROLES["commit_index_version"] or ())
    assert allows({"admin"}, ROUTE_ROLES["commit_index_version"] or ())
    assert allows({"auditor"}, ROUTE_ROLES["list_audit"] or ())
    assert not allows({"auditor"}, ROUTE_ROLES["create_message"] or ())
    assert not allows({"auditor"}, ROUTE_ROLES["put_flag"] or ())
    assert not allows({"viewer"}, ROUTE_ROLES["list_audit"] or ())


def test_unknown_role_in_token_gets_nothing() -> None:
    r = _client().get("/v1/chats", headers=bearer("superuser"))
    assert r.status_code == 403
