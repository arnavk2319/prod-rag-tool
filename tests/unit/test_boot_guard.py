"""APP_ENV=prod refuses to boot with the fake provider, default passwords or the default JWT key."""

import pytest
from pydantic import ValidationError

from rag_platform.auth.boot_guard import assert_safe_to_boot
from rag_platform.auth.users import DEV_PASSWORD, resolve_seed_password
from rag_platform.settings import Settings

KEY = "k" * 40
DB = "postgresql+psycopg://rag:s3cure-Xy9zQ@db:5432/rag"
REDIS = "rediss://:r3dis-Kp8wLm@cache:6380/0"
GOOD_PW = "a-long-unique-seed-password"


def _s(**kw: str) -> Settings:
    base = {
        "app_env": "prod",
        "provider": "real",
        "jwt_signing_key": KEY,
        "database_url": DB,
        "redis_url": REDIS,
    }
    return Settings(_env_file=None, **{**base, **kw})  # type: ignore[arg-type]


def test_prod_with_everything_set_boots() -> None:
    assert_safe_to_boot(_s(), {"SEED_USER_PASSWORD": GOOD_PW, "ADMIN_JOB_HMAC_KEY": "h" * 32})


def test_prod_fake_provider_refuses() -> None:
    with pytest.raises(ValidationError, match="provider"):
        _s(provider="fake")


def test_prod_default_jwt_key_refuses() -> None:
    with pytest.raises(ValidationError, match="jwt_signing_key"):
        _s(jwt_signing_key="change-me-dev-only")


def test_prod_default_db_password_refuses() -> None:
    with pytest.raises(ValidationError, match="database_url"):
        _s(database_url="postgresql+psycopg://rag:rag@db:5432/rag")


@pytest.mark.parametrize("pw", [None, "", DEV_PASSWORD, "change-me", "password", "short"])
def test_prod_default_or_missing_seed_password_refuses(pw: str | None) -> None:
    env = {} if pw is None else {"SEED_USER_PASSWORD": pw}
    with pytest.raises(RuntimeError, match="SEED_USER_PASSWORD"):
        assert_safe_to_boot(_s(), env)


def test_error_never_echoes_the_password() -> None:
    with pytest.raises(RuntimeError) as exc:
        assert_safe_to_boot(_s(), {"SEED_USER_PASSWORD": "xyz-q1"})
    assert "xyz-q1" not in str(exc.value)


@pytest.mark.parametrize("env", ["local", "ci"])
def test_non_prod_allows_defaults(env: str) -> None:
    s = Settings(_env_file=None, app_env=env)  # type: ignore[arg-type,call-arg]
    assert_safe_to_boot(s, {})
    assert resolve_seed_password({}, app_env=env) == DEV_PASSWORD


def test_create_app_refuses_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    from rag_platform.api.app import create_app
    from rag_platform.settings import get_settings

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("PROVIDER", "real")
    monkeypatch.setenv("JWT_SIGNING_KEY", KEY)
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("REDIS_URL", REDIS)
    monkeypatch.delenv("SEED_USER_PASSWORD", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="SEED_USER_PASSWORD"):
            create_app()
        monkeypatch.setenv("SEED_USER_PASSWORD", GOOD_PW)
        with pytest.raises(RuntimeError, match="ADMIN_JOB_HMAC_KEY"):
            create_app()
        monkeypatch.setenv("ADMIN_JOB_HMAC_KEY", "h" * 32)
        create_app()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


_ENV = {"SEED_USER_PASSWORD": GOOD_PW, "ADMIN_JOB_HMAC_KEY": "h" * 32}


@pytest.mark.parametrize(
    ("field", "url"),
    [
        ("redis_url", "redis://redis:6379/0"),
        ("redis_url", "rediss://cache:6380/0"),
        ("redis_url", "redis://:@redis:6379/0"),
        ("redis_url", "redis://default@redis:6379/0"),
        ("database_url", "postgresql+psycopg://rag@db:5432/rag"),
        ("database_url", "postgresql+psycopg://rag:@db:5432/rag"),
        ("redis_url", "redis://redis:6379/0?password="),
        ("redis_url", "redis://redis:6379/0?passfile=/x/.pgpass"),
    ],
)
def test_prod_url_without_password_refuses_without_echo(field: str, url: str) -> None:
    with pytest.raises(RuntimeError, match=field) as exc:
        assert_safe_to_boot(_s(**{field: url}), _ENV)
    msg = str(exc.value)
    assert url not in msg
    assert url.split("//", 1)[1] not in msg
    assert "cache:6380" not in msg


@pytest.mark.parametrize(
    "url",
    [
        "redis://:p%40ss%2Fw0rd-Zq@redis:6379/0",
        "redis://redis:6379/0?password=Zq-qp-91",
        "rediss://u:Zq-91xKd@cache:6380/1",
    ],
)
def test_prod_redis_url_with_password_boots_and_message_hides_secret(url: str) -> None:
    assert_safe_to_boot(_s(redis_url=url), _ENV)
    with pytest.raises(RuntimeError) as exc:
        assert_safe_to_boot(_s(redis_url=url, database_url="postgresql+psycopg://rag@db/rag"), _ENV)
    msg = str(exc.value)
    assert url not in msg and url.split("//", 1)[1] not in msg
    for secret in ("Zq-91xKd", "Zq-qp-91", "p%40ss%2Fw0rd-Zq", "p@ss/w0rd-Zq", "s3cure-Xy9zQ"):
        assert secret not in msg


def test_dev_urls_without_password_are_unaffected() -> None:
    s = Settings(_env_file=None, redis_url="redis://redis:6379/0")  # type: ignore[arg-type]
    assert_safe_to_boot(s, {})


def test_worker_and_seed_entrypoints_refuse_password_less_urls_in_prod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from rag_platform.cli import seed_demo
    from rag_platform.settings import get_settings
    from rag_platform.worker import __main__ as worker_main
    from rag_platform.worker import privileged

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("PROVIDER", "real")
    monkeypatch.setenv("JWT_SIGNING_KEY", KEY)
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="redis_url"):
            asyncio.run(worker_main._main())
        with pytest.raises(RuntimeError, match="redis_url"):
            asyncio.run(privileged._main())
        with pytest.raises(RuntimeError, match="redis_url"):
            asyncio.run(seed_demo._ingest())
    finally:
        get_settings.cache_clear()
