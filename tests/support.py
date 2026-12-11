"""Shared harness for exercising the iperf bench scripts without iperf3.

The scripts source /usr/bin/iperf-base, talk to a real control port and invoke
iperf3, so the tests swap in a tiny stand-in: fake shell helpers, an iperf3
that records its arguments, and a listening socket that supplies the engine id
the scripts use to derive the control port.  Nothing here touches the network
beyond loopback.
"""

import os
from pathlib import Path
import socket
import subprocess
import time


REPO_ROOT = Path(__file__).resolve().parents[1]


def extract_passthru_time_parser():
    """Return the real passthru parser function from iperf-base."""
    source = (REPO_ROOT / "iperf-base").read_text(encoding="utf-8")
    start = source.index("function iperf_get_passthru_time {")
    end = source.index("\n}\n", start) + 2
    return source[start:end]


def write_harness(
    temporary,
    version_supports_gsro=True,
    passthru_time=None,
    use_real_passthru_parser=False,
):
    """Create fake binaries and a copy of iperf-client wired to them."""
    temporary = Path(temporary)
    binary_directory = temporary / "bin"
    binary_directory.mkdir()

    base = temporary / "iperf-base"
    base.write_text(
        "\n".join(
            [
                "dump_runtime() { :; }",
                "validate_label() { :; }",
                "validate_sw_prereqs() { :; }",
                "iperf_parse_cpu_pin() { return 0; }",
                extract_passthru_time_parser()
                if use_real_passthru_parser
                else (
                    "iperf_get_passthru_time() { return 1; }"
                    if passthru_time is None
                    else f"iperf_get_passthru_time() {{ echo {passthru_time}; }}"
                ),
                "exit_error() { echo \"TEST exit_error: $*\"; exit 1; }",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    iperf3 = binary_directory / "iperf3"
    iperf3.write_text(
        "\n".join(
            [
                "#!/bin/bash",
                'if [[ "$1" == "--version" ]]; then',
                '    echo "iperf3 3.21"',
                '    echo "GSO/GRO support"'
                if version_supports_gsro
                else '    echo "no UDP offload support"',
                "    exit 0",
                "fi",
                'printf "%s\\n" "$@" >> "$IPERF3_LOG"',
                "exit 0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    iperf3.chmod(0o755)

    hunter = binary_directory / "iperf-hunter.py"
    hunter.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$IPERF3_LOG"\n', encoding="utf-8")
    hunter.chmod(0o755)

    ss = binary_directory / "ss"
    ss.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    ss.chmod(0o755)

    client = temporary / "iperf-client-test"
    source = (REPO_ROOT / "iperf-client").read_text(encoding="utf-8")
    source = source.replace(". /usr/bin/iperf-base", f". {base}")
    source = source.replace("timeout_sec=10", "timeout_sec=0")
    client.write_text(source, encoding="utf-8")
    return base, binary_directory, client, temporary / "iperf3-args.txt"


def _reserve_control_port():
    for port in range(32000, 32100, 2):
        candidate = socket.socket()
        try:
            candidate.bind(("127.0.0.1", port))
            candidate.listen(1)
            return candidate
        except OSError:
            candidate.close()
    raise RuntimeError("could not reserve an iperf control port")


def run_client(
    temporary,
    arguments,
    version_supports_gsro=True,
    passthru_time=None,
    use_real_passthru_parser=False,
):
    _, binary_directory, client, log_path = write_harness(
        temporary,
        version_supports_gsro=version_supports_gsro,
        passthru_time=passthru_time,
        use_real_passthru_parser=use_real_passthru_parser,
    )

    listener = _reserve_control_port()
    engine_id = (listener.getsockname()[1] - 30000) // 2
    environment = dict(
        os.environ,
        PATH=f"{binary_directory}:{os.environ['PATH']}",
        id=str(engine_id),
        IPERF3_LOG=str(log_path),
    )
    try:
        result = subprocess.run(
            ["bash", str(client), *arguments],
            cwd=temporary,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        listener.close()

    output = (Path(temporary) / "iperf-client-stderrout.txt").read_text(encoding="utf-8")
    return result, output, log_path


def run_server(temporary, arguments):
    temporary = Path(temporary)
    base, binary_directory, _, log_path = write_harness(temporary)
    (temporary / "msgs" / "tx").mkdir(parents=True)

    server = temporary / "iperf-server-start-test"
    source = (REPO_ROOT / "iperf-server-start").read_text(encoding="utf-8")
    source = source.replace(". /usr/bin/iperf-base", f". {base}")
    source = source.replace("sleep 10", "sleep 0")
    server.write_text(source, encoding="utf-8")

    environment = dict(
        os.environ,
        PATH=f"{binary_directory}:{os.environ['PATH']}",
        id="1600",
        IPERF3_LOG=str(log_path),
    )
    result = subprocess.run(
        ["bash", str(server), *arguments],
        cwd=temporary,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    output = (temporary / "iperf-server-stderrout.txt").read_text(encoding="utf-8")
    return result, output, log_path


def wait_for_server_log(log_path):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if log_path.exists():
            try:
                arguments = log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                arguments = []
            if "--format" in arguments and "-s" in arguments:
                return
        time.sleep(0.01)
    raise AssertionError(f"server did not write its command to {log_path}")


def iperf3_arguments(log_path):
    return log_path.read_text(encoding="utf-8").splitlines()
