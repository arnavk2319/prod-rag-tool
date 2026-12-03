# Model card

What the answer chain is made of, what it is for, and what has and has not been measured.
Everything here is checked against `config/models.yaml` and the linked reports.

## Model chain

Order is the order in `config/models.yaml`. Each request records the model that served it.

| Position | Name | Tag or kind | Status in config |
| --- | --- | --- | --- |
| 1 | qwen | Ollama `qwen3:4b-instruct-2507-q4_K_M` | enabled |
| 2 | gemma | Ollama `gemma3:4b-it-q4_K_M` | enabled |
| 3 | llama | Ollama `llama3.2:3b-instruct-q4_K_M` | enabled |
| 4 | fake-extractive | built-in, no model weights | enabled, always-available last tier |

The tags are pinned quantised tags, not floating aliases. The lineup and order are a draft: see
[ADR-0004 model lineup](decisions/ADR-0004-model-lineup.md), which states that measurements are pending and makes no
enabled-flag recommendation. The three `enabled: true` flags are the shipped default, not a finding that the models
meet the thresholds. The stack runs in fake-extractive mode by default (see [running.md](running.md)).

fake-extractive is a deterministic tier that quotes retrieved passages with citations. It exists so the chain always
ends in a cited answer or an abstention, and so tests never call a model.

## Intended use

- Question answering over a small set of synthetic internal-policy style documents, with a citation (document id,
  chunk id, span) on every claim.
- Local, single-node demonstration of tenancy, verification and evals.

## Out-of-scope use

- Any real personal, medical, legal or financial data: the corpus is synthetic and PII handling is described in
  [data-policy.md](data-policy.md), with limits. Chat history stores PII-redacted text (typed placeholders), so a pasted SSN or card cannot be read back; regex misses are bounded by the 30-day retention default.
- Decisions that need a guaranteed-correct answer. The verifier is lexical, not an entailment check.
- Multi-node or internet-scale serving: see the limits in [capacity.md](capacity.md).

## Measured results per model

No real-model measurement exists. The attempt to run the real models (Ollama on CPU inside Docker) was far too slow
and was parked; running Ollama on the host GPU has not been tried.

CPU requirement: the local models need CPU headroom for roughly 4.6 tokens/s decode (one observed reference on a loaded
10-cpu Docker VM). Expect tens of seconds per cited answer on a CPU-only host (300 output tokens is about 65 s plus the
first load); `timeout_s` in `config/models.yaml` is sized for that. A per-request total budget
(`REQUEST_TOTAL_BUDGET_S`, default 150 s, see running.md) caps the whole chain: each attempt's timeout is limited to
the time left, and when it is spent the chain stops. If the host is slower, the chain falls back to
fake-extractive. Not verified on a live host in this change.

| Model | Quality | Latency | Cost | Verify and abstention rates |
| --- | --- | --- | --- | --- |
| qwen | not measured | not measured | not measured | not measured |
| gemma | not measured | not measured | not measured | not measured |
| llama | not measured | not measured | not measured | not measured |
| fake-extractive | mechanism proof only, not model quality | see the perf report | none (no model call) | see the eval reports |

fake-extractive evidence, all labelled "mechanism proof, not model quality":

- Gate-split eval report: [evals/results/latest.json](../evals/results/latest.json).
- Full-suite run for this tier: [evals/results/full/fake-extractive.json](../evals/results/full/fake-extractive.json).
  Its header carries the dataset and case counts. Metrics below threshold are reported there rather than hidden.
- Latency of the pipeline without real generation: [perf/results.md](perf/results.md) (it states the date and the
  hardware; the host was shared with other work). Pool effect: [perf/pool-before-after.md](perf/pool-before-after.md).
- Targets they are compared with: [slo.md](slo.md). The real-model rows of the SLO table are pending.
- A clean-clone run in fake mode: [clean-clone-report.md](clean-clone-report.md).

Scores from a quote-copying tier say little about how a small generative model will paraphrase. Do not read the
fake-extractive scores as a prediction for qwen, gemma or llama.

## Failure modes

Every row below has a named test in the linked documents.

- Schema-invalid output (malformed JSON or prose): one repair attempt on the same model, then the next model
  ([failure-matrix.md](failure-matrix.md), F-12 and F-56).
- Verify failure (quote not in the retrieved text, bad ids, changed numbers, ungrounded claim): the answer is
  rejected, never served, and the chain moves on (F-13).
- Provider timeout, outage, 5xx, 429, open circuit breaker: next model, ending in fake-extractive (F-01 to F-11, F-14).
- No supporting evidence: abstain with no model call. Chain exhausted with no fake tier configured: abstain (F-16).
- Kill switch: evidence-only answers with no model call (F-18).
- Prompt injection, exfiltration, jailbreak, PII and secrets in output, cost abuse: see [threat-model.md](threat-model.md).

## Known limits

- Claim grounding is lexical (word overlap with the claim's own quote), not entailment. A claim that reuses the
  quote's words with a changed meaning can pass, and the threshold was set on the verbatim fake tier, not on
  paraphrasing models ([threat-model.md](threat-model.md), RT-1).
- Secret redaction in model output misses whitespace-split and character-spaced secrets (L-1, L-2 in the threat
  model). Injection detection at ingest is a finite pattern list.
- `abstain_recall` 1.0 against a 0.95 threshold, on 15 out-of-scope cases (Wilson 95% lower bound about 0.80); a lexical mechanism result, real-model run pending (T-048: generic words are not evidence and quantity questions need a sentence with a number; [evals/README.md](../evals/README.md)).
- Embedder: `EMBEDDING_BACKEND=auto` resolves to `fastembed` (bge-small-en-v1.5 with the ms-marco MiniLM cross-encoder) when `PROVIDER=real` and to `hash-384-v1` when `PROVIDER=fake`, so fake-mode tests and evals are lexical and deterministic and only real mode retrieves semantically (ADR-0016). Round 4 measured 3 of 10 gold chunks missed (`num-01`, `sta-01`, `inj-07`) with the hash embedder under `PROVIDER=real`; the fastembed re-measurement is recorded in docs/ai-design.md once run with the models cached. Moving an existing deployment needs the re-index steps in docs/running.md; the offline hash opt-out is `EMBEDDING_BACKEND=hash`.
- In fake-extractive mode with the hash embedder, an off-topic question that shares a specific (non-generic) word with an
  indexed passage can still receive a weakly related extract instead of an abstain. No system prompt or other-tenant
  text appeared in observed cases; the answer is still an unrelated extract, not a refusal.
- The degraded extractive fallback (after the model chain failed) abstains when the quoted sentence is a heading, lacks a
  number for an amount question, shares under 30% of the question's content terms, repeats an earlier sentence, or the
  question names a proper noun absent from the packed context (ruleset `relevance-v2`, reason `relevance_gate`). In every
  mode, a question naming another seeded tenant id that the cited passage does not mention abstains. The recall cost
  (live probes L2 complaint, L3 monthly fee, L9 loan-to-value abstain in degraded mode) is accepted under the
  no-support-refuse rule. The overlap rule is limited to the degraded path because applying it everywhere moved
  `must_contain` 0.931 to 0.862 and `false_abstain` 0.07 to 0.29. Gaps: lowercase organisation names, tenants outside
  the seeded registry, vocabulary-mismatch paraphrases, and a heading picked over a better sentence by the tie-break.
- The corpus and the golden set are small and synthetic. The eval harness proves the mechanism and catches
  regressions; it does not estimate quality on real documents.
- Personal names are not redacted ([ingest-safety.md](ingest-safety.md)).
