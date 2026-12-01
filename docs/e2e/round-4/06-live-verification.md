# Round 4, part 6b: live verification of the fixes

Date: 2026-12-01. Worktree `docs/e2e-round-4-live` (from `origin/dev` at `fb55d26`, which contains the R4-1, R4-2,
R4-3, R4-4, R4-9, R4-11, R4-13 fixes and the `make test-db` target). No `src/` change.

## Method

- The image was rebuilt from this worktree (the older local `rag-platform:dev` predated several fixes) and run as a
  throwaway compose project `r4live` with its own ports (API 18000, Postgres 15432, MLflow 15000, Ollama 21434).
  Settings were passed inline in the environment. Only `r4live` containers, volumes and the one image tag were removed.
- No paid API, no download and no image pull. The Ollama models used were already in a local volume, mounted read-only.
- Host: Docker VM with 10 CPUs and 8 GB, no GPU.

## Results

| # | Check | Expected | Observed | Verdict |
| - | ----- | -------- | -------- | ------- |
| 1 | R4-3: ingest while MLflow is stopped | 3 uploads reach `succeeded` with no minutes-long stall; mirror catches up after restart | MLflow stopped, 3 uploads: all `succeeded` in 1.0 s each (round 4 baseline: job 3 stalled over 5 min). After `start mlflow` all 21 policies read `mlflow_synced=true` 3 min 54 s later (one `mlflow_resync` event, `synced: 21`) | PASS (see note 1) |
| 2 | R4-4: `candidate` alias after catch-up | alias on the newest registered version | `candidate` = version 21, tagged with the newest index version (`iv-deaa...`, the last of the 3 uploads); `champion` = 18 (last committed). 21 registered versions, all `READY` | PASS |
| 3a | R4-2: boot with `compose.yaml` + `compose.prod.example.yaml`, `APP_ENV=prod` | api, worker, dbadmin, mlflow up | All six services healthy (api, worker, dbadmin, mlflow, postgres, redis) with a strong Redis password, `PROVIDER=real`, 32+ character signing and HMAC keys | PASS (see note 2) |
| 3b | R4-2: `APP_ENV=prod` without the override file | fails closed | api restarts in a loop; log: `redis_url must include a password when app_env=prod` | PASS |
| 4 | R4-9: worker in System health | ok, then down within the stale threshold (30 s), then ok | `GET /v1/admin/system/health`: worker `ok` (heartbeat 1 s). After `docker stop` of the worker only: `ok` at 25 s, `down` ("stale: last heartbeat 31 s ago") at 31 s. After `docker start`: `ok` ("0s ago") within 12 s | PASS |
| 5 | R4-1: prod rejects `dev-only-` passwords | rejected, value not echoed | `DATABASE_URL` with `dev-only-svc-password`: `database_url embeds a dev placeholder password when app_env=prod`. Same for `redis_url`. Control with strong values: `BOOT OK` | PASS |
| 6 | T-065: `make test-db` once, local Postgres (pgvector 0.8.0-pg16) | pass/skip counts (baseline 15 skipped) | `1 failed, 3797 passed, 11 skipped, 5 xfailed` in 8 min 52 s. Skips fell from 15 to 11 because the target now starts a throwaway Redis. The 1 failure is a defect, see D1 | FAIL (1 test) |
| 7 | R4-11/R4-13: real local model | cited answer within timeouts | Models present: qwen3 4b, gemma3 4b, llama3.2 3b (already local). `OLLAMA_BASE_URL` override works (api reaches `ollama`; System health ollama `ok`). On this CPU-only VM the chat did not return a cited answer: qwen timed out at 240 s on every attempt; gemma replied (`ok`, 904 tokens in, 20 out, 97 s on a quiet host) but the answer was `abstained / model_abstained`, no citations | FAIL (see note 3) |

## Notes

1. The catch-up took about four resync intervals (default 60 s). The loop backs off after failed cycles (up to 8x the
   interval), and the outage lasted long enough for a long delay to build up. It needed no manual action and created
   no duplicates, but "within a few intervals" is only just true; D2 records the cost.
2. A 31-character `ADMIN_JOB_HMAC_KEY` made the api and dbadmin refuse to boot with a clear message
   (`ADMIN_JOB_HMAC_KEY must be at least 32 characters`); lengthening the key fixed it. This is the guard working, not
   a defect.
3. Item 7 is not a clean measurement. My client timeout (60 s, then 400 s) abandoned two requests that kept running in
   the single-slot Ollama (`OLLAMA_NUM_PARALLEL=1`), so later attempts queued behind them (gemma latency rose to 237 s).
   What is solid: the `OLLAMA_BASE_URL` fix works, a model is reached, and qwen at 4 B on CPU in this VM does not finish
   a grounded prompt in 240 s, so every request spends 4 minutes before falling to gemma. Whether gemma's abstention is
   a prompt/quality issue or a verifier decision was not isolated.

## Defects found

| ID | Severity | What | Repro | Proposed ticket |
| -- | -------- | ---- | ----- | --------------- |
| D1 | should | `tests/integration/test_policy_sql_extra.py::test_parity_gate_scenarios[_rollback_lineage]` fails with `KeyError: 'champion'` (line 919). Since R4-3 the gate no longer calls the registry mirror inline, so the fake mirror's `aliases` is empty after the rollbacks, while the test still reads `sql_out[1]["champion"]`. The test needs a DB, so plain `pytest` skips it and CI without a database cannot see it. | `TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@127.0.0.1:<port>/ragtest make test-db` on an empty database | Update the scenario to run a resync cycle before reading aliases (test-only change), and run `make test-db` in CI |
| D2 | nit | Catch-up latency after a long outage is bounded by the backoff (up to 8 x 60 s), not by the interval. | Stop MLflow for a few minutes with unsynced policies, then start it and time `mlflow_synced` | Optional: reset the delay when the mirror health check succeeds, or document the bound in the runbook |
| D3 | should | With `PROVIDER=real` on a CPU-only 8 GB Docker VM the default chain (qwen first, 240 s timeout) yields no cited answer for a single question in several minutes. | Run the stack with the `llm` profile, `PROVIDER=real`, ask one question as a seeded user | Re-run item 7 on the target host with no concurrent requests and a warm model; consider putting the model that answers fastest first, or a per-request total budget below the sum of the chain timeouts |

## Commands for the human (item 7, clean re-run)

```
make up-llm            # starts Ollama and pulls the three models (needs network and about 8 GB)
PROVIDER=real OLLAMA_BASE_URL=http://ollama:11434/v1 make up
make seed
# ask one question at a time, with a client timeout above the sum of the model timeouts (about 11 min)
docker compose logs api | grep -E '"llm_call"|"event": "generation"'
```

## Teardown

`docker compose -p r4live down -v` was run for each stack; the throwaway test Postgres and Redis containers and the
`rag-platform:r4live` image tag were removed. The read-only model volume belongs to another project and was left
untouched.
