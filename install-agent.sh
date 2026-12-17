#!/usr/bin/env bash
# Install the GPU monitoring agent on a GPU server that reports to a hub elsewhere (systemd service).
#
#   sudo bash install-agent.sh --hub-url URL --token TOKEN [--hostname NAME] [--ca-file FILE] [--vllm-url URL]
#   sudo bash install-agent.sh --uninstall        remove the service, code and config
#   bash install-agent.sh --stage DIR ...         write files under DIR only (for testing)
#
# Get URL and TOKEN by running "sudo bash add-host.sh NAME" on the hub; it prints the whole command.
# --vllm-url (for example http://127.0.0.1:8000/metrics) also records vLLM numbers; default: off.
# --ca-file is the hub's root certificate (needed when the hub uses https with Caddy's own CA).
# Safe to re-run: the config is rewritten and the service restarted.
set -euo pipefail

ACTION=install; STAGE=0; ROOT=""; HUB_URL=""; TOKEN=""; HOST_NAME=$(hostname -s); CA_SRC=""; VLLM_URL=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --hub-url) HUB_URL=${2:?}; shift ;;
    --token) TOKEN=${2:?}; shift ;;
    --hostname) HOST_NAME=${2:?}; shift ;;
    --ca-file) CA_SRC=${2:?}; shift ;;
    --vllm-url) VLLM_URL=${2:?}; shift ;;
    --uninstall) ACTION=uninstall ;;
    --stage) STAGE=1; ROOT=${2:?--stage needs a directory}; shift ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }
P() { printf '%s%s' "$ROOT" "$1"; }
own() { [[ $STAGE -eq 1 ]] || chown "$1" "$2"; }
SRC=$(cd -- "$(dirname -- "$0")" && pwd -P)
DEST=/opt/gpu-agent
UNIT=$(P /etc/systemd/system/gpu-agent.service)

[[ $STAGE -eq 1 || $EUID -eq 0 ]] || die "run as root: sudo bash install-agent.sh ..."

if [[ $ACTION == uninstall ]]; then
  systemctl disable --now gpu-agent 2>/dev/null || true
  rm -f "$UNIT"; rm -rf "$(P $DEST)" "$(P /etc/gpu-agent)"
  [[ $STAGE -eq 1 ]] || { systemctl daemon-reload; userdel gpuagent 2>/dev/null || true; }
  say "agent removed"; exit 0
fi

[[ -n $HUB_URL && -n $TOKEN ]] || die "--hub-url and --token are required (run add-host.sh on the hub to get them)"
[[ $HUB_URL =~ ^https?://[^[:space:]\"\\]+$ ]] || die "--hub-url must look like https://HOST:PORT/api/ingest"
[[ $HUB_URL == */api/ingest ]] || die "--hub-url must end with /api/ingest"
[[ $TOKEN =~ ^[A-Za-z0-9]{32,}$ ]] || die "--token looks wrong (expected the long hex string from add-host.sh)"
[[ $HOST_NAME =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "host name may only contain letters, digits, '.', '_' and '-'"
if [[ $HUB_URL == https://* && -z $CA_SRC ]]; then
  echo "note: https without --ca-file works only if the hub's certificate is from a public CA (not Caddy's own CA)."
fi
[[ -z $VLLM_URL || $VLLM_URL =~ ^https?://[^[:space:]\"\\]+$ ]] || die "--vllm-url must look like http://127.0.0.1:8000/metrics"
[[ -z $CA_SRC || -f $CA_SRC ]] || die "CA file not found: $CA_SRC"
[[ -f $SRC/agent.py ]] || die "agent.py not found next to this script ($SRC)"
command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || die "Python 3.8 or newer is required"
PY=$(command -v python3)

NOLOGIN=$(command -v nologin || echo /usr/sbin/nologin)
if [[ $STAGE -eq 0 ]]; then
  command -v systemctl >/dev/null || die "systemd (systemctl) not found"
  command -v nvidia-smi >/dev/null || die "nvidia-smi not found: install the NVIDIA driver first"
  nvidia-smi -L >/dev/null 2>&1 || die "nvidia-smi fails: run 'nvidia-smi' and fix that first"
  id gpuagent >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell "$NOLOGIN" gpuagent
  runuser -u gpuagent -- "$PY" -c 'import sys' >/dev/null 2>&1 || die "user gpuagent cannot run $PY (Python inside /root or a virtualenv?): use the system python3"
  if ! runuser -u gpuagent -- nvidia-smi -L >/dev/null 2>&1; then
    grp=$(stat -c %G /dev/nvidiactl 2>/dev/null || true)
    [[ -n $grp && $grp != root && $grp != UNKNOWN ]] && usermod -aG "$grp" gpuagent
    runuser -u gpuagent -- nvidia-smi -L >/dev/null 2>&1 || die "user gpuagent cannot run nvidia-smi (check /dev/nvidia* permissions)"
  fi
fi

say "installing files"
install -d -m 755 "$(P $DEST)"; install -m 755 "$SRC/agent.py" "$(P $DEST)/agent.py"
install -d -m 750 "$(P /etc/gpu-agent)"; own root:gpuagent "$(P /etc/gpu-agent)"
CA_DST=""
if [[ -n $CA_SRC ]]; then
  CA_DST=/etc/gpu-agent/hub-ca.crt
  install -m 644 "$CA_SRC" "$(P $CA_DST)"
fi
CFG=$(P /etc/gpu-agent/config.json)
cat > "$CFG" <<EOT
{
  "hub_url": "$HUB_URL",
  "token": "$TOKEN",
  "hostname": "$HOST_NAME",
  "interval_seconds": 10,
  "timeout_seconds": 5,
  "ca_file": "$CA_DST",
  "extended_metrics": true,
  "disk_path": "/",
  "vllm_metrics_url": "$VLLM_URL"
}
EOT
chmod 640 "$CFG"; own root:gpuagent "$CFG"

mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOT
[Unit]
Description=GPU monitoring agent
After=network-online.target
Wants=network-online.target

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
EOT

if [[ $STAGE -eq 1 ]]; then say "staged under $ROOT (no user, no service)"; exit 0; fi

say "testing one delivery to the hub"
if ! out=$(runuser -u gpuagent -- "$PY" "$DEST/agent.py" --config /etc/gpu-agent/config.json --once 2>&1); then
  echo "$out" >&2
  die "the hub did not accept a test snapshot (see the message above). Nothing was started."
fi
echo "$out"
systemctl daemon-reload
systemctl enable gpu-agent >/dev/null 2>&1
systemctl restart gpu-agent
sleep 2
systemctl is-active --quiet gpu-agent || { journalctl -u gpu-agent -n 15 --no-pager; die "gpu-agent did not stay running"; }
say "working: '$HOST_NAME' now reports to $HUB_URL. It appears on the dashboard within about 10 seconds."
echo "Logs:   journalctl -u gpu-agent -f"
echo "Remove: sudo bash install-agent.sh --uninstall"
