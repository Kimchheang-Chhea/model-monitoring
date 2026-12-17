#!/usr/bin/env bash
# Put the dashboard behind HTTPS and a per-user login (Caddy), with an access log that records who logged in.
#
#   sudo bash install-proxy.sh --user alice                       first install (prompts for alice's password)
#   sudo bash install-proxy.sh --user alice --name 10.0.108.180   choose the address in the HTTPS certificate
#   sudo bash install-proxy.sh --port 8443                        choose the HTTPS port (default 8443)
#   sudo bash install-proxy.sh --uninstall                        remove this setup (Caddy itself stays installed)
#   bash install-proxy.sh --stage DIR --user alice                write files under DIR only (testing)
#
# Requires the hub from install-fleet.sh, listening on 127.0.0.1 only. Safe to re-run.
# More logins later: sudo bash dashboard-users.sh add NAME     Who logged in: sudo bash dashboard-users.sh logins
set -euo pipefail

ACTION=install
STAGE=0
ROOT=""
ADDR=""
PORT=8443
FIRST_USER=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --name)  ADDR="${2:?--name needs an address}"; shift ;;
    --port)  PORT="${2:?--port needs a number}"; shift ;;
    --user)  FIRST_USER="${2:?--user needs a name}"; shift ;;
    --uninstall) ACTION=uninstall ;;
    --stage) STAGE=1; ROOT="${2:?--stage needs a directory}"; shift ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }
P() { printf '%s%s' "$ROOT" "$1"; }

SRC=$(cd -- "$(dirname -- "$0")" && pwd -P)
CADDY_DIR=/etc/caddy
SNIPPET_REAL=$CADDY_DIR/gpu-hub.caddy
USERS_REAL=$CADDY_DIR/gpu-hub.users
LOG_REAL=/var/log/caddy/gpu-hub-access.log
CADDYFILE=$(P $CADDY_DIR/Caddyfile)
SNIPPET=$(P "$SNIPPET_REAL")
USERS=$(P "$USERS_REAL")
IMPORT_LINE="import $SNIPPET_REAL"

[[ $STAGE -eq 1 || $EUID -eq 0 ]] || die "run as root: sudo bash install-proxy.sh ..."
[[ $PORT =~ ^[0-9]+$ && $PORT -ge 1 && $PORT -le 65535 ]] || die "--port must be 1-65535"
[[ -z $ADDR || $ADDR =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || die "--name must be an IPv4 address or a host name"
command -v python3 >/dev/null || die "python3 not found"

# ---------------------------------------------------------------- uninstall
if [[ $ACTION == uninstall ]]; then
  rm -f "$SNIPPET"
  if [[ -f $CADDYFILE ]]; then
    grep -vF "$IMPORT_LINE" "$CADDYFILE" > "$CADDYFILE.new" || true
    mv -f "$CADDYFILE.new" "$CADDYFILE"
  fi
  if [[ $STAGE -eq 0 ]] && systemctl is-active --quiet caddy; then systemctl restart caddy || true; fi
  say "removed the dashboard proxy config. Kept: $USERS_REAL (logins) and $LOG_REAL (access log)."
  echo "Caddy is still installed. If you do not use it for anything else: sudo systemctl disable --now caddy"
  echo "The hub itself is unchanged and still listens on 127.0.0.1 only."
  exit 0
fi

# ---------------------------------------------------------------- preflight
HUBCFG=$(P /etc/gpu-hub/config.json)
HUB_LISTEN=127.0.0.1
HUB_PORT=8091
if [[ -f $HUBCFG ]]; then
  read -r HUB_LISTEN HUB_PORT < <(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c.get("listen","127.0.0.1"), c.get("port",8091))' "$HUBCFG") \
    || die "cannot read $HUBCFG"
elif [[ $STAGE -eq 0 ]]; then
  die "hub config $HUBCFG not found: run install-fleet.sh first"
fi
case $HUB_LISTEN in
  127.0.0.1|localhost|::1) ;;
  *) die "the hub listens on $HUB_LISTEN, so anyone on the network could reach it directly and skip the login.
Make it local-only first, then re-run this script:   sudo bash install-fleet.sh   (without HUB_LISTEN)" ;;
esac

