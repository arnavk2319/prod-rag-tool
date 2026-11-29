"""Refuse to boot in prod with the fake provider or default secrets (values never echoed)."""

import os
from collections.abc import Mapping

from rag_platform.settings import Settings


def assert_safe_to_boot(settings: Settings, env: Mapping[str, str] | None = None) -> None:
    """Settings already rejects the default JWT key and DB/Redis placeholder passwords in prod
    and PROVIDER=fake; this adds the seed-password check. Raises on the first problem."""
    if settings.app_env != "prod":
        return
    if settings.provider == "fake":
        raise RuntimeError("provider must not be 'fake' when app_env=prod")
    from rag_platform.auth.users import resolve_seed_password

    resolve_seed_password(os.environ if env is None else env, app_env="prod")
