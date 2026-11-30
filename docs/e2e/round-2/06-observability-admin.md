# Layer 6: traces, metrics, audit, admin

Tested commit `1ba4bc6`, fake-extractive mode.

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | `GET /v1/traces/{id}` as asker | 200; keys `attempts, cache, fallback_reasons, latency_ms, message_id, outcome, retrieved, served_model, stage_latency, trace_id`; question text absent | PASS |
| 2 | Trace as other tenant / admin / auditor | 404 / 200 / 200 | PASS |
| 3 | `GET /v1/traces?limit=2` | 200 | PASS |
| 4 | `/metrics` counters move | `http_requests_total`, `rag_cache_total{layer="answer",result=miss/hit}`, rate limit and LLM counters changed by the expected amounts | PASS |
| 5 | Audit list as admin | 200; actions seen: `admin.index.commit`, `admin.index.rollback`, `admin.flag.set`, `admin.document.delete`; viewer 403, analyst 403 | PASS |
| 6 | Audit RLS | admin-bank-b saw 4 rows, only its own | PASS |
| 7 | `POST /v1/admin/audit:verify` | admin 200 `{"ok":true,"checked":93,"first_bad_seq":null}` in 0.21 s; auditor 200; viewer 403 | PASS |
| 8 | `rag-audit verify` inside `dbadmin` | exit 2 `DATABASE_ADMIN_URL is not set` (now documented in `docs/running.md`) | PASS as documented |
| 9 | `rag-audit verify` on the host with the owner DSN (host name swapped to `127.0.0.1`) | `audit chain intact: 97 rows verified` | PASS |
| 10 | `GET /v1/admin/index/versions` | admin and auditor 200, analyst 403; 41 versions at the end (28 committed, 12 staged, 1 rolled back) | PASS |
| 11 | `policy.mlflow_synced` | `false` on all 41 | FAIL, bug R2-1 |
| 12 | Stage `e2e-stage-test`; bad name | 200; 422 | PASS |
| 13 | Rollback with a wrong version | 409 | PASS |
| 14 | `GET /v1/admin/registry/pointers`, flag read | 200 `{"pointers":[]}`; `generation_enabled` true | PASS |
| 15 | `GET /v1/admin/system/health` | api, postgres, redis, mlflow `ok`; worker `not_started` (no heartbeat, documented) | PASS (known limit) |
| 16 | Quarantine (`POST .../quarantine/{id}:release`, `:delete`) | other tenant list 0 and release 404; analyst 403; release of still-unsafe text 409; delete 200, again 404, list empty | PASS |

My first attempt this round used the wrong path shape for quarantine release and delete (`/{id}/release`
gave 404); the documented routes are `:release` and `:delete`.

## MLflow mirror (fix, #93): not verified

```
make seed                      -> 36 x "mlflow register failed: RestException" (round 1: 36)
worker log after the layers    -> 17 x "mlflow register failed" (16 RestException, 1 TimeoutError)
GET /v1/admin/index/versions   -> mlflow_synced false for 41 of 41
postgres duplicate key errors  -> 2 (round 1: 52)
```

Direct check against the MLflow container (`POST /api/2.0/mlflow/model-versions/create`, registered model exists):

| `source` | Response |
| --- | --- |
| `policy:abc` (round 1 value) | `INVALID_PARAMETER_VALUE ... an absolute path must be provided` |
| `mlflow-artifacts:/policy/abc` (value after #93) | `INVALID_PARAMETER_VALUE ... The run_id request parameter must identify the resource that contains the source.` |
| `file:///policy/abc`, `/policy/abc` | `INVALID_PARAMETER_VALUE ... run_id has to be specified and the local path has to be contained` |
| `runs:/x/policy` | `INVALID_PARAMETER_VALUE ... run_id must identify the resource` |
| `s3://bucket/policy/abc` | accepted, version 1 created (this created one stray version in my throwaway registry) |

So the new URI form is rejected by the installed MLflow 3.18.0 server exactly as the old one was. The existence
check before `create_registered_model` works (duplicate-key noise fell from 52 to 2).

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| Traces, metrics, audit chain, RLS, admin routes | pass | pass |
| `mlflow_synced` | false everywhere | false everywhere |
| Duplicate-key errors in Postgres | 52 | 2 |
| `rag-audit verify` in `dbadmin` | exit 2, undocumented | exit 2, documented; host recipe works |
| Fake mode lists `qwen, gemma, llama` in `/v1/config` and traces | yes | yes, now documented, not changed |
