# iperf Post-Processor Testing

## Test suites

Two suites live in this repo and they are not interchangeable:

- `tests/` — fast, dependency-free tests for the pre-validation script, the
  `iperf-client` / `iperf-server-start` parameter plumbing, and the
  `multiplex.json` patterns. Run with
  `python3 -m unittest discover -s tests`. Gated in CI by `call-unittest` in
  `.github/workflows/crucible-ci.yaml` and by `.github/workflows/unittest.yaml`
  on every pull request (including forks).
- `unit-test/` — post-processor tests that run against real and synthetic
  production samples plus a toolbox checkout; they need the virtual environment
  described below and are not yet CI-gated.

The CPU pinning tests use fake sysfs data and a toolbox checkout with the
L3 selector. Run them without a virtual environment:

```bash
TOOLBOX_HOME=/path/to/toolbox python3 -m unittest discover -s unit-test -p test_cpu_pin.py -v
```

## Setup

First-time setup - create the Python virtual environment:

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test
./bootstrap.sh
```

Or using the resolved path:

```bash
cd /opt/crucible/repos/https:github.com:perftool-incubator/bench-iperf/unit-test
./bootstrap.sh
```

This creates a local `.venv` directory with Python 3.11.

## Running Tests

After bootstrap, run the test suite:

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test
./run-tests.py
```

## Test Cases

The test suite includes 32 test cases with real and synthetic production-shaped data:

1. **missing-timestamps** - Validates failure detection (missing BEGIN-TS/END-TS)
2. **tcp-unidirectional-client** - TCP sender with tx-Gbps and tx-retry/sec
3. **tcp-unidirectional-server** - TCP receiver with rx-Gbps and role-all
   warmup/cooldown windows derived without a server-side `time` argument
4. **tcp-bidirectional-client** - TCP bidir client with tx-Gbps and rx-Gbps
5. **tcp-bidirectional-server** - TCP bidir server with tx-Gbps and rx-Gbps
6. **udp-sender** - UDP sender with tx-Gbps
7. **udp-receiver** - UDP receiver with rx-Gbps, rx-lost/sec, rx-pps
8. **tcp-hunter-mode** - Multiple bitrate runs with PASS/FAIL selection
9. **tcp-parallel-streams-client** - TCP sender with `--parallel 4` (nthreads=4, iperf3 3.16+); each stream logged as its own `stream` breakout
10. **tcp-parallel-streams-server** - TCP receiver side of the same 4-stream run
11. **udp-hunter-short-probes** - Two-phase hunter client result: PROBE-OK/
    PROBE-DROP probe blocks plus a PASS confirm block; verifies the two-phase
    marker lines parse cleanly and the client logs tx-Gbps
12. **udp-hunter-confirm-reclaim** - Hunter client result with PROBE blocks and
    two PASS confirm blocks (confirm then a higher reclaim); verifies multiple
    PASS/PROBE blocks parse cleanly and the client logs tx-Gbps
13. **udp-hunter-confirm-pass** - Hunter client result with a PASS confirm, run
    *with* `--bitrate-range` (via `extra_args`) so hunting-mode run **selection**
    actually executes; verifies the PASS confirm is selected and the sample
    succeeds
14. **udp-hunter-all-fail** - Hunter client result where every confirm FAILs the
    loss threshold (no PASS); `should_fail: true` verifies the post-processor
    fails the sample instead of publishing the over-threshold FAILED confirm as a
    valid rate (regression guard for the K=1 failed-confirm-published bug)
15. **udp-hunter-server** - Hunter server result processed without
    `--bitrate-range`; verifies hunt detection from multiple client trials,
    server-test alignment, and preservation of every hunt period
16. **tcp-warmup-cooldown-boundaries** - Exact warmup/measurement/cooldown
    interval-boundary classification
17. **tcp-warmup-cooldown-straddle** - Boundary-straddling intervals remain in
    `measurement`
18. **tcp-warmup-cooldown-only** - A zero window omits its period
19. **tcp-warmup-cooldown-passthru** - A passthru time override defines the
    partition duration
20. **tcp-warmup-cooldown-parallel** - Four per-stream breakouts are preserved
    in each period
21. **tcp-warmup-cooldown-bidir** - Deferred bidirectional TX/RX writes retain
    their period
22. **udp-warmup-cooldown-hunter** - Hunter trial runtimes and prefixed
    diagnostic period names
23. **warmup-cooldown-hunter-short-trial** - Rejects windows that cannot fit
    a hunter trial's recorded runtime
24. **warmup-cooldown-hunter-missing-runtime** - Rejects windows based on
    observed intervals when hunter runtime is missing
25. **warmup-cooldown-hunter-effective-runtime** - Uses a selected hunter
    trial's recorded runtime instead of nominal `time`
26. **warmup-cooldown-hunter-retry-excluded** - Excludes retry-classified
    hunter trials from window validation and CDM output
27. **warmup-cooldown-invalid-sum** - Rejects `warmup + cooldown >= time`
28. **warmup-cooldown-omit-conflict** - Rejects `omit` combined with a nonzero
    window
29. **warmup-cooldown-passthru-omit-conflict** - Rejects passthru omit combined
    with a nonzero window
30. **warmup-cooldown-omitted-rows** - Rejects omitted result rows when a
    nonzero window is requested
