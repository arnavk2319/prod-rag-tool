# Data policy

## Data in this repository

Synthetic only. The corpus, golden questions and seeded PII are generated test data. No real personal data is
ingested, used for evals or committed. Do not load real data into this system without the changes listed under
"Not covered".

## PII before indexing

Text is normalised (NFKC, zero-width and soft-hyphen characters removed) and then redacted with typed placeholders,
before chunking and embedding. Classes (`src/rag_platform/services/ingest/redaction.py`): `[CARD]` (Luhn-checked),
`[ACCOUNT]`, `[SIN]`, `[EMAIL]`, `[PHONE]`. Citation spans refer to the stored, redacted text. Details and accepted
risks: [ingest-safety.md](ingest-safety.md).

Not redacted: personal names, and a bare nine-digit SIN with no keyword. Whitespace-split values can slip through.

## Quarantine and rejection

A document that is not safe to index is quarantined (needs a human) or rejected, with a reason code: scanned or
garbled text, suspected prompt injection, too much PII, encrypted PDF; or unreadable, too large, wrong type,
duplicate, over resource limits. An admin can list, release and delete quarantined documents of their tenant through the API. Release re-runs the safety check on the stored bytes and never bypasses it (a file that still fails stays quarantined); delete removes the item and its raw bytes (the job stays as `rejected`, with no content). The table of codes is in [ingest-safety.md](ingest-safety.md). Quarantined
documents are not indexed. Tests: `tests/unit/test_quarantine.py`, `tests/redteam/test_indirect_injection.py`,
`tests/redteam/test_pii.py::test_ingest_redacts_seeded_pii_before_indexing`.

## Versions and retention

Every chunk carries the index version it was built in. A live alias points at one version. A new version goes live
only through the commit gate; rollback repoints the alias at the parent version ([api-contract.md](api-contract.md)).
Retention keeps the last 3 versions and always the alias target and its previous (parent) version (`KEEP_VERSIONS` in
`src/rag_platform/services/index_versions.py`); older versions are dropped, in-flight versions are left alone, and rejected or failed versions are dropped at once regardless of the keep window.
Dropping a partition needs table ownership, so it runs in the `dbadmin` service
([ADR-0010](decisions/ADR-0010-privileged-db-work-via-worker.md)). Tests:
`tests/integration/test_rollback.py::test_retention_keeps_last_three_and_alias_target`,
`tests/integration/test_rollback.py::test_retention_never_drops_alias_target_after_rollbacks`,
`tests/integration/test_version_gate_edge.py::test_retention_counts`.

## Delete and re-index

`DELETE /v1/documents/{id}` (admin only) retires the document and removes its raw stored object in one
transaction, with an audit row (document id only). The same behaviour exists for operators as
`IngestPipeline.delete_document`.

1. Delete marks the document `retired` and removes its raw stored object. A second delete, another tenant's id,
   a hidden or unknown id and a pending upload all answer the same 404.
2. **Retrieval stops returning it at once.** Every retrieval leg (vector, full text) and the parent fetch carry a
   `NOT EXISTS (documents.status = 'retired')` condition inside the SQL, next to tenant, ACL labels, dates and
   index version. The filter is by document status, not by index version, so a rollback to an older version
   still hides a retired document. A chunk whose document row is missing is kept (no failure). A cached answer
   that cites a retired document is treated as a miss.
3. A re-index builds a new version from the remaining documents. The deleted document has zero chunks in it.
4. The new version goes live through the commit gate. Older versions that still hold the text age out under the
   retention rule above, so deleted text can remain **physically** in a retained older version until it is
   dropped. It is not reachable through retrieval, the chunk route (`GET /v1/documents/{id}/chunks/{chunk_id}`
   answers 404 like an unknown chunk), the trace detail (retired chunk and document ids are left out) or the
   answer cache, but it is in the table (and in backups).
5. Residual stores that keep old answer text after a delete (not purged): the trace store (ids, numbers and enums
   only, no answer text, but the chunk ids of past requests) and chat messages already written, and the
   idempotency store (completed message answers for 24 hours; a replay with the same key returns the stored
   response). Document list and get already treat a retired document as missing.
6. **Re-upload reactivates.** Uploading the same bytes of a retired document takes the
   `ON CONFLICT ... WHERE status = 'retired'` path in `SqlDocumentRepository.register`, which sets the same
   `doc_id` back to `active`. The old chunks still sitting in the live index version are then returned again
   until the next re-index builds a version from the active documents (the re-upload also queues a job that
   re-ingests it). Pinned by `test_reupload_of_a_retired_document_reactivates_it_and_old_chunks_reappear`.
7. Cost: a cached answer that cites documents costs one primary-key-prefix probe on the request connection.
   Measured against a 40k-row table over loopback: p50 about 1.0 ms, p95 about 3.5 ms (the measure includes the
   round trip; a standalone micro-benchmark, not the perf harness). It adds to the cache-hit path whose p95
   target already fails in `docs/slo.md`; I did not run the perf harness for it.

