#!/usr/bin/env bash
# Usage: bash deployment/verify-offline-gpu.sh /absolute/path/to/stt/python [audio.wav]
# Does not import the web application or open any application database.
set -euo pipefail
cd "$(dirname "$0")/.."
stt_python="${1:?Supply the Python interpreter used for speech-to-text}"
cuda_paths="$("$stt_python" rag/cuda_runtime.py)"
if [[ -n "$cuda_paths" ]]; then
  export LD_LIBRARY_PATH="$cuda_paths${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
"$stt_python" deployment/verify_offline_gpu.py "${2:-}"
