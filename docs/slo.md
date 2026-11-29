# SLOs (human approves at Gate A)

| Indicator | Target | How measured |
| --------- | ------ | ------------ |
| Availability | 99.5% monthly | health checks |
| p95 end-to-end latency | <= 8 s (first token <= 2 s) | perf/ + traces (real model: pending T-022 measurements) |
| Groundedness / faithfulness | >= 0.90 | evals full suite |
| Citation correctness | >= 0.95 | evals full suite |
| Cost per request | <= $0.03 | traces |
| Ingestion throughput | >= 30 docs/min | perf/ (not yet measured) |

## Performance targets (T-034)

Laptop smoke, fake provider, warm, local Postgres. They measure the pipeline excluding real
generation; real-model latency per model is reported separately and is pending the T-022
measurements. `tests/perf` and `perf/` read the thresholds from the block below.

<!-- perf-thresholds
miss_p95_ms=1500
hit_p95_ms=100
retrieval_sql_p95_ms=150
-->

| Indicator | Target |
| --------- | ------ |
| Chat cache miss p95, excluding real generation | < 1.5 s |
| Answer cache hit p95 | < 100 ms |
| Retrieval SQL p95 (sample corpus) | < 150 ms |
| Per-model latency (p50/p95) | reported, not gated |

## Measured vs target

Regenerate with `uv run python -m perf.run`. Details: `docs/perf/results.md`.

<!-- perf-results:start -->
2 run(s), last at 2026-11-29 19:19 UTC; load average start/end of the last run [12.4, 9.9, 9.7] / [12.6, 10.3, 9.9]; measured on Apple M2 Pro, 10 cpus, arm64, Darwin 25.0.0, corpus 3080 child chunks, 3080 parents (80 synthetic golden chunks plus 3000-row filler, 384d random vectors).

| Indicator | Target | Measured | Result |
| --- | --- | --- | --- |
| Chat miss p95, excl. real generation | < 1500 ms | 246.9 ms / 151.3 ms | PASS |
| Cache hit p95 | < 100 ms | 303.0 ms / 109.9 ms | FAIL |
| Retrieval SQL p95 | < 150 ms | 124.8 ms / 56.1 ms | PASS |
| Per-model latency reported | reported | pending: T-022 measurements | PENDING |
| p95 end-to-end with a real model, <= 8 s | <= 8000 ms | pending: T-022 measurements | PENDING |
| Cost per request <= $0.03 | <= $0.03 | $0 API (local models) | PASS |
| Ingestion >= 30 docs/min | >= 30 docs/min | not measured by this run | NOT MEASURED |
<!-- perf-results:end -->

How to read the table: two back-to-back runs on a 10-core M2 Pro laptop with a host load average
of 7 to 12 (desktop apps and the Docker VM; it could not be made idle), in `docs/perf/results.md`.
Measured values are shown per run, run 1 / run 2, and compared with the unscaled targets.

- Cache hit p95 FAILS the < 100 ms target in both runs (303 ms and 109.9 ms; p50 87 and 58 ms).
  HYPOTHESIS, not tested: the hit path also does the auth and label lookup, the live-version
  lookup, the chat-store write and the trace write, each on a new Postgres connection with
  `SET ROLE` and no pool. A bare connect + `SET ROLE` + `SELECT 1` measured p50 9.4 ms, max
  65.6 ms; four or five hops would be about 45 ms against a hit p50 of 58 to 87 ms, so whether
  that is "most" of it is untested. No per-hop timing of the hit path was taken. Contention is
  consistent with the p50-to-p95 gap, but run 2 had a higher host load (12.4 to 12.6) than run 1
  (7.0 to 12.4) and was faster, so load alone does not order the runs. The target was missed in
  both runs, so the table claims no pass. Fix candidate (unproven): a connection pool.
- Miss p95 and retrieval SQL p95 pass in both runs. An earlier run at host load about 12 measured
  1804 ms, 781 ms and 792 ms for miss, hit and SQL (all three failing). Its JSON was overwritten
  and cannot be reproduced from the repo; treat it as an unverified note. The SQL gap against the
  standalone test (217 ms) is likewise unexplained: contention and per-call connections are
  hypotheses only.
- `tests/perf` asserts the targets times `PERF_TEST_MARGIN` (default 3) so it stays stable on
  shared hardware; that margin is a regression guard, not an SLO claim.
- Real-model latency and the 8 s end-to-end target are pending the T-022 measurements.
  Ingestion throughput is not measured by `perf/`.
