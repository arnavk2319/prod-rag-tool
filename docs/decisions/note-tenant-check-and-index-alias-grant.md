# Note: non-empty tenant_id and a narrower index_alias grant (migration 0006)

## Why

1. `tenant_id` was `NOT NULL` but accepted `''`. A row with an empty tenant could be written and
   read as a pseudo-tenant by a session whose `app.tenant_id` is `''`. Every tenant-scoped table now
   has `CHECK (tenant_id <> '')`: documents, raw_objects, ingest_jobs, quarantine_items, chunks
   (and its partitions), parent_chunks, chat_sessions, chat_messages, request_traces,
   policy_documents, idempotency_keys, audit_log (nullable; NULL system events still pass).
2. `rag_app` had table-level `UPDATE` on `index_alias`. The only write path is the alias swap,
   `INSERT ... ON CONFLICT DO UPDATE SET index_version, previous_version, updated_at`. The grant is
   now `SELECT`, `INSERT` and column-level `UPDATE (index_version, previous_version, updated_at)`.
   `DELETE` was never granted. The `alias` key can no longer be rewritten by the app role.

## Rollout

Each constraint is added `NOT VALID` and then `VALIDATE`d in the same migration. If any existing row
has `tenant_id = ''`, `VALIDATE` fails and the whole upgrade rolls back (DDL is transactional).
Check first:

    SELECT 'documents', count(*) FROM documents WHERE tenant_id = '';  -- repeat per table

Fix or delete offending rows, then upgrade. Locking: `ADD CONSTRAINT ... NOT VALID` takes an
ACCESS EXCLUSIVE lock on its table, and Alembic runs the whole migration in one transaction, so the
locks on all 12 tables are held until the final commit, including during each `VALIDATE` scan.
Reads and writes on those tables are blocked for the whole migration. On a large `chunks` table run it
in a maintenance window with writers stopped. If that is ever not acceptable, split `NOT VALID` and
`VALIDATE` into separate transactions (the `VALIDATE` step then only takes a weaker lock). Future
`create_chunks_partition` children inherit the constraint from the partitioned parent. This migration
needs the `migration-approved` label.

## Rollback

`alembic downgrade 0005` drops the constraints and restores table-level `UPDATE` on `index_alias`.
It is data-safe and can be re-applied.

## Out of scope

Role ownership and privileged DDL are unchanged here.
