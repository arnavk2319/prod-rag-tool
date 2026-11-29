"""Privileged database operations: the allow-list, signed request and reply (ADR-0010).

The API never holds the owner credential. It asks the `dbadmin` service to run one of four
fixed operations. Messages carry ids and small numbers only (no DSNs, no document content) and
are signed with HMAC-SHA256 so a forged or tampered job on Redis is dropped. Pure functions.
"""

import hashlib
import hmac
import json
import re
import uuid
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

OP_MEASURE: Final = "gate.measure"
OP_RETAIN: Final = "index.retain"
OP_PARTITION: Final = "partition.create"
OP_VERIFY: Final = "audit.verify"
OPS: Final = frozenset({OP_MEASURE, OP_RETAIN, OP_PARTITION, OP_VERIFY})
NEEDS_VERSION: Final = frozenset({OP_MEASURE, OP_PARTITION})
VERSION_RE: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")  # always applied with fullmatch
DEV_HMAC_KEY: Final = "dev-only-admin-hmac-key"  # compose dev default; refused in prod
MIN_HMAC_KEY_LEN: Final = 32
KEEP_MIN: Final = 1
KEEP_MAX: Final = 20
REQUEST_TTL_S: Final = 30
CLOCK_SKEW_S: Final = 30
ERROR_CODES: Final = frozenset(
    {"not_found", "conflict", "validation_failed", "dependency_unavailable"}
)


MAX_RAW_BYTES: Final = 4096
IdStr = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$")]


class Rejected(Exception):
    """A job that must be dropped. Carries a reason code only (logged, never the payload)."""


class PrivilegedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    t: Literal["req"] = "req"  # domain tag: a signed request is never valid as a reply
    job_id: IdStr
    op: str
    index_version: str | None = None
    keep: int | None = None
    tenant_id: IdStr
    actor: IdStr
    iat: int
    exp: int


class PrivilegedReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    t: Literal["rep"] = "rep"
    job_id: IdStr
    ok: bool
    code: Literal["not_found", "conflict", "validation_failed", "dependency_unavailable"] | None = (
        None
    )
    result: dict[str, Any] | None = None


def hmac_key_problem(key: str) -> str | None:
    """Why a key is unfit for production (never includes the key), or None."""
    if not key:
        return "ADMIN_JOB_HMAC_KEY must be set"
    if key == DEV_HMAC_KEY:
        return "ADMIN_JOB_HMAC_KEY must not be the dev default"
    if len(key) < MIN_HMAC_KEY_LEN:
        return f"ADMIN_JOB_HMAC_KEY must be at least {MIN_HMAC_KEY_LEN} characters"
    return None


def canonical(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(key: str, body: dict[str, Any]) -> str:
    return hmac.new(key.encode(), canonical(body), hashlib.sha256).hexdigest()


def envelope(key: str, body: dict[str, Any]) -> str:
    return json.dumps({"body": body, "sig": sign(key, body)})


def open_envelope(key: str, raw: str) -> dict[str, Any]:
    """Return the body of a correctly signed envelope; raise Rejected otherwise."""
    if len(raw) > MAX_RAW_BYTES:
        raise Rejected("too_large")
    try:
        env = json.loads(raw)
        body, sig = env["body"], env["sig"]
    except (ValueError, KeyError, TypeError) as e:
        raise Rejected("malformed") from e
    if not isinstance(body, dict) or not isinstance(sig, str):
        raise Rejected("malformed")
    if not key or not hmac.compare_digest(sign(key, body), sig):
        raise Rejected("bad_signature")
    return body


def new_request(
    key: str,
    op: str,
    *,
    actor: str,
    tenant_id: str,
    now: int,
    index_version: str | None = None,
    keep: int | None = None,
) -> tuple[PrivilegedRequest, str]:
    req = PrivilegedRequest(
        job_id=uuid.uuid4().hex, op=op, index_version=index_version, keep=keep,
        tenant_id=tenant_id, actor=actor, iat=now, exp=now + REQUEST_TTL_S,
    )  # fmt: skip
    return req, envelope(key, req.model_dump())


def validate_request(key: str, raw: str, *, now: int) -> PrivilegedRequest:
    """Signature, shape, expiry, allow-list, and argument bounds. Raises Rejected."""
    body = open_envelope(key, raw)
    try:
        req = PrivilegedRequest.model_validate(body)
    except ValidationError as e:
        raise Rejected("malformed") from e
    if req.op not in OPS:
        raise Rejected("unknown_op")
    if now > req.exp or req.iat > now + CLOCK_SKEW_S or req.exp - req.iat > REQUEST_TTL_S:
        raise Rejected("expired")
    if req.op in NEEDS_VERSION and not (
        req.index_version and VERSION_RE.fullmatch(req.index_version)
    ):
        raise Rejected("bad_version")
    if req.op == OP_RETAIN and not (req.keep and KEEP_MIN <= req.keep <= KEEP_MAX):
        raise Rejected("bad_keep")
    return req


def reply_envelope(key: str, reply: PrivilegedReply) -> str:
    return envelope(key, reply.model_dump())


def open_reply(key: str, raw: str, job_id: str) -> PrivilegedReply:
    """A reply must be signed and bound to this job; raises Rejected otherwise."""
    body = open_envelope(key, raw)
    try:
        reply = PrivilegedReply.model_validate(body)
    except ValidationError as e:
        raise Rejected("malformed") from e
    if reply.job_id != job_id:
        raise Rejected("wrong_job")
    return reply
