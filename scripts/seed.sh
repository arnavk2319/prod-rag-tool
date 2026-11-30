#!/usr/bin/env bash
# make seed: apply the schema, then load role labels + the synthetic corpus against the local stack.
# Dev-only default passwords match compose.yaml; override via env (never printed). Local hosts only.
set -eu
# shellcheck source=scripts/_envfile.sh
. "$(dirname "${BASH_SOURCE[0]}")/_envfile.sh"
case "${BIND_ADDR:-127.0.0.1}" in 127.0.0.1 | localhost | "" | 0.0.0.0) ;; *)
    echo "make seed: refusing non-local BIND_ADDR" >&2; exit 1 ;; esac
./scripts/migrate.sh
h=127.0.0.1; p="${POSTGRES_PORT:-5432}"
# shellcheck disable=SC1091
envpw() { local v; v=$(grep -E "^$1=" "${ENV_FILE:-.env}" 2>/dev/null | tail -n1 | cut -d= -f2- || true); echo "${!1:-${v:-$2}}"; }
owner=$(envpw RAG_OWNER_PASSWORD dev-only-owner-password)
svc=$(envpw RAG_SVC_PASSWORD dev-only-svc-password)
export SEED_DATABASE_URL="postgresql+psycopg://rag_owner:${owner}@${h}:${p}/ragapp"
export DATABASE_ADMIN_URL="$SEED_DATABASE_URL"
export DATABASE_URL="postgresql+psycopg://rag_svc:${svc}@${h}:${p}/ragapp"
export MLFLOW_TRACKING_URI="http://${h}:${MLFLOW_PORT:-5000}"
export PROVIDER="${PROVIDER:-fake}"
exec uv run python -m rag_platform.cli.seed_demo
