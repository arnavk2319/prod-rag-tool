# ADR-0010 Privileged database work runs in a dedicated worker, not the API
Status: proposed

## Context
The API container is internet-facing and must connect only as `rag_svc` (RLS applies). Today compose
hands it `DATABASE_ADMIN_URL` (role `rag_owner`) for four things the app role cannot do:
- commit gate `SqlIndexVersionStore.measure`: cross-tenant row counts need an RLS-bypassing connection;
- retention `retain`: `DROP` of a partition needs table ownership;
- `create_chunks_partition` DDL (`SqlIndexWriter`, called while staging a version);
- `sql_audit.verify_chain`: reads every tenant's audit rows.

Those DSNs are `/ragapp` URLs with user `rag_owner` in `compose.yaml`, which the guard test
`tests/integration/test_rls_real_roles.py` (every `/ragapp` DSN uses `rag_svc`) rejects. The guard stays
unchanged. Rollback itself (`IndexVersionService.rollback`) needs no owner: only the alias swap and a
partition-exists check. Nothing in the API calls `retain` today.

## Decision
1. **What moves.** Four allow-listed operations run in a new compose service `dbadmin` (same image,
   `python -m rag_platform.worker.privileged`): `gate.measure(version)`, `index.retain(keep)`,
   `partition.create(version)`, `audit.verify()`. The alias swap, policy transitions, `gate_runs`
   insert and audit appends stay in the API on `rag_svc`. No arbitrary SQL, no generic "run as owner".
   `dbadmin` derives everything it can itself (for `measure` it reads the version's policy and tenant set
   rather than trusting a payload). Neither the API nor the ingest worker (the services that handle requests and untrusted
   PDFs) holds the owner credential; the worker requests `partition.create` over the same channel.
   Residual risk (pre-existing, unchanged here): mlflow's command line carries the owner password for its own
   `mlflow` database, and the postgres container receives it in its environment to create the roles.
2. **Owner credential without tripping the guard.** `compose.yaml` contains no owner DSN literal. `dbadmin`
   gets a compose file secret `rag_owner_dsn` mounted at `/run/secrets/rag_owner_dsn`, and its env has
   only `DATABASE_ADMIN_URL_FILE=/run/secrets/rag_owner_dsn`. The file (gitignored) is written by
   `make secrets` from `RAG_OWNER_PASSWORD`; `make up` depends on it. Production uses the orchestrator's
   secret store the same way. `api`, `worker`, `mlflow` get no such secret and no `DATABASE_ADMIN_URL`.
   Why this and not the alternatives: it keeps the intent (owner secret absent from the API container
   environment, image, `docker inspect`). A separate override file holding the literal owner DSN would
   pass the guard only because the guard scans `compose.yaml`, which is the dodge we are avoiding,
   and it needs `-f` on every command. Plainly: the guard is a text scan of one file, so it cannot prove
   the intent; a compliant option exists (file secret), and a new test (below) enforces the intent.
3. **API contract: synchronous request-reply, no OpenAPI change.** Commit, rollback and `audit:verify`
   keep their signatures. The API pushes a job on stream `admin.jobs` and `BLPOP`s `admin.reply.<job_id>`
   with a bounded wait (`ADMIN_RPC_TIMEOUT_S`, default 20, under the gateway timeout). Redis and the
   consumer group already exist; no new dependency. Async-with-polling is rejected: it changes the
   snapshot contract and the admin UI, and these calls are seconds, not minutes.
   - No live `dbadmin` (heartbeat key `admin.dbadmin.alive`, TTL 15 s, refreshed every 5 s) or Redis
     down: 503 `dependency_unavailable` with `Retry-After: 5`, before enqueueing.
   - Enqueued, no reply in time: 504 `dependency_unavailable` (`UpstreamTimeout`).
   - Worker-side failure returns a coded error (`not_found`, `conflict`, `dependency_unavailable`), never a
     stack trace, mapped to the existing envelope.
4. **Idempotency and audit.** Commit is gate (RPC, read-only) then swap (API). A timeout before the swap
   changed nothing, so a retry is safe and writes a fresh `gate_runs` row, as today. The audit row
   (`admin.index.commit`, `commit_rejected`, `rollback`) is appended by the route exactly once, after the
   reply, in the caller's transaction; the hash chain is untouched. All four ops are idempotent by
   construction (`measure` read-only, `CREATE ... IF NOT EXISTS`, `DROP ... IF EXISTS`, verify read-only), so
   at-least-once redelivery is safe. Late replies expire (TTL 60 s).
