#!/usr/bin/env bash
# shellcheck disable=SC2034  # variables are read inside eval-ed check strings
# Tests for install-proxy.sh and dashboard-users.sh using a STAND-IN 'caddy'.
#
# The stand-in only lets the scripts' own logic run (file generation, permissions, Caddyfile handling,
# version fallbacks, rollback, refusals, log report). It does NOT understand Caddyfile syntax, so these tests
# cannot prove that real Caddy accepts the generated config. The installer checks that itself with the
# server's own 'caddy validate' before applying anything.
#
#   bash test_proxy.sh
set -uo pipefail
HERE=$(cd -- "$(dirname -- "$0")" && pwd -P)
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin"
cat > "$W/bin/caddy" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  version) echo "${FAKE_CADDY_VERSION:-v2.10.0 h1:fake}" ;;
  hash-password) shift; [[ $1 == --plaintext ]] && printf '$2a$14$FAKEHASH%s' "$(printf '%s' "$2" | md5sum | cut -c1-20)" ;;
  validate)
    cfg=""; while [[ $# -gt 0 ]]; do [[ $1 == --config ]] && cfg=$2; shift; done
    snippet=$(dirname "$cfg")/gpu-hub.caddy
    if [[ -n ${FAKE_REJECT:-} && -f $snippet ]] && grep -q "${FAKE_REJECT}" "$snippet"; then
      echo "Error: unrecognized directive: ${FAKE_REJECT}" >&2; exit 1; fi
    [[ -n ${FAKE_REJECT_ALL:-} ]] && { echo "Error: rejected" >&2; exit 1; }
    exit 0 ;;
esac
EOF
chmod +x "$W/bin/caddy"
export PATH="$W/bin:$PATH"
export GPU_USER_PASSWORD='correct-horse-9'

fails=0; n=0
ok()   { n=$((n+1)); echo "PASS $1"; }
bad()  { n=$((n+1)); fails=$((fails+1)); echo "FAIL $1${2:+  [$2]}"; }
check() { if eval "$2"; then ok "$1"; else bad "$1" "$2"; fi; }

new_root() {  # fresh staged root with a local-only hub config
  R=$(mktemp -d -p "$W"); mkdir -p "$R/etc/gpu-hub" "$R/etc/caddy"
  echo '{"listen":"127.0.0.1","port":8091}' > "$R/etc/gpu-hub/config.json"
}
proxy() { bash "$HERE/install-proxy.sh" --stage "$R" "$@"; }

# 1 fresh install
new_root
out=$(proxy --name 10.0.108.180 --user alice 2>&1); rc=$?
check "fresh install succeeds" "[[ $rc -eq 0 ]]"
check "Caddyfile has global block and import" "grep -q 'auto_https disable_redirects' $R/etc/caddy/Caddyfile && grep -q 'import /etc/caddy/gpu-hub.caddy' $R/etc/caddy/Caddyfile"
check "site address uses name and port" "grep -q '^10.0.108.180:8443 {' $R/etc/caddy/gpu-hub.caddy"
check "tls internal and login import present" "grep -q 'tls internal' $R/etc/caddy/gpu-hub.caddy && grep -q 'import /etc/caddy/gpu-hub.users' $R/etc/caddy/gpu-hub.caddy"
check "hub proxied on its configured port" "grep -q 'reverse_proxy 127.0.0.1:8091' $R/etc/caddy/gpu-hub.caddy"
check "ingest path is outside the login" "awk '/handle @ingest/,/^    }/' $R/etc/caddy/gpu-hub.caddy | grep -q reverse_proxy && ! awk '/handle @ingest/,/^    }/' $R/etc/caddy/gpu-hub.caddy | grep -q basic_auth"
check "login name is passed to the hub, overwriting any client value" "awk '/^    handle \\{/,0' $R/etc/caddy/gpu-hub.caddy | grep -q 'header_up X-Gpu-User {http.auth.user.id}'"
check "the header is stripped on the agent path so it cannot be forged" "awk '/handle @ingest/,/^    }/' $R/etc/caddy/gpu-hub.caddy | grep -q 'header_up -X-Gpu-User'"
check "the user header is set only after the login directive" "[[ \$(awk '/basic_auth|basicauth/{a=NR} /header_up X-Gpu-User/{h=NR} END{print (a>0 && h>a)}' $R/etc/caddy/gpu-hub.caddy) == 1 ]]"
check "log rotation keeps 90 days" "grep -q 'roll_keep_for 2160h' $R/etc/caddy/gpu-hub.caddy"
check "users file mode 640" "[[ \$(stat -c %a $R/etc/caddy/gpu-hub.users) == 640 ]]"
check "password is stored hashed, never in clear" "! grep -rq 'correct-horse-9' $R"
check "users file has 'alice <bcrypt hash>'" "grep -qE '^alice \\\$2a\\\$14\\\$' $R/etc/caddy/gpu-hub.users"

# 2 re-run is idempotent
out=$(proxy --name 10.0.108.180 --user alice 2>&1); rc=$?
check "re-run succeeds" "[[ $rc -eq 0 ]]"
check "re-run keeps a single alice" "[[ \$(grep -c '^alice ' $R/etc/caddy/gpu-hub.users) -eq 1 ]]"
check "re-run does not duplicate the import line" "[[ \$(grep -c 'import /etc/caddy/gpu-hub.caddy' $R/etc/caddy/Caddyfile) -eq 1 ]]"

# 3 existing stock Caddyfile is replaced with a backup
new_root; printf ':80 {\n\troot * /usr/share/caddy\n\tfile_server\n}\n' > "$R/etc/caddy/Caddyfile"
proxy --name 10.0.108.180 --user alice >/dev/null 2>&1
check "stock Caddyfile replaced" "! grep -q '/usr/share/caddy' $R/etc/caddy/Caddyfile && grep -q 'import /etc/caddy/gpu-hub.caddy' $R/etc/caddy/Caddyfile"
check "stock Caddyfile backed up" "ls $R/etc/caddy/Caddyfile.bak-* >/dev/null 2>&1 && grep -q '/usr/share/caddy' $R/etc/caddy/Caddyfile.bak-*"

# 4 customized Caddyfile is kept and only appended to
new_root; printf 'example.internal {\n\treverse_proxy 127.0.0.1:9000\n}\n' > "$R/etc/caddy/Caddyfile"; cp "$R/etc/caddy/Caddyfile" "$W/custom.orig"
out=$(proxy --name 10.0.108.180 --user alice 2>&1)
check "custom Caddyfile keeps its content" "head -n3 $R/etc/caddy/Caddyfile | diff -q - $W/custom.orig"
check "custom Caddyfile gets the import appended" "tail -n1 $R/etc/caddy/Caddyfile | grep -q 'import /etc/caddy/gpu-hub.caddy'"
check "custom Caddyfile backed up and user warned about port 80" "ls $R/etc/caddy/Caddyfile.bak-* >/dev/null 2>&1 && grep -q 'port-80' <<<\"\$out\""

# 5 version fallbacks
new_root; out=$(FAKE_REJECT=log_skip proxy --name 1.2.3.4 --user alice 2>&1)
check "falls back to no log_skip when Caddy rejects it" "! grep -q log_skip $R/etc/caddy/gpu-hub.caddy && grep -q 'basic_auth' $R/etc/caddy/gpu-hub.caddy && grep -q 'no log_skip' <<<\"\$out\""
new_root; out=$(FAKE_REJECT='basic_auth' proxy --name 1.2.3.4 --user alice 2>&1)
check "falls back to 'basicauth' when 'basic_auth' is rejected" "grep -q 'basicauth {' $R/etc/caddy/gpu-hub.caddy && ! grep -q 'basic_auth' $R/etc/caddy/gpu-hub.caddy"
new_root; out=$(FAKE_REJECT='log_skip\|basic_auth' proxy --name 1.2.3.4 --user alice 2>&1)
check "falls back on both at once" "grep -q 'basicauth {' $R/etc/caddy/gpu-hub.caddy && ! grep -q log_skip $R/etc/caddy/gpu-hub.caddy"
new_root; out=$(FAKE_CADDY_VERSION='v2.6.2 h1:x' proxy --name 1.2.3.4 --user alice 2>&1)
check "old Caddy (2.6) prefers 'basicauth'" "grep -q 'basicauth {' $R/etc/caddy/gpu-hub.caddy"

# 6 nothing validates: everything rolled back
new_root; printf 'example.internal {\n\treverse_proxy 127.0.0.1:9000\n}\n' > "$R/etc/caddy/Caddyfile"; cp "$R/etc/caddy/Caddyfile" "$W/custom.orig"
out=$(FAKE_REJECT_ALL=1 proxy --name 1.2.3.4 --user alice 2>&1); rc=$?
check "total rejection fails" "[[ $rc -ne 0 ]] && grep -q 'nothing was changed' <<<\"\$out\""
check "rollback restores the original Caddyfile" "diff -q $R/etc/caddy/Caddyfile $W/custom.orig"
check "rollback removes the generated snippet" "[[ ! -f $R/etc/caddy/gpu-hub.caddy ]]"
new_root; FAKE_REJECT_ALL=1 proxy --name 1.2.3.4 --user alice >/dev/null 2>&1
check "rollback removes a Caddyfile that did not exist before" "[[ ! -f $R/etc/caddy/Caddyfile ]]"

# 7 refusals
new_root; echo '{"listen":"0.0.0.0","port":8091}' > "$R/etc/gpu-hub/config.json"
out=$(proxy --name 1.2.3.4 --user alice 2>&1); rc=$?
check "refuses when the hub listens on the network" "[[ $rc -ne 0 ]] && grep -q 'skip the login' <<<\"\$out\" && [[ ! -f $R/etc/caddy/gpu-hub.caddy ]]"
new_root; out=$(proxy --name 1.2.3.4 2>&1); rc=$?
check "refuses with no login user at all" "[[ $rc -ne 0 ]] && grep -q 'no dashboard login' <<<\"\$out\""
new_root; out=$(proxy --name 'bad name;x' --user alice 2>&1); rc=$?
check "rejects a bad --name" "[[ $rc -ne 0 ]]"
new_root; out=$(proxy --port 99999 --name 1.2.3.4 --user alice 2>&1); rc=$?
check "rejects a bad --port" "[[ $rc -ne 0 ]]"
new_root; out=$(GPU_USER_PASSWORD=short proxy --name 1.2.3.4 --user alice 2>&1); rc=$?
check "rejects a short password (under 6)" "[[ $rc -ne 0 ]] && grep -q 'at least 6' <<<\"\$out\""
new_root; out=$(GPU_USER_PASSWORD=abcdefgh proxy --name 1.2.3.4 --user alice 2>&1); rc=$?
check "rejects a password with no number" "[[ $rc -ne 0 ]] && grep -q 'at least one number' <<<\"\$out\""
new_root; out=$(GPU_USER_PASSWORD=abc123 proxy --name 1.2.3.4 --user alice 2>&1); rc=$?
check "accepts 6 characters with a number" "[[ $rc -eq 0 ]]"
new_root; out=$(proxy --name 1.2.3.4 --user 'Alice Smith' 2>&1); rc=$?
check "rejects an invalid user name" "[[ $rc -ne 0 ]]"

# 8 user management
new_root; proxy --name 1.2.3.4 --user alice >/dev/null 2>&1
U="$R/etc/caddy/gpu-hub.users"
du() { GPU_TEST_MODE=1 GPU_NO_RELOAD=1 GPU_USERS_FILE="$U" bash "$HERE/dashboard-users.sh" "$@"; }
out=$(du add bob 2>&1); check "add a second user" "[[ \$(du list | tr '\n' ' ') == 'alice bob ' ]]"
out=$(du add bob 2>&1); rc=$?; check "adding an existing user is refused" "[[ $rc -ne 0 ]] && grep -q 'already exists' <<<\"\$out\""
before=$(grep '^bob ' "$U"); GPU_USER_PASSWORD='another-pass-7' du passwd bob >/dev/null 2>&1
check "passwd changes the hash" "[[ \$(grep '^bob ' $U) != '$before' ]] && [[ \$(grep -c '^bob ' $U) -eq 1 ]]"
out=$(du passwd nobody 2>&1); rc=$?; check "passwd for an unknown user is refused" "[[ $rc -ne 0 ]]"
du remove bob >/dev/null 2>&1; check "remove a user" "[[ \$(du list | tr '\n' ' ') == 'alice ' ]]"
out=$(du remove alice 2>&1); rc=$?; check "removing the last user is refused" "[[ $rc -ne 0 ]] && grep -q 'only login' <<<\"\$out\" && du list | grep -q alice"
check "users file stays mode 640 after edits" "[[ \$(stat -c %a $U) == 640 ]]"

# 9 uninstall
new_root; proxy --name 1.2.3.4 --user alice >/dev/null 2>&1; proxy --uninstall >/dev/null 2>&1
check "uninstall removes the snippet and the import line, keeps logins" "[[ ! -f $R/etc/caddy/gpu-hub.caddy ]] && ! grep -q 'gpu-hub.caddy' $R/etc/caddy/Caddyfile && [[ -f $R/etc/caddy/gpu-hub.users ]]"

# 10 log report on Caddy-format lines
LOGDIR="$W/log"; mkdir -p "$LOGDIR"
python3 - "$LOGDIR" <<'PY'
import gzip, json, sys, time
d = sys.argv[1]; now = time.time()
def line(ts, ip, uri, status, user=None, auth=False, method="GET"):
    h = {"User-Agent": ["x"]}
    if auth: h["Authorization"] = ["REDACTED"]
    e = {"level": "info", "ts": ts, "logger": "http.log.access.log0", "msg": "handled request",
         "request": {"remote_ip": ip, "client_ip": ip, "method": method, "uri": uri, "headers": h}, "status": status}
    if user: e["user_id"] = user
    return json.dumps(e)
cur = [
  line(now-60,  "10.0.7.67", "/", 401),                                   # browser challenge: not a failure
  line(now-59,  "10.0.7.67", "/", 200, "alice", True),
  line(now-50,  "10.0.7.67", "/api/history?host=a", 200, "alice", True),
  line(now-30,  "10.0.7.99", "/", 401),                                   # challenge
  line(now-29,  "10.0.7.99", "/", 401, None, True),                       # wrong password
  line(now-20,  "10.0.7.99", "/", 401, None, True),                       # wrong password again
  line(now-10,  "10.0.8.5",  "/api/export?host=a", 200, "bob", True),
]
open(d + "/gpu-hub-access.log", "w").write("\n".join(cur) + "\nnot json at all\n")
old = [line(now-3*86400, "10.0.7.70", "/", 200, "carol", True), line(now-20*86400, "10.0.7.71", "/", 200, "dave", True)]
with gzip.open(d + "/gpu-hub-access-2026-12-10T00-00-00.000.log.gz", "wt") as fh: fh.write("\n".join(old) + "\n")
PY
rep=$(GPU_TEST_MODE=1 GPU_ACCESS_LOG="$LOGDIR/gpu-hub-access.log" bash "$HERE/dashboard-users.sh" logins 7 2>&1)
check "report lists alice with 2 requests" "grep -qE '^alice +2 ' <<<\"\$rep\""
check "report lists bob" "grep -qE '^bob +1 ' <<<\"\$rep\""
check "report reads rolled .gz files within the period (carol yes, dave no)" "grep -q '^carol' <<<\"\$rep\" && ! grep -q '^dave' <<<\"\$rep\""
check "report counts only wrong-password 401s (2) and not browser challenges" "grep -qE '^10\\.0\\.7\\.99 +2 ' <<<\"\$rep\" && ! grep -qE '^10\\.0\\.7\\.67 .* ' <<<\"\$(sed -n '/Failed logins/,\$p' <<<\"\$rep\")\""
check "report tolerates a junk line in the log" "grep -q 'Dashboard access' <<<\"\$rep\""
rep30=$(GPU_TEST_MODE=1 GPU_ACCESS_LOG="$LOGDIR/gpu-hub-access.log" bash "$HERE/dashboard-users.sh" logins 30 2>&1)
check "wider period includes dave" "grep -q '^dave' <<<\"\$rep30\""
lg=$(GPU_TEST_MODE=1 GPU_ACCESS_LOG="$LOGDIR/gpu-hub-access.log" bash "$HERE/dashboard-users.sh" log 3 2>&1)
check "log shows the last N entries" "[[ \$(wc -l <<<\"\$lg\") -eq 3 ]] && grep -q 'bob' <<<\"\$lg\""
out=$(GPU_TEST_MODE=1 GPU_ACCESS_LOG="$W/nope.log" bash "$HERE/dashboard-users.sh" logins 2>&1); rc=$?
check "missing log gives a clear message" "[[ $rc -ne 0 ]] && grep -q 'no access log' <<<\"\$out\""

echo
if [[ $fails -eq 0 ]]; then echo "ALL $n CHECKS PASSED (stand-in caddy: real Caddy syntax is not tested here)"; else echo "$fails of $n CHECKS FAILED"; fi
exit $((fails > 0))
