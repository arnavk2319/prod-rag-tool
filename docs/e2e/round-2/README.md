# End-to-end test evidence, round 2

Round 2 re-runs all nine layers of [round 1](https://github.com/arnavk2319/prod-rag-tool/pull/91) against an
integration of `dev` plus the four open fix PRs, and checks each fix with before and after evidence.

Dependency: the round 1 evidence (`docs/e2e/round-1/`, `docs/e2e/README.md`) lives in PR #91, which was not merged
into `dev` when this round was written. Round 1 numbers quoted here come from `docs/e2e/round-1/bugs.md` and the
layer files of that PR. When #91 merges, `docs/e2e/README.md` should get a "Round 2" section that links here.

## What was tested

| Item | Value |
| --- | --- |
| Date | 2026-11-30 |
| `dev` tip | `23485bb483ddfde21528af8e72653f175d55784f` |
| Merged on top, in this order | PR #92 `fix/e2e-docs-nits` `32da6d15077e2286a34b9bc5215c0f87831c47f0`; PR #93 `fix/worker-poll-mlflow` `3299a14da8a84047436f3e378d9b8cc2d4107b3c`; PR #94 `fix/chats-title-idempotency-cache` `489ab82cdd933543f1989be4e2f8434ab106cf85`; PR #95 `fix/staged-index-commit` `a46fd2114d93b5aa0409b35838f50501c631382b` |
| Integration commit (local only, never pushed) | `1ba4bc6e1c3c14d2a21650f451db143d801cd4c5` on `e2e/round-2-integration` |
| Conflicts | none for #92 and #93. #94 and #95 each conflict with `dev` and with each other in `evals/results/latest.json` and `evals/results/full/fake-extractive.json` (generated files), and #94 in `docs/api-contract.md` (kept both sides). Resolved by taking one side of the generated files and regenerating them with `make eval` and `make eval-full` (the output was identical on the second run, `git status` clean). Whoever merges these PRs will hit the same two eval-result conflicts. |
| Host | Apple M2 Pro, 10 cpus, macOS 26.0.1, shared laptop, load average 11 to 13 for the whole run |
| Docker | 28.5.1, Compose 2.40.3 |
| Compose project | `e2er2`; MLflow and Ollama host ports overridden through the shell (`MLFLOW_PORT=15001`, `OLLAMA_PORT=21434`) because 5000 (AirPlay Receiver) and 11434 (host Ollama) were taken by non-project listeners |
| Mode | `PROVIDER=fake`: fake-extractive answers, hash embedder. Nothing here is a claim about real-model answer quality, latency or cost |

## Verdict

| Fix (PR) | Round 2 result |
| --- | --- |
| Staged index: every upload becomes retrievable (#95) | VERIFIED. 10 uploads across both tenants, committed in scrambled order, all `live` and retrievable; rebase audit entries present |
| Worker poll latency (#93) | VERIFIED. Pickup 0.1 to 1.2 s, no `ingest_worker_error`, seed 62 s instead of 187 s |
| MLflow mirror (#93) | NOT VERIFIED, still failing: `mlflow_synced` false on every version, 36 seed failures, 17 worker failures; the new source URI is rejected by the MLflow server. Duplicate-key noise fell from 52 to 2 |
| Chat title, `create_chat` idempotency (#94) | VERIFIED |
| Answer cache observable (#94) | VERIFIED with the documented `LLM_MODELS_CONFIG` setup (miss then hit, trace and metric agree); default stack stays `miss` as documented |
| Docs fixes (#92) | VERIFIED for every statement spot-checked |

## Index

| Layer | File | Verdict |
| --- | --- | --- |
| 1 Install | [01-install.md](01-install.md) | Pass after the documented port override; doctor now explains the clash |
| 2 Auth | [02-auth.md](02-auth.md) | Pass |
| 3 Ingestion | [03-ingestion.md](03-ingestion.md) | Pass; the round 1 blocker is gone; worker latency fixed |
| 4 Retrieval, tenancy, delete | [04-retrieval.md](04-retrieval.md) | Pass |
| 5 Generation, chats, cache | [05-generation.md](05-generation.md) | Pass |
| 6 Traces, audit, admin | [06-observability-admin.md](06-observability-admin.md) | Pass except the MLflow mirror |
| 7 Quality gates | [07-quality-gates.md](07-quality-gates.md) | Gates pass; full suite 3698 passed, 4 failed (3 reproducible) |
| 8 Web UI | [08-web-ui.md](08-web-ui.md) | Built bundle works when served with the API on one origin; still not part of the stack |
| 9 Teardown | [09-teardown.md](09-teardown.md) | Clean |
| Fix verification | [10-fix-verification.md](10-fix-verification.md) | Before and after for each fix |
| Findings | [bugs.md](bugs.md) | 9 items: the MLflow mirror (R2-1), a failing check on PR #95 (R2-7), a stale test on `dev` (R2-8), 6 minor |

Secrets are masked: the dev seed password, tokens, and database passwords are written as placeholders.
