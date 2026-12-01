# 1. `APP_ENV=prod` boot (T-054 item 1)

Result: PASS, with two findings (R4-1, R4-2).

Method: the image `rag-platform:dev` was built from this worktree (`docker compose build api`). Boot guards were
exercised with `docker run --rm -e ... rag-platform:dev python -c "import rag_platform.api.app"` (the app and its
settings are built at import). The baseline env was `APP_ENV=prod PROVIDER=real`, a 40-char random
`JWT_SIGNING_KEY`, a 40-char `ADMIN_JOB_HMAC_KEY`, a 40-char `SEED_USER_PASSWORD`, and DB and Redis URLs with random
passwords. Secrets were generated into a scratchpad env file, never printed (the harness redacted them in output).
Each row below changes exactly one variable from the baseline.

| Case (one variable changed) | Result | Message (value never echoed) |
| --- | --- | --- |
| baseline, all strong | BOOT_OK | none |
| `JWT_SIGNING_KEY=change-me-dev-only` | refused | `jwt_signing_key must not be the dev default when app_env=prod` |
| `JWT_SIGNING_KEY=short` | refused | `jwt_signing_key must be at least 32 characters when app_env=prod` |
| `JWT_SIGNING_KEY` empty | refused | same as the dev default |
| `PROVIDER=fake` | refused | `provider must not be 'fake' when app_env=prod` |
| `ADMIN_JOB_HMAC_KEY=dev-only-admin-hmac-key` | refused | `ADMIN_JOB_HMAC_KEY must not be the dev default` |
| `ADMIN_JOB_HMAC_KEY` empty | refused | `ADMIN_JOB_HMAC_KEY must be set` |
| `SEED_USER_PASSWORD` empty | refused | `SEED_USER_PASSWORD must be set when app_env=prod` |
| `DATABASE_URL` with no password | refused | `database_url must include a password when app_env=prod ...` |
| `REDIS_URL` with no password | refused | `redis_url must include a password when app_env=prod ...` |
| `DATABASE_URL` password `dev-only-svc-password` (the compose default) | BOOT_OK | none: see R4-1 |

Raw output of the loop is in the commands above; the exit is a Python traceback ending in the message shown.

## Compose with `APP_ENV=prod`

Command (strong secrets for JWT, HMAC and the three Postgres passwords exported; no override file):

```
APP_ENV=prod PROVIDER=real docker compose up -d --no-build postgres redis api
docker compose ps  ->  api Restarting (1) ...
api-1 | RuntimeError: redis_url must include a password when app_env=prod (Redis needs requirepass ...)
```

`compose.yaml` hard-codes `REDIS_URL: redis://redis:6379/0`, runs Redis without `requirepass`, and does not pass
`SEED_USER_PASSWORD` into any service, so the stock compose file can never boot in prod. The guard fails closed, as
designed, but there is no documented prod compose path (R4-2; `docs/running.md` says only that prod refuses a
URL without a password).

With a scratchpad override file (Redis `--requirepass`, `REDIS_URL` with the password, `SEED_USER_PASSWORD`
passed to api, worker, dbadmin) the stack came up:

```
api Up 40 seconds (healthy)   dbadmin Up (healthy)   worker Up (healthy)   postgres (healthy)   redis (healthy)
```

## Surface in prod (anonymous unless noted, port 18000)

| Request | Status |
| --- | --- |
| `GET /healthz`, `GET /readyz` | 200, `{"status":"ready"}` |
| `GET /docs`, `/redoc`, `/openapi.json` | 404 |
| `GET /metrics` anonymous | 404 |
| `GET /metrics` as viewer-bank-a | 404 |
| `GET /metrics` as admin-bank-a | 200 |
| `POST /v1/auth/login` admin-bank-a with the dev default password | 401 `invalid credentials` |
| `POST /v1/auth/login` with the configured seed password | 200, bearer token |
| `GET /v1/config` | 200, `{"env":"prod","provider_mode":"","enabled_chain":[],"service_links":[],...}`: no model chain, no service links |

Limitations: `.env` files were not read or created; secrets came from an env file in the scratchpad passed with
`set -a; . file`. Prod was booted with `PROVIDER=real` but no model was reachable, so no answer path was exercised in
prod mode. The stack was removed with `docker compose -p r4stack down -v` after this item.
