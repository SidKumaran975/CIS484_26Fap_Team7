#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source ./runtime.env
source ./server-implementation/site.env
if curl --noproxy '*' -fsS --max-time 3 "$OLLAMA_URL/api/tags" >/dev/null 2>&1; then
  echo 'Configured Ollama endpoint is already responding; no new instance started.'
  exit 0
fi
[[ -x "$OLLAMA_BIN" ]] || { echo 'Check OLLAMA_BIN in runtime.env: executable not found.' >&2; exit 1; }
[[ -d "$OLLAMA_MODELS/blobs" && -d "$OLLAMA_MODELS/manifests" ]] || { echo 'OLLAMA_MODELS must contain blobs/ and manifests/.' >&2; exit 1; }
mkdir -p logs
nohup env OLLAMA_HOST="$OLLAMA_URL" OLLAMA_MODELS="$OLLAMA_MODELS" OLLAMA_NOPRUNE=1 OLLAMA_NO_CLOUD=1 "$OLLAMA_BIN" serve </dev/null >logs/ollama-user.log 2>&1 &
for attempt in {1..15}; do
  if curl --noproxy '*' -fsS --max-time 3 "$OLLAMA_URL/api/tags" >/dev/null 2>&1; then
    echo 'Local Ollama endpoint is responding. Run prepare.sh to verify model tags and embeddings.'
    exit 0
  fi
  sleep 2
done
tail -n 50 logs/ollama-user.log >&2
exit 1
