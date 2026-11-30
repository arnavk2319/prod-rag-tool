#!/usr/bin/env bash
# Clean-clone test: clone to a temp dir (never the working tree), cp .env.example .env, then
#   make doctor && make up && make seed && make demo
# open every printed URL, then make clean and check nothing from the run is left.
# Own compose project and free ports, so it cannot touch other stacks. Transcript is printed
# (tee it to keep it) and starts with hardware, Docker memory and date.
#
# Env: CLONE_SRC (default: this repo's toplevel)   CLEAN_CLONE_OVERLAY=1 (copy uncommitted changes
#   from the working tree into the clone; for checking a branch before it is committed)
#   WITH_OBS=1 (also make up-obs and check Grafana and Prometheus)   WITH_LLM=1 (also make up-llm;
#   needs the models, ~10 GB Docker memory; the demo itself stays in the mode PROVIDER selects)
#   CLEAN_CLONE_MAX_S (default 1500)   CLEAN_CLONE_KEEP=1 (keep the temp clone)
set -u
src="${CLONE_SRC:-$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)}"
max_s="${CLEAN_CLONE_MAX_S:-1500}"
rand=$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom | head -c 6 || true)
export COMPOSE_PROJECT_NAME="t039-${rand}"
tmp=$(mktemp -d "${TMPDIR:-/tmp}/cleanclone.XXXXXX")
start=$(date +%s)
fail=0
say() { printf '%s\n' "$*"; }
bad() { say "FAIL: $*"; fail=1; }

free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
for v in API_PORT MLFLOW_PORT POSTGRES_PORT GRAFANA_PORT PROMETHEUS_PORT OLLAMA_PORT; do
    export "$v=$(free_port)"
done
export BIND_ADDR=127.0.0.1 PROVIDER="${PROVIDER:-fake}"

say "# clean-clone test"
say "date:      $(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "hardware:  $(uname -srm); cpus $(getconf _NPROCESSORS_ONLN 2>/dev/null || echo '?')"
say "docker:    memory $(( $(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0) / 1024 / 1024 / 1024 )) GB, $(docker --version 2>/dev/null)"
say "source:    $src   project: $COMPOSE_PROJECT_NAME   clone: $tmp/repo"
say "mode:      PROVIDER=$PROVIDER (fake = fake-extractive; no real model)"

cleanup() {
    if [ -d "$tmp/repo" ]; then
        (cd "$tmp/repo" && make clean >/dev/null 2>&1)
    fi
    left_c=$(docker ps -a -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ')
    left_v=$(docker volume ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ')
    [ "$left_c" = 0 ] && [ "$left_v" = 0 ] || bad "after make clean: $left_c containers and $left_v volumes remain"
    [ "$left_c" = 0 ] && [ "$left_v" = 0 ] && say "PASS: make clean left no containers or volumes"
    if [ "${CLEAN_CLONE_KEEP:-0}" != 1 ]; then
        case "$tmp" in */cleanclone.*) rm -r -- "$tmp" ;; esac
    fi
    elapsed=$(( $(date +%s) - start ))
    [ "$elapsed" -le "$max_s" ] || bad "took ${elapsed}s, limit ${max_s}s"
    [ "$fail" = 0 ] && say "RESULT: PASS in ${elapsed}s" || say "RESULT: FAIL in ${elapsed}s"
    exit "$fail"
}
trap cleanup EXIT

git clone --quiet "$src" "$tmp/repo" || { bad "git clone"; exit 1; }
cd "$tmp/repo" || exit 1
if [ "${CLEAN_CLONE_OVERLAY:-0}" = 1 ]; then
    (cd "$src" && git ls-files -z --cached --others --exclude-standard) | while IFS= read -r -d '' f; do
        [ -f "$src/$f" ] && { mkdir -p "$(dirname "$f")"; cp -p "$src/$f" "$f"; }
    done
    say "overlay:   uncommitted working-tree files copied into the clone"
fi
cp .env.example .env

run() { say "+ $*"; "$@" 2>&1 || { bad "$* (exit $?)"; return 1; }; }
{
    run make doctor && run make up && { [ "${WITH_OBS:-0}" != 1 ] || run make up-obs; } \
        && { [ "${WITH_LLM:-0}" != 1 ] || run make up-llm; } && run make seed && run make seed \
        && run make demo
} | tee "$tmp/run.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail=1
grep -q "FAIL" "$tmp/run.log" && fail=1

h=127.0.0.1
check() { # url
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$1" || true)
    if [ "$code" = 200 ]; then say "PASS: GET $1 -> 200"; else bad "GET $1 -> $code"; fi
}
for u in "http://$h:$API_PORT" "http://$h:$MLFLOW_PORT" ${WITH_OBS:+"http://$h:$GRAFANA_PORT" "http://$h:$PROMETHEUS_PORT"}; do
    grep -qF "$u" "$tmp/run.log" && say "PASS: transcript prints $u" || bad "transcript lacks $u"
done
check "http://$h:$API_PORT/healthz"
check "http://$h:$API_PORT/docs"
check "http://$h:$MLFLOW_PORT/health"
if [ "${WITH_OBS:-0}" = 1 ]; then
    check "http://$h:$GRAFANA_PORT/api/health"
    check "http://$h:$PROMETHEUS_PORT/-/ready"
fi
[ "${WITH_LLM:-0}" != 1 ] || check "http://$h:$OLLAMA_PORT/api/tags"
say "note: the web UI is a separate Vite app (web/), not part of the compose stack; not checked here"