if [[ -z $ADDR ]]; then
  ADDR=$(hostname -I 2>/dev/null | awk '{print $1}')
  [[ -n $ADDR ]] || die "cannot work out this server's address: pass --name ADDRESS"
fi

if [[ $STAGE -eq 0 ]]; then
  python3 - "$HUB_PORT" <<'PYEOF' || die "the hub does not answer on 127.0.0.1:$HUB_PORT: check 'systemctl status gpu-hub'"
import sys, urllib.request
urllib.request.urlopen("http://127.0.0.1:%s/api/health" % sys.argv[1], timeout=3).read()
PYEOF
fi

existing_users=0
[[ -f $USERS ]] && existing_users=$(awk 'NF >= 2 { n++ } END { print n + 0 }' "$USERS")
[[ -n $FIRST_USER || $existing_users -gt 0 ]] || die "no dashboard login exists yet: add --user NAME (for example: --user alice)"

PW=${GPU_USER_PASSWORD:-}
if [[ -n $FIRST_USER && -z $PW ]]; then
  [[ -t 0 ]] || die "no terminal to ask for the password: set GPU_USER_PASSWORD"
  read -rsp "Password for dashboard user '$FIRST_USER' (min 6 characters, with a number): " PW; echo
  read -rsp "Repeat password: " PW2; echo
  [[ $PW == "$PW2" ]] || die "passwords do not match"
fi

if [[ $STAGE -eq 0 ]]; then
  if ! systemctl is-active --quiet caddy; then
    python3 - "$PORT" <<'PYEOF' || die "port $PORT is already in use: choose another with --port"
import socket, sys
with socket.socket() as s:
    s.bind(("0.0.0.0", int(sys.argv[1])))
PYEOF
  fi
fi

# ---------------------------------------------------------------- caddy
install_caddy() {
  command -v apt-get >/dev/null || die "apt-get not found: install Caddy 2.x yourself (https://caddyserver.com/docs/install), then re-run"
  say "installing Caddy from the official repository (needs internet access)"
  export DEBIAN_FRONTEND=noninteractive
  {
    apt-get update -qq
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg ca-certificates
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq
    apt-get install -y -qq caddy
  } || die "could not install Caddy. Install it yourself (https://caddyserver.com/docs/install) and re-run this script"
}

if [[ $STAGE -eq 0 ]]; then
  command -v caddy >/dev/null || install_caddy
  if ! { getent group caddy >/dev/null && id caddy >/dev/null 2>&1; }; then
    die "user/group 'caddy' not found: install Caddy from its official package"
  fi
else
  command -v caddy >/dev/null || die "stage mode still needs a 'caddy' command (a stand-in is fine) for password hashing"
fi

ver=$(caddy version 2>/dev/null | head -n1 || true)
AUTH_PREF=basic_auth; AUTH_ALT=basicauth
if [[ $ver =~ v?([0-9]+)\.([0-9]+) ]]; then
  if (( BASH_REMATCH[1] < 2 || (BASH_REMATCH[1] == 2 && BASH_REMATCH[2] < 8) )); then AUTH_PREF=basicauth; AUTH_ALT=basic_auth; fi
  (( BASH_REMATCH[1] > 2 || (BASH_REMATCH[1] == 2 && BASH_REMATCH[2] >= 4) )) || echo "warning: Caddy $ver is old; features used here may be missing (2.8 or newer is recommended)"
fi

# ---------------------------------------------------------------- logins
mkdir -p "$(dirname "$USERS")"
if [[ -n $FIRST_USER ]]; then
  if awk -v u="$FIRST_USER" '$1 == u { f = 1 } END { exit !f }' "$USERS" 2>/dev/null; then sub=passwd; else sub=add; fi
  GPU_NO_RELOAD=1 GPU_TEST_MODE=$STAGE GPU_USERS_FILE="$USERS" GPU_USER_PASSWORD="$PW" \
    bash "$SRC/dashboard-users.sh" "$sub" "$FIRST_USER"
fi

# ---------------------------------------------------------------- config files (with rollback)
mkdir -p "$(dirname "$CADDYFILE")" "$(P /var/log/caddy)"
[[ $STAGE -eq 1 ]] || chown caddy:caddy /var/log/caddy

