#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source ./deployment.env
source ./runtime.env
[[ "$COQUI_TOS_AGREED" == 1 ]] || { echo 'Review XTTS terms; set acceptance in site.env and rerun prepare.sh.' >&2; exit 1; }
"$STT_PYTHON" - <<'PY'
import socket
for port in (18400,18401):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',port))
print('Application ports are available.')
PY
curl --noproxy '*' -fsS --max-time 10 "$OLLAMA_URL/api/tags" >/dev/null
mkdir -p logs
cd app
"$STT_PYTHON" pipeline.py 2>&1 | tee -a ../logs/application.log
