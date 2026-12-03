# Runbook

## Boot refuses in prod: `database_url` or `redis_url` must include a password

The prod boot guard (API, ingest worker, privileged worker, seed CLI) rejects a URL with no password.
Redis holds rate-limit keys, the answer cache and signed admin replies, so it must be authenticated.
The password can be in the userinfo or a `password` query parameter; `passfile` is not supported.

Fix: enable `requirepass` or an ACL user on Redis (use TLS and a `rediss://` URL where the network
is not private), then set `REDIS_URL=rediss://:<password>@host:6380/0`. Same for `DATABASE_URL`.
Never paste the URL into tickets or logs; the error message deliberately omits it.
See also `docs/running.md`.

## Real-model answers are slow or degraded

On a CPU-only host the model chain shares a per-request budget (`REQUEST_TOTAL_BUDGET_S`); when it runs out the
answer falls back to the extractive degraded mode. See the per-request budget notes in [`running.md`](running.md).

## MLflow is down or slow

Ingest, commit and rollback never wait for MLflow (ADR-0014). They write the policy row with
`mlflow_synced=false`; the worker's resync timer is the only caller of the registry. During an
outage jobs still reach `succeeded` and the unsynced count in the admin versions view grows. The
MLflow `candidate` and `champion` aliases can lag a commit by up to one `MLFLOW_RESYNC_INTERVAL_S`
(60 s by default), and by up to 8 times that while MLflow is failing (the timer backs off). While backing off the
worker probes MLflow once per interval; when the probe passes it resets the delay and syncs at
once, so catch-up starts within one interval of MLflow returning.
Each cycle stops at the first failed call and at `MLFLOW_RESYNC_BUDGET_S` (30 s by default).
When MLflow is back the next cycle registers every pending version in commit order. Check:
`docker compose stop mlflow`, upload documents (jobs succeed), `docker compose start mlflow`,
wait one interval, and `mlflow_synced` turns true.

## Production compose

The stock `compose.yaml` is for local use: Redis has no password and no service receives
`SEED_USER_PASSWORD`, so with `APP_ENV=prod` the boot guard refuses to start (by design). To run the
same stack in prod mode, layer [`compose.prod.example.yaml`](../compose.prod.example.yaml) on top:

```
APP_ENV=prod PROVIDER=real docker compose -f compose.yaml -f compose.prod.example.yaml up -d
```

Three variables are required (compose fails with a clear message if one is missing):

| Variable | Used for |
| --- | --- |
| `REDIS_PASSWORD` | Redis `--requirepass` and the password in `REDIS_URL` (URL-safe characters only) |
| `SEED_USER_PASSWORD` | password for the seeded users; prod refuses to boot without one |
| `REDIS_URL` | built by the override from `REDIS_PASSWORD`; do not set it yourself |

Also set a strong `JWT_SIGNING_KEY` and `ADMIN_JOB_HMAC_KEY` (32+ characters) and non-default
`POSTGRES_PASSWORD`, `RAG_OWNER_PASSWORD`, `RAG_SVC_PASSWORD`; the compose defaults are dev placeholders
that the guard does not detect. Check the result with `docker compose -f compose.yaml -f
compose.prod.example.yaml config` and wait for `api` to report `healthy`. Without the override the guard
still fails closed. This file is an example: for a real deployment use your orchestrator's secret store.

## Running the database tests locally

`make test-db` runs the suite (or `make test-db ARGS="tests/integration -k redis"`) against a local
Postgres you provide through `TEST_DATABASE_URL` (the tests reset the `public` schema, so the script
refuses a non-local host) and a throwaway Redis it starts itself:

- the container is named `t-redis-<pid>-<random>`, published on a random `127.0.0.1` port, and
  `TEST_REDIS_URL` is set for the run;
- it is removed when the run ends (also on Ctrl-C); only that container is touched;
- the Redis tests and `test_privileged_roundtrip` therefore run instead of skipping. The MLflow
  contract tests run when `MLFLOW_CONTRACT_URI` is set in your shell;
- if a run was killed hard, list leftovers with `docker ps -a --filter name=t-redis-` and remove them
  by name.

