# Model Monitoring
Self-hosted read-only monitoring for MT and vLLM. No dependencies beyond Python 3 on Linux; no GPU allocation, Docker socket mount, subscriptions, CDN, or modifications to inference services.

## Install
Extract or clone into a permanent directory on the Ubuntu host, then run `bash install.sh` as the ordinary server user. Requires a working systemd user session. The service uses CPUQuota=50% and MemoryMax=512M. Docker statistics are available only if the user already has permission to run Docker; no permission changes are performed. `nvidia-smi` is optional. For automatic startup before login, an administrator can run `loginctl enable-linger USER`. Otherwise the service follows the user session. No sudo is invoked by the installer.

Access using an SSH tunnel from your PC: `ssh -N -L 8090:127.0.0.1:8090 USER@SERVER` then open http://127.0.0.1:8090. Keep the listener local; there is no application-level authentication. If local port 8090 is occupied, use e.g. 8091 on the left side of the tunnel. Do not expose the service publicly.

## Preview
`python3 app.py --demo` serves simulated data at localhost:8090; demo history is isolated. For live mode without systemd, run `python3 app.py` in the foreground. Change endpoints and port in config.json. Default MT 8084, vLLM 8081, chatbot health 8082, gateway metrics 8080. Optional authorized gateway token: copy .env.example to .env, chmod 600, and set LITELLM_API_KEY; systemd loads it. Gateway currently reports endpoint availability only, not usage analytics.

## Dashboard
Search by model name or type, filter by status, and select a model to view its metrics and history. The history range controls the charts and CSV export. Open Infrastructure for GPU history, processes, service availability, and container resources.

To display another model, add its collector snapshot key to the `models` array in `index.html` and reuse the translation or inference metric profile where applicable. The collector must emit that key in latest and historical snapshots. The supplied collector supports the two existing endpoints.

## Operations
`systemctl --user status model-monitoring`; `journalctl --user -u model-monitoring -f`; `bash update.sh` after cloning from GitHub; `bash uninstall.sh` stops only monitoring and preserves data. SQLite snapshots in data/metrics.db; 90-day default retention, five-second polling. CSV export is downsampled to at most about 720 snapshots per selected time range, not a raw request log. Storage depends on container count and payload size; deletion makes pages reusable but does not shrink the database file automatically. Keep at least several GB free and monitor disk usage. No historical per-request data can be recovered from cumulative counters.

## Metrics notes
LLM averages and histogram percentiles are cumulative, not rolling. Decode speed is reciprocal mean inter-token latency, not aggregate throughput. Interval rates are derived from consecutive counter snapshots, suppressed on detected counter decreases or LLM process restart. MT restart detection is limited to counter decreases. Missing values remain missing. Invalid negative queue timing is flagged; queue, prefill and inference timing averages are excluded. MT latency, language directions, chatbot application-level success rate and gateway usage require extra instrumentation. Chatbot /health may need adjustment. The system reports CPU load rather than CPU utilization. GPU chart uses first GPU. Docker resource collection is read-only but Docker group membership itself is privileged; this installer does not grant it.

## Fleet hub (multi-server GPU dashboard)
`hub.py` is a central service for many GPU servers. A small agent on each server pushes a JSON snapshot to the hub over HTTPS (`POST /api/ingest`, per-host bearer token). The hub keeps the latest state in memory, stores downsampled GPU history in SQLite, and serves a dark, sortable fleet dashboard (`hub.html`): GPU usage, processes, image info, search, and a per-host history dialog with CSV export. Standard library only, Python 3.8+. The existing single-server dashboard (`app.py`, `index.html`) is unchanged.

Try it with simulated data (no tokens needed): `python3 hub.py --demo --port 8095`, then open http://127.0.0.1:8095.

Run it for real:
1. Copy `hub.config.example.json` to your config path and `tokens.example.txt` to the path set in `tokens_file`; put one random token per server in it (`openssl rand -hex 32`). The file is re-read automatically when it changes.
2. `python3 hub.py --config /path/to/config.json`
3. Put a reverse proxy with TLS and a login in front of it. The hub listens on 127.0.0.1 only and has no dashboard login of its own; only `/api/ingest` is token-protected. Do not expose it directly.
4. Check it: `curl -s http://127.0.0.1:8090/api/health`, and send `sample-payload.json` with `curl -X POST -H "Authorization: Bearer TOKEN" -H "Content-Type: application/json" --data @sample-payload.json http://127.0.0.1:8090/api/ingest` (the hostname in the payload must match its line in the tokens file).

Endpoints: `POST /api/ingest`, `GET /api/latest`, `GET /api/history?host=&hours=`, `GET /api/export?host=&hours=`, `GET /api/health`. A host with no report for `offline_after_seconds` (default 30) is shown offline. History is written once per `history_interval_seconds` (default 60) and pruned after `retention_days` (default 90). Run the tests with `python3 -m unittest test_hub`.

The agent that sends snapshots is not part of this repo yet; until it exists, only demo mode and hand-sent payloads produce data.

