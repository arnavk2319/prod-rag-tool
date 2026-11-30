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

## Full suite and per-model runs (T-031)

`evals/golden_proposed/full.yaml` (proposed, human promotes to `evals/golden/full.yaml`) holds 168
cases, 24 per class: all 66 smoke cases (verbatim, original split, `origin: smoke`) plus 102
template cases (`origin: template`) whose gold chunks and expected values come from the approved
`evals/golden/corpus.yaml`. Regenerate with `uv run python -m evals.gen_full` (deterministic; the
file is not hand edited). Once `golden/full.yaml` is promoted the generator refuses to write
(exit 1); tests then compare `gen_full.build()` against the active file.

Split rule: smoke cases keep their smoke split; a template case is `gate` when
`sha256("full-split-v1:" + id)[0] % 10 < 6`, else `tune`. It depends on the id only. Tuning may read
`tune` only; `gate` is reported and never tuned on. Currently 100 gate / 68 tune.

- `make eval-full` (= `uv run python -m evals.run --suite full`) runs `fake-extractive` only and
  writes `evals/results/full/fake-extractive.json` (byte-identical on rerun) and
  `human_review_sample.md` (20 gate cases drawn with seed 20261129, for the Gate C review).
- `make eval-full-real MODEL=qwen` runs one Ollama model (chain: model, then `fake-extractive`) and
  writes `evals/results/full/<model>.json` with tag, Ollama image, hardware, date, load note. Needs a
  reachable Ollama; it is never started by `make eval-full`.
- Each file has per-case `served_model`, per-class Wilson 95% intervals, schema-valid / verify-fail /
  fallback rates, p50/p95 latency, and pass/fail against the active table (`threshold_checks`) and the
  proposed per-model table in `evals/thresholds.proposed.json` (`proposed_per_model_checks`).
  Below-threshold metrics are reported as failing, never tuned.

**No real-model result exists yet.** T-022 real-model measurements are pending (Ollama on CPU in
Docker was too slow and is parked), so `evals/results/full/` holds fake-extractive only, which is
mechanism proof, not model quality. The proposed per-model thresholds are the same generation
thresholds for every model; relaxations must come from a measured run and a human decision. The
fake run currently fails `abstain_recall` (0.733 on gate), reported as is.

For the fake-only chain, `fallback_rate` (1.0), latency (0) and token figures are trivial by construction and are not a quality signal.
