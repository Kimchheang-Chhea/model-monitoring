"""Tests for the agent's extended metrics: optional nvidia-smi fields, host metrics from /proc, vLLM."""
import http.server
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path

import agent

BASE_GPU = ("0, GPU-aaaa, NVIDIA RTX 5090, 32607, 1000, 31607, 12, 3, 40, 55.5\n"
            "1, GPU-bbbb, NVIDIA RTX 5090, 32607, 2000, 30607, 80, 40, 70, 300\n")

# A fake nvidia-smi. HELP lists the fields this "driver" knows; VALUES gives per-GPU answers.
FAKE = r'''#!/usr/bin/env python3
import sys
BASE = %(base)r
HELP = %(help)r
VALUES = {
 "temperature.memory": ["60", "[N/A]"],
 "power.limit": ["575.00", "575.00"],
 "clocks.sm": ["2400", "300"],
 "fan.speed": ["35", "[Not Supported]"],
 "pstate": ["P0", "P8"],
 "ecc.errors.corrected.volatile.total": ["[N/A]", "[N/A]"],
 "retired_pages.pending": ["No", "Yes"],
 "pcie.link.gen.current": ["5", "4"],
 "clocks_event_reasons.hw_slowdown": ["Not Active", "Active"],
 "clocks_event_reasons.sw_power_cap": ["Active", "Not Active"],
 "clocks_throttle_reasons.hw_slowdown": ["Not Active", "Active"],
}
args = sys.argv[1:]
if args == ["--help-query-gpu"]:
    print("\n".join('"%%s"' %% f for f in HELP)); sys.exit(0)
for a in args:
    if a.startswith("--query-gpu="):
        fields = a.split("=", 1)[1].split(",")
        if fields[0] == "index" and len(fields) > 1 and fields[1] != "uuid":
            if %(fail)r:
                sys.stderr.write("boom\n"); sys.exit(3)
            for i in range(2):
                print(", ".join([str(i)] + [VALUES.get(f, ["[N/A]"] * 2)[i] for f in fields[1:]]))
        else:
            sys.stdout.write(BASE)
        sys.exit(0)
    if a.startswith("--query-compute-apps="):
        sys.exit(0)
sys.exit(2)
'''


def install_fake(tmp, help_fields, fail=False):
    bindir = os.path.join(tmp, "bin")
    os.makedirs(bindir, exist_ok=True)
    path = os.path.join(bindir, "nvidia-smi")
    Path(path).write_text(FAKE % {"base": BASE_GPU, "help": help_fields, "fail": fail})
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return bindir


class PathCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ["PATH"]

    def tearDown(self):
        os.environ["PATH"] = self.old
        self.tmp.cleanup()

    def use(self, help_fields, fail=False):
        os.environ["PATH"] = install_fake(self.tmp.name, help_fields, fail) + os.pathsep + self.old


class ParsersTest(unittest.TestCase):
    def test_extended_value(self):
        ev = agent.extended_value
        self.assertEqual(ev("Active"), 1.0)
        self.assertEqual(ev("Not Active"), 0.0)
        self.assertEqual(ev("Yes"), 1.0)
        self.assertEqual(ev("No"), 0.0)
        self.assertEqual(ev("P0"), 0.0)
        self.assertEqual(ev("P12"), 12.0)
        self.assertEqual(ev("575.00"), 575.0)
        for bad in ("[N/A]", "[Not Supported]", "", None, "N/A", "garbage"):
            self.assertIsNone(ev(bad), bad)

    def test_help_fields(self):
        raw = '"index"\n"clocks.sm" or "clocks.current.sm"\n"ecc.errors.corrected.volatile.total"\n"x[0]"'
        self.assertEqual(agent.parse_help_fields(raw),
                         {"index", "clocks.sm", "clocks.current.sm", "ecc.errors.corrected.volatile.total", "x[0]"})

    def test_prometheus_sums_labels_and_keeps_max(self):
        raw = ('# HELP x\n# TYPE x gauge\n'
               'vllm:num_requests_running{model_name="a"} 2.0\nvllm:num_requests_running{model_name="b"} 3\n'
               'vllm:gpu_cache_usage_perc{model_name="a"} 0.25\nvllm:gpu_cache_usage_perc{model_name="b"} 0.5\n'
               'bad line\nvllm:nan 4\nvllm:e 1e3\nvllm:notanumber abc\n')
        total, peak = agent.parse_prometheus(raw)
        self.assertEqual(total["vllm:num_requests_running"], 5.0)
        self.assertEqual(peak["vllm:gpu_cache_usage_perc"], 0.5)
        self.assertEqual(total["vllm:e"], 1000.0)
        self.assertNotIn("vllm:notanumber", total)

    def test_rate(self):
        self.assertEqual(agent.rate(110, 100, 5), 2.0)
        self.assertIsNone(agent.rate(90, 100, 5))       # counter reset
        self.assertIsNone(agent.rate(None, 1, 5))
        self.assertIsNone(agent.rate(5, 1, 0))


