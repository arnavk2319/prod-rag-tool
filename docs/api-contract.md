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
- `POST /auth/login` is unauthenticated but rate limited per client IP and per username: repeated failures lock the IP or the username and answer `429 rate_limited` with `Retry-After` (a 429 for unknown and known usernames alike; a wrong password or unknown user is the same `401`).
- Headers: `Authorization: Bearer` on authenticated routes, `X-Request-ID` accepted and echoed, `Idempotency-Key` (optional) on `create_document`, `create_chat`, `create_message`. `Idempotency-Key` replays for 24 hours on `create_chat`, `create_document` and `create_message`.
- Lists: `limit` (default 50, max 200) and `cursor`; response `{items, next_cursor}`.
- Request body cap: a body over the base64 size of the max upload (`MAX_UPLOAD_BYTES`, default 20 MiB) plus 64 KiB is refused `413 payload_too_large` (`file_too_large`) before it is parsed. A declared `Content-Length` is checked first; a chunked body is counted as it streams. A `content_base64` field over its `maxLength` (the same base64 bound) is also 413, not 422. The error body never echoes request content. Keep a reverse proxy cap at or below the same size.
- `DELETE /v1/chats/{id}` is implemented (owner only, `{id, status: "deleted"}`, 404 for other user, other tenant, unknown and already deleted). `PATCH /v1/chats/{id}` is implemented (owner only, same 404 body as delete; the title is trimmed and must be 1 to 200 characters without control, zero-width, bidi or line-separator characters, else 422 `validation_failed`; renaming to the same title is fine; a chat never renamed shows "New chat"; titles are plain text and must be rendered as text). The admin quarantine, stage and registry routes are implemented.
- `DELETE /v1/documents/{id}` is implemented (admin only, `{id, status: "deleted"}`). It retires the document, removes its raw object and writes an audit row (`admin.document.delete`, id only) in one transaction. 404 for another tenant, no label access, unknown, pending upload and already deleted (one body, no existence oracle); 403 for non-admins. Retrieval stops returning the document at once (a `retired` condition inside the retrieval SQL, by document status and not by index version, so a rollback to an older version still hides it, and a cached answer citing it is a miss). Retained older index versions keep the chunk text until retention drops them ([data-policy.md](data-policy.md)). No schema or status-code change.
- `versions` on a message carries `index_version`, `embedding_model`, `prompt_version` and the optional `policy_hash` (pipeline policy of the serving index version, ADR-0006; absent for versions built before the policy gate).

## Admin API (T-027)

Routes under `/v1/admin`, gated by `rbac.ROUTE_ROLES`: admin for commit, rollback, flags and system
health; admin or auditor for the version list, the audit list and `audit:verify`.

- `GET /v1/admin/audit` items carry an optional `detail` object (default `{}`), additive, so the API version is 1.1.0 (ADR-0012, ADR-0004). Same roles as before (admin or auditor; 403 others, 401 anonymous) and the same tenant RLS, but `detail` is returned only to admin; auditors get entries with `detail: {}` (ADR-0012). It is redacted on read: allow-listed keys only, other keys and secret/PII-looking keys become `"[redacted]"`, PII in strings is masked, strings are cut at 256 chars, depth 2, 2 KB per entry (`_truncated: true` on overflow). The stored row and hash chain are unchanged. Detail is never logged or put in metrics.
- `GET /index/versions` lists versions newest first, with a `policy` summary (change kind and reason,
  embedder, chunker version, status, `policy_hash`, `mlflow_synced`) read from Postgres. `policy` is
  null for versions built before the policy gate. `policy` is an additive optional field.
- `POST /index/versions/{version}/commit` runs the data gate through `IndexVersionService`. A failed
  gate is a 409 (`conflict`) and the alias does not move. The rejection is audited.
  A version staged before another one went live (its parent is no longer live) is not a dead end:
  the route re-stages it on the live version as `<version>-r<n>` (its own documents are embedded
  again, the rest is copied forward), commits that, and returns it; the audit entry names the new
  version and `rebased_from`. At most 3 re-stages per request, then 409. A document whose version
  is not live reports `indexing` in `GET /documents`, never `live`; an upload of identical bytes
  whose version failed the gate is staged again.
- `POST /index/versions/{version}/rollback` points the alias at the live version's parent.
  `{version}` must be that parent, otherwise 409, so a stale console cannot roll back by accident.
