"""UDP fan-out and split GSO/GRO parameter plumbing.

These cover the shell layer: the values Rickshaw/CRI hand to the scripts, the
validation that rejects combinations iperf3 itself refuses, and the exact
iperf3 command line each role ends up with.
"""

import json
from pathlib import Path
import re
import tempfile
import unittest

from support import REPO_ROOT, run_client, run_server, wait_for_server_log


def client_arguments(*extra):
    return ["--remotehost", "127.0.0.1", *extra]


class Harness(unittest.TestCase):
    prefix = "iperf-tests-"

    def temporary_directory(self):
        directory = tempfile.TemporaryDirectory(prefix=self.prefix)
        self.addCleanup(directory.cleanup)
        return directory.name


class FanoutClientTests(Harness):
    def run_ok(self, *extra):
        result, output, log_path = run_client(
            self.temporary_directory(), client_arguments(*extra)
        )
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("TEST exit_error:", output)
        return log_path.read_text(encoding="utf-8").splitlines()

    def run_fail(self, *extra, expected):
        result, output, _ = run_client(self.temporary_directory(), client_arguments(*extra))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, output)
        return output

    def test_fanout_passes_flag(self):
        arguments = self.run_ok("--protocol", "udp", "--udp-fanout", "4")
        self.assertIn("--udp-fanout", arguments)
        self.assertEqual(arguments[arguments.index("--udp-fanout") + 1], "4")

    def test_fanout_with_affinity_passes_both(self):
        arguments = self.run_ok(
            "--protocol", "udp",
            "--udp-fanout", "2",
            "--fanout-affinity", "192,193",
        )
        self.assertIn("192,193", arguments)

    def test_fanout_requires_udp(self):
        self.run_fail(
            "--protocol", "tcp", "--udp-fanout", "4",
            expected="udp-fanout requires protocol=udp",
        )

    def test_fanout_rejects_nthreads(self):
        self.run_fail(
            "--protocol", "udp", "--udp-fanout", "4", "--nthreads", "2",
            expected="udp-fanout is incompatible with nthreads>1",
        )

    def test_fanout_rejects_zero(self):
        self.run_fail(
            "--protocol", "udp", "--udp-fanout", "0",
            expected="expected a positive integer",
        )

    def test_fanout_rejects_non_numeric(self):
        self.run_fail(
            "--protocol", "udp", "--udp-fanout", "four",
            expected="expected a positive integer",
        )

    def test_affinity_requires_fanout(self):
        self.run_fail(
            "--protocol", "udp", "--fanout-affinity", "192,193",
            expected="fanout-affinity requires udp-fanout",
        )

    def test_affinity_count_must_match_fanout(self):
        self.run_fail(
            "--protocol", "udp", "--udp-fanout", "4", "--fanout-affinity", "192,193",
            expected="fanout-affinity lists 2 CPUs but udp-fanout is 4",
        )

    def test_client_ignores_rx_affinity(self):
        arguments = self.run_ok("--protocol", "udp", "--rx-affinity", "192")
        self.assertNotIn("--rx-affinity", arguments)


class OffloadClientTests(Harness):
    def run_ok(self, *extra):
        result, output, log_path = run_client(
            self.temporary_directory(), client_arguments(*extra)
        )
        self.assertEqual(result.returncode, 0, output)
        return log_path.read_text(encoding="utf-8").splitlines()

    def run_fail(self, *extra, expected, version_supports_gsro=True):
        result, output, _ = run_client(
            self.temporary_directory(),
            client_arguments(*extra),
            version_supports_gsro=version_supports_gsro,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, output)

    def test_gso_passes_flag_only(self):
        arguments = self.run_ok("--protocol", "udp", "--gso", "true")
        self.assertIn("--gso", arguments)
        self.assertNotIn("--gro", arguments)

    def test_gro_passes_flag_only(self):
        arguments = self.run_ok("--protocol", "udp", "--gro", "true")
        self.assertIn("--gro", arguments)
        self.assertNotIn("--gso", arguments)

    def test_false_means_no_flag(self):
        arguments = self.run_ok("--protocol", "udp", "--gso", "false", "--gro", "false")
        self.assertNotIn("--gso", arguments)
        self.assertNotIn("--gro", arguments)

    def test_offload_requires_udp(self):
        self.run_fail(
            "--protocol", "tcp", "--gso", "true",
            expected="gso/gro require protocol=udp",
        )

    def test_offload_rejects_non_boolean(self):
        self.run_fail(
            "--protocol", "udp", "--gro", "yes",
            expected="invalid gro value 'yes': expected true or false",
        )

    def test_offload_checks_iperf_build(self):
        self.run_fail(
            "--protocol", "udp", "--gso", "true",
            expected="iperf3 does not advertise GSO/GRO support",
            version_supports_gsro=False,
        )