class GpuExtrasTest(PathCase):
    def test_only_supported_fields_are_queried_and_values_parsed(self):
        self.use(["index", "uuid", "clocks.sm", "pstate", "retired_pages.pending", "fan.speed",
                  "clocks_event_reasons.hw_slowdown", "clocks_event_reasons.sw_power_cap"])
        gpus = agent.read_gpus()
        agent.Extras().collect(gpus)
        g0, g1 = gpus
        self.assertEqual(g0["clock_sm_mhz"], 2400.0)
        self.assertEqual(g0["pstate"], 0.0)
        self.assertEqual(g1["pstate"], 8.0)
        self.assertEqual((g0["retired_pending"], g1["retired_pending"]), (0.0, 1.0))
        self.assertEqual((g0["throttle_hw_slowdown"], g1["throttle_hw_slowdown"]), (0.0, 1.0))
        self.assertEqual((g0["throttle_sw_power_cap"], g1["throttle_sw_power_cap"]), (1.0, 0.0))
        self.assertEqual(g0["fan_pct"], 35.0)
        self.assertNotIn("fan_pct", g1)                 # [Not Supported] is left out, not zero
        self.assertNotIn("temp_mem_c", g0)              # field the driver does not know is never asked for
        self.assertNotIn("power_limit_w", g0)
        self.assertEqual(g0["util_gpu_pct"], 12.0)      # basic data untouched

    def test_old_throttle_prefix_is_used_when_that_is_all_the_driver_has(self):
        self.use(["index", "clocks_throttle_reasons.hw_slowdown"])
        gpus = agent.read_gpus()
        agent.Extras().collect(gpus)
        self.assertEqual(gpus[1]["throttle_hw_slowdown"], 1.0)

    def test_new_prefix_wins_when_both_exist(self):
        self.use(["index", "clocks_event_reasons.hw_slowdown", "clocks_throttle_reasons.hw_slowdown"])
        ex = agent.Extras()
        ex.discover()
        self.assertEqual([f for f, _ in ex.fields], ["clocks_event_reasons.hw_slowdown"])

    def test_failing_extra_query_keeps_basic_snapshot(self):
        self.use(["index", "clocks.sm"], fail=True)
        gpus = agent.read_gpus()
        agent.Extras().collect(gpus)
        self.assertNotIn("clock_sm_mhz", gpus[0])
        self.assertEqual(gpus[0]["memory_total_mib"], 32607.0)

    def test_no_help_support_means_no_extras(self):
        self.use([])
        ex = agent.Extras()
        gpus = agent.read_gpus()
        ex.collect(gpus)
        self.assertNotIn("clock_sm_mhz", gpus[0])

    def test_disabled(self):
        self.use(["index", "clocks.sm"])
        gpus = agent.read_gpus()
        self.assertEqual(agent.Extras({"extended_metrics": False}).collect(gpus), {})
        self.assertNotIn("clock_sm_mhz", gpus[0])

    def test_snapshot_carries_host_metrics_only_when_present(self):
        self.use(["index", "clocks.sm"])
        snap = agent.build_snapshot("h", agent.Extras())
        self.assertIn("host_metrics", snap)
        self.assertIn("host_load1", snap["host_metrics"])
        plain = agent.build_snapshot("h")
        self.assertNotIn("host_metrics", plain)


