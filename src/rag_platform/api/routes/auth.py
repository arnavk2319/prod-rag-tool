"""Config, login and identity."""

from importlib.metadata import PackageNotFoundError, version
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from rag_platform.api.limits_deps import Limits
from rag_platform.api.routes._common import spec
from rag_platform.api.schemas import (
    ConfigResponse,
    LoginRequest,
    LoginResponse,
    Me,
    ServiceLink,
)
from rag_platform.api.security import (
    TenantContext,
    get_optional_principal,
    get_user_store,
    tenant_session,
)
from rag_platform.auth.passwords import verify_password
from rag_platform.auth.tokens import TTL_SECONDS, Principal, issue_token
from rag_platform.domain.errors import Unauthenticated
from rag_platform.llm.factory import build_llm_client
from rag_platform.services.system_health import link_for
from rag_platform.settings import get_settings

router = APIRouter(prefix="/v1", tags=["auth"])

LINKED_SERVICES = ("api", "mlflow", "prometheus", "grafana")
HONESTY_TEXT = (
    "Answers come from your documents only, with a citation for every claim. Local open models "
    "can be wrong: each claim is checked against its quote, and the system says it does not "
    "know when evidence is weak."
)


def app_version() -> str:
    try:
        return version("rag-platform")
    except PackageNotFoundError:
        return "0.0.0"


@router.get(
    "/config",
    **spec("get_config", ConfigResponse, summary="Non-sensitive runtime config", auth=False),
)
async def get_config(
    caller: Annotated[Principal | None, Depends(get_optional_principal)],
) -> ConfigResponse:
    # Public and non-sensitive: names, versions, links and text only; never a key, a DSN, a model
    # URL or a password.
    s = get_settings()
    if s.app_env == "prod" and caller is None:
        # Anonymous callers in prod get only what the page footer shows.
        return ConfigResponse(
            env=s.app_env,
            version=app_version(),
            provider_mode="",
            enabled_chain=[],
            honesty_text=HONESTY_TEXT,
            service_links=[],
        )
    chain = [m.name for m in build_llm_client(provider_mode=s.provider).chain.enabled_models()]
    return ConfigResponse(
        env=s.app_env,
        version=app_version(),
        provider_mode=s.provider,
        enabled_chain=chain,
        honesty_text=HONESTY_TEXT,
        service_links=[
            ServiceLink(name=n, url=u)
            for n in LINKED_SERVICES
            if (u := link_for(n, s.public_base_url))
        ],
    )


@router.post(
    "/auth/login", **spec("login", LoginResponse, summary="Exchange credentials", auth=False)
)
async def login(body: LoginRequest, request: Request, limits: Limits) -> LoginResponse:
    # Unauthenticated, so brute force is bounded per client IP and per username (fail closed).
    # The lockout check runs before the user store is read: unknown and known names look alike.
    ip = request.client.host if request.client else "unknown"
    await limits.check_login(ip, body.username)
    user = get_user_store().get_by_username(body.username)
    ok = verify_password(user.password_hash if user else None, body.password)
    if user is None or not ok:
        await limits.record_login_failure(ip, body.username)
        raise Unauthenticated(
            "invalid credentials"
        )  # same answer for unknown user and bad password
    await limits.clear_login_user(ip, body.username)
    token = issue_token(
        Principal(user.user_id, user.tenant_id, user.roles), get_settings().jwt_signing_key
    )
    return LoginResponse(access_token=token, token_type="bearer", expires_in=TTL_SECONDS)  # noqa: S106


@router.get("/me", **spec("get_me", Me, summary="Current user"))
async def get_me(ctx: Annotated[TenantContext, Depends(tenant_session)]) -> Me:
    p = ctx.principal
    return Me(
        user_id=p.user_id,
        tenant_id=p.tenant_id,
        roles=sorted(p.roles),
        labels=sorted(ctx.labels),
    )
