# Runbook

## Boot refuses in prod: `database_url` or `redis_url` must include a password

The prod boot guard (API, ingest worker, privileged worker, seed CLI) rejects a URL with no password.
Redis holds rate-limit keys, the answer cache and signed admin replies, so it must be authenticated.
The password can be in the userinfo or a `password` query parameter; `passfile` is not supported.

Fix: enable `requirepass` or an ACL user on Redis (use TLS and a `rediss://` URL where the network
is not private), then set `REDIS_URL=rediss://:<password>@host:6380/0`. Same for `DATABASE_URL`.
Never paste the URL into tickets or logs; the error message deliberately omits it.
See also `docs/running.md`.

## MLflow is down or slow

Ingest, commit and rollback never wait for MLflow (ADR-0014). They write the policy row with
`mlflow_synced=false`; the worker's resync timer is the only caller of the registry. During an
outage jobs still reach `succeeded` and the unsynced count in the admin versions view grows. The
MLflow `candidate` and `champion` aliases can lag a commit by up to one `MLFLOW_RESYNC_INTERVAL_S`
(60 s by default), and by up to 8 times that while MLflow is failing (the timer backs off).
Each cycle stops at the first failed call and at `MLFLOW_RESYNC_BUDGET_S` (30 s by default).
When MLflow is back the next cycle registers every pending version in commit order. Check:
`docker compose stop mlflow`, upload documents (jobs succeed), `docker compose start mlflow`,
wait one interval, and `mlflow_synced` turns true.
