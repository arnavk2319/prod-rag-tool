# Layer 6: traces, metrics, audit, admin

Tested commit `034ff0439a30`, fake-extractive mode, `APP_ENV=local`.

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | `GET /v1/traces/{id}` as the asker | 200; keys `trace_id, message_id, at, outcome, served_model, cache, latency_ms, attempts[] (model, outcome, latency_ms, tokens_in, tokens_out), fallback_reasons, stage_latency[], retrieved[] (document_id, chunk_id, score)`; question text absent | PASS (subset, see R3-5) |
| 2 | Trace as other tenant / admin / auditor / other-tenant admin | 404 / 200 / 200 / 404 | PASS |
| 3 | `GET /v1/traces?limit=3` | 200, summaries `trace_id, message_id, at, outcome, served_model, cache, latency_ms` | PASS |
| 4 | Stored trace row (`request_traces`, read in the throwaway database) | has `tenant_id`, `outcome`, `cache`, `versions` (index, prompt `rag-answer@1+465d4fd5`, embedding model, policy hash), `retrieval` (chunk ids, scores, parent ids), `llm` (mode, attempts), `tokens {"in":0,"out":0,"usd":0.0}`, `latency_ms` per stage | PASS (prompt version, tokens and USD are stored but not returned by the API, R3-5) |
| 5 | Raw PII and question text | the SSN, card number and question words searched in api, worker, dbadmin and mlflow logs and in `request_traces`: 0 hits. The raw question is stored in `chat_messages` (role `user`), including the SSN and card typed in layer 5 (2 rows); this is documented (`docs/api-contract.md`), not logged | PASS for logs and traces; observation for storage |
| 6 | `/metrics` | anonymous 200 (documented: token-only only with `APP_ENV=prod`), admin token 200; counters moved: `rag_cache_total{layer="answer",result=miss/hit}` 1 and 2 after the cache test | PASS |
| 7 | Audit list | admin-bank-a 200 (20 rows: 14 `admin.index.commit`, 4 `admin.flag.set`, 1 `admin.document.delete`, 1 `admin.index.rollback`); admin-bank-b sees 2 (own tenant only: 1 commit, 1 delete); viewer 403, analyst 403, auditor 200 | PASS |
| 8 | Audit row shape | `seq, at, actor, action, target, hash`; no `detail`, so `rebased_from` is still only in the database (R2-2 unchanged) | known nit |
| 9 | `POST /v1/admin/audit:verify` | admin 200 `{"ok":true,"checked":99,"first_bad_seq":null}`; auditor 200; viewer 403 | PASS |
| 10 | `GET /v1/admin/index/versions` | admin 200, auditor 200, analyst 403, viewer 403; 43 versions (32 committed, 10 staged, 1 rolled back) | PASS |
| 11 | `policy.mlflow_synced` | `true` on 39 of 43 versions (round 2: 0 of 41); the 4 `false` are 3 committed and the rolled-back one, matching the 4 `TimeoutError` lines at seed | MOSTLY PASS, see below (R3-2) |
| 12 | `GET /v1/admin/system/health` | api, postgres, redis, mlflow `ok`; worker `not_started` (no heartbeat, documented); mlflow link still `http://localhost:5000` after the port override (documented) | PASS (known limits) |
| 13 | Flag read and write, registry pointers | `generation_enabled` true; pointers `[]` | PASS |

## MLflow mirror (PR #93 changed the source URI): now works

```
registry (host port 15001)        rag-index-policy versions up to 45, status READY, aliases candidate and champion on the newest
                                   source "rag-index-policy://policy/<uuid>"  (accepted by MLflow 3.18.0; round 2: mlflow-artifacts:/... rejected)
tags on a version                  policy_hash, change_kind=corpus_only, embedder, chunker_version, index_version, reason
GET /v1/admin/index/versions       mlflow_synced true 39, false 4
worker log                         "Waiting up to 300 seconds for model version to finish creation" on every ingest; 2 "mlflow register failed: TimeoutError"
make seed (host)                   4 "mlflow register failed: TimeoutError", 0 RestException
mlflow container                   0 errors or tracebacks
postgres                           2 "duplicate key ... registered_model_alias_pk" (api and worker set the alias in the same millisecond)
```

Round 2 had 36 `RestException` failures at seed and `mlflow_synced` false on every version. The root cause is gone. What
remains is the fixed 5 s `asyncio.wait_for` around the mirror call: on this loaded host it fired 6 times (4 at seed, 2
in the worker), and a version whose registration timed out is never retried, so it stays `mlflow_synced=false`
(R3-2). The duplicate-key noise moved from the model to the alias (R2-6 unchanged in spirit).

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| Traces, metrics, audit chain, RLS, admin routes | pass | pass |
| `mlflow_synced` | false on 41 of 41 | true on 39 of 43 |
| Seed `mlflow register failed` | 36 `RestException` | 4 `TimeoutError`, 0 `RestException` |
| Postgres duplicate-key errors | 2 | 2 (alias instead of model) |
| Audit `detail` / `rebased_from` in the API | not exposed | not exposed |
| Fake mode lists `qwen, gemma, llama` in `/v1/config` and traces | yes, documented | same |

Not exercised: quarantine routes (covered by the API tests that pass in layer 7), `rag-audit verify` on the host,
Grafana and Prometheus (`make up-obs`).
