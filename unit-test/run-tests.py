#!/usr/bin/env python3
"""
Test runner for iperf post-processor

Runs the post-processor against test samples and verifies expected metrics are generated.
"""

import json
import lzma
import os
import subprocess
import sys
import tempfile
import shutil
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.resolve()
BENCH_IPERF_DIR = SCRIPT_DIR.parent
TEST_DATA_DIR = SCRIPT_DIR / "test-data"
POST_PROCESSOR = BENCH_IPERF_DIR / "iperf-post-process.py"
VENV_DIR = SCRIPT_DIR / ".venv"

# SCRIPT_DIR is already resolved (follows symlinks), so it points to the real repo path
# This is important because the container sees /opt/crucible/repos/..., not /opt/crucible/subprojects/...
REAL_SCRIPT_DIR = BENCH_IPERF_DIR

def run_test_case(test_dir):
    """Run post-processor on a test case and verify results"""
    test_name = test_dir.name
    print(f"\n{'='*60}")
    print(f"Test: {test_name}")
    print(f"{'='*60}")

    # Load expected results
    expected_file = test_dir / "expected-metrics.json"
    if not expected_file.exists():
        print(f"  SKIP: No expected-metrics.json found")
        return None

    with open(expected_file) as f:
        expected = json.load(f)

    print(f"  Description: {expected.get('description', 'N/A')}")
    print(f"  Expected metrics: {expected['expected_metrics']}")

    # The post-processor picks client vs. server mode by checking which
    # result file exists in its cwd, checking for a client file first. A
    # flat copy of both files into one directory would always resolve to
    # client mode, silently skipping server-mode testing whenever a case
    # provides both files (needed so server mode can read the client's
    # timestamps). Lay out a real sample-1/<role>/1/ tree instead, matching
    # how rickshaw actually invokes this script, so role is unambiguous.
    role = expected.get('role', 'client')
    run_dir = Path(tempfile.mkdtemp(prefix="iperf-unit-test-"))
    try:
        client_dir = run_dir / "sample-1" / "client" / "1"
        server_dir = run_dir / "sample-1" / "server" / "1"
        client_dir.mkdir(parents=True)
        server_dir.mkdir(parents=True)

        if (test_dir / "iperf-client-result.txt").exists():
            shutil.copy(test_dir / "iperf-client-result.txt", client_dir)
        if (test_dir / "hunter.json").exists():
            shutil.copy(test_dir / "hunter.json", client_dir)
        if (test_dir / "iperf-server-result.txt").exists():
            shutil.copy(test_dir / "iperf-server-result.txt", server_dir)

        cwd = server_dir if role == 'server' else client_dir

        # Determine protocol arg
        protocol = expected.get('protocol', 'tcp')

        # Run post-processor using Python 3.11 venv (no container needed)
        # Set TOOLBOX_HOME and PYTHONPATH for imports to work
        venv_python = VENV_DIR / "bin" / "python3"
        script_path = REAL_SCRIPT_DIR / "iperf-post-process.py"
        toolbox_home = Path("/opt/crucible/subprojects/core/toolbox")

        env = os.environ.copy()
        env['TOOLBOX_HOME'] = str(toolbox_home)
        env['PYTHONPATH'] = str(toolbox_home / "python")

        cmd = [venv_python, str(script_path), f"--protocol={protocol}", "--ipv=4", "--ifname=eth0"]
        # Optional per-case extra args (e.g. --bitrate-range to exercise hunting-mode
        # run selection, which is otherwise off by default).
        cmd.extend(expected.get('extra_args', []))

        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            cwd=str(cwd),
            env=env
        )

        # Check if this test should fail
        should_fail = expected.get('should_fail', False)

        # Check for success status in stdout
        success_marker = "POST-PROCESS-STATUS: success"
        processing_succeeded = success_marker in result.stdout

        if should_fail:
            expected_error = expected.get('expected_error')
            if not expected_error:
                print(f"  FAIL ✗ Expected failure but no expected_error is defined")
                return False

            if processing_succeeded:
                # Should have failed but succeeded
                print(f"  FAIL ✗ Expected failure but post-processor succeeded")
                if result.stdout:
                    print(f"  STDOUT:\n{result.stdout}")
                return False
            else:
                combined_output = result.stdout + result.stderr
                if expected_error not in combined_output:
                    print(f"  FAIL ✗ Expected error not found: {expected_error}")
                    if result.stdout:
                        print(f"  STDOUT:\n{result.stdout}")
                    if result.stderr:
                        print(f"  STDERR:\n{result.stderr}")
                    return False

                print(f"  PASS ✓ (correctly failed: {expected_error})")
                return True
        else:
            if not processing_succeeded:
                # Expected success but no success marker
                print(f"  FAIL ✗ Post-processor did not complete successfully")
                if result.stdout:
                    print(f"  STDOUT:\n{result.stdout}")
                if result.stderr:
                    print(f"  STDERR:\n{result.stderr}")
                return False

            metric_types, stream_ids = read_metric_metadata(cwd / "postprocess")

            expected_types = set(expected['expected_metrics'])
            if metric_types != expected_types:
                print(f"  FAIL ✗ Metric types {sorted(metric_types)} != expected {sorted(expected_types)}")
                return False

            expected_periods = expected.get('expected_periods')
            if expected_periods is not None:
                periods = read_postprocess_periods(cwd / "postprocess")
                if periods != expected_periods:
                    print(f"  FAIL ✗ Periods {periods} != expected {expected_periods}")
                    return False

            expected_stream_count = expected.get('expected_stream_count')
            if expected_stream_count is not None and len(stream_ids) != expected_stream_count:
                print(f"  FAIL ✗ Found {len(stream_ids)} distinct stream(s) {sorted(stream_ids)}, expected {expected_stream_count}")
                return False

            expected_period_sample_counts = expected.get('expected_period_sample_counts')
            if expected_period_sample_counts is not None:
                period_files = read_postprocess_period_files(cwd / "postprocess")
                for period, expected_count in expected_period_sample_counts.items():
                    actual_count = sum(
                        count_metric_file_rows(cwd / "postprocess", file_name)
                        for file_name in period_files.get(period, [])
                    )
                    if actual_count != expected_count:
                        print(
                            f"  FAIL ✗ Period {period} has {actual_count} sample(s), "
                            f"expected {expected_count}"
                        )
                        return False

            expected_period_sample_bounds = expected.get('expected_period_sample_bounds')
            if expected_period_sample_bounds is not None:
                period_files = read_postprocess_period_files(cwd / "postprocess")
                for period, expected_bounds in expected_period_sample_bounds.items():
                    actual_bounds = get_period_sample_bounds(
                        cwd / "postprocess", period_files.get(period, [])
                    )
                    if actual_bounds != tuple(expected_bounds):
                        print(
                            f"  FAIL ✗ Period {period} bounds {actual_bounds} != "
                            f"expected {tuple(expected_bounds)}"
                        )
                        return False

            expected_primary_metric = expected.get('expected_primary_metric')
            if expected_primary_metric is not None:
                primary_metric = read_postprocess_data(cwd / "postprocess")["primary-metric"]
                if primary_metric != expected_primary_metric:
                    print(
                        f"  FAIL ✗ Primary metric {primary_metric} != "
                        f"expected {expected_primary_metric}"
                    )
                    return False

            # Guard against timestamps stretching beyond the actual test
            # window (e.g. a per-row instead of per-interval ts increment
            # would multiply the series length by nthreads).
            window = get_test_window_ms(test_dir, cwd)
            if window is not None:
                begin_ms, end_ms = window
                max_sample_end = get_max_sample_end(cwd / "postprocess")
                tolerance_ms = 2000
                if max_sample_end is not None and max_sample_end > end_ms + tolerance_ms:
                    print(f"  FAIL ✗ Max sample end {max_sample_end} exceeds test window end "
                          f"{end_ms} (+{tolerance_ms}ms tolerance) - timestamps may be stretched")
                    return False

            print(f"  PASS ✓ (metric types {sorted(metric_types)} match" +
                  (f", {len(stream_ids)} stream(s) {sorted(stream_ids)})" if stream_ids else ")"))
            return True

    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def read_metric_metadata(pp_dir):
    """Return (set of metric types, set of stream breakout values) from a postprocess/ dir."""
    metric_types = []
    for meta_file in sorted(pp_dir.glob("metric-data-*.json.xz")):
        with lzma.open(meta_file, "rt") as f:
            metric_types.extend(json.load(f))
    types = {m["desc"]["type"] for m in metric_types}
    streams = {m["names"]["stream"] for m in metric_types if "stream" in m["names"]}
    return types, streams


