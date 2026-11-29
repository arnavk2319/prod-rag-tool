#!/usr/bin/env bash
# Idempotent: make sure .env exists and GRAFANA_ADMIN_PASSWORD is a generated secret (never a default).
# Replaces an empty value or the .env.example placeholder; leaves any other value alone. Never prints it.
set -euo pipefail
f="${ENV_FILE:-.env}"
[ -f "$f" ] || { [ -f .env.example ] && cp .env.example "$f" || : > "$f"; }
cur=$(grep -E '^GRAFANA_ADMIN_PASSWORD=' "$f" | tail -n1 | cut -d= -f2- || true)
if [ -z "$cur" ] || [ "$cur" = "change-me-dev-only" ]; then
    pw=$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)
    tmp=$(mktemp)
    grep -v '^GRAFANA_ADMIN_PASSWORD=' "$f" >"$tmp" || true
    printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$pw" >>"$tmp"
    cat "$tmp" >"$f" && rm -f "$tmp"
    chmod 600 "$f" 2>/dev/null || true
    echo "bootstrap-env: generated GRAFANA_ADMIN_PASSWORD in $f"
fi
