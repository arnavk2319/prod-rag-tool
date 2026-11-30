# Prod RAG Tool

**Requires Docker** (Compose v2). A retrieval-augmented generation system for a two-tenant document set: cited
answers, tenant isolation enforced in the database, guardrails with explicit refusals, and evals that gate changes.

## Quick start

```bash
git clone https://github.com/arnavk2319/prod-rag-tool.git && cd prod-rag-tool
cp .env.example .env
make doctor    # checks Docker, free ports and configuration
make up        # core stack, no model download; first build is slow (about 26 min measured cold)
make seed      # schema, roles and the synthetic corpus into committed index versions (one per document)
make demo      # scripted walkthrough: cited answer, abstain, cross-tenant check, rollback
```

`make up-llm` is optional and slow: it starts Ollama and pulls the models. It has not been run end to end here.
The stack runs in fake-extractive mode by default (deterministic extracts from retrieved text, hash embedder).
Docker memory, disk and model-download sizes are not measured; see [docs/clean-clone-report.md](docs/clean-clone-report.md).
Stop with `make down`. Setup detail: [docs/running.md](docs/running.md).

## Real versus simulated

| Part | Status |
| --- | --- |
| Documents | Synthetic corpus, two fictional tenants |
| Users | Local seeded users, no external identity provider |
| Answers | Fake-extractive by default; no real-model quality numbers exist (measurement parked) |
| Embeddings | Hash embedder in the default and gate runs |
| Topology | Single node, Docker Compose |
| Database isolation, citations, verifier, audit chain | Real code, exercised by tests |

## Known limitations

- The cache-hit p95 SLO row currently fails, see [docs/perf/results.md](docs/perf/results.md) and [docs/slo.md](docs/slo.md).
- abstain_recall on the gate split misses its target (false_abstain meets its target in the latest full suite run); reported, not gated (see `evals/results`).
- In fake-extractive mode with the hash embedder, an off-topic or injection-style question can get a weakly related extract instead of an abstain. No system prompt or other-tenant text appeared in observed cases, but the answer is not a refusal ([docs/model-card.md](docs/model-card.md)).
- The web UI (`web/`) is built into the api image under `/app/web/dist`, but the API does not serve it (`GET /` is 404 JSON). Run it separately, see [docs/running.md](docs/running.md).
- Safety-layer limits (pattern-based injection list, whitespace-split secrets not redacted): [docs/threat-model.md](docs/threat-model.md).
- Failure behaviour: [docs/failure-matrix.md](docs/failure-matrix.md).
- Parked, not built: paid provider opt-in, model router, canary rollout, streaming, S3 and SharePoint connectors, tracing collector and alert delivery.

## What I would change for production

Move to managed Postgres with replicas and a managed queue, add real identity (OIDC) and per-tenant keys, anchor
the audit chain outside the database, measure real-model quality and latency on a representative corpus before
setting SLOs, and add canary rollout with alert delivery.

## More

[REVIEW.md](REVIEW.md) (one row per claim with evidence) · [docs/decisions/](docs/decisions/) · [docs/clean-clone-report.md](docs/clean-clone-report.md)
