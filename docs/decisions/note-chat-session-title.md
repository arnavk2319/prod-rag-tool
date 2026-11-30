# Note: stored chat title (migration 0007)

## Why

`PATCH /v1/chats/{id}` (rename a chat) was a stub because `chat_sessions` had no place to keep a
title; every chat showed the fixed text "New chat". Migration 0007 adds a nullable `title text`
column with `CHECK (title ~ '\S' AND char_length(title) <= 200)`: a stored title has at least one
non-whitespace character and at most the contract's 200 characters. NULL means never renamed, and
the API shows "New chat" for it (list, get and rename responses). The OpenAPI contract is unchanged
(`ChatUpdate` request, `Chat` response, same error envelope).

The app role only ever needs to rewrite the title, so its table-level `UPDATE` on `chat_sessions`
becomes column-level `UPDATE (title)`. It can no longer rewrite `tenant_id`, `user_id` or
`created_at`. `SELECT`, `INSERT` and `DELETE` and row-level security are unchanged.

A title is untrusted user text. The handler trims it and refuses control, zero-width, bidi and
line-separator characters with the contract's 422 `validation_failed` (a fixed message that never
echoes the title). It is shown to its owner only, must be rendered as plain text by any UI, is
never logged or used as a metrics label, and is never an input to prompts or the query rewrite.
The update statement filters by tenant and owner on top of RLS; another user's chat, another
tenant's chat and an unknown id give the same 404 body as delete.

## Rollout

Adding a nullable column without a default is a metadata-only change (no table rewrite, existing
rows stay NULL), and the CHECK is trivially satisfied by NULL. The migration takes a short ACCESS
EXCLUSIVE lock on `chat_sessions`. It needs the `migration-approved` label. Deploy the migration
first, then the code: old code ignores the column. New code on an un-migrated database fails on
rename and on list/get (the column is selected), so do not skip the order.

## Rollback

`alembic downgrade 0006` restores table-level `UPDATE` for `rag_app`, drops the CHECK and drops the
column. Stored titles are lost (chats show "New chat" again); nothing else depends on them. It can
be re-applied.

## Data

Titles are user text stored per chat and deleted with the chat (see `docs/data-policy.md`).
