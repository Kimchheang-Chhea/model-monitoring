#!/usr/bin/env python3
"""GPU monitoring hub.

Receives snapshots pushed by per-server agents, keeps the latest state in memory,
stores downsampled GPU history in SQLite, and serves a fleet dashboard plus a JSON API.

Standard library only (Python 3.8+). Listens on 127.0.0.1 by default: put a reverse
proxy (Caddy, nginx) with TLS and a login in front of it. Agents authenticate with a
per-host bearer token listed in the tokens file ("hostname token" per line).

Usage:
    python3 hub.py --config /etc/gpu-hub/config.json
    python3 hub.py --demo            # simulated fleet, throwaway data, no tokens needed
"""
import argparse
import csv
import hmac
import io
import json
import math
import os
import random
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
HERE = Path(__file__).resolve().parent
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_BODY = 2 * 1024 * 1024
MAX_GPUS = 64
MAX_PROCS = 2000
SCHEMA_VERSION = 1

DEFAULTS = {
    "listen": "127.0.0.1",
    "port": 8090,
    "offline_after_seconds": 30,
    "history_interval_seconds": 60,
    "retention_days": 90,
    "database": str(HERE / "data" / "metrics.db"),
    "tokens_file": str(HERE / "tokens.txt"),
}


def log(message):
    print(message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- config

def load_config(path):
    cfg = dict(DEFAULTS)
    if path:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise SystemExit("config must be a JSON object")
        for key in data:
            if key not in DEFAULTS:
                log("warning: unknown config key ignored: %s" % key)
        cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    try:
        cfg["port"] = int(cfg["port"])
        cfg["offline_after_seconds"] = float(cfg["offline_after_seconds"])
        cfg["history_interval_seconds"] = int(cfg["history_interval_seconds"])
        cfg["retention_days"] = float(cfg["retention_days"])
    except (TypeError, ValueError):
        raise SystemExit("config: port, offline_after_seconds, history_interval_seconds and retention_days must be numbers")
    if not 1 <= cfg["port"] <= 65535:
        raise SystemExit("config: port out of range")
    if cfg["offline_after_seconds"] < 5:
        raise SystemExit("config: offline_after_seconds must be at least 5")
    if cfg["history_interval_seconds"] < 1:
        raise SystemExit("config: history_interval_seconds must be at least 1")
    if cfg["retention_days"] < 1:
        raise SystemExit("config: retention_days must be at least 1")
    return cfg


# --------------------------------------------------------------------------- tokens

class Tokens:
    """Per-host tokens from a text file, reloaded automatically when the file changes."""

    def __init__(self, path):
        self.path = path
        self.mtime = None
        self.map = {}
        self.lock = threading.Lock()
        self._load()
        if self.mtime is None:
            log("warning: tokens file not found (%s): every ingest request will be rejected" % path)

    def _load(self):
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            return
        if mtime == self.mtime:
            return
        loaded = {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split()
                    if len(parts) == 2 and HOST_RE.match(parts[0]) and len(parts[1]) >= 16:
                        loaded[parts[0]] = parts[1]
                    else:
                        log("warning: ignoring malformed line in tokens file")
        except OSError as exc:
            log("warning: cannot read tokens file: %s" % exc)
            return
        with self.lock:
            self.map = loaded
            self.mtime = mtime
        log("tokens loaded for %d host(s)" % len(loaded))

    def check(self, host, token):
        self._load()
        with self.lock:
            expected = self.map.get(host)
        if expected is None:
            hmac.compare_digest(token.encode("utf-8"), b"x" * 64)
            return False
        return hmac.compare_digest(expected.encode("utf-8"), token.encode("utf-8"))


# --------------------------------------------------------------------------- validation

def num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(result) or math.isinf(result):
        return None
    return result


def text(value, limit):
    if value is None:
        return ""
    return str(value)[:limit]


def clean_snapshot(data):
    """Validate and normalize an agent snapshot. Raises ValueError with a short reason."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("unsupported schema_version")
    host = data.get("hostname")
    if not isinstance(host, str) or not HOST_RE.match(host):
        raise ValueError("invalid hostname")
    gpus_in = data.get("gpus")
    procs_in = data.get("processes", [])
    if not isinstance(gpus_in, list) or len(gpus_in) > MAX_GPUS:
        raise ValueError("gpus must be a list of at most %d items" % MAX_GPUS)
    if not isinstance(procs_in, list) or len(procs_in) > MAX_PROCS:
        raise ValueError("processes must be a list of at most %d items" % MAX_PROCS)

    gpus = []
    uuid_to_index = {}
    for item in gpus_in:
        if not isinstance(item, dict):
            raise ValueError("each gpu must be an object")
        index = num(item.get("index"))
        if index is None:
            raise ValueError("gpu index missing")
        total = num(item.get("memory_total_mib"))
        used = num(item.get("memory_used_mib"))
        free = num(item.get("memory_free_mib"))
        if free is None and total is not None and used is not None:
            free = total - used
        gpu = {
            "index": int(index),
            "uuid": text(item.get("uuid"), 80),
            "name": text(item.get("name"), 120),
            "memory_total_mib": total,
            "memory_used_mib": used,
            "memory_free_mib": free,
            "util_gpu_pct": num(item.get("util_gpu_pct")),
            "util_mem_pct": num(item.get("util_mem_pct")),
            "temp_c": num(item.get("temp_c")),
            "power_w": num(item.get("power_w")),
        }
        gpus.append(gpu)
        if gpu["uuid"]:
            uuid_to_index[gpu["uuid"]] = gpu["index"]

    procs = []
    for item in procs_in:
        if not isinstance(item, dict):
            raise ValueError("each process must be an object")
        pid = num(item.get("pid"))
        uuid = text(item.get("gpu_uuid"), 80)
        procs.append({
            "gpu_uuid": uuid,
            "gpu_index": uuid_to_index.get(uuid),
            "pid": int(pid) if pid is not None else None,
            "process_name": text(item.get("process_name"), 120),
            "used_gpu_memory_mib": num(item.get("used_gpu_memory_mib")),
            "user": text(item.get("user"), 64),
            "cpu_pct": num(item.get("cpu_pct")),
            "command": text(item.get("command"), 1000),
        })

    os_in = data.get("os") if isinstance(data.get("os"), dict) else {}
    return {
        "hostname": host,
        "timestamp": text(data.get("timestamp"), 64),
        "os": {"name": text(os_in.get("name"), 120), "kernel": text(os_in.get("kernel"), 120)},
        "gpus": gpus,
        "processes": procs,
    }


# --------------------------------------------------------------------------- storage

def natural_key(value):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", value)]


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.started = time.time()
        self.lock = threading.Lock()
        self.hosts = {}
        self.last_hist = {}
        self.last_ingest = None
        self.dblock = threading.Lock()
        db_path = Path(cfg["database"])
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = str(db_path)
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        with self.dblock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS gpu_history ("
                "ts INTEGER NOT NULL, host TEXT NOT NULL, gpu_index INTEGER NOT NULL, "
                "util_gpu REAL, util_mem REAL, mem_used REAL, mem_total REAL, temp REAL, power REAL)")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_gpu_history_host_ts ON gpu_history (host, ts)")
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_gpu_history_ts ON gpu_history (ts)")
            self.db.commit()

    def ingest(self, snap, now=None):
        now = time.time() if now is None else now
        host = snap["hostname"]
        with self.lock:
            self.hosts[host] = {"snap": snap, "received_at": now}
            self.last_ingest = max(now, self.last_ingest or 0)
            due = now - self.last_hist.get(host, 0) >= self.cfg["history_interval_seconds"]
            if due:
                self.last_hist[host] = now
        if due:
            self.write_history(host, snap["gpus"], now)

    def write_history(self, host, gpus, ts):
        rows = [(int(ts), host, g["index"], g["util_gpu_pct"], g["util_mem_pct"], g["memory_used_mib"],
                 g["memory_total_mib"], g["temp_c"], g["power_w"]) for g in gpus]
        if not rows:
            return
        with self.dblock:
            self.db.executemany("INSERT INTO gpu_history VALUES (?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()

    def latest(self):
        now = time.time()
        with self.lock:
            items = list(self.hosts.items())
        out = []
        for host, entry in sorted(items, key=lambda kv: natural_key(kv[0])):
            snap = entry["snap"]
            age = now - entry["received_at"]
            out.append({
                "hostname": host,
                "online": age <= self.cfg["offline_after_seconds"],
                "age_seconds": round(age, 1),
                "received_at": int(entry["received_at"]),
                "timestamp": snap["timestamp"],
                "os": snap["os"],
                "gpus": snap["gpus"],
                "processes": snap["processes"],
            })
        return {
            "server_time": int(now),
            "offline_after_seconds": self.cfg["offline_after_seconds"],
            "history_interval_seconds": self.cfg["history_interval_seconds"],
            "hosts": out,
        }

    def history(self, host, hours):
        now = int(time.time())
        since = int(now - hours * 3600)
        step = max(self.cfg["history_interval_seconds"], int(hours * 3600 / 720))
        with self.dblock:
            cur = self.db.execute(
                "SELECT (ts / ?) * ? AS t, gpu_index, AVG(util_gpu), AVG(util_mem), AVG(mem_used), "
                "MAX(mem_total), AVG(temp), AVG(power) FROM gpu_history "
                "WHERE host = ? AND ts >= ? GROUP BY t, gpu_index ORDER BY t, gpu_index LIMIT 200000",
                (step, step, host, since))
            rows = cur.fetchall()
        return step, rows

    def prune(self):
        cutoff = int(time.time() - self.cfg["retention_days"] * 86400)
        with self.dblock:
            cur = self.db.execute("DELETE FROM gpu_history WHERE ts < ?", (cutoff,))
            self.db.commit()
        if cur.rowcount:
            log("retention: removed %d old history rows" % cur.rowcount)

    def health(self):
        now = time.time()
        with self.lock:
            hosts = list(self.hosts.values())
            last = self.last_ingest
        online = sum(1 for h in hosts if now - h["received_at"] <= self.cfg["offline_after_seconds"])
        size = 0
        for suffix in ("", "-wal"):
            try:
                size += os.path.getsize(self.db_path + suffix)
            except OSError:
                pass
        return {
            "status": "ok",
            "version": VERSION,
            "uptime_seconds": int(now - self.started),
            "hosts_known": len(hosts),
            "hosts_online": online,
            "last_ingest_age_seconds": None if last is None else round(now - last, 1),
            "database_bytes": size,
            "retention_days": self.cfg["retention_days"],
        }

    def close(self):
        with self.dblock:
            try:
                self.db.close()
            except sqlite3.Error:
                pass


# --------------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "gpu-hub/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, code, message):
        self._send(code, {"ok": False, "error": message})

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log("error handling GET %s: %r" % (self.path, exc))
            self._error(500, "internal error")

    do_HEAD = do_GET

    def _get(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        store = self.server.store
        if url.path in ("/", "/index.html"):
            try:
                html = (HERE / "hub.html").read_bytes()
            except OSError:
                return self._error(500, "hub.html not found next to hub.py")
            return self._send(200, html, "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                           "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                           "frame-ancestors 'none'"})
        if url.path == "/api/latest":
            return self._send(200, store.latest())
        if url.path == "/api/health":
            return self._send(200, store.health())
        if url.path in ("/api/history", "/api/export"):
            host = (query.get("host") or [""])[0]
            if not HOST_RE.match(host):
                return self._error(400, "host parameter required")
            try:
                hours = float((query.get("hours") or ["6"])[0])
            except ValueError:
                return self._error(400, "hours must be a number")
            hours = min(max(hours, 0.1), store.cfg["retention_days"] * 24)
            step, rows = store.history(host, hours)
            if url.path == "/api/history":
                points = [{"ts": r[0], "gpu_index": r[1], "util_gpu_pct": r[2], "util_mem_pct": r[3],
                           "memory_used_mib": r[4], "memory_total_mib": r[5], "temp_c": r[6],
                           "power_w": r[7]} for r in rows]
                return self._send(200, {"host": host, "hours": hours, "step_seconds": step, "points": points})
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["time_utc", "host", "gpu_index", "util_gpu_pct", "util_mem_pct",
                             "memory_used_mib", "memory_total_mib", "temp_c", "power_w"])
            for r in rows:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r[0]))
                writer.writerow([stamp, host, r[1]] + ["" if v is None else round(v, 2) for v in r[2:]])
            name = "%s-%sh.csv" % (host, ("%g" % hours))
            return self._send(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                              {"Content-Disposition": 'attachment; filename="%s"' % name})
        return self._error(404, "not found")

    def do_POST(self):
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log("error handling POST %s: %r" % (self.path, exc))
            self.close_connection = True
            self._error(500, "internal error")

    def _post(self):
        if urlparse(self.path).path != "/api/ingest":
            self.close_connection = True
            return self._error(404, "not found")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.close_connection = True
            return self._error(411, "Content-Length required")
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            return self._error(413, "body too large")
        raw = self.rfile.read(length)

        auth = self.headers.get("Authorization", "")
        scheme, _, token = auth.partition(" ")
        token = token.strip()
        try:
            snap = clean_snapshot(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as exc:
            if not (scheme.lower() == "bearer" and token):
                return self._unauthorized(None)
            return self._error(400, "invalid snapshot: %s" % exc)
        if scheme.lower() != "bearer" or not token or not self.server.tokens.check(snap["hostname"], token):
            return self._unauthorized(snap["hostname"])
        self.server.store.ingest(snap)
        self._send(200, {"ok": True})

    def _unauthorized(self, host):
        key = (self.client_address[0], host)
        now = time.time()
        throttle = self.server.auth_log
        if now - throttle.get(key, 0) > 60:
            throttle[key] = now
            if len(throttle) > 1000:
                throttle.clear()
            log("rejected ingest from %s for host %r: bad or missing token" % (self.client_address[0], host))
        self._send(401, {"ok": False, "error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})


class HubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store, tokens):
        super().__init__(address, Handler)
        self.store = store
        self.tokens = tokens
        self.auth_log = {}


def make_server(cfg, store, tokens):
    return HubServer((cfg["listen"], cfg["port"]), store, tokens)


# --------------------------------------------------------------------------- demo

DEMO_MODELS = [
    ("NVIDIA RTX A6000", 49140, 8), ("NVIDIA GeForce RTX 3090", 24576, 8), ("NVIDIA TITAN Xp", 12288, 8),
    ("NVIDIA RTX 6000 Ada Generation", 49140, 4), ("NVIDIA H100 PCIe", 81559, 4), ("NVIDIA TITAN RTX", 24576, 8),
]
DEMO_USERS = ["alice", "bob", "chhea", "dara", "mony"]
DEMO_COMMANDS = [
    "python train.py --config configs/resnet50.yaml --epochs 200",
    "python -m torch.distributed.run --nproc_per_node=4 finetune.py --lr 3e-4",
    "jupyter-lab --no-browser --port 8888",
    "python eval.py --checkpoint runs/exp12/best.pt --batch-size 64",
]


class DemoFleet:
    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.hosts = []
        for i, (model, mem, count) in enumerate(DEMO_MODELS):
            gpus = []
            for g in range(count):
                gpus.append({
                    "index": g, "uuid": "GPU-demo%02d-%04d-0000-0000-000000000000" % (i, g), "name": model,
                    "total": mem, "busy": self.rng.random() < 0.55, "phase": self.rng.random() * 6.28,
                    "user": self.rng.choice(DEMO_USERS), "cmd": self.rng.choice(DEMO_COMMANDS),
                    "pid": self.rng.randint(10000, 3000000),
                })
            self.hosts.append({"name": "gpu%d" % (19 + i), "gpus": gpus, "kernel": "5.15.0-%d-generic" % (60 + i),
                               "os": "Ubuntu 22.04.%d LTS" % (1 + i % 3)})

    def gpu_state(self, gpu, t):
        if gpu["busy"]:
            util = min(100.0, max(20.0, 78 + 20 * math.sin(t / 700.0 + gpu["phase"]) + self.rng.uniform(-6, 6)))
            used = gpu["total"] * min(0.97, 0.45 + 0.4 * (util / 100.0))
            temp = 48 + util * 0.35 + self.rng.uniform(-2, 2)
            power = 90 + util * 2.2
            mem_util = util * 0.6
        else:
            util, used, temp, power, mem_util = 0.0, 1.0, 30 + self.rng.uniform(0, 4), 20 + self.rng.uniform(0, 3), 0.0
        return util, mem_util, used, temp, power

    def snapshot(self, host, t):
        gpus, procs = [], []
        for gpu in host["gpus"]:
            util, mem_util, used, temp, power = self.gpu_state(gpu, t)
            gpus.append({
                "index": gpu["index"], "uuid": gpu["uuid"], "name": gpu["name"], "memory_total_mib": gpu["total"],
                "memory_used_mib": round(used), "memory_free_mib": round(gpu["total"] - used),
                "util_gpu_pct": round(util), "util_mem_pct": round(mem_util), "temp_c": round(temp),
                "power_w": round(power, 1)})
            if gpu["busy"]:
                procs.append({
                    "gpu_uuid": gpu["uuid"], "pid": gpu["pid"], "process_name": "python",
                    "used_gpu_memory_mib": round(used - 300), "user": gpu["user"],
                    "cpu_pct": round(40 + util * 0.8, 1), "command": gpu["cmd"]})
        return {"schema_version": SCHEMA_VERSION, "hostname": host["name"],
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t)),
                "os": {"name": host["os"], "kernel": host["kernel"]}, "gpus": gpus, "processes": procs}


def run_demo(store, stop):
    fleet = DemoFleet()
    now = time.time()
    for host in fleet.hosts:
        for minute in range(360, 0, -1):
            ts = now - minute * 60
            snap = clean_snapshot(fleet.snapshot(host, ts))
            store.write_history(host["name"], snap["gpus"], ts)
    started = time.time()
    last_host = fleet.hosts[-1]["name"]
    while not stop.is_set():
        t = time.time()
        for host in fleet.hosts:
            if host["name"] == last_host and t - started > 45:
                continue
            store.ingest(clean_snapshot(fleet.snapshot(host, t)))
        stop.wait(5)


# --------------------------------------------------------------------------- main

def main(argv=None):
    parser = argparse.ArgumentParser(description="GPU monitoring hub")
    parser.add_argument("--config", help="path to config.json (defaults apply when omitted)")
    parser.add_argument("--demo", action="store_true", help="serve simulated data, no tokens needed")
    parser.add_argument("--port", type=int, help="override the configured port")
    parser.add_argument("--listen", help="override the configured listen address")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.port:
        cfg["port"] = args.port
    if args.listen:
        cfg["listen"] = args.listen
    demo_dir = None
    if args.demo:
        demo_dir = tempfile.mkdtemp(prefix="gpu-hub-demo-")
        cfg["database"] = os.path.join(demo_dir, "metrics.db")
        cfg["tokens_file"] = os.path.join(demo_dir, "tokens.txt")

    store = Store(cfg)
    tokens = Tokens(cfg["tokens_file"])
    server = make_server(cfg, store, tokens)
    stop = threading.Event()

    def retention_loop():
        while not stop.is_set():
            try:
                store.prune()
            except Exception as exc:
                log("retention error: %r" % exc)
            stop.wait(3600)

    threading.Thread(target=retention_loop, daemon=True).start()
    if args.demo:
        threading.Thread(target=run_demo, args=(store, stop), daemon=True).start()
        log("DEMO MODE: simulated fleet, throwaway data in %s" % demo_dir)

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log("gpu-hub %s listening on http://%s:%d (database %s)" % (VERSION, cfg["listen"], cfg["port"], cfg["database"]))
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        store.close()
        if demo_dir:
            shutil.rmtree(demo_dir, ignore_errors=True)
        log("gpu-hub stopped")


if __name__ == "__main__":
    main()
