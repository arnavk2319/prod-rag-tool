# ADR-0011 Connection pooling and tenant context
Status: accepted (approved by the owner on 2026-11-29)

## Context
Every database call goes through `adapters/_pg.py::tx`, which opens a new `psycopg.AsyncConnection`, runs
`SET ROLE rag_app` (role is configuration, quoted with `sql.Identifier`), runs
`set_config('app.tenant_id', %s, true)` (transaction-local, same as `SET LOCAL`), yields, and commits or rolls back
on exit. There is no pool. Callers: the request path (`api/security.py::tenant_session`, `api/chat_deps.py`
pointer cache, `sql_retrieval`, `sql_traces`, `sql_index_versions`, the chat and document stores) and owner
connections (`tx(admin_dsn, role=None)` in `sql_index_versions`, `sql_index_writer`, `sql_audit`, `cli/registry`
and, after PR #68, `worker/privileged.py`). The API connects as `rag_svc` and RLS applies (ADR-0006, ADR-0010).

Perf evidence (`docs/perf/results.md`, `docs/slo.md`): cache-hit p95 was 303 ms and 109.9 ms against the 100 ms
target (hit p50 87 and 58 ms). Retrieval SQL p95 was 124.8 and 56.1 ms in the gated runs, but about 800 ms in an
earlier overwritten run under load, versus 217 ms in a standalone test; that gap is unexplained.

**The hypothesis is untested.** It says per-call connect + `SET ROLE` is a large share of the hit path (4 to 5
hops). A bare connect + `SET ROLE` + `SELECT 1` measured p50 9.4 ms, max 65.6 ms, so 4 to 5 hops is about 45 ms at
the median, which cannot by itself explain a 58 to 87 ms p50 or a 303 ms p95. Host contention (the runs were on a
laptop at load 7 to 12) is an equally live cause, and the faster run had the higher load. No per-hop timing of the
hit path exists. This ADR therefore does not claim a pool will fix the SLO.

## Decision
1. **Measure first, then pool only if the data says so (one option).** Step 0 is a timing-only change: wrap each
   hop of the hit path (auth/labels, pointer read, live-version, chat store, trace write) and `tx` itself
   (connect, `SET ROLE`, `set_config`, query, commit) with `perf_counter`, record to the existing trace stages, and
   run the perf harness at three loads (idle host, the 20-client run, and a 5 s `stress` background load). Gate
   for step 1: connection setup (connect + role + GUC) is at least 30 percent of hit p50, or it explains at least
   half of the p50-to-p95 gap. If not met, do not add a pool; the next lever is hop reduction (batch auth labels,
   live-version and chat-store reads into fewer round trips) and the SLO row stays FAIL, stated plainly.
2. **If the gate is met: an in-process async pool, `psycopg_pool.AsyncConnectionPool`.** Neither is available now:
   `psycopg_pool` is not in `pyproject.toml`; `sqlalchemy==2.1.9` is pinned and has `AsyncAdaptedQueuePool`, but
   the repositories use raw psycopg connections with `dict_row`, so SQLAlchemy would add an adapter layer and
   another driver surface for no gain. Choice: **new dependency `psycopg-pool`**, same project as the pinned
   `psycopg[binary]==3.3.9`; pinned to the exact release `uv` resolved against it: `psycopg-pool==3.3.3` (recorded in
   `pyproject.toml`). Rejected: PgBouncer (new service, and
   transaction mode needs the same SET LOCAL discipline anyway).
3. **Tenant context and role are transaction-local only; nothing session-level.** On checkout `tx` does
   `BEGIN`, then `SET LOCAL ROLE rag_app` and `set_config('app.tenant_id', %s, true)`. Commit and rollback both
   revert them, so a connection at rest is `rag_svc` with no tenant GUC. No session-level `SET ROLE` or
   `set_config(..., false)` anywhere (a test greps the source). Blank tenant ids still raise `ValidationFailed`
   before checkout. `bind_tenant` in `api/security.py` already assumes this model.
4. **Release guard.** Pool `reset` callback: connection must be idle (not in a transaction), then `RESET ALL`
   (this also returns startup options such as `statement_timeout` to their session defaults). A connection that is
   not idle, is broken, or whose request ended with any `BaseException` (including `asyncio.CancelledError`
   and timeouts) is closed and discarded, never returned (closing is shielded from cancellation).
   `pool_verify_on_release` (default on in tests and CI, off in production) additionally runs
   `SELECT current_user, current_setting('app.tenant_id', true)` and discards plus fails loudly if the user is not
   `rag_svc` or the GUC is non-empty. `DISCARD ALL` is not used: it drops server-side prepared statements that
   psycopg tracks. Pooled connections set `prepare_threshold=None`.
5. **Owner connections are never pooled.** `role=None` (owner or admin DSN) always takes a direct connect, with
   no shared code path into the pool object. Separate pool objects per DSN; the pool is keyed by the app DSN and
   refuses a DSN whose user is not the one configured. `tx(admin_dsn, role=None)` keeps its signature, so PR #68
   (`worker/privileged.py`) is unaffected.
6. **Session pooling semantic, not transaction pooling at the server.** Each `tx` holds one pooled connection for
   one transaction. Defaults: min 2, max 10 per process (settings, documented in `.env.example`), checkout
   timeout 2 s, max idle 300 s, max lifetime 1800 s. Total across processes must stay under Postgres
   `max_connections` minus owner, worker and MLflow connections (budget written in the settings docstring).
7. **Exhaustion and timeout.** `PoolTimeout` maps to the existing `UpstreamUnavailable`, giving HTTP 503
   `dependency_unavailable` with `Retry-After` (same handler as the chaos work in `api/errors.py`). No retry
   inside the pool path; the pointer cache keeps serving last-known-good.
8. **Pool metrics (bounded labels).** Gauges `db_pool_size`, `db_pool_available`, `db_pool_waiting`; histogram
   `db_pool_checkout_seconds`; counters `db_pool_timeouts_total`, `db_pool_discards_total{reason}` with
   `reason` in `cancelled|error|not_idle|bad_state|verify_failed`. Label `pool` is `app` only. No tenant,
   user or DSN labels.
9. **Unchanged:** RLS policies, grants, `rag_svc` login and `rag_app` role, owner bypass rules, no migration.

## Alternatives
- Pool immediately: rejected, the hypothesis is untested and the arithmetic does not close the gap.
- Hop reduction first: kept as the fallback. It changes business-logic boundaries (one transaction spanning auth,
  version and chat store) and widens blast radius; larger than a mechanical pool, and it also needs the data.
- Session-level `SET ROLE` once per pooled connection: rejected, a leaked or skipped reset becomes cross-tenant
  exposure; transaction-local state is self-cleaning.
- `SQLAlchemy` pool, PgBouncer: see Decision 2.

## Consequences (cost, risk, reversibility)
- Cost: step 0 is S (timing plus a harness run). Step 1 is M: new dependency, lifespan wiring, tests. No LLM or
  infra spend. Saves the connect cost (about 9 ms p50, 65 ms max per hop, measured) only if the gate holds.
- Risk (leak): a stale tenant GUC or role would defeat RLS; mitigated by transaction-local state, the release
  guard, discard on any `BaseException`, and the tests below. Risk (exhaustion): a pooled connection held across a
  slow model call starves the pool; I have not verified whether `tenant_session` holds its connection through
  generation. If it does, step 1 must release it before generation or the pool must be sized for concurrency.
- Reversibility: high. A `DB_POOL_ENABLED=false` setting restores per-call connects through the same `tx`.
- The SLO targets are not loosened. `docs/slo.md` keeps 100 ms hit p95, 1500 ms miss p95, 150 ms retrieval SQL
  p95. If the re-measurement still fails, the table says FAIL and shows the per-hop data.

## Tests required (step 1)
- Leak under reuse (real Postgres, pool max 1 to force the same connection): sequential tenants A then B, B sees no
  A rows and `current_setting('app.tenant_id', true)` is empty after release; concurrent tenants (max 2 to 3,
  many tasks, `asyncio.gather`) never see another tenant; connection at rest is `rag_svc` and not `rag_app`.
- Mid-transaction failure: exception after `SET LOCAL`, request cancelled mid-query
  (`asyncio.CancelledError`, `task.cancel()`), server-side `statement_timeout`, client disconnect. Each case:
  connection discarded (`db_pool_discards_total` increments), next borrower has no tenant and no `rag_app`.
- Guard unit tests: non-idle or non-`rag_svc` connection is discarded; source grep proves no session-level
  `SET ROLE` or `set_config(..., false)`; blank tenant id still rejected; `role=None` never touches the pool.
- Exhaustion: hold all connections, next request returns 503 `dependency_unavailable` with `Retry-After` within
  the checkout timeout; pool recovers afterwards; metrics have only the bounded labels above.
- Existing guards stay green: `tests/integration/test_rls_real_roles.py`, `test_rls_all_tenant_tables.py`,
  `tests/security/*`.
- Perf: rerun `perf.run` twice per condition (idle, loaded) on the same host, record host load, report p50 and p95
  against the unscaled targets, and commit the table to `docs/perf/results.md` whatever the result.

## Files and order
- Step 0: perf timing hooks (stage names in the trace), `perf/` harness option, `docs/perf/results.md`. No
  production behavior change.
- Step 1 (if gate met): `src/rag_platform/adapters/_pg.py`, `settings.py`, app lifespan (open and close pool),
  metrics module, `pyproject.toml` (pin), `.env.example`, `docs/slo.md`, `docs/perf/results.md`, new tests under
  `tests/integration/` and `tests/security/`. Migration: none. Repositories unchanged (they call `tx`).
- Order: step 0 can run now, in parallel with PR #68. Step 1 starts after #68 merges to `dev`, so
  `worker/privileged.py` and the ingest settings are final, and a test confirms `tx(admin_dsn, role=None)` stays
  unpooled.

## Implementation notes (step 1, as built)
- `RESET ALL` does not reset `role` or `session_authorization`; the reset runs
  `RESET ALL; RESET ROLE; RESET SESSION AUTHORIZATION` in one round trip. Verify-on-release stays a CI
  detector; the reset is what protects production, where verify is off.
- A business error (`AppError`, for example a 404) inside `tx` does not cost a connection: it is rolled back
  and probed (login and tenant GUC), and returned only if verifiably clean; anything else is discarded.
- A request that holds a connection while a nested `tx` needs a second one can deadlock a small pool.
  `request_slot` admits at most `max_size - 1` such requests. Consequently `DB_POOL_MAX_SIZE=1` is
  unsupported (nested use waits for the acquire timeout and gets 503). The chat route also releases its
  connection before generation and before the cache-hit trace write.
- The pool has no per-checkout `check` callback (a round trip on every request); stale connections after a
  database restart fail one request each and are replaced (failure-matrix F-79).
- `open_pool` refuses any login other than `DB_POOL_EXPECTED_USER` (default `rag_svc`), fail closed at boot.
  Dev DSNs must use the `rag_svc` login or set `DB_POOL_ENABLED=false`.
