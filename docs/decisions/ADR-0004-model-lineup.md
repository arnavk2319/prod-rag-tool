# ADR-0004 Local model lineup (DRAFT)
Status: proposed (draft; finalised after the T-022 real run)

Note: the number 0004 clashes with `ADR-0004-api-contract-and-versioning.md`. The requested filename is kept; renumber at finalisation if wanted.

## Context
T-022 runs the generation chain against real local models instead of fakes. Constraints: no paid LLMs, CPU-only inference inside Docker Desktop on an Apple M2 Pro (no GPU), Docker memory 8 GB, Ollama `mem_limit` 5 GB, and `OLLAMA_MAX_LOADED_MODELS=1` (compose.yaml, ollama 0.12.6). Structured output goes through the OpenAI-compatible `response_format` json_schema in `src/rag_platform/llm/provider.py`; whether Ollama enforces it for these models is unconfirmed until the run.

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

## Measured results
<!-- RESULTS -->

## Confirmations
<!-- CONFIRMATIONS -->

## Swap proposals
<!-- SWAPS -->
