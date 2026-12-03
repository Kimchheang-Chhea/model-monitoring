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
