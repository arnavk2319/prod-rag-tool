# Layer 6: traces, metrics, audit, admin

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | `GET /v1/traces/{trace_id}` as the asker | 200: outcome, served model, `attempts[]`, `fallback_reasons`, `stage_latency` (guard, retrieve, generate), `retrieved[]` ids and scores. A search of the JSON for words from the question found none | PASS |
| 2 | Trace as another tenant's user | 404 | PASS |
| 3 | Trace as tenant admin / auditor | 200 / 200 | PASS |
| 4 | `GET /v1/chats/{id}/messages/{mid}/trace` | 200 | PASS |
| 5 | `GET /v1/traces` list | newest first | PASS |
| 6 | `/metrics` counters move | one chat message changed `http_requests_total{path=/v1/chats/{id}/messages}`, `rag_generation_total{mode=fallback,outcome=answered}`, `rag_llm_requests_total{model=fake-extractive,outcome=ok}`, `rag_cache_total{layer=answer,result=miss}`, `rag_llm_fallback_total{...}` by exactly 1 | PASS |
| 7 | Audit list as admin | `GET /v1/admin/audit`: `admin.index.commit`, `admin.index.rollback`, `admin.flag.set`, `admin.quarantine.delete`, `admin.quarantine.release_refused`, `admin.document.delete`; rows carry seq, actor, action, target (id), hash | PASS |
| 8 | Audit RLS | admin-bank-b sees only its own rows | PASS |
| 9 | Audit as viewer / analyst | 403 / 403 | PASS |
| 10 | `POST /v1/admin/audit:verify` (admin, auditor) | 200 `{"ok":true,"checked":63,"first_bad_seq":null}` in 176 ms; viewer 403 | PASS |
| 11 | `uv run rag-audit verify` on the host with the dev owner DSN (host name swapped to 127.0.0.1) | `audit chain intact: 67 rows verified`, exit 0 | PASS with caveat, bug 15 |
| 12 | Same CLI inside the `dbadmin` container | `DATABASE_ADMIN_URL is not set`, exit 2 (the container only has the `_FILE` secret) | FAIL, bug 15 |
| 13 | Tamper attempt (UPDATE an audit row as the database superuser) | `ERROR: audit_log is append-only`; chain still intact | PASS (chain-break detection itself not exercised) |
| 14 | `GET /v1/admin/index/versions` | admin and auditor 200, analyst 403; each row has `policy` (change kind, embedder, chunker, `policy_hash`, `mlflow_synced`) | PASS, but `mlflow_synced` is false on every row, bug 5 |
| 15 | Stage `e2e-stage-test` | 200 `staged`, parent = live; again 200 idempotent; bad name 422 | PASS |
| 16 | Commit of that stage | 200 `committed`, gate passed (the stage was empty, so this just moved the live pointer) | PASS |
| 17 | Rollback with a wrong version | 409 `conflict` | PASS |
| 18 | Rollback to the parent | covered by `make demo` step 7; version status `rolled_back` | PASS |
| 19 | `GET /v1/admin/registry/pointers` | 200 `{"pointers":[]}` (nothing registered) | PASS |
| 20 | `GET /v1/admin/flags/generation_enabled` | `true`; set and restore by demo step 6 (two `admin.flag.set` rows) | PASS |
| 21 | `GET /v1/admin/system/health` | api, postgres, redis, mlflow `ok`; worker `not_started` although the worker is healthy (documented: no heartbeat); prometheus, grafana, ollama `not_started` (profiles off) | PASS (known limit) |
| 22 | Quarantine list, release, delete | list shows the injection document (reason `prompt_injection_suspected`, fixed-phrase detail); other tenant admin sees 0 and gets 404 on release; analyst 403; release of still-unsafe text 409 and audited `release_refused`; delete 200, again 404, list empty | PASS |

Note: the `attempts[]` in every trace list `qwen`, `gemma`, `llama` as `breaker_open` under `PROVIDER=fake`
before `fake-extractive` answers, and `/v1/config` lists them as the enabled chain (bug 13).