- `GET|PUT /flags/{key}`: the only flag is `generation_enabled` (boolean), stored in `control_flags`.
  Unknown key 404, wrong value type 422. The chat path reads it with `sql_flags.generation_enabled`.
- `GET /audit` lists the caller's tenant rows (RLS). `POST /audit:verify` recomputes the whole
  cross-tenant chain in the `dbadmin` service (the API holds no owner credential, ADR-0010; 503 with `Retry-After` when it is down, 504 on no reply) and returns only
  `ok`, `checked` and `first_bad_seq`. CLI: `uv run rag-audit verify` (exit 0 intact, 1 broken, 2 unusable). It reads `DATABASE_ADMIN_URL` (an owner DSN) from the environment, not the `_FILE` secret variable, so it is meant for the operator host; inside the `dbadmin` container use `POST /audit:verify` instead.
- `GET /system/health` returns one entry per service: api, postgres, redis, worker, mlflow,
  prometheus, grafana, ollama. `ServiceStatus` gained `not_started` (additive): the host does not
  resolve, so its compose profile is not up. Links use `PUBLIC_BASE_URL` plus the `*_PORT` env var.
  Details are fixed phrases (no exception text). The worker reports `ok` or `down` from its Redis heartbeat
  (stale or missing reads as `down`).

Audit rows written here carry ids, counts and flag values only (`services/audit_detail.py` refuses
content-bearing keys). Stage and quarantine (ROUTES-B) are real; the contract
is unchanged:
- `POST /v1/admin/index/versions/{version}/stage` (admin): version must fullmatch `[A-Za-z0-9._-]{1,64}`
  (else 422). Declares the policy from the live base, makes the partition through `dbadmin`
  (ADR-0010; 503 when it is down, checked first so nothing is half-created, 504 when it does not
  reply, or when the stage outlives `ADMIN_STAGE_TIMEOUT_S`, default 120 s; no pooled database
  connection is held while it runs), carries rows forward, verifies, returns the `IndexVersion` (`staged`). Idempotent: an
  existing version that is not still `building` is returned as it is with no new audit entry; a
  `building` one is resumed; a failed verify is 409. Audit `admin.index.stage` is written only after
  a successful stage: two concurrent calls on a `building` version can both audit, and a failure after
  state was created leaves no entry (the retry resumes and audits once it succeeds).
- `GET /v1/admin/quarantine` (admin): pending items of the caller's tenant, ordered by id, cursor =
  last item id; `detail` is a fixed phrase per reason code, never document text.
- `POST /v1/admin/quarantine/{id}:release` (admin): re-runs the ingest safety check on the stored
  bytes. Still unsafe: 409, item stays pending (audit `release_refused`). Safe: item `released`,
  ingest job queued again (the worker checks once more before indexing), 200
  `{id, status: released}`; queue down: undone, 503. There is no override flag.
- `POST /v1/admin/quarantine/{id}:delete` (admin; a POST, as in the contract): removes the item and
  its raw object, the job is kept as `rejected`, 200 `{id, status: deleted}`.
  Another tenant's id, an unknown id and an already released or deleted id are the same 404.

Known limits (T-027, for the reviewer and the human):
- Platform scope: versions, the alias, flags and `audit:verify` are global, not per tenant. Any
  tenant's admin can commit, roll back or flip `generation_enabled` for the whole platform, and an
  auditor sees the global `checked` and `first_bad_seq`. This assumes one operator team; a
  platform-admin role is a follow-up.
- Commit and rollback swap the alias in `IndexVersionService`'s own transaction, then the admin
  audit row is written on the request transaction. A failure between the two leaves a committed
  swap with only the policy-level audit row (`policy.commit` / `policy.rollback`, written inside the
  swap transaction). The rollback target check is not atomic with the swap.
- Deferred: audit rows for registry pointer changes (`put_registry_pointers` is implemented, but
  whether it writes an audit row has not been verified here). The chat kill-switch test now exists
  (`tests/api/test_chat_db.py::test_kill_switch_stops_generation`) and `create_message` is implemented.

## Chat, trace, config and chunk API (T-024)

No schema or OpenAPI change: the T-043 snapshot is unchanged (the routes already existed as stubs),
so the UI client and fixtures are unchanged. No new table or column.

