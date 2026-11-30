# ADR-0013 PII in stored chat messages
Status: proposed

## Context
`chat_messages.content` stores the user's question verbatim, so a question containing an SSN or card number persists as raw PII. Logs, traces and metrics are already clean. The ingest PII classifier (`services/ingest/redaction.py`, typed placeholders, Luhn-checked cards, NFKC normalisation) is deterministic and cheap. The table has no write path in `src/` yet (only schema, RLS and grants), so there is little or no existing data to fix.

## Decision
Option (c), with redaction as the primary control and retention as the backstop.

1. **Redact before store.** The chat service calls the existing `redact()` on the user message and stores only the redacted text (`[SSN]`, `[CARD]` etc. placeholders). The classifier is reused as is, with no second implementation and no new dependency. Assistant messages are redacted the same way, since the model can echo input.
2. **Generation sees the original text for that one request, in memory only.** Query rewrite, retrieval and the cache key use the same text the answer used, so answers and citations are unchanged. Cache keys are computed from the redacted, normalised text, so two questions differing only in PII share a key. Nothing raw is persisted in a cache.
3. **Citations and traces keep structure only.** `citations` jsonb holds document id, chunk id and span, none of which come from user text. Traces keep the query hash, retrieved ids and scores, and redaction counts by type, and never the raw text.
4. **Retention backstop.** `CHAT_RETENTION_DAYS` (default 30, settable per deployment) controls a delete job that removes messages older than the window and sessions left empty. The job runs as an idempotent CLI (`python -m rag_platform.jobs.chat_retention`), scheduled by the deployer, and writes one `audit_log` row per run with the delete count.
5. **Backfill.** A one-off job in the same module re-runs `redact()` over existing rows in batches and updates `content` in place. It is idempotent, since placeholders do not match the patterns again. It is safe to run on empty tables.
6. **User-visible behaviour.** Chat history shows the redacted text, for example "my SSN is [SSN]". This is documented in the UI help text and the model card. Users cannot recover the raw text from history.

## Alternatives
- (a) Redact only: leaves messages forever. Rejected on its own because regexes miss novel formats.
- (b) Retention only: raw PII sits in the DB for the whole window, and a leak or backup in that window exposes it. Rejected as the primary control.
- Encrypt raw at rest: more key management and cost, and still stores PII. Rejected.
- NER or LLM-based detection: costs money per message and is non-deterministic. Deferred. Revisit if red-team finds regex gaps.

## Consequences (cost, risk, reversibility)
- Cost: regex only, with no model spend and no new dependency.
- Risk: regex misses are bounded by the retention window. History is less readable where redaction hits false positives (long digit strings).
- **Migration: not required for the core change.** Redaction is application code and the schema is unchanged. The retention job uses existing `DELETE` on `chat_messages`. **Check before implementing:** `rag_app` has `SELECT, INSERT, UPDATE` on these tables per 0001, 0004 and 0006. If `DELETE` is missing, add migration `0008_chat_retention_grants` (`GRANT DELETE ON chat_messages, chat_sessions TO rag_app`; downgrade `REVOKE DELETE`). That migration needs the human `migration-approved` label and is never run against a non-local DB. The retention job can instead run under the owner role, which avoids the migration. Prefer this, so the expected outcome is no migration. The existing write path is the INSERT INTO chat_messages in src/rag_platform/adapters/sql_access.py; redaction goes in front of it.
- Reversibility: redaction is a code flag (`CHAT_REDACT_BEFORE_STORE`, default on). Rollback is to turn it off or revert. Rows already redacted cannot be restored, which is intended.
- Tests (`-k chat_pii`, integration with `TEST_DATABASE_URL`): (1) a chat call with a test SSN and card leaves neither in `chat_messages.content`, and the placeholders are present; (2) the answer and citations equal those of the same question without PII (mock LLM); (3) the retention job deletes rows older than the window and keeps newer ones, and a second run is a no-op; (4) the backfill redacts seeded raw rows and is idempotent; (5) the existing log-scan test still passes; (6) RLS: the job cannot touch other tenants outside its admin path. `make eval` is unchanged because generation input is unchanged.
- Docs: remove the known-gap entries from the threat model and model card, and add an evidence-map row for PII.