def read_postprocess_periods(pp_dir):
    """Return period names in post-process-data.json order."""
    data_file = pp_dir / "post-process-data.json"
    with open(data_file) as f:
        data = json.load(f)
    return [period["name"] for period in data["periods"]]


def read_postprocess_period_files(pp_dir):
    """Return period name -> metric file prefixes from post-process-data.json."""
    data_file = pp_dir / "post-process-data.json"
    with open(data_file) as f:
        data = json.load(f)
    return {
        period["name"]: period["metric-files"] for period in data["periods"]
    }


def read_postprocess_data(pp_dir):
    """Return the parsed post-process-data.json document."""
    with open(pp_dir / "post-process-data.json") as f:
        return json.load(f)


def count_metric_file_rows(pp_dir, metric_file):
    """Return the number of sample rows in one metric-data CSV."""
    csv_file = pp_dir / f"{metric_file}.csv.xz"
    if not csv_file.exists():
        return 0
    with lzma.open(csv_file, "rt") as f:
        return sum(1 for line in f if line.strip())


def get_period_sample_bounds(pp_dir, period_files):
    """Return the minimum begin and maximum end timestamps for one period."""
    begin = None
    end = None
    for metric_file in period_files:
        csv_file = pp_dir / f"{metric_file}.csv.xz"
        if not csv_file.exists():
            continue
        with lzma.open(csv_file, "rt") as f:
            for line in f:
                parts = line.strip().split(",")
                if len(parts) < 3:
                    continue
                sample_begin = float(parts[1])
                sample_end = float(parts[2])
                begin = sample_begin if begin is None else min(begin, sample_begin)
                end = sample_end if end is None else max(end, sample_end)
    if begin is None or end is None:
        return None
    return int(begin), int(end)


