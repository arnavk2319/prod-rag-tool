#!/bin/sh
# One-shot: pull every model listed in config/models.yaml (key `model_id`), then exit.
# Every `model_id` is pulled, including entries with `enabled: false` (the file is JSON, so
# there is no cheap line-wise check in sh); drop an entry from the file to stop pulling it.
set -eu

MODELS_FILE="${MODELS_FILE:-/app/config/models.yaml}"
export OLLAMA_HOST="${OLLAMA_HOST:-http://ollama:11434}"

if [ ! -f "$MODELS_FILE" ]; then
    echo "ollama-pull: $MODELS_FILE not found" >&2
    exit 1
fi

tags=$(grep -oE '"model_id":[[:space:]]*"[^"]+"' "$MODELS_FILE" \
    | sed -E 's/^"model_id":[[:space:]]*"//; s/"$//' | grep -v '^$' | grep -vx 'mock' || true)
if [ -z "$tags" ]; then
    echo "ollama-pull: no model_id entries in $MODELS_FILE" >&2
    exit 1
fi

for tag in $tags; do
    echo "ollama-pull: pulling $tag"
    ollama pull "$tag"
done
echo "ollama-pull: done"
