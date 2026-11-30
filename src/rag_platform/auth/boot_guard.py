"""Refuse to boot in prod with the fake provider or default secrets (values never echoed)."""

import os
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit

from rag_platform.settings import Settings


def _url_has_password(url: str) -> bool:
    """True when the URL carries a non-empty password (percent-encoding decoded; never logged)."""
    try:
        password = urlsplit(url).password
    except ValueError:
        return False
    return bool(password) and bool(unquote(password or "").strip())


def assert_safe_to_boot(settings: Settings, env: Mapping[str, str] | None = None) -> None:
    """Settings already rejects the default JWT key and DB/Redis placeholder passwords in prod;
    this also refuses a DB or Redis URL with no password
    and PROVIDER=fake; this adds the seed-password and
    privileged-channel key checks. Raises on the first problem."""
    if settings.app_env != "prod":
        return
    if settings.provider == "fake":
        raise RuntimeError("provider must not be 'fake' when app_env=prod")
    for name in ("database_url", "redis_url"):
        if not _url_has_password(getattr(settings, name)):
            raise RuntimeError(
                f"{name} must include a password when app_env=prod "
                "(Redis needs requirepass or an ACL user; use rediss:// for TLS)"
            )
    from rag_platform.auth.users import resolve_seed_password

    e = os.environ if env is None else env
    resolve_seed_password(e, app_env="prod")
    from rag_platform.domain.privileged_ops import hmac_key_problem

    problem = hmac_key_problem(e.get("ADMIN_JOB_HMAC_KEY", ""))
    if problem:
        raise RuntimeError(problem)
