#!/usr/bin/env python3
"""GPU monitoring agent.

Runs on each GPU server. Every few seconds it reads the local GPUs (nvidia-smi) and the
processes using them (ps), then pushes one JSON snapshot to the hub over HTTP(S) with a
per-host bearer token. It only makes outbound connections and never listens on a port.

Standard library only (Python 3.8+).

Usage:
    python3 agent.py --config /etc/gpu-agent/config.json     # run forever
    python3 agent.py --print                                 # print one snapshot, send nothing
    python3 agent.py --config ... --once                     # send one snapshot and report the result
"""
import argparse
import csv
import json
import os
import random
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

VERSION = "0.1.0"
SCHEMA_VERSION = 1
CMD_TIMEOUT = 10
MAX_BACKOFF = 60

GPU_FIELDS = ["index", "uuid", "name", "memory.total", "memory.used", "memory.free",
              "utilization.gpu", "utilization.memory", "temperature.gpu", "power.draw"]
APP_FIELDS = ["gpu_uuid", "pid", "process_name", "used_memory"]

DEFAULTS = {
    "hub_url": "",
    "token": "",
    "hostname": "",
    "interval_seconds": 10,
    "timeout_seconds": 5,
    "ca_file": "",
    "extended_metrics": True,
    "disk_path": "/",
    "vllm_metrics_url": "",
}

# Optional nvidia-smi fields: (field name, key in the snapshot). Which ones exist depends on the driver and the
# card, so the agent asks nvidia-smi which fields it knows and queries only those, in a separate command.
EXTRA_GPU_FIELDS = [
    ("temperature.memory", "temp_mem_c"),
    ("power.limit", "power_limit_w"),
    ("clocks.sm", "clock_sm_mhz"),
    ("clocks.mem", "clock_mem_mhz"),
    ("fan.speed", "fan_pct"),
    ("pstate", "pstate"),
    ("utilization.encoder", "util_enc_pct"),
    ("utilization.decoder", "util_dec_pct"),
    ("ecc.errors.corrected.volatile.total", "ecc_corrected"),
    ("ecc.errors.uncorrected.volatile.total", "ecc_uncorrected"),
    ("retired_pages.pending", "retired_pending"),
    ("pcie.link.gen.current", "pcie_gen"),
    ("pcie.link.width.current", "pcie_width"),
]
# Throttle reasons were renamed from clocks_throttle_reasons.* to clocks_event_reasons.* in newer drivers.
THROTTLE_FIELDS = [
    ("hw_slowdown", "throttle_hw_slowdown"),
    ("sw_thermal_slowdown", "throttle_sw_thermal"),
    ("sw_power_cap", "throttle_sw_power_cap"),
    ("hw_thermal_slowdown", "throttle_hw_thermal"),
    ("hw_power_brake_slowdown", "throttle_hw_power_brake"),
    ("gpu_idle", "throttle_idle"),
]
THROTTLE_PREFIXES = ("clocks_event_reasons.", "clocks_throttle_reasons.")


def log(message):
    print(message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- parsing

def number(value):
    """nvidia-smi prints [N/A], [Not Supported], N/A or an empty string when a value is unavailable."""
    if value is None:
        return None
    value = str(value).strip()
    if not value or value.startswith("[") or value.upper() == "N/A":
        return None
    try:
        result = float(value)
    except ValueError:
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def extended_value(value):
    """Like number(), plus Active/Not Active, Yes/No and P-states (P0 is 0)."""
    text = "" if value is None else str(value).strip()
    low = text.lower()
    if low in ("active", "yes", "enabled"):
        return 1.0
    if low in ("not active", "no", "disabled"):
        return 0.0
    match = re.match(r"^P(\d{1,2})$", text)
    if match:
        return float(match.group(1))
    return number(text)


def whole(value):
    result = number(value)
    return None if result is None else int(round(result))


def csv_rows(raw, width):
    rows = []
    for row in csv.reader(raw.splitlines(), skipinitialspace=True):
        if len(row) == width:
            rows.append([cell.strip() for cell in row])
    return rows


def parse_gpus(raw):
    gpus = []
    for row in csv_rows(raw, len(GPU_FIELDS)):
        index = whole(row[0])
        if index is None:
            continue
        gpus.append({
            "index": index,
            "uuid": row[1],
            "name": row[2],
            "memory_total_mib": number(row[3]),
            "memory_used_mib": number(row[4]),
            "memory_free_mib": number(row[5]),
            "util_gpu_pct": number(row[6]),
            "util_mem_pct": number(row[7]),
            "temp_c": number(row[8]),
            "power_w": number(row[9]),
        })
    return gpus


def parse_apps(raw):
    apps = []
    for row in csv_rows(raw, len(APP_FIELDS)):
        pid = whole(row[1])
        if pid is None:
            continue
        apps.append({"gpu_uuid": row[0], "pid": pid, "process_name": os.path.basename(row[2]) or row[2],
                     "used_gpu_memory_mib": number(row[3])})
    return apps


def parse_ps(raw):
    """Lines of: pid user pcpu args..."""
    info = {}
    for line in raw.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        pid = whole(parts[0])
        if pid is None:
            continue
        info[pid] = {"user": parts[1], "cpu_pct": number(parts[2]), "command": parts[3] if len(parts) > 3 else ""}
    return info


# --------------------------------------------------------------------------- collection

def run(args):
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                          timeout=CMD_TIMEOUT)
    return proc.returncode, proc.stdout, proc.stderr.strip()


