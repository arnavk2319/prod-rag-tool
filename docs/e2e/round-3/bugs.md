# Round 3 findings

Severity: blocker (a documented flow cannot be completed), should (wrong behaviour or misleading docs), nit
(cosmetic or low impact). Line references are to `dev` at `034ff0439a30`. Round 2 findings that had a fix PR are
re-checked in the second table; only remaining or new items have their own section.

| # | Title | Severity |
| --- | --- | --- |
| R3-1 | `make up` can exit non-zero on a loaded or cold host while the stack comes up healthy a few minutes later | should |
| R3-2 | The MLflow mirror has a fixed 5 s timeout and no retry, so a timed-out registration is `mlflow_synced=false` for good | should |
| R3-3 | A transient Redis or `dbadmin` timeout fails an ingest job permanently; the document then lists as `indexing` forever | should |
| R3-4 | Re-uploading identical bytes of an admin-deleted document brings it back live without a commit | should |
| R3-5 | The trace API omits prompt version, token totals and USD that the stored trace has | nit |
| R3-6 | First `/readyz` after an api recreate answered 503 once while the container was marked healthy | nit |
| R3-7 | Concurrent alias writes still log a Postgres duplicate-key error (now `registered_model_alias_pk`) | nit |

## Status of round 2 findings

| Round 2 | Result in round 3 |
| --- | --- |
| R2-1 MLflow mirror source rejected | FIXED by PR #93: versions register (45 in the registry, `READY`, aliases set), `mlflow_synced` true on 39 of 43; residual timeouts are R3-2 |
| R2-2 audit API lacks `detail` / `rebased_from` | unchanged (audit rows still `seq, at, actor, action, target, hash`) |
| R2-3 fake mode lists unused models, stale `service_links` port | unchanged, documented |
| R2-4 cache-hit SLO row noisy | confirmed again: 185.6 ms FAIL this run (round 2: 77.4 ms PASS) |
| R2-5 weakly related sentence appended | unchanged (seen in lynx and injection answers) |
| R2-6 first-registration race | unchanged in spirit, now on the alias (R3-7) |
| R2-7 failure-matrix checker fails | FIXED: `tests/chaos/test_failure_matrix.py` passes |
| R2-8 `test_field_names_match_spec_env_vars` stale | FIXED: `tests/unit/test_settings.py` passes |
| R2-9 `.env` pins `PUBLIC_BASE_URL` | not exercised (no `.env` was created in this run) |

## R3-1. `make up` exits non-zero although the stack becomes healthy (should)

Repro (a Mac under load, load average 9 to 18, image already built once): `make up`.
```
make up   -> ... Container e2er3-dbadmin-1 Healthy ... "container e2er3-api-1 is unhealthy"  make: *** [up] Error 1
              total 1923 s on the first run, 1007 s on the second
docker ps -> a few minutes later every service Up (healthy)
```
Expected: a healthy stack and exit 0, or a message saying the stack is still starting. Actual: the command the README
tells a new user to run first ends with an error. The api healthcheck (`start_period 15 s`, 6 retries of 10 s with a 3 s
timeout) and the mlflow one (`start_period 30 s`, 10 retries) are shorter than a cold MLflow start (it printed
"Creating initial MLflow database tables" four minutes after the container started and listened after six) and a
stalled Docker VM (`Health check exceeded timeout (3s)`). Re-running `make up` also rebuilds the image, so the retry
costs the full export time (7 minutes here).
Suspect: `compose.yaml` `healthcheck` blocks of `api` (line 42) and `mlflow` (line 152), and `Makefile` `up`
(`docker compose up -d --build --wait`).
Proposed fix: raise `start_period` and `retries` for `mlflow` and `api`, and make `make up` print "services may still
be starting, run `make urls` / `docker compose ps`" on a `--wait` failure; consider skipping `--build` when the image
exists.

## R3-2. The MLflow mirror gives up after 5 s and never retries (should)

Repro (loaded host): `make seed`, then `GET /v1/admin/index/versions`.
```
make seed            -> 4 x "mlflow register failed: TimeoutError" (round 2: 36 x RestException)
worker log           -> 2 x "mlflow register failed: TimeoutError"
GET .../versions     -> policy.mlflow_synced true 39, false 4   (the 4 are the versions whose call timed out)
```
Expected: a slow MLflow delays the mirror, it does not leave a version unsynced forever. Actual: the call is wrapped in
a 5 s `asyncio.wait_for`, a timeout is logged by exception type only and the version is not retried, so
`mlflow_synced` stays false and nothing reconciles it. The worker log shows each registration waiting on
`Waiting up to 300 seconds for model version to finish creation`, so the server-side wait legitimately exceeds 5 s on
a slow host.
Suspect: `src/rag_platform/adapters/mlflow_mirror.py` (`_run`, the `wait_for`, and the suppress around
`register_candidate`).
Proposed fix: retry with backoff, or a reconcile pass that registers any committed version with `mlflow_synced=false`
at the next commit; make the timeout configurable; log the exception message.

