#!/usr/bin/env python3
"""Acceptance tests for the issue #74 drop-hunter state machine.

Run with:  python3 -m unittest discover -s unit-test -p test_hunter.py -v
"""

import json
import os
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

    def run_hunter(self, *extra, range_="8G-16G", expect_success=True):
        command = [
            sys.executable,
            str(HUNTER),
            "--base-cmd",
            f"{sys.executable} {MOCK} -c mock -p 5201 --udp",
            "--bitrate-range",
            range_,
            "--trial-gap",
            "0",
            "--search-time",
            "8",
            *extra,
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

    def test_repeated_total_receive_failure_at_floor_aborts(self):
        self.scenario(always_mode="zero_rx")
        code, output = self.run_hunter(expect_success=False)
        self.assertNotEqual(code, 0)
        state = self.state()
        self.assertEqual(state["status"], "aborted")
        self.assertIn("catastrophic", state["abort_reason"])
        self.assertIsNone(state["selected_rate"])

    def test_initial_upper_bound_pass_expands_search(self):
        self.scenario(threshold_bps=100e9)
        self.run_hunter("--max-rate", "40G", "--granularity", "20", range_="10G-20G")
        state = self.state()
        self.assertEqual(state["status"], "success")
        rates = {t["requested_rate"] for t in state["trials"]}
        self.assertIn(20e9, rates)
        self.assertIn(40e9, rates)
        self.assertEqual(state["selected_rate"], 40e9)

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

    def test_post_process_selects_hunter_trial(self):
        toolbox = toolbox_python_path()
        if not toolbox:
            self.skipTest("toolbox/CDMMetrics not available")
        self.scenario(threshold_bps=9e9)
        self.run_hunter("--granularity", "20", range_="8G-10G")
        state = self.state()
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
        self.assertIn(
            f"Selected hunter-validated trial {state['selected_trial_number']}", output
        )
        with open(os.path.join(self.workdir, "postprocess", "post-process-data.json")) as handle:
            data = json.load(handle)
        self.assertEqual(data["primary-period"], "measurement")

    def test_post_process_fails_when_hunter_aborted(self):
        toolbox = toolbox_python_path()
        if not toolbox:
            self.skipTest("toolbox/CDMMetrics not available")
        self.scenario(always_mode="zero_rx")
        self.run_hunter(expect_success=False)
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
