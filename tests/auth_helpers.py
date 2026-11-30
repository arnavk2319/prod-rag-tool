"""Token helpers for tests: sign with the app's configured key like the login route does."""

from collections.abc import Iterator, Mapping

from rag_platform.auth.tokens import Principal, issue_token
from rag_platform.settings import get_settings

TENANT_A = "bank-a"
TENANT_B = "bank-b"


def principal(role: str, tenant: str = TENANT_A, name: str | None = None) -> Principal:
    n = name or f"{role}-{tenant}"
    return Principal(f"u-{n}", tenant, frozenset({role}))


def token(role: str, tenant: str = TENANT_A, name: str | None = None) -> str:
    return issue_token(principal(role, tenant, name), get_settings().jwt_signing_key)


def bearer(role: str, tenant: str = TENANT_A, name: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(role, tenant, name)}"}


class LazyBearer(Mapping[str, str]):
    """Header mapping that mints a fresh token on every access (tokens last only 900 s).

    Safe to bind at module level: nothing is signed at import time.
    """

    def __init__(self, role: str, tenant: str = TENANT_A, name: str | None = None) -> None:
        self._args = (role, tenant, name)

    def _headers(self) -> dict[str, str]:
        return bearer(*self._args)

    def __getitem__(self, key: str) -> str:
        return self._headers()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._headers())

    def __len__(self) -> int:
        return 1


def lazy_bearer(role: str, tenant: str = TENANT_A, name: str | None = None) -> LazyBearer:
    return LazyBearer(role, tenant, name)
