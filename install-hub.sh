#!/usr/bin/env bash
# Install the GPU monitoring hub as a systemd service. Run as root from the repo folder:
#   sudo bash install-hub.sh --host "$(hostname)"
# Options:
#   --host NAME     create a token for this GPU server (repeat for several servers)
#   --port N        port the hub listens on (default 8091; the old dashboard uses 8090)
#   --listen ADDR   address to listen on (default 127.0.0.1; the hub has no login of its own)
# Safe to re-run: existing config and tokens are never overwritten.
set -euo pipefail

ROOT="${GPU_ROOT:-}"   # test hook: install into a scratch directory instead of /
PORT=8091
LISTEN=127.0.0.1
HOSTS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host)   [[ $# -ge 2 ]] || { echo "--host needs a name"; exit 1; }; HOSTS+=("$2"); shift 2 ;;
    --port)   [[ $# -ge 2 ]] || { echo "--port needs a number"; exit 1; }; PORT="$2"; shift 2 ;;
    --listen) [[ $# -ge 2 ]] || { echo "--listen needs an address"; exit 1; }; LISTEN="$2"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash install-hub.sh ..."; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ && "$PORT" -ge 1 && "$PORT" -le 65535 ]] || { echo "Invalid port: $PORT"; exit 1; }
for h in "${HOSTS[@]+"${HOSTS[@]}"}"; do
  [[ "$h" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || { echo "Invalid host name: $h"; exit 1; }
done
for c in python3 systemctl openssl; do
  command -v "$c" >/dev/null || { echo "Missing required command: $c"; exit 1; }
done

SRC=$(cd -- "$(dirname -- "$0")" && pwd -P)
[[ -f "$SRC/hub.py" && -f "$SRC/hub.html" ]] || { echo "hub.py and hub.html must be next to this script"; exit 1; }
PY=$(command -v python3)
NOLOGIN=$(command -v nologin || echo /usr/sbin/nologin)

APP="$ROOT/opt/gpu-hub"
ETC="$ROOT/etc/gpu-hub"
VAR="$ROOT/var/lib/gpu-hub"
UNIT="$ROOT/etc/systemd/system/gpu-hub.service"

# Port check, unless our own service already holds it.
if [[ -z "$ROOT" ]] && ! systemctl is-active --quiet gpu-hub.service; then
  "$PY" - "$LISTEN" "$PORT" <<'PYEOF' || { echo "Port $PORT is already in use on $LISTEN. Choose another with --port."; exit 1; }
import socket, sys
with socket.socket() as s:
    s.bind((sys.argv[1], int(sys.argv[2])))
PYEOF
fi

id gpuhub >/dev/null 2>&1 || useradd --system --home-dir /var/lib/gpu-hub --shell "$NOLOGIN" gpuhub

install -d -m 755 "$APP"
install -m 644 "$SRC/hub.py" "$SRC/hub.html" "$APP/"
install -d -o root -g gpuhub -m 750 "$ETC"
install -d -o gpuhub -g gpuhub -m 750 "$VAR"

if [[ ! -f "$ETC/config.json" ]]; then
  cat > "$ETC/config.json" <<EOF
{
  "listen": "$LISTEN",
  "port": $PORT,
  "offline_after_seconds": 30,
  "history_interval_seconds": 60,
  "retention_days": 90,
  "database": "/var/lib/gpu-hub/metrics.db",
  "tokens_file": "/etc/gpu-hub/tokens.txt"
}
EOF
  echo "Wrote $ETC/config.json"
else
  echo "Keeping existing $ETC/config.json (not overwritten; --port/--listen ignored)"
fi
chown root:gpuhub "$ETC/config.json"; chmod 640 "$ETC/config.json"

TOKENS="$ETC/tokens.txt"
[[ -f "$TOKENS" ]] || { : > "$TOKENS"; echo "Created $TOKENS"; }
NEW_TOKENS=()
for h in "${HOSTS[@]+"${HOSTS[@]}"}"; do
  if awk -v h="$h" '$1 == h { found = 1 } END { exit !found }' "$TOKENS"; then
    echo "Token for $h already exists (kept)"
  else
    printf '%s %s\n' "$h" "$(openssl rand -hex 32)" >> "$TOKENS"
    NEW_TOKENS+=("$h")
    echo "Created token for $h"
  fi
done
chown root:gpuhub "$TOKENS"; chmod 640 "$TOKENS"

cat > "$UNIT" <<EOF
[Unit]
Description=GPU monitoring hub
After=network-online.target
Wants=network-online.target

[Service]
User=gpuhub
Group=gpuhub
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$PY /opt/gpu-hub/hub.py --config /etc/gpu-hub/config.json
Restart=always
RestartSec=5
CPUQuota=100%
MemoryMax=1G
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/gpu-hub

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable gpu-hub.service >/dev/null 2>&1 || systemctl enable gpu-hub.service
systemctl restart gpu-hub.service

if [[ -z "$ROOT" ]]; then
  RUN_PORT=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$ETC/config.json")
  RUN_LISTEN=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["listen"])' "$ETC/config.json")
  CHECK_HOST=$RUN_LISTEN; [[ "$CHECK_HOST" == "0.0.0.0" ]] && CHECK_HOST=127.0.0.1
  ok=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    if "$PY" - "$CHECK_HOST" "$RUN_PORT" <<'PYEOF' >/dev/null 2>&1; then ok=1; break; fi
import sys, urllib.request
urllib.request.urlopen("http://%s:%s/api/health" % (sys.argv[1], sys.argv[2]), timeout=2).read()
PYEOF
  done
  if [[ -n "$ok" ]]; then
    echo "Hub is running: http://$CHECK_HOST:$RUN_PORT/api/health answers."
  else
    echo "Hub did not answer in time. See: journalctl -u gpu-hub -n 30 --no-pager"
    exit 1
  fi
fi

echo
echo "Done. Tokens file: /etc/gpu-hub/tokens.txt (hostname and token per line; re-read automatically)."
if [[ ${#NEW_TOKENS[@]} -gt 0 ]]; then
  echo "Next: install the agent on each GPU server. On this server:"
  echo "  sudo bash install-agent.sh --hub-url http://127.0.0.1:${PORT}/api/ingest --token-from /etc/gpu-hub/tokens.txt"
fi
echo "Logs: journalctl -u gpu-hub -f"
