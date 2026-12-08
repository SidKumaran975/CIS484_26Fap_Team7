#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source ./runtime.env
source ./server-implementation/site.env
"$STT_PYTHON" ./server-implementation/implementation.py setup
