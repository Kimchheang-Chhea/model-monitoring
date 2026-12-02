#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
command -v python3 >/dev/null
command -v systemctl >/dev/null
systemctl --user show-environment >/dev/null || { echo 'User systemd unavailable; run python3 app.py manually.'; exit 1; }
ROOT=$(pwd -P)
[[ "$ROOT" != *$'\n'* && "$ROOT" != *%* && "$ROOT" != *'"'* && "$ROOT" != *'\'* ]] || { echo 'Unsupported installation path'; exit 1; }
PY=$(command -v python3)
mkdir -p "$HOME/.config/systemd/user" data
chmod 700 data
if ! systemctl --user is-active --quiet model-monitoring.service; then
  python3 - <<'PY'
import socket,json
p=json.load(open('config.json'))['port']
with socket.socket() as s:s.bind(('127.0.0.1',p))
PY
fi
cat > "$HOME/.config/systemd/user/model-monitoring.service" <<EOF
[Unit]
Description=Model Monitoring monitoring
[Service]
WorkingDirectory="$ROOT"
ExecStart="$PY" "$ROOT/app.py"
EnvironmentFile=-"$ROOT/.env"
Restart=on-failure
RestartSec=5
CPUQuota=50%
MemoryMax=512M
NoNewPrivileges=true
UMask=0077
[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable model-monitoring.service
systemctl --user restart model-monitoring.service
systemctl --user is-active model-monitoring.service
printf '\nInstalled. Use SSH tunnel to access localhost:8090.\nFor startup without login, an administrator may enable user lingering with loginctl enable-linger.\n'
