# ADR-0012 Expose audit `detail` in the audit API
Status: accepted
## Context
`GET /admin/audit` returns `AuditEntry` (seq, at, actor, action, target, hash) with cursor pagination (`limit`, `cursor`). Audit events carry a JSON `detail` (for example `rebased_from` on a rebased index version, `policy_id`) that is stored and hash-chained but not returned, so operators cannot see why a change happened. `detail` is free-form and could hold PII or secrets if a writer is careless.

## Decision
1. **Authz:** the route stays admin or auditor (403 others, 401 anonymous, unchanged). **Decision note:** `detail` is returned only to the admin role; auditors get the entries with `detail == {}`. No new route.
2. **Tenancy:** the listing keeps running under the caller's tenant RLS context, so tenant A admin never sees tenant B rows or detail. An integration test with `TEST_DATABASE_URL` proves it.
3. **Redaction (on read, never on write):** the stored row and its hash stay untouched so chain verification is unaffected. A pure `redact_detail()` applies an allow-list of known keys (`rebased_from`, `policy_id`, `version`, `reason_code`, and similar scalars). Everything else is replaced by `"[redacted]"`. Any key matching `(?i)(secret|token|password|api[_-]?key|authorization|email|ssn)` is redacted, and string values matching the existing PII detectors are masked. Strings are cut at 256 chars, nesting at depth 2, and serialized detail at 2 KB, with `{"_truncated": true}` set on overflow. Detail is never written to logs, traces or metrics, and only the keys and size may be logged.
4. **Response shape (additive):** `AuditEntry.detail: dict[str, JsonScalar | list | dict] = {}` is optional with default `{}`. Existing fields, ordering and cursor semantics are unchanged.
5. **Contract:** this is an additive OpenAPI change, so the minor version bumps per ADR-0004. Update the OpenAPI snapshot and contract test, and regenerate the UI client. Pagination is unchanged (cursor, `limit` max stays as is). The size caps keep page payloads bounded, at most `limit` x 2 KB.

**Migration:** none expected. `detail` is already persisted as JSONB. If the change needs the audit table lacks the column or needs a new RLS policy, stop and raise it, because any migration needs the human migration-approved label.

## Alternatives
- Return raw `detail`: simplest, but risks leaking PII or secrets to anyone with admin access, and bakes writer mistakes into the API.
- Redact on write: would change hashed content and break chain verification of existing rows.
- Separate `GET /admin/audit/{seq}` for detail: more surface and more round trips, with no security gain over the listing.
- Deny-list only: fails open for new keys. The allow-list plus pattern backstop fails closed.

## Consequences (cost, risk, reversibility)
- Cost: negligible, since redaction is in-process string work and no model calls are involved.
- Risk: the allow-list needs updating when new audit writers add keys, and unlisted keys show as `[redacted]` until then. Admins see more than before, which is limited to their own tenant.
- Reversibility: high. The field is additive and optional, and can be removed in the next major version. There is no data change.
