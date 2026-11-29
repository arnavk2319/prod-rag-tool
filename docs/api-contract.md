# API contract

The contract is the OpenAPI 3.1 snapshot `tests/contract/openapi.snapshot.json`. The decision and its rationale are in [ADR-0004](decisions/ADR-0004-api-contract-and-versioning.md).

## Versioning rule

Any contract change (path, method, parameter, header, schema, error code) must land in one PR with all three of:

1. the updated snapshot (`make contract-update`, then review the diff);
2. the regenerated UI client;
3. a note in the ADR (or a superseding ADR).

Additive optional fields stay in `/v1`. Removals or semantic changes need `/v2`. `/healthz`, `/readyz` and `/metrics` are unversioned.

## Checks

- `tests/contract/test_openapi_snapshot.py` diffs the live app against the snapshot, checks coverage against `plan_endpoints.txt`, error envelope use, headers, pagination, and validates every fixture in `tests/contract/fixtures/` (`<operationId>.<status>.json`).
- Schema validation uses a small stdlib validator (`tests/contract/schema_validator.py`); no extra dependency.

## Conventions

- Errors: `{error:{code,message,request_id,details?}}`; `429` carries an integer `Retry-After` header.
- Headers: `Authorization: Bearer` on authenticated routes, `X-Request-ID` accepted and echoed, `Idempotency-Key` (optional) on `create_document`, `create_chat`, `create_message`. Idempotency and `Authorization` are declared in the contract but not yet enforced; stubs answer 501 without credentials.
- Lists: `limit` (default 50, max 200) and `cursor`; response `{items, next_cursor}`.
- Until real handlers exist, routes return `501` with the error envelope (`internal_error`, "not implemented").
- `versions` on a message carries `index_version`, `embedding_model`, `prompt_version` and the optional `policy_hash` (pipeline policy of the serving index version, ADR-0006; absent for versions built before the policy gate).

## Admin API (T-027)

Routes under `/v1/admin`, gated by `rbac.ROUTE_ROLES`: admin for commit, rollback, flags and system
health; admin or auditor for the version list, the audit list and `audit:verify`.

- `GET /index/versions` lists versions newest first, with a `policy` summary (change kind and reason,
  embedder, chunker version, status, `policy_hash`, `mlflow_synced`) read from Postgres. `policy` is
  null for versions built before the policy gate. `policy` is an additive optional field.
- `POST /index/versions/{version}/commit` runs the data gate through `IndexVersionService`. A failed
  gate is a 409 (`conflict`) and the alias does not move. The rejection is audited.
- `POST /index/versions/{version}/rollback` points the alias at the live version's parent.
  `{version}` must be that parent, otherwise 409, so a stale console cannot roll back by accident.
- `GET|PUT /flags/{key}`: the only flag is `generation_enabled` (boolean), stored in `control_flags`.
  Unknown key 404, wrong value type 422. The chat path reads it with `sql_flags.generation_enabled`.
- `GET /audit` lists the caller's tenant rows (RLS). `POST /audit:verify` recomputes the whole
  cross-tenant chain on the owner connection (`DATABASE_ADMIN_URL`; 503 if unset) and returns only
  `ok`, `checked` and `first_bad_seq`. CLI: `uv run rag-audit verify` (exit 0 intact, 1 broken).
- `GET /system/health` returns one entry per service: api, postgres, redis, worker, mlflow,
  prometheus, grafana, ollama. `ServiceStatus` gained `not_started` (additive): the host does not
  resolve, so its compose profile is not up. Links use `PUBLIC_BASE_URL` plus the `*_PORT` env var.
  Details are fixed phrases (no exception text). The worker has no heartbeat yet and reports
  `not_started`.

Audit rows written here carry ids, counts and flag values only (`services/audit_detail.py` refuses
content-bearing keys). Not part of T-027: stage, quarantine and registry pointers stay 501.

Known limits (T-027, for the reviewer and the human):
- Platform scope: versions, the alias, flags and `audit:verify` are global, not per tenant. Any
  tenant's admin can commit, roll back or flip `generation_enabled` for the whole platform, and an
  auditor sees the global `checked` and `first_bad_seq`. This assumes one operator team; a
  platform-admin role is a follow-up.
- Commit and rollback swap the alias in `IndexVersionService`'s own transaction, then the admin
  audit row is written on the request transaction. A failure between the two leaves a committed
  swap with only the policy-level audit row (`policy.commit` / `policy.rollback`, written inside the
  swap transaction). The rollback target check is not atomic with the swap.
- Deferred: the chat kill-switch test (needs T-024, `create_message` is a stub) and audit rows for
  registry pointer changes (`put_registry_pointers` is still 501).
