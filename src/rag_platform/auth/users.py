"""Seeded users (two tenants) and the user store port. Passwords come from env, never source."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from rag_platform.auth.passwords import hash_password
from rag_platform.auth.rbac import ADMIN, ANALYST, AUDITOR, VIEWER

TENANTS = ("bank-a", "bank-b")
PASSWORD_ENV = "SEED_USER_PASSWORD"  # noqa: S105 (name of an env var, not a secret)
# Placeholder accepted only outside prod (same style as the other dev placeholders in .env.example).
DEV_PASSWORD = "change-me-dev-only"  # noqa: S105
_DEV_PASSWORDS = frozenset({DEV_PASSWORD, "change-me", "password", "rag", "postgres", ""})
_MIN_PROD_LEN = 12

# (username prefix, role). viewer2 exists so tests can compare two users of one role and tenant.
_SEED_SHAPE = ((VIEWER, VIEWER), ("viewer2", VIEWER), (ANALYST, ANALYST), (ADMIN, ADMIN),
               (AUDITOR, AUDITOR))  # fmt: skip


@dataclass(frozen=True)
class User:
    user_id: str
    tenant_id: str
    username: str
    roles: frozenset[str]
    password_hash: str


class UserStore(Protocol):
    def get_by_username(self, username: str) -> User | None: ...


class InMemoryUserStore:
    """Users defined by the seed config. Swap for a table-backed store without touching routes."""

    def __init__(self, users: list[User]) -> None:
        self._by_name = {u.username: u for u in users}

    def get_by_username(self, username: str) -> User | None:
        return self._by_name.get(username)


def seed_usernames() -> list[tuple[str, str, str]]:
    """(username, tenant_id, role) for every seeded user, e.g. ('analyst-bank-a','bank-a',...)."""
    return [(f"{p}-{t}", t, role) for t in TENANTS for p, role in _SEED_SHAPE]


def password_is_default(password: str) -> bool:
    return password.strip().lower() in _DEV_PASSWORDS


def resolve_seed_password(env: Mapping[str, str] | None = None, *, app_env: str = "local") -> str:
    """The seed password from env. Prod needs an explicit, non-default one (never echoed)."""
    e = os.environ if env is None else env
    value = e.get(PASSWORD_ENV)
    if app_env == "prod":
        if not value:
            raise RuntimeError(f"{PASSWORD_ENV} must be set when app_env=prod")
        if password_is_default(value) or len(value) < _MIN_PROD_LEN:
            raise RuntimeError(
                f"{PASSWORD_ENV} must not be a default or short password when app_env=prod"
            )
        return value
    return value or DEV_PASSWORD


def build_store(password: str) -> InMemoryUserStore:
    pw_hash = hash_password(password)  # one salted hash shared by the seeded accounts
    return InMemoryUserStore(
        [
            User(f"u-{name}", tenant, name, frozenset({role}), pw_hash)
            for name, tenant, role in seed_usernames()
        ]
    )
