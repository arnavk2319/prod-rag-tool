#!/usr/bin/env bash
# make secrets: write the owner DSN file used by the dbadmin service (compose file secret).
# Local dev only; the file is gitignored and never printed. In production the orchestrator's secret
# store provides /run/secrets/rag_owner_dsn instead. Idempotent: rewritten only when it differs.
set -eu
f="${ENV_FILE:-.env}"
pw="${RAG_OWNER_PASSWORD:-}"
if [ -z "$pw" ] && [ -f "$f" ]; then
    pw=$(grep -E '^[[:space:]]*RAG_OWNER_PASSWORD=' "$f" | tail -n1 | cut -d= -f2- | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//; s/^"(.*)"$/\1/' || true)
fi
pw="${pw:-dev-only-owner-password}"
dsn="postgresql+psycopg://rag_owner:${pw}@postgres:5432/ragapp"
mkdir -p .secrets && chmod 700 .secrets
if [ ! -f .secrets/rag_owner_dsn ] || [ "$(cat .secrets/rag_owner_dsn)" != "$dsn" ]; then
    printf '%s' "$dsn" >.secrets/rag_owner_dsn
    echo "secrets: wrote .secrets/rag_owner_dsn"
fi
# readable inside the container (non-root user); the directory stays private on the host
chmod 644 .secrets/rag_owner_dsn
