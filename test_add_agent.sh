#!/usr/bin/env bash
# shellcheck disable=SC2034  # variables are read inside eval-ed check strings
# Tests for add-host.sh and install-agent.sh (staged install, real hub, real agent, fake nvidia-smi).
#   bash test_add_agent.sh
# Not covered here: systemd, useradd and a real GPU. Those run only on a real server.
set -uo pipefail
HERE=$(cd -- "$(dirname -- "$0")" && pwd -P)
W=$(mktemp -d); trap 'kill $HUBPID 2>/dev/null; rm -rf "$W"' EXIT
fails=0; n=0
check() { n=$((n+1)); if eval "$2"; then echo "PASS $1"; else fails=$((fails+1)); echo "FAIL $1  [$2]"; fi; }

export GPU_TEST_MODE=1 GPU_TOKENS_FILE="$W/tokens.txt" HUB_URL="http://127.0.0.1:18091/api/ingest"
: > "$GPU_TOKENS_FILE"; chmod 640 "$GPU_TOKENS_FILE"

# add-host
out=$(bash "$HERE/add-host.sh" gpu02 2>&1); rc=$?
check "add-host registers a host" "[[ $rc -eq 0 ]] && grep -qE '^gpu02 [0-9a-f]{64}\$' $GPU_TOKENS_FILE"
check "add-host prints the install command with the token" "grep -q 'install-agent.sh --hub-url $HUB_URL' <<<\"\$out\" && grep -q \"\$(awk '\$1==\"gpu02\"{print \$2}' $GPU_TOKENS_FILE)\" <<<\"\$out\""
out=$(bash "$HERE/add-host.sh" gpu02 2>&1); rc=$?
check "add-host refuses a duplicate" "[[ $rc -ne 0 ]] && grep -q 'already registered' <<<\"\$out\" && [[ \$(grep -c '^gpu02 ' $GPU_TOKENS_FILE) -eq 1 ]]"
out=$(bash "$HERE/add-host.sh" 'bad name' 2>&1); rc=$?
check "add-host rejects a bad name" "[[ $rc -ne 0 ]]"
printf 'noeol 1' >> "$GPU_TOKENS_FILE"; bash "$HERE/add-host.sh" gpu03 >/dev/null 2>&1
check "add-host fixes a missing final newline" "grep -qE '^noeol 1\$' $GPU_TOKENS_FILE && grep -qE '^gpu03 [0-9a-f]{64}\$' $GPU_TOKENS_FILE"
check "--list shows names, not tokens" "[[ \$(bash $HERE/add-host.sh --list | tr '\n' ' ') == 'gpu02 noeol gpu03 ' ]]"
bash "$HERE/add-host.sh" gpu03 --remove >/dev/null 2>&1
check "--remove revokes only that host" "! grep -q '^gpu03 ' $GPU_TOKENS_FILE && grep -q '^gpu02 ' $GPU_TOKENS_FILE"
out=$(bash "$HERE/add-host.sh" nobody --remove 2>&1); rc=$?
check "--remove of an unknown host fails" "[[ $rc -ne 0 ]]"

