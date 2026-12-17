import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import agent
import hub

HERE = Path(__file__).resolve().parent
TOKEN = "k" * 40

GPU_CSV = """0, GPU-aaaaaaaa-1111-2222-3333-444444444444, NVIDIA RTX A6000, 49140, 40936, 8204, 96, 57, 82, 300.74
1, GPU-bbbbbbbb-1111-2222-3333-444444444444, NVIDIA RTX A6000, 49140, 1, 49139, 0, 0, 31, [N/A]
2, GPU-cccccccc-1111-2222-3333-444444444444, NVIDIA RTX A6000, 49140, [Not Supported], [N/A], [N/A], [N/A], [N/A], [N/A]
"""
APPS_CSV = """GPU-aaaaaaaa-1111-2222-3333-444444444444, %d, /usr/bin/python3.11, 3474
GPU-aaaaaaaa-1111-2222-3333-444444444444, 999999, VLLM::EngineCore, [N/A]
"""


class ParseTest(unittest.TestCase):
    def test_gpus(self):
        gpus = agent.parse_gpus(GPU_CSV)
        self.assertEqual(len(gpus), 3)
        self.assertEqual(gpus[0]["index"], 0)
        self.assertEqual(gpus[0]["memory_used_mib"], 40936.0)
        self.assertEqual(gpus[0]["power_w"], 300.74)
        self.assertEqual(gpus[0]["name"], "NVIDIA RTX A6000")

    def test_unavailable_values_become_none(self):
        gpus = agent.parse_gpus(GPU_CSV)
        self.assertIsNone(gpus[1]["power_w"])
        self.assertIsNone(gpus[2]["memory_used_mib"])
        self.assertIsNone(gpus[2]["util_gpu_pct"])

    def test_malformed_gpu_lines_skipped(self):
        self.assertEqual(agent.parse_gpus("garbage\n\n0, only, three\n"), [])

    def test_apps(self):
        apps = agent.parse_apps(APPS_CSV % 4242)
        self.assertEqual(len(apps), 2)
        self.assertEqual(apps[0]["process_name"], "python3.11")
        self.assertEqual(apps[0]["used_gpu_memory_mib"], 3474.0)
        self.assertIsNone(apps[1]["used_gpu_memory_mib"])

    def test_ps(self):
        info = agent.parse_ps("  4242 alice            12.5 python train.py --epochs 100\n  17 root 0.0 sleep\n")
        self.assertEqual(info[4242]["user"], "alice")
        self.assertEqual(info[4242]["cpu_pct"], 12.5)
        self.assertEqual(info[4242]["command"], "python train.py --epochs 100")
        self.assertEqual(info[17]["command"], "sleep")

    def test_number(self):
        self.assertIsNone(agent.number("[N/A]"))
        self.assertIsNone(agent.number("N/A"))
        self.assertIsNone(agent.number(""))
        self.assertIsNone(agent.number("nan"))
        self.assertEqual(agent.number(" 12.5 "), 12.5)


class ConfigTest(unittest.TestCase):
    def write(self, data):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "c.json")
        Path(path).write_text(json.dumps(data))
        return path

    def test_valid_and_default_hostname(self):
        cfg = agent.load_config(self.write({"hub_url": "http://127.0.0.1:8091/api/ingest", "token": TOKEN}))
        self.assertTrue(cfg["hostname"])
        self.assertEqual(cfg["interval_seconds"], 10.0)

    def test_rejects_bad_url(self):
        with self.assertRaises(SystemExit):
            agent.load_config(self.write({"hub_url": "127.0.0.1:8091", "token": TOKEN}))

    def test_rejects_short_token(self):
        with self.assertRaises(SystemExit):
            agent.load_config(self.write({"hub_url": "http://x/api/ingest", "token": "short"}))

    def test_rejects_tiny_interval(self):
        with self.assertRaises(SystemExit):
            agent.load_config(self.write({"hub_url": "http://x/api/ingest", "token": TOKEN, "interval_seconds": 0.1}))


FAKE_SMI = r"""#!/usr/bin/env python3
import sys, os
args = " ".join(sys.argv[1:])
if "--query-gpu" in args:
    sys.stdout.write(%r)
elif "--query-compute-apps" in args:
    sys.stdout.write(%r %% os.getppid())
else:
    sys.exit(2)
"""


