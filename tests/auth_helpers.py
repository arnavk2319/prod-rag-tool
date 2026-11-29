"""Token helpers for tests: sign with the app's configured key like the login route does."""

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
