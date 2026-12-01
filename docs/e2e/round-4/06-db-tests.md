# Round 4, part 6: database-backed tests (T-054; #107, #108, #117, #118)

Date: 2026-11-30. Worktree `docs/e2e-round-4-db` (from origin/dev). No `src/` change.

## Environment

- One throwaway container, `docker run -d --name r4-db-<n> -e POSTGRES_PASSWORD=pw -p 127.0.0.1:0:5432 pgvector/pgvector:0.8.0-pg16` (same pinned image as `compose.yaml`; compose and `make up` not used, so the r4stack project was untouched). Host port 55000.
- The DB tests connect as a Postgres superuser, wipe `public`, and run `alembic upgrade head` themselves (`dsn` and `migrated_dsn` fixtures). So `TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@127.0.0.1:55000/ragtest` on an empty DB is all they need. Migration 0001 creates `rag_app` itself.
- The tests never read `DATABASE_ADMIN_URL`; the retention and backfill jobs are called with the DSN as an argument. Owner behaviour was therefore checked separately (below).
- One pytest process at a time.

## Results

| Step | Command (TEST_DATABASE_URL set) | Passed | Failed | Skipped |
| ---- | ------------------------------- | ------ | ------ | ------- |
| (a) #107 #108 | `uv run pytest -q tests -k "trace or readiness"` | 139 | 0 | 0 (3635 deselected) |
| (b) #118 | `uv run pytest -q tests -k chat_pii -v` | 11 (5 unit + 6 DB) | 0 | 0 |
| (c) #117 | `tests/integration/test_audit_chain.py` and `tests/api -k audit` | 7 + 41 | 0 | 0 |
| (d) full | `uv run pytest -q tests -rs` | 3754 | 0 | 15 (+5 xfailed) |

Full-suite tail: `3754 passed, 15 skipped, 5 xfailed, 2169 warnings in 934.29s (0:15:34)`.

(b) The six DB tests (stored rows hold no SSN/card, answer and citations match flag-off, logs hold no raw PII, other tenant cannot read messages, retention deletes old and is idempotent, backfill redacts and is idempotent) all passed.

(c) Admin-sees-redacted-detail and auditor-gets-`{}` are covered inside `tests/api -k audit` (41 passed). The cross-tenant chain test in `test_audit_chain.py` passed.

### Skips in the full run (none is a DB test that was left off)

| Count | Reason |
| ----- | ------ |
| 3 + 1 | `test_redis_kv` x3, `test_privileged_roundtrip`: `TEST_REDIS_URL` not set |
| 4 | `test_mlflow_source_contract`: `MLFLOW_CONTRACT_URI` not set |
| 1 | `test_log_scan`: `CONTAINER_LOG_DIR` not set |
| 2 | `test_embedders`: fastembed models not cached offline |
| 1 | `test_migration_0001:154`: pgvector 0.7.x not installable here |
| 1 | `test_contract_hardening:245`: empty parametrize set |
| 2 | `test_registry_mirror_extra`: "not on this call path" |

Redis and MLflow skips are covered by other round-4 parts (compose stack), not by this one. Running with a throwaway Redis would turn 4 of them on (follow-up, R4-DB-1).

## Owner-role check with real roles (#118 ADR assumption)

The suite uses a superuser, so it cannot prove the owner path. I built a second DB `ragown` the way `docker/postgres/init.sh` does: `rag_owner` LOGIN NOSUPERUSER NOBYPASSRLS owning the DB, `vector` extension created by the superuser, `alembic upgrade head` run as `rag_owner`, `rag_svc` login in `rag_app`. Seeded two tenants (ta, tb), one stale session and one message each (45 days old, message holds an SSN).

```
force_rls chat_messages: (True, False)      # RLS on, not FORCEd -> table owner bypasses RLS
owner super/bypass: (False, False)
ta svc sees own msgs: (1,)    tb svc sees own msgs: (1,)
svc no tenant sees: (0,)                      # fail closed without tenant
backfill: {'scanned': 2, 'redacted': 2}      # run as rag_owner via DSN, both tenants
retention: {'messages_deleted': 2, 'sessions_deleted': 2}
left msgs/sessions: (0,) (0,)
audit: [('chat.backfill', None, {...}), ('chat.retention', None, {...})]
direct audit_append '' : (3,)
```

Confirmed: the non-superuser `rag_owner` deletes and rewrites across tenants (it owns the tables and RLS is not forced), the jobs write `audit_log` rows with an empty tenant (stored as NULL), and `audit_append(now(), '', ...)` works. The ADR assumption holds.

## Bugs

No failures, so no real bugs. Observations (no ticket needed unless the owner wants them):

| Id | Severity | Likelihood | Finding | Suggested fix | Urgency |
| -- | -------- | ---------- | ------- | ------------- | ------- |
| R4-DB-1 | Low | Certain | 15 skips in the full run hide Redis (4) and MLflow (4) tests unless their env vars are set; CI or `make verify` may never run them | Add a throwaway Redis service to the DB-test target and set `TEST_REDIS_URL`; document in the runbook | Low, before RC |
| R4-DB-2 | Info | n/a | Owner bypass of RLS depends on RLS not being FORCEd on the chat tables. If someone adds `FORCE ROW LEVEL SECURITY`, retention and backfill silently process 0 rows (jobs use `role=None`, no tenant GUC) | Add a real-role test (like `test_rls_real_roles.py`) that runs the jobs as a non-superuser owner | Low |
| R4-DB-3 | Info | n/a | The #118 retention and backfill tests run as superuser, so they pass regardless of grants or RLS | Same real-role test as R4-DB-2 | Low |

Flakiness: nothing failed, so no re-runs were needed.

## Cleanup

Only my container was removed (`docker rm -f r4-db-<n>`).
