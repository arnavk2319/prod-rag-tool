"""Unit tests for auth building blocks (no DB): hashing, seed config, rbac mapping, bind_tenant."""

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from rag_platform.api.security import bind_tenant
from rag_platform.auth import rbac
from rag_platform.auth.passwords import hash_password, verify_password
from rag_platform.auth.users import (
    DEV_PASSWORD,
    TENANTS,
    build_store,
    password_is_default,
    resolve_seed_password,
    seed_usernames,
)
from rag_platform.domain.errors import Unauthenticated

AUTH_SRC = Path(__file__).resolve().parents[2] / "src" / "rag_platform" / "auth"


def test_argon2id_salted_and_verifies() -> None:
    h1, h2 = hash_password("correct horse 123"), hash_password("correct horse 123")
    assert h1.startswith("$argon2id$") and h1 != h2
    assert verify_password(h1, "correct horse 123")
    assert not verify_password(h1, "wrong")


@pytest.mark.parametrize("stored", [None, "", "not-a-hash"])
def test_verify_password_rejects_missing_or_malformed_hash(stored: str | None) -> None:
    assert verify_password(stored, "anything") is False


def test_seed_modules_do_not_hardcode_passwords() -> None:
    """Only the documented dev placeholder may appear as a password literal in auth sources."""
    pat = re.compile(r"""(?i)(password|passwd|pwd)\w*\s*=\s*["']([^"']+)["']""")
    allowed = {DEV_PASSWORD, "SEED_USER_PASSWORD", "not-a-real-password"}
    for f in AUTH_SRC.glob("*.py"):
        for m in pat.finditer(f.read_text()):
            assert m.group(2) in allowed, f"{f.name}: literal password {m.group(2)!r}"


def test_seeded_passwords_come_from_env() -> None:
    store = build_store(resolve_seed_password({"SEED_USER_PASSWORD": "env-supplied-pw-1"}))
    user = store.get_by_username("analyst-bank-a")
    assert user is not None
    assert verify_password(user.password_hash, "env-supplied-pw-1")
    assert not verify_password(user.password_hash, DEV_PASSWORD)


def test_seed_users_cover_both_tenants_and_all_roles() -> None:
    rows = seed_usernames()
    assert {t for _, t, _ in rows} == set(TENANTS) == {"bank-a", "bank-b"}
    for t in TENANTS:
        assert {r for _, tt, r in rows if tt == t} == set(rbac.ROLES)
    assert len({u for u, _, _ in rows}) == len(rows)
    store = build_store("some-password-xyz")
    for name, tenant, role in rows:
        u = store.get_by_username(name)
        assert u is not None and u.tenant_id == tenant and u.roles == {role}
    assert store.get_by_username("nobody") is None


@pytest.mark.parametrize("pw", ["", " Password ", "CHANGE-ME", DEV_PASSWORD, "rag", "postgres"])
def test_default_passwords_detected(pw: str) -> None:
    assert password_is_default(pw)


def test_prod_seed_password_boundary() -> None:
    assert resolve_seed_password({"SEED_USER_PASSWORD": "x" * 12}, app_env="prod") == "x" * 12
    with pytest.raises(RuntimeError):
        resolve_seed_password({"SEED_USER_PASSWORD": "x" * 11}, app_env="prod")


def test_role_labels_mapping() -> None:
    assert set(rbac.ROLE_LABELS) == set(rbac.ROLES)
    assert rbac.ROLE_LABELS["viewer"] == ("public",)
    assert set(rbac.ROLE_LABELS["admin"]) > set(rbac.ROLE_LABELS["analyst"])
    assert "restricted-credit" not in rbac.ROLE_LABELS["analyst"]
    assert "restricted-credit" not in rbac.ROLE_LABELS["auditor"]


def test_effective_roles_and_allows() -> None:
    assert rbac.effective_roles({"admin"}) == {"viewer", "analyst", "admin"}
    assert rbac.effective_roles({"auditor"}) == {"auditor"}
    assert rbac.effective_roles({"bogus"}) == frozenset()
    assert rbac.allows({"admin"}, ("viewer",))
    assert not rbac.allows({"auditor"}, ("viewer",))
    assert not rbac.allows({"viewer"}, ("analyst",))
    assert not rbac.allows(set(), ("viewer",))


class _Conn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))


def test_bind_tenant_uses_transaction_local_setting() -> None:
    conn = _Conn()
    asyncio.run(bind_tenant(conn, "bank-a"))  # type: ignore[arg-type]
    sql, params = conn.calls[0]
    assert "app.tenant_id" in sql and params == ("bank-a",)
    assert re.search(r"set_config\(.*,\s*true\)|SET LOCAL", sql, re.I)


@pytest.mark.parametrize("tenant", ["", "   "])
def test_bind_tenant_rejects_blank(tenant: str) -> None:
    conn = _Conn()
    with pytest.raises(Unauthenticated):
        asyncio.run(bind_tenant(conn, tenant))  # type: ignore[arg-type]
    assert conn.calls == []
