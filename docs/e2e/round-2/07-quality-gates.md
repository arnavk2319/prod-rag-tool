# Layer 7: quality gates

Run on the host in the integration checkout (commit `1ba4bc6`). Fake-extractive mode and the hash embedder
throughout: none of these numbers say anything about real-model quality. Throwaway pgvector containers (own names,
random loopback ports, throwaway password) served `TEST_DATABASE_URL` and `PERF_DATABASE_URL`; never two runs on one
database.

| Gate | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Smoke evals | `make eval` | 0 | 3 s | `smoke: 7/7 cases passed` (still prints `EOF marker not found`, explained in `docs/running.md`) |
| Full evals | `make eval-full` | 0 | 2 s | `failing_thresholds: [abstain_recall]` (reported, not gated); output identical on a second run |
| Threshold check | `uv run python -m evals.check` | 0 | 0 s | `no baseline: regression rule skipped` |
| Claims check | `uv run python -m tools.claims_check` | 0 | 1 s | two notes only (evidence map and tickets folder absent in a clean clone) |
| Red-team | `uv run pytest -q -m redteam tests/redteam` with `TEST_DATABASE_URL` set | 0 | 110 s | `409 passed, 2 xfailed` (same as round 1) |
| Tests for the fixes | see [10-fix-verification.md](10-fix-verification.md) | 0 | 111 s | `129 passed, 2 skipped` |
| Perf harness | `PERF_DATABASE_URL=<throwaway> uv run python -m perf.run` | 0 | 87 s | all measured rows PASS |
| Full test suite | `uv run pytest -q` with `TEST_DATABASE_URL` set | 1 | 1921 s | 3698 passed, 4 failed (3 reproducible), see below |

A first red-team run started before the throwaway Postgres finished booting and reported 392 passed, 17 skipped
(`TEST_DATABASE_URL unreachable`); it was repeated once the database accepted connections.

Full-suite gate numbers: `abstain_recall 0.7333` (target 0.95, fails, reported), `false_abstain 0.0714` (target
0.10, passes), 14 factual and 15 out-of-scope cases, citation support 1.0 on the classes listed.

## Full suite

Complete run, one process, one throwaway database, 32 min wall (round 1 stopped at 29%):

```
uv run pytest -q          (TEST_DATABASE_URL set)
4 failed, 3698 passed, 11 skipped, 5 xfailed in 1921 s
```

| Failure | Cause | Re-run alone |
| --- | --- | --- |
| `tests/chaos/test_failure_matrix.py::test_every_chaos_test_is_in_the_matrix_or_is_the_checker` | PR #95 chaos test missing from `docs/failure-matrix.md`, bugs.md R2-7 | fails (deterministic) |
| `tests/unit/test_settings.py::test_field_names_match_spec_env_vars` | stale expected set, fails on plain `dev` too, bugs.md R2-8 | fails (deterministic, also on plain `dev`) |
| `tests/unit/test_compose_config.py::test_api_port_override_and_bind_addr` | `.env` from the quick start pins `PUBLIC_BASE_URL`, bugs.md R2-9 | fails with `.env` present |
| `tests/integration/test_policy_sql_extra.py::test_no_connection_leak_after_200_failing_calls` | not reproduced | passes alone (flaky under host load) |

The red-team suite and the fix tests passed inside this run too.

## Perf against `docs/slo.md`

Host: Apple M2 Pro, 10 cpus; load average 12.8 at start and 11.0 at end (shared laptop, so latencies include
contention). Corpus: synthetic filler, real Postgres, hash embedder, lexical reranker, mock provider.

| Indicator | Target | Round 1 | Round 2 | Result |
| --- | --- | --- | --- | --- |
| Chat cache miss p95, excluding real generation | < 1500 ms | 291.3 ms | 264.2 ms (p50 85.0) | PASS |
| Answer cache hit p95 | < 100 ms | 164.8 ms FAIL | 77.4 ms (p50 33.0) | PASS, but noisy (committed results: 101.9 ms FAIL) |
| Retrieval SQL p95 | < 150 ms | 108.5 ms | 127.2 ms (p50 30.6) | PASS |
| Follow-up (history, no cache) p50 / p95 | | 49.6 / 104.4 ms | 66.1 / 176.7 ms | not an SLO row |
| 20 concurrent clients x 5 requests | | not recorded | 22.2 req/s, p50 305 ms, p95 1754 ms | not an SLO row |
| Cost per request | <= $0.03 | $0 | $0 (no model call) | PASS, trivially |
| p95 end-to-end with a real model, per-model latency | | pending | pending | not exercised |
| Ingestion >= 30 docs/min | | observed 6 per minute | observed 18 documents in 62 s through the API (about 17 per minute, includes seed overhead); not measured by `perf.run` | below target as observed; not a harness result |

The harness rewrote `docs/perf/results.*` and `docs/slo.md` inside the throwaway clone only.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| `make eval`, `eval-full`, `evals.check`, `claims_check` | pass | pass, same numbers |
| Red-team | 409 passed, 2 xfailed | 409 passed, 2 xfailed |
| Perf harness | exit 1 (cache hit row) | exit 0; cache-hit row passed on a noisy host |
| Full suite | stopped at 29%, no failure seen | completed: 3698 passed, 4 failed, 11 skipped, 5 xfailed |
