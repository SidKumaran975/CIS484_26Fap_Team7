#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source ./deployment.env
source ./runtime.env
"$STT_PYTHON" - <<'PY'
import socket
for port in (18400,18401):
    with socket.socket() as sock:
        sock.settimeout(2)
        if sock.connect_ex(('127.0.0.1',port)) == 0:
            raise SystemExit('Stop the new application with Ctrl+C before backup. No process was stopped by this script.')
PY
members=(data deployment.env runtime.env server-implementation logs capstone.bundle avatar-input app/BabAvatar.png app/text-to-speech-model/voice.wav app/Wav2Lip/checkpoints/wav2lip.pth app/Wav2Lip/face_detection/detection/sfd/s3fd.pth)
[[ ! -d migration-backups ]] || members+=(migration-backups)
archive="$HOME/capstone-backup-$(date +%Y%m%d-%H%M%S).tar.gz"
[[ ! -e "$archive" ]] || { echo 'A backup with this timestamp already exists.' >&2; exit 1; }
tar -czf "$archive" "${members[@]}"
echo "Backup completed: $archive"
