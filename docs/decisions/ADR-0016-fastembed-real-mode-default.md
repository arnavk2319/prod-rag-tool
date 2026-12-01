# ADR-0016 fastembed as the real-mode embedder default
Status: accepted
Implements the "later ticket" of ADR-0015 (T-067). Builds on ADR-0002 (index versioning, tenancy) and ADR-0006 (policy gate).

## Context
`PROVIDER=real` still embeds with `hash-384-v1@1` because `EMBEDDING_BACKEND` defaults to `hash`. Round 4 missed 3 of 10 gold
chunks (num-01, sta-01, inj-07; finding R4-12). `FastembedEmbedder` (bge-small-en-v1.5, 384d) and `FastembedReranker`
(ms-marco-MiniLM-L-6-v2) exist, fastembed 0.9.1 is pinned, and 384d matches the column, so no migration. The cross-encoder
score scale differs from the lexical reranker, so `RERANK_MIN_SCORE` (default 0.0; tuned value 0.2 in
`evals/tuning/rerank_min_score.json` was chosen for the lexical reranker) must be re-tuned.

## Decision
**1. Default backend.** `EMBEDDING_BACKEND` becomes `auto | hash | fastembed`, default `auto`. `auto` resolves to
`fastembed` when `PROVIDER=real` and `hash` when `PROVIDER=fake`. An explicit `hash` or `fastembed` always wins. Resolution
lives in one helper (`resolve_embedding_backend(settings)`) used by `build_embedder`, `build_reranker`, the worker and the
status doc, so the embedder and reranker can never disagree. Fake mode, unit tests, CI and `make eval` stay on
`hash-384-v1` (offline, deterministic). The reranker follows the backend (lexical with hash, cross-encoder with fastembed).

**2. Versions, re-index, rollback.** Embedder id is the model name, `embedder_version` is bumped from `"1"` to a pinned
string `"fastembed-0.9.1"` for the fastembed path (hash stays `"1"`), so every chunk records the new embedding model and
the policy hash changes. Moving a deployment is a normal ADR-0006 flow, no new code path:
declare a policy `change_kind=embedder` (plus `reranker` when it changes) with a reason, full rebuild (copy-forward
forbidden), `verify()` (single model, dim 384), data gate, linked eval run with no failed metric, then commit swaps the
`champion` alias. The old version stays serving until commit. Ingest stays idempotent (content hash per doc version) and
delete/re-index per `docs/data-policy.md` is unchanged. Rollback = policy `committed -> rolled_back`, alias returns to the
previous version, and `EMBEDDING_BACKEND=hash` restores matching query embedding. Query and index embedder must match: the
serving path reads the policy's embedder id for the active version and refuses (retrieval-unavailable, degraded flag) on
mismatch instead of returning results from another space. The check runs after the search (the live version is only known
then): one retrieval is wasted, its result is discarded, and nothing from it is returned, traced or logged. This is a deliberate
deviation from "refuse before searching". Tenant/ACL filters, RLS and the query SQL are untouched.

**3. RERANK_MIN_SCORE and evals.** Re-tune only with `python -m evals.tune_rerank` on the `tune` split, run with the
fastembed backend, writing `evals/tuning/rerank_min_score.json` (agent-writable, not a protected path). The gate split is
reported, never tuned on. Make the tuning file backend-aware (`rerank_min_score` per reranker id, falling back to the
current value for lexical) so hash and fastembed each keep their own threshold; `Settings.rerank_min_score` env override
still wins. The PR table: run `evals.metrics_retrieval` twice on the same split (backend `hash` = before, `fastembed` =
after), same code, and attach recall@k, MRR, abstain and the 10 gold chunk ranks (num-01, sta-01, inj-07 called out).
`evals/golden/` and `evals/thresholds.json` are not touched. If the fastembed numbers fail a current threshold, the ticket
fails and the fix is code or retuning. If the human judges a threshold must move (for example it was calibrated on hash
behaviour), the agent writes `evals/thresholds.proposed.json` with the numbers and the human copies it over (Gate A2).
The same applies to a golden change; the agent proposes in `evals/golden_proposed/` only.

**4. Model cache and first start.** Weights (about 130 MB embedder plus about 90 MB reranker) are baked into the app image at build
time by a one-line `python -c` warm-up step with `FASTEMBED_CACHE_PATH=/opt/fastembed` (image layer, no runtime download in
the common case), and compose mounts a named volume at the same path so a rebuilt image or a custom model reuses it. Models
still load lazily, but a startup warm-up (api and worker lifespan) loads both models from cache before `/ready` reports ready,
so no request ever pays a download or cold load. Offline or missing cache in real mode: **fail closed**. Readiness fails with a
clear reason, ingest jobs fail without writing chunks, and chat returns the existing degraded/unavailable response. Falling back
to hash would silently embed queries in a different space than a fastembed index (garbage ranks, wrong "I don't know"), or write
mixed-model chunks that `verify()` rejects. Operators who want offline hash set `EMBEDDING_BACKEND=hash` explicitly (a visible choice,
recorded in the policy). The degraded flag is therefore `retrieval_unavailable`, never a quiet quality drop. Download in
the request path is disabled by warming in the lifespan and, with the baked cache, by `HF_HUB_OFFLINE=1` in the image env.

