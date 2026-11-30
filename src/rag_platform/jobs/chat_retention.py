"""`python -m rag_platform.jobs.chat_retention retention|backfill` (ADR-0013).

Both jobs span tenants, so they run on the owner connection (`DATABASE_ADMIN_URL`, same as
`rag-audit`; ADR-0010). `rag_app` has DELETE on the chat tables but only inside one tenant's RLS.
Each run is idempotent and writes one `audit_log` row (system event, counts only, no text).

retention: delete messages older than CHAT_RETENTION_DAYS, then sessions that are empty and
           older than the same cutoff. A second run deletes nothing new.
backfill:  redact PII in existing rows in batches (keyset on message_id). Placeholders never
           match the patterns again, so a second run changes nothing.
"""

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

from rag_platform.adapters import sql_audit
from rag_platform.adapters._pg import tx
from rag_platform.chat_pii_settings import get_chat_pii_settings
from rag_platform.services.chat_pii import redact_counts

ACTOR = "job:chat_retention"
_DEL_MESSAGES: LiteralString = "DELETE FROM chat_messages WHERE created_at < %s"
_DEL_SESSIONS: LiteralString = (
    "DELETE FROM chat_sessions s WHERE s.created_at < %s AND NOT EXISTS "
    "(SELECT 1 FROM chat_messages m WHERE m.session_id = s.session_id)"
)
_PAGE: LiteralString = (
    "SELECT message_id, content FROM chat_messages WHERE message_id > %s "
    "ORDER BY message_id LIMIT %s"
)
_UPDATE: LiteralString = "UPDATE chat_messages SET content = %s WHERE message_id = %s"


async def run_retention(
    admin_dsn: str, days: int, *, now: datetime | None = None
) -> dict[str, int]:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    async with tx(admin_dsn, role=None) as c:
        msgs = (await c.execute(_DEL_MESSAGES, (cutoff,))).rowcount
        sess = (await c.execute(_DEL_SESSIONS, (cutoff,))).rowcount
        result = {"messages_deleted": msgs, "sessions_deleted": sess}
        await sql_audit.append(
            c,
            tenant_id="",
            actor=ACTOR,
            action="chat.retention",
            target=None,
            detail={**result, "retention_days": days},
        )
    return result


async def run_backfill(admin_dsn: str, *, batch: int = 500) -> dict[str, int]:
    scanned = changed = 0
    last = ""
    while True:
        async with tx(admin_dsn, role=None) as c:
            rows: list[dict[str, Any]] = list(
                await (await c.execute(_PAGE, (last, batch))).fetchall()
            )
            for r in rows:
                new, counts = redact_counts(str(r["content"]))
                if counts and new != r["content"]:
                    await c.execute(_UPDATE, (new, r["message_id"]))
                    changed += 1
        scanned += len(rows)
        if len(rows) < batch:
            break
        last = str(rows[-1]["message_id"])
    result = {"scanned": scanned, "redacted": changed}
    async with tx(admin_dsn, role=None) as c:
        await sql_audit.append(
            c, tenant_id="", actor=ACTOR, action="chat.backfill", target=None, detail=result
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chat_retention")
    parser.add_argument("command", choices=["retention", "backfill"])
    args = parser.parse_args(argv)
    dsn = os.environ.get("DATABASE_ADMIN_URL", "")
    if not dsn:
        print("DATABASE_ADMIN_URL is not set (the job spans tenants: owner connection)")
        return 2
    try:
        if args.command == "retention":
            out = asyncio.run(run_retention(dsn, get_chat_pii_settings().chat_retention_days))
        else:
            out = asyncio.run(run_backfill(dsn))
    except Exception as exc:
        print(f"chat {args.command} failed: {type(exc).__name__}")
        return 1
    print(f"chat {args.command} done: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