def read_gpus():
    code, out, err = run(["nvidia-smi", "--query-gpu=" + ",".join(GPU_FIELDS), "--format=csv,noheader,nounits"])
    if code != 0:
        raise RuntimeError("nvidia-smi failed (exit %d): %s" % (code, err or "no message"))
    return parse_gpus(out)


def read_apps():
    try:
        code, out, _ = run(["nvidia-smi", "--query-compute-apps=" + ",".join(APP_FIELDS),
                            "--format=csv,noheader,nounits"])
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_apps(out) if code == 0 else []


def read_ps(pids):
    if not pids:
        return {}
    try:
        code, out, _ = run(["ps", "-o", "pid=,user:32=,pcpu=,args=", "-p", ",".join(str(p) for p in sorted(pids))])
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_ps(out)


def read_os():
    name = ""
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    name = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    return {"name": name or "unknown", "kernel": os.uname().release}


def build_snapshot(hostname, extras=None):
    gpus = read_gpus()
    apps = read_apps()
    info = read_ps({a["pid"] for a in apps})
    procs = []
    for app in apps:
        extra = info.get(app["pid"], {})
        procs.append({
            "gpu_uuid": app["gpu_uuid"],
            "pid": app["pid"],
            "process_name": app["process_name"],
            "used_gpu_memory_mib": app["used_gpu_memory_mib"],
            "user": extra.get("user", ""),
            "cpu_pct": extra.get("cpu_pct"),
            "command": extra.get("command", ""),
        })
    host_metrics = extras.collect(gpus) if extras is not None else {}
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "hostname": hostname,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "os": read_os(),
        "gpus": gpus,
        "processes": procs,
    }
    if host_metrics:
        snapshot["host_metrics"] = host_metrics
    return snapshot


# --------------------------------------------------------------------------- extended metrics

def parse_help_fields(raw):
    """Field names from `nvidia-smi --help-query-gpu`: every quoted name is accepted by --query-gpu."""
    return set(re.findall(r'"([A-Za-z0-9_.\[\]]+)"', raw))


def parse_prometheus(raw):
    """Sum every sample of a metric over its label sets: {name: value}. Also returns the max per name."""
    total, peak = {}, {}
    for line in raw.splitlines():
        if not line or line[0] == "#":
            continue
        match = re.match(r"^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{[^}]*\})?\s+(\S+)", line)
        if not match:
            continue
        value = number(match.group(2))
        if value is None:
            continue
        name = match.group(1)
        total[name] = total.get(name, 0.0) + value
        peak[name] = max(peak.get(name, value), value)
    return total, peak


def rate(now, before, seconds):
    if now is None or before is None or seconds <= 0 or now < before:   # now < before: counter reset
        return None
    return (now - before) / seconds


