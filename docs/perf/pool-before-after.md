# Connection pool: before and after (ADR-0011 step 1)

Same host, same code, same throwaway pgvector Postgres, fake provider, run back to back on 2026-11-29
(UTC 23:05 to 23:16) with `PERF_DB_POOL=0` (before: one direct connection per `tx` call) and `PERF_DB_POOL=1`
(after: `AsyncConnectionPool`, min 2, max 10, verify-on-release off, as in production).
Full outputs: `results.pool-off.md` / `hops.pool-off.md` (before) and `results.md` / `hops.md` (after).

**Host-load caveat.** The laptop was shared with other agents running tests. `uptime` load averages
(1 min) were 8.5 at the start of the before runs, 12.7 to 23.2 during the before hops run, and 12.5 to 22.6
during the after runs. The after runs saw the higher load and were still faster, but run-to-run noise on this
host is large (the before runs differ by 2x between run 1 and run 2). Treat the ratios as indicative.
Nothing here is a production claim.

## `perf.run` (29 golden questions x 4 rounds through the HTTP routes), run 1 / run 2, UNSCALED targets

| Indicator | Target | Before (pool off) | After (pool on) | Result after |
| --- | --- | --- | --- | --- |
| Cache hit p50 | not gated | 74.7 / 98.0 ms | 44.8 / 46.8 ms | n/a |
| Cache hit p95 | < 100 ms | 141.9 / 277.2 ms | 101.9 / 153.2 ms | FAIL (both runs) |
| Chat miss p95, excl. real generation | < 1500 ms | 197.2 / 296.0 ms | 163.6 / 116.2 ms | PASS |
| Retrieval SQL p95 | < 150 ms | 72.9 / 116.8 ms | 49.3 / 74.0 ms | PASS |

**The cache-hit p95 target is still missed** in both measured pool-on runs (101.9 ms is 1.9 percent over,
153.2 ms is 53 percent over). The pool roughly halved the hit p50 and cut p95 by 28 and 45 percent, but the SLO
row stays FAIL and the target is not loosened.

## `perf.hops` (cache hits, in-process ASGI), two runs pooled per condition, e2e p50 / p95

| Condition | Before | After | Setup share of hit p50, before / after |
| --- | --- | --- | --- |
| idle (1 client, n=200) | 57.1 / 174.1 ms | 16.2 / 46.3 ms | 52.6% / 22.5% |
| concurrent (20 clients, n=400) | 356.7 / 665.9 ms | 143.9 / 273.3 ms | 47.4% / 31.3% |
| stress (1 client + 1 busy loop per CPU, n=200) | 114.0 / 503.6 ms | 61.0 / 177.0 ms | 46.1% / 25.1% |

After the pool, "setup" is the checkout plus `SET LOCAL ROLE` plus the tenant `set_config`. Checkout is
sub-millisecond when a connection is idle; under 20 concurrent clients the p95 setup is dominated by waiting
for one of 10 connections. The hops harness is a different workload from `perf.run` (one HTTP call per
measured hit, no first-question warm-up phase), so compare columns within a table, not across tables.

## What this does and does not show

- Connect cost was a large part of the hit path (47 to 53 percent of p50 before). Pooling removed most of it.
- It did not make the unscaled cache-hit p95 pass in the measured runs. Remaining cost is the per-request
  `SET LOCAL ROLE` and `set_config` round trips, the five other hops, and host contention.
- Two bugs found by this measurement and fixed before the numbers above: with a pool, a request that held
  its connection and then opened a second one (trace write, stores) deadlocked at 20 concurrent clients (503
  after the 2 s acquire timeout). Now `request_slot` admits at most `max_size - 1` connection-holding
  requests (failure-matrix F-78), and the chat route releases its connection before generation and before
  the cache-hit trace write.
