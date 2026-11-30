"""S4: prod serves no docs or schema, gates /metrics and trims /v1/config for anonymous callers."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from rag_platform.api.app import create_app
from rag_platform.settings import get_settings
from tests.auth_helpers import bearer

_DOC_PATHS = ("/docs", "/redoc", "/openapi.json")
_KEY = "k" * 48


def _client(monkeypatch: pytest.MonkeyPatch, env: str, **extra: str) -> TestClient:
    monkeypatch.setenv("APP_ENV", env)
    if env == "prod":
        monkeypatch.setenv("JWT_SIGNING_KEY", _KEY)
        monkeypatch.setenv("PROVIDER", "real")
        monkeypatch.setenv("DATABASE_URL", "postgresql://rag:s3cretValue@db/rag")
        monkeypatch.setenv("REDIS_URL", "redis://:s3cretValue@redis/0")
        monkeypatch.setattr("rag_platform.api.app.assert_safe_to_boot", lambda _s: None)
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    return TestClient(create_app(), raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("path", _DOC_PATHS)
def test_prod_serves_no_docs_or_schema(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    assert _client(monkeypatch, "prod").get(path).status_code == 404


@pytest.mark.parametrize("path", _DOC_PATHS)
def test_dev_still_serves_docs_and_schema(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    assert _client(monkeypatch, "local").get(path).status_code == 200


def test_prod_metrics_need_an_admin_or_auditor_token(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(monkeypatch, "prod")
    assert c.get("/metrics").status_code == 404
    assert c.get("/metrics", headers={"Authorization": "Bearer junk"}).status_code == 404
    assert c.get("/metrics", headers=bearer("analyst", "t")).status_code == 404
    for role in ("admin", "auditor"):
        r = c.get("/metrics", headers=bearer(role, "t"))
        assert r.status_code == 200, role


def test_prod_metrics_can_be_opened_by_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(monkeypatch, "prod", METRICS_ENABLED_PUBLIC="true")
    assert c.get("/metrics").status_code == 200


def test_dev_metrics_are_open_and_can_be_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _client(monkeypatch, "local").get("/metrics").status_code == 200
    assert (
        _client(monkeypatch, "local", METRICS_ENABLED_PUBLIC="false").get("/metrics").status_code
        == 404
    )


def test_prod_config_is_trimmed_for_anonymous_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(monkeypatch, "prod")
    body = c.get("/v1/config").json()
    assert body["env"] == "prod" and body["honesty_text"] and body["version"]
    assert body["enabled_chain"] == [] and body["service_links"] == []
    assert body["provider_mode"] == ""
    full = c.get("/v1/config", headers=bearer("viewer", "t")).json()
    assert full["enabled_chain"] and full["provider_mode"] == "real"


def test_dev_config_stays_full_for_anonymous_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _client(monkeypatch, "local").get("/v1/config").json()
    assert body["enabled_chain"] and body["provider_mode"]
