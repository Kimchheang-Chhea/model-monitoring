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
}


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


def build_snapshot(hostname):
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
    return {
        "schema_version": SCHEMA_VERSION,
        "hostname": hostname,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "os": read_os(),
        "gpus": gpus,
        "processes": procs,
    }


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
    failures = 0
    last_msg = None
    last_logged = 0.0
    stop.wait(random.uniform(0, min(2.0, cfg["interval_seconds"] / 2)))
    while not stop.is_set():
        started = time.time()
        error = None
        try:
            send(cfg, build_snapshot(cfg["hostname"]), ctx)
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
            print(json.dumps(build_snapshot(host), indent=2))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            log("error: %s" % explain(exc))
            return 1
        return 0

    if not args.config:
        parser.error("--config is required unless --print is used")
    cfg = load_config(args.config)

    if args.once:
        try:
            status = send(cfg, build_snapshot(cfg["hostname"]), make_context(cfg))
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
