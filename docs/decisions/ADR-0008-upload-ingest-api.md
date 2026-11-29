# ADR-0008: Upload and ingest-status API (T-026)

Status: accepted (T-026). Builds on ADR-0004 (contract), ADR-0006 (pipeline) and `docs/auth.md`.

## Decisions

1. **Request body stays JSON** (`DocumentCreate`, base64 content), not multipart. The T-043 snapshot
   is the contract and the ticket says to implement to it; a multipart body would change the
   snapshot and the UI client. Limit: 20 MiB of decoded bytes (`MAX_UPLOAD_BYTES`); the base64
   length is checked before decoding so an oversize body never allocates the decoded bytes.
2. **Synchronous gate, asynchronous pipeline.** The route rejects before storing anything:
   oversize (413 `payload_too_large`), MIME not in the allow-list, extension/content mismatch
   (`type_mismatch`), zip-bomb-like PDF (`resource_limit`, same stream guard as the worker),
   empty or out-of-scope `acl_labels` (422 `validation_failed`). Everything else goes through
   `submit_upload` (T-010) and the worker, which may still quarantine or reject with a reason.
3. **Idempotency.** The same bytes in the same tenant already map to one job id (T-010). An
   `Idempotency-Key` adds replay safety on top: stored in a new table `idempotency_keys`
   (tenant, user, key, body fingerprint, response ids), valid 24 h. Same key and body replays the
   original 202; same key with a different body is 409 `conflict`. Postgres, not Redis, so the key
   and the job row are in one consistency domain and no new infra is needed.
4. **Ownership for pending documents.** `ingest_jobs` gains `user_id`, `title`, `acl_labels`
   (migration 0005, additive, nullable or defaulted). Before a document is live there is no
   `documents` row, so GET document/list use the job: visible to its uploader or an admin, in the
   caller's tenant. Live documents keep the ACL rule (non-empty subset of the caller's labels).
5. **Status mapping.** Job `queued/running/done/quarantined/rejected/failed` maps to document
   `received/parsing/live/quarantined/failed/failed`, and to job `state` `queued/running/succeeded/
   failed/failed`; `error` carries the reason code (never raw content). `?status=` is the
   `DocumentStatus` enum (422 `validation_failed` on unknown values) and is applied in the SQL
   that already filters tenant and ACL, so it cannot widen visibility.
6. **Quarantine list.** The admin route lives in `routes/admin.py` and is built with the admin API
   (T-027); this ticket ships the tenant-scoped SQL read (`list_quarantine`, reason only, no
   content) for it.

7. **Duplicate content from another user.** Job and document ids derive from (tenant, sha256), so
   the first uploader owns the job and its labels. A different non-admin user uploading the same
   bytes gets 409 `conflict` (an admin gets the existing ids). An idempotent replay returns
   status `received` as originally accepted; read the job for current progress. Retired
   (deleted) documents are not listed or readable.

## Consequences
Migration 0005 needs the `migration-approved` label. No new dependency, no new env var.
