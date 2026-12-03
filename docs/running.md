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
  documents only, both tenants) into committed index versions: one version per document (each carries the earlier rows forward) and the alias `live` ends on the last. A second run changes nothing.
- `make demo` runs: upload, commit, cited answer, out-of-scope abstain, cross-tenant (no leak), kill switch,
  rollback, one PASS/FAIL line each; non-zero exit on any failure.
- **Mode:** the default is `PROVIDER=fake`: answers are deterministic extracts from retrieved text (fake-extractive),
  with a hash embedder. No real model is called and the demo says so. Real-model generation needs the `llm` profile
  and the models; it was not measured here and no real-model result is claimed.
  `EMBEDDING_BACKEND=auto` (the default) embeds with `hash-384-v1` in fake mode and with fastembed (bge-small plus the
  cross-encoder reranker) when `PROVIDER=real`; `hash` or `fastembed` forces one (ADR-0016). The models are baked into
  the image (`FASTEMBED_CACHE_PATH=/opt/fastembed`, `HF_HUB_OFFLINE=1`; no volume, so a model bump needs an image rebuild and can never be shadowed by a stale cache); build with
  `--build-arg BAKE_MODELS=0` for a fake-mode-only image (no download at build, `HF_HUB_OFFLINE=0`).
- **Real models on a CPU-only host:** one observed CPU reference decoded at about 4.6 tokens/s
  (docs/e2e/round-4/bugs.md R4-11), so a 300-token answer takes roughly 65 s plus the first model load. `config/models.yaml`
  sets `timeout_s` 180 to 240 and `max_output_tokens` 300 per model to cover that; a GPU or Apple-silicon host is much
  faster. `make up-llm` pulls the models and then sends a warm-up request (`keep_alive` 30m, failure only logged) so the
  first user request does not pay the load. This warm-up and the new timeouts were not run against a live Ollama here.
- **Per-request time budget (`REQUEST_TOTAL_BUDGET_S`, default 150, 0 = off):** the whole model chain for one request
  shares this budget. Each attempt's `timeout_s` is capped by what is left, and no model is started with less than 1 s
  left. When it runs out the answer degrades to the extractive fallback (`fake-extractive`, mode `fallback`, never cached),
  or abstains if that is disabled; the trace records a `budget_exhausted` attempt and reason. The request therefore ends
  within about the budget plus retrieval time (plus the 3 s health probe, which sits outside the cap), not the sum
  of every `timeout_s`; retry backoff is capped by the budget. A cut made by the budget is not counted against the
  model's circuit breaker. When the budget (or a client
  disconnect that cancels the handler) cancels an in-flight call, the HTTP connection is closed, which should make
  Ollama stop generating for it (not verified against a live Ollama). Not possible: a server that does not notice the closed connection keeps decoding, and the
  API does not watch for client disconnects on a plain POST, so a request whose client left runs until it finishes or
  the budget ends. Ollama serves one request at a time by default, so the budget is also what stops abandoned
  requests queueing behind each other.

  | Host class | Chain order | `timeout_s` per model | `REQUEST_TOTAL_BUDGET_S` |
  | --- | --- | --- | --- |
  | CPU-only laptop VM (about 8 GB, about 5 tokens/s) | one small model first (gemma or llama), qwen last or disabled; fake-extractive stays last | 120 to 150 | 150 to 240; one warm call took about 100 s, so the chain is effectively one attempt |
  | GPU, Apple silicon or hosted | qwen, gemma, llama as in `config/models.yaml` | 30 to 60 | 60 to 90 |

  Order and timeouts are set in `config/models.yaml` (`enabled`, `timeout_s`); these figures are guidance from the
  round-4 live check and were not re-measured on a clean warm run.
