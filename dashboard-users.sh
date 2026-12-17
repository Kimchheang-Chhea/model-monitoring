#!/usr/bin/env bash
# Manage dashboard logins (Caddy basic auth) and read the dashboard access log.
#
#   sudo bash dashboard-users.sh add NAME        create a login (prompts for a password)
#   sudo bash dashboard-users.sh passwd NAME     change a password
#   sudo bash dashboard-users.sh remove NAME     delete a login
#   sudo bash dashboard-users.sh list            list logins
#   sudo bash dashboard-users.sh logins [DAYS]   who logged in: per-user activity and failed logins (default 7 days)
#   sudo bash dashboard-users.sh log [N]         the last N access-log entries (default 30)
#
# Passwords are stored only as bcrypt hashes. For scripting, set GPU_USER_PASSWORD instead of being prompted.
set -euo pipefail

USERS_FILE=${GPU_USERS_FILE:-/etc/caddy/gpu-hub.users}
LOG_FILE=${GPU_ACCESS_LOG:-/var/log/caddy/gpu-hub-access.log}
NO_RELOAD=${GPU_NO_RELOAD:-0}     # 1 = do not validate/reload Caddy (used by install-proxy.sh and tests)
TEST_MODE=${GPU_TEST_MODE:-0}     # 1 = allow running without root and without the caddy group (tests only)
MIN_PW=6

die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

[[ $TEST_MODE -eq 1 || $EUID -eq 0 ]] || die "run as root: sudo bash dashboard-users.sh ..."

valid_name() { [[ $1 =~ ^[a-z0-9][a-z0-9._-]{0,31}$ ]]; }

user_exists() { [[ -f $USERS_FILE ]] && awk -v u="$1" '$1 == u { f = 1 } END { exit !f }' "$USERS_FILE"; }

count_users() { [[ -f $USERS_FILE ]] && awk 'NF >= 2 { n++ } END { print n + 0 }' "$USERS_FILE" || echo 0; }

read_password() {
  if [[ -n ${GPU_USER_PASSWORD:-} ]]; then PW=$GPU_USER_PASSWORD
  else
    [[ -t 0 ]] || die "no terminal to prompt on: set GPU_USER_PASSWORD"
    local a b
    read -rsp "Password for $1 (min $MIN_PW characters, with a number): " a; echo
    read -rsp "Repeat password: " b; echo
    [[ $a == "$b" ]] || die "passwords do not match"
    PW=$a
  fi
  [[ ${#PW} -ge $MIN_PW ]] || die "password must be at least $MIN_PW characters"
  [[ $PW == *[0-9]* ]] || die "password must contain at least one number"
}

hash_password() {
  command -v caddy >/dev/null || die "caddy not found: run install-proxy.sh first"
  local h
  h=$(caddy hash-password --plaintext "$1") || die "caddy hash-password failed"
  [[ $h == \$2* ]] || die "unexpected hash format from caddy"
  printf '%s' "$h"
}

install_users() {   # $1 = temp file with the new content
  local dir tmp
  dir=$(dirname "$USERS_FILE"); mkdir -p "$dir"
  tmp=$(mktemp "$dir/.gpu-hub.users.XXXXXX")
  cat "$1" > "$tmp"
  chmod 640 "$tmp"
  if [[ $TEST_MODE -ne 1 ]]; then
    getent group caddy >/dev/null || { rm -f "$tmp"; die "group 'caddy' not found"; }
    chown root:caddy "$tmp"
  fi
  mv -f "$tmp" "$USERS_FILE"
}

reload_caddy() {
  [[ $NO_RELOAD -eq 1 ]] && return 0
  if ! systemctl is-active --quiet caddy; then
    echo "note: caddy is not running; the change takes effect when it starts."; return 0
  fi
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 || die "Caddy rejects the configuration after this change; the login file was updated, check: caddy validate --config /etc/caddy/Caddyfile"
  systemctl reload caddy
  say "Caddy reloaded"
}

cmd=${1:-}
case "$cmd" in
  add|passwd)
    name=${2:-}; [[ -n $name ]] || die "usage: dashboard-users.sh $cmd NAME"
    valid_name "$name" || die "user name must be 1-32 characters: lowercase letters, digits, '.', '_' or '-'"
    if [[ $cmd == add ]]; then user_exists "$name" && die "user '$name' already exists (use passwd to change the password)"
    else user_exists "$name" || die "user '$name' does not exist"; fi
    read_password "$name"
    hash=$(hash_password "$PW")
    new=$(mktemp); trap 'rm -f "$new"' EXIT
    { [[ -f $USERS_FILE ]] && awk -v u="$name" '$1 != u && NF >= 2' "$USERS_FILE" || true; printf '%s %s\n' "$name" "$hash"; } > "$new"
    install_users "$new"
    say "$( [[ $cmd == add ]] && echo "created" || echo "updated" ) login '$name'"
    reload_caddy
    ;;
  remove)
    name=${2:-}; [[ -n $name ]] || die "usage: dashboard-users.sh remove NAME"
    user_exists "$name" || die "user '$name' does not exist"
    [[ $(count_users) -gt 1 ]] || die "'$name' is the only login; add another one first (the dashboard needs at least one)"
    new=$(mktemp); trap 'rm -f "$new"' EXIT
    awk -v u="$name" '$1 != u && NF >= 2' "$USERS_FILE" > "$new"
    install_users "$new"
    say "removed login '$name'. Open sessions end when the browser next asks for the password."
    reload_caddy
    ;;
  list)
    [[ -f $USERS_FILE ]] || die "no users file yet ($USERS_FILE)"
    awk 'NF >= 2 { print $1 }' "$USERS_FILE" | sort
    ;;
  logins|log)
    command -v python3 >/dev/null || die "python3 not found"
    python3 - "$cmd" "${2:-}" "$LOG_FILE" <<'PYEOF'
