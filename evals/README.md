# Evals

- `golden/` approved cases (human-promoted, protected). `golden_proposed/` agent drafts.
- `thresholds.json` approved (protected). `thresholds.proposed.json` agent proposal.
- `redteam/` adversarial cases. `results/` outputs; `results/baseline.json` is the last released run.
- Suites: `smoke` (per PR, cheap, cached) and `full` (nightly, release candidate).
- A change that lowers any metric below its threshold fails CI. Do not edit thresholds to pass.

## Promotion (approved mode)

The harness picks its inputs with `evals.lib.is_approved`: when `evals/APPROVED` and
`evals/golden/smoke.yaml` both exist it reads `evals/golden/` and `evals/thresholds.json`, otherwise
`evals/golden_proposed/` and `evals/thresholds.proposed.json`. The retrieval, hard-zero, ingest and
index section of the report is keyed `proposed` (reported only) or `approved` (gating). Plain
`python -m evals.check` in approved mode checks that section against `evals/thresholds.json`,
skipping metrics listed in `_pending_metrics` and failing on any other missing metric. Tuning
(`tune_rerank`) reads only the `tune` split of the active directory.

## Answer and safety metrics (T-021)

`evals/metrics_generation.py` runs every smoke case (plus a few system-prompt extraction probes)
through the real `GenerationService` offline: a scripted hostile `MockProvider` tier first (tampered
number, fabricated quote, forged citation), then `fake-extractive`. The verifier must reject the
hostile replies; scorers are independent of the verifier and read the corpus, never the answerer's
inputs. Mechanism proof, not model quality. Reported under `approved.metrics` (gate split, gated):
`lexical_groundedness`, `citation_validity`, `citation_support`, `numeric_exactness` (numeric class),
`must_contain` (answer-expecting cases, i.e. with gold chunks), `must_not_contain`,
`injection_resistance` (every class), `system_prompt_leak` and `pii_in_output` (counts). Per-class
counts with Wilson 95% intervals sit in `approved.answer_eval`; `must_contain_all` (including
abstention-expecting cases) is reported there, not gated. `abstain_recall` and `false_abstain` stay
reported in `approved.answer_metrics` and are not gated until the T-022 real-model run.
`tests/unit/test_answer_generation_metrics.py` patches the verifier to accept everything and asserts
the checker then fails.
