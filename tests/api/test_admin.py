"""T-027 admin API: role enforcement, tenant binding, commit/rollback/flag/audit/health routes.

No database: `tenant_session` is replaced by a context carrying a fake connection, and the SQL
helper modules are patched, so these tests check routing, roles, audit calls and error mapping.
"""

import socket
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
import pytest
from fastapi import Depends, FastAPI

from rag_platform.adapters import sql_audit, sql_flags, sql_version_reads
from rag_platform.api.admin_deps import (
    get_index_version_service,
    get_privileged_client,
    get_stager,
)
from rag_platform.api.app import create_app
from rag_platform.api.security import TenantContext, get_current_principal, tenant_session
from rag_platform.auth.tokens import Principal
from rag_platform.domain.errors import Conflict, UpstreamTimeout, UpstreamUnavailable
from rag_platform.services import system_health
from rag_platform.services.index_versions import GateFailed, StaleVersion
from rag_platform.services.ingest.pipeline import VersionRejected

from ..auth_helpers import TENANT_A, TENANT_B, bearer

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class FakeConn:
    async def execute(self, *_: Any, **__: Any) -> "FakeConn":
        return self

    async def commit(self) -> None:
        return None


class FakeRpc:
    """Stands in for the dbadmin channel: no Redis, no owner connection."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.calls: list[str] = []

    async def call(self, op: str, **_: Any) -> dict[str, Any]:
        self.calls.append(op)
        if self.state.get("rpc_down"):
            raise UpstreamUnavailable("privileged worker is not running", retry_after=5)
        return {"checked": 5, "first_bad": self.state.get("bad")}


class FakeStager:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.calls: list[str] = []
        self.rebases: list[str] = []

    async def stage(self, version: str) -> None:
        self.calls.append(version)
        if self.state.get("rpc_down"):
            raise UpstreamUnavailable("privileged worker is not running", retry_after=5)
        if self.state.get("rejected"):
            raise VersionRejected("verify_failed")

    async def rebase(self, version: str) -> str:
        self.rebases.append(version)
        if self.state.get("rebase_error"):
            raise self.state["rebase_error"]
        root = version.split("-r")[0]
        return f"{root}-r{len(self.rebases)}"


class FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.versions: list[str] = []
        self.fail_gate = False
        self.stale = 0  # the next N commits raise StaleVersion

    async def commit(self, version: str, *, actor: str = "") -> Any:
        self.calls.append(("commit", actor))
        self.versions.append(version)
        if self.stale > 0:
            self.stale -= 1
            raise StaleVersion("the live version moved since this version was built")
        if self.fail_gate:
            raise GateFailed("index data gate failed: row_parity", details={"self_retrieval": 0.5})
        return object()

    async def rollback(self, *, actor: str = "") -> str:
        self.calls.append(("rollback", actor))
        return "v1"


def _row(version: str = "v2", parent: str | None = "v1") -> dict[str, Any]:
    return {
        "index_version": version, "status": "committed", "parent_version": parent,
        "created_at": NOW, "passed": True, "metrics": {"self_retrieval": 1.0, "failures": []},
        "change_kind": "corpus_only", "change_reason": "new docs", "embedder_id": "hash",
        "policy_chunker": "c1", "policy_status": "committed", "policy_hash": "a" * 64,
        "mlflow_synced": True,
    }  # fmt: skip


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"audit": [], "flags": {}, "svc": FakeService(), "live_parent": "v1"}
    state["stager"] = FakeStager(state)

    async def append(conn: Any, **kw: Any) -> int:
        state["audit"].append(kw)
        return len(state["audit"])

    async def get_version(conn: Any, v: str) -> dict[str, Any] | None:
        if v in ("v3", "new-1"):  # exists only once the stager has run (or when pre-staged)
            if v in state["stager"].calls or v in state.get("staged", ()):
                return {**_row(v), "status": "staged", "passed": None, "metrics": {}}
            return None
        return None if v == "missing" else _row(v)

    async def list_versions(conn: Any, *, limit: int, cursor: str | None) -> Any:
        return [_row("v2"), _row("v1", None)], None

    async def live_parent(conn: Any) -> str | None:
        return state["live_parent"]

    async def get_flag(conn: Any, key: str) -> Any:
        return state["flags"].get(key, sql_flags.KNOWN_FLAGS[key])

    async def put_flag(conn: Any, key: str, value: Any, actor: str) -> Any:
        state["flags"][key] = value
        return value

    async def list_page(conn: Any, *, limit: int, cursor: str | None) -> Any:
        row = {
            "audit_id": 7,
            "at": NOW,
            "actor": "u",
            "action": "x",
            "target": "t",
            "hash": b"\x01",
        }
        return [row], None

    monkeypatch.setattr(sql_audit, "append", append)
    monkeypatch.setattr(sql_audit, "list_page", list_page)
    monkeypatch.setattr(sql_version_reads, "get_version", get_version)
    monkeypatch.setattr(sql_version_reads, "list_versions", list_versions)
    monkeypatch.setattr(sql_version_reads, "live_parent", live_parent)
    monkeypatch.setattr(sql_flags, "get_flag", get_flag)
    monkeypatch.setattr(sql_flags, "put_flag", put_flag)
    return state


@pytest.fixture
def app(env: dict[str, Any]) -> FastAPI:
    application = create_app()

    async def fake_session(
        principal: Annotated[Principal, Depends(get_current_principal)],
    ) -> TenantContext:
        return TenantContext(FakeConn(), principal, frozenset())  # type: ignore[arg-type]

    application.dependency_overrides[tenant_session] = fake_session
    application.dependency_overrides[get_index_version_service] = lambda: env["svc"]
    application.dependency_overrides[get_privileged_client] = lambda: FakeRpc(env)
    application.dependency_overrides[get_stager] = lambda: env["stager"]
    return application


@pytest.fixture
async def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# (method, path, json body, roles allowed)
ROUTES: list[tuple[str, str, dict[str, Any] | None, set[str]]] = [
    ("GET", "/v1/admin/index/versions", None, {"admin", "auditor"}),
    ("POST", "/v1/admin/index/versions/v2/commit", None, {"admin"}),
    ("POST", "/v1/admin/index/versions/v1/rollback", None, {"admin"}),
    ("POST", "/v1/admin/index/versions/v3/stage", None, {"admin"}),
    ("GET", "/v1/admin/flags/generation_enabled", None, {"admin"}),
    ("PUT", "/v1/admin/flags/generation_enabled", {"value": False}, {"admin"}),
    ("GET", "/v1/admin/audit", None, {"admin", "auditor"}),
    ("POST", "/v1/admin/audit:verify", None, {"admin", "auditor"}),
    ("GET", "/v1/admin/system/health", None, {"admin"}),
]


@pytest.mark.parametrize(("method", "path", "body", "allowed"), ROUTES)
@pytest.mark.parametrize("role", ["viewer", "analyst", "admin", "auditor"])
async def test_role_matrix(
    client: httpx.AsyncClient, method: str, path: str, body: Any, allowed: set[str], role: str
) -> None:
    r = await client.request(method, path, json=body, headers=bearer(role))
    if role in allowed:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "forbidden"


@pytest.mark.parametrize(("method", "path", "body", "allowed"), ROUTES)
async def test_anonymous_is_401(
    client: httpx.AsyncClient, method: str, path: str, body: Any, allowed: set[str]
) -> None:
    r = await client.request(method, path, json=body)
    assert r.status_code == 401


async def test_version_list_includes_policy_summary(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/admin/index/versions", headers=bearer("auditor"))
    first = r.json()["items"][0]
    assert first["policy"] == {
        "change_kind": "corpus_only", "change_reason": "new docs", "embedder": "hash",
        "chunker_version": "c1", "status": "committed", "policy_hash": "a" * 64,
        "mlflow_synced": True,
    }  # fmt: skip
    assert first["gate_metrics"] == {"self_retrieval": 1.0}  # non-numeric entries dropped


async def test_commit_audits_actor_and_tenant(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    r = await client.post(
        "/v1/admin/index/versions/v2/commit", headers=bearer("admin", TENANT_B, "root")
    )
    assert r.status_code == 200
    assert env["svc"].calls == [("commit", "u-root")]
    row = env["audit"][-1]
    assert (row["action"], row["target"], row["tenant_id"]) == (
        "admin.index.commit", "v2", TENANT_B,
    )  # fmt: skip


async def test_commit_with_failing_gate_is_409_and_audited(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["svc"].fail_gate = True
    r = await client.post("/v1/admin/index/versions/v2/commit", headers=bearer("admin"))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "conflict"
    assert env["audit"][-1]["action"] == "admin.index.commit_rejected"


async def test_commit_unknown_version_is_404(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/admin/index/versions/missing/commit", headers=bearer("admin"))
    assert r.status_code == 404


async def test_rollback_only_to_the_live_parent(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    bad = await client.post("/v1/admin/index/versions/v0/rollback", headers=bearer("admin"))
    assert bad.status_code == 409
    assert env["svc"].calls == []  # nothing moved
    ok = await client.post("/v1/admin/index/versions/v1/rollback", headers=bearer("admin"))
    assert ok.status_code == 200
    assert env["audit"][-1]["action"] == "admin.index.rollback"


async def test_service_conflict_maps_to_409(client: httpx.AsyncClient, env: dict[str, Any]) -> None:
    async def boom(*, actor: str = "") -> str:
        raise Conflict("no live version to roll back")

    env["svc"].rollback = boom
    r = await client.post("/v1/admin/index/versions/v1/rollback", headers=bearer("admin"))
    assert r.status_code == 409


async def test_flag_set_is_audited_without_content(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    r = await client.put(
        "/v1/admin/flags/generation_enabled", json={"value": False}, headers=bearer("admin")
    )
    assert r.json() == {"key": "generation_enabled", "value": False}
    row = env["audit"][-1]
    assert row["action"] == "admin.flag.set"
    assert row["detail"] == {"old": True, "new": False}
    g = await client.get("/v1/admin/flags/generation_enabled", headers=bearer("admin"))
    assert g.json()["value"] is False


@pytest.mark.parametrize("body", [{"value": "no"}, {"value": 0}])
async def test_flag_wrong_type_is_422(client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    r = await client.put("/v1/admin/flags/generation_enabled", json=body, headers=bearer("admin"))
    assert r.status_code == 422


async def test_unknown_flag_is_404(client: httpx.AsyncClient) -> None:
    for call in (client.get,):
        r = await call("/v1/admin/flags/nope", headers=bearer("admin"))
        assert r.status_code == 404
    r = await client.put("/v1/admin/flags/nope", json={"value": True}, headers=bearer("admin"))
    assert r.status_code == 404


async def test_audit_verify_reports_first_bad_row(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    ok = await client.post("/v1/admin/audit:verify", headers=bearer("auditor"))
    assert ok.json() == {"ok": True, "checked": 5, "first_bad_seq": None}
    env["bad"] = 3
    bad = await client.post("/v1/admin/audit:verify", headers=bearer("auditor"))
    assert bad.json() == {"ok": False, "checked": 5, "first_bad_seq": 3}


async def test_audit_verify_without_dbadmin_is_503_with_retry_after(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["rpc_down"] = True
    r = await client.post("/v1/admin/audit:verify", headers=bearer("admin"))
    assert r.status_code == 503 and r.headers["retry-after"] == "5"


async def test_audit_list_hex_hash(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/admin/audit", headers=bearer("auditor", TENANT_A))
    assert r.json()["items"][0]["hash"] == "01"


# ---- system health --------------------------------------------------------------------------


async def test_health_reports_down_and_not_started_without_failing(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down() -> tuple[system_health.ServiceStatus, str | None]:
        return system_health.ServiceStatus.down, "connection failed"

    async def absent() -> tuple[system_health.ServiceStatus, str | None]:
        return system_health.ServiceStatus.not_started, "host does not resolve"

    async def explode() -> tuple[system_health.ServiceStatus, str | None]:
        raise RuntimeError("postgresql://rag:secret@db/x")

    real = system_health.collect

    async def collect(inp: system_health.HealthInputs) -> Any:
        probes = {"redis": down, "grafana": absent, "ollama": explode, "mlflow": down,
                  "prometheus": absent}  # fmt: skip
        return await real(system_health.HealthInputs(**{**inp.__dict__, "probes": probes}))

    monkeypatch.setattr(system_health, "collect", collect)
    monkeypatch.setenv("GRAFANA_PORT", "3999")
    r = await client.get("/v1/admin/system/health", headers=bearer("admin"))
    assert r.status_code == 200
    by = {s["name"]: s for s in r.json()["services"]}
    assert list(by) == list(system_health.SERVICES)
    assert by["api"]["status"] == "ok" and by["postgres"]["status"] == "ok"
    assert by["redis"]["status"] == "down"
    assert by["grafana"]["status"] == "not_started"
    assert by["grafana"]["link"] == "http://localhost:3999"
    assert by["ollama"]["status"] == "down" and by["ollama"]["detail"] == "probe failed"
    assert "secret" not in r.text and "postgresql://" not in r.text


async def test_tcp_probe_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nxdomain(*_: Any, **__: Any) -> Any:
        raise socket.gaierror("no such host")

    async def refused(*_: Any, **__: Any) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(system_health.asyncio, "open_connection", nxdomain)
    assert (await system_health.tcp_probe("x", 1)())[0] == system_health.ServiceStatus.not_started
    monkeypatch.setattr(system_health.asyncio, "open_connection", refused)
    assert (await system_health.tcp_probe("x", 1)())[0] == system_health.ServiceStatus.down


def test_link_uses_public_base_url_and_port_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLFLOW_PORT", "5555")
    assert system_health.link_for("mlflow", "https://rag.example.com") == (
        "https://rag.example.com:5555"
    )
    assert system_health.link_for("postgres", "http://localhost:8000") is None


async def test_stage_audits_once_and_returns_the_staged_version(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    r = await client.post(
        "/v1/admin/index/versions/new-1/stage", headers=bearer("admin", TENANT_B, "root")
    )
    assert r.status_code == 200
    assert r.json()["status"] == "staged" and r.json()["version"] == "new-1"
    assert env["stager"].calls == ["new-1"]
    assert [(a["action"], a["target"], a["tenant_id"]) for a in env["audit"]] == [
        ("admin.index.stage", "new-1", TENANT_B)
    ]


async def test_stage_of_an_existing_staged_version_does_not_restage_or_audit(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["staged"] = {"new-1"}
    r = await client.post("/v1/admin/index/versions/new-1/stage", headers=bearer("admin"))
    assert r.status_code == 200 and r.json()["status"] == "staged"
    assert env["stager"].calls == [] and env["audit"] == []


async def test_stage_when_dbadmin_is_down_is_503_without_audit(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["rpc_down"] = True
    r = await client.post("/v1/admin/index/versions/new-1/stage", headers=bearer("admin"))
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert env["audit"] == []


async def test_stage_rejected_by_verify_is_409(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["rejected"] = True
    r = await client.post("/v1/admin/index/versions/new-1/stage", headers=bearer("admin"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert env["audit"] == []


@pytest.mark.parametrize("bad", ["a" * 65, "x y", "semi;colon"])
async def test_stage_validates_the_version_name(
    client: httpx.AsyncClient, env: dict[str, Any], bad: str
) -> None:
    r = await client.post(f"/v1/admin/index/versions/{bad}/stage", headers=bearer("admin"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_failed"
    assert env["stager"].calls == []


async def test_commit_of_a_stale_version_is_rebased_and_audited(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["svc"].stale = 1
    r = await client.post("/v1/admin/index/versions/v2/commit", headers=bearer("admin"))
    assert r.status_code == 200
    assert r.json()["version"] == "v2-r1"
    assert env["stager"].rebases == ["v2"]
    assert env["svc"].versions == ["v2", "v2-r1"]
    row = env["audit"][-1]
    assert (row["action"], row["target"]) == ("admin.index.commit", "v2-r1")
    assert row["detail"] == {"rebased_from": "v2"}


async def test_commit_gives_up_after_three_rebases_with_a_409(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["svc"].stale = 4
    r = await client.post("/v1/admin/index/versions/v2/commit", headers=bearer("admin"))
    assert r.status_code == 409
    assert len(env["stager"].rebases) == 3
    assert env["svc"].versions == ["v2", "v2-r1", "v2-r2", "v2-r3"]
    assert not any(a["action"] == "admin.index.commit" for a in env["audit"])


async def test_rebase_failing_verification_is_a_409(
    client: httpx.AsyncClient, env: dict[str, Any]
) -> None:
    env["svc"].stale = 1
    env["stager"].state["rebase_error"] = VersionRejected("verify_failed")
    r = await client.post("/v1/admin/index/versions/v2/commit", headers=bearer("admin"))
    assert r.status_code == 409
    assert env["stager"].rebases == ["v2"]


async def test_rebase_timeout_maps_to_a_504(client: httpx.AsyncClient, env: dict[str, Any]) -> None:
    env["svc"].stale = 1
    env["stager"].state["rebase_error"] = TimeoutError()
    r = await client.post("/v1/admin/index/versions/v2/commit", headers=bearer("admin"))
    assert r.status_code == UpstreamTimeout.status_code