Run one pytest process per database at a time. The chat retention and backfill jobs are also
tested as a non-superuser owner (`-k chat_jobs_real_role`); that test fails if
`FORCE ROW LEVEL SECURITY` is turned on for the chat tables, because the jobs rely on the owner
being exempt from RLS.

## Real mode: `/readyz` shows `embedder: fail` or chat answers `retrieval_unavailable`

Symptoms: `/readyz` is 503 with `"embedder": "fail"`; ingest jobs fail without writing chunks; `POST /v1/chat` returns 503
`dependency_unavailable` with `details.flag=retrieval_unavailable` and `reason` `embedder_unavailable` or `embedder_mismatch`.

- `embedder_unavailable`: the fastembed models are not in `FASTEMBED_CACHE_PATH` and the host is offline (`HF_HUB_OFFLINE=1`
  in the image). The service fails closed on purpose: falling back to hash would embed queries in another space than a
  fastembed index. Fix: use an image built with `BAKE_MODELS=1` (default; rebuild it after a model change), or for a custom
  cache point `FASTEMBED_CACHE_PATH` at a directory filled once with network access (`warm_up_models()`), then restart.
- `embedder_mismatch`: the live index version was built with another embedder than the one this process resolves. Re-index
  (docs/running.md, "Moving a deployment") or set `EMBEDDING_BACKEND` to the embedder recorded in the live policy.
- Offline hash on purpose (air-gapped, no models): set `EMBEDDING_BACKEND=hash` explicitly, re-index with it, and accept
  lexical-only retrieval. It is a visible choice recorded in the policy, never a silent fallback.

## Upload answers 503, or API calls answer 503/504 while Postgres is slow

- `POST /v1/documents` answers `503 dependency_unavailable` with `Retry-After: 5`: Redis (the ingest queue) is down or
  timing out. The job was marked `failed` (`queue_unavailable`), nothing is stuck in `queued`. Restore Redis, then clients
  retry the same upload; it re-queues the same job once. Check `/readyz` and the Redis logs first.
- Any route answers `503` with `Retry-After` after about `DB_REQUEST_DEADLINE_S` (default 15 s) or `DB_POOL_ACQUIRE_TIMEOUT_S`
  (2 s): Postgres is stalled or the pool is exhausted (`rag_db_pool_timeouts_total`). `504` is a statement that ran past
  `DB_STATEMENT_TIMEOUT_MS` (default 10 s). Look for a paused or overloaded database, locks and long queries. A client deadline answers 503 because the database did not respond at all (dependency unresponsive), while a
  statement cancelled by Postgres answers 504 because the query itself ran too long. Raise the
  limits only after finding the cause. The worker and migrations are not bounded.

## Worker heartbeat

The ingest worker writes `rag:worker:heartbeat` (worker id and a unix timestamp) every
`WORKER_HEARTBEAT_INTERVAL_S`, from a task on its own event loop, so a job that runs longer than
`WORKER_HEARTBEAT_STALE_S` still reads as `ok` in the system health view. A dead process or a
blocked event loop stops the beats and the worker reads as `down` once the heartbeat is older than
`WORKER_HEARTBEAT_STALE_S`. Trade-off: a job stuck on an `await` while the loop keeps turning keeps
beating; watch ingest job age for that case. The heartbeat Redis client is closed on shutdown.

## Redis restarted: ingest jobs stay `queued`

The compose Redis runs without persistence, so a restart drops the ingest stream and its consumer
group. The worker handles this itself: on `NOGROUP` (or after a lost connection) it recreates the
group with `MKSTREAM` and keeps consuming, with backoff of 1 s doubling to 30 s while Redis is
unreachable. The log line is `ingest_worker_error` with `error_type` and `error_code` (the leading
Redis code such as `NOGROUP`, never the message), then `ingest_group_recreated`. No worker restart
is needed.

Limit: messages that were in the stream at the moment of the restart are lost, and the job row in
Postgres does not hold the file name or ACL labels needed to rebuild them. Jobs left `queued` after
a restart are recovered by re-uploading the same file (same bytes, same job id, no duplicate
document or chunk).

Option for human review: persistence for the compose Redis (`--appendonly yes` plus a named volume)
would keep the stream across restarts. It is a deployment design choice and is not enabled here.
