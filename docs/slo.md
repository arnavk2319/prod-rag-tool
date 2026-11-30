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
2 run(s), last at 2026-11-29 23:13 UTC; load average start/end of the last run [14.5, 15.1, 13.4] / [11.9, 14.1, 13.1]; measured on Apple M2 Pro, 10 cpus, arm64, Darwin 25.0.0, corpus 3080 child chunks, 3080 parents (80 synthetic golden chunks plus 3000-row filler, 384d random vectors).

| Indicator | Target | Measured | Result |
| --- | --- | --- | --- |
| Chat miss p95, excl. real generation | < 1500 ms | 163.6 ms / 116.2 ms | PASS |
| Cache hit p95 | < 100 ms | 101.9 ms / 153.2 ms | FAIL |
| Retrieval SQL p95 | < 150 ms | 49.3 ms / 74.0 ms | PASS |
| Per-model latency reported | reported | pending: T-022 measurements | PENDING |
| p95 end-to-end with a real model, <= 8 s | <= 8000 ms | pending: T-022 measurements | PENDING |
| Cost per request <= $0.03 | <= $0.03 | $0 API (local models) | PASS |
| Ingestion >= 30 docs/min | >= 30 docs/min | not measured by this run | NOT MEASURED |
<!-- perf-results:end -->

How to read the table: two back-to-back runs on a 10-core M2 Pro laptop shared with other test runs
(load average 8 to 23; it could not be made idle), details in `docs/perf/results.md`. Measured values are
run 1 / run 2 with the app connection pool ON (ADR-0011, `DB_POOL_*`), compared with the unscaled targets.
The same runs with the pool OFF are in `docs/perf/results.pool-off.md`; the side-by-side table, the per-hop
data (`docs/perf/hops.md`) and the host-load caveats are in `docs/perf/pool-before-after.md`.

| Cache hit p95 (target < 100 ms) | run 1 | run 2 | Result |
| --- | --- | --- | --- |
| before: pool off (direct connect per call) | 141.9 ms | 277.2 ms | FAIL |
| after: pool on | 101.9 ms | 153.2 ms | FAIL |

- Cache hit p95 STILL FAILS the < 100 ms target in both pool-on runs. The pool helped (hit p50 74.7 / 98.0 ms
  before, 44.8 / 46.8 ms after; p95 down 28 and 45 percent) but not enough, and no pass is claimed. Connection
  setup was 47 to 53 percent of hit p50 before the pool and 22 to 31 percent after (`docs/perf/hops.md`). The
  remaining time is the other hops and host contention, which this run cannot separate.
- Miss p95 and retrieval SQL p95 pass in both runs, with and without the pool. An earlier run at host load
  about 12 measured 1804 ms, 781 ms and 792 ms for miss, hit and SQL (all three failing). Its JSON was
  overwritten and cannot be reproduced from the repo; treat it as an unverified note.
- `tests/perf` asserts the targets times `PERF_TEST_MARGIN` (default 3) so it stays stable on
  shared hardware; that margin is a regression guard, not an SLO claim.
- Real-model latency and the 8 s end-to-end target are pending the T-022 measurements.
  Ingestion throughput is not measured by `perf/`.
