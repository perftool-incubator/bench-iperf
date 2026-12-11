"""Warm-up and cool-down parameter validation at the shell entry point."""

import tempfile
import unittest

from support import run_client


class WindowParameterTests(unittest.TestCase):
    def run_client(self, *extra, passthru_time=None):
        temporary = tempfile.TemporaryDirectory(prefix="iperf-windows-")
        self.addCleanup(temporary.cleanup)
        return run_client(
            temporary.name,
            ["--remotehost", "127.0.0.1", *extra],
            passthru_time=passthru_time,
        )

    def run_client_with_real_passthru_parser(self, *extra):
        temporary = tempfile.TemporaryDirectory(prefix="iperf-windows-")
        self.addCleanup(temporary.cleanup)
        return run_client(
            temporary.name,
            ["--remotehost", "127.0.0.1", *extra],
            use_real_passthru_parser=True,
        )

    def test_valid_windows_are_not_forwarded_to_iperf3(self):
        result, output, log_path = self.run_client(
            "--time", "5", "--warmup", "2", "--cooldown", "1"
        )
        self.assertEqual(result.returncode, 0, output)
        arguments = log_path.read_text(encoding="utf-8").splitlines()
        self.assertNotIn("--warmup", arguments)
        self.assertNotIn("--cooldown", arguments)

    def test_window_sum_must_be_less_than_time(self):
        result, output, _ = self.run_client(
            "--time", "5", "--warmup", "3", "--cooldown", "3"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "warmup (3s) plus cooldown (3s) must be less than time (5s)", output
        )

    def test_window_arithmetic_uses_base_ten(self):
        result, output, _ = self.run_client(
            "--time", "10", "--warmup", "09", "--cooldown", "9"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "warmup (9s) plus cooldown (9s) must be less than time (10s)", output
        )

    def test_windows_cannot_be_combined_with_omit(self):
        result, output, _ = self.run_client(
            "--time", "5", "--warmup", "1", "--cooldown", "1", "--omit", "1"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("omit cannot be combined with warmup or cooldown", output)

    def test_windows_cannot_be_combined_with_passthru_omit(self):
        for passthru in ("--omit,2", "--omit=2", "-O2", "-O 2"):
            with self.subTest(passthru=passthru):
                result, output, log_path = self.run_client(
                    "--time", "5", "--passthru", passthru,
                    "--warmup", "1", "--cooldown", "1"
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("omit cannot be combined with warmup or cooldown", output)
                self.assertFalse(log_path.exists(), "iperf3 should not be invoked")

    def test_ambiguous_passthru_options_are_rejected_with_windows(self):
        for passthru in ("-NO2", "--time=20,-Nt,5", "--om=2", "--om,2", "--ti=5", "--ti,5"):
            with self.subTest(passthru=passthru):
                result, output, log_path = self.run_client_with_real_passthru_parser(
                    "--time", "10",
                    "--passthru", passthru,
                    "--warmup", "1",
                    "--cooldown", "1",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "short-option clusters and long-option abbreviations that may set time or omit are unsupported",
                    output,
                )
                self.assertFalse(log_path.exists(), "iperf3 should not be invoked")

    def test_inline_short_time_passthru_is_not_rejected_as_ambiguous(self):
        result, output, log_path = self.run_client_with_real_passthru_parser(
            "--time", "10",
            "--passthru", "-t5",
            "--warmup", "4",
            "--cooldown", "2",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "warmup (4s) plus cooldown (2s) must be less than time (5s)", output
        )
        self.assertFalse(log_path.exists(), "iperf3 should not be invoked")

    def test_zero_windows_remain_compatible_with_omit(self):
        result, output, log_path = self.run_client("--time", "5", "--omit", "2")
        self.assertEqual(result.returncode, 0, output)
        arguments = log_path.read_text(encoding="utf-8").splitlines()
        self.assertIn("--omit", arguments)

    def test_passthru_time_defines_the_effective_duration(self):
        result, output, _ = self.run_client(
            "--time", "10",
            "--passthru", "--time,6",
            "--warmup", "3",
            "--cooldown", "3",
            passthru_time="5",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "warmup (3s) plus cooldown (3s) must be less than time (5s)", output
        )

    def test_zero_padded_passthru_time_is_accepted(self):
        result, output, log_path = self.run_client_with_real_passthru_parser(
            "--time", "10", "--passthru", "--time,08"
        )
        self.assertEqual(result.returncode, 0, output)
        arguments = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(arguments[arguments.index("--time") + 1], "08")

    def test_zero_padded_passthru_time_defines_window_validation(self):
        result, output, log_path = self.run_client_with_real_passthru_parser(
            "--time", "10",
            "--passthru", "--time,08",
            "--warmup", "7",
            "--cooldown", "1",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "warmup (7s) plus cooldown (1s) must be less than time (8s)", output
        )
        self.assertFalse(log_path.exists(), "iperf3 should not be invoked")

    def test_hunter_windows_must_fit_every_enabled_trial_runtime(self):
        cases = (
            (
                "search trial runtime (8s; 7.6s minimum",
                ("--search-runtime", "8", "--validation-runtime", "30", "--warmup-trial", "OFF"),
            ),
            (
                "hunter warmup trial runtime (8s; 7.6s minimum",
                ("--search-runtime", "60", "--validation-runtime", "60", "--warmup-trial-runtime", "8"),
            ),
            (
                "sniff trial runtime (8s; 7.6s minimum",
                ("--sniff-runtime", "8", "--search-runtime", "60", "--validation-runtime", "60", "--warmup-trial", "OFF"),
            ),
            (
                "final-validation trial runtime (30s; 28.5s minimum",
                ("--search-runtime", "60", "--validation-runtime", "30", "--warmup-trial", "OFF"),
            ),
        )
        for expected, options in cases:
            with self.subTest(expected=expected):
                result, output, log_path = self.run_client(
                    "--time", "30",
                    "--bitrate-range", "100M-200M",
                    "--warmup", "28",
                    "--cooldown", "1",
                    *options,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, output)
                self.assertFalse(log_path.exists(), "hunter should not be invoked")

    def test_hunter_windows_that_fit_tolerance_adjusted_runtime_launch(self):
        result, output, log_path = self.run_client(
            "--time", "30",
            "--bitrate-range", "100M-200M",
            "--search-runtime", "8",
            "--validation-runtime", "30",
            "--warmup-trial", "OFF",
            "--warmup", "7",
        )
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("--bitrate-range", log_path.read_text(encoding="utf-8"))

    def test_hunter_default_validation_runtime_is_not_nominal_time(self):
        result, output, log_path = self.run_client(
            "--time", "10",
            "--bitrate-range", "100M-200M",
            "--search-runtime", "20",
            "--warmup-trial", "OFF",
            "--warmup", "9",
            "--cooldown", "1",
        )
        self.assertEqual(result.returncode, 0, output)
        arguments = log_path.read_text(encoding="utf-8").splitlines()
        self.assertNotIn("--validation-runtime", arguments)

    def test_uniform_hunter_runtime_takes_precedence_over_validation_runtime(self):
        result, output, log_path = self.run_client(
            "--time", "10",
            "--bitrate-range", "100M-200M",
            "--search-runtime", "20",
            "--validation-runtime", "20",
            "--uniform-trial-runtime", "30",
            "--warmup-trial", "OFF",
            "--warmup", "9",
            "--cooldown", "1",
        )
        self.assertEqual(result.returncode, 0, output)
        arguments = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(arguments[arguments.index("--validation-runtime") + 1], "20")
        self.assertEqual(arguments[arguments.index("--uniform-trial-runtime") + 1], "30")