class EndToEndTest(unittest.TestCase):
    """Real hub + real agent code, with a fake nvidia-smi on PATH."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = cls.tmp.name
        bindir = os.path.join(d, "bin")
        os.mkdir(bindir)
        smi = os.path.join(bindir, "nvidia-smi")
        Path(smi).write_text(FAKE_SMI % (GPU_CSV, APPS_CSV))
        os.chmod(smi, os.stat(smi).st_mode | stat.S_IXUSR)
        cls.oldpath = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + cls.oldpath

        tokens = os.path.join(d, "tokens.txt")
        host = "gpu-test-01"
        Path(tokens).write_text("%s %s\n" % (host, TOKEN))
        cfg = dict(hub.DEFAULTS, port=0, database=os.path.join(d, "m.db"), tokens_file=tokens,
                   history_interval_seconds=1)
        cls.store = hub.Store(cfg)
        cls.server = hub.make_server(cfg, cls.store, hub.Tokens(tokens))
        port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.host = host
        cls.acfg = {"hub_url": "http://127.0.0.1:%d/api/ingest" % port, "token": TOKEN, "hostname": host,
                    "interval_seconds": 2, "timeout_seconds": 5, "ca_file": ""}
        cls.cfgpath = os.path.join(d, "agent.json")
        Path(cls.cfgpath).write_text(json.dumps(cls.acfg))

    @classmethod
    def tearDownClass(cls):
        os.environ["PATH"] = cls.oldpath
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()
        cls.tmp.cleanup()

    def test_snapshot_links_processes_to_gpus_and_users(self):
        snap = agent.build_snapshot(self.host)
        self.assertEqual(len(snap["gpus"]), 3)
        self.assertEqual(snap["schema_version"], 1)
        mine = [p for p in snap["processes"] if p["pid"] != 999999]
        self.assertEqual(len(mine), 1)
        self.assertNotEqual(mine[0]["user"], "")
        self.assertIn("python", mine[0]["command"].lower())
        self.assertEqual(mine[0]["gpu_uuid"], "GPU-aaaaaaaa-1111-2222-3333-444444444444")
        self.assertIsNotNone(mine[0]["cpu_pct"])
        gone = [p for p in snap["processes"] if p["pid"] == 999999][0]
        self.assertEqual(gone["user"], "")
        self.assertTrue(hub.clean_snapshot(json.loads(json.dumps(snap))))

    def test_once_reaches_hub(self):
        rc = agent.main(["--config", self.cfgpath, "--once"])
        self.assertEqual(rc, 0)
        latest = self.store.latest()
        row = [h for h in latest["hosts"] if h["hostname"] == self.host][0]
        self.assertTrue(row["online"])
        self.assertEqual(len(row["gpus"]), 3)
        self.assertEqual(row["processes"][0]["gpu_index"], 0)

    def test_wrong_token_is_reported(self):
        bad = dict(self.acfg, token="z" * 40)
        path = os.path.join(self.tmp.name, "bad.json")
        Path(path).write_text(json.dumps(bad))
        self.assertEqual(agent.main(["--config", path, "--once"]), 1)

    def test_print_mode(self):
        out = subprocess.run([sys.executable, str(HERE / "agent.py"), "--print", "--hostname", "x"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                             env=dict(os.environ))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["hostname"], "x")

    def test_loop_sends_repeatedly_and_stops(self):
        stop = threading.Event()
        cfg = agent.load_config(self.cfgpath)
        cfg["interval_seconds"] = 2
        before = self.store.last_ingest or 0
        t = threading.Thread(target=agent.loop, args=(cfg, stop), daemon=True)
        t.start()
        time.sleep(4.5)
        stop.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertGreater(self.store.last_ingest, before)

    def test_no_nvidia_smi_gives_clear_error(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = "/nonexistent"
        try:
            with self.assertRaises(FileNotFoundError):
                agent.build_snapshot("x")
            self.assertIn("NVIDIA driver", agent.explain(FileNotFoundError(2, "no", "nvidia-smi")))
        finally:
            os.environ["PATH"] = old


if __name__ == "__main__":
    unittest.main()
