import importlib.util
import json
import lzma
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import support
from support import REPO_ROOT, run_client, run_server, wait_for_server_log

VALIDATOR_PATH = REPO_ROOT / "iperf-validate-gsro.py"


def load_validator():
    spec = importlib.util.spec_from_file_location("iperf_validate_gsro", VALIDATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GsroPrevalidationTests(unittest.TestCase):
    def setUp(self):
        self.validator = load_validator()

    def parameter(self, role="client", **overrides):
        parameter = {"arg": "gsro", "val": "true", "role": role}
        parameter.update(overrides)
        return parameter

    def test_valid_client_udp_parameter_passes(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client"},
                self.parameter(role="client"),
            ]
        )
        self.assertEqual(errors, [])

    def test_other_benchmark_protocol_is_ignored(self):
        errors, _ = self.validator.validate_parameters(
            [
                {
                    "arg": "protocol",
                    "val": "tcp",
                    "role": "client",
                    "benchmark": "uperf",
                    "id": "1",
                },
                {
                    "arg": "protocol",
                    "val": "udp",
                    "role": "client",
                    "benchmark": "iperf",
                    "id": "1",
                },
                self.parameter(benchmark="iperf", id="1"),
            ]
        )
        self.assertEqual(errors, [])

    def test_same_benchmark_protocol_is_still_validated(self):
        errors, _ = self.validator.validate_parameters(
            [
                {
                    "arg": "protocol",
                    "val": "tcp",
                    "role": "client",
                    "benchmark": "iperf",
                    "id": "1",
                },
                self.parameter(benchmark="iperf", id="1"),
            ]
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("gsro=true requires protocol=udp", errors[0])

    def test_id_scoped_protocol_is_used(self):
        parameters = [
            {"arg": "protocol", "val": "udp", "role": "client", "id": "1"},
            {"arg": "protocol", "val": "tcp", "role": "client", "id": "2"},
        ]

        for gsro_id, expected_errors in (("1", 0), ("2", 1)):
            with self.subTest(gsro_id=gsro_id):
                errors, _ = self.validator.validate_parameters(
                    [*parameters, self.parameter(id=gsro_id)]
                )
                self.assertEqual(len(errors), expected_errors)

    def test_global_gsro_requires_udp_for_every_client(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client", "id": "2"},
                self.parameter(),
            ],
            {"1", "2"},
        )
        self.assertEqual(len(errors), 1)

    def test_global_gsro_fails_closed_without_client_ids(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client", "id": "2"},
                self.parameter(),
            ]
        )
        self.assertEqual(len(errors), 1)

        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client"},
                {"arg": "protocol", "val": "tcp", "role": "client", "id": "2"},
                self.parameter(),
            ]
        )
        self.assertEqual(len(errors), 1)

    def test_global_udp_rejects_one_non_udp_client(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client"},
                {"arg": "protocol", "val": "tcp", "role": "client", "id": "2"},
                self.parameter(),
            ],
            {"1", "2"},
        )
        self.assertEqual(len(errors), 1)

    def test_plus_joined_id_scopes_overlap_on_any_member(self):
        errors, _ = self.validator.validate_parameters(
            [
                {
                    "arg": "protocol",
                    "val": "udp",
                    "role": "client",
                    "id": "1+3",
                },
                {
                    "arg": "protocol",
                    "val": "udp",
                    "role": "client",
                    "id": "2+4",
                },
                self.parameter(id="1+2"),
            ]
        )
        self.assertEqual(errors, [])

    def test_absent_id_applies_to_all_engine_ids(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "client"},
                self.parameter(),
            ],
            {"1", "2"},
        )
        self.assertEqual(errors, [])

        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "tcp", "role": "client"},
                self.parameter(id="2"),
            ]
        )
        self.assertEqual(len(errors), 1)

    def test_validate_run_expands_bench_ids(self):
        run = {
            "bench-ids": "uperf:9,iperf:1-2",
            "iterations": [
                {
                    "params": [
                        {"arg": "protocol", "val": "udp", "role": "client", "id": "2"},
                        self.parameter(),
                    ]
                }
            ],
        }
        errors, _ = self.validator.validate_run(run)
        self.assertEqual(len(errors), 1)

    def test_saved_config_shape_uses_val_with_uuid_and_benchmark(self):
        run = {
            "bench-ids": "iperf:1",
            "iterations": [
                {
                    "iteration-uuid": "A3ED9C84-C7FB-11F1-85FF-52540047B6DB",
                    "params": [
                        {
                            "arg": "protocol",
                            "benchmark": "iperf",
                            "param-uuid": "0A1B2C3D-C7FB-11F1-85FF-52540047B6DB",
                            "role": "client",
                            "val": "udp",
                        },
                        {
                            "arg": "gsro",
                            "benchmark": "iperf",
                            "param-uuid": "1A2B3C4D-C7FB-11F1-85FF-52540047B6DB",
                            "role": "client",
                            "val": "true",
                        },
                    ],
                }
            ],
        }
        errors, _ = self.validator.validate_run(run)
        self.assertEqual(errors, [])

    def test_endpoint_client_ids_skip_server_engine_ids(self):
        run = {
            "bench-ids": "iperf:1-2",
            "endpoints": [
                {
                    "type": "remotehosts",
                    "engine-userenvs": {"client": {"1": "alma9"}},
                },
                {
                    "type": "remotehosts",
                    "engine-userenvs": {"server": {"2": "alma9"}},
                },
            ],
            "iterations": [
                {
                    "params": [
                        {"arg": "protocol", "val": "udp", "role": "client", "id": "1"},
                        self.parameter(),
                    ]
                }
            ],
        }
        self.assertEqual(self.validator.iperf_client_ids(run), {"1"})
        errors, _ = self.validator.validate_run(run)
        self.assertEqual(errors, [])

    def test_endpoint_client_ids_support_remotes_and_pods_shapes(self):
        remotes = [
            {
                "remotes": [
                    {"engines": [{"role": "client", "ids": [1, 3]}]},
                    {"engines": [{"role": "server", "ids": [2]}]},
                ]
            }
        ]
        pods = [
            {
                "pods": [
                    {"engines": [{"role": "client", "ids": "1+4"}]},
                    {"engines": [{"role": "server", "ids": "2"}]},
                ]
            }
        ]
        self.assertEqual(self.validator.endpoint_client_ids(remotes), {"1", "3"})
        self.assertEqual(self.validator.endpoint_client_ids(pods), {"1", "4"})
        self.assertEqual(self.validator.endpoint_client_ids(None), set())

    def test_endpoint_client_ids_fall_back_to_bench_ids(self):
        run = {"bench-ids": "iperf:1-2", "endpoints": []}
        self.assertEqual(self.validator.iperf_client_ids(run), {"1", "2"})

    def test_missing_run_config_skips_validation_with_warning(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-missing-") as temporary:
            result = subprocess.run(
                [sys.executable, str(VALIDATOR_PATH)],
                cwd=temporary,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("WARNING: no rickshaw run configuration found", result.stderr)

    def test_unreadable_run_config_still_fails(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-corrupt-") as temporary:
            base = Path(temporary)
            config_directory = base / "config"
            config_directory.mkdir()
            (config_directory / "rickshaw-run.json").write_text(
                "{not json", encoding="utf-8"
            )
            result = subprocess.run(
                [sys.executable, str(VALIDATOR_PATH)],
                cwd=base,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("could not read", result.stderr)

    def test_false_does_not_require_udp(self):
        errors, _ = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "tcp", "role": "client"},
                self.parameter(val="false"),
            ]
        )
        self.assertEqual(errors, [])

    def test_rejects_tcp_missing_udp_invalid_boolean_and_server_role(self):
        cases = {
            "tcp": [
                {"arg": "protocol", "val": "tcp", "role": "client"},
                self.parameter(),
            ],
            "missing-udp": [self.parameter()],
            "invalid-boolean": [
                {"arg": "protocol", "val": "udp", "role": "client"},
                self.parameter(val="yes"),
            ],
            "missing-value": [
                {"arg": "protocol", "val": "udp", "role": "client"},
                {"arg": "gsro", "role": "client"},
            ],
            "server-role": [self.parameter(role="server")],
        }
        for name, parameters in cases.items():
            with self.subTest(name=name):
                errors, _ = self.validator.validate_parameters(parameters)
                self.assertTrue(errors)

    def test_role_all_passes_and_logs_client_negotiation(self):
        errors, messages = self.validator.validate_parameters(
            [
                {"arg": "protocol", "val": "udp", "role": "all"},
                self.parameter(role="all"),
            ]
        )
        self.assertEqual(errors, [])
        self.assertEqual(len(messages), 1)
        self.assertIn("server ignores", messages[0])
        self.assertIn("control connection", messages[0])

    def test_all_iterations_are_validated(self):
        run = {
            "iterations": [
                {"params": [{"arg": "protocol", "val": "udp"}, self.parameter()]},
                {"params": [{"arg": "protocol", "val": "tcp"}, self.parameter()]},
            ]
        }
        errors, _ = self.validator.validate_run(run)
        self.assertEqual(len(errors), 1)
        self.assertIn("iteration 2", errors[0])

    def test_script_reads_run_config_from_rickshaw_run_directory(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-config-") as temporary:
            base = Path(temporary)
            config_directory = base / "config"
            run_directory = base / "run"
            config_directory.mkdir()
            run_directory.mkdir()
            with lzma.open(
                config_directory / "rickshaw-run.json.xz",
                mode="wt",
                encoding="utf-8",
            ) as config_file:
                json.dump(
                    {
                        "iterations": [
                            {
                                "params": [
                                    {"arg": "protocol", "val": "udp", "role": "client"},
                                    {"arg": "gsro", "val": "true", "role": "all"},
                                ]
                            }
                        ]
                },
                config_file,
            )
            result = subprocess.run(
                [sys.executable, str(VALIDATOR_PATH)],
                cwd=run_directory,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("server ignores", result.stdout)

            result = subprocess.run(
                [sys.executable, str(VALIDATOR_PATH)],
                cwd=base,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("server ignores", result.stdout)

            result = subprocess.run(
                [
                    sys.executable,
                    str(VALIDATOR_PATH),
                    "--run-dir",
                    str(run_directory),
                    "--protocol=tcp",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("server ignores", result.stdout)

    def test_validator_is_registered_and_executable(self):
        config = json.loads((REPO_ROOT / "rickshaw.json").read_text(encoding="utf-8"))
        self.assertEqual(
            config["controller"]["pre-script"],
            "%bench-dir%/iperf-validate-gsro.py --run-dir %run-dir%",
        )
        self.assertTrue(os.access(VALIDATOR_PATH, os.X_OK))

    def test_multiplex_accepts_only_boolean_values(self):
        config = json.loads((REPO_ROOT / "multiplex.json").read_text(encoding="utf-8"))
        pattern = config["validations"]["gsro"]["vals"]
        self.assertTrue(re.fullmatch(pattern, "true"))
        self.assertTrue(re.fullmatch(pattern, "false"))
        for value in ("True", "FALSE", "1", "yes"):
            with self.subTest(value=value):
                self.assertIsNone(re.fullmatch(pattern, value))


class GsroClientScriptTests(unittest.TestCase):
    def test_udp_true_emits_gsro(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-client-") as temporary:
            result, output, log_path = run_client(
                temporary,
                ["--protocol", "udp", "--gsro", "true", "--remotehost", "127.0.0.1"],
            )
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn("TEST exit_error:", output)
            arguments = log_path.read_text(encoding="utf-8").splitlines()
            self.assertIn("--udp", arguments)
            self.assertIn("--gsro", arguments)

    def test_udp_false_omits_gsro(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-client-") as temporary:
            result, output, log_path = run_client(
                temporary,
                ["--protocol", "udp", "--gsro", "false", "--remotehost", "127.0.0.1"],
            )
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn("TEST exit_error:", output)
            arguments = log_path.read_text(encoding="utf-8").splitlines()
            self.assertIn("--udp", arguments)
            self.assertNotIn("--gsro", arguments)

    def test_rejects_tcp_missing_udp_invalid_boolean_and_old_iperf(self):
        cases = {
            "tcp": (
                ["--protocol", "tcp", "--gsro", "true", "--remotehost", "127.0.0.1"],
                True,
                "TEST exit_error: gsro=true requires protocol=udp",
            ),
            "missing-udp": (
                ["--gsro", "true", "--remotehost", "127.0.0.1"],
                True,
                "TEST exit_error: gsro=true requires protocol=udp",
            ),
            "invalid-boolean": (
                ["--protocol", "udp", "--gsro", "yes", "--remotehost", "127.0.0.1"],
                True,
                "TEST exit_error: invalid gsro value 'yes': expected true or false",
            ),
            "old-iperf": (
                ["--protocol", "udp", "--gsro", "true", "--remotehost", "127.0.0.1"],
                False,
                "TEST exit_error: iperf3 does not advertise GSO/GRO support",
            ),
        }
        for name, (arguments, version_support, expected_message) in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory(
                prefix="iperf-gsro-invalid-"
            ) as temporary:
                result, output, _ = run_client(
                    temporary, arguments, version_supports_gsro=version_support
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected_message, output.splitlines())


class GsroServerScriptTests(unittest.TestCase):
    def test_server_discards_gsro_from_final_command(self):
        with tempfile.TemporaryDirectory(prefix="iperf-gsro-server-") as temporary:
            result, output, log_path = run_server(
                temporary, ["--protocol", "udp", "--gsro", "false"]
            )
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("server ignores it", output)
            self.assertIn("control connection", output)
            wait_for_server_log(log_path)
            self.assertNotIn("--gsro", log_path.read_text(encoding="utf-8").splitlines())


if __name__ == "__main__":
    unittest.main()
