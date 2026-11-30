# Layer 1: install (README quick start)

Followed the README quick start in a fresh clone of `dev` at `034ff0439a30` (see [README.md](README.md)). Compose
project `e2er3`. No product code was edited.

Deviation from the quick start: `cp .env.example .env` was not run in this session (the command was refused by the
session's file permissions), so every setting came from compose defaults plus three exported variables
(`COMPOSE_PROJECT_NAME=e2er3 MLFLOW_PORT=15001 OLLAMA_PORT=21434`). The README says ports can come from the shell,
and that is how rounds 1 and 2 overrode them too. It also means the `.env` interaction in round 2 bug R2-9 was not
exercised this round.

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Doctor, default ports | `make doctor` | 1 | 2 s | FAIL on this Mac (5000 AirPlay, 11434 host Ollama), hint printed for both |
| Doctor, override | `make doctor` with the three exports | 0 | 2 s | `doctor: all checks passed` |
| Up, first run | `make up` | 2 | 1923 s (32 min) | Images built and 6 containers started, but `make up` ended with `container e2er3-api-1 is unhealthy`; see below |
| Up, second run | `make up` | 1 | 1007 s (16.8 min) | Rebuilt the image again (about 7 min of image export) and again ended `container e2er3-api-1 is unhealthy`; both containers were healthy a few minutes later |
| Seed | `make seed` | 0 | 229 s | `ingested 18/18 documents ... 10 seeded users` (4 `mlflow register failed: TimeoutError` lines) |
| Demo | `make demo` | 0 | 51 s | PASS 7/7 |
| Health | `GET /healthz`, `/readyz` | | 357 ms, 661 ms | 200 `{"status":"ok"}`, 200 `{"status":"ready"}` |

## What happened to `make up`

`make up` runs `docker compose up -d --build --wait`. Both times the build finished (the cold part of the cache was
reused from earlier rounds; exporting the 1.5 GB image alone took 423 s) and `--wait` then gave up before every
service was healthy, because the host was heavily loaded (load average 9 to 18, Docker healthchecks logged
`Health check exceeded timeout (3s)` and `timed out starting health check`):

```
first run:   mlflow started 16:52, printed "Creating initial MLflow database tables" at 16:56, listening 16:58:20
             healthcheck budget is start_period 30 s + 10 retries x 10 s, so `--wait` failed at about 16:54
second run:  api container "unhealthy" while its own log showed /healthz 200; healthy again 2 minutes later
```

Final state after waiting: `docker ps` showed api, dbadmin, mlflow, postgres, redis, worker all `Up (healthy)`.
A new user on a busy machine sees a non-zero exit and an error from the one command the README says to run first.
Logged as R3-1 in [bugs.md](bugs.md). A first `GET /readyz` after the second recreate also answered 503
`{"postgres":"fail","redis":"fail"}` once and 200 on the next three calls (R3-7).

## Logs after seed, demo and every layer

| Source | Round 1 | Round 2 | Round 3 |
| --- | --- | --- | --- |
| worker `ingest_worker_error` | 69 (idle) | 0 | 1 (a `TimeoutError` during the first make up wait, load) |
| worker `mlflow register failed` | not counted | 17 | 2 (both `TimeoutError`) |
| seed (host) `mlflow register failed` | 36 | 36 | 4 (all `TimeoutError`) |
| postgres `duplicate key` | 52 | 2 | 2 (`registered_model_alias_pk`, same millisecond, api and worker setting the alias) |
| mlflow container errors | 0 | 0 | 0 |
| api warnings | rewrite_failed 29 | rewrite_failed 31 | 3 `redis_unavailable` (`TimeoutError`, at the moment of the failed ingest in layer 3); `rewrite_failed` did not appear in this run's warnings |

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| Doctor hint for the macOS clash | present | present |
| `make up` | 1128 s, exit 0 | 1923 s exit 2 and 1007 s exit 1 (host load; services healthy later) |
| `make seed` | 62 s | 229 s (the mirror now really registers 20 versions, each waits on MLflow, and the host was busier) |
| `make demo` | 27 s | 51 s |
| MLflow register failures at seed | 36 of 36 | 4 of 20, all timeouts |
| Image tag shared by every checkout | yes, documented | same |
