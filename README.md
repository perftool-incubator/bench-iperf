# bench-iperf
[![CI Actions Status](https://github.com/perftool-incubator/bench-iperf/workflows/crucible-ci/badge.svg)](https://github.com/perftool-incubator/bench-iperf/actions)

Scripts and configuration to run the [iperf3](https://github.com/esnet/iperf) network throughput benchmark within the [crucible](https://github.com/perftool-incubator/crucible) performance testing framework.

See the [crucible-examples iperf documentation](https://github.com/perftool-incubator/crucible-examples/blob/main/iperf/README.md) for usage examples.

## Features

- **Bidirectional traffic** - Simultaneous TX/RX measurement with `--bidir` flag
- **Multi-process per pod** - IRQ load sharing across multiple iperf engines (rickshaw creates engines, `num-peers` coordinates port allocation)
- **IRQ/CPU pinning** - Pin iperf engine and NIC interrupts to specific CPUs for consistent performance
- **Hunter mode** - Automatically find the max bitrate under a loss threshold with `--bitrate-range` (validation-driven binary search with retries and final validation)
- **Protocol support** - TCP and UDP with automatic detection in post-processing
- **UDP offload support** - Enable UDP GSO (sender) and GRO (receiver) with `gso`/`gro`, or both at once with `gsro`
- **UDP fan-out** - Drive an aggregate UDP rate from N sender threads over one control connection (`udp-fanout`)
- **Comprehensive metrics** - tx-Gbps, rx-Gbps, tx-retry/sec, rx-lost/sec, rx-pps

## Crucible run-file networking

For a Crucible `remotehosts` run, use the server's `ifname` parameter when the
benchmark should use a particular server network interface. Do not also set the
client's `remotehost` parameter in that case.

`iperf-server-start` resolves the IPv4 or IPv6 address assigned to `ifname` and
publishes that address and the iperf ports through the Crucible service/roadblock
message. `iperf-client` reads that service information automatically when
`remotehost` is omitted, allowing the client to connect to the selected server
data-plane interface rather than an SSH, management, or otherwise unintended
interface.

The client's `remotehost` parameter remains available for explicit-address use
cases. If it is used, do not also set server `ifname`; `remotehost` bypasses the
service-message address exchange.

For a `remotehosts` run, supply either server `ifname` or client `remotehost`.
If both are omitted, the server publishes an empty service IP and the client
exits with `remotehost is not set` before starting iperf. The endpoint `host`
field selects the remote host for SSH/engine deployment; it is not a benchmark
data-plane target and does not substitute for either parameter.

Minimal parameter example:

```json
{
  "params": [
    { "arg": "protocol", "vals": ["tcp"], "role": "client" },
    { "arg": "time", "vals": ["30"], "role": "client" },
    { "arg": "ifname", "vals": ["eno16595np0"], "role": "server" }
  ]
}
```

## Configuration

### UDP fan-out

`udp-fanout` sends a single UDP test from N worker threads to one server
process, each with its own socket and its own share of the aggregate
`bitrate`. The server receives all N streams on one accounting thread. Use it
to push past what a single sender thread can sustain:

```json
{
  "params": [
    { "arg": "protocol", "vals": ["udp"], "role": "client" },
    { "arg": "bitrate", "vals": ["40G"], "role": "client" },
    { "arg": "udp-fanout", "vals": ["4"], "role": "client" },
    { "arg": "fanout-affinity", "vals": ["192,193,194,195"], "role": "client" },
    { "arg": "rx-affinity", "vals": ["192"], "role": "server" }
  ]
}
```

`bitrate` stays the *aggregate* target; the fork splits it across the workers.
`fanout-affinity` is optional but must list exactly `udp-fanout` CPUs, one per
worker, and pins each sender thread to its CPU. `rx-affinity` pins the server
single receive/accounting thread to a CPU, usually the one serving the data NIC
interrupt, to avoid cross-core handoffs.

Constraints: `udp-fanout` requires `protocol=udp`, is incompatible with
`nthreads>1` (fan-out already provides the senders), and the fork rejects it
with `--reverse`/`--bidir`. `fanout-affinity` requires `udp-fanout`. The client
discards a server-scoped `rx-affinity` and the server discards a client-scoped
`gso`, so `role: "all"` is safe for both.

### UDP GSO/GRO

Set `gsro=true` to pass `--gsro` to the `iperf3` client and enable UDP GSO/GRO:

```json
{
  "params": [
    { "arg": "protocol", "vals": ["udp"], "role": "client" },
    { "arg": "gsro", "vals": ["true"], "role": "client" },
    { "arg": "time", "vals": ["30"], "role": "client" }
  ]
}
```

`gsro` accepts `true` or `false` and defaults to `false`. It requires
`protocol=udp`. Prefer `role: "client"`; `role: "all"` is also accepted, but
the server discards the option and the client negotiates GSO/GRO through the
iperf3 control connection. A run with `role: "server"` is rejected before
engines are deployed. The client also checks that `iperf3 --version` advertises
`GSO/GRO support`.

That pre-deployment check is registered as the `controller.pre-script` in
`rickshaw.json`, so it relies on the standard rickshaw layout where `%run-dir%`
sits next to `config/rickshaw-run.json` (or `.json.xz`). If no run
configuration is found the check prints a `WARNING` and is skipped instead of
blocking every iperf run; a configuration that exists but cannot be parsed
still fails the run with exit code 2. Client engine ids are taken from the run's
`endpoints` (falling back to `bench-ids`), so a server engine id is not
mistaken for a client when the run mixes roles.

`gso` and `gro` control the two halves separately, which matters when the
sender and receiver are different bottlenecks:

- `gso=true` (role `client`) enables UDP GSO on the **sender**, so one syscall
  can carry a batch of datagrams.
- `gro=true` (role `server`) enables UDP GRO on the **receiver**, so coalesced
  datagrams arrive as one buffer.

```json
{
  "params": [
    { "arg": "protocol", "vals": ["udp"], "role": "client" },
    { "arg": "gso", "vals": ["true"], "role": "client" },
    { "arg": "gro", "vals": ["true"], "role": "server" }
  ]
}
```

Both accept `true` or `false`, default to `false`, and require `protocol=udp`;
the client checks `iperf3 --version` for `GSO/GRO support` before running. The
scripts accept either flag in either role and ignore the one that does not
apply. A socket can still refuse an offload it was asked for, so iperf3 reports
the *effective* state per stream (`end.streams[].udp.gso` / `gro`) and prints a
warning when a requested offload was not enabled by any socket in that
direction. Read those instead of assuming the parameter took effect; the
server values are only visible with `-J` on the server or
`--get-server-output` from the client.

### Bidirectional Mode

Enable simultaneous TX and RX traffic measurement by passing `--bidir` to iperf3:

```json
{
  "benchmarks": [
    {
      "name": "iperf",
      "ids": [1],
      "mv-params": {
        "common-params": [
          {
            "arg": "passthru",
            "vals": ["--bidir"]
          }
        ]
      }
    }
  ]
}
```

In bidirectional mode:
- Both client and server simultaneously transmit and receive
- Post-processor aggregates TX and RX flows separately
- Metrics generated: `tx-Gbps` and `rx-Gbps` from both endpoints
- Role markers (`[TX-C]`, `[RX-C]`, `[TX-S]`, `[RX-S]`) identify each flow

### Hunter Mode (automatic bitrate discovery)

Hunter mode binary-searches for the **highest UDP bitrate that stays under a loss
threshold**. Enable it by passing a range with `--bitrate-range` (instead of a
fixed `--bitrate`) plus a `--max-loss-pct` limit:

```json
{
  "benchmarks": [
    {
      "name": "iperf",
      "ids": [1],
      "mv-params": {
        "common-params": [
          { "arg": "protocol",        "vals": ["udp"] },
          { "arg": "time",            "vals": ["30"] },
          { "arg": "bitrate-range",   "vals": ["100M-2500M"] },
          { "arg": "max-loss-pct",    "vals": ["0.1"], "role": "client" },
          { "arg": "search-runtime",  "vals": ["8"],   "role": "client" },
          { "arg": "hunt-confirm-attempts", "vals": ["1"], "role": "client" }
        ]
      }
    }
  ]
}
```

The controls below and `max-loss-pct` are client-side. Use `role: client`
for them in Crucible mv-params. Only `bitrate-range` is required to enable the
hunt.

| Arg | Default | Purpose |
|-----|---------|---------|
| `warmup-trial` | ON | run a warmup trial |
| `warmup-trial-runtime` | 10 | warmup duration in seconds |
| `sniff-runtime` | 0 | optional short trial before each search trial, in seconds |
| `search-runtime` | 8 | search trial duration in seconds |
| `validation-runtime` | `max(search-runtime, 30)` | final validation duration in seconds |
| `uniform-trial-runtime` | 0 | use one duration for search and validation when nonzero |
| `search-granularity` | 1 | percent used to test convergence and step down after a failure |
| `min-rate` | range low | nonzero floor that must pass preflight, in bits/sec with optional K/M/G/T suffix. Zero uses the range low |
| `max-rate` | range high | cap for upward search, in the same units as `min-rate` |
| `disable-upward-search` | OFF | keep the initial upper rate as the cap |
| `max-retries` | 2 | retries per trial for inconclusive results |
| `trial-gap` | 1 | seconds between all trial attempts |
| `rate-tolerance` | 5 | allowed achieved-vs-requested TX rate gap, percent |
| `rate-tolerance-failure` | quit | action after retry exhaustion for TX-rate mismatch, `fail` or `quit` |
| `runtime-tolerance` | 5 | allowed runtime deviation, percent |
| `hunt-confirm-attempts` | 1 | required passes at each validation candidate |
| `repeat-final-validation` | OFF | collect one extra trial at the selected rate for diagnostics |
| `hunter-netdev` | `ifname` | egress interface for optional wire-side stats |
| `hunter-ethtool-stats` | false | also sample numeric `ethtool -S` driver counters |

Existing `hunt-probe-time`, `hunter-warmup-time`, `hunter-no-warmup`,
`hunter-granularity`, `hunter-min-rate`, `hunter-max-rate`,
`hunter-max-retries`, `hunter-trial-gap`, `hunter-rate-tolerance`, and
`hunter-runtime-tolerance` values are still accepted.

#### How it works: phases and trial classification

`iperf-hunter.py` is an explicit trial state machine. Every iperf3 run is a
trial, executed with `--json` and recorded in that trial's own artifact
(`iperf-trial-N.json` / `iperf-trial-N.log`). The hunter never parses a
cumulative human-readable log.

1. **Warmup and preflight.** Optional warmup primes the endpoints. The preflight
   must establish a passing nonzero floor before the search starts. Warmup loss
   has no effect on the bounds. Control failures and zero receive counts can
   still cause an abort.
2. **Sniff and search.** Start at the range high, subject to `max-rate`. With
   `sniff-runtime` enabled, a failed sniff lowers the bound and a passing sniff
   leads to a search trial at that rate. Search trials bisect the bracket and
   invalidate recorded passes at or above a rate that subsequently fails.
3. **Validation.** When the next midpoint is closer than `search-granularity`,
   validate that midpoint. If the passing search rate is already at the floor,
   confirm the floor itself. As in trafficgen, a validated initial
   rate permits doubling up to `max-rate` if upward search is enabled. A
   failed validation steps down by the granularity and returns to sniff/search.
   A successful validation that completes the hunt supplies the reported
   measurement. An optional diagnostic repeat leaves the selected trial intact.

Rickshaw lets hunts finish their outcome-dependent trial sequence with no fixed
roadblock timeout. Each iperf3 trial still has a process timeout.

Each trial is classified:

| Classification | Meaning |
|----------------|---------|
| `pass`         | valid runtime, TX rate within `--rate-tolerance`, loss within `--max-loss-pct` |
| `fail`         | valid trial whose loss exceeds `--max-loss-pct` |
| `retry`        | timeout, early exit, missing/invalid stats, achieved TX rate outside tolerance, runtime outside tolerance, or zero packets received |
| `abort`        | repeated control-plane failure, repeated missing receiver data, or repeated total receive failure at the floor |

Transient results are retried up to `--max-retries` (default 2) without
moving the search bounds. Repeated catastrophic failures abort the hunt with a
clear reason instead of ever reporting a low or zero rate.

The hunter writes `hunter.json` with the full configuration and defaults, every
trial (number, phase, requested/achieved rate, runtime, loss, classification,
retry count, artifact filenames), and the selected trial plus the reason it was
selected. The post-processor consumes `selected_trial_number` from
`hunter.json`; there is no highest-historical-PASS heuristic and no fallback to
the last trial.

Every sequential hunt trial remains available as a CDM period. The selected trial
is named `measurement`; other trials are named `hunt-trial-N`. Client and server
trials are paired by trial/test number and use the client's `BEGIN-TS-N` and
`END-TS-N` timestamps, so benchmark metrics can be correlated with system metrics
collected during any hunt trial.

If the hunter cannot validate a rate (every candidate exceeds `--max-loss-pct`,
or the floor fails catastrophically), it writes `status: "aborted"` in
`hunter.json` and the post-processor **fails the sample** rather than publishing
a result. A failed sample is dropped from the aggregate; if every sample fails,
revisit the range/`--max-loss-pct` or the generator ceiling.

#### Choosing `search-runtime` (why 8s is a safe default)

Search trials steer the bracket and `validation-runtime` sets the duration
used to confirm a rate. The default 8-second search trial gives UDP time to
ramp and fill buffers. Increase `search-runtime` if loss depends on a longer
measurement window, or use `uniform-trial-runtime` to give search and
validation the same window. A separate, shorter `sniff-runtime` can reject
clearly failing rates before a full search trial.

#### Final-validation passes (K) and the K=1 default

- **`hunt-confirm-attempts=1` (default, recommended):** one full-duration
  validation at the found rate. Fast and deterministic.
- **K>1:** repeat final validation at the same rate K times and require every
  pass to succeed. Useful only where a single long run is noisy.

> Use one confirmation per candidate for multi-pair runs. Each pair hunts
> independently, and the shared measurement period is the intersection of the
> selected trials. Even with one confirmation per candidate, pairs can take
> different search paths, so check that their measurement windows overlap.

#### Caveat: generator-bound ceilings

Hunter mode keys off **loss**, and it assumes iperf3 can actually generate the
requested rate. If the sender is CPU/pps-bound below the range (e.g. small
`--length` single-stream UDP tops out near ~1 Gbps per core), *achieved* never
reaches *requested*. The hunter detects that: an achieved TX rate more than
`--rate-tolerance` (default 5%) from the request is classified `retry`,
not `pass`, so the search does not credit the generator ceiling as a passing
rate. At the floor this aborts with a "generator cannot reach the floor" error.
With `--udp-fanout`/GSO the sender-side limit is much higher. To hunt a real
network ceiling, first lift the generator: larger `--length` (e.g. 1472, or jumbo), or
scale out with multiple pod pairs.

#### Per-queue send ceiling is pps-bound

The fan-out sender paces each queue independently, so each `--udp-fanout` queue
has its own ceiling. That ceiling is a **packet-rate** wall, not a bitrate wall,
and it is device- and host-dependent: on our test hosts we observed roughly
8.5 Mpps per queue (about 3 Gbit/s at 16 B, about 70 Gbit/s at 1024 B), but the
hunter does **not** assume that number. It measures the delivered rate on every
trial and reports the wall it actually hit, so a different NIC or host simply
produces a different measured ceiling. A hunt that sweeps bitrate at a small
`--length` may reach the queue wall **before** the network loss knee.

Delivered packet rates are derived from the iperf3 JSON, not from a constant:

- `achieved_tx_pps` = `end.sum_sent.packets / end.sum_sent.seconds`
- `achieved_rx_pps` = `end.sum_received.packets / end.sum_received.seconds`
- per queue: `end.streams[].udp.packets / end.streams[].udp.seconds`, recorded
  as `queues` on each trial and as `per_queue_pps` when a queue wall is hit
- `netdev.wire_pps` (optional, see below) = per-interface `tx_packets` delta /
  trial wall time

The pacer warning's `tx_submissions`/`tx_full_events` are syscall counts, not
packet counts. Each trial also records the sender-side accounting the iperf3
fork exports: `tx_submissions` (send calls that carried data, one per GSO
batch), `tx_full_events` (calls refused outright with ENOBUFS/EAGAIN), and
`tx_short_bytes` (bytes a partially accepted GSO submission could not carry).
All of these are userspace/kernel-interface counters, so they mean the same
thing on any NIC.

#### Optional wire-side (driver) stats

iperf3 can only report what the kernel accepted; bytes dropped after acceptance
(qdisc, driver ring, NIC) are invisible to it. The hunter can sample the
**sender egress interface** as a diagnostic:

- `--hunter-netdev <if>` (defaults to the run's `ifname`) selects the interface.
- Standard netdev counters (`tx_packets`, `tx_bytes`, `tx_dropped`,
  `tx_errors`) are read from sysfs before and after every trial.
- `--hunter-ethtool-stats=true` additionally samples every numeric
  `ethtool -S` counter (driver/device specific, only when present).

The result is recorded as `netdev` on each trial in `hunter.json` (interface,
counter deltas, and `wire_pps`). It never affects pass/fail classification: the
counters differ by driver and device, and with GSO `tx_packets` counts segments
(on loopback it also includes unrelated traffic). It exists so a run can be
diagnosed when the submitted-vs-received gap does not explain a result.

The hunter never credits a rate the sender did not deliver:

- An achieved TX rate more than `--rate-tolerance` from the request is
  `retry`, never `pass`, so a queue wall cannot be mistaken for a passing rate.
- When iperf3 prints its `cannot sustain the requested rate` warning (asked,
  delivered, percent short, `socket-buffer-full events`, `submissions`), the
  trial is recorded as `queue_limited`, retried, and used as a **search
  ceiling**: the hunter stops climbing, records `queue_limit` (including the
  measured TX pps) and `queue_limit_advice` in `hunter.json`, and will not
  extend past it. At the floor this aborts with a "generator is queue-limited"
  error.

The warning is only emitted by the paced GSO path after 10s, so use a full
duration long enough for it (final validation does; 8s search probes do not).
The delivered-vs-requested tolerance check above applies to every trial whether
or not the warning fires.

To hunt the real network ceiling at small datagram sizes, raise `--udp-fanout`
(more queues) or `--length` (more bytes per packet) and re-hunt. The reported
rate is always the highest **validated, delivered** rate, never the requested
rate.

#### Caveat: single stream only (no `-P` / `nthreads`)

Hunter mode does **not** support multiple parallel streams. With `nthreads > 1`
(`-P`/`--parallel`), iperf3 emits a `[SUM]` receiver line that shifts the loss
columns the drop analyzer parses, so the search misreads loss. Keep
`nthreads=1` (the default) when hunting; to raise the generator ceiling, use a
larger `--length` or scale out with multiple pod pairs instead.

### Warm-up and Cool-down Periods

Set `warmup` and `cooldown` to preserve transition intervals as explicit CDM
periods while keeping the default reported result focused on the stable middle
window. Both are non-negative integer seconds and default to `0`.

| Arg | Default | Purpose |
|-----|---------|---------|
| `warmup` | 0 | first seconds of the run, emitted as the `warmup` period |
| `cooldown` | 0 | final seconds of the run, emitted as the `cooldown` period |

In a Rickshaw parameter list, keep `time` scoped to the client but scope both
window options to all roles:

```json
{
  "params": [
    { "arg": "time", "vals": ["30"], "role": "client" },
    { "arg": "warmup", "vals": ["2"], "role": "all" },
    { "arg": "cooldown", "vals": ["1"], "role": "all" }
  ]
}
```

The server ignores the two endpoint options when starting `iperf3`, but its
post-processor needs them to classify the same client-defined windows.

The windows partition the existing run duration; they do not extend it. The
post-processor classifies each whole iperf interval by its own bounds:

- `interval_end <= warmup` → `warmup`
- `interval_start >= effective duration - cooldown` → `cooldown`
- every other interval, including an interval that straddles a boundary →
  `measurement`

The selected result keeps `measurement` as `primary-period`, so default CDM
queries use only the middle window while the transition periods remain
available for explicit inspection. With both values at zero, output is exactly
the previous single-period format.

Each trial's effective duration comes from its positive `hunter.json` runtime,
then from the largest interval end in its client output, then from its
timestamp span, then from its positive requested hunter runtime. The explicit
`time` or `passthru` duration is the final fallback. The selected trial emits `warmup`,
`measurement`, and `cooldown`; diagnostic trials emit `hunt-trial-N-warmup`,
`hunt-trial-N-measurement`, and `hunt-trial-N-cooldown`. A period is omitted
when it is a warmup or cooldown window that is zero or contains no interval.
The measurement period retains the existing zero-sample fallback.

Hunter trials classified as `retry` are excluded from window validation and CDM
period output. Passing and failing diagnostic trials remain included.

`warmup` and `cooldown` are mutually exclusive with a nonzero explicit or
passthru `omit`. Iperf's `--omit` marks its first intervals as omitted and the
post-processor discards those rows, so it cannot preserve the same samples as a
CDM warm-up period.
The client and post-processor both enforce `warmup + cooldown` against the
effective duration, including each non-retry hunter trial's recorded runtime.
In hunter mode, the client also checks the sum against every enabled trial
runtime before starting the hunt, using the runtime-tolerance-adjusted minimum.

### Multi-Process with IRQ Load Sharing (SR-IOV)

**Note**: This feature applies to SR-IOV mode only. In OVN-Kubernetes CNI, the pod interface `eth0` is a veth endpoint with no real IRQs to distribute.

Distribute network interrupt load across multiple iperf processes by combining rickshaw's multi-engine configuration with the `num-peers` parameter.

**Step 1: Configure multiple engines per pod (rickshaw endpoints configuration):**

```json
{
  "endpoints": [
    {
      "type": "remotehosts",
      "remotehost": "client-host",
      "engines": {
        "client": "1-4"
      },
      "pods": [
        {
          "name": "client-pod",
          "engines": [
            {
              "role": "client",
              "ids": "1+2+3+4"
            }
          ]
        }
      ]
    },
    {
      "type": "remotehosts",
      "remotehost": "server-host",
      "engines": {
        "server": "1-4"
      },
      "pods": [
        {
          "name": "server-pod",
          "engines": [
            {
              "role": "server",
              "ids": "1+2+3+4"
            }
          ]
        }
      ]
    }
  ]
}
```

**Step 2: Set `num-peers` to inform each engine about its siblings:**

```json
{
  "benchmarks": [
    {
      "name": "iperf",
      "ids": [1],
      "mv-params": {
        "common-params": [
          {
            "arg": "num-peers",
            "vals": ["4"]
          }
        ]
      }
    }
  ]
}
```

How this works:
- Rickshaw creates 4 iperf engine processes per pod
- `num-peers: 4` tells each engine "you have 3 siblings sharing the NIC"
- NIC IRQs are pinned to engine CPUs in round-robin fashion
- Example: With 8 IRQs (8 queues) and 4 engines, each engine CPU handles 2 IRQs
- Improves scalability on high-speed networks by avoiding single-core bottlenecks

### IRQ/CPU Pinning

Pin iperf processes and NIC interrupts to specific CPUs for consistent performance:

```json
{
  "benchmarks": [
    {
      "name": "iperf",
      "ids": [1],
      "mv-params": {
        "common-params": [
          {
            "arg": "cpu-pin",
            "vals": ["cpu:4-7"]
          }
        ]
      }
    }
  ]
}
```

`cpu-pin` accepts:
- `numa` / `cpu-numa` - pin to the interface's whole NUMA-node CPU pool (or a single CPU, respectively)
- `cpu-numa:<N>` - auto-pick `N` CPUs from the interface's NUMA node, clamped (with a warning) if the node has fewer than `N`
- `cpu:<list>` - an explicit CPU list/range (e.g. `cpu:4-7` or `cpu:4,5,6,7`)
- `l3` / `L3` - use all online CPUs in one L3 cache domain on the backing interface's NUMA node
- `l3:<N>` or `l3::<N>` - use the first `N` online CPUs in an automatically selected domain; a single number means a CPU count
- `l3:<D>:` - use all online CPUs in domain `D` (the trailing colon is required)
- `l3:<D>:<N>` - use the first `N` online CPUs in domain `D`

All forms also accept uppercase `L3`. Domains are numbered from zero within the interface's NUMA node, sorted by their lowest online CPU ID. For example, `l3:0:` chooses the first domain and `l3:1:8` chooses eight CPUs from the second. Automatic selection chooses the largest domain that can supply the requested count, breaking ties by lowest CPU ID. An invalid domain, unavailable topology, or insufficient CPU count is an error. A device reporting NUMA node `-1` uses node 0 if available. These modes constrain the process to one NUMA-aware cache domain; they do not infer PCIe-slot-to-cache affinity.

CPU pinning:
- Pins the whole iperf3 process (all `nthreads` streams share the pool - iperf3 has no native per-thread CPU affinity, see [esnet/iperf#1738](https://github.com/esnet/iperf/issues/1738))
- With `num-peers`, IRQ pinning uses the container cpuset independently of `cpu-pin`; IRQs can run outside the selected L3 domain or process CPU pool
- Reduces jitter and improves measurement consistency

### Multiple Streams (nthreads)

Since iperf3 3.16, `-P`/`--parallel` runs each stream on its own OS thread. Set `nthreads` to run multiple parallel streams:

```json
{
  "benchmarks": [
    {
      "name": "iperf",
      "ids": [1],
      "mv-params": {
        "common-params": [
          {
            "arg": "nthreads",
            "vals": ["4"]
          }
        ]
      }
    }
  ]
}
```

Each stream's throughput is logged as its own `stream` breakout series (tagged with iperf3's own stream ID); CDM's `default-aggregation: sum` combines them into a total at query time.

## Key Files

| File | Purpose |
|------|---------|
| `rickshaw.json` | Rickshaw integration: defines client/server scripts and parameter transformations |
| `iperf-client` | Client-side benchmark execution with multi-process and IRQ pinning support; drives hunter mode (probe search + confirm phase) |
| `iperf-hunter` | Hunter-mode library: binary search, drop analyzer, and per-connection run bookkeeping |
| `iperf-get-runtime` | Estimates benchmark runtime (accounts for `log2(range)` probes + K confirm runs in hunter mode) |
| `iperf-server-start` / `iperf-server-stop` | Server lifecycle scripts with IRQ pinning |
| `iperf-post-process` | Post-processing: parses iperf output into crucible metrics (supports bidirectional mode) |
| `workshop.json` | Engine image build requirements |
| `unit-test/` | Test infrastructure for post-processor validation |
