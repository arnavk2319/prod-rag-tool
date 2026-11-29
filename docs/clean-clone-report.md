# Clean-clone report

Evidence that a fresh clone runs end to end with one command sequence. Produced by `scripts/clean_clone_test.sh`.

## Run 2026-11-29 (final, `WITH_OBS=1`, after ADR-0010; partly cold)
- Hardware: Apple silicon (arm64), 10 CPUs, Docker Desktop 28.5.1 with 7 GB memory; macOS (Darwin 25.0.0).
- Mode: `PROVIDER=fake` (fake-extractive answers, hash embedder). No real model was used; no real-model result is claimed.
- Sequence in a temp clone, own compose project, free ports: `cp .env.example .env`, `make doctor`, `make up`
  (writes `.secrets/rag_owner_dsn`, starts api, worker, `dbadmin`, postgres, redis, mlflow), `make up-obs`, `make seed`,
  `make seed` again, `make demo`, URL checks, `make clean`.
- Result: PASS in 1978 s with `CLEAN_CLONE_MAX_S=3000` (the default 1500 s would have failed it). This run was
  partly cold: the dependency layer was rebuilt after the branch merged the latest `dev`. The earlier pre-ADR-0010
  run on a warm cache took 383 s; that is the only warm-cache figure measured, and it predates `dbadmin`. `make seed`: `ingested 18/18 documents, committed iv-...`; second run `unchanged`.
- Commit, rollback and partition creation work with no owner credential in the api or worker container: the owner
  DSN exists only as the file secret mounted into `dbadmin`.
- `make demo`: 7/7 steps PASS. URL checks, all HTTP 200: API `/healthz` and `/docs`, MLflow `/health`, Grafana
  `/api/health`, Prometheus `/-/ready`; the transcript prints each of those four URLs.
- `make clean` left no containers or volumes for the project.
- Used `CLEAN_CLONE_OVERLAY=1` because the branch was not committed.

## Cold build
The first run on an empty Docker cache failed the 1500 s default limit: it took 2154 s, almost all of it building
the image (dependency install about 8 minutes, layer export several minutes). Allow `CLEAN_CLONE_MAX_S=3000` or
more for a cold run; a warm run measured 383 s before ADR-0010 was added.

## Not run
- `make up-llm` variant: no models available here (Ollama on CPU in Docker is too slow on this machine). The
  script supports it with `WITH_LLM=1`; run it on a machine that has the models and save the transcript.
- The web UI is a separate app (`web/`), not a compose service, so no UI URL is checked.

## Findings from the first runs
- The compose worker was an idle placeholder, so uploads were never processed; it now runs `python -m rag_platform.worker`.
- A staged version must extend the live one for commit to accept it, so the worker's base version is the live alias
  and `make seed` commits one version per document.
- Owner-only work (partition DDL, the cross-tenant gate count, retention, audit verify) now runs in the `dbadmin`
  service over a signed Redis channel (ADR-0010); the api and worker hold no owner credential.
- MLflow registry mirroring (best effort) logs timeouts or errors from the host during `make seed`; it does not fail the seed.