def get_test_window_ms(test_dir, cwd=None):
    """Return the min/max timestamp window across all client trials."""
    client_file = test_dir / "iperf-client-result.txt"
    if not client_file.exists():
        return None
    begin_ts = None
    end_ts = None
    with open(client_file) as f:
        for line in f:
            if "BEGIN-TS" in line:
                value = float(line.split()[1])
                begin_ts = value if begin_ts is None else min(begin_ts, value)
            elif "END-TS" in line:
                value = float(line.split()[1])
                end_ts = value if end_ts is None else max(end_ts, value)
    if begin_ts is None or end_ts is None:
        return None
    return begin_ts * 1000, end_ts * 1000


def get_max_sample_end(pp_dir):
    """Return the maximum 'end' timestamp across all logged samples in a
    postprocess/ dir's CSV data, or None if there is no data."""
    max_end = None
    for csv_file in sorted(pp_dir.glob("metric-data-*.csv.xz")):
        with lzma.open(csv_file, "rt") as f:
            for line in f:
                parts = line.strip().split(",")
                if len(parts) < 3:
                    continue
                end = float(parts[2])
                if max_end is None or end > max_end:
                    max_end = end
    return max_end

def main():
    """Run all tests"""
    print("=" * 60)
    print("iperf Post-Processor Test Suite")
    print("=" * 60)

    # Check if venv exists
    venv_python = VENV_DIR / "bin" / "python3"
    if not venv_python.exists():
        print(f"ERROR: Python venv not found at {VENV_DIR}")
        print(f"")
        print(f"Run the bootstrap script first:")
        print(f"  cd {SCRIPT_DIR}")
        print(f"  ./bootstrap.sh")
        sys.exit(1)

    if not TEST_DATA_DIR.exists():
        print(f"ERROR: Test data directory not found: {TEST_DATA_DIR}")
        print("Run ./extract-test-samples.sh first")
        sys.exit(1)

    # Find all test cases
    test_cases = [d for d in TEST_DATA_DIR.iterdir() if d.is_dir()]
    test_cases.sort()

    if not test_cases:
        print(f"ERROR: No test cases found in {TEST_DATA_DIR}")
        sys.exit(1)

    print(f"\nFound {len(test_cases)} test cases")

    # Run tests
    results = {}
    for test_dir in test_cases:
        result = run_test_case(test_dir)
        if result is not None:
            results[test_dir.name] = result

    # Summary
    print("\n" + "=" * 60)
    print("Test Summary")
    print("=" * 60)

    passed = sum(1 for r in results.values() if r)
    failed = sum(1 for r in results.values() if not r)

    for test_name, result in sorted(results.items()):
        status = "PASS ✓" if result else "FAIL ✗"
        print(f"  {test_name:40s} {status}")

    print("\n" + "=" * 60)
    print(f"Total: {len(results)}  Passed: {passed}  Failed: {failed}")
    print("=" * 60)

    # Exit code
    sys.exit(0 if failed == 0 else 1)

if __name__ == "__main__":
    main()
