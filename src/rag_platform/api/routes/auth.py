"""Config, login and identity."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.api.routes._common import not_implemented, spec
from rag_platform.api.schemas import ConfigResponse, LoginRequest, LoginResponse, Me
from rag_platform.api.security import TenantContext, get_user_store, tenant_session
from rag_platform.auth.passwords import verify_password
from rag_platform.auth.tokens import TTL_SECONDS, Principal, issue_token
from rag_platform.domain.errors import Unauthenticated
from rag_platform.settings import get_settings

router = APIRouter(prefix="/v1", tags=["auth"])


@router.get(
    "/config",
    **spec("get_config", ConfigResponse, summary="Non-sensitive runtime config", auth=False),
)
async def get_config(request: Request) -> JSONResponse:
    return not_implemented(request)


@router.post(
    "/auth/login", **spec("login", LoginResponse, summary="Exchange credentials", auth=False)
)
async def login(body: LoginRequest) -> LoginResponse:
    user = get_user_store().get_by_username(body.username)
    ok = verify_password(user.password_hash if user else None, body.password)
    if user is None or not ok:
        raise Unauthenticated(
            "invalid credentials"
        )  # same answer for unknown user and bad password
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
