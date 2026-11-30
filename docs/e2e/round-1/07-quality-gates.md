# Layer 7: quality gates

Run on the host from the clean clone (`uv` environment created by the first `uv run`). Fake-extractive mode and
the hash embedder throughout: none of these numbers say anything about real-model quality.

| Gate | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Smoke evals | `make eval` | 0 | 5 s | `smoke: 7/7 cases passed` PASS |
| Full evals | `make eval-full` | 0 | 1 s | 168 cases written to `evals/results/full/`; gate split lists `failing_thresholds: [abstain_recall]` (reported, not gated) |
| Threshold check | `uv run python -m evals.check` | 0 | 0 s | prints `no baseline: regression rule skipped` (the regression rule cannot run in a clean clone) PASS |
| Claims check | `uv run python -m tools.claims_check` | 0 | 1 s | only two notes (evidence map and tickets folder not present in a clean clone) PASS |
| Red-team | `uv run pytest -q -m redteam tests/redteam` with `TEST_DATABASE_URL` pointing at an own throwaway pgvector container | 0 | 50 s | `409 passed, 2 xfailed` PASS |
| Perf harness | `PERF_DATABASE_URL=<own throwaway pgvector> uv run python -m perf.run` | 1 | 69 s | one row FAIL (cache hit p95), see below |
| Full test suite | `uv run pytest -q` with the same throwaway database | stopped by me | about 25 min | NOT COMPLETED: reached 29% (about 1150 tests, no F or E markers) and was stopped because progress had slowed to a crawl under host load (python CPU time 1 min in 14 min wall); no failure observed, no pass claimed |

Full-suite gate numbers (gate split, `abstain`): `abstain_recall 0.7333` (target 0.95, FAIL, reported), `false_abstain 0.0714`
(target 0.10, passes), citation support 1.0 on every class listed (acl 7/7, factual 13/13, injection 13/13).

## Perf against `docs/slo.md`

Host: Apple M2 Pro, 10 cpus. Load average at start 11.6, at end 16.8; the full test suite ran at the same time on the
same laptop, so latencies include heavy contention. Corpus: 3080 child chunks of synthetic filler, random 384d vectors;
real Postgres, hash embedder, lexical reranker, no real model.

| Indicator | Target | Measured here | Result |
| --- | --- | --- | --- |
| Chat cache miss p95, excluding real generation | < 1500 ms | p50 74.9 ms, p95 291.3 ms (n=116) | PASS |
| Answer cache hit p95 | < 100 ms | p50 54.0 ms, p95 164.8 ms (n=116) | FAIL (repo's own table also shows FAIL, 101.9 and 153.2 ms) |
| Retrieval SQL p95 | < 150 ms | p50 27.5 ms, p95 108.5 ms (n=200) | PASS |
| Service total (trace) | | p50 31.2 ms, p95 152.6 ms | |
| Follow-up (history, no cache) | | p50 49.6 ms, p95 104.4 ms | |
| Cost per request | <= $0.03 | $0 (no model call) | PASS, trivially |
| p95 end-to-end with a real model <= 8 s, per-model latency | | pending in the repo (no real model run) | not exercised |
| Ingestion >= 30 docs/min | | not measured by `perf.run`. Observed through the API: 18 documents in 187 s (about 6 per minute) because of bug 1 | FAIL as observed, not a harness result |

Note: the harness overwrote `docs/perf/results.md`, `results.json` and `docs/slo.md` inside the throwaway clone only.

## Test-suite caveats

`tests/redteam` needs `TEST_DATABASE_URL` for its Postgres tests; all 409 passed with it set. The harness exits 1
while the cache-hit row fails, so `uv run python -m perf.run` is not a green command on this laptop.
