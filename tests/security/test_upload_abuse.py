"""Upload abuse: each bad upload is refused with a reason and nothing is stored or indexed."""

import base64
import zlib
from collections.abc import Iterator

import pytest
from test_policy_tables import dsn
from tests.auth_helpers import bearer
from tests.upload_helpers import Env, body, make_env

__all__ = ["dsn"]
pytestmark = pytest.mark.integration


@pytest.fixture
def env(dsn: str) -> Iterator[Env]:  # noqa: F811
    yield from make_env(dsn)


def _pdf_bomb() -> bytes:
    stream = zlib.compress(b"\x00" * (80 * 1024 * 1024), 9)
    head = b"%PDF-1.4\n1 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
    return head + stream + b"\nendstream\nendobj\n"


def _assert_nothing_kept(env: Env) -> None:
    assert env.count("ingest_jobs") == 0 and env.count("raw_objects") == 0
    assert env.count("documents") == 0 and env.count("chunks") == 0 and env.queue._msgs == []


def _post(env: Env, payload: dict[str, object]):  # type: ignore[no-untyped-def]
    return env.client.post("/v1/documents", json=payload, headers=bearer("analyst"))


def test_oversize_upload_is_413(env: Env) -> None:
    big = b"a" * (20 * 1024 * 1024 + 1)
    r = _post(env, body(big))
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"
    _assert_nothing_kept(env)


def test_oversize_base64_is_refused_before_decoding(env: Env) -> None:
    payload = body()
    payload["content_base64"] = "A" * (30 * 1024 * 1024)
    assert _post(env, payload).status_code == 413
    _assert_nothing_kept(env)


@pytest.mark.parametrize("ctype", ["application/x-msdownload", "image/png", "application/zip", ""])
def test_wrong_mime_is_rejected(env: Env, ctype: str) -> None:
    r = _post(env, body(content_type=ctype))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_failed"
    _assert_nothing_kept(env)


@pytest.mark.parametrize(
    ("name", "data", "ctype"),
    [
        ("report.exe", b"MZ plain text pretending", "text/plain"),
        ("report.pdf", b"just text, not a pdf", "application/pdf"),
        ("notes.txt", b"%PDF-1.4 actually a pdf", "text/plain"),
        ("../../etc/passwd.txt", b"hello world text", "text/plain"),
        ("noext", b"hello world text", "text/plain"),
        ("blob.txt", b"abc\x00\x01\x02binary", "text/plain"),
    ],
)
def test_wrong_extension_or_content_is_rejected(
    env: Env, name: str, data: bytes, ctype: str
) -> None:
    r = _post(env, body(data, filename=name, content_type=ctype))
    assert r.status_code == 422, r.text
    _assert_nothing_kept(env)


def test_zip_bomb_like_pdf_is_rejected_with_reason(env: Env) -> None:
    r = _post(env, body(_pdf_bomb(), filename="a.pdf", content_type="application/pdf"))
    assert r.status_code == 422 and "resource_limit" in r.json()["error"]["message"]
    _assert_nothing_kept(env)


def test_invalid_base64_is_422(env: Env) -> None:
    payload = body()
    payload["content_base64"] = "not base64 !!"
    assert _post(env, payload).status_code == 422
    _assert_nothing_kept(env)


def test_rejected_upload_with_idempotency_key_stores_no_key(env: Env) -> None:
    r = env.client.post(
        "/v1/documents",
        json=body(content_type="image/png"),
        headers={**bearer("analyst"), "Idempotency-Key": "abuse-1"},
    )
    assert r.status_code == 422 and env.count("idempotency_keys") == 0


def test_error_never_echoes_content(env: Env) -> None:
    secret = b"SECRET-CONTENT-123 " * 5
    r = _post(env, body(secret, filename="x.bin", content_type="text/plain"))
    assert r.status_code == 422 and "SECRET-CONTENT" not in r.text
    assert base64.b64encode(secret).decode() not in r.text