STAMP=$(date +%Y%m%d%H%M%S)
CF_BACKUP=""; CF_CREATED=0; SN_BACKUP=""
if [[ -f $SNIPPET ]]; then SN_BACKUP="$SNIPPET.bak-$STAMP"; cp -a "$SNIPPET" "$SN_BACKUP"; fi

write_main_caddyfile() {
  printf '{\n\tauto_https disable_redirects\n}\n\n%s\n' "$IMPORT_LINE" > "$CADDYFILE"
}

if [[ ! -f $CADDYFILE ]]; then
  write_main_caddyfile; chmod 644 "$CADDYFILE"; CF_CREATED=1
  say "created $CADDY_DIR/Caddyfile"
elif grep -qF "$IMPORT_LINE" "$CADDYFILE"; then
  say "Caddyfile already imports the dashboard config"
elif grep -q '/usr/share/caddy' "$CADDYFILE" && ! grep -q 'reverse_proxy' "$CADDYFILE"; then
  CF_BACKUP="$CADDYFILE.bak-$STAMP"; cp -a "$CADDYFILE" "$CF_BACKUP"
  write_main_caddyfile
  say "replaced the default sample Caddyfile (backup: $CF_BACKUP)"
else
  CF_BACKUP="$CADDYFILE.bak-$STAMP"; cp -a "$CADDYFILE" "$CF_BACKUP"
  printf '\n%s\n' "$IMPORT_LINE" >> "$CADDYFILE"
  say "added an import line to your existing Caddyfile (backup: $CF_BACKUP)"
  echo "note: your Caddyfile is customized, so I could not turn off Caddy's automatic port-80 redirect."
fi

rollback() {
  if [[ -n $CF_BACKUP ]]; then cp -a "$CF_BACKUP" "$CADDYFILE"; elif [[ $CF_CREATED -eq 1 ]]; then rm -f "$CADDYFILE"; fi
  if [[ -n $SN_BACKUP ]]; then cp -a "$SN_BACKUP" "$SNIPPET"; else rm -f "$SNIPPET"; fi
}

gen_snippet() {   # $1 = auth directive name, $2 = yes|no (use log_skip)
  local skip_poll="" skip_ingest=""
  if [[ $2 == yes ]]; then
    skip_poll=$'            @poll path /api/latest /api/health\n            log_skip @poll\n'
    skip_ingest=$'        log_skip\n'
  fi
  cat <<EOF
# Managed by install-proxy.sh. Re-running the script regenerates this file.
${ADDR}:${PORT} {
    tls internal
    encode gzip

    log {
        output file ${LOG_REAL} {
            roll_size 20MiB
            roll_keep 20
            roll_keep_for 2160h
        }
        format json
    }

    # Agents on other servers authenticate with their own token, checked by the hub.
    @ingest path /api/ingest
    handle @ingest {
${skip_ingest}        reverse_proxy 127.0.0.1:${HUB_PORT} {
            header_up -X-Gpu-User
        }
    }

    # Everything else needs a dashboard login. Requests that fail the login are always logged;
    # the dashboard's automatic refresh is not logged once the user is logged in.
    # The login name is passed to the hub (header X-Gpu-User, always overwritten here) so that each
    # person's dashboard choices can be saved under their own account.
    handle {
        route {
            $1 {
                import ${USERS_REAL}
            }
${skip_poll}            reverse_proxy 127.0.0.1:${HUB_PORT} {
                header_up X-Gpu-User {http.auth.user.id}
            }
        }
    }
}
EOF
}

chosen=""; last_err=""
for variant in "$AUTH_PREF yes" "$AUTH_PREF no" "$AUTH_ALT yes" "$AUTH_ALT no"; do
  read -r AUTH SKIP <<<"$variant"
  gen_snippet "$AUTH" "$SKIP" > "$SNIPPET"
  chmod 644 "$SNIPPET"
  if last_err=$(caddy validate --config "$CADDYFILE" --adapter caddyfile 2>&1); then chosen=$variant; break; fi
done
if [[ -z $chosen ]]; then
  rollback
  echo "$last_err" >&2
  die "Caddy rejected the generated configuration; nothing was changed. Send me the message above."
