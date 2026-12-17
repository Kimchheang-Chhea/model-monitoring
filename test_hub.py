import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import hub

TOKEN = "t" * 40
HERE = Path(__file__).resolve().parent


def payload(host="gpu19", **over):
    data = json.loads((HERE / "sample-payload.json").read_text())
    data["hostname"] = host
    data.update(over)
    return data


class HubTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tokens = os.path.join(cls.tmp.name, "tokens.txt")
        Path(tokens).write_text("# comment\ngpu19 %s\ngpu21 %s\nbad short\n" % (TOKEN, "u" * 40))
        cls.cfg = dict(hub.DEFAULTS, port=0, database=os.path.join(cls.tmp.name, "m.db"), tokens_file=tokens,
                       offline_after_seconds=30, history_interval_seconds=60)
        cls.store = hub.Store(cls.cfg)
        cls.server = hub.make_server(cls.cfg, cls.store, hub.Tokens(tokens))
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()
        cls.tmp.cleanup()

    def call(self, path, body=None, token=TOKEN, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def test_ingest_and_latest(self):
        code, _ = self.call("/api/ingest", payload())
        self.assertEqual(code, 200)
        code, raw = self.call("/api/latest")
        self.assertEqual(code, 200)
        hosts = {h["hostname"]: h for h in json.loads(raw)["hosts"]}
        self.assertTrue(hosts["gpu19"]["online"])
        proc = hosts["gpu19"]["processes"][0]
        self.assertEqual(proc["gpu_index"], 0)
        self.assertEqual(proc["user"], "alice")
        self.assertEqual(hosts["gpu19"]["os"]["name"], "Ubuntu 22.04.1 LTS")

    def test_wrong_token_rejected(self):
        code, _ = self.call("/api/ingest", payload(), token="x" * 40)
        self.assertEqual(code, 401)

    def test_token_for_other_host_rejected(self):
        code, _ = self.call("/api/ingest", payload("gpu21"), token=TOKEN)
        self.assertEqual(code, 401)

    def test_unknown_host_rejected(self):
        code, _ = self.call("/api/ingest", payload("gpu99"))
        self.assertEqual(code, 401)

    def test_missing_token_rejected(self):
        code, _ = self.call("/api/ingest", payload(), token=None)
        self.assertEqual(code, 401)

    def test_bad_schema_version(self):
        code, _ = self.call("/api/ingest", payload(schema_version=2))
        self.assertEqual(code, 400)

    def test_invalid_json(self):
        code, _ = self.call("/api/ingest", raw=b"{not json")
        self.assertEqual(code, 400)

    def test_invalid_hostname(self):
        code, _ = self.call("/api/ingest", payload("../etc"))
        self.assertEqual(code, 400)

    def test_too_many_gpus(self):
        gpus = [dict(payload()["gpus"][0], index=i) for i in range(hub.MAX_GPUS + 1)]
        code, _ = self.call("/api/ingest", payload(gpus=gpus))
        self.assertEqual(code, 400)

    def test_body_too_large(self):
        # The hub answers 413 and closes without reading the body, so a client still
        # sending may see a broken pipe or reset instead of the 413. Both mean "rejected".
        try:
            code, _ = self.call("/api/ingest", raw=b"x" * (hub.MAX_BODY + 1))
        except (OSError, urllib.error.URLError):
            return
        self.assertEqual(code, 413)
        self.assertEqual(self.call("/api/health")[0], 200)

    def test_nan_and_strings_become_none(self):
        data = payload()
        data["gpus"][0]["temp_c"] = "hot"
        data["gpus"][0]["power_w"] = float("nan")
        snap = hub.clean_snapshot(json.loads(json.dumps(data)))
        self.assertIsNone(snap["gpus"][0]["temp_c"])
        self.assertIsNone(snap["gpus"][0]["power_w"])

    def test_free_memory_derived(self):
        data = payload()
        del data["gpus"][0]["memory_free_mib"]
        snap = hub.clean_snapshot(data)
        self.assertEqual(snap["gpus"][0]["memory_free_mib"], 49140 - 1024)

    def test_offline_after_timeout(self):
        self.store.ingest(hub.clean_snapshot(payload("gpu21")), now=time.time() - 120)
        _, raw = self.call("/api/latest")
        hosts = {h["hostname"]: h for h in json.loads(raw)["hosts"]}
        self.assertFalse(hosts["gpu21"]["online"])

    def test_history_written_and_returned(self):
        now = time.time()
        self.store.ingest(hub.clean_snapshot(payload("gpu21")), now=now - 600)
        code, raw = self.call("/api/history?host=gpu21&hours=1")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(json.loads(raw)["points"]), 1)

    def test_history_interval_throttles_writes(self):
        host = "gputhrottle"
        snap = hub.clean_snapshot(payload(host))
        base = time.time() - 900
        self.store.ingest(snap, now=base)
        self.store.ingest(snap, now=base + 10)
        self.store.ingest(snap, now=base + 20)
        _, rows = self.store.history(host, 1)
        self.assertEqual(len(rows), 1)

    def test_export_csv(self):
        code, raw = self.call("/api/export?host=gpu21&hours=1")
        self.assertEqual(code, 200)
        self.assertTrue(raw.decode().startswith("time_utc,host,gpu_index"))

    def test_history_requires_valid_host(self):
        code, _ = self.call("/api/history?host=../x")
        self.assertEqual(code, 400)

    def test_retention_prunes(self):
        self.store.write_history("gpuold", payload()["gpus"], time.time() - 200 * 86400)
        self.store.prune()
        _, rows = self.store.history("gpuold", 24 * 90)
        self.assertEqual(rows, [])

    def test_health(self):
        code, raw = self.call("/api/health")
        self.assertEqual(code, 200)
        info = json.loads(raw)
        self.assertEqual(info["status"], "ok")
        self.assertIn("hosts_online", info)

    def test_dashboard_served(self):
        code, raw = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"GPU Monitoring", raw)

    def test_unknown_path(self):
        code, _ = self.call("/nope")
        self.assertEqual(code, 404)

    def test_post_to_other_path_rejected(self):
        code, _ = self.call("/api/latest", {"x": 1})
        self.assertEqual(code, 404)


class TokensTest(unittest.TestCase):
    def test_reload_on_change(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "tokens.txt")
            Path(path).write_text("gpu1 %s\n" % ("a" * 20))
            tokens = hub.Tokens(path)
            self.assertTrue(tokens.check("gpu1", "a" * 20))
            self.assertFalse(tokens.check("gpu2", "b" * 20))
            Path(path).write_text("gpu1 %s\ngpu2 %s\n" % ("a" * 20, "b" * 20))
            os.utime(path, (time.time() + 5, time.time() + 5))
            self.assertTrue(tokens.check("gpu2", "b" * 20))

    def test_missing_file_rejects_everything(self):
        tokens = hub.Tokens("/nonexistent/tokens.txt")
        self.assertFalse(tokens.check("gpu1", "a" * 20))


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(hub.load_config(None)["port"], 8090)

    def test_rejects_bad_values(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            Path(path).write_text(json.dumps({"port": 99999}))
            with self.assertRaises(SystemExit):
                hub.load_config(path)


class DemoTest(unittest.TestCase):
    def test_demo_snapshots_validate(self):
        fleet = hub.DemoFleet()
        for host in fleet.hosts:
            snap = hub.clean_snapshot(fleet.snapshot(host, time.time()))
            self.assertTrue(snap["gpus"])


if __name__ == "__main__":
    unittest.main()
