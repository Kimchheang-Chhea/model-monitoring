#!/usr/bin/env bash
# Install THIS machine as both the GPU monitoring hub and a GPU agent (systemd services).
#
#   sudo bash install-fleet.sh                 install or update (safe to re-run)
#   sudo bash install-fleet.sh --uninstall     stop and remove services and code, keep data and tokens
#   sudo bash install-fleet.sh --purge         also delete data, config, tokens and the service users
#   bash install-fleet.sh --stage DIR          write all files under DIR only (no users, no systemd); for testing
#
# Environment overrides:
#   HUB_PORT=8091          port the hub listens on (the old model-monitoring dashboard uses 8090)
#   HUB_LISTEN=127.0.0.1   use 0.0.0.0 to reach the dashboard from your LAN (it has no login: LAN only)
#   AGENT_HOSTNAME=<name>  name this machine reports under (default: short hostname)
#   VLLM_METRICS_URL=http://127.0.0.1:8000/metrics   also record vLLM numbers (default: off)
#
# Re-running regenerates both config files from these settings. The tokens file is kept, and an
# existing token for this host is reused.
set -euo pipefail

ACTION=install
STAGE=0
ROOT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall) ACTION=uninstall ;;
    --purge) ACTION=purge ;;
    --stage) STAGE=1; ROOT="${2:?--stage needs a directory}"; shift ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

SRC=$(cd -- "$(dirname -- "$0")" && pwd -P)
DEST=/opt/gpu-fleet
HUB_PORT=${HUB_PORT:-8091}
HUB_LISTEN=${HUB_LISTEN:-127.0.0.1}
HOST_NAME=${AGENT_HOSTNAME:-$(hostname -s)}
VLLM_URL=${VLLM_METRICS_URL:-}
UNITDIR=/etc/systemd/system

if [[ $STAGE -eq 0 && $EUID -ne 0 ]]; then
  die "run as root: sudo bash install-fleet.sh"
fi

own() { [[ $STAGE -eq 1 ]] || chown "$1" "$2"; }
P() { printf '%s%s' "$ROOT" "$1"; }   # path under the staging root (empty root = real system)

# ---------------------------------------------------------------- uninstall
if [[ $ACTION != install ]]; then
  for svc in gpu-agent gpu-hub; do
    systemctl disable --now "$svc" 2>/dev/null || true
    rm -f "$UNITDIR/$svc.service"
  done
  systemctl daemon-reload
  rm -rf "$DEST" /etc/gpu-agent
  if [[ $ACTION == purge ]]; then
    rm -rf /etc/gpu-hub /var/lib/gpu-hub
    userdel gpuagent 2>/dev/null || true
    userdel gpuhub 2>/dev/null || true
    say "removed services, code, config, tokens, history database and service users"
  else
    say "removed services and code. Kept /etc/gpu-hub (config, tokens) and /var/lib/gpu-hub (history)."
  fi
  exit 0
fi

