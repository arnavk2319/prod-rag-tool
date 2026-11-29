"""T-024 `GET /v1/config` and the auth gate on the new routes. No database needed."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rag_platform.api.app import create_app
from rag_platform.settings import get_settings
from tests.auth_helpers import TENANT_A, bearer


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://rag.example.test")
    monkeypatch.setenv("GRAFANA_PORT", "3999")
    get_settings.cache_clear()
    yield TestClient(create_app(), raise_server_exceptions=False)  # type: ignore[misc]
    get_settings.cache_clear()


def test_config_is_public_and_non_sensitive(client: TestClient) -> None:
    r = client.get("/v1/config")
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    assert set(body) == {
        "env", "version", "provider_mode", "enabled_chain", "honesty_text", "service_links",
    }  # fmt: skip
    assert body["provider_mode"] == get_settings().provider and body["enabled_chain"]
    links = {x["name"]: x["url"] for x in body["service_links"]}
    assert links["grafana"] == "https://rag.example.test:3999"
    text = json.dumps(body).lower()
    s = get_settings()
    for secret in (s.jwt_signing_key, "password", "postgresql", "redis://", "api_key", "secret"):
        assert secret.lower() not in text
    assert "localhost:11434" not in text  # model server URLs stay out


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/traces"),
        ("GET", "/v1/traces/abc12345"),
        ("GET", "/v1/documents/d/chunks/c"),
        ("POST", "/v1/chats/c1/messages"),
        ("GET", "/v1/chats/c1/messages/m1/trace"),
    ],
)
def test_new_routes_require_a_token(client: TestClient, method: str, path: str) -> None:
    r = client.request(method, path, json={"content": "q"} if method == "POST" else None)
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


def test_auditor_cannot_chat(client: TestClient) -> None:
    r = client.post(
        "/v1/chats/c1/messages", json={"content": "q"}, headers=bearer("auditor", TENANT_A)
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