class Extras:
    """Optional metrics beyond the basic GPU table. Every part fails soft: a metric that cannot be read is
    left out of the snapshot and never stops the basic data from being sent."""

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("extended_metrics", True))
        self.disk_path = cfg.get("disk_path") or "/"
        self.vllm_url = cfg.get("vllm_metrics_url") or ""
        self.fields = None          # [(smi field, key)] once discovered
        self.fields_tried = 0.0
        self.prev = {}              # previous counters for rates
        self.prev_t = None
        self.xid = (0.0, None)      # (checked at, value)
        self.warned = set()

    def warn_once(self, key, message):
        if key not in self.warned:
            self.warned.add(key)
            log("note: " + message)

    # ---- GPU fields
    def discover(self):
        now = time.time()
        if self.fields is not None or now - self.fields_tried < 300:
            return
        self.fields_tried = now
        try:
            code, out, _ = run(["nvidia-smi", "--help-query-gpu"])
        except (OSError, subprocess.SubprocessError):
            return
        if code != 0:
            return
        known = parse_help_fields(out)
        fields = [(f, k) for f, k in EXTRA_GPU_FIELDS if f in known]
        for prefix in THROTTLE_PREFIXES:
            found = [(prefix + r, k) for r, k in THROTTLE_FIELDS if prefix + r in known]
            if found:
                fields += found
                break
        self.fields = fields

    def gpu_extras(self):
        """{gpu index: {key: value}} from one extra nvidia-smi call."""
        if not self.enabled:
            return {}
        self.discover()
        if not self.fields:
            return {}
        query = ["index"] + [f for f, _ in self.fields]
        try:
            code, out, err = run(["nvidia-smi", "--query-gpu=" + ",".join(query), "--format=csv,noheader,nounits"])
        except (OSError, subprocess.SubprocessError):
            return {}
        if code != 0:
            self.warn_once("gpu", "extended GPU query failed (%s); continuing with the basic metrics" % (err or code))
            self.fields = []        # stop asking; a restart of the agent tries again
            return {}
        result = {}
        for row in csv_rows(out, len(query)):
            index = whole(row[0])
            if index is None:
                continue
            values = {}
            for (field, key), cell in zip(self.fields, row[1:]):
                value = extended_value(cell)
                if value is not None:
                    values[key] = value
            result[index] = values
        return result

    # ---- host
    def host_metrics(self, now):
        metrics = {}
        dt = None if self.prev_t is None else now - self.prev_t
        counters = {}

        def put(key, value):
            if value is not None:
                metrics[key] = round(value, 3)

        try:
            with open("/proc/stat", "r", encoding="utf-8") as fh:
                cpu = [float(x) for x in fh.readline().split()[1:9]]
            idle, total = cpu[3] + cpu[4], sum(cpu)
            counters["cpu"] = (idle, total)
            before = self.prev.get("cpu")
            if before and total > before[1]:
                put("host_cpu_pct", 100.0 * (1 - (idle - before[0]) / (total - before[1])))
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open("/proc/loadavg", "r", encoding="utf-8") as fh:
                one, five, fifteen = fh.read().split()[:3]
            put("host_load1", number(one)); put("host_load5", number(five)); put("host_load15", number(fifteen))
        except (OSError, ValueError):
            pass
        try:
            mem = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    name, _, rest = line.partition(":")
                    mem[name] = number(rest.split()[0]) if rest.split() else None
            total_kb, avail_kb = mem.get("MemTotal"), mem.get("MemAvailable")
            if total_kb and avail_kb is not None:
                put("host_ram_used_mib", (total_kb - avail_kb) / 1024.0)
                put("host_ram_used_pct", 100.0 * (total_kb - avail_kb) / total_kb)
            if mem.get("SwapTotal") is not None and mem.get("SwapFree") is not None:
                put("host_swap_used_mib", (mem["SwapTotal"] - mem["SwapFree"]) / 1024.0)
        except (OSError, ValueError):
            pass
        try:
            st = os.statvfs(self.disk_path)
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
            denom = used + st.f_bavail * st.f_frsize
            if denom > 0:
                put("host_disk_used_pct", 100.0 * used / denom)
        except OSError:
            pass
        try:
            read = write = 0
            with open("/proc/diskstats", "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    name = parts[2]
                    if name.startswith(("loop", "ram", "dm-", "md", "zram", "sr")) or not os.path.isdir("/sys/block/" + name):
                        continue
                    read += int(parts[5]) * 512
                    write += int(parts[9]) * 512
            counters["disk"] = (read, write)
            before = self.prev.get("disk")
            if before and dt:
                a, b = rate(read, before[0], dt), rate(write, before[1], dt)
                put("host_disk_read_mbs", None if a is None else a / 1048576.0)
                put("host_disk_write_mbs", None if b is None else b / 1048576.0)
        except (OSError, ValueError, IndexError):
            pass
        try:
            rx = tx = 0
            with open("/proc/net/dev", "r", encoding="utf-8") as fh:
                for line in list(fh)[2:]:
                    name, _, rest = line.partition(":")
                    name = name.strip()
                    if name == "lo" or name.startswith(("veth", "docker", "br-", "virbr")):
                        continue
                    cols = rest.split()
                    rx += int(cols[0])
                    tx += int(cols[8])
            counters["net"] = (rx, tx)
            before = self.prev.get("net")
            if before and dt:
                a, b = rate(rx, before[0], dt), rate(tx, before[1], dt)
                put("host_net_rx_mbs", None if a is None else a / 1048576.0)
                put("host_net_tx_mbs", None if b is None else b / 1048576.0)
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as fh:
                put("host_uptime_h", float(fh.read().split()[0]) / 3600.0)
        except (OSError, ValueError, IndexError):
            pass
        xid = self.xid_count(now)
        put("host_xid_errors", xid)
        self.prev.update(counters)
        return metrics

    def xid_count(self, now):
        """Number of NVIDIA Xid errors in the kernel log since boot. Needs permission to read the kernel
        log (dmesg); without it the metric is simply absent."""
        checked, value = self.xid
        if now - checked < 60:
            return value
        value = None
        try:
            code, out, _ = run(["dmesg"])
            if code == 0:
                value = float(sum(1 for line in out.splitlines() if "NVRM: Xid" in line))
            else:
                self.warn_once("xid", "cannot read the kernel log, so Xid errors are not reported "
                                      "(optional: 'sysctl kernel.dmesg_restrict=0' lets every local user read it)")
        except (OSError, subprocess.SubprocessError):
            pass
        self.xid = (now, value)
        return value

    # ---- vLLM
    def vllm_metrics(self, now):
        if not self.vllm_url:
            return {}
        try:
            req = urllib.request.Request(self.vllm_url, headers={"User-Agent": "gpu-agent/" + VERSION})
            with urllib.request.urlopen(req, timeout=2) as resp:
                raw = resp.read(4 * 1024 * 1024).decode("utf-8", "replace")
        except Exception as exc:
            self.warn_once("vllm", "cannot read vLLM metrics at %s: %s" % (self.vllm_url, exc))
            return {}
        total, peak = parse_prometheus(raw)
        out = {}

        def put(key, value, digits=3):
            if value is not None:
                out[key] = round(value, digits)

        put("vllm_running", total.get("vllm:num_requests_running"))
        put("vllm_waiting", total.get("vllm:num_requests_waiting"))
        cache = peak.get("vllm:gpu_cache_usage_perc", peak.get("vllm:kv_cache_usage_perc"))
        put("vllm_kv_cache_pct", None if cache is None else cache * 100.0)
        counters = {
            "prompt": total.get("vllm:prompt_tokens_total"),
            "gen": total.get("vllm:generation_tokens_total"),
            "req": total.get("vllm:request_success_total"),
            "ttft_sum": total.get("vllm:time_to_first_token_seconds_sum"),
            "ttft_n": total.get("vllm:time_to_first_token_seconds_count"),
            "e2e_sum": total.get("vllm:e2e_request_latency_seconds_sum"),
            "e2e_n": total.get("vllm:e2e_request_latency_seconds_count"),
        }
        before = self.prev.get("vllm") or {}
        dt = None if self.prev_t is None else now - self.prev_t
        if before and dt:
            put("vllm_prompt_tps", rate(counters["prompt"], before.get("prompt"), dt))
            put("vllm_gen_tps", rate(counters["gen"], before.get("gen"), dt))
            put("vllm_req_per_s", rate(counters["req"], before.get("req"), dt))
            for key, sum_key, n_key in (("vllm_ttft_avg_s", "ttft_sum", "ttft_n"), ("vllm_e2e_avg_s", "e2e_sum", "e2e_n")):
                d_n = None if counters[n_key] is None or before.get(n_key) is None else counters[n_key] - before[n_key]
                d_s = None if counters[sum_key] is None or before.get(sum_key) is None else counters[sum_key] - before[sum_key]
                if d_n and d_n > 0 and d_s is not None and d_s >= 0:
                    put(key, d_s / d_n, 4)
        self.prev["vllm"] = counters
        return out

    def collect(self, gpus):
        """Add the extra GPU fields to `gpus` in place and return the host-level metrics dict."""
        if not self.enabled:
            return {}
        extra = self.gpu_extras()
        for gpu in gpus:
            gpu.update(extra.get(gpu["index"], {}))
        now = time.time()
        metrics = self.host_metrics(now)
        metrics.update(self.vllm_metrics(now))
        self.prev_t = now
        return metrics


# --------------------------------------------------------------------------- config and sending

def load_config(path):
    cfg = dict(DEFAULTS)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SystemExit("config must be a JSON object")
    for key in data:
        if key not in DEFAULTS:
            log("warning: unknown config key ignored: %s" % key)
    cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    if not str(cfg["hub_url"]).startswith(("http://", "https://")):
        raise SystemExit("config: hub_url must start with http:// or https://")
    if len(str(cfg["token"])) < 16:
        raise SystemExit("config: token missing or too short")
    try:
        cfg["interval_seconds"] = float(cfg["interval_seconds"])
        cfg["timeout_seconds"] = float(cfg["timeout_seconds"])
    except (TypeError, ValueError):
        raise SystemExit("config: interval_seconds and timeout_seconds must be numbers")
    if cfg["interval_seconds"] < 2:
        raise SystemExit("config: interval_seconds must be at least 2")
    if cfg["timeout_seconds"] <= 0:
        raise SystemExit("config: timeout_seconds must be positive")
    if not cfg["hostname"]:
        cfg["hostname"] = socket.gethostname().split(".")[0]
    return cfg


def make_context(cfg):
    if not cfg["hub_url"].startswith("https://"):
        return None
    ctx = ssl.create_default_context(cafile=cfg["ca_file"] or None)
    return ctx


def send(cfg, snapshot, ctx):
    body = json.dumps(snapshot, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(cfg["hub_url"], data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + cfg["token"],
        "User-Agent": "gpu-agent/" + VERSION,
    })
    with urllib.request.urlopen(req, timeout=cfg["timeout_seconds"], context=ctx) as resp:
        resp.read()
        return resp.status


def explain(exc):
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401:
            return "hub rejected the token (HTTP 401): check the token and that the hostname matches the hub's tokens file"
        return "hub returned HTTP %d" % exc.code
    if isinstance(exc, urllib.error.URLError):
        return "cannot reach hub: %s" % (exc.reason,)
    if isinstance(exc, FileNotFoundError):
        return "command not found: %s (is the NVIDIA driver installed?)" % (exc.filename,)
    if isinstance(exc, RuntimeError):
        return str(exc)
    return "%s: %s" % (type(exc).__name__, exc)


def loop(cfg, stop):
    ctx = make_context(cfg)
    extras = Extras(cfg)
    failures = 0
    last_msg = None
    last_logged = 0.0
    stop.wait(random.uniform(0, min(2.0, cfg["interval_seconds"] / 2)))
    while not stop.is_set():
        started = time.time()
        error = None
        try:
            send(cfg, build_snapshot(cfg["hostname"], extras), ctx)
        except Exception as exc:
            error = explain(exc)
        if error is None:
            if failures:
                log("recovered after %d failed attempt(s)" % failures)
            failures = 0
            last_msg = None
            delay = cfg["interval_seconds"] - (time.time() - started)
        else:
            failures += 1
            if error != last_msg or time.time() - last_logged > 600:
                log("send failed (attempt %d): %s" % (failures, error))
                last_msg, last_logged = error, time.time()
            delay = min(cfg["interval_seconds"] * (2 ** min(failures, 6)), MAX_BACKOFF)
            delay *= random.uniform(0.8, 1.2)
        stop.wait(max(0.5, delay))


def main(argv=None):
    parser = argparse.ArgumentParser(description="GPU monitoring agent")
    parser.add_argument("--config", help="path to config.json")
    parser.add_argument("--print", action="store_true", dest="print_only",
                        help="print one snapshot as JSON and exit; sends nothing")
    parser.add_argument("--once", action="store_true", help="send one snapshot, report the result and exit")
    parser.add_argument("--hostname", help="hostname for --print (default: system hostname)")
    args = parser.parse_args(argv)

    if args.print_only:
        host = args.hostname or socket.gethostname().split(".")[0]
        try:
            print(json.dumps(build_snapshot(host, Extras()), indent=2))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            log("error: %s" % explain(exc))
            return 1
        return 0

    if not args.config:
        parser.error("--config is required unless --print is used")
    cfg = load_config(args.config)

    if args.once:
        try:
            status = send(cfg, build_snapshot(cfg["hostname"], Extras(cfg)), make_context(cfg))
        except Exception as exc:
            log("failed: %s" % explain(exc))
            return 1
        print("ok: hub accepted the snapshot (HTTP %d) as host %r" % (status, cfg["hostname"]))
        return 0

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log("gpu-agent %s: host %r -> %s every %gs" % (VERSION, cfg["hostname"], cfg["hub_url"], cfg["interval_seconds"]))
    loop(cfg, stop)
    log("gpu-agent stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
