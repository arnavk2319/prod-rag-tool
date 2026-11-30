# Round 2 findings

Severity: blocker (a documented flow cannot be completed), should (wrong behaviour or misleading docs), nit
(cosmetic or low impact). Line numbers refer to the integration commit `1ba4bc6` (`dev` `23485bb` plus PRs #92 to
#95). All round 1 items that had a fix PR are listed in [10-fix-verification.md](10-fix-verification.md); only
remaining or new items are below. The round 1 blocker (bug 2) is fixed.

| # | Title | Severity |
| --- | --- | --- |
| R2-1 | MLflow registry mirror still never succeeds; the new source URI is rejected | should |
| R2-2 | Audit API does not expose `detail`, so `rebased_from` is not visible through the API | nit |
| R2-3 | `/v1/config` and traces still show models that are not used in fake mode; `service_links` ignores `MLFLOW_PORT` | nit (documented) |
| R2-4 | Cache-hit SLO row is noisy; README says it fails, this run passed | nit |
| R2-5 | Fake-extractive answers can append a weakly related sentence | should (known limit) |
| R2-6 | First-registration race in the MLflow mirror | nit |
| R2-7 | PR #95 leaves a chaos test out of the failure matrix, so the matrix checker fails | should |
| R2-8 | `tests/unit/test_settings.py` hard-codes an env var list that `dev` has outgrown (fails on `dev` itself) | should |
| R2-9 | `.env` from the README quick start makes a compose test fail; `PUBLIC_BASE_URL` ignores `API_PORT` | nit |

## R2-1. MLflow mirror still never syncs (should)

Repro (integration stack, after `make seed`):
```
GET /v1/admin/index/versions            -> policy.mlflow_synced false for every version
make seed 2>&1 | grep -c "mlflow register failed"      -> 36
docker compose logs worker | grep -c "mlflow register failed"   -> 17 (16 RestException, 1 TimeoutError)
curl -s -X POST http://127.0.0.1:<MLFLOW_PORT>/api/2.0/mlflow/model-versions/create \
  -H 'content-type: application/json' -d '{"name":"rag-index-policy","source":"mlflow-artifacts:/policy/abc"}'
-> INVALID_PARAMETER_VALUE: Invalid model version source: 'mlflow-artifacts:/policy/abc'.
   The run_id request parameter must identify the resource that contains the source.
```
Expected: `mlflow_synced` true after registration and no failure lines. Actual: the server (MLflow 3.18.0 in the image)
rejects the `source` built by `source_for`. `s3://bucket/policy/abc` is accepted by the same endpoint, so a source
that is a plain object-store or http(s) URI, or a source tied to a real run through `run_id`, works.
Suspect: `src/rag_platform/adapters/mlflow_mirror.py:28` (`source_for`), used at the `create_model_version` call
in `register_candidate`; the `TimeoutError` comes from the 5 s `asyncio.wait_for` in `_run` and showed once in the
worker.
Proposed fix: choose a source value the server accepts (create an MLflow run and pass `run_id`, or use a valid
artifact URI), and add one integration test against a real MLflow container (the unit tests use a fake client, so the
suite passes while the live mirror fails). Log the exception message, not only its type, so the cause shows in logs.

## R2-2. `rebased_from` not visible through the API (nit)

The contract says the audit entry names the new version and `rebased_from`. `GET /v1/admin/audit` returns
`seq, at, actor, action, target, hash` only, so an operator sees the `-r1` target but not what it was rebased from;
the value is in `audit_log.detail` (`{"rebased_from": "iv-..."}`) and needs database access.
Suspect: the audit list serializer (`src/rag_platform/api/routes/admin*.py`). Fix: add an optional `detail` field, or
state in the contract that it is database only.

## R2-3. Fake mode shows unused models; stale `service_links` (nit, documented)

`GET /v1/config` still lists `["qwen","gemma","llama","fake-extractive"]` and every default-stack trace lists the
three models as `unreachable` or `breaker_open`. `service_links` shows mlflow on port 5000 after `MLFLOW_PORT=15001`.
Both are now documented in `docs/running.md`; neither is changed. Fix as in round 1 bugs 10 and 13 (build the chain
from `PROVIDER`; pass `MLFLOW_PORT` into the api container).

## R2-4. Cache-hit SLO row noisy (nit)

`uv run python -m perf.run` on this laptop (load average 11 to 13) reported cache hit p95 77.4 ms (PASS against
100 ms), where round 1 measured 164.8 ms (FAIL) and the committed results show 101.9 ms (FAIL). The README says the row
fails. With load this variable the row cannot be called pass or fail; run it on an idle host before the README states
either.

## R2-5. Weakly related sentence appended to answers (should, known limit)

In the web UI, "What is the daily ATM withdrawal limit per card?" answered correctly (900 dollars) and then appended
an unrelated Nimbus card sentence with a second citation chip. Not a leak (same tenant, visible document), but the
extractive answer includes low-relevance passages. Same family as round 1 bug 14; tune the extract threshold with the
real embedder.

## R2-6. First-registration race in the mirror (nit)

Two writers (api and worker, or two calls) both pass the `get_registered_model` check on the very first registration
and both create it, giving 2 Postgres `duplicate key ... registered_model_pk` lines at the same millisecond (the call
is wrapped in a suppress, so there is no failure). Harmless; a lock or retry-on-conflict would silence it.

## R2-7. Failure-matrix checker fails on PR #95 (should)

Repro (on `origin/fix/staged-index-commit`, also on the integration):
```
uv run pytest -q tests/chaos/test_failure_matrix.py
-> FAILED test_every_chaos_test_is_in_the_matrix_or_is_the_checker
   AssertionError: missing ['test_stale_version_faults.py::test_three_concurrent_stages_and_two_tenants_all_become_retrievable']
```
Expected: every chaos test is named in `docs/failure-matrix.md`. Actual: row F-112 (`docs/failure-matrix.md:106`) lists
the other tests of `tests/chaos/test_stale_version_faults.py` but not this one. The test needs no database, so it
fails in CI too (the check is not run by the 129-test selection in 10-fix-verification.md, which is why that
selection passed).
Proposed fix: add the test id, in the form `test_stale_version_faults.py::test_three_concurrent_stages_and_two_tenants_all_become_retrievable`
followed by a backtick, to the F-112 row (or a new row).

## R2-8. `test_field_names_match_spec_env_vars` fails on `dev` (should)

Repro (on a plain `origin/dev` checkout, no fix branches): `uv run pytest -q tests/unit/test_settings.py::test_field_names_match_spec_env_vars`
fails with extra settings `LOGIN_MAX_FAILURES_USER`, `LOGIN_MAX_FAILURES_IP`, `LOGIN_LOCKOUT_S`, `LOGIN_FAILURE_WINDOW_S`,
`METRICS_ENABLED_PUBLIC`. Expected: green. Actual: the test's hard-coded `expected` set (`tests/unit/test_settings.py:29`)
was not updated when those settings were merged (PRs #86 and #89), so the suite is red on `dev`.
Proposed fix: add the five names to the expected set.

## R2-9. Compose test and `PUBLIC_BASE_URL` after `cp .env.example .env` (nit)

`tests/unit/test_compose_config.py::test_api_port_override_and_bind_addr` fails in a checkout that has the `.env` the
README tells you to create: `docker compose config` reads `.env`, which fixes `PUBLIC_BASE_URL` at
`http://localhost:8000`, so `API_PORT=8123` does not reach it (`assert '8123' in 'http://localhost:8000'`). The same
mismatch is user-visible: changing `API_PORT` leaves the published links pointing at 8000 unless `PUBLIC_BASE_URL` is
changed too. Fix: leave `PUBLIC_BASE_URL` unset or commented in `.env.example`, or make the test run with `--env-file /dev/null`.

## Not reproduced / passing items worth noting

- Round 1 bug 6, 8, 9, 10, 11, 12, 15, 16 statements are all true when run (see 10-fix-verification.md).
- `make eval` still prints `EOF marker not found` (from the malformed-PDF sample); now explained in `docs/running.md`.
