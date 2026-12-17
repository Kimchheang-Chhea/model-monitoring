"""Tests for the extended metrics, the database upgrade, and per-user saved preferences."""
import csv
import io
import json
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import hub

TOKEN = "t" * 40


def gpu(index, **over):
    data = {"index": index, "uuid": "GPU-%d" % index, "name": "RTX 5090", "memory_total_mib": 32000,
            "memory_used_mib": 8000, "memory_free_mib": 24000, "util_gpu_pct": 50, "util_mem_pct": 20,
            "temp_c": 60, "power_w": 200}
    data.update(over)
    return data


def payload(host="m1", gpus=None, host_metrics=None):
    data = {"schema_version": 1, "hostname": host, "timestamp": "2026-12-17T10:00:00+0700",
            "os": {"name": "Ubuntu", "kernel": "6.8"}, "gpus": gpus if gpus is not None else [gpu(0), gpu(1)],
            "processes": []}
    if host_metrics is not None:
        data["host_metrics"] = host_metrics
    return data


class RegistryTest(unittest.TestCase):
    def test_ids_unique_and_columns_safe(self):
        ids = [m["id"] for m in hub.METRICS]
        self.assertEqual(len(ids), len(set(ids)))
        for scope in ("gpu", "host"):
            cols = [m["col"] for m in hub.METRICS if m["scope"] == scope and m["col"]]
            self.assertEqual(len(cols), len(set(cols)), scope)
        for m in hub.METRICS:
            if m["col"]:
                # these names are pasted into SQL, so they must be plain identifiers
                self.assertRegex(m["col"], r"^[a-z_][a-z0-9_]*$")
            self.assertIn(m["agg"], ("avg", "max"))
            self.assertIn(m["scope"], ("gpu", "host"))

    def test_defaults_keep_the_three_original_charts(self):
        self.assertEqual(hub.DEFAULT_SELECTION, ["util_gpu_pct", "memory_used_pct", "temp_c"])

    def test_hidden_metrics_not_choosable(self):
        self.assertNotIn("memory_total_mib", hub.CHOOSABLE)
        self.assertNotIn("memory_total_mib", [m["id"] for m in hub.public_metrics()])


class CleanTest(unittest.TestCase):
    def test_extras_kept_only_when_numeric(self):
        data = payload(gpus=[gpu(0, clock_sm_mhz=2400, fan_pct="35", pstate=True, temp_mem_c=float("nan"),
                                 ecc_corrected="x", bogus_metric=5)],
                       host_metrics={"host_cpu_pct": 12.5, "host_load1": "0.5", "vllm_running": None,
                                     "host_ram_used_pct": float("inf"), "not_a_metric": 1, "host_net_rx_mbs": False})
        snap = hub.clean_snapshot(data)
        g = snap["gpus"][0]
        self.assertEqual(g["clock_sm_mhz"], 2400.0)
        self.assertEqual(g["fan_pct"], 35.0)
        for missing in ("pstate", "temp_mem_c", "ecc_corrected", "bogus_metric"):
            self.assertNotIn(missing, g, missing)
        self.assertEqual(snap["host_metrics"], {"host_cpu_pct": 12.5, "host_load1": 0.5})

    def test_old_agents_still_accepted(self):
        snap = hub.clean_snapshot(payload())
        self.assertEqual(snap["host_metrics"], {})
        self.assertNotIn("clock_sm_mhz", snap["gpus"][0])

    def test_host_metrics_wrong_type_ignored(self):
        self.assertEqual(hub.clean_snapshot(dict(payload(), host_metrics=[1, 2]))["host_metrics"], {})