- `POST /chats/{id}/messages` runs `GenerationService` (guard, rewrite, retrieve, rerank, generate,
  verify). Answer status is `answered`, `abstained` (weak evidence, no model call) or
  `evidence_only` (the kill switch, below). A fake-extractive fallback is `answered` with
  `served_model: "fake-extractive"`. The response carries the citations (one per claim, with the
  chunk id, parent id and quote span), `versions`, `served_model`, `cache` and `trace_id` (the request id). For `evidence_only` the content is the banner
  plus the top passages and the citations point at them.
- `cache` is `hit` (the stored answer of an identical first question, same tenant, roles, labels,
  index version, prompt and chain version, within `CACHE_TTL_S`, default 300; a new message id and
  trace, and a hit citing a deleted document is a miss), `miss` (the cache was consulted and the
  question answered afresh) or `bypass` (not consulted: `CACHE_TTL_S=0`, a follow-up question,
  evidence-only mode or no live index). Only verified model answers are stored. A fake-extractive
  fallback after the model chain failed is degraded and never stored, so on the default stack with
  `config/models.yaml` (Ollama models first) and no Ollama running every answer is a `miss`. A
  deployment whose chain has no Ollama model (point `LLM_MODELS_CONFIG` at a file listing only
  `fake-extractive`) stores the deterministic extractive answer, and a repeat shows `hit` in the
  response, the trace (`cache`) and `rag_cache_total{layer="answer",result="hit"}`.
- `POST /chats` stores the optional `title` after the same validation as rename (trimmed, 1 to 200
  characters, no control, zero-width or separator characters; 422 otherwise) and replays
  `Idempotency-Key` for 24 hours per tenant and user: the same key and body returns the first chat,
  the same key with another body is 409.
- Input guard rejections use the error envelope: too long is 413 `payload_too_large` (a question over
  `GUARD_MAX_INPUT_CHARS`, default 2000, up to the 8000-character schema limit; above 8000 the request schema
  (`MessageCreate.content` `maxLength`) rejects first with 422 `validation_failed`), empty or
  control characters 422 `validation_failed`. Nothing is stored for a rejected question (the trace
  row still is, with outcome `rejected`).
- Kill switch: the route reads `control_flags.generation_enabled` (Postgres, `sql_flags`) on every
  request and passes `retrieval_only=true` when it is off, so no model is called. It is flipped with
  `PUT /admin/flags/generation_enabled` and takes effect on the next request.
- Chat history is `GET /chats/{id}` (`messages` holds the answers, oldest first, each with its
  trace-derived fields). The ticket also named `GET /chats/{id}/messages`; it is not in the T-043
  snapshot, so it is not added here (a new path needs a contract change and a client regeneration).
  Questions are stored in `chat_messages` (role `user`) but the contract's `Message` has no
  question field yet.
- Traces: `GET /chats/{id}/messages/{mid}/trace` is the chat owner's, or any in the tenant for an
  admin. `GET /traces` and `GET /traces/{trace_id}`: a viewer sees only their own (a trace belongs
  to a user through its message's session), an admin or auditor the tenant's. Everyone else's, and
  other tenants', are 404. `list_traces` and `get_trace` are now open to viewer and auditor (admin
  contains viewer); before this ticket they were admin and auditor only. Paging: `limit` and an
  opaque `cursor` (newest first, keyset on time and stored key); a bad cursor is 422. Traces
  without a message (rejected input, errors) are visible to admin and auditor only.