5. **Security.**
   - Payload: `{job_id, op, index_version?, keep?, tenant_id, actor, iat, exp, sig}`. No credentials, no
     DSNs, no raw content. `sig` is HMAC-SHA256 (stdlib) over the canonical body with `ADMIN_JOB_HMAC_KEY`
     (env, shared by API and `dbadmin`, in `.env.example`). Replies are signed and bound to `job_id`.
   - Authz: the API checks admin role and tenant (existing `Ctx`) before enqueue. `dbadmin` cannot verify a
     JWT, so it re-checks object state instead: version string matches `^[A-Za-z0-9._-]{1,64}$`; version row
     exists; for `measure` the policy is `indexed`; for `retain` `keep` is within 1..20 and the live version
     and its parent are never dropped; for `partition.create` a staged row exists. Unsigned, expired
     (`exp` is 30 s), or unknown-op jobs are acked and dropped with a log line.
   - Assumption stated: Redis sits on the private compose network and is not trusted for integrity,
     hence the signature. Residual risk: a compromised API holds the HMAC key and can request the four
     ops, not arbitrary SQL. That is the point of the change, not a full isolation guarantee.

## Alternatives
- Keep `admin_dsn` in the API: simplest, but an RCE in the internet-facing process owns the schema
  and bypasses RLS; the guard test fails today.
- Run the owner connection inside the ingest worker only: cheaper (no new service) but that process
  parses attacker-supplied PDFs. Fallback if the extra container is rejected.
- Make `rag_svc` more powerful (BYPASSRLS, partition ownership): contradicts the tenancy design (ADR-0002).
- Async job plus polling: changes contract and UI; more state for no benefit here.
- SECURITY DEFINER SQL functions owned by `rag_owner`: no extra service, but `measure` would need a
  cross-tenant function callable by `rag_svc`, which is a standing RLS bypass inside the DB. Revisit later.

## Consequences (cost, risk, reversibility)
- No migration: no schema, role or grant change. `rag_svc` already does everything else.
- No new dependency. One extra 256 MiB container. Commit gains one Redis round trip (low ms plus
  measure time). No LLM cost.
- New availability coupling: commit, `audit:verify` and staging need `dbadmin` up. Surfaced as 503/504.
  Runbook gains a "dbadmin down" entry.
- Fully reversible: restore the env var and the direct adapter calls.
- `cli/seed_demo.py` and `make seed`/`make migrate` run on the operator host with the owner URL
  from the operator's environment; unchanged, outside the API container.

## Files and tests
- New: `domain/privileged_ops.py` (ops, pydantic payloads, sign/verify), `adapters/redis_privileged_rpc.py`
  (client with liveness and timeout, server loop), `adapters/rpc_index_version_store.py`
  (`measure`/`retain` over RPC, rest delegated to the `rag_svc` store), `worker/privileged.py`,
  `scripts/gen_dev_secrets.sh`.
- Change: `api/admin_deps.py` (drop `admin_dsn()`, build RPC store), `api/routes/admin.py`
  (`verify_audit` via RPC), `worker/wiring.py` (partition creation via RPC), `ingest_settings.py` (stream,
  timeout, key), `compose.yaml` (add `dbadmin`, secret, remove owner env from `api` and `worker`),
  `Makefile`, `.env.example`, `docs/running.md`, `docs/api-contract.md`, `docs/runbook.md`,
  `docs/threat-model.md`.
- Tests: unit (sign/verify/expiry/tamper, client 503 vs 504, allow-list and bounds, error mapping);
  update `tests/api/test_admin.py` (no owner env, RPC override); integration with real Redis and roles
  (gate, retain, partition, verify through `dbadmin`); new `tests/integration/test_api_has_no_owner_credential.py`
  (parses compose: only `dbadmin` has the secret, no `rag_owner` in `api`/`worker` env); chaos row
  (`dbadmin` stopped: 503 + Retry-After; delayed: 504; Redis down: 503); red-team row and threat-model
  row (forged, replayed, expired, unknown-op and path-like version jobs rejected).
  `test_rls_real_roles.py` is untouched and must pass.
- Size: two tickets. (1) RPC core, `measure`/`verify`/`retain`, API and compose wiring, no-owner test: L.
  (2) ingest-worker `partition.create` via RPC, chaos and red-team rows, docs: M.