31. **tcp-warmup-cooldown-fallback** - Keeps the zero-sample measurement
    fallback inside the measurement window and preserves sender direction
32. **tcp-measurement-fallback-zero-window** - Uses actual trial bounds for a
    zero-window fallback sample instead of nominal duration

> Hunter cases that run without `--bitrate-range` verify detection from multiple
> sequential client trial markers, including server-side processing. Cases that
> set `"extra_args": ["--bitrate-range=...", "--max-loss-pct=..."]` additionally
> exercise explicit hunting arguments (the winning-PASS and all-FAIL paths).

Each case runs in a `sample-1/<role>/1/` directory (matching how rickshaw
actually lays out engine working directories) so client-mode and
server-mode are never ambiguous, even when a case ships both result files
(server mode needs the client file only to read its BEGIN-TS/END-TS).
Set `"role": "server"` in `expected-metrics.json` for server-side cases;
it defaults to `"client"`.
If a case supplies `hunter.json`, the runner copies it beside the client result
so both client and server post-processing can use the recorded trial state.

## What the Tests Validate

- ✅ Script runs without Python errors
- ✅ Success marker "POST-PROCESS-STATUS: success" appears in output
- ✅ Expected failures stop without the success marker and include the
  configured `expected_error` substring
- ✅ All protocol/direction/mode combinations covered
- ✅ The exact set of metric types logged matches `expected_metrics` (not just that *something* was logged)
- ✅ Optional `expected_stream_count` asserts how many distinct `stream` breakout values were logged (guards the per-thread/`nthreads` breakout against silently collapsing back into one series)
- ✅ Optional `expected_periods` asserts the exact hunt-period names and order
- ✅ Optional `expected_period_sample_counts` asserts the number of CSV sample
  rows in each named period
- ✅ Optional `expected_period_sample_bounds` asserts the minimum begin and
  maximum end timestamps in each named period
- ✅ Optional `expected_primary_metric` asserts the selected measurement
  window's primary metric
- ✅ Sample timestamps never extend past the actual test window (guards against timestamps advancing per output row instead of per real interval, which would stretch the series out by a factor of `nthreads`)

## Debugging Post-Processor Changes

When you modify `iperf-post-process.py` and introduce a bug or want to test changes:

### 1. Run the test suite to identify failures

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test
./run-tests.py
```

The test output shows which scenarios fail and displays STDOUT/STDERR from the post-processor.

### 2. Debug a specific test case manually

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test

# Lay out a sample-1/server/1/ dir (server mode also needs the client
# file alongside, purely to read its BEGIN-TS/END-TS timestamps)
mkdir -p /tmp/iperf-debug/sample-1/server/1 /tmp/iperf-debug/sample-1/client/1
cp test-data/tcp-unidirectional-server/iperf-server-result.txt /tmp/iperf-debug/sample-1/server/1/
cp test-data/tcp-unidirectional-server/iperf-client-result.txt /tmp/iperf-debug/sample-1/client/1/

# Run post-processor directly using the venv Python, from the role dir
cd /tmp/iperf-debug/sample-1/server/1
/opt/crucible/subprojects/benchmarks/iperf/unit-test/.venv/bin/python3 \
  /opt/crucible/subprojects/benchmarks/iperf/iperf-post-process.py --protocol=tcp --ipv=4 --ifname=eth0
```

### 3. Iterate and fix

- Make fixes to `iperf-post-process.py`
- Re-run `./run-tests.py` from unit-test directory
- All 32 tests should pass before committing changes

### 4. Add new test cases for bug fixes

If you fix a bug, add a test case to prevent regression:

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test

# Create new test case directory
mkdir test-data/my-bug-fix-case

# Copy relevant iperf result files from a real run
cp /path/to/iperf-client-result.txt test-data/my-bug-fix-case/

# Create expected-metrics.json (role defaults to "client"; add
# "expected_stream_count": N to assert a specific number of distinct
# per-thread "stream" breakout series)
cat > test-data/my-bug-fix-case/expected-metrics.json << 'EOF'
{
  "protocol": "tcp",
  "expected_metrics": ["rx-Gbps"],
  "description": "Description of what this test validates"
}
EOF
```

**Benefits:**
- ✅ Fast feedback loop (no need for full crucible runs)
- ✅ Tests all documented post-processor scenarios automatically
- ✅ Catches regressions before they reach production
- ✅ Consistent local test environment

## Refreshing Test Samples

To update test samples from latest regulus runs:

```bash
cd /opt/crucible/subprojects/benchmarks/iperf/unit-test
./extract-test-samples.sh
```

This extracts fresh samples from `/home/hnhan/JPMC/jpmc-regulus/2_GROUP/NO-PAO/4IP/` runs into `unit-test/test-data/`.

## Drop-hunter state machine tests

`test_hunter.py` exercises `iperf-hunter.py` end to end against a deterministic
`mock-iperf3` (no real network needed). Run it with the system Python:

```bash
python3 -m unittest discover -s unit-test -p test_hunter.py -v
```

It covers the issue #74 acceptance cases: convergence with final validation,
transient retries, missing/invalid JSON, achieved-rate tolerance, false-positive
pruning, final-validation step-down, catastrophic floor abort, upward search
extension, the parameter-free minimal invocation, and post-processor selection
from `hunter.json`. The two post-processor cases skip when `toolbox`/CDMMetrics
is not importable.