- Trace detail lists retrieved chunks only when the caller may read them (chunk ACL checked against
  the caller's labels), so an auditor cannot learn which restricted documents a query touched.
  Summaries and details hold ids, numbers and enums; no question or answer text. The detail also
  carries `prompt_version` (null if unrecorded), `tokens_in`, `tokens_out` and `usd` (totals across
  attempts, from the stored trace row).
- `GET /config` is public: environment name, package version, provider mode, enabled model names,
  the honesty text and service links (`PUBLIC_BASE_URL` plus `API_PORT`, `MLFLOW_PORT`,
  `PROMETHEUS_PORT`, `GRAFANA_PORT`). No key, DSN or model URL.
  With `APP_ENV=prod` a caller without a valid token gets only `env`, `version` and
  `honesty_text`; `provider_mode` is `""` and `enabled_chain` and `service_links` are empty. With
  a valid token, or outside prod, the response is full.
- With `APP_ENV=prod`, `/docs`, `/redoc` and `/openapi.json` are not served (404). `GET /metrics`
  is 404 in prod unless the caller holds an admin or auditor token or `METRICS_ENABLED_PUBLIC=true`.
- `GET /documents/{id}/chunks/{chunk_id}`: one statement filters by tenant, the live index version,
  the chunk's ACL and the ACL of the document's latest version; a hidden, other-tenant, wrong-
  document or missing chunk is 404.
- Wiring: `api/chat_deps.py` builds the retriever (hybrid search, `build_embedder`,
  `build_reranker`: fastembed cross-encoder when `EMBEDDING_BACKEND=fastembed`, else the offline
  `LexicalReranker`), the LLM client from `config/models.yaml` (`LLM_MOCK=true` for the mock) and
  the Postgres trace writer. Tests replace `get_generation_service`.
- Added after this ticket: `Idempotency-Key` replay on `create_message`, per-user rate limits and the answer cache.

## Privileged operations (ADR-0010)
Four owner-only steps run in the `dbadmin` service, never in the API: the commit gate's cross-tenant count, version
retention, partition creation (also requested by the ingest worker) and the audit chain check. The API sends a signed
request over Redis and waits up to `ADMIN_RPC_TIMEOUT_S` (default 20 s). No `dbadmin` heartbeat or Redis down: 503
`dependency_unavailable` with `Retry-After: 5`. No reply in time: 504. Routes and schemas are unchanged.

## Readiness probe (`GET /readyz`)
Unauthenticated, unversioned, no tenant data. `200 {"status":"ready"}` when Postgres answers `SELECT 1` with the API's own DSN login
(no `SET ROLE`); otherwise `503 {"status":"not_ready","checks":{"postgres","redis","dbadmin": "ok"|"fail"}}` with `Retry-After: 5`
and nothing else (no hostnames, DSNs, versions or exception text; the error class goes to the log). Decision: only
Postgres fails readiness, plus, in real mode only (fastembed backend), an `embedder` entry in `checks` (`"ok"|"fail"`): when the
models cannot load from the cache the probe answers 503 (fail closed, ADR-0016). Chat then answers 503 `dependency_unavailable`
with `details.flag="retrieval_unavailable"` and `details.reason` `embedder_unavailable` or `embedder_mismatch` (additive, no
version bump). Redis down is a designed degraded mode (answer cache miss, in-process limits, ADR-0003) and
`dbadmin` is needed only by admin writes, which answer 503 themselves (ADR-0010), so pulling the API out of rotation
for either would turn a partial outage into a full one. They are visible in `rag_readiness_checks_total{dependency,result}`.
Bounds: each check times out at 0.8 s (all run concurrently), the result is shared for 2 s across concurrent and repeated
probes, and the route has no rate-limit bucket. `/healthz` stays dependency-free (liveness). Additive change: the 503
response and its `NotReady` schema are new; the OpenAPI snapshot was regenerated with `scripts/contract_update.py`.
Cost note: the API opens a fresh Postgres connection per DB call (no pool), so a cache-hit request still pays a connect;
`/readyz` adds at most 0.5 connections/s however often it is probed, because one real check is shared for 2 s. Measured
hop costs are in `docs/perf/hops.md`.

## Bounded waits and the ingest queue (additive, no version bump)

- `POST /v1/documents` with the ingest queue (Redis) unreachable or timing out answers `503 dependency_unavailable` with
  `Retry-After: 5` (it was a `500 internal_error`). The job row this request queued is marked `failed` (reason
  `queue_unavailable`), so nothing waits in `queued` for a message that was never sent; no document row exists yet (the
  worker creates it). Retrying the same bytes re-queues that same job (same content hash) and publishes it once.
- API database calls are bounded by `DB_STATEMENT_TIMEOUT_MS` (server side, a slow query: `504 dependency_unavailable`) and
  `DB_REQUEST_DEADLINE_S` (client side, one transaction block, which also covers a stalled server that never answers), as
  well as the pool wait `DB_POOL_ACQUIRE_TIMEOUT_S`. A pool wait or deadline timeout answers `503 dependency_unavailable`
  with `Retry-After` instead of hanging. The worker, ingest and owner/admin connections are not bounded.
