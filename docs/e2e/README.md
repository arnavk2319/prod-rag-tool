# End-to-end test evidence

Evidence from running the project the way a new user would: clean clone, README quick start, then each layer of
the system through its API. One folder per round; round 1 is in [round-1/](round-1/).

## Round 1

| Item | Value |
| --- | --- |
| Date | 2026-11-30 |
| Commit tested | `23485bb483ddfde21528af8e72653f175d55784f` (tip of `dev`) |
| Host | Apple M2 Pro, 10 cpus, macOS 26.0.1 (Darwin 25.0.0, arm64), shared laptop, load average 4 to 16 during the run |
| Docker | 28.5.1, Compose v2.40.3, Docker memory 7.7 GiB |
| Compose project | `e2er1` (unique), MLflow and Ollama host ports overridden through the shell because 5000 and 11434 were taken by non-project listeners |
| Mode | `PROVIDER=fake` (fake-extractive answers, hash embedder). No real model ran, so nothing here is a claim about real-model answer quality, latency or cost |

### Caveat on scope

Quality numbers (evals, perf) describe the deterministic offline pipeline only. The optional Ollama profile
(`make up-llm`), Grafana and Prometheus (`make up-obs`), `APP_ENV=prod` behaviour and the web UI were not run.

### Index

| Layer | File | Verdict |
| --- | --- | --- |
| 1 Install | [01-install.md](round-1/01-install.md) | Works after a port override; slow cold build; worker and MLflow errors in logs |
| 2 Auth | [02-auth.md](round-1/02-auth.md) | Pass |
| 3 Ingestion | [03-ingestion.md](round-1/03-ingestion.md) | Pass except concurrent uploads cannot all be committed (blocker) and worker latency |
| 4 Retrieval, tenancy, delete | [04-retrieval.md](round-1/04-retrieval.md) | Pass (isolation, ACL, delete) |
| 5 Generation | [05-generation.md](round-1/05-generation.md) | Pass except chat title, create_chat idempotency; cache hit not observable |
| 6 Traces, audit, admin | [06-observability-admin.md](round-1/06-observability-admin.md) | Pass; MLflow sync and audit CLI caveats |
| 7 Quality gates | [07-quality-gates.md](round-1/07-quality-gates.md) | Gates pass; cache-hit perf row fails (known) |
| 8 Web UI | [08-web-ui.md](round-1/08-web-ui.md) | Not served; not exercised |
| 9 Teardown | [09-teardown.md](round-1/09-teardown.md) | Clean |
| Findings | [bugs.md](round-1/bugs.md) | 16 items, see the table (1 blocker) |

Secrets are masked: the dev seed password and all tokens are omitted.

## Later rounds

- Round 2: [round-2/README.md](round-2/README.md)
- Round 3: [round-3/README.md](round-3/README.md)

## Later rounds

See [round-2](round-2/README.md), [round-3](round-3/README.md) and [round-4](round-4/README.md) (prod boot, loaded host, MLflow re-sync, profiles, web UI and a real local model).
