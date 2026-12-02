# ADR-0014 Keep MLflow off the ingest job path
Status: accepted

## Context
Ingest must not depend on MLflow. During an MLflow outage the worker job stayed `running` for over 5 minutes (R4-3). The mirror is called inline from the job: `PolicyGate.declare` (`pipeline.py`) and the commit and rollback paths (`index_versions.py`, via `gate.resync`) all await `sync_one`. Each call retries with a timeout (`MLFLOW_TIMEOUT_S` 5 s x `MLFLOW_ATTEMPTS` 2, plus backoff), so one policy costs about 10 s for register and the same again for the alias. Several policies per job, plus a process-wide write lock that serialises timed-out threads, push a job past minutes. A periodic outbox runner (`worker/resync.py`, `sync_pending`) already retries unsynced policies (R3-2), so the inline calls are redundant for correctness.

## Decision
1. **Reconciliation runs only in the existing timer task.** `declare`, `mark_committed`, `mark_rolled_back` and `resync` no longer call the mirror on the job path. They write the policy and leave `mlflow_synced=false`, which is already the outbox marker. `resync_loop` (same worker process, separate asyncio task) is the only caller of `sync_one`. No new task, queue or process.
2. **Per-cycle budget.** `sync_pending` gets a wall-clock deadline (`MLFLOW_RESYNC_BUDGET_S`, default 30, range 1 to 600) on top of the existing `limit`. It stops starting new policies once the deadline passes and resumes next cycle. A single call is still bounded by timeout x attempts.
3. **Circuit behavior.** On the first mirror exception in a cycle the cycle stops (the remaining policies would fail the same way). A deterministic `False` (a rollback with no known previous, a register that returns nothing) is not an outage: that policy stays unsynced, is logged by id only, and the cycle continues with newer policies. The next cycle backs off, doubling the sleep from `MLFLOW_RESYNC_INTERVAL_S` up to 8 times that, and resets on the first success. This bounds the outage cost to one timed-out call per cycle.
   Amendment (T-069): the backoff alone made catch-up wait up to 8 intervals after MLflow returned (about 4 minutes seen live). While backing off, the timer now calls the mirror's optional `reachable()` once per base interval (one read, one attempt, mirror pool, never on the job path). The first success resets the delay and runs a cycle immediately. A mirror without `reachable()` keeps the plain backoff. No new setting.
4. **Idempotency.** Unchanged. Register reuses a version by source, alias sets are idempotent, and `record_mlflow_version` stores the version before the alias step, so a repeat after a timeout or a concurrent cycle cannot duplicate a version. Policies are processed oldest first, so `candidate` and `champion` end in commit order.
5. **Isolation.** The mirror's blocking calls run in a dedicated small `ThreadPoolExecutor` (2 threads) rather than the default pool, so a hung registry call cannot starve other `to_thread` work in the worker.
6. **Failure behavior.** MLflow down means the job succeeds, the policy shows as not synced, and a warning with the exception class only is logged. When MLflow returns, the next cycle syncs everything. The system health view already reads the unsynced count.

Mirror contract: a connection or timeout error raises out of `register_candidate`, `promote_champion` and the alias set (an outage, trips the circuit); `None` or `False` is a deterministic no only. Only the resync timer calls the mirror.

## Alternatives
- Keep inline calls with a smaller timeout: still adds seconds per policy and fails the "never depends" rule. Rejected.
- Fire-and-forget task per call: no bound on pending work, lost on restart. Rejected, the outbox is durable.
- External scheduler or queue: new moving parts for a 60 s timer. Rejected.

## Consequences (cost, risk, reversibility)
- Cost: no new dependency, no model spend, no migration (`mlflow_synced` and `mlflow_model_version` already exist). One new setting, documented in `.env.example`.
- Risk: MLflow aliases lag up to one interval (about 60 s) after a commit, even when MLflow is healthy. Each cycle also repoints `candidate` at the newest registered policy that is not rejected or rolled back (R4-4), so a late registration cannot leave it on an older version. This runs only in the timer task; an outage raises and trips the circuit, a deterministic `False` is skipped, the alias set is idempotent, and the call is skipped when the target is unchanged since the last success (kept in memory; a restart costs one extra idempotent call). It is skipped once the cycle budget has elapsed, and is otherwise bounded by the mirror's own timeout. Tests and the runbook must not assume an immediate alias.
- Reversibility: high. Re-adding an inline call is a one-line change per site.

## Test strategy
All with fakes, no network.
- Job with a mirror that hangs or raises: the job reaches `succeeded` within a small bound (for example 2 s) and the policy stays unsynced.
- `sync_pending` with a slow fake: stops at the deadline, then a later call finishes the rest.
- Circuit: after one failure the cycle makes no further mirror calls, and the sleep grows then resets on success.
- Idempotency: two overlapping cycles and a replay after a simulated timeout yield one version per policy and the right aliases.
- Resync loop never raises and exits on `stop`.
