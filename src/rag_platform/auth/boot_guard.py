"""Refuse to boot in prod with the fake provider or default secrets (values never echoed)."""

import os
from collections.abc import Mapping

from rag_platform.settings import Settings


def assert_safe_to_boot(settings: Settings, env: Mapping[str, str] | None = None) -> None:
    """Settings already rejects the default JWT key and DB/Redis placeholder passwords in prod
    and PROVIDER=fake; this adds the seed-password and
    privileged-channel key checks. Raises on the first problem."""
    if settings.app_env != "prod":
        return
    if settings.provider == "fake":
        raise RuntimeError("provider must not be 'fake' when app_env=prod")
    from rag_platform.auth.users import resolve_seed_password

    e = os.environ if env is None else env
    resolve_seed_password(e, app_env="prod")
    from rag_platform.domain.privileged_ops import hmac_key_problem

    problem = hmac_key_problem(e.get("ADMIN_JOB_HMAC_KEY", ""))
    if problem:
        raise RuntimeError(problem)
