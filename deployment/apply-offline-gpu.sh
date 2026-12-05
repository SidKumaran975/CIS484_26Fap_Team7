#!/usr/bin/env bash
# Run from the existing server checkout AFTER stopping the application.
# Usage: bash ~/capstone-gpu-fix/apply-offline-gpu.sh /absolute/path/to/stt/python
# No sudo, service management, database imports, migrations or resets.
set -euo pipefail
payload="$HOME/capstone-gpu-fix"
repo="$HOME/CIS484_26Fap_Team7/CIS484_26Fap_Team7"
stt_python="${1:?Supply the absolute path of the Python used for speech-to-text}"
[[ "$stt_python" = /* && -x "$stt_python" ]] || { echo 'Invalid Python path'; exit 1; }
cd "$repo"
[[ "$(git rev-parse --show-toplevel)" = "$repo" ]] || { echo 'Wrong repository'; exit 1; }
[[ "$(uname -m)" = x86_64 ]] || { echo 'These wheels require Linux x86_64'; exit 1; }
"$stt_python" -c 'import sys; assert sys.prefix != sys.base_prefix, "Use the existing STT virtual environment, not system Python"; assert sys.version_info[:2] == (3,10), "Expected the existing Python 3.10 STT environment; inspect before proceeding"; import faster_whisper, ctranslate2; print("STT Python:", sys.executable, "CTranslate2:", ctranslate2.__version__)'
"$stt_python" - <<'PY'
import socket
for port in (8400, 8401):
    with socket.socket() as sock:
        sock.settimeout(1)
        if sock.connect_ex(('127.0.0.1', port)) == 0:
            raise SystemExit(f'STOP: port {port} is still listening; stop the Capstone application before updating')
PY
nvidia-smi
(cd "$payload" && sha256sum -c SHA256SUMS)
git bundle verify "$payload/capstone-gpu-fix.bundle"
base="$(cat "$payload/BASE-COMMIT.txt")"
target="$(cat "$payload/COMMIT.txt")"
head="$(git rev-parse HEAD)"
[[ "$head" = "$base" || "$head" = "$target" ]] || {
  echo "STOP: expected base $base or already-installed $target, found $head. No update performed."; exit 1;
}
git diff --cached --quiet || { echo 'STOP: staged server changes need review'; exit 1; }
while IFS= read -r file; do
  [[ "$file" = speech-to-text/index.html ]] || {
    echo "STOP: unexpected tracked server edit: $file"; exit 1;
  }
done < <(git diff --name-only)
if ! git diff --quiet -- speech-to-text/index.html; then
  "$stt_python" - <<'PY'
import pathlib, subprocess
path = 'speech-to-text/index.html'
original = subprocess.check_output(['git', 'show', 'HEAD:' + path]).decode().replace('\r\n', '\n')
actual = pathlib.Path(path).read_text().replace('\r\n', '\n')
assert actual == original.replace(':8001', ':8401'), 'STOP: index.html contains more than the known server port edits'
PY
fi
git fetch "$payload/capstone-gpu-fix.bundle" refs/heads/offline-gpu-fix:refs/remotes/offline/gpu-fix
[[ "$(git rev-parse refs/remotes/offline/gpu-fix)" = "$target" ]] || { echo 'Bundle target mismatch'; exit 1; }
git merge-base --is-ancestor HEAD "$target" || { echo 'Non-fast-forward update; stop'; exit 1; }
# Whitelist the reviewed GPU/portal files: no database or unrelated code update.
while IFS= read -r file; do
  case "$file" in
    pipeline.py|rag/cuda_runtime.py|speech-to-text/app.py|speech-to-text/index.html|deployment/gpu-wheels.txt|deployment/verify-offline-gpu.sh|deployment/verify_offline_gpu.py|deployment/apply-offline-gpu.sh|tests/test_cuda_runtime.py|tests/test_offline_portal.py) ;;
    *) echo "STOP: unexpected incoming file: $file"; exit 1 ;;
  esac
done < <(git diff --name-only HEAD "$target")
# Do not overwrite a server file at a path that the update is about to add.
while IFS= read -r file; do
  [[ ! -e "$file" ]] || { echo "STOP: existing untracked file would be replaced: $file"; exit 1; }
done < <(git diff --name-only --diff-filter=A HEAD "$target")
backup="$HOME/capstone-backups/gpu-update-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup"
git rev-parse HEAD > "$backup/previous-commit.txt"
git diff --binary > "$backup/server-changes.patch"
cp speech-to-text/index.html "$backup/index.html"
[[ ! -f start-ubuntu.sh ]] || cp -p start-ubuntu.sh "$backup/start-ubuntu.sh"
"$stt_python" -m pip freeze > "$backup/pip-before.txt"
"$stt_python" -m pip check
# A different installed version may be shared with Torch. Do not silently
# replace it without an offline rollback wheel and compatibility review.
"$stt_python" - <<'PY'
from importlib.metadata import PackageNotFoundError, version
for name, expected in [('nvidia-cublas-cu12','12.8.4.1'),('nvidia-cudnn-cu12','9.10.2.21')]:
    try:
        installed = version(name)
    except PackageNotFoundError:
        continue
    if installed != expected:
        raise SystemExit(f'STOP: {name} {installed} already installed; keep it until compatibility and rollback are reviewed')
PY
"$stt_python" -m pip install --no-index --no-deps --find-links "$payload/wheels" \
  nvidia-cublas-cu12==12.8.4.1 nvidia-cudnn-cu12==9.10.2.21
"$stt_python" -m pip check
# The old index is safely backed up; the new page reads PORT from the server.
git restore -- speech-to-text/index.html
if ! git merge --ff-only refs/remotes/offline/gpu-fix; then
  cp "$backup/index.html" speech-to-text/index.html
  echo "Merge failed. Original index restored; inspect backup $backup"; exit 1
fi
echo "Code installed: $(git rev-parse HEAD)"
echo "Configuration backup: $backup"
echo 'No application or database initializer has been run. Keep the app stopped until GPU verification passes.'
