# End-to-end test evidence, round 3

Round 3 re-runs the layers of [round 2](../round-2/README.md) on the merged `dev` branch, after all fix PRs from
rounds 1 and 2 (#91 to #100) were merged. It is a clean clone, the README quick start, then each layer through its
API.

## What was tested

| Item | Value |
| --- | --- |
| Date | 2026-11-30 |
| `dev` tested | `034ff0439a304541d03593083dbf1d529d722aab` (merge of PR #100; includes #92 to #99) |
| Host | Apple M2 Pro, 10 cpus, macOS 26.0.1, shared laptop, load average 9 to 18 for most of the run (round 2: 11 to 13) |
| Docker | 28.5.1, Compose 2.40.3 |
| Compose project | `e2er3`; `MLFLOW_PORT=15001` and `OLLAMA_PORT=21434` exported in the shell (5000 AirPlay Receiver and 11434 host Ollama were taken). No `.env` was created in this run (see [01-install.md](01-install.md)) |
| Mode | `PROVIDER=fake`: fake-extractive answers, hash embedder. Nothing here is a claim about real-model answer quality, latency or cost |

## Verdict

Rounds 1 and 2 blockers stay fixed: twelve new documents across both tenants were uploaded with no waits, committed
in scrambled and in upload order, and all became `live` and retrievable with no 409. The round 2 failure, the MLflow
mirror, now works (`mlflow_synced` 39 of 43, 0 `RestException`). New findings are all about behaviour under host load
and one delete-then-re-upload gap.

| Layer | File | Round 2 | Round 3 | Change |
| --- | --- | --- | --- | --- |
| 1 Install | [01-install.md](01-install.md) | pass after port override | PARTIAL: `make up` exited non-zero twice on a loaded host; stack healthy later; seed, demo, health pass | worse on load, see R3-1 |
| 2 Auth | [02-auth.md](02-auth.md) | pass | PASS | same |
| 3 Ingestion | [03-ingestion.md](03-ingestion.md) | pass | PASS with one job failed under a Docker stall and a delete-then-re-upload gap | new R3-3, R3-4 |
| 4 Retrieval, tenancy, delete | [04-retrieval.md](04-retrieval.md) | pass | PASS (label ACL not re-run by hand) | same |
| 5 Generation, chats, cache | [05-generation.md](05-generation.md) | pass | PASS | same |
| 6 Traces, audit, admin | [06-observability-admin.md](06-observability-admin.md) | pass except MLflow | PASS except 4 of 43 versions unsynced after timeouts | MLflow FIXED, residual R3-2 |
| 7 Quality gates | [07-quality-gates.md](07-quality-gates.md) | gates pass, 2 test failures with open fixes | evals, claims, red-team (409 passed, 2 xfailed) and 308 fix tests pass; perf cache-hit row FAIL (as README says) | R2-7, R2-8 fixed |
| 8 Web UI | [08-web-ui.md](08-web-ui.md) | works when proxied | PASS (same method) | same |
| 9 Teardown | [09-teardown.md](09-teardown.md) | clean | PASS, clean | same |
| Findings | [bugs.md](bugs.md) | 9 items | 7 new items (R3-1 to R3-7), 3 of round 2 fixed | |

### Timings

| Step | Round 2 | Round 3 |
| --- | --- | --- |
| `make up` | 1128 s (exit 0) | 1923 s and 1007 s (non-zero, host load) |
| `make seed` | 62 s | 229 s |
| `make demo` | 27 s | 51 s |
| 8 uploads accepted | 5 in 0.5 s | 8 in 2.9 s |
| 8 jobs done (serial worker) | 5 in 4.8 s | 8 in 25.8 s |
| `make eval` / `eval-full` | 3 s / 2 s | 8 s / 3 s |
| Red-team | 110 s | 227 s |
| `make down` / `make clean` | 21 s / 5 s | 61 s / 16 s |

Everything is slower than round 2 because the host was busier and because the MLflow mirror now really registers each
version; this run cannot separate the two.

### Not exercised

Full pytest suite (30+ minutes), `APP_ENV=prod`, `make up-obs` (Grafana, Prometheus), `make up-llm` (Ollama and real
models), label-ACL questions by hand, quarantine routes by hand, `.env`-dependent compose test (R2-9), upload and admin
screens in the UI, recovery of a failed ingest job by re-upload, and the per-user rate limit (not re-run).

Secrets are masked: the dev seed password, tokens, and database passwords are written as placeholders.
