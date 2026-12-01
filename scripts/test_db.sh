#!/usr/bin/env bash
# Run the DB-backed tests against a LOCAL Postgres plus a throwaway Redis.
# Needs TEST_DATABASE_URL (local only; the tests wipe the public schema). Optional MLflow tests
# run when MLFLOW_CONTRACT_URI is already set. Starts one uniquely named Redis container, sets
# TEST_REDIS_URL, and removes only that container on exit. Extra args go to pytest.
set -uo pipefail

if [ -z "${TEST_DATABASE_URL:-}" ]; then
  echo "TEST_DATABASE_URL is not set (local Postgres only; the tests reset the public schema)"
  exit 2
fi
case "$TEST_DATABASE_URL" in
  *@127.0.0.1[:/]* | *@localhost[:/]* | *@\[::1\][:/]*) ;;
  *) echo "TEST_DATABASE_URL must point at localhost"; exit 2 ;;
esac

name="t-redis-$$-$RANDOM"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM

docker run -d --name "$name" -p 127.0.0.1:0:6379 redis:7.4.2-alpine >/dev/null || exit 2
port=$(docker port "$name" 6379/tcp | head -n1 | sed 's/.*://')
for _ in $(seq 1 30); do
  docker exec "$name" redis-cli ping 2>/dev/null | grep -q PONG && break
  sleep 0.5
done
export TEST_REDIS_URL="redis://127.0.0.1:${port}/0"
uv run pytest -q -rs "${@:-tests}"
