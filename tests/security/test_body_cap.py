"""Request body cap: oversized bodies are refused 413 before JSON parsing or base64 decoding."""

import base64
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag_platform.api.errors import install_error_handlers
from rag_platform.api.middleware import BodyLimitMiddleware
from rag_platform.api.schemas import DocumentCreate, base64_limit
from rag_platform.ingest_settings import get_ingest_settings

MAX = 1000
CAP = base64_limit(MAX) + 64 * 1024
parsed: list[int] = []


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("MAX_UPLOAD_BYTES", str(MAX))
    get_ingest_settings.cache_clear()
    parsed.clear()
    app = FastAPI()
    install_error_handlers(app)
    app.add_middleware(BodyLimitMiddleware)

    @app.post("/echo")
    async def echo(body: dict[str, str]) -> dict[str, int]:
        parsed.append(len(body))
        return {"n": len(body)}

    yield TestClient(app)
    get_ingest_settings.cache_clear()


def _assert_413(r) -> None:  # type: ignore[no-untyped-def]
    assert r.status_code == 413
    err = r.json()["error"]
    assert err["code"] == "payload_too_large" and err["message"] == "file_too_large"
    assert "AAAA" not in r.text
    assert not parsed  # the route never saw the body


def test_declared_oversize_content_length_is_413_before_parsing(client: TestClient) -> None:
    r = client.post("/echo", content=b'{"a":"' + b"A" * (CAP + 1) + b'"}',
                    headers={"content-type": "application/json"})  # fmt: skip
    _assert_413(r)


def test_streamed_body_without_length_is_capped(client: TestClient) -> None:
    def gen() -> Iterator[bytes]:
        yield b'{"a":"'
        for _ in range(CAP // 4096 + 2):
            yield b"A" * 4096
        yield b'"}'

    _assert_413(client.post("/echo", content=gen(), headers={"content-type": "application/json"}))


def test_normal_body_passes(client: TestClient) -> None:
    r = client.post("/echo", json={"a": "b"})
    assert r.status_code == 200 and r.json() == {"n": 1}


def test_oversized_base64_field_under_the_body_cap_is_413_not_422() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/doc")
    async def doc(body: DocumentCreate) -> dict[str, int]:
        return {"n": len(body.content_base64)}

    c = TestClient(app)
    base = {"title": "t", "filename": "a.txt", "content_type": "text/plain"}
    ok = base64.b64encode(b"x" * 10).decode()
    assert c.post("/doc", json={**base, "content_base64": ok}).status_code == 200
    # the field limit is fixed at import from the max-upload setting (default 20 MiB)
    limit = base64_limit(20 * 1024 * 1024)
    r = c.post("/doc", json={**base, "content_base64": "A" * (limit + 1)})
    assert r.status_code == 413, r.status_code
    assert r.json()["error"]["message"] == "file_too_large" and "AAAA" not in r.text
    r2 = c.post("/doc", json={**base, "title": ""})  # other validation errors stay 422
    assert r2.status_code == 422
