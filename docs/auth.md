# Authentication, tenancy and roles

How a route gets the caller, checks the role and reads tenant data. Code: `src/rag_platform/auth/`
(pure logic) and `src/rag_platform/api/security.py` (FastAPI dependencies).

## Login and tokens
`POST /v1/auth/login {username, password}` returns a JWT (HS256, 15 minutes). Claims: `iss`
(`rag-platform`), `aud` (`rag-platform-api`), `iat`, `exp`, `jti`, `sub` (user id), `tid`
(tenant), `roles`. Decode pins the algorithm to HS256 and requires every claim, so a tampered
signature, `alg=none`, another algorithm, a wrong `aud`/`iss` or an expired token is a 401 with
the shared error envelope. Unknown user and wrong password give the same 401. Passwords are
Argon2id. The signing key is `JWT_SIGNING_KEY`.

Seeded users (`users.py`): for each of `bank-a`, `bank-b`: `viewer-<tenant>`, `viewer2-<tenant>`,
`analyst-<tenant>`, `admin-<tenant>`, `auditor-<tenant>`. The password is the value of the
`SEED_USER_PASSWORD` environment variable, the same for all of them. It is not written to `.env.example`. If the
variable is unset and `APP_ENV` is not `prod`, the API (`auth/users.py`) and `scripts/demo.py` fall back to the
public dev-only placeholder `change-me-dev-only`; with `APP_ENV=prod` the app refuses to start unless a real value of
at least 12 characters is set. To choose your own, export it (or add `SEED_USER_PASSWORD=...` to your local `.env`)
before `make up`, and use the same value for `make demo` and for manual logins.
`make seed` writes `role_labels` (run as the owner role: `SEED_DATABASE_URL`).

## Roles and labels
viewer (chat, read documents) < analyst (+ upload) < admin (+ versions, flags, registry,
quarantine, delete); auditor stands alone (read audit, versions, traces). A role also grants the
roles it contains. `rbac.ROUTE_ROLES` maps every authenticated `operation_id` to its roles and is
the single source of truth; `spec()` builds the guard from it, and an operation missing from the
map fails at import (fail closed). `rbac.ROLE_LABELS` is what `make seed` writes to `role_labels`;
a caller's labels are read from that table on each request (not stored in the token).

## Using it in a route
```python
from typing import Annotated
from fastapi import Depends
from rag_platform.api.security import TenantContext, tenant_session


# 1. add the operation to rbac.ROUTE_ROLES; spec("my_op", ...) then enforces the role (401/403)
@router.get("/things/{id}", **spec("my_op", Thing, summary="..."))
async def my_op(id: str, ctx: Annotated[TenantContext, Depends(tenant_session)]) -> Thing:
    # ctx.principal: user_id, tenant_id, roles   ctx.labels: frozenset of ACL labels
    # ctx.conn: transaction as role rag_app, app.tenant_id set (RLS on)
    row = await sql_access.get_thing(ctx.conn, ctx.principal.tenant_id, ctx.principal.user_id, id)
    if row is None:
        raise NotFound("thing not found")  # 404 for missing AND not-yours: never reveal existence
    ...
```
- `get_current_principal`: 401 unless a valid bearer token is present.
- `require_role(*roles)`: 403 unless the principal holds one of the roles; for ad-hoc guards.
- `tenant_session`: one connection and transaction per request; `set_config('app.tenant_id', t,
  true)` is the transaction-local form of `SET LOCAL`, so it cannot outlive the request.
  Commits when the handler returns; call `await ctx.conn.commit()` before returning if the
  response must not be visible before the commit. `bind_tenant(conn, tenant)` does the same on a
  pooled connection already inside a transaction.
- Object-level checks stay in SQL (`adapters/sql_access.py`): filter by tenant AND owner (or
  label subset for documents); RLS is the backstop.

Traces (T-024): a trace belongs to a user through its message's session. `get_trace` and
`list_traces` show a viewer or analyst only their own, and an admin or auditor the tenant's. A
trace's retrieved chunk ids are listed only when the caller's labels allow the chunk, so an auditor
cannot learn which restricted documents a query touched.

## Production boot guard
With `APP_ENV=prod` the app refuses to start (`create_app()` raises) when `PROVIDER=fake`, the
JWT key is the default or shorter than 32 characters, the database or Redis URL carries a dev
placeholder password, or `SEED_USER_PASSWORD` is unset, a default, or shorter than 12
characters. Messages name the setting, never the value.

## Limits (by design, for now)
Users live in the seed config (`InMemoryUserStore`), not a table; the `UserStore` protocol is the
seam for a table-backed store. Tokens are not revocable before expiry (15 minutes) and there is
no refresh token. `POST /v1/auth/login` is rate limited per client IP and per username (see docs/running.md).

## Known limits for the release candidate
Accepted for the release candidate and stated plainly. Each has a mitigation and a follow-up.

- **Seed accounts are the only identity store in prod.** `build_store` (auth/users.py) and
  `get_user_store` (api/security.py) serve 10 in-memory accounts, including an admin in each
  tenant, all sharing one `SEED_USER_PASSWORD`. Mitigation: the boot guard rejects an unset,
  default or short password; set a unique strong value per deployment and rotate it on handover.
  Follow-up: a table-backed `UserStore` with per-user credentials before any real-user launch.
- **No JWT revocation.** A `jti` is issued but there is no revocation list. Mitigation: the 15
  minute TTL bounds exposure. Follow-up: a Redis deny-list keyed by `jti`, plus refresh tokens.
- **RLS is `ENABLE`, not `FORCE`, by design.** The `rag_owner` role reaches data only through
  `dbadmin`; the app connects as `rag_app`, which is `NOBYPASSRLS`. Mitigation: keep the test
  that asserts the app DSN is never the owner role. Follow-up: none planned unless the owner
  role is ever used at runtime, then switch to `FORCE`.
- **Owner DSN file permissions.** The file holding the owner DSN must be mode `0400` or `0600`
  and readable only by the migration operator. Follow-up: add a startup or deploy check.
- **No CORS or security headers in the app.** Set them at the ingress: `Strict-Transport-Security`,
  `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` (or CSP
  `frame-ancestors`), `Referrer-Policy`, `Permissions-Policy`, and an explicit CORS allow-list
  (no wildcard origin with credentials). Follow-up: move into app middleware if there is no ingress.
- **Upload 409 confirms content existence.** "Already uploaded by another user" reveals that
  identical content exists in the caller's own tenant. Impact is low (same tenant only, no
  cross-tenant signal). Follow-up: return the existing document id only if the caller may read it.
- **Dependencies were not scanned in the audit.** Run `uv audit` or `pip-audit` before release
  and record the result in the release notes.