Operator parity (`IngestPipeline.delete_document` and the route leave the same state):
`tests/integration/test_retired_readers.py`. Tests: `tests/integration/test_retired_filter.py`, `tests/api/test_document_delete.py`,
`tests/chaos/test_document_delete_faults.py`.
Test (calls the pipeline method, not the route): `tests/integration/test_delete_reindex.py::test_deleted_doc_has_zero_chunks_in_next_version_and_raw_removed`.
Re-uploading after a delete reactivates the document in a new version
(`test_reupload_after_delete_and_reindex_is_searchable_in_a_new_version` in `tests/integration/test_ingest_edge.py`).

## Chat deletion

`DELETE /v1/chats/{id}` removes the caller's own chat and its stored questions and answers (foreign-key cascade);
another user's, another tenant's and unknown ids all answer the same 404. Request traces are kept (ids, scores and
numbers, no question or answer text) but can no longer be opened through the chat. The answer cache entries hold no chat reference (key: tenant, roles, labels, index, prompt, chain, question) and expire by TTL.
Message idempotency is a Redis/KV reservation (key tenant, user and a hash of the `Idempotency-Key`; a lease of `IDEMPOTENCY_PENDING_LEASE_S` while the request runs), not the `idempotency_keys` table. Once the request is done the entry stores the response, which names the chat id and carries the answer, until its TTL (24 hours). Delete does not purge it. A retry into a deleted chat gets 404 because the chat existence check runs before `idem_begin`, so the stored response is never replayed.
Chat titles (`chat_sessions.title`, set by `PATCH /v1/chats/{id}`) are user text stored per chat, shown to the owner only, never logged, never used in prompts, and deleted with the chat (the row goes, so there is no separate copy). Tests: `tests/api/test_chat_rename.py`.
Tests: `tests/api/test_chat_delete.py`, `tests/chaos/test_chat_delete_faults.py`.

## Logs and traces

Logs carry ids, counts, error classes and flag values, not question text, passage text, prompts, model output, DSNs
or passwords. A request trace stores ids and scores, and lists retrieved chunk ids only when the caller's labels
allow them. Tests that plant sentinel text and assert it never reaches logs: `tests/unit/test_log_redaction.py`,
`tests/unit/test_ingest_adversarial.py::test_logs_never_contain_document_text`,
`tests/unit/test_llm_wrapper.py::test_logs_have_no_prompt_text`,
`tests/integration/test_request_trace_adversarial.py::test_sentinels_in_question_history_passage_answer_never_leak`,
`tests/chaos/test_llm_faults.py::test_failure_logs_carry_no_question_or_document_text`. The demo-path log and metrics scan is `tests/security/test_log_scan.py` (`test_demo_path_logs_and_metrics_are_clean`,
`test_container_log_fixtures_are_clean`): it plants seeded PII, sentinel question and answer text and JWTs and
asserts none reach logs or `/metrics`. Other coverage is per component, as listed.

## Tenant isolation

- Every retrieval statement filters by tenant and by the caller's ACL labels inside the query, not after it
  ([ai-design.md](ai-design.md)).
- Row-level security is enabled (not forced) by migrations 0001, 0002 and 0004 with a `tenant_isolation` policy on `tenant_id`; the catalogue test covers every tenant table:
  `tests/integration/test_rls_all_tenant_tables.py`. An unset or empty tenant setting returns nothing
  (`tests/integration/test_migration_0001_security.py::test_unset_or_empty_tenant_returns_nothing`).
- Migration 0006 adds `CHECK (tenant_id <> '')` to tenant tables, so a row cannot be written with an empty tenant;
  `tests/integration/test_migration_0006.py::test_empty_tenant_refused_and_constraint_validated`.
- Tenant context is transaction-local on pooled connections ([ADR-0011](decisions/ADR-0011-connection-pooling-and-tenant-context.md)).
- RLS is enabled, not forced: the table owner bypasses it, which is why the owner credential lives only in
  `dbadmin` ([ai-design.md](ai-design.md), [threat-model.md](threat-model.md), T-37).

## Not covered

- API operator actions that are 501 stubs: none. Document delete, chat rename and delete, quarantine list, release and delete, and stage index version are implemented.
- Real personal data: person-name redaction, data subject requests, regional residency, encryption at rest.
- Deleting text from retained older index versions before they age out, from backups, or from the answer cache.
- A per-tenant platform admin: versions, the alias and flags are global ([api-contract.md](api-contract.md)).
- The audit log is hash chained but has no external anchor.
- Cross-tenant tests use synthetic tenants on one node.

## PII in chat messages

Questions and answers are redacted (the ingest classifier: SSN/SIN, cards with a Luhn check, email, phone, account numbers) before they are written to `chat_messages`, so history shows text such as "my SSN is [SIN]" and the raw value cannot be recovered. Generation, rewrite and retrieval use the original text in memory for that one request; cache keys use the redacted, normalised text; citations hold ids and spans only. `CHAT_REDACT_BEFORE_STORE` (default on) switches this; `CHAT_RETENTION_DAYS` (default 30) is the backstop: `python -m rag_platform.jobs.chat_retention retention` deletes older messages and empty sessions and `... backfill` redacts rows written before this change. Both run on the owner connection (`DATABASE_ADMIN_URL`), are idempotent and write one audit row per run. Regexes can miss novel formats; the retention window bounds that exposure. Tests: `tests/api/test_chat_pii.py`. ADR-0013.