- Credentials: seeded users `<role>-<tenant>` (`viewer`, `analyst`, `admin`, `auditor`; tenants `bank-a`, `bank-b`) use
  the password in the `SEED_USER_PASSWORD` environment variable. `.env.example` leaves it unset; when unset outside prod the API and
  `scripts/demo.py` use the public dev-only placeholder `change-me-dev-only` (details and the prod rule: docs/auth.md). To set your own, export it
  before `make up` and reuse it for `make demo`; Grafana's admin password is `GRAFANA_ADMIN_PASSWORD` in `.env`.
  It applies only when the Grafana volume is first created; on an existing volume the old password stays. Reset it with
  `docker compose exec grafana grafana cli admin reset-admin-password '<new password>'`, or remove the volume
  (`docker compose --profile obs down` then `docker volume rm ragplatform_grafanadata`; this also drops Grafana's own state).
  `make doctor` reports ports published by this stack as "in use by this stack" and only fails on foreign listeners.
- Login brute-force guard (`/v1/auth/login`, per client IP and per username, lockout then `429` with `Retry-After`;
  halved thresholds while Redis is down). Variables and defaults: `LOGIN_MAX_FAILURES_USER=5`,
  `LOGIN_MAX_FAILURES_IP=20`, `LOGIN_FAILURE_WINDOW_S=300`, `LOGIN_LOCKOUT_S=300`.
- `make gate` runs the smoke evals and the threshold check. `make clean-clone-test` (scripts/clean_clone_test.sh)
  clones the repo to a temp dir, runs the sequence above on its own compose project and free ports, curls every URL
  and checks that `make clean` leaves nothing behind. `WITH_OBS=1` and `WITH_LLM=1` extend it; see the script header.
  The web UI is a separate app (`web/`) and is not part of the compose stack. The api image copies `web/dist` to `/app/web/dist`, but no
  route serves it (`GET /` returns 404 JSON). To run the UI, follow `web/README.md` (`npm ci`, then `npm run dev`; set `VITE_API_BASE_URL` to the API).

## Local gotchas
- **Ports on macOS.** Port 5000 is used by the AirPlay Receiver (System Settings, General, AirDrop & Handoff) and 11434 by a host Ollama.
  `make doctor` fails on a clash; free the port or export an override such as `MLFLOW_PORT=5001` or `OLLAMA_PORT=11435`. Export it in the shell
  (or set it in `.env`) so every later command (`make up`, `make seed`, `make demo`) sees the same value. `GET /v1/config` can still list
  mlflow as `http://localhost:5000` after an override, because `MLFLOW_PORT` is not passed into the api container; use `make urls` for the real URL.
- **Image tag is shared.** `compose.yaml` tags the image `rag-platform:dev` for every checkout, so `make up` in a second checkout retags the image the first one uses.
  Use one checkout at a time, or rebuild in the checkout you want to run.
- **Cold build.** The first `make up` builds the image from scratch and took about 26 minutes in a measured run (1.5 GB image). Later builds reuse the cache.
- **Fake mode model list.** With `PROVIDER=fake`, `GET /v1/config` still lists the configured chain (qwen, gemma, llama, fake-extractive) and traces show
  `breaker_open` attempts for the three real models before `fake-extractive` answers; `rag_llm_requests_total{outcome="breaker_open"}` counts them. No real provider is called in fake mode.
- **`make eval` output.** `EOF marker not found` is printed by the PDF parser while the smoke suite ingests a deliberately malformed sample; the suite result is the final `smoke: N/N cases passed` line.
- **Audit chain check.** `uv run rag-audit verify` needs `DATABASE_ADMIN_URL` set to the owner DSN and exits 2 with a message when it is not (checked from a clone). It does not read `DATABASE_ADMIN_URL_FILE`, so it does not work inside the `dbadmin` container. Run it on the host with the owner DSN
  pointing at the published Postgres port, or call `POST /audit:verify` as an auditor or admin, which runs the check in `dbadmin`.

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
The bundled `compose.yaml` Redis has no password and is for local use only. Setup and the fix are in `docs/runbook.md`. For a prod-mode compose stack see "Production compose" in `docs/runbook.md` and `compose.prod.example.yaml`.

## Moving a deployment to the fastembed embedder (re-index, rollback)

Flipping `PROVIDER=real` (or `EMBEDDING_BACKEND=fastembed`) changes the query embedder, so the index must match it. Until
a matching version is live the chat API answers 503 `dependency_unavailable` with `details.flag=retrieval_unavailable`
and `reason=embedder_mismatch` (it never searches across vector spaces).

1. Start with the models available: the baked image, or a cache warmed with `warm_up_models()` (in
   `rag_platform.adapters.embedders`, needs network once). `/readyz` reports `embedder: ok` after the start-up warm-up.
2. Re-embed the corpus: declare a policy with `change_kind=embedder` (add `reranker` when it changes) and a reason, run a
   full rebuild (copy-forward is not allowed for an embedder change). Ingest is idempotent per document version.
3. The gate runs `verify()` (single embedding model, 384 dims), the data gate, then a linked eval run with no failed
   metric; `commit` swaps the `champion` alias. The old version keeps serving until the commit.
4. Measure: `uv run python -m evals.backend_compare --split gate` (hash vs fastembed on one split) and, when the cross-encoder
   scale needs it, `uv run python -m evals.tune_rerank --backend fastembed --write` (tune split only). Set the tuned
   value as `RERANK_MIN_SCORE` if it differs from the 0.0 default.
5. Rollback: move the policy `committed -> rolled_back` (the alias returns to the previous version) and set
   `EMBEDDING_BACKEND=hash`; no schema change.

## Models, pulls and the model-chain health entry

- **Models file:** the app reads `LLM_MODELS_CONFIG` (path to a `models.yaml`-shaped file; empty means
  `config/models.yaml`). The compose file sets it for `api` and `worker`. An earlier `MODELS_FILE` name was not read
  by the app, so setting it did nothing; it is no longer set. Only `scripts/ollama-pull.sh` still accepts
  `MODELS_FILE` as an alias of `LLM_MODELS_CONFIG`.
- **Pulling models is opt-in.** The `ollama-pull` service is in its own profile, `llm-pull`, so
  `docker compose --profile llm up` starts only the Ollama server and never contacts the Ollama registry. Pull with
  `make llm-pull` (or `make up-llm`, which pulls and then warms up), or
  `docker compose --profile llm --profile llm-pull run --rm ollama-pull`. With the models already in the
  `ollama-models` volume or on a host Ollama, skip the pull.
- **Model-chain state:** `GET /v1/admin/system/health` has a `model_chain` entry: `ok` when the first enabled chat
  model is served and listed by its Ollama server, `down` when the server is unreachable, unhealthy, or lacks that
  model (fixed phrase in `detail`, answers come from the fallback). With no Ollama model configured (fake mode) it is
  `ok`, "extractive answers only". The probe has a short timeout, is cached for 15 seconds and runs only for this
  admin view.
- **`/readyz` ignores the model chain by design.** A chat model outage is a degraded mode (the next model, then the
  extractive answer); it must not take the API out of rotation, so `/readyz` stays 200 and only the System health
  entry shows `down`.
- **Failed ingest:** a job that fails or is rejected after its document row was created retires that row, so no
  `active` document without chunks remains. A re-upload of the same bytes by its uploader reactivates and re-runs it
  (an admin delete still needs an admin to restore).
- **Upload limit:** `MAX_UPLOAD_BYTES` defaults to 20 MiB (`data/README.md` now agrees).
