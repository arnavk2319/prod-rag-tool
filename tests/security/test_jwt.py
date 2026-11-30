"""JWT and password handling: every bad token is 401 with the shared error envelope."""

import base64
import json
import time

import jwt
import pytest
from fastapi.testclient import TestClient
from tests.auth_helpers import bearer

from rag_platform.api.app import create_app
from rag_platform.auth import tokens
from rag_platform.auth.passwords import hash_password, verify_password
from rag_platform.auth.tokens import AUDIENCE, ISSUER, Principal, decode_token, issue_token
from rag_platform.domain.errors import Unauthenticated
from rag_platform.settings import get_settings

PATH = "/v1/admin/quarantine"  # admin-only route: auth runs before any DB or handler code
KEY = get_settings().jwt_signing_key


def _client() -> TestClient:
    return TestClient(create_app(), raise_server_exceptions=False)


def _claims(**over: object) -> dict[str, object]:
    now = int(time.time())
    base: dict[str, object] = {
        "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 600, "jti": "j1",
        "sub": "u-admin-bank-a", "tid": "bank-a", "roles": ["admin"],
    }  # fmt: skip
    return {**base, **over}


def _enc(claims: dict[str, object], key: str = KEY, alg: str = "HS256") -> str:
    return jwt.encode(claims, key, algorithm=alg)


def _b64(d: dict[str, object]) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def _alg_none() -> str:
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(_claims())}."


def _tampered() -> str:
    h, p, s = _enc(_claims()).split(".")
    flipped = "A" if s[0] != "A" else "B"
    return f"{h}.{p}.{flipped}{s[1:]}"


def _escalated() -> str:  # valid header and signature of a viewer token, payload swapped to admin
    h, _, s = _enc(_claims(roles=["viewer"])).split(".")
    return f"{h}.{_b64(_claims(roles=['admin']))}.{s}"


BAD = {
    "tampered_signature": _tampered(),
    "payload_swapped": _escalated(),
    "wrong_key": _enc(_claims(), key="another-key-of-sufficient-length-0000"),
    "wrong_aud": _enc(_claims(aud="someone-else")),
    "wrong_iss": _enc(_claims(iss="evil")),
    "expired": _enc(_claims(exp=int(time.time()) - 5)),
    "alg_none": _alg_none(),
    "alg_hs512": _enc(_claims(), alg="HS512"),
    "missing_jti": _enc({k: v for k, v in _claims().items() if k != "jti"}),
    "missing_tid": _enc({k: v for k, v in _claims().items() if k != "tid"}),
    "blank_tid": _enc(_claims(tid=" ")),
    "roles_not_list": _enc(_claims(roles="admin")),
    "garbage": "not.a.jwt",
}


@pytest.mark.parametrize("name", list(BAD))
def test_bad_token_is_401(name: str) -> None:
    r = _client().get(PATH, headers={"Authorization": f"Bearer {BAD[name]}"})
    assert r.status_code == 401, name
    assert r.json()["error"]["code"] == "unauthenticated"
    assert BAD[name] not in r.text


@pytest.mark.parametrize("hdr", [None, "", "Bearer", "Basic abc", "Token abc"])
def test_missing_or_malformed_header_is_401(hdr: str | None) -> None:
    headers = {} if hdr is None else {"Authorization": hdr}
    assert _client().get(PATH, headers=headers).status_code == 401


def test_valid_token_passes_auth() -> None:
    # past auth the route needs a database (blocked here): anything but 401/403 means auth passed
    r = _client().get(PATH, headers=bearer("admin"))
    assert r.status_code not in (401, 403)
    assert r.json()["error"]["code"] not in ("unauthenticated", "forbidden")  # not an auth error


def test_token_claims_and_ttl() -> None:
    t = issue_token(Principal("u1", "bank-a", frozenset({"viewer"})), KEY, now=1_000_000)
    c = jwt.decode(t, KEY, algorithms=["HS256"], audience=AUDIENCE, options={"verify_exp": False})
    assert c["iss"] == ISSUER and c["aud"] == AUDIENCE and c["jti"]
    assert c["exp"] - c["iat"] == 900 == tokens.TTL_SECONDS
    assert jwt.get_unverified_header(t)["alg"] == "HS256"


def test_jti_is_unique_per_token() -> None:
    p = Principal("u1", "bank-a", frozenset({"viewer"}))
    assert decode_token(issue_token(p, KEY), KEY).jti != decode_token(issue_token(p, KEY), KEY).jti


def test_decode_raises_unauthenticated() -> None:
    with pytest.raises(Unauthenticated):
        decode_token(BAD["expired"], KEY)


def test_argon2id_hash_and_verify() -> None:
    h = hash_password("s3cret-pass-phrase")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "s3cret-pass-phrase")
    assert not verify_password(h, "wrong")
    assert not verify_password(None, "anything")
    assert not verify_password("not-a-hash", "anything")


def test_login_bad_credentials_are_401_and_indistinguishable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SEED_USER_PASSWORD", "right-password-123")
    from rag_platform.api.security import get_user_store

    get_user_store.cache_clear()
    c = _client()
    bad_pw = c.post("/v1/auth/login", json={"username": "viewer-bank-a", "password": "nope"})
    no_user = c.post("/v1/auth/login", json={"username": "ghost", "password": "nope"})
    assert bad_pw.status_code == no_user.status_code == 401
    assert bad_pw.json()["error"]["message"] == no_user.json()["error"]["message"]
    ok = c.post(
        "/v1/auth/login", json={"username": "viewer-bank-a", "password": "right-password-123"}
    )
    assert ok.status_code == 200 and ok.json()["expires_in"] == 900
    claims = decode_token(ok.json()["access_token"], KEY)
    assert claims.tenant_id == "bank-a" and claims.roles == {"viewer"}
    get_user_store.cache_clear()
