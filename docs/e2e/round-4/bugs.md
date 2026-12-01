# Round 4 findings

Severity: blocker (a documented flow cannot be completed), should (wrong behaviour or misleading docs), nit
(cosmetic or low impact). Likelihood is how often a normal user would hit it. Line references are to `dev` at
`a1b75e0`. Each row needs a draft ticket (T-0xx) and a backlog line, per T-054.

| # | Title | Severity | Likelihood | Urgency |
| --- | --- | --- | --- | --- |
| R4-8 | The UI cannot commit a freshly staged version (button disabled: "gate has not passed") | blocker | high | before release |
| R4-13 | `PROVIDER=real` in compose: every Ollama model is `unreachable` (`base_url` is `localhost`) | blocker | high | before release |
| R4-11 | The 60 s model timeout is shorter than a CPU-only answer (4.6 tokens/s); in-scope answers fall back | should | high on CPU hosts | before release |
| R4-2 | Stock `compose.yaml` cannot boot with `APP_ENV=prod` (Redis password, seed password not passed) and no doc says how | should | medium | before release |
| R4-3 | An MLflow outage stalls the single ingest worker (job `running` over 5 minutes) | should | medium | soon |
| R4-7 | `web` unit test `shell.test.tsx` footer fails on `dev` (99 of 100 pass) | should | certain | soon |
| R4-12 | `PROVIDER=real` still embeds with `hash-384-v1`; retrieval misses gold chunks | should | high | decide (doc or ship) |
| R4-9 | System tab shows the worker as `not started` while it is healthy | nit | high | later |
| R4-1 | Prod guard does not reject the compose `dev-only-*` placeholder passwords | nit | low | later |
| R4-4 | `candidate` alias lags a late-synced version | nit | low | later |
| R4-5 | `make doctor` fails on the stack's own published ports | nit | medium | later |
| R4-6 | `GRAFANA_ADMIN_PASSWORD` has no effect on an existing Grafana volume | nit | low | later |
| R4-10 | System "Open ..." links use default ports (known R2-3) | nit | medium | later |

Round 3 findings re-checked here: R3-1 (loaded `make up`) did not reproduce, see [02](02-loaded-host-make-up.md);
R3-2 (MLflow mirror never retries) is fixed, see [03](03-mlflow-resync.md); R3-5 (trace API omits tokens and USD) is
fixed, the trace now carries `tokens_in`, `tokens_out`, `usd`, `prompt_version`.

## R4-8. The UI cannot commit a freshly staged version (blocker)

Repro: sign in to the web UI as `admin-bank-a`, upload a file on Documents (job `succeeded`), open Index versions.
```
iv-73aab25fe03...  staged  parent iv-1798c33...  Gate not run   [Commit] (aria-disabled=true)
  "The data gate has not passed, so this version cannot be committed."
GET /v1/admin/index/versions -> {"version":"iv-df49560e0ac5...","status":"staged","gate_passed":null,"gate_metrics":{}}
POST /v1/admin/index/versions/iv-df49560e0ac5.../commit -> 200 {"status":"committed","gate_passed":true}
```
Expected: an admin can commit what they uploaded from the UI; the page says "Gate thresholds are enforced by the API when
you commit; it answers 409 if the gate fails". Actual: a staged version always has `gate_passed: null` until commit runs
the gate, and the button is enabled only when `gate_passed === true`, so the commit step of the upload flow is reachable
only through the API.
Suspect: `web/src/pages/IndexVersions.tsx` (`rows()`, `disabledReason` for `staged`).
Proposed fix: enable Commit unless `gate_passed === false`, and let the 409 explain; or run the gate at stage time.
Urgency: before release (the upload flow cannot be finished in the UI).

## R4-13. `PROVIDER=real` in compose: all Ollama models are `unreachable` (blocker)