# install-agent validation
TOKEN=$(awk '$1=="gpu02"{print $2}' "$GPU_TOKENS_FILE")
S="$W/stage"; mkdir -p "$S"
ia() { bash "$HERE/install-agent.sh" --stage "$S" "$@"; }
out=$(ia --token "$TOKEN" 2>&1); rc=$?;                                  check "needs --hub-url" "[[ $rc -ne 0 ]]"
out=$(ia --hub-url http://x/api/ingest 2>&1); rc=$?;                     check "needs --token" "[[ $rc -ne 0 ]]"
out=$(ia --hub-url http://x/ --token "$TOKEN" 2>&1); rc=$?;              check "hub-url must end with /api/ingest" "[[ $rc -ne 0 ]]"
out=$(ia --hub-url http://x/api/ingest --token short 2>&1); rc=$?;      check "rejects a short token" "[[ $rc -ne 0 ]]"
out=$(ia --hub-url http://x/api/ingest --token "$TOKEN" --hostname 'a"b' 2>&1); rc=$?; check "rejects a bad hostname" "[[ $rc -ne 0 ]]"
out=$(ia --hub-url http://x/api/ingest --token "$TOKEN" --ca-file "$W/none.crt" 2>&1); rc=$?; check "rejects a missing CA file" "[[ $rc -ne 0 ]]"

# staged install, then run the staged agent against a real hub
echo "FAKE CERT" > "$W/ca.crt"
ia --hub-url "$HUB_URL" --token "$TOKEN" --hostname gpu02 --ca-file "$W/ca.crt" >/dev/null 2>&1; rc=$?
check "staged install succeeds" "[[ $rc -eq 0 ]]"
check "agent code and CA installed" "[[ -x $S/opt/gpu-agent/agent.py ]] && grep -q FAKE $S/etc/gpu-agent/hub-ca.crt"
check "config is valid JSON with the right values" "python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); assert c[\"hostname\"]==\"gpu02\" and c[\"token\"]==sys.argv[2] and c[\"ca_file\"]==\"/etc/gpu-agent/hub-ca.crt\" and c[\"hub_url\"]==sys.argv[3]' $S/etc/gpu-agent/config.json $TOKEN $HUB_URL"
check "config mode 640" "[[ \$(stat -c %a $S/etc/gpu-agent/config.json) == 640 ]]"
check "unit runs as gpuagent with limits" "grep -q 'User=gpuagent' $S/etc/systemd/system/gpu-agent.service && grep -q 'MemoryMax=128M' $S/etc/systemd/system/gpu-agent.service"
ia --hub-url "$HUB_URL" --token "$TOKEN" --hostname gpu02 >/dev/null 2>&1
check "re-run without CA clears ca_file and is idempotent" "python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))[\"ca_file\"]==\"\"' $S/etc/gpu-agent/config.json"

out=$(ia --hub-url http://x/api/ingest --token "$TOKEN" --vllm-url 'http://x"y' 2>&1); rc=$?; check "rejects a bad --vllm-url" "[[ $rc -ne 0 ]]"
ia --hub-url "$HUB_URL" --token "$TOKEN" --hostname gpu02 --vllm-url http://127.0.0.1:8000/metrics >/dev/null 2>&1
check "--vllm-url lands in the config, extended metrics on" "python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); assert c[\"vllm_metrics_url\"]==\"http://127.0.0.1:8000/metrics\" and c[\"extended_metrics\"] is True and c[\"disk_path\"]==\"/\"' $S/etc/gpu-agent/config.json"
ia --hub-url "$HUB_URL" --token "$TOKEN" --hostname gpu02 >/dev/null 2>&1
check "without --vllm-url it is empty (off)" "python3 -c 'import json,sys; assert json.load(open(sys.argv[1]))[\"vllm_metrics_url\"]==\"\"' $S/etc/gpu-agent/config.json"

mkdir -p "$W/bin"
cat > "$W/bin/nvidia-smi" <<'PYEOF'
#!/usr/bin/env python3
import sys
a = " ".join(sys.argv[1:])
if "--query-gpu" in a: print("0, GPU-aaaa, NVIDIA GeForce RTX 5090, 32607, 1000, 31607, 5, 3, 40, 50.0")
elif "--query-compute-apps" in a: pass
else: sys.exit(2)
PYEOF
chmod +x "$W/bin/nvidia-smi"
printf '{"listen":"127.0.0.1","port":18091,"database":"%s/h.db","tokens_file":"%s"}\n' "$W" "$GPU_TOKENS_FILE" > "$W/hub.json"
python3 "$HERE/hub.py" --config "$W/hub.json" >"$W/hub.log" 2>&1 & HUBPID=$!
for _ in $(seq 1 30); do curl -s http://127.0.0.1:18091/api/health >/dev/null && break; sleep 0.2; done
out=$(PATH="$W/bin:$PATH" python3 "$S/opt/gpu-agent/agent.py" --config "$S/etc/gpu-agent/config.json" --once 2>&1); rc=$?
check "staged agent delivers to the hub with the issued token" "[[ $rc -eq 0 ]]"
check "the new host appears on the hub" "curl -s http://127.0.0.1:18091/api/latest | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if any(h[\"hostname\"]==\"gpu02\" and h[\"gpus\"] for h in d[\"hosts\"]) else 1)'"
bash "$HERE/add-host.sh" gpu02 --remove >/dev/null 2>&1
out=$(PATH="$W/bin:$PATH" python3 "$S/opt/gpu-agent/agent.py" --config "$S/etc/gpu-agent/config.json" --once 2>&1); rc=$?
check "after --remove the agent is refused with a clear 401 message" "[[ $rc -ne 0 ]] && grep -q '401' <<<\"\$out\""

ia --uninstall >/dev/null 2>&1
check "uninstall removes code, config and unit" "[[ ! -e $S/opt/gpu-agent && ! -e $S/etc/gpu-agent && ! -e $S/etc/systemd/system/gpu-agent.service ]]"

echo; [[ $fails -eq 0 ]] && echo "ALL $n CHECKS PASSED" || echo "$fails of $n CHECKS FAILED"
exit $((fails > 0))