@unittest.skipUnless(os.path.exists("/proc/stat"), "needs Linux /proc")
class HostMetricsTest(unittest.TestCase):
    def test_two_samples_give_rates_and_sane_ranges(self):
        ex = agent.Extras({"disk_path": "/"})
        first = ex.collect([])
        sum(i * i for i in range(300000))               # a little CPU work between the samples
        import time
        time.sleep(0.3)
        second = ex.collect([])
        self.assertNotIn("host_cpu_pct", first)         # a rate needs two samples
        self.assertIn("host_cpu_pct", second)
        for key in ("host_cpu_pct", "host_ram_used_pct", "host_disk_used_pct"):
            self.assertIn(key, second, key)
            self.assertGreaterEqual(second[key], 0.0, key)
            self.assertLessEqual(second[key], 100.0, key)
        for key in ("host_load1", "host_load5", "host_load15", "host_ram_used_mib", "host_uptime_h",
                    "host_net_rx_mbs", "host_net_tx_mbs"):
            self.assertIn(key, second, key)
            self.assertGreaterEqual(second[key], 0.0, key)

    def test_bad_disk_path_is_skipped(self):
        metrics = agent.Extras({"disk_path": "/does/not/exist"}).collect([])
        self.assertNotIn("host_disk_used_pct", metrics)
        self.assertIn("host_load1", metrics)

    def test_xid_count_uses_dmesg_when_readable(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dmesg")
            Path(path).write_text("#!/bin/sh\necho 'NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus'\n"
                                  "echo ok\necho 'NVRM: Xid (PCI:0000:01:00): 13, graphics exception'\n")
            os.chmod(path, 0o755)
            old = os.environ["PATH"]
            os.environ["PATH"] = d + os.pathsep + old
            try:
                self.assertEqual(agent.Extras().host_metrics(1000.0)["host_xid_errors"], 2.0)
            finally:
                os.environ["PATH"] = old

    def test_xid_absent_without_permission(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dmesg")
            Path(path).write_text("#!/bin/sh\necho 'dmesg: read kernel buffer failed: Operation not permitted' >&2\nexit 1\n")
            os.chmod(path, 0o755)
            old = os.environ["PATH"]
            os.environ["PATH"] = d + os.pathsep + old
            try:
                self.assertNotIn("host_xid_errors", agent.Extras().host_metrics(1000.0))
            finally:
                os.environ["PATH"] = old


class VllmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.body = ""

        outer = cls

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                data = outer.body.encode()
                self.send_response(200 if self.path == "/metrics" else 404)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/metrics" % cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    @staticmethod
    def text(running, waiting, cache, prompt, gen, ok, ttft_sum, ttft_n, e2e_sum, e2e_n):
        return ("vllm:num_requests_running{model_name=\"m\"} %s\nvllm:num_requests_waiting{model_name=\"m\"} %s\n"
                "vllm:gpu_cache_usage_perc{model_name=\"m\"} %s\n"
                "vllm:prompt_tokens_total{model_name=\"m\"} %s\nvllm:generation_tokens_total{model_name=\"m\"} %s\n"
                "vllm:request_success_total{model_name=\"m\",finished_reason=\"stop\"} %s\n"
                "vllm:time_to_first_token_seconds_sum{model_name=\"m\"} %s\nvllm:time_to_first_token_seconds_count{model_name=\"m\"} %s\n"
                "vllm:e2e_request_latency_seconds_sum{model_name=\"m\"} %s\nvllm:e2e_request_latency_seconds_count{model_name=\"m\"} %s\n"
                % (running, waiting, cache, prompt, gen, ok, ttft_sum, ttft_n, e2e_sum, e2e_n))

    def test_gauges_then_rates(self):
        ex = agent.Extras({"vllm_metrics_url": self.url})
        type(self).body = self.text(4, 1, 0.42, 1000, 5000, 100, 10.0, 100, 200.0, 100)
        first = ex.vllm_metrics(100.0)
        ex.prev_t = 100.0
        self.assertEqual(first["vllm_running"], 4.0)
        self.assertEqual(first["vllm_waiting"], 1.0)
        self.assertAlmostEqual(first["vllm_kv_cache_pct"], 42.0)
        self.assertNotIn("vllm_gen_tps", first)         # first sample has no rate yet
        type(self).body = self.text(2, 0, 0.5, 1500, 7000, 110, 12.0, 110, 230.0, 110)
        second = ex.vllm_metrics(110.0)
        self.assertAlmostEqual(second["vllm_prompt_tps"], 50.0)
        self.assertAlmostEqual(second["vllm_gen_tps"], 200.0)
        self.assertAlmostEqual(second["vllm_req_per_s"], 1.0)
        self.assertAlmostEqual(second["vllm_ttft_avg_s"], 0.2)    # 2.0 s over 10 requests
        self.assertAlmostEqual(second["vllm_e2e_avg_s"], 3.0)     # 30 s over 10 requests

    def test_restart_counter_reset_gives_no_negative_rate(self):
        ex = agent.Extras({"vllm_metrics_url": self.url})
        type(self).body = self.text(1, 0, 0.1, 9000, 9000, 900, 90.0, 900, 900.0, 900)
        ex.vllm_metrics(100.0)
        ex.prev_t = 100.0
        type(self).body = self.text(1, 0, 0.1, 10, 10, 1, 0.1, 1, 1.0, 1)
        out = ex.vllm_metrics(110.0)
        for key in ("vllm_prompt_tps", "vllm_gen_tps", "vllm_req_per_s"):
            self.assertNotIn(key, out)

    def test_idle_period_has_no_latency_average(self):
        ex = agent.Extras({"vllm_metrics_url": self.url})
        type(self).body = self.text(0, 0, 0.0, 10, 10, 5, 1.0, 5, 2.0, 5)
        ex.vllm_metrics(100.0)
        ex.prev_t = 100.0
        out = ex.vllm_metrics(110.0)                    # same counters: nothing finished
        self.assertNotIn("vllm_ttft_avg_s", out)
        self.assertEqual(out["vllm_gen_tps"], 0.0)

    def test_unreachable_endpoint_is_not_fatal(self):
        ex = agent.Extras({"vllm_metrics_url": "http://127.0.0.1:9/metrics"})
        self.assertEqual(ex.vllm_metrics(1.0), {})

    def test_not_configured(self):
        self.assertEqual(agent.Extras().vllm_metrics(1.0), {})

    def test_newer_cache_metric_name(self):
        ex = agent.Extras({"vllm_metrics_url": self.url})
        type(self).body = "vllm:kv_cache_usage_perc{model_name=\"m\"} 0.8\n"
        self.assertAlmostEqual(ex.vllm_metrics(1.0)["vllm_kv_cache_pct"], 80.0)


if __name__ == "__main__":
    unittest.main()
