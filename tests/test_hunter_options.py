"""Exercise the Crucible-facing hunter controls in the shell entry points."""

from pathlib import Path
import subprocess
import tempfile
import unittest

from support import REPO_ROOT, run_client


class HunterOptionTests(unittest.TestCase):
    def test_client_forwards_trafficgen_style_options(self):
        values = {
            "--sniff-runtime": "3",
            "--search-runtime": "8",
            "--validation-runtime": "21",
            "--uniform-trial-runtime": "0",
            "--warmup-trial-runtime": "6",
            "--search-granularity": "0.2",
            "--max-retries": "0",
            "--trial-gap": "0.25",
            "--min-rate": "2G",
            "--max-rate": "8G",
            "--rate-tolerance": "3",
            "--runtime-tolerance": "2",
            "--rate-tolerance-failure": "fail",
        }
        args = [argument for option in values.items() for argument in option]
        with tempfile.TemporaryDirectory() as directory:
            result, output, log = run_client(directory, [
                "--protocol", "udp", "--remotehost", "127.0.0.1", "--bitrate-range", "1G-4G",
                "--warmup-trial", "OFF", "--disable-upward-search", "ON",
                "--repeat-final-validation", "ON", *args,
            ])
            self.assertEqual(result.returncode, 0, output)
            forwarded = log.read_text(encoding="utf-8").splitlines()
        for option, value in values.items():
            with self.subTest(option=option):
                self.assertEqual(forwarded[forwarded.index(option) + 1], value)
        self.assertIn("--no-warmup", forwarded)
        self.assertIn("--disable-upward-search", forwarded)
        self.assertIn("--repeat-final-validation", forwarded)

    def test_runtime_hook_allows_hunt_to_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "iperf-base"
            base.write_text("iperf_get_passthru_time() { return 1; }\n", encoding="utf-8")
            runtime = Path(directory) / "iperf-get-runtime"
            source = (REPO_ROOT / "iperf-get-runtime").read_text(encoding="utf-8")
            runtime.write_text(source.replace(". /usr/bin/iperf-base", f". {base}"), encoding="utf-8")
            for args, expected in (
                (["--time", "25"], "50"),
                (["--sniff-runtime", "3", "--bitrate-range", "500M-1G", "--time", "25"], "-1"),
            ):
                with self.subTest(args=args):
                    result = subprocess.run(
                        ["bash", str(runtime), *args], check=True, capture_output=True, text=True,
                    )
                    self.assertEqual(result.stdout.strip(), expected)