## Alternatives
- Silent hash fallback with a degraded flag: rejected (query/index space mismatch, mixed models).
- Runtime download on first request: rejected (latency, SLO, network dependence in the request path).
- Keep default `hash` and require explicit env: rejected, it is the R4-12 bug.
- Ollama embeddings: rejected in ADR-0015 (768d, migration, memory).
- Per-request backend switch: rejected, one backend per deployment keeps indexes consistent.

## Consequences (cost, risk, reversibility)
- Cost: no paid API. One CPU re-embed of the corpus; about 220 MB image growth; RAM about 0.5 GB per process (api and worker both warm).
- Risks: image size and cold start (warm-up in lifespan); 8 GB host shared with Ollama; cross-encoder latency raises p95
  (measure against `docs/slo.md`, cap candidates with the existing top-k); threshold calibrated on hash may fail on fastembed
  (handled by the proposal path); an operator forgetting to re-index after flipping the default (mitigated by the mismatch
  refusal and the runbook step); `.env` containing a stale `EMBEDDING_BACKEND=fake` still fails validation (existing test).
- Reversible: set `EMBEDDING_BACKEND=hash`, roll back the policy, no schema change.

## Test plan
Unit (offline, stubbed fastembed): resolver matrix (fake/real x auto/hash/fastembed); default settings test updated
(`auto`); `embedder_version` per backend; reranker follows backend; mismatch refusal; fail-closed readiness and ingest when the
model loader raises; no network call at import or in request path; tuning file per-reranker lookup and fallback; tune uses
only the tune split. Integration (existing harness): re-index idempotent (twice = same rows), delete, cross-tenant leakage
test unchanged and passing. Real-model tests stay opt-in via the existing `_require_cached` skip (never download in CI).
Manual/eval: before/after table on the 10 gold chunks with real cache.

## Implementer checklist
1. `src/rag_platform/settings.py`: `embedding_backend: Literal["auto","hash","fastembed"] = "auto"`; keep the stale-value rejection.
2. `src/rag_platform/adapters/embedders.py`: add `resolve_embedding_backend(settings)`; use it in `build_embedder`/`build_reranker`; expose embedder id and version `"fastembed-0.9.1"`; add `warm_up()` that loads both models and raises a typed `EmbedderUnavailable`.
3. `src/rag_platform/services/ingest/pipeline.py` (line ~113) and `worker/wiring.py`: take `embedder_version` from the built embedder; policy `change_kind=embedder` path unchanged; ingest fails closed on `EmbedderUnavailable`.
4. Retrieval/chat path (`api/chat_deps.py`, readiness endpoint, `api/admin_deps.py`): warm-up in lifespan, `/ready` false with reason, embedder-vs-active-policy mismatch returns the degraded/unavailable response with the `retrieval_unavailable` flag, trace records embedder and reranker ids.
5. `evals/tune_rerank.py`, `evals/metrics_retrieval.py` (TUNING_FILE), `evals/tuning/rerank_min_score.json`: per-reranker-id threshold, tune split only; run for fastembed and commit the file; add a before/after script mode (`--backend hash|fastembed`) that prints the table. No edits to `evals/golden/` or `evals/thresholds.json`; propose via `evals/thresholds.proposed.json` only if needed and tell the human.
6. Image/compose (Dockerfile and compose files are agent-editable unless under `.github/`): bake models with `FASTEMBED_CACHE_PATH=/opt/fastembed`, named volume, `HF_HUB_OFFLINE=1` after baking; keep fake-mode CI image path working (build arg to skip bake if the image is shared).
7. `scripts/status_doc.py` lines ~199-202: describe auto resolution and that the reranker is wired.
8. Docs: `docs/ai-design.md` (embedder, reranker, rationale one line each), `docs/model-card.md`, `docs/running.md` (re-index steps, rollback), `docs/runbook.md` (fail-closed symptoms, offline hash opt-out), ADR-0015 status to "superseded in part by ADR-0016". Add ADR-0016 to git (`git add docs/decisions/ADR-0016-fastembed-real-mode-default.md`; the repo test requires tracked ADRs).
9. Tests per the plan above; update `tests/unit/test_settings.py` (default `auto`) and `tests/unit/test_embedders*.py`.
10. No new dependency (fastembed 0.9.1 pinned). **Human `.env.example` edit (protected):** change the `EMBEDDING_BACKEND` line to `EMBEDDING_BACKEND=auto` with comment "auto = fastembed when PROVIDER=real, hash when PROVIDER=fake; hash|fastembed forces"; ensure `FASTEMBED_CACHE_PATH` (and `FASTEMBED_THREADS`, if absent) are documented. No other new env var. Any compose-level `.env` default of `EMBEDDING_BACKEND=hash` in a real-mode `.env` must be removed by the human or it overrides auto.
