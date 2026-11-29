# ADR-0009: MLflow prompt registry and eval run logging (T-028)

Status: accepted (T-028). Note: the ticket names this ADR-0005, but ADR-0005..0008 are taken on dev, so it is ADR-0009. Builds on ADR-0006 (`rag-index-policy` registered model, `adapters/mlflow_mirror.py`, which stays separate).

## Context

Prompts live in `prompts/*.md`. T-028 needs versioned prompts, a promotion step gated by evals, and eval runs tracked in MLflow, without making serving depend on MLflow. Verified against pinned `mlflow==3.18.0`: the prompt registry API exists (`mlflow.genai.register_prompt`, `set_prompt_alias`, `delete_prompt_alias`, `load_prompt("prompts:/name@champion")`, `search_prompts`, and `MlflowClient.get_prompt_version_by_alias`). Verified end to end on sqlite and file stores. A plain `file://` store raises in 3.18 unless `MLFLOW_ALLOW_FILE_STORE=true`; `sqlite:///` works without it.

## Decisions

1. **Prompts.** Files `prompts/*.md` remain the source of truth. CLI `rag-registry register` registers each file as an MLflow prompt version (template = file text; tags `file`, `file_sha256`). Idempotent: skipped when any existing version has the same `file_sha256`. `rag-registry promote NAME VERSION` sets alias `champion` in MLflow.
2. **`registry_pointers`, no schema change.** Row name = prompt name (e.g. `rag-answer`), `prompt_version` = MLflow version string; `model_id` and `chain_version` untouched. `canary_percent` is forced to 0 (the admin PUT body has no canary field and every write resets it to 0; embedder/index registered models are not implemented).
3. **`registry_sync`** (CLI `rag-registry sync NAME`, admin `PUT /v1/admin/registry/pointers`). Refuses a version unless a `gate_runs` row with `kind = 'prompt:NAME@VERSION'` (free-text column, no schema change) exists with `passed = true` and finite, numeric, non-empty metrics (reuses the `SqlEvalRuns` rule). It then upserts the pointer and appends an audit row via `audit_append` (action `admin.registry.pointer_set`, detail: name, old, new; no prompt text) in the same transaction. CLI sync reads the `champion` alias from MLflow; admin PUT takes the version in the body and never calls MLflow, so admin writes do not need MLflow.
4. **Serving** reads only Postgres `registry_pointers` through a `PointerCache`: TTL 15 s, last-known-good on any read error (also served while Postgres reads fail). It never imports or calls MLflow. The pointer is recorded in the trace as `versions.registry_prompt`. Prompt text still comes from the image's `prompts/` file, so MLflow down or a missing pointer changes nothing.
5. **Eval run logging.** Every `evals.run` (smoke, gate, full) logs an MLflow run in experiment `rag-evals` when `MLFLOW_TRACKING_URI` is set. Params: suite, versions, golden sha256, thresholds sha256, served_model, git sha. Metrics: finite numbers only. Tag `thresholds_passed`. Artifact: report JSON with per-case served_model (already PII-free; secrets never logged). Skippable with an empty URI; it never raises, never changes the exit code or `latest.json` (keeps CI exact-match determinism).
6. **Environments.** Tests and CI use a sqlite tracking URI (no `MLFLOW_ALLOW_FILE_STORE` opt-out). Compose keeps the Postgres backend with `--serve-artifacts` (D-14).

## Alternatives rejected

- Tags/artifacts fallback for prompts: unnecessary, the native API works on 3.18.
- Serving reads MLflow: couples availability and latency to the tracking server.
- New column on `gate_runs` or `registry_pointers`: needs migration approval; the free-text `kind` convention avoids it.

## Consequences

- Serving availability is independent of MLflow; promotion is gated by a recorded passing gate run and audited.
- MLflow failures during eval logging are swallowed (logged as warnings), so tracking is best-effort.
- Pointer freshness is bounded by the 15 s TTL, and longer when Postgres reads fail (last-known-good).
- Risk: API drift on MLflow upgrade. An integration test against a sqlite store pins the behavior.
- Risk: the `kind = 'prompt:NAME@VERSION'` binding is soft. A follow-up could add a `prompt_version` column (needs migration approval).
- Cost: no new dependency or infra; MLflow is already pinned and deployed.
