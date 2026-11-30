# Layer 7: quality gates

Run on the host in the clean clone (commit `034ff0439a30`). Fake-extractive mode and the hash embedder throughout:
none of these numbers say anything about real-model quality. Throwaway pgvector containers (own names
`e2er3-tmp-rt` and `e2er3-tmp-perf`, random loopback ports, throwaway password, one pytest run per database; the perf
database is named `perfdb` because the harness refuses names without "perf" or "test") served `TEST_DATABASE_URL`
and `PERF_DATABASE_URL`.

| Gate | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Smoke evals | `make eval` | 0 | 8 s | `smoke: 7/7 cases passed` |
| Full evals | `make eval-full` | 0 | 3 s | `failing_thresholds: [abstain_recall]` (reported, not gated); `git status` clean afterwards, so the committed results reproduce |
| Threshold check | `uv run python -m evals.check` | 0 | 0 s | `no baseline: regression rule skipped` |
| Claims check | `uv run python -m tools.claims_check` | 0 | 1 s | two notes only (evidence map and tickets folder absent in a clean clone) |
| Red-team | `uv run pytest -q -m redteam tests/redteam` with `TEST_DATABASE_URL` | 0 | 227 s | `409 passed, 2 xfailed` (same as rounds 1 and 2) |
| Fix and chaos tests | `uv run pytest -q tests/unit/test_settings.py tests/chaos tests/api/test_chat_create_cache.py tests/api/test_admin_quarantine_stage_db.py tests/contract` with `TEST_DATABASE_URL` | 0 | 434 s | `308 passed, 2 skipped` (includes `tests/chaos` with the mlflow and poll fault tests and `tests/contract/test_mlflow_source_contract.py`; a shell glob for the worker and mirror unit tests did not match, so `tests/unit/test_ingest_queue_worker.py` and `tests/unit/test_registry_mirror*.py` were not run) |
| Without a database | `tests/unit/test_settings.py tests/chaos/test_failure_matrix.py tests/chaos/test_stale_version_faults.py tests/contract tests/api/test_chat_create_cache.py` | 0 | 24 s | `159 passed, 17 skipped` (skips need a database) |
| Perf harness | `PERF_DATABASE_URL=<throwaway, db perfdb> uv run python -m perf.run` | 1 | 166 s | cache-hit row FAIL, the other measured rows PASS |
| Full test suite | not run (30+ minutes; round 2 ran it) | | | NOT EXERCISED |

Round 2 failures that had a fix PR, now green: `tests/chaos/test_failure_matrix.py::test_every_chaos_test_is_in_the_matrix_or_is_the_checker`
(R2-7) and `tests/unit/test_settings.py::test_field_names_match_spec_env_vars` (R2-8) both pass. The compose test of R2-9
(`tests/unit/test_compose_config.py`) depends on a `.env` file that this run did not create, so it was not run.

Full-suite gate numbers (`evals/results/full/fake-extractive.json`): `abstain_recall 0.7333` (target 0.95, fails,
reported, not gated), `false_abstain 0.0714` (target 0.10, passes), 14 factual and 15 out-of-scope cases, citation
support 1.0 on the classes listed. Identical to round 2.

## Perf against `docs/slo.md`

Host: Apple M2 Pro, 10 cpus; load average at start 7.9 and at end 12.3 (shared laptop, so latencies include
contention). Corpus: 3080 chunks (80 synthetic golden plus 3000 filler), real Postgres, hash embedder, lexical
reranker, fake provider, connection pool on. The harness rewrote `docs/perf/results.*` and `docs/slo.md` inside the
throwaway clone only.

| Indicator | Target | Round 1 | Round 2 | Round 3 | Result |
| --- | --- | --- | --- | --- | --- |
| Chat cache miss p95, excluding real generation | < 1500 ms | 291.3 ms | 264.2 ms | 237.0 ms (p50 98.5) | PASS |
| Answer cache hit p95 | < 100 ms | 164.8 ms FAIL | 77.4 ms PASS | 185.6 ms (p50 45.0) FAIL | FAIL, matches the README ("currently fails") |
| Retrieval SQL p95 | < 150 ms | 108.5 ms | 127.2 ms | 114.1 ms (p50 34.5) | PASS |
| Follow-up (history, no cache) p50 / p95 | | 49.6 / 104.4 ms | 66.1 / 176.7 ms | 90.1 / 190.4 ms | not an SLO row |
| Cost per request | <= $0.03 | $0 | $0 | $0 (no model call) | PASS, trivially |
| p95 end-to-end with a real model, per-model latency | | pending | pending | pending | not exercised |
| Ingestion >= 30 docs/min | | about 6 per minute | about 17 per minute | 8 documents in 25.8 s through the API (about 19 per minute) while the worker waits on MLflow; not a harness result | below target as observed |

The cache-hit row has now been FAIL, PASS, FAIL across three runs of the same code at different host loads (round 2
bug R2-4); run it on an idle host before the README states either outcome.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| `make eval`, `eval-full`, `evals.check`, `claims_check` | pass | pass, same numbers |
| Red-team | 409 passed, 2 xfailed | 409 passed, 2 xfailed |
| Perf harness | exit 0 (noisy PASS) | exit 1 (cache-hit FAIL, as the README says) |
| Full suite | 3698 passed, 4 failed | not run; the three deterministic round 2 failures that had fixes (R2-7, R2-8) pass |
