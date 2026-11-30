# ADR-0004 Local model lineup (DRAFT, MEASUREMENTS PENDING)
Status: draft. The tags below are pinned, but the lineup and order are NOT locked: no per-model
measurement exists yet, and this ADR makes no enabled-flag recommendation. T-022 stays open and
parked until the end-to-end pipeline is done (human decision).

Note: the number 0004 clashes with `ADR-0004-api-contract-and-versioning.md`. The requested filename is kept; renumber at finalisation if wanted.

## Context
T-022 runs the generation chain against real local models instead of fakes. Constraints: no paid LLMs, CPU-only inference inside Docker Desktop on an Apple M2 Pro (no GPU), Docker memory 8 GB, Ollama `mem_limit` 5 GB, and `OLLAMA_MAX_LOADED_MODELS=1` (compose.yaml, ollama 0.40.19). Structured output goes through the OpenAI-compatible `response_format` json_schema in `src/rag_platform/llm/provider.py`; whether Ollama enforces it for these models is unconfirmed until the run.

## Decision
Pin explicit quantised tags, not floating aliases, so a registry re-point cannot change results. Verified against the Ollama registry manifests on 2026-11-29.

| Position | Tag | Alias of | Size | Digest |
| --- | --- | --- | --- | --- |
| 1 | `qwen3:4b-instruct-2507-q4_K_M` | `qwen3:4b-instruct` | 2.50 GB | d97964853cd2 |
| 2 | `gemma3:4b-it-q4_K_M` | `gemma3:4b` | 3.35 GB | 8dfed7426e53 |
| 3 | `llama3.2:3b-instruct-q4_K_M` | `llama3.2:3b` | 2.02 GB | e9b8bd0e242b |
| 4 | fake-extractive | n/a | none | n/a |

Total download about 7.9 GB. Chain order: Qwen, then Gemma, then Llama, then fake-extractive as the always-available last resort. Every request records the model that served it.

Enabled-flag rule: a model gets `enabled: true` only if it meets the generation thresholds on the smoke gate split. Otherwise the run recommends `enabled: false`; the human sets the flag, not the run.

Because only one model stays loaded, a chain fallback unloads one model and loads the next. Cost is load latency on fallback requests. The run measures whether this is acceptable.

## Alternatives
- `gemma4:e4b` (6.6 GB): too big for the 5 GB Ollama limit and 8 GB Docker.
- `gemma3n:e4b` (9.8 GB): same problem, larger still.
- `qwen3.5:4b` (3.3 GB): newer; kept as the first swap candidate to evaluate later.
- `phi4-mini:3.8b`, `ministral-3:3b`: swap candidates if a model proves poor.
- Floating tags (`qwen3:4b-instruct` etc.): rejected, they are mutable aliases.
- Paid or hosted LLMs: out of scope by constraint.
- Raising `OLLAMA_MAX_LOADED_MODELS`: rejected, memory does not allow it.

## Consequences
- Reproducible runs; digests recorded here detect silent registry changes.
- Zero marginal cost; quality is bounded by small 3-4B models.
- Fallback to position 2 or 3 pays a model-swap latency penalty.
- Model changes after this ADR need a swap proposal below, then human approval.
- If json_schema is not enforced, the verify and fallback path carries the load (see Confirmations).

## Measurement method
- Hardware: Docker Desktop on Apple M2 Pro, CPU-only inference in the container, no GPU.
- Dataset: `evals/golden` smoke gate split.
- Metrics per model: schema-valid rate, verify-fail rate, fallback rate, p50 and p95 latency, tokens, abstain recall, false abstain, grounding.
- Timings count as clean only if nothing else loaded the machine during the run; otherwise flagged and rerun.
- Thresholds are the generation thresholds already defined for the eval gate; none are restated or invented here.

## Engine version
The compose pin moved from `ollama/ollama:0.12.6` to `0.40.19` (server and `ollama-pull`): the
registry manifest for `gemma3:4b-it-q4_K_M` is refused by 0.12.6 with HTTP 412 ("requires a newer
version of Ollama"). Qwen was pulled on 0.12.6 before the bump; Gemma and Llama on 0.40.19. Any
future measurement must run all three models on the same engine version.

## Measured results
Pending. No per-model result file exists, and none is claimed. `evals/real_run.py`
(`python -m evals.run --suite smoke --provider real --model <name|tag> --base-url <ollama>`)
is built and unit-tested offline, and writes `evals/results/real/<name>.json`; it has not
produced a published result.

The one observation so far (a probe, not a measurement): on this Mac, CPU-only Ollama 0.40.19 in
Docker Desktop (8 GB, 10 CPUs) loaded `qwen3:4b-instruct-2507-q4_K_M` in 210 to 266 s and
generated about 0.06 to 0.1 tok/s on a 20-token reply, with the host busy (load average 8 to 18).
Later requests, even with the model warm, and a run with `num_thread=4` did not finish within
300 to 540 s. With the 60 s call timeout the breaker opened and every case would have fallen back
to `fake-extractive`, so that run was discarded. Gemma and Llama were not run.

## Confirmations
Pending: Ollama JSON-schema constrained output, and the effect of `OLLAMA_MAX_LOADED_MODELS=1`,
are unconfirmed. The runner records a schema probe and `/api/ps` after each run for this.

## Swap proposals
None yet. To revisit when measurements resume: (a) run Ollama natively on the host (Metal GPU),
(b) a newer Ollama image or smaller `num_ctx` in Docker, (c) the swap candidates in Alternatives
if a model proves poor.

## Remaining work (ticket T-022 stays open)
Per-model runs, the results table, JSON-schema and max-loaded-models confirmations, proposed
abstain gating in `evals/thresholds.proposed.json`, and the final lineup and `enabled` flags.
