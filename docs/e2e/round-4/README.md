# End-to-end test evidence, round 4

Round 4 covers what rounds 1 to 3 did not: `APP_ENV=prod`, a loaded host, an MLflow outage, the `llm` and `obs`
compose profiles, the web UI from source, and a real local model. It is the stack half of T-054; the real-Postgres
integration tests for trace fields (#107) and readiness retry (#108) were run by a separate agent and are not part
of this folder.

## What was tested

| Item | Value |
| --- | --- |
| Date | 2026-11-30 |
| `dev` tested | `a1b75e04abdccbe39f7345d0b61bc69c9a8ef913` (merge of PR #119); no code changed, `git diff --stat origin/dev -- src` is empty |
| Host | Apple M2 Pro, 10 cpus, macOS 26.0.1, shared laptop (load average 5 to 35 during the run), Docker VM 8 GB RAM, 10 cpus |
| Docker | Compose project `r4stack`; ports `API 18000`, `MLFLOW 15001`, `OLLAMA 21434`, `GRAFANA 13000`, `PROMETHEUS 19090`, `POSTGRES 15432` exported in the shell. Other agents' containers were running and untouched |
| Secrets | no `.env` read or created; strong prod secrets were generated into an env file in the scratchpad and passed by `set -a; . file`. No paid API key, no cost |
| Mode | `PROVIDER=fake` except item 1 (`real`, prod guards only) and item 6 (`real`, local Ollama `llama3.2:3b-instruct-q4_K_M`) |

## Verdict

Boot guards, the loaded `make up`, the MLflow catch-up and the observability profile all pass. The two blockers are
in the parts earlier rounds could not reach: the web UI cannot commit a freshly staged version, and the real model
path does not work through compose as shipped (`localhost` base URL). With a workaround the smallest model abstains
correctly on out-of-scope questions but exceeds the shipped 60 s timeout on in-scope answers on this hardware.

| # | Item | File | Result |
| --- | --- | --- | --- |
| 1 | `APP_ENV=prod` boot, guards, gated docs and metrics | [01-prod-boot.md](01-prod-boot.md) | PASS (guards fail closed; docs, openapi and anonymous metrics 404; `/v1/config` trimmed). Stock compose cannot boot in prod: R4-2; one placeholder gap: R4-1 |
| 2 | `make up` on a loaded host (#106) | [02-loaded-host-make-up.md](02-loaded-host-make-up.md) | PASS twice (44 s at load 16; 97 s after a 218 s no-cache build at load 35). R3-1 not reproduced |
| 3 | MLflow re-sync after restart (#103) | [03-mlflow-resync.md](03-mlflow-resync.md) | PASS: 22 of 22 synced in 30 s, no duplicate registry entries. Residual R4-3, R4-4 |
| 4 | `llm` and `obs` profiles, `make doctor`, Grafana | [04-compose-profiles.md](04-compose-profiles.md) | PASS (note profile names are `llm` and `obs`). Nits R4-5, R4-6 |
| 5 | Web UI rebuild and walkthrough | [05-web-ui.md](05-web-ui.md) | build and lint PASS; vitest 99 of 100 (R4-7); walkthrough PASS except Commit disabled for staged versions (R4-8, blocker); R4-9, R4-10 |
| 6 | Real-model quality | [06-real-model-quality.md](06-real-model-quality.md) | PARTIAL: needs a config workaround (R4-13, blocker); 5 of 5 out-of-scope abstained; 6 of 10 in-scope timed out at 60 s (R4-11); retrieval limits (R4-12) |
| 7 | Teardown | [07-teardown.md](07-teardown.md) | clean |
| | Findings | [bugs.md](bugs.md) | 13 items: 2 blockers, 5 should, 6 nits |

## Not covered

- Real-Postgres integration tests (#107, #108): another agent.
- A GPU or a larger model (qwen, gemma): only the smallest configured model was pulled, to fit 8 GB.
- The eval harness and perf runs were not re-run; `evals/` and its results were not touched.
- Browser accessibility and mobile layout.