import glob, gzip, json, os, sys, time
from datetime import datetime

mode, arg, log_file = sys.argv[1], sys.argv[2], sys.argv[3]
base, ext = os.path.splitext(log_file)
paths = sorted(set(glob.glob(log_file) + glob.glob(base + "-*" + ext) + glob.glob(base + "-*" + ext + ".gz")),
               key=lambda p: os.path.getmtime(p))
if not paths:
    sys.exit("no access log found at %s (nobody has opened the dashboard yet, or the log path differs)" % log_file)

def entries():
    for p in paths:
        opener = gzip.open if p.endswith(".gz") else open
        try:
            with opener(p, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(e, dict) and "request" in e and "status" in e:
                        yield e
        except OSError as exc:
            print("warning: cannot read %s: %s" % (p, exc), file=sys.stderr)

def when(ts):
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")

def ip(e):
    r = e.get("request", {})
    return r.get("client_ip") or r.get("remote_ip") or "-"

if mode == "log":
    try:
        n = int(arg) if arg else 30
    except ValueError:
        sys.exit("N must be a number")
    rows = list(entries())[-max(n, 1):]
    for e in rows:
        r = e["request"]
        print("%s  %-12s %-15s %-4s %-3s %s" % (when(e.get("ts", 0)), e.get("user_id") or "-", ip(e),
                                                r.get("method", "-"), e["status"], r.get("uri", "-")))
    sys.exit(0)

try:
    days = float(arg) if arg else 7.0
except ValueError:
    sys.exit("DAYS must be a number")
since = time.time() - days * 86400
users, failed = {}, {}
for e in entries():
    ts = float(e.get("ts", 0))
    if ts < since:
        continue
    sent_credentials = any(k.lower() == "authorization" for k in e["request"].get("headers", {}))
    if e["status"] == 401:
        if not sent_credentials:
            continue   # the browser's first request, before it sends the password: normal
        f = failed.setdefault(ip(e), [0, 0])
        f[0] += 1
        f[1] = max(f[1], ts)
    elif e.get("user_id"):
        u = users.setdefault(e["user_id"], {"n": 0, "last": 0, "ip": "-", "ips": set()})
        u["n"] += 1
        u["ips"].add(ip(e))
        if ts >= u["last"]:
            u["last"], u["ip"] = ts, ip(e)

print("Dashboard access, last %g day(s)\n" % days)
if users:
    print("%-16s %9s  %-19s  %-15s  %s" % ("USER", "REQUESTS", "LAST SEEN", "LAST IP", "DISTINCT IPS"))
    for name, u in sorted(users.items(), key=lambda kv: -kv[1]["last"]):
        print("%-16s %9d  %-19s  %-15s  %d" % (name, u["n"], when(u["last"]), u["ip"], len(u["ips"])))
    print("\nREQUESTS counts page loads, history and exports. The automatic 5-second refresh is not logged.")
else:
    print("No successful logins in this period.")
print()
if failed:
    print("Failed logins (wrong user or password). The attempted user name is not recorded.")
    print("%-15s %7s  %s" % ("IP", "COUNT", "LAST ATTEMPT"))
    for addr, (n, last) in sorted(failed.items(), key=lambda kv: -kv[1][1]):
        print("%-15s %7d  %s" % (addr, n, when(last)))
else:
    print("No failed logins in this period.")
PYEOF
    ;;
  -h|--help|help|"") sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; [[ -n $cmd ]] || exit 2 ;;
  *) die "unknown command '$cmd' (try: add, passwd, remove, list, logins, log)" ;;
esac