## R3-3. A transient Redis or `dbadmin` timeout permanently fails the ingest job (should)

Repro (a Docker stall, observed once): upload one document while Redis calls time out.
```
17:35:33 api    redis_unavailable TimeoutError (cooldown 15 s)
17:35:35 upload accepted, job queued (pickup 1.8 s)
17:35:59 worker ingest_job_failed error=UpstreamUnavailable   (24 s after upload)
GET /v1/jobs/{id}      -> state failed
GET /v1/documents      -> the document is listed as "indexing" (web UI too); nothing tells the user it failed
```
Expected: retry with backoff for a transient `dbadmin` RPC failure (the job is idempotent), or at least a `failed`
status in the document listing. Actual: the job is failed on the first RPC timeout (`ADMIN_RPC_TIMEOUT_S` 20) and the
listing keeps saying `indexing`. Recovery by re-upload was not tried.
Suspect: the ingest worker's stage step (`partition.create` RPC to `dbadmin`) and the document status mapping in
`GET /v1/documents`.
Proposed fix: bounded retries on `UpstreamUnavailable` before marking the job failed; map a failed latest job to a
`failed` document status.

## R3-4. Re-upload of identical bytes revives an admin-deleted document without a commit (should)

Repro (two documents, both tenants):
```
DELETE /v1/documents/{id}  as admin     -> 200; the question now abstains; GET document 404
POST   /v1/documents  same bytes, as analyst -> 202, same document id; job succeeded in 2.4 s
GET /v1/documents                        -> status "live" (no admin commit yet)
the question                             -> answered, cites the document
```
Expected: delete is an admin-only action and a new document goes through the staged version and an admin commit;
the revived document should be `indexing` until committed (or the upload refused for a deleted id). Actual: an
analyst brings a deleted document back immediately (probably because the old chunks are still in the live version and the
retired mark is cleared; not confirmed in the code). This matters when a document is deleted for a policy or privacy reason.
Suspect: the idempotent-upload path of `create_document` (identical bytes map to the same id and reuse the existing
job and version).
Proposed fix: treat a retired document id as new content: stage it and require the commit, or return 409 until an
admin allows it; add an API test for delete then re-upload.

## R3-5. Trace API omits prompt version, token totals and USD (nit)

`GET /v1/traces/{id}` returns outcome, model, cache, latency, per-attempt tokens, stage latency and retrieved ids with
scores. The stored row (`request_traces`) also has `versions` (index, prompt `rag-answer@1+465d4fd5`, embedding model,
policy hash) and `tokens {"in","out","usd"}`; the message response carries `versions` but no USD. The project rule says
each request trace has prompt version, tokens and USD. Fix: add `versions` and the token and USD totals to the trace
detail (additive), or state in `docs/api-contract.md` that they are database only.

## R3-6. First `/readyz` after an api recreate was 503 (nit)

After the api container was recreated (container already `healthy`), the first probe returned
`{"status":"not_ready","checks":{"postgres":"fail","redis":"fail","dbadmin":"ok"}}` (503) and the next three returned
200. Likely the pool and Redis client warming up under load. Not reproduced on an idle host. A readiness probe that
flaps right after start can pull a replica out of rotation; consider a short retry inside `check()`.

## R3-7. Duplicate-key error on the registered-model alias (nit)

Postgres logs two `duplicate key value violates unique constraint "registered_model_alias_pk"` errors at the same
millisecond (api and worker both set the `candidate` or `champion` alias). It is the same race as round 2 R2-6, moved
from `registered_model_pk` to the alias table, and harmless (the call is wrapped). Fix: serialise the first registration
with a lock or retry on conflict.

## Observations that are not bugs

- Raw question text, including the SSN and card number typed in a test question, is stored in `chat_messages`
  (role `user`); logs, traces and metrics hold none of it. This is the documented design; a retention or redaction
  decision is a product choice.
- After a document delete, a fake-extractive question can be answered from an unrelated document instead of abstaining
  (R2-5 family); it never cites the deleted document.