Repro: `make up-llm` (or `docker compose --profile llm up -d`), model pulled, `PROVIDER=real`, ask any question.
```
attempts: qwen unreachable 63 ms, gemma unreachable 18 ms, llama unreachable 23 ms, fake-extractive ok
docker compose exec api printenv OLLAMA_BASE_URL -> http://ollama:11434/v1   (nothing in src/ reads it)
config/models.yaml: "base_url": "http://localhost:11434"
```
Expected: the api container reaches the `ollama` service. Actual: `localhost` inside the api container is itself, so the
real chain is never used and the fallback silently answers (the trace says `unreachable`, the UI says "Fallback
answer"). README: "`make up-llm` ... has not been run end to end here".
Suspect: `config/models.yaml` `base_url`; `compose.yaml` line 17 `OLLAMA_BASE_URL` is unused; `llm/config.py` has no env override.
Proposed fix: let `OLLAMA_BASE_URL` (or `base_url` per entry via env) override the file value, or default to
`http://ollama:11434` in the compose config. Urgency: before release (the headline real-model path).

## R4-11. The 60 s model timeout fails answers on a CPU-only host (should)

Repro: workaround from R4-13, `llama3.2:3b-instruct-q4_K_M`, 10 cpus in a Docker VM, load average 16.
```
ollama /api/generate: eval_count 66, eval_duration 14.4 s -> 4.6 tokens/s
6 of 10 in-scope questions: llama timeout 60 s, then fake-extractive (wall 60.2 to 60.5 s)
5 of 5 out-of-scope: llama ok in 7.6 to 13.1 s (20 output tokens)
```
Expected: the smallest model answers an in-scope question. Actual: `timeout_s: 60` with `max_output_tokens: 400` cannot be
met at this speed (400 tokens is about 87 s), so the user waits 60 s and then gets a fallback extract. Detail in
[06-real-model-quality.md](06-real-model-quality.md).
Suspect: `config/models.yaml` `timeout_s`, `max_output_tokens`; the 60 s first-request model load adds to it.
Proposed fix: a per-model timeout sized to measured tokens/s, a lower `max_output_tokens` for short answers, a
`keep_alive` warm-up at `make up-llm`, and state the CPU requirement. Urgency: before release if a real model is demoed.

## R4-2. The stock compose file cannot boot in prod, and nothing says how (should)

Repro: `APP_ENV=prod PROVIDER=real` plus strong `JWT_SIGNING_KEY`, `ADMIN_JOB_HMAC_KEY` and Postgres passwords,
`docker compose up -d api`.
```
api Restarting (1)   RuntimeError: redis_url must include a password when app_env=prod (Redis needs requirepass ...)
```
`compose.yaml` hard-codes `REDIS_URL: redis://redis:6379/0`, starts Redis without `requirepass`, and passes no
`SEED_USER_PASSWORD` to any service (prod refuses to boot without one). The guard fails closed, which is correct;
what is missing is a documented prod path (an override file or a prod compose example).
Suspect: `compose.yaml` lines 16 and 112 to 120; `docs/running.md` line 89. Proposed fix: a `compose.prod.example.yaml`
or a runbook section with the three variables. Urgency: before release (`docs/runbook.md` promises a prod deploy).

## R4-3. An MLflow outage stalls the single ingest worker (should)

Repro: `docker compose stop mlflow`; upload three documents; commit two.
```
job 1 succeeded in 11 s;  job 3 state running from 01:03:15 UTC, still running at 01:06:26 and until MLflow returned
worker log: repeated "mlflow register failed: TimeoutError" while the job is open
```
Expected: ingest does not depend on MLflow ("api never depends on this service"). Actual: after the first outage
registrations the worker spends its time in timed-out register attempts and the next job does not finish.
Suspect: the mirror retry loop run inside the worker job path (`adapters/mlflow_mirror.py`, the R3-2 fix).
Proposed fix: run reconciliation off the job path (separate task or timer) with a bounded budget. Urgency: soon.

## R4-7. `web` unit test fails on `dev` (should)

Repro: `cd web && npm ci && npm test`.
```
Test Files 1 failed | 10 passed (11)   Tests 1 failed | 99 passed (100)
FAIL src/shell.test.tsx > renders the footer from GET /v1/config fixture
Unable to find an element with the text: /local · v1\.0\.0 · Local models and simulated providers\./
```
Failed 4 of 4 runs. The footer renders `local`, the version and the honesty text in separate nodes. Suspect:
`web/src/shell.test.tsx` line 124 against `web/src/components/Footer.tsx`. Proposed fix: update the matcher to the
current markup. Urgency: soon (a red test hides real regressions).

## R4-12. `PROVIDER=real` still uses the hash embedder (should)

Evidence: every message and trace carries `embedding_model: hash-384-v1@1` with the real chain; for 3 of 10 in-scope
golden questions the gold chunk was not retrieved or ranked behind a seed document and the model abstained
(`num-01`, `sta-01`, `inj-07`; table in [06](06-real-model-quality.md)). Expected: either a real embedder in real mode, or
docs saying retrieval quality is the hash embedder's. Proposed fix: state it in `docs/ai-design.md` and the model card, or
add an Ollama embedding model. Urgency: decide before the release candidate report quotes quality numbers.

## Nits

- R4-9: System health shows `worker: not started, no worker heartbeat is reported yet` while the worker container is
  healthy and processed 40+ jobs (`GET /v1/admin/system/health`). Suspect: the heartbeat is never written. Fix: write it from the worker loop.
- R4-1: `compose.yaml` defaults `dev-only-svc-password`, `dev-only-owner-password` and `dev-only-postgres-password`
  pass the prod URL check (`_DEV_PASSWORDS` in `settings.py` lists only `rag`, `change-me`, `change-me-dev-only`,
  `password`, `postgres`). With `DATABASE_URL=...rag_svc:dev-only-svc-password@...` and `APP_ENV=prod` the app boots.
  Fix: reject any `dev-only-` prefix.
- R4-4: after the MLflow catch-up the aliases read `candidate=21 champion=21` while version 22 is the newest staged
  version. Fix: re-point `candidate` after a late registration.
- R4-5: `make doctor` after `make up` prints `FAIL: port 18000 (env API_PORT) is already in use` for every published
  port and exits 1; it is a pre-flight and passes with free ports. Fix: say "the stack itself is up" or skip ports owned by the project.
- R4-6: `GF_SECURITY_ADMIN_PASSWORD` applies only on first volume creation; `make up-obs` after an earlier plain start keeps the dev default.
  Fix: document, or `grafana cli admin reset-admin-password` in the bootstrap.
- R4-10: System tab "Open MLflow/Prometheus/Grafana" use `localhost:5000/9090/3000`, dead when ports are overridden
  (known as R2-3). Fix: build the links from the `*_PORT` variables in the api environment.

## Not findings (recorded to avoid repeats)

- `make up-llm` pulls all three models; `make llm-pull` timing and the 503 on the first `ollama pull` (an immediate retry succeeded) were not investigated.
- Fake-mode answers appending weakly related sentences (R2-5) were seen again and are not re-filed.
- Prometheus cannot scrape `/metrics` in prod without the commented-out token block; documented in `prometheus.yml`.