# ---------------------------------------------------------------- preflight
[[ $HOST_NAME =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "hostname '$HOST_NAME' has characters the hub does not accept; set AGENT_HOSTNAME to letters, digits, '.', '_' or '-'"
[[ -z $VLLM_URL || $VLLM_URL =~ ^https?://[^[:space:]\"\\]+$ ]] || die "VLLM_METRICS_URL must look like http://127.0.0.1:8000/metrics"
[[ $HUB_PORT =~ ^[0-9]+$ && $HUB_PORT -ge 1 && $HUB_PORT -le 65535 ]] || die "HUB_PORT must be 1-65535"
for f in hub.py hub.html agent.py; do [[ -f "$SRC/$f" ]] || die "$f not found next to this script ($SRC)"; done
command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || die "Python 3.8 or newer is required"
PY=$(command -v python3)

if [[ $STAGE -eq 0 ]]; then
  command -v systemctl >/dev/null || die "systemd (systemctl) not found"
  command -v nvidia-smi >/dev/null || die "nvidia-smi not found: the NVIDIA driver must be installed on this machine"
  nvidia-smi -L >/dev/null 2>&1 || die "nvidia-smi is installed but fails: run 'nvidia-smi' and fix that first"
  if ! systemctl is-active --quiet gpu-hub; then
    "$PY" - "$HUB_LISTEN" "$HUB_PORT" <<'PYEOF' || die "port $HUB_PORT on $HUB_LISTEN is already in use: pick another with HUB_PORT=NNNN (the old dashboard uses 8090)"
import socket, sys
with socket.socket() as s:
    s.bind((sys.argv[1], int(sys.argv[2])))
PYEOF
  fi
  if grep -Eq ' /proc .*hidepid=(1|2|invisible|noaccess)' /proc/mounts; then
    echo "warning: /proc is mounted with hidepid: the agent (unprivileged) will not see other users' process details."
  fi
fi

# ---------------------------------------------------------------- users
NOLOGIN=$(command -v nologin || echo /usr/sbin/nologin)
if [[ $STAGE -eq 0 ]]; then
  id gpuhub >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /var/lib/gpu-hub --shell "$NOLOGIN" gpuhub
  id gpuagent >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell "$NOLOGIN" gpuagent
  for u in gpuhub gpuagent; do
    runuser -u "$u" -- "$PY" -c 'import sys' >/dev/null 2>&1 || die "user '$u' cannot run $PY (is Python inside /root or a virtualenv?). Install the system python3 package and re-run."
  done
  if ! runuser -u gpuagent -- nvidia-smi -L >/dev/null 2>&1; then
    grp=$(stat -c %G /dev/nvidiactl 2>/dev/null || true)
    if [[ -n $grp && $grp != root && $grp != UNKNOWN ]]; then
      say "agent user cannot use the GPUs; adding gpuagent to group '$grp'"
      usermod -aG "$grp" gpuagent
    fi
    runuser -u gpuagent -- nvidia-smi -L >/dev/null 2>&1 || die "the unprivileged user 'gpuagent' cannot run nvidia-smi (check permissions of /dev/nvidia*)"
  fi
fi

# ---------------------------------------------------------------- files
say "installing files"
install -d -m 755 "$(P $DEST)"
install -m 755 "$SRC/hub.py" "$SRC/agent.py" "$(P $DEST)/"
install -m 644 "$SRC/hub.html" "$(P $DEST)/"
install -d -m 750 "$(P /etc/gpu-hub)"; own root:gpuhub "$(P /etc/gpu-hub)"
install -d -m 750 "$(P /var/lib/gpu-hub)"; own gpuhub:gpuhub "$(P /var/lib/gpu-hub)"
install -d -m 750 "$(P /etc/gpu-agent)"; own root:gpuagent "$(P /etc/gpu-agent)"

TOKENS=$(P /etc/gpu-hub/tokens.txt)
[[ -f $TOKENS ]] || { : > "$TOKENS"; }
chmod 640 "$TOKENS"; own root:gpuhub "$TOKENS"
TOKEN=$(awk -v h="$HOST_NAME" '$1 == h { print $2; exit }' "$TOKENS")
if [[ -z $TOKEN ]]; then
  TOKEN=$("$PY" -c 'import secrets; print(secrets.token_hex(32))')
  [[ -s $TOKENS && $(tail -c1 "$TOKENS" | wc -l) -eq 0 ]] && echo >> "$TOKENS"
  echo "$HOST_NAME $TOKEN" >> "$TOKENS"
  say "created a token for host '$HOST_NAME'"
else
  say "reusing the existing token for host '$HOST_NAME'"
fi

HUBCFG=$(P /etc/gpu-hub/config.json)
cat > "$HUBCFG" <<EOF
{
  "listen": "$HUB_LISTEN",
  "port": $HUB_PORT,
  "offline_after_seconds": 30,
  "history_interval_seconds": 60,
  "retention_days": 90,
  "database": "/var/lib/gpu-hub/metrics.db",
  "tokens_file": "/etc/gpu-hub/tokens.txt"
}
EOF
chmod 640 "$HUBCFG"; own root:gpuhub "$HUBCFG"

AGENTCFG=$(P /etc/gpu-agent/config.json)
cat > "$AGENTCFG" <<EOF
{
  "hub_url": "http://127.0.0.1:$HUB_PORT/api/ingest",
  "token": "$TOKEN",
  "hostname": "$HOST_NAME",
  "interval_seconds": 10,
  "timeout_seconds": 5,
  "ca_file": "",
  "extended_metrics": true,
  "disk_path": "/",
  "vllm_metrics_url": "$VLLM_URL"
}
EOF
chmod 640 "$AGENTCFG"; own root:gpuagent "$AGENTCFG"

# ---------------------------------------------------------------- systemd units
mkdir -p "$(P $UNITDIR)"
cat > "$(P $UNITDIR)/gpu-hub.service" <<EOF
[Unit]
Description=GPU monitoring hub
After=network.target

[Service]
User=gpuhub
Group=gpuhub
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$PY $DEST/hub.py --config /etc/gpu-hub/config.json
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

cat > "$(P $UNITDIR)/gpu-agent.service" <<EOF
[Unit]
Description=GPU monitoring agent
After=network.target gpu-hub.service
Wants=gpu-hub.service

[Service]
User=gpuagent
Group=gpuagent
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$PY $DEST/agent.py --config /etc/gpu-agent/config.json
Restart=always
RestartSec=10
CPUQuota=10%
MemoryMax=128M
NoNewPrivileges=true
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

if [[ $STAGE -eq 1 ]]; then
  say "staged under $ROOT (no users created, no services started)"
  exit 0
fi

# ---------------------------------------------------------------- start and verify
say "starting services"
systemctl daemon-reload
systemctl enable gpu-hub gpu-agent >/dev/null 2>&1
systemctl restart gpu-hub
systemctl restart gpu-agent

hub_get() {
  "$PY" - "$HUB_PORT" "$1" <<'PYEOF'
import sys, urllib.request
print(urllib.request.urlopen("http://127.0.0.1:%s%s" % (sys.argv[1], sys.argv[2]), timeout=3).read().decode())
PYEOF
}

ok=0
for _ in $(seq 1 25); do
  if out=$(hub_get /api/latest 2>/dev/null) && "$PY" -c '
import json, sys
d = json.loads(sys.argv[1])
sys.exit(0 if any(h["gpus"] for h in d["hosts"]) else 1)' "$out"; then ok=1; break; fi
  sleep 1
done

if [[ $ok -ne 1 ]]; then
  echo
  echo "The services started but no GPU data reached the hub within 25 seconds."
  systemctl --no-pager --lines=0 status gpu-hub gpu-agent || true
  echo "--- hub log:";   journalctl -u gpu-hub -n 15 --no-pager || true
  echo "--- agent log:"; journalctl -u gpu-agent -n 15 --no-pager || true
  exit 1
fi

GPUCOUNT=$(hub_get /api/latest | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(sum(len(h["gpus"]) for h in d["hosts"]))')
say "working: host '$HOST_NAME' is reporting $GPUCOUNT GPU(s) to the hub on port $HUB_PORT"
echo
if [[ $HUB_LISTEN == 127.0.0.1 ]]; then
  echo "Dashboard is local to this server. From your PC run:"
  echo "  ssh -N -L 8091:127.0.0.1:$HUB_PORT root@<this-server-address>"
  echo "then open http://127.0.0.1:8091"
else
  ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "Dashboard: http://${ip:-<this-server-address>}:$HUB_PORT   (no login: keep it on a trusted network)"
  ufw_state=$(ufw status 2>/dev/null || true)
  if [[ $ufw_state == *"Status: active"* ]]; then
    echo "ufw is active: allow your network, e.g.  ufw allow from <your-network> to any port $HUB_PORT proto tcp"
  fi
fi
echo
echo "Logs:   journalctl -u gpu-hub -f    journalctl -u gpu-agent -f"
echo "Remove: sudo bash install-fleet.sh --uninstall"
