"""JWT HS256 access tokens: 15 minutes, iss/aud/exp/jti, algorithm pinned on decode."""

import time
import uuid
from dataclasses import dataclass

import jwt

from rag_platform.domain.errors import Unauthenticated

ISSUER = "rag-platform"
AUDIENCE = "rag-platform-api"
ALGORITHM = "HS256"
TTL_SECONDS = 900
_REQUIRED = ["exp", "iat", "iss", "aud", "jti", "sub", "tid", "roles"]


@dataclass(frozen=True)
class Principal:
    """The authenticated caller. Labels are not in the token: they are read per request."""

    user_id: str
    tenant_id: str
    roles: frozenset[str]
    jti: str = ""


def issue_token(
    principal: Principal, signing_key: str, *, now: int | None = None, ttl: int = TTL_SECONDS
) -> str:
    iat = int(time.time()) if now is None else now
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": iat,
        "exp": iat + ttl,
        "jti": uuid.uuid4().hex,
        "sub": principal.user_id,
        "tid": principal.tenant_id,
        "roles": sorted(principal.roles),
    }
    return jwt.encode(claims, signing_key, algorithm=ALGORITHM)


def decode_token(token: str, signing_key: str) -> Principal:
    """Any failure (bad signature, alg none/other, wrong aud/iss, expired, missing claim) is 401."""
    try:
        c = jwt.decode(
            token,
            signing_key,
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": _REQUIRED},
        )
        roles = c["roles"]
        if not (isinstance(roles, list) and all(isinstance(r, str) for r in roles)):
            raise Unauthenticated("invalid token")
        sub, tid = c["sub"], c["tid"]
        if not (isinstance(sub, str) and isinstance(tid, str) and sub and tid.strip()):
            raise Unauthenticated("invalid token")
        return Principal(sub, tid, frozenset(roles), str(c["jti"]))
    except jwt.PyJWTError as exc:
        raise Unauthenticated("invalid or expired token") from exc
