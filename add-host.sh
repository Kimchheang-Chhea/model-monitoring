#!/usr/bin/env bash
# Run on the HUB. Registers a new GPU server: creates its token and prints the command to run on that server.
#
#   sudo bash add-host.sh gpu02              create a token for host "gpu02"
#   sudo bash add-host.sh gpu02 --remove     revoke it (the agent gets HTTP 401 from then on)
#   sudo bash add-host.sh --list             list registered host names (never prints tokens)
#
# The hub re-reads the tokens file by itself: no restart needed.
# Env: HUB_URL=https://10.0.108.180:8443/api/ingest  (what the agent should post to; default: https://<first IP>:8443/api/ingest)
#      GPU_TOKENS_FILE=/etc/gpu-hub/tokens.txt
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }

TOKENS=${GPU_TOKENS_FILE:-/etc/gpu-hub/tokens.txt}
NAME=""; REMOVE=0; LIST=0
for a in "$@"; do
  case "$a" in
    --remove) REMOVE=1 ;;
    --list) LIST=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die "unknown option: $a" ;;
    *) [[ -z $NAME ]] || die "only one host name at a time"; NAME=$a ;;
  esac
done
[[ ${GPU_TEST_MODE:-} == 1 || $EUID -eq 0 ]] || die "run as root: sudo bash add-host.sh ..."
[[ -f $TOKENS ]] || die "$TOKENS not found: is the hub installed on this machine (install-fleet.sh)?"

if [[ $LIST -eq 1 ]]; then awk 'NF >= 2 && $1 !~ /^#/ { print $1 }' "$TOKENS"; exit 0; fi
[[ -n $NAME ]] || die "usage: sudo bash add-host.sh HOSTNAME   (see --help)"
[[ $NAME =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "host name may only contain letters, digits, '.', '_' and '-'"

exists=$(awk -v h="$NAME" '$1 == h { print "y"; exit }' "$TOKENS")

if [[ $REMOVE -eq 1 ]]; then
  [[ -n $exists ]] || die "host '$NAME' is not registered"
  tmp=$(mktemp "$TOKENS.XXXXXX"); chmod --reference="$TOKENS" "$tmp"; chown --reference="$TOKENS" "$tmp" 2>/dev/null || true
  awk -v h="$NAME" '$1 != h' "$TOKENS" > "$tmp"; mv "$tmp" "$TOKENS"
  echo "revoked '$NAME'. Its history stays in the dashboard until the retention period ends."
  exit 0
fi

[[ -z $exists ]] || die "host '$NAME' is already registered. Remove it first (--remove) if you want a new token."
TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
[[ -s $TOKENS && $(tail -c1 "$TOKENS" | wc -l) -eq 0 ]] && echo >> "$TOKENS"
echo "$NAME $TOKEN" >> "$TOKENS"

URL=${HUB_URL:-https://$(hostname -I 2>/dev/null | awk '{print $1}'):8443/api/ingest}
echo "Registered '$NAME'."
echo
echo "On the NEW server (copy the CA certificate and repo files there first, see the manual):"
echo
echo "  sudo bash install-agent.sh --hub-url $URL \\"
echo "       --token $TOKEN \\"
echo "       --hostname $NAME --ca-file /root/gpu-hub-root-ca.crt"
echo
echo "The token is a secret: send it over SSH only, never by chat or email."
