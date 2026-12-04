#!/usr/bin/env python3
"""Acceptance tests for the issue #74 drop-hunter state machine.

Run with:  python3 -m unittest discover -s unit-test -p test_hunter.py -v
"""

import csv
import json
import lzma
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HUNTER = REPO / "iperf-hunter.py"
MOCK = REPO / "unit-test" / "mock-iperf3"
POST_PROCESS = REPO / "iperf-post-process.py"


def toolbox_python_path():
    candidates = [
        os.environ.get("TOOLBOX_HOME"),
        "/opt/crucible/subprojects/core/toolbox",
        "/home/atheurer/benchmark-expansion-plan/sources/toolbox",
    ]
    for candidate in candidates:
        if candidate and os.path.exists(os.path.join(candidate, "python", "toolbox", "cdm_metrics.py")):
            return os.path.join(candidate, "python")
    return None


class HunterTest(unittest.TestCase):
    def setUp(self):
        self.workdir = tempfile.mkdtemp(prefix="hunter-test-")
        self.state_dir = os.path.join(self.workdir, "mock-state")
        os.makedirs(self.state_dir)
        self.scenario_path = os.path.join(self.workdir, "scenario.json")

    def tearDown(self):
        shutil.rmtree(self.workdir, ignore_errors=True)

    def scenario(self, **values):
        with open(self.scenario_path, "w") as handle:
            json.dump(values, handle)

    def run_hunter(
        self,
        *extra,
        range_="8G-16G",
        expect_success=True,
        netdev=None,
        netdev_stats_root=None,
        iperf_args="",
    ):
        command = [
            sys.executable,
            str(HUNTER),
            "--base-cmd",
            f"{sys.executable} {MOCK} -c mock -p 5201 --udp {iperf_args}",
            "--bitrate-range",
            range_,
            "--trial-gap",
            "0",
            "--search-time",
            "8",
            *extra,
        ]
        if netdev:
            command.extend(["--netdev", netdev])
        if netdev_stats_root:
            command.extend(["--netdev-stats-root", netdev_stats_root])
        environment = dict(os.environ)
        environment["MOCK_IPERF_SCENARIO"] = self.scenario_path
        environment["MOCK_IPERF_STATE"] = self.state_dir
        if netdev and netdev_stats_root:
            environment["MOCK_IPERF_NETDEV_STATS"] = os.path.join(
                netdev_stats_root, netdev, "statistics"
            )
        completed = subprocess.run(
            command,
            cwd=self.workdir,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=180,
        )
        output = completed.stdout.decode("utf-8", "replace")
        if expect_success:
            self.assertEqual(completed.returncode, 0, output)
        return completed.returncode, output

    def state(self):
        with open(os.path.join(self.workdir, "hunter.json")) as handle:
            return json.load(handle)

    def calls(self):
        path = os.path.join(self.state_dir, "calls.jsonl")
        with open(path) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_stable_threshold_converges_and_validates(self):
        self.scenario(threshold_bps=12e9)
        self.run_hunter("--granularity", "5")
        state = self.state()
        self.assertEqual(state["status"], "success")
        self.assertLessEqual(state["selected_rate"], 12e9)
        selected = [
            t for t in state["trials"] if t["number"] == state["selected_trial_number"]
        ][0]
        self.assertEqual(selected["phase"], "final-validation")
        self.assertEqual(selected["classification"], "pass")

    def test_trial_markers_enclose_iperf_execution(self):
        self.scenario(threshold_bps=9e9)
        self.run_hunter(range_="8G-9G")
        result = Path(self.workdir, "iperf-client-result.txt").read_text()
        markers = {
            label: float(timestamp)
            for label, timestamp in (
                line.split()
                for line in result.splitlines()
                if line.startswith(("BEGIN-TS-", "END-TS-"))
            )
        }
        calls = self.calls()
        trials = self.state()["trials"]
        self.assertEqual(len(calls), len(trials))
        for trial, call in zip(trials, calls):
            number = trial["number"]
            begin = markers[f"BEGIN-TS-{number}"]
            end = markers[f"END-TS-{number}"]
            self.assertLessEqual(begin, call["timestamp"])
            self.assertGreaterEqual(end, call["timestamp"])
            self.assertAlmostEqual(end - begin, trial["elapsed"], delta=0.001)

    def test_transient_timeout_is_retried_without_moving_bounds(self):
        self.scenario(
            threshold_bps=12e9,
            faults=[{"rate": 12e9, "occurrence": 1, "mode": "timeout"}],
        )
        self.run_hunter(
            "--search-time", "1", "--trial-timeout-grace", "0", "--granularity", "5"
        )
        state = self.state()
        self.assertEqual(state["status"], "success")
        reasons = [t["reason"] for t in state["trials"]]
        self.assertIn("timeout", reasons)
        same_rate = [t for t in state["trials"] if t["requested_rate"] == 12e9]
        self.assertGreaterEqual(len(same_rate), 2)
        self.assertEqual(same_rate[0]["classification"], "retry")
        self.assertEqual(same_rate[1]["classification"], "pass")

    def test_trial_timeout_includes_omit(self):
        self.scenario(threshold_bps=8e9, simulate_trial_duration=True)
        self.run_hunter(
            "--search-time", "1",
            "--final-time", "1",
            "--trial-timeout-grace", "0",
            "--no-warmup",
            "--max-retries", "0",
            "--max-rate", "8G",
            iperf_args="--omit 2",
        )
        state = self.state()
        self.assertEqual(state["selected_rate"], 8e9)
        for trial in state["trials"]:
            self.assertFalse(trial["timed_out"])
            self.assertEqual(trial["runtime"], 1)

    def test_missing_receiver_json_is_retried_and_never_reused(self):
        self.scenario(
            threshold_bps=12e9,
            faults=[{"rate": 12e9, "occurrence": 1, "mode": "missing_json"}],
        )
        self.run_hunter("--granularity", "5")
        state = self.state()
        broken = [t for t in state["trials"] if t["reason"] == "missing-statistics"]
        self.assertTrue(broken)
        self.assertIsNone(broken[0]["json_file"])
        self.assertIsNone(broken[0]["loss_percent"])
        later = [
            t
            for t in state["trials"]
            if t["requested_rate"] == broken[0]["requested_rate"]
            and t["number"] > broken[0]["number"]
        ]
        self.assertTrue(later)
        self.assertIsNotNone(later[0]["json_file"])

    def test_achieved_rate_out_of_tolerance_is_retried(self):
        self.scenario(
            threshold_bps=12e9,
            faults=[{"rate": 12e9, "occurrence": 1, "mode": "low_tx"}],
        )
        self.run_hunter("--granularity", "5")
        state = self.state()
        low = [t for t in state["trials"] if "achieved-rate-out-of-tolerance" in t["reason"]]
        self.assertTrue(low)
        self.assertEqual(low[0]["classification"], "retry")

    def test_false_positive_pass_is_pruned_when_lower_rate_fails(self):
        config = {
            "base_cmd": "true",
            "result_file": os.path.join(self.workdir, "unused.txt"),
            "state_file": os.path.join(self.workdir, "unused.json"),
            "max_retries": 0,
            "trial_gap": 0,
            "rate_tolerance": 5,
            "runtime_tolerance": 5,
            "max_loss_pct": 0,
            "search_time": 1,
            "final_time": 1,
            "warmup_enabled": False,
            "warmup_time": 1,
            "granularity": 1,
            "final_validation_passes": 1,
            "trial_timeout_grace": 5,
            "floor": 1,
            "ceiling": 2,
            "max_rate": 2,
        }
        import importlib.util

        spec = importlib.util.spec_from_file_location("iperf_hunter", HUNTER)
        hunter_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hunter_module)
        hunter = hunter_module.Hunter(config)
        hunter.passes = {8e9: {"rate": 8e9}, 10e9: {"rate": 10e9}}
        hunter.prune_above(9e9)
        self.assertIn(10e9, hunter.pruned)
        self.assertNotIn(10e9, hunter.passes)
        self.assertIn(8e9, hunter.passes)

    def test_failed_final_validation_steps_down_and_revalidates(self):
        self.scenario(
            threshold_by_runtime={"8": 12e9, "30": 10e9}, threshold_bps=12e9
        )
        self.run_hunter("--granularity", "10")
        state = self.state()
        self.assertEqual(state["status"], "success")
        self.assertLess(state["selected_rate"], 12e9)
        finals = [t for t in state["trials"] if t["phase"] == "final-validation"]
        self.assertTrue(any(t["classification"] == "fail" for t in finals))
        self.assertEqual(finals[-1]["classification"], "pass")

    def test_final_validation_attempts_floor_before_stopping(self):
        self.scenario(threshold_by_runtime={"30": 8e9}, threshold_bps=8.04e9)
        self.run_hunter(range_="8G-8.04G")
        finals = [call["rate"] for call in self.calls() if call["runtime"] == 30]
        self.assertEqual(finals, [8.04e9, 8e9])
        self.assertEqual(self.state()["selected_rate"], 8e9)

    def test_final_validation_aborts_when_floor_fails(self):
        self.scenario(threshold_by_runtime={"30": 7e9}, threshold_bps=8e9)
        code, _ = self.run_hunter("--max-rate", "8G", "--no-warmup", expect_success=False)
        self.assertNotEqual(code, 0)
        self.assertEqual(
            [(call["rate"], call["runtime"]) for call in self.calls()],
            [(8e9, 8), (8e9, 30)],
        )
        self.assertEqual(self.state()["status"], "aborted")
        self.assertIsNone(self.state()["selected_rate"])

    def test_repeated_total_receive_failure_at_floor_aborts(self):
        self.scenario(always_mode="zero_rx")
        code, output = self.run_hunter(expect_success=False)
        self.assertNotEqual(code, 0)
        state = self.state()
        self.assertEqual(state["status"], "aborted")
        self.assertIn("catastrophic", state["abort_reason"])
        self.assertIsNone(state["selected_rate"])
        for trial in state["trials"]:
            self.assertEqual(trial["reason"], "total-receive-failure")
            self.assertEqual(trial["packets"], 0)
            self.assertGreater(trial["queues"][0]["packets"], 0)

    def test_initial_upper_bound_pass_expands_search(self):
        self.scenario(threshold_bps=100e9)
        self.run_hunter("--max-rate", "40G", "--granularity", "20", range_="10G-20G")
        state = self.state()
        self.assertEqual(state["status"], "success")
        rates = {t["requested_rate"] for t in state["trials"]}
        self.assertIn(20e9, rates)
        self.assertIn(40e9, rates)
        self.assertEqual(state["selected_rate"], 40e9)
        phases = [(trial["phase"], trial["requested_rate"]) for trial in state["trials"]]
        self.assertEqual(phases[-4:], [
            ("search", 20e9), ("final-validation", 20e9),
            ("search", 40e9), ("final-validation", 40e9),
        ])

    def test_failed_initial_validation_returns_to_sniff_and_search(self):
        self.scenario(threshold_by_runtime={"30": 9e9}, threshold_bps=100e9)
        self.run_hunter(
            "--max-rate", "20G", "--no-warmup", "--sniff-runtime", "2",
            "--search-granularity", "10", range_="8G-10G",
        )
        trials = self.state()["trials"]
        self.assertEqual(
            [(trial["phase"], trial["requested_rate"], trial["classification"]) for trial in trials],
            [
                ("bootstrap", 8e9, "pass"),
                ("sniff", 10e9, "pass"),
                ("search", 10e9, "pass"),
                ("final-validation", 10e9, "fail"),
                ("sniff", 9e9, "pass"),
                ("search", 9e9, "pass"),
                ("final-validation", 9.5e9, "fail"),
                ("sniff", 8.55e9, "pass"),
                ("search", 8.55e9, "pass"),
                ("final-validation", 9.025e9, "fail"),
                ("sniff", 8.1225e9, "pass"),
                ("search", 8.1225e9, "pass"),
                ("final-validation", 8.57375e9, "pass"),
            ],
        )

    def test_failed_sniff_lowers_bound_without_running_search_at_that_rate(self):
        self.scenario(threshold_by_runtime={"2": 9e9}, threshold_bps=100e9)
        self.run_hunter(
            "--no-warmup", "--sniff-runtime", "2", "--search-granularity", "10",
            range_="8G-10G",
        )
        trials = self.state()["trials"]
        self.assertEqual(
            [(trial["phase"], trial["requested_rate"]) for trial in trials],
            [
                ("bootstrap", 8e9), ("sniff", 10e9), ("sniff", 8e9),
                ("search", 8e9), ("sniff", 9e9), ("search", 9e9),
                ("final-validation", 9.5e9),
            ],
        )

    def test_shared_runtime_and_diagnostic_repeat_preserve_selected_trial(self):
        self.scenario(
            threshold_bps=100e9,
            faults=[{"rate": 10e9, "occurrence": 4, "mode": "rc_error"}],
        )
        self.run_hunter(
            "--no-warmup", "--sniff-runtime", "2", "--search-runtime", "5",
            "--validation-runtime", "10", "--uniform-trial-runtime", "7",
            "--disable-upward-search", "--max-rate", "20G", "--repeat-final-validation",
            range_="8G-10G",
        )
        state = self.state()
        self.assertEqual(state["selected_rate"], 10e9)
        self.assertEqual(
            [(trial["phase"], trial["requested_runtime"]) for trial in state["trials"]],
            [
                ("bootstrap", 7), ("sniff", 2), ("search", 7),
                ("final-validation", 7), ("repeat-validation", 7),
            ],
        )
        self.assertEqual(state["trials"][-1]["classification"], "retry")
        self.assertEqual(state["selected_trial_number"], state["trials"][-2]["number"])

    def test_rate_tolerance_retry_exhaustion_follows_configured_action(self):
        self.scenario(
            threshold_bps=100e9, faults=[{"rate": 10e9, "mode": "low_tx"}],
        )
        code, _ = self.run_hunter(
            "--no-warmup", "--max-retries", "0", range_="8G-10G", expect_success=False,
        )
        self.assertNotEqual(code, 0)
        self.assertIn("retry limit reached", self.state()["abort_reason"])
        self.run_hunter(
            "--no-warmup", "--max-retries", "0", "--rate-tolerance-failure", "fail",
            range_="8G-10G",
        )
        self.assertLess(self.state()["selected_rate"], 10e9)

    def test_initial_upper_bound_is_capped_before_bisection(self):
        self.scenario(threshold_bps=9e9)
        self.run_hunter("--max-rate", "10G", "--no-warmup")
        rates = [call["rate"] for call in self.calls()]
        self.assertEqual(rates[:4], [8e9, 10e9, 8e9, 9e9])
        self.assertLessEqual(max(rates), 10e9)
        self.assertLessEqual(self.state()["selected_rate"], 9e9)
        self.assertGreaterEqual(self.state()["selected_rate"], 8.91e9)

    def test_passing_max_rate_caps_selected_rate(self):
        self.scenario(threshold_bps=16e9)
        self.run_hunter("--max-rate", "10G")
        self.assertLessEqual(max(call["rate"] for call in self.calls()), 10e9)
        self.assertEqual(self.state()["selected_rate"], 10e9)

    def test_queue_limit_is_a_ceiling_not_a_pass(self):
        # Loss never fails here; only the sender's queue wall stops the climb.
        self.scenario(
            threshold_bps=100e9,
            faults=[{"rate": 8e9, "mode": "queue_limit"}],
        )
        self.run_hunter("--max-rate", "32G", "--granularity", "20", range_="1G-8G")
        state = self.state()
        self.assertEqual(state["status"], "success")
        self.assertLess(state["selected_rate"], 8e9)
        walled = [t for t in state["trials"] if t["requested_rate"] == 8e9]
        self.assertTrue(walled)
        self.assertTrue(all(t["classification"] != "pass" for t in walled))
        self.assertTrue(all("queue-limited" in t["reason"] for t in walled))
        self.assertIn("queue_limit", state)
        self.assertEqual(state["queue_limit"]["tx_full_events"], 1234)
        # Never extended past the wall even though --hunter-max-rate allowed it.
        self.assertNotIn(16e9, {t["requested_rate"] for t in state["trials"]})
        self.assertIn("queue_limit_advice", state)

    def test_queue_limit_at_floor_aborts_with_generator_guidance(self):
        self.scenario(always_mode="queue_limit")
        code, _ = self.run_hunter(expect_success=False)
        self.assertNotEqual(code, 0)
        state = self.state()
        self.assertEqual(state["status"], "aborted")
        self.assertIn("queue-limited", state["abort_reason"])
        self.assertIn("--udp-fanout", state["abort_reason"])

    def test_netdev_probe_reads_sysfs_and_computes_delta(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("iperf_hunter", HUNTER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stats = os.path.join(self.workdir, "sys", "eth9", "statistics")
        os.makedirs(stats)
        for name, value in (("tx_packets", 100), ("tx_bytes", 1000), ("tx_dropped", 0)):
            with open(os.path.join(stats, name), "w") as handle:
                handle.write(str(value))
        probe = module.NetdevProbe("eth9", stats_root=os.path.join(self.workdir, "sys"))
        before = probe.snapshot()
        self.assertEqual(before["tx_packets"], 100)
        with open(os.path.join(stats, "tx_packets"), "w") as handle:
            handle.write("250")
        after = probe.snapshot()
        self.assertEqual(
            module.NetdevProbe.delta(before, after),
            {"tx_packets": 150, "tx_bytes": 0, "tx_dropped": 0},
        )
        missing = module.NetdevProbe(
            "missing", stats_root=os.path.join(self.workdir, "sys")
        )
        self.assertIsNone(missing.snapshot())

    def test_hunter_records_netdev_delta_end_to_end(self):
        stats = os.path.join(self.workdir, "sys", "eth9", "statistics")
        os.makedirs(stats)
        for name in ("tx_packets", "tx_bytes", "tx_dropped", "tx_errors"):
            with open(os.path.join(stats, name), "w") as handle:
                handle.write("0")
        self.scenario(threshold_bps=12e9)
        self.run_hunter(
            "--granularity", "50", range_="8G-16G",
            netdev="eth9", netdev_stats_root=os.path.join(self.workdir, "sys"),
        )
        state = self.state()
        self.assertEqual(state["status"], "success")
        netdev = [t for t in state["trials"] if t.get("netdev")]
        self.assertTrue(netdev)
        self.assertEqual(netdev[0]["netdev"]["interface"], "eth9")
        self.assertGreater(netdev[0]["netdev"]["stats"]["tx_packets"], 0)
        self.assertGreater(netdev[0]["netdev"]["wire_pps"], 0)

    def test_achieved_counters_are_recorded_from_json(self):
        self.scenario(threshold_bps=12e9)
        self.run_hunter("--granularity", "50")
        state = self.state()
        trial = [t for t in state["trials"] if t["classification"] == "pass"][0]
        self.assertIsNotNone(trial["tx_submissions"])
        self.assertEqual(trial["tx_full_events"], 0)
        self.assertGreater(trial["achieved_tx_pps"], 0)

    def test_minimal_invocation_needs_no_new_parameters(self):
        self.scenario(threshold_bps=12e9)
        command = [
            sys.executable,
            str(HUNTER),
            "--base-cmd",
            f"{sys.executable} {MOCK} -c mock -p 5201 --udp",
            "--bitrate-range",
            "8G-16G",
        ]
        environment = dict(os.environ)
        environment["MOCK_IPERF_SCENARIO"] = self.scenario_path
        environment["MOCK_IPERF_STATE"] = self.state_dir
        completed = subprocess.run(
            command,
            cwd=self.workdir,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=180,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout.decode())
        self.assertEqual(self.state()["status"], "success")

    def test_interval_rates_keep_precision_across_streams(self):
        render_intervals = runpy.run_path(str(HUNTER))["render_intervals"]
        rates = [0, 987.625, 1_234_567_890]
        streams = [
            {"start": 0, "end": 1, "socket": i, "bits_per_second": rate}
            for i, rate in enumerate(rates, start=1)
        ]
        table = render_intervals({"intervals": [{"streams": streams}]})
        rows = table.splitlines()[1:]
        self.assertEqual(len(rows), len(rates))
        for row, rate in zip(rows, rates):
            value, unit = row.split()[-2:]
            self.assertEqual(unit, "Kbits/sec")
            self.assertEqual(float(value), rate / 1000)

    def test_post_process_preserves_selected_trial_rate(self):
        toolbox = toolbox_python_path()
        if not toolbox:
            self.skipTest("toolbox/CDMMetrics not available")
        self.scenario(threshold_bps=1_234_567_890)
        self.run_hunter("--granularity", "20", range_="1234567890-1.3G")
        selected = self.state()["selected_trial_number"]
        environment = dict(os.environ)
        environment["PYTHONPATH"] = toolbox
        completed = subprocess.run(
            [sys.executable, str(POST_PROCESS)],
            cwd=self.workdir,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        output = completed.stdout.decode("utf-8", "replace")
        self.assertEqual(completed.returncode, 0, output)
        self.assertIn(f"Selected hunter-validated trial {selected}", output)
        postprocess = Path(self.workdir, "postprocess")
        with (postprocess / "post-process-data.json").open() as handle:
            data = json.load(handle)
        self.assertEqual(data["primary-period"], "measurement")

        trial = json.loads(Path(self.workdir, f"iperf-trial-{selected}.json").read_text())
        expected_gbps = trial["intervals"][0]["streams"][0]["bits_per_second"] / 1e9
        with lzma.open(postprocess / "metric-data-0.json.xz", "rt") as handle:
            tx_idx = next(m["idx"] for m in json.load(handle) if m["desc"]["type"] == "tx-Gbps")
        with lzma.open(postprocess / "metric-data-0.csv.xz", "rt") as handle:
            tx_samples = [
                float(value) for idx, _, _, value in csv.reader(handle) if int(idx) == tx_idx
            ]
        self.assertTrue(tx_samples)
        for sample in tx_samples:
            self.assertEqual(sample, expected_gbps)

    def test_post_process_fails_when_hunter_aborted(self):
        toolbox = toolbox_python_path()
        if not toolbox:
            self.skipTest("toolbox/CDMMetrics not available")
        self.scenario(always_mode="zero_rx")
        self.run_hunter("--no-warmup", "--max-retries", "0", expect_success=False)
        self.assertEqual(len(self.state()["trials"]), 1)
        environment = dict(os.environ)
        environment["PYTHONPATH"] = toolbox
        completed = subprocess.run(
            [sys.executable, str(POST_PROCESS)],
            cwd=self.workdir,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        output = completed.stdout.decode("utf-8", "replace")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("HUNT-STATUS: aborted", output)


if __name__ == "__main__":
    unittest.main()