### Agent and one-machine install
`agent.py` runs on each GPU server. Every 10 s it reads the GPUs (`nvidia-smi`) and the processes using them (`ps`: user, %CPU, command) and pushes one snapshot to the hub with that host's token. It only makes outbound connections. `python3 agent.py --print` shows what it would send without sending anything, which is a good first check on a new server.

To make one machine both the hub and an agent, run `sudo bash install-fleet.sh` from the repo folder. It creates the `gpuhub` and `gpuagent` service users, installs everything to `/opt/gpu-fleet`, generates a token for this host, writes the configs under `/etc/gpu-hub` and `/etc/gpu-agent`, starts the `gpu-hub` and `gpu-agent` services, and waits until GPU data reaches the hub. It listens on `127.0.0.1:8091` by default (the old dashboard keeps port 8090); set `HUB_PORT` and `HUB_LISTEN` to change that. It is safe to re-run, and `sudo bash install-fleet.sh --uninstall` removes the services while keeping history and tokens. Run the tests with `python3 -m unittest test_agent test_hub`.

### Login and access log (Caddy)

The hub itself has no login, so it listens on `127.0.0.1` only. `install-proxy.sh` puts Caddy in front of it with HTTPS, a per-user password and an access log that records who opened the dashboard.

```bash
sudo bash install-proxy.sh --user alice          # asks for a password (6+ characters, with a number)
# open https://<server-ip>:8443/
```

Options: `--name ADDR` (address in the certificate, default: first IP of the machine), `--port` (default 8443), `--uninstall`.

- Agents on other machines post to `https://<hub>:8443/api/ingest`. That path is outside the login and uses the per-host token.
- The certificate comes from Caddy's own CA (`tls internal`). Browsers warn until the root certificate is trusted. The installer copies it to `/root/gpu-hub-root-ca.crt`.
- Users: `sudo ./dashboard-users.sh add|passwd|remove|list NAME`. The last user cannot be removed.
- Who logged in: `sudo ./dashboard-users.sh logins [DAYS]` (per user: requests, last seen, IP; wrong-password attempts per IP) and `sudo ./dashboard-users.sh log [N]`. Logs are kept 90 days at `/var/log/caddy/gpu-hub-access.log`.
- Not included: two-factor login, lockout after failed attempts. The log records failed attempts but not the username that was tried.
- `bash test_proxy.sh` checks the scripts with a stand-in `caddy`. It cannot check Caddy syntax; the installer runs the server's own `caddy validate` and rolls back if it fails.

### Add another GPU server

On the hub: `sudo bash add-host.sh gpu02` creates a token and prints the command for the new server.
On the new server (needs `agent.py`, `install-agent.sh` and the hub's root certificate): run that command.
`sudo bash add-host.sh gpu02 --remove` revokes it, `--list` shows the registered names.
`bash test_add_agent.sh` runs the end-to-end checks (staged install, real hub, fake nvidia-smi).

### Metrics in the history window

The button at the top right switches between light and dark mode. The first visit follows the operating system setting, and your choice is remembered in that browser afterwards.

Clicking a host name opens its history window. The **Metrics** button there opens a panel of checkboxes (47 metrics in 8 groups) and shows one chart per ticked metric. The main dashboard is unchanged.

- Per GPU: utilisation (GPU, memory controller, video encoder and decoder), memory, temperature (GPU and memory), power draw and limit, fan, shader and memory clocks, performance state, throttle reasons, ECC errors, retired pages, PCIe generation and width.
- Per host: CPU, load average, RAM, swap, root disk usage, disk and network throughput, Xid errors since boot, uptime.
- vLLM (optional): requests running and waiting, KV-cache use, prompt and generated tokens per second, requests per second, average time to first token and request latency.
- The agent asks `nvidia-smi` which fields it supports and reads only those, so a metric a card does not have simply shows "No data". Defaults are the three original charts.
- **Saved per user.** The proxy passes the login name to the hub (`X-Gpu-User`), and each person's ticked metrics are stored under it in the hub database. They follow the user to any browser or device. Without a login (an SSH tunnel, the demo) the choice is saved in that browser only. The header is trusted only from this machine, and saving requires an `X-Requested-With` header so another website cannot change it.
- Existing history is kept. The database is upgraded in place when the hub starts, and old rows show empty for the new metrics.
- vLLM: set `"vllm_metrics_url": "http://127.0.0.1:8000/metrics"` in `/etc/gpu-agent/config.json` (or `--vllm-url` with `install-agent.sh`, `VLLM_METRICS_URL` with `install-fleet.sh`) and restart `gpu-agent`. Set `"extended_metrics": false` to turn the extra metrics off.
- Xid errors need permission to read the kernel log (`dmesg`). The agent runs unprivileged, so this metric stays empty unless you allow it (`sysctl kernel.dmesg_restrict=0`, which lets every local user read the kernel log).

Upgrading an installed hub: copy the new files, then `sudo bash install-fleet.sh` (updates hub and local agent, keeps tokens and history) and `sudo bash install-proxy.sh` (adds the login-name header). Other servers: copy the new `agent.py` next to `install-agent.sh` and re-run the same install command.

Tests: `python3 -m unittest test_hub test_agent test_hub_metrics test_agent_extras`, `bash test_proxy.sh`, `bash test_add_agent.sh`.
