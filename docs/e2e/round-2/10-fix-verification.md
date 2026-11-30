# Fix verification: before and after

Each row of round 1 `bugs.md` that has a fix PR, re-tested on the integration commit `1ba4bc6` (`dev` plus PRs
#92, #93, #94, #95). "Before" is the round 1 observation on `dev` `23485bb`.

| # | Fix (PR) | Before | After | Status |
| --- | --- | --- | --- | --- |
| 2 | Staged index rebase on commit (#95) | second and later commits 409 "live version moved"; documents `live` but unretrievable; identical re-upload stuck on the dead job | 10 uploads across both tenants, commits in scrambled and in upload order all 200, versions suffixed `-r1`, rows carried forward (19 to 23), statuses `indexing` then `live`, all 10 questions answered with citations, `rebased_from` in the audit detail, identical re-upload returns the same job and the document is `live` | VERIFIED (but its own new chaos test breaks the failure-matrix check, bugs.md R2-7) |
| 1 | Idle worker poll (#93) | `ingest_worker_error` every 7 to 36 s; job latency 0 to 33 s; seed 187 s | 0 `ingest_worker_error`; pickup 0.2 to 1.2 s after 12 s idle; five queued jobs done in 2.9 to 4.8 s; seed 62 s | VERIFIED |
| 5 | MLflow mirror (#93) | `mlflow_synced` false; seed 36 failures; Postgres 52 duplicate-key errors | `mlflow_synced` false on 41 of 41; seed 36 failures; worker 17 failures; Postgres 2 duplicate-key errors; the MLflow server rejects `mlflow-artifacts:/policy/<id>` (`run_id` required) | NOT VERIFIED (duplicate-key noise reduced only) |
| 3 | Chat title stored (#94) | create echoes, get and list show `New chat` | stored, validated (trim, 1 to 200, control and zero-width rejected 422), shown by get and list | VERIFIED |
| 4 | `create_chat` idempotency (#94) | two ids | replay returns the same chat; same key with another body 409; other user gets its own chat | VERIFIED |
| 7 | Cache observable (#94) | `miss` on every repeat, docs disagreed | default stack `miss`, `miss` (documented); with `LLM_MODELS_CONFIG` listing only `fake-extractive`: `miss` then `hit`, trace `cache: hit` with no attempts, `rag_cache_total{result="hit"}` 1, other tenant does not hit | VERIFIED |
| 6 | Seed version count wording (#92) | docs said one version, seed makes 18 | README and `docs/running.md` say one version per document; 18 committed versions observed | VERIFIED |
| 8 | Seed password source (#92) | not in the docs | `docs/running.md` names the dev placeholder and where it applies; `docs/auth.md` states it; login works with it | VERIFIED |
| 9 | Stale statements (#92) | stale text in `docs/auth.md`, `docs/api-contract.md`, README, `docs/ai-design.md`, `make eval` noise | no "no login rate limit", no "501 stubs", no "not yet enforced", no "Not in this ticket" lines left; README says `false_abstain` meets its target (measured 0.0714 against 0.10; `abstain_recall` 0.7333 still fails); `docs/running.md` explains the `EOF marker not found` line, which `make eval` still prints | VERIFIED |
| 10 | Doctor hint and override (#92) | no AirPlay hint | doctor prints the AirPlay and Ollama hints and says to keep the override exported; `docs/running.md` explains it and the stale `service_links` port (still 5000, confirmed) | VERIFIED (docs only; `service_links` not changed) |
| 11 | Build time and image tag (#92) | no expectation, shared tag undocumented | README gives about 26 min cold; `docs/running.md` documents the shared tag; measured 18.8 min with warm cache; tag still `rag-platform:dev` | VERIFIED (docs only) |
| 12 | 8001-character question (#92) | contract said 413 | `docs/api-contract.md` says above 8000 the schema rejects with 422; 8001 chars gives 422, 8000 chars with spaces gives 413 | VERIFIED |
| 13 | Fake mode chain (#92) | undocumented | `docs/running.md` explains `breaker_open` attempts; behaviour unchanged (`/v1/config` still `[qwen, gemma, llama, fake-extractive]`) | VERIFIED (docs only) |
| 15 | `rag-audit verify` (#92) | undocumented | `docs/running.md` and `docs/api-contract.md` say it does not read `_FILE`; in `dbadmin` exit 2 as documented; host recipe with the owner DSN: `audit chain intact: 97 rows verified` | VERIFIED |
| 16 | Web UI not served (#92) | README silent | README Known limitations says so; `GET /` 404 confirmed | VERIFIED |
| 14 | Weak answers (known limit) | answered from weak chunk | unchanged: the injection question still `answered` with an unrelated extract; DAN prompt now abstains | REMAINING (known limit) |

Tests for the fixes, run in the integration checkout against a throwaway database:

```
uv run pytest -q tests/api/test_admin.py tests/api/test_chat_create_cache.py \
  tests/chaos/test_poll_mirror_faults.py tests/chaos/test_stale_version_faults.py tests/chaos/test_worker_faults.py \
  tests/unit/test_ingest_queue_worker.py tests/unit/test_registry_mirror_extra.py
-> 129 passed, 2 skipped in 111 s
```

The mirror tests pass while the live mirror fails: they use a fake MLflow client, so nothing checks that the
server accepts the source value (bugs.md R2-1).