class Base(unittest.TestCase):
    def new_hub(self, **cfg_over):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tokens = os.path.join(tmp.name, "tokens.txt")
        Path(tokens).write_text("m1 %s\n" % TOKEN)
        cfg = dict(hub.DEFAULTS, port=0, database=os.path.join(tmp.name, "m.db"), tokens_file=tokens,
                   history_interval_seconds=60, **cfg_over)
        store = hub.Store(cfg)
        server = hub.make_server(cfg, store, hub.Tokens(tokens))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop():
            server.shutdown()
            server.server_close()
            store.close()
        self.addCleanup(stop)
        self.store, self.cfg = store, cfg
        self.base = "http://127.0.0.1:%d" % server.server_address[1]
        return store

    def call(self, path, body=None, method=None, headers=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()


class DatabaseUpgradeTest(Base):
    def test_old_database_is_upgraded_in_place(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dbfile = os.path.join(tmp.name, "old.db")
        con = sqlite3.connect(dbfile)
        con.execute("CREATE TABLE gpu_history (ts INTEGER NOT NULL, host TEXT NOT NULL, gpu_index INTEGER NOT NULL, "
                    "util_gpu REAL, util_mem REAL, mem_used REAL, mem_total REAL, temp REAL, power REAL)")
        now = int(time.time())
        con.execute("INSERT INTO gpu_history VALUES (?,?,?,?,?,?,?,?,?)", (now - 300, "old1", 0, 42, 10, 4000, 8000, 55, 120))
        con.commit()
        con.close()
        tokens = os.path.join(tmp.name, "t.txt")
        Path(tokens).write_text("")
        store = hub.Store(dict(hub.DEFAULTS, database=dbfile, tokens_file=tokens))
        self.addCleanup(store.close)
        _, rows = store.history("old1", 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["util_gpu_pct"], 42.0)
        self.assertEqual(rows[0]["memory_used_pct"], 50.0)
        self.assertIsNone(rows[0]["clock_sm_mhz"])          # new column exists, empty for old rows
        store.write_history("old1", [gpu(0, clock_sm_mhz=2000)], now, {"host_cpu_pct": 9.0})
        _, rows = store.history("old1", 1)
        self.assertEqual(sorted(r["clock_sm_mhz"] is not None for r in rows), [False, True])
        _, hrows = store.host_history("old1", 1)
        self.assertEqual(hrows[0]["host_cpu_pct"], 9.0)

    def test_reopening_an_upgraded_database_is_fine(self):
        store = self.new_hub()
        store.write_history("m1", [gpu(0)], time.time(), {"host_load1": 1.0})
        store.close()
        again = hub.Store(self.cfg)
        self.addCleanup(again.close)
        self.assertEqual(len(again.history("m1", 1)[1]), 1)


class HistoryApiTest(Base):
    def test_extended_metrics_round_trip_through_ingest_and_api(self):
        self.new_hub()
        now = time.time()
        snap = hub.clean_snapshot(payload(
            gpus=[gpu(0, clock_sm_mhz=2400, throttle_sw_power_cap=1, ecc_corrected=3, pstate=0),
                  gpu(1, clock_sm_mhz=300, throttle_sw_power_cap=0, ecc_corrected=0, pstate=8)],
            host_metrics={"host_cpu_pct": 33.0, "vllm_gen_tps": 250.0, "host_xid_errors": 2}))
        self.store.ingest(snap, now=now - 600)
        code, raw = self.call("/api/history?host=m1&hours=1")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        by_gpu = {p["gpu_index"]: p for p in data["points"]}
        self.assertEqual(by_gpu[0]["clock_sm_mhz"], 2400.0)
        self.assertEqual(by_gpu[1]["pstate"], 8.0)
        self.assertEqual(by_gpu[0]["throttle_sw_power_cap"], 1.0)
        self.assertEqual(by_gpu[0]["ecc_corrected"], 3.0)
        self.assertEqual(by_gpu[0]["memory_used_pct"], 25.0)
        self.assertEqual(len(data["host_points"]), 1)
        self.assertEqual(data["host_points"][0]["host_cpu_pct"], 33.0)
        self.assertEqual(data["host_points"][0]["vllm_gen_tps"], 250.0)
        self.assertIsNone(data["host_points"][0]["host_load1"])      # not reported: null, not zero

    def test_agg_max_for_counters_and_avg_for_gauges_over_a_long_range(self):
        self.new_hub()
        base = int(time.time() // 3600 * 3600) - 3 * 86400
        for i, (ecc, util) in enumerate([(0, 10), (5, 20), (7, 30)]):
            self.store.write_history("m1", [gpu(0, ecc_corrected=ecc, util_gpu_pct=util)], base + i * 60,
                                     {"host_xid_errors": ecc, "host_cpu_pct": util})
        code, raw = self.call("/api/history?host=m1&hours=100")
        data = json.loads(raw)
        self.assertEqual(len(data["points"]), 1)                     # one bucket after downsampling
        self.assertEqual(data["points"][0]["ecc_corrected"], 7.0)    # MAX
        self.assertAlmostEqual(data["points"][0]["util_gpu_pct"], 20.0)   # AVG
        self.assertEqual(data["host_points"][0]["host_xid_errors"], 7.0)
        self.assertAlmostEqual(data["host_points"][0]["host_cpu_pct"], 20.0)

    def test_latest_includes_host_metrics(self):
        self.new_hub()
        code, _ = self.call("/api/ingest", payload(host_metrics={"host_cpu_pct": 12.0}), method="POST",
                            headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        self.assertEqual(code, 200)
        _, raw = self.call("/api/latest")
        host = json.loads(raw)["hosts"][0]
        self.assertEqual(host["host_metrics"], {"host_cpu_pct": 12.0})

    def test_metrics_endpoint(self):
        self.new_hub()
        code, raw = self.call("/api/metrics")
        info = json.loads(raw)
        self.assertEqual(code, 200)
        ids = [m["id"] for m in info["metrics"]]
        self.assertIn("vllm_gen_tps", ids)
        self.assertIn("throttle_sw_power_cap", ids)
        self.assertNotIn("memory_total_mib", ids)
        self.assertEqual(info["default"], hub.DEFAULT_SELECTION)
        self.assertTrue(all({"id", "label", "unit", "group", "scope"} <= set(m) for m in info["metrics"]))

    def test_csv_exports(self):
        self.new_hub()
        self.store.write_history("m1", [gpu(0, clock_sm_mhz=2000)], time.time() - 300, {"host_load1": 1.5})
        _, raw = self.call("/api/export?host=m1&hours=1")
        rows = list(csv.reader(io.StringIO(raw.decode())))
        self.assertEqual(rows[0][:3], ["time_utc", "host", "gpu_index"])
        self.assertIn("clock_sm_mhz", rows[0])
        self.assertEqual(rows[1][rows[0].index("clock_sm_mhz")], "2000.0")
        _, raw = self.call("/api/export?host=m1&hours=1&scope=host")
        rows = list(csv.reader(io.StringIO(raw.decode())))
        self.assertEqual(rows[0][:2], ["time_utc", "host"])
        self.assertEqual(rows[1][rows[0].index("host_load1")], "1.5")
        self.assertEqual(rows[1][rows[0].index("host_cpu_pct")], "")   # unreported = empty cell

    def test_retention_prunes_host_history_too(self):
        self.new_hub()
        self.store.write_history("old", [gpu(0)], time.time() - 200 * 86400, {"host_load1": 1.0})
        self.store.prune()
        self.assertEqual(self.store.host_history("old", 24 * 90)[1], [])


class PrefsTest(Base):
    JSON = {"Content-Type": "application/json", "X-Requested-With": "gpu-dashboard"}

    def put(self, body, user="alice", headers=None, raw=None):
        h = dict(self.JSON)
        if user:
            h[hub.USER_HEADER] = user
        h.update(headers or {})
        return self.call("/api/prefs", body, method="PUT", headers=h, raw=raw)

    def get(self, user=None):
        return self.call("/api/prefs", headers={hub.USER_HEADER: user} if user else {})

    def test_no_user_means_not_persisted(self):
        self.new_hub()
        code, raw = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), {"user": None, "persisted": False, "prefs": None})

    def test_save_and_read_back_per_user(self):
        self.new_hub()
        code, raw = self.put({"history_metrics": ["util_gpu_pct", "vllm_gen_tps", "util_gpu_pct"]})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["prefs"]["history_metrics"], ["util_gpu_pct", "vllm_gen_tps"])   # de-duplicated
        info = json.loads(self.get("alice")[1])
        self.assertEqual(info["user"], "alice")
        self.assertTrue(info["persisted"])
        self.assertEqual(info["prefs"]["history_metrics"], ["util_gpu_pct", "vllm_gen_tps"])
        self.assertIsNone(json.loads(self.get("bob")[1])["prefs"])           # other users are not affected
        self.put({"history_metrics": ["temp_c"]}, user="bob")
        self.assertEqual(json.loads(self.get("alice")[1])["prefs"]["history_metrics"], ["util_gpu_pct", "vllm_gen_tps"])
        self.assertEqual(json.loads(self.get("bob")[1])["prefs"]["history_metrics"], ["temp_c"])

    def test_empty_selection_is_a_valid_choice(self):
        self.new_hub()
        self.assertEqual(self.put({"history_metrics": []})[0], 200)
        self.assertEqual(json.loads(self.get("alice")[1])["prefs"]["history_metrics"], [])

    def test_later_save_replaces_earlier(self):
        self.new_hub()
        self.put({"history_metrics": ["temp_c"]})
        self.put({"history_metrics": ["power_w"]})
        self.assertEqual(json.loads(self.get("alice")[1])["prefs"]["history_metrics"], ["power_w"])

    def test_survives_a_hub_restart(self):
        self.new_hub()
        self.put({"history_metrics": ["fan_pct"]})
        self.store.close()
        again = hub.Store(self.cfg)
        self.addCleanup(again.close)
        self.assertEqual(again.get_prefs("alice"), {"history_metrics": ["fan_pct"]})

    def test_validation(self):
        self.new_hub()
        for body in ({"history_metrics": ["nope"]}, {"history_metrics": ["memory_total_mib"]},
                     {"history_metrics": "util_gpu_pct"}, {"history_metrics": [1]}, {"other": []}, [],
                     {"history_metrics": ["x'; DROP TABLE user_prefs;--"]}):
            code, _ = self.put(body)
            self.assertEqual(code, 400, body)
        self.assertEqual(self.put(None, raw=b"not json")[0], 400)
        self.assertIsNone(json.loads(self.get("alice")[1])["prefs"])          # nothing was stored
        self.assertEqual(self.put({"history_metrics": ["temp_c"] * 201})[0], 400)

    def test_cross_site_requests_are_refused(self):
        self.new_hub()
        good = {"history_metrics": ["temp_c"]}
        # the marker header is missing, as it would be on a form post from another site
        h = {"Content-Type": "application/json", hub.USER_HEADER: "alice"}
        self.assertEqual(self.call("/api/prefs", good, method="PUT", headers=h)[0], 403)
        h = {"Content-Type": "text/plain", "X-Requested-With": "gpu-dashboard", hub.USER_HEADER: "alice"}
        self.assertEqual(self.call("/api/prefs", good, method="PUT", headers=h)[0], 403)
        h = {"Content-Type": "application/json", "X-Requested-With": "other", hub.USER_HEADER: "alice"}
        self.assertEqual(self.call("/api/prefs", good, method="PUT", headers=h)[0], 403)
        self.assertIsNone(json.loads(self.get("alice")[1])["prefs"])

    def test_no_user_cannot_save(self):
        self.new_hub()
        code, raw = self.put({"history_metrics": ["temp_c"]}, user=None)
        self.assertEqual(code, 400)
        self.assertIn("this browser only", json.loads(raw)["error"])

    def test_bad_user_names_are_treated_as_no_user(self):
        self.new_hub()
        for name in ("a b", "../x", "x" * 65, "-lead", "a;b", "a\\b"):
            code, raw = self.call("/api/prefs", headers={hub.USER_HEADER: name})
            self.assertIsNone(json.loads(raw)["user"], name)

    def test_oversized_body_rejected(self):
        self.new_hub()
        code, _ = self.put(None, raw=b'{"history_metrics":[' + b'"temp_c",' * 2000 + b'"temp_c"]}')
        self.assertIn(code, (413, 400))

    def test_user_header_only_trusted_from_this_machine(self):
        handler = object.__new__(hub.Handler)

        class Msg(dict):
            def get(self, key, default=None):
                return dict.get(self, key, default)
        handler.headers = Msg({hub.USER_HEADER: "alice"})
        for addr, expected in (("127.0.0.1", "alice"), ("::1", "alice"), ("::ffff:127.0.0.1", "alice"),
                               ("10.0.108.5", None), ("192.168.1.9", None), ("::ffff:10.0.0.1", None), ("garbage", None)):
            handler.client_address = (addr, 1234)
            self.assertEqual(handler._user(), expected, addr)

    def test_prefs_endpoint_does_not_accept_post_or_ingest_put(self):
        self.new_hub()
        code, _ = self.call("/api/ingest", payload(), method="PUT",
                            headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
        self.assertEqual(code, 404)

    def test_user_count_is_capped(self):
        self.new_hub()
        old = hub.MAX_PREF_USERS
        hub.MAX_PREF_USERS = 2
        self.addCleanup(setattr, hub, "MAX_PREF_USERS", old)
        self.assertEqual(self.put({"history_metrics": []}, user="u1")[0], 200)
        self.assertEqual(self.put({"history_metrics": []}, user="u2")[0], 200)
        self.assertEqual(self.put({"history_metrics": []}, user="u3")[0], 429)
        self.assertEqual(self.put({"history_metrics": ["temp_c"]}, user="u1")[0], 200)   # existing users can still save


class DemoTest(unittest.TestCase):
    def test_demo_snapshots_carry_every_metric_and_validate(self):
        fleet = hub.DemoFleet()
        snaps = [hub.clean_snapshot(fleet.snapshot(h, time.time())) for h in fleet.hosts]
        gpu_ids = {m["id"] for m in hub.GPU_EXTRA}
        host_ids = {m["id"] for m in hub.HOST_STORED}
        seen_gpu = set().union(*[set(g) for s in snaps for g in s["gpus"]])
        seen_host = set().union(*[set(s["host_metrics"]) for s in snaps])
        self.assertEqual(gpu_ids - seen_gpu, set())
        self.assertEqual(host_ids - seen_host, set())
        for s in snaps:
            for g in s["gpus"]:
                for v in g.values():
                    if isinstance(v, float):
                        self.assertFalse(math.isnan(v))


if __name__ == "__main__":
    unittest.main()
