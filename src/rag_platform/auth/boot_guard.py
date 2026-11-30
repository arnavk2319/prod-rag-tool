"""Refuse to boot in prod with the fake provider or default secrets (values never echoed)."""

import os
from collections.abc import Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from rag_platform.settings import Settings


def _url_has_password(url: str) -> bool:
    """True when the URL carries a non-empty password, in the userinfo (percent-decoded) or in a
    `password` query parameter. libpq's `passfile` is deliberately not accepted. Never logged."""
    try:
        parts = urlsplit(url)
        password = parts.password
        query = parse_qs(parts.query, keep_blank_values=True)
    except ValueError:
        return False
    if password and unquote(password).strip():
        return True
    return any(v.strip() for v in query.get("password", []))


def assert_urls_have_passwords(
    settings: Settings, names: tuple[str, ...] = ("database_url", "redis_url")
) -> None:
    """In prod, refuse a DB or Redis URL with no password (the message never echoes the URL)."""
    if settings.app_env != "prod":
        return
    for name in names:
        if not _url_has_password(getattr(settings, name)):
            raise RuntimeError(
                f"{name} must include a password when app_env=prod "
                "(Redis needs requirepass or an ACL user; use rediss:// for TLS)"
            )


def assert_safe_to_boot(settings: Settings, env: Mapping[str, str] | None = None) -> None:
    """Settings already rejects the default JWT key, DB/Redis placeholder passwords and
    PROVIDER=fake in prod; this adds the no-password URL check, the seed-password check and the
    privileged-channel key check. Raises on the first problem."""
    if settings.app_env != "prod":
        return
    if settings.provider == "fake":
        raise RuntimeError("provider must not be 'fake' when app_env=prod")
    assert_urls_have_passwords(settings)
    from rag_platform.auth.users import resolve_seed_password

    e = os.environ if env is None else env
    resolve_seed_password(e, app_env="prod")
    from rag_platform.domain.privileged_ops import hmac_key_problem

    problem = hmac_key_problem(e.get("ADMIN_JOB_HMAC_KEY", ""))
    if problem:
        raise RuntimeError(problem)
