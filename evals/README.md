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
