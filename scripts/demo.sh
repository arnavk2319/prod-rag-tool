#!/usr/bin/env bash
# make demo: URL table, then the scripted walkthrough against the running local stack.
set -eu
# shellcheck source=scripts/_envfile.sh
. "$(dirname "${BASH_SOURCE[0]}")/_envfile.sh"
h="${BIND_ADDR:-127.0.0.1}"; [ "$h" = "0.0.0.0" ] && h=127.0.0.1
export DEMO_BASE_URL="${DEMO_BASE_URL:-http://$h:${API_PORT:-8000}}"
./scripts/urls.sh
echo "credentials: seeded users <role>-<tenant> (e.g. admin-bank-a); password is SEED_USER_PASSWORD (dev default in docs/auth.md); Grafana admin password is GRAFANA_ADMIN_PASSWORD in .env"
exec uv run python scripts/demo.py
