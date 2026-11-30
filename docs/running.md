# Running locally

- `make doctor` then `make up`, then `make migrate` (applies the schema as the owner role `rag_owner` to the local
  Postgres, refuses non-local hosts; the application connects as `rag_svc`); `make urls` lists every service URL. Ports and `BIND_ADDR` come from the
  shell environment or `.env` (the shell wins), the same as Compose.
- Passwords embedded in database URLs (`RAG_OWNER_PASSWORD`, `RAG_SVC_PASSWORD`) must be URL-safe
  (letters, digits, `- . _ ~`). For mlflow you may instead set `MLFLOW_BACKEND_STORE_URI` with an encoded password.
- Grafana runs with anonymous Viewer access for local convenience. That is only safe with the default
  `BIND_ADDR=127.0.0.1`; if you set `BIND_ADDR=0.0.0.0` anyone on the network can view dashboards.
  Also set real passwords and `JWT_SIGNING_KEY` before sharing the stack (the compose defaults are dev-only placeholders).

## One-command demo (clean clone)
`cp .env.example .env && make doctor && make up && make seed && make demo`

- `make up` (it runs `make secrets` first, which writes the gitignored owner-DSN file `.secrets/rag_owner_dsn`) starts the core stack (API, ingest worker, `dbadmin`, Postgres, Redis, MLflow) and prints the URL table
  (`make urls` prints it again). `make up-obs` adds Grafana and Prometheus; `make llm-pull` (or `make up-llm`)
  starts Ollama and pulls the models.
- `make seed` applies the schema, writes the role labels and loads the synthetic corpus (`data/corpus`, active
  documents only, both tenants) into one committed index version. A second run changes nothing.
- `make demo` runs: upload, commit, cited answer, out-of-scope abstain, cross-tenant (no leak), kill switch,
  rollback, one PASS/FAIL line each; non-zero exit on any failure.
- **Mode:** the default is `PROVIDER=fake`: answers are deterministic extracts from retrieved text (fake-extractive),
  with a hash embedder. No real model is called and the demo says so. Real-model generation needs the `llm` profile
  and the models; it was not measured here and no real-model result is claimed.
- Credentials: seeded users `<role>-<tenant>` (`viewer`, `analyst`, `admin`, `auditor`; tenants `bank-a`, `bank-b`) use
  `SEED_USER_PASSWORD` (see docs/auth.md, including its known limits); Grafana's admin password is `GRAFANA_ADMIN_PASSWORD` in `.env`.
- Login brute-force guard (`/v1/auth/login`, per client IP and per username, lockout then `429` with `Retry-After`;
  halved thresholds while Redis is down). Variables and defaults: `LOGIN_MAX_FAILURES_USER=5`,
  `LOGIN_MAX_FAILURES_IP=20`, `LOGIN_FAILURE_WINDOW_S=300`, `LOGIN_LOCKOUT_S=300`.
- `make gate` runs the smoke evals and the threshold check. `make clean-clone-test` (scripts/clean_clone_test.sh)
  clones the repo to a temp dir, runs the sequence above on its own compose project and free ports, curls every URL
  and checks that `make clean` leaves nothing behind. `WITH_OBS=1` and `WITH_LLM=1` extend it; see the script header.
  The web UI is a separate app (`web/`) and is not part of the compose stack.

## Privileged database work (`dbadmin`)
The API and the ingest worker (the services that handle requests and untrusted PDFs) hold no owner credential; only `dbadmin` gets the owner DSN, as a file secret (`DATABASE_ADMIN_URL_FILE=/run/secrets/rag_owner_dsn`). Residual risk, unchanged: the mlflow service command line and the postgres container environment also carry the owner password (mlflow's own database; role creation). `dbadmin` bounds every statement (`ADMIN_STATEMENT_TIMEOUT_MS`, `ADMIN_LOCK_TIMEOUT_MS`) and every handler (`ADMIN_HANDLER_TIMEOUT_S`), so a stuck lock gives a coded 503 instead of a hung service.
The API and the ingest worker ask it over Redis (HMAC-signed with `ADMIN_JOB_HMAC_KEY`, dev default in `compose.yaml`;
set a real key before sharing the stack) to run four fixed operations: gate count, retention, partition creation, audit
verify. If it is down, commit, audit verify and uploads that stage a version answer 503 with `Retry-After`; start it
with `docker compose up -d dbadmin`. `make seed` and `make migrate` run on the operator host with the owner URL built
from `RAG_OWNER_PASSWORD`, outside any container. See docs/decisions/ADR-0010-privileged-db-work-via-worker.md.

## Database connection pool (ADR-0011)

The API and the ingest worker pool their `rag_svc` connections (`DB_POOL_*` variables, defaults: 2 to 10
connections, 2 s acquire timeout). Rules: the app `DATABASE_URL` must log in as `rag_svc` (or the login named
by `DB_POOL_EXPECTED_USER`); the pool refuses any other login at boot, and the owner or admin DSN is never
pooled. `DB_POOL_MAX_SIZE` must be at least 2 (1 is unsupported: nested queries would time out with 503).
Set `DB_POOL_ENABLED=false` to go back to one direct connection per call. Budget:
`DB_POOL_MAX_SIZE x (API processes + workers)` must stay under Postgres `max_connections` minus the
owner, MLflow and migration connections. A pool timeout is a 503 `dependency_unavailable` with `Retry-After`.

## Prod exposure

With `APP_ENV=prod` the interactive docs and the OpenAPI schema are off, anonymous `/v1/config`
returns only env, version and the honesty text, and `/metrics` answers 404 unless the request
carries an admin or auditor bearer token. Prometheus must therefore send such a token, or set
`METRICS_ENABLED_PUBLIC=true` and block `/metrics` at the ingress instead.

| Variable | Default | Meaning |
| -------- | ------- | ------- |
| `METRICS_ENABLED_PUBLIC` | unset (open outside prod, token-only in prod) | `true` serves `/metrics` to anyone, `false` requires an admin or auditor token everywhere |

## Request body cap

The API refuses request bodies over the base64 size of `MAX_UPLOAD_BYTES` plus 64 KiB with 413, by declared `Content-Length` and by counting streamed bytes. Put a reverse proxy in front with the same or a lower body cap and read/idle timeouts: the API cap does not stop a slow-drip sender below the limit.

`MAX_UPLOAD_BYTES` is read at process start: the `content_base64` field limit is fixed at import, so changing it needs a restart.

## Production Redis and database passwords

With `APP_ENV=prod` the API, the ingest worker and the privileged worker's Redis connection refuse to boot when `DATABASE_URL` or `REDIS_URL` has no password.
The password may be in the userinfo (percent-encoded is decoded) or a `password` query parameter; libpq `passfile` is not supported.
The bundled `compose.yaml` Redis has no password and is for local use only. Setup and the fix are in `docs/runbook.md`.