class FanoutServerTests(Harness):
    def run_ok(self, *extra):
        result, output, log_path = run_server(self.temporary_directory(), list(extra))
        self.assertEqual(result.returncode, 0, output)
        wait_for_server_log(log_path)
        return output, log_path.read_text(encoding="utf-8").splitlines()

    def test_rx_affinity_and_gro_reach_iperf3(self):
        _, arguments = self.run_ok("--protocol", "udp", "--rx-affinity", "192", "--gro", "true")
        self.assertEqual(arguments[arguments.index("--rx-affinity") + 1], "192")
        self.assertIn("--gro", arguments)

    def test_server_ignores_gso(self):
        output, arguments = self.run_ok("--protocol", "udp", "--gso", "true")
        self.assertIn("server ignores it", output)
        self.assertNotIn("--gso", arguments)

    def test_server_accepts_and_ignores_window_options(self):
        _, arguments = self.run_ok("--warmup", "2", "--cooldown", "1")
        self.assertNotIn("--warmup", arguments)
        self.assertNotIn("--cooldown", arguments)

    def test_server_rejects_bad_gro(self):
        result, output, _ = run_server(
            self.temporary_directory(), ["--protocol", "udp", "--gro", "maybe"]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid gro value 'maybe'", output)

    def test_server_rejects_bad_rx_affinity(self):
        result, output, _ = run_server(
            self.temporary_directory(), ["--protocol", "udp", "--rx-affinity", "cpu1"]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid rx-affinity value 'cpu1'", output)


class MultiplexValidationTests(Harness):
    def setUp(self):
        config = json.loads((REPO_ROOT / "multiplex.json").read_text(encoding="utf-8"))
        self.validations = config["validations"]

    def test_fanout_affinity_accepts_cpu_lists(self):
        pattern = self.validations["fanout-affinity"]["vals"]
        for value in ("192", "0,1", "192,193,194,195", "192-195", "192,196-199"):
            with self.subTest(value=value):
                self.assertIsNotNone(re.fullmatch(pattern, value))

    def test_fanout_affinity_rejects_bad_lists(self):
        pattern = self.validations["fanout-affinity"]["vals"]
        for value in ("", ",", "1,,2", "1-", "-1", "a", "1,", "1 2"):
            with self.subTest(value=value):
                self.assertIsNone(re.fullmatch(pattern, value))

    def test_new_parameters_are_typed(self):
        self.assertIn("udp-fanout", self.validations["positive_integer"]["args"])
        self.assertIn("rx-affinity", self.validations["positive_integer"]["args"])
        for argument in ("warmup", "cooldown"):
            self.assertIn(argument, self.validations["nonnegative_integer"]["args"])
        self.assertEqual(set(self.validations["offload"]["args"]), {"gso", "gro"})
        for value in ("true", "false"):
            self.assertIsNotNone(re.fullmatch(self.validations["offload"]["vals"], value))
        for value in ("True", "1", "yes"):
            self.assertIsNone(re.fullmatch(self.validations["offload"]["vals"], value))


if __name__ == "__main__":
    unittest.main()