fi
read -r AUTH SKIP <<<"$chosen"
[[ $AUTH == "$AUTH_PREF" ]] || echo "note: used the '$AUTH' directive name for this Caddy version"
[[ $SKIP == yes ]] || echo "note: this Caddy has no log_skip: the dashboard's automatic refresh will appear in the access log (more log volume)"

if [[ $STAGE -eq 1 ]]; then
  say "staged under $ROOT (Caddy not touched). Variant: auth=$AUTH log_skip=$SKIP"
  exit 0
fi

chown -R caddy:caddy /var/log/caddy   # 'caddy validate' may have created the log file as root

# ---------------------------------------------------------------- start and verify
say "starting Caddy"
systemctl enable caddy >/dev/null 2>&1 || true
if ! systemctl restart caddy; then
  journalctl -u caddy -n 25 --no-pager || true
  rollback
  systemctl restart caddy || true
  die "Caddy failed to start; the previous configuration was restored (log above)"
fi

probe() {   # $1 method, $2 path, $3 optional user:password -> prints "STATUS WWW-Authenticate-header"
  python3 - "$ADDR" "$PORT" "$1" "$2" "${3:-}" <<'PYEOF'
import base64, http.client, ssl, sys
host, port, method, path, cred = sys.argv[1:6]
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
try:
    c = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=4)
    headers = {"Content-Type": "application/json"}
    if cred:
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
    c.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
    r = c.getresponse(); r.read()
    print(r.status, r.getheader("WWW-Authenticate") or "-")
except Exception as exc:
    print("ERR", type(exc).__name__, exc)
PYEOF
}

ok=0; out=""
for _ in $(seq 1 25); do
  out=$(probe GET /api/health) && [[ $out == 401* ]] && { ok=1; break; }
  sleep 1
done
if [[ $ok -ne 1 ]]; then
  echo "Caddy started but the HTTPS address did not answer as expected (got: $out)."
  journalctl -u caddy -n 25 --no-pager || true
  die "check the log above. Nothing was rolled back."
fi
say "HTTPS is up and the dashboard asks for a login"
if [[ -n $FIRST_USER ]]; then
  out=$(probe GET /api/health "$FIRST_USER:$PW")
  if [[ $out == 200* ]]; then say "login for '$FIRST_USER' works"; else echo "warning: login test for '$FIRST_USER' returned: $out"; fi
fi
out=$(probe POST /api/ingest)
if [[ $out == *Basic* ]]; then echo "warning: the agent path /api/ingest asks for a dashboard login: remote agents would be blocked"; else say "agent path /api/ingest is reachable without a dashboard login (the hub checks agent tokens)"; fi

CA_SRC=/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt
for _ in $(seq 1 20); do [[ -f $CA_SRC ]] && break; sleep 1; done
CA_OUT=/root/gpu-hub-root-ca.crt
if [[ -f $CA_SRC ]]; then cp "$CA_SRC" "$CA_OUT"; chmod 644 "$CA_OUT"; fi

echo
echo "Dashboard:   https://$ADDR:$PORT/"
if [[ -f $CA_OUT ]]; then
  echo "Certificate: browsers will warn that the certificate is not trusted, because it comes from this server's own"
  echo "             certificate authority. Either click through the warning, or install $CA_OUT"
  echo "             as a trusted root certificate on each PC (once). Copy it with: scp root@$ADDR:$CA_OUT ."
fi
echo "Logins:      sudo bash dashboard-users.sh add NAME | passwd NAME | remove NAME | list"
echo "Who logged:  sudo bash dashboard-users.sh logins        (last entries: dashboard-users.sh log 30)"
echo "Access log:  $LOG_REAL  (rotates at 20 MiB, keeps up to 90 days)"
ufw_state=$(ufw status 2>/dev/null || true)
if [[ $ufw_state == *"Status: active"* ]]; then
  echo "Firewall:    ufw is active. Allow your network:  sudo ufw allow from <your-network> to any port $PORT proto tcp"
fi
echo "The hub stays on 127.0.0.1:$HUB_PORT, so the old http://...:$HUB_PORT address is no longer reachable from other machines."
