#!/usr/bin/env python3
"""iperf drop hunter: validation-driven binary search for a passing UDP rate.

This replaces the recursive shell hunter (see issue #74).  It runs iperf3 with
--json, keeps one artifact per trial, classifies every trial as pass / fail /
retry / abort, and writes a machine-readable hunter.json.  The post-processor
selects exactly the trial recorded in hunter.json instead of guessing from a
cumulative log.

The hunter itself never parses human-readable iperf output.  It does append a
human-compatible block per trial to iperf-client-result.txt because the
post-processor/CDM layer still consumes that file (one period per trial, and
the BEGIN-TS-N marker must stay aligned with the iperf3 server's test #N).
That block is rendered from the trial JSON, never read back by the hunter.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time

SECONDS = 1.0
UNIT_BPS = {"K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12}
SCHEMA = "bench-iperf-hunter/1"
STANDARD_NETDEV_STATS = ("tx_packets", "tx_bytes", "tx_dropped", "tx_errors")

QUEUE_WARNING_RE = re.compile(
    r"cannot sustain the requested rate \(asked ([0-9.]+) Gbit/sec, "
    r"achieving ~([0-9.]+) Gbit/sec, ([0-9.]+)% short; "
    r"(\d+) socket-buffer-full events in (\d+) submissions\)"
)


class HunterError(Exception):
    """Fatal hunter error (bad input, unwritable output, ...)."""


def log(message):
    print(message, flush=True)


def parse_rate(text):
    """Parse '9500M' / '1G' / '1000000000' into bits/sec."""
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTkmgt]?)\s*", str(text))
    if not match:
        raise HunterError(f"invalid rate '{text}' (expected e.g. 9500M or 1G)")
    value = float(match.group(1))
    unit = match.group(2).upper()
    bps = value * UNIT_BPS.get(unit, 1)
    if not math.isfinite(bps) or round(bps) < 1:
        raise HunterError(f"rate must be positive, got '{text}'")
    return int(round(bps))


def render_rate(bps):
    """Render bits/sec for --bitrate.  Plain bits/sec keeps every unit honest."""
    return str(int(round(bps)))


def render_human_rate(bps):
    """Render bits/sec the way iperf3 renders a value: '<n> Gbits/sec'."""
    for unit, scale in (("T", 10 ** 12), ("G", 10 ** 9), ("M", 10 ** 6), ("K", 10 ** 3)):
        if bps >= scale:
            return f"{bps / scale:.2f} {unit}bits/sec"
    return f"{bps:.2f} bits/sec"


def parse_range(text):
    if "-" not in text:
        raise HunterError(f"invalid bitrate range '{text}' (expected LOW-HIGH, e.g. 1G-10G)")
    low, high = text.split("-", 1)
    low, high = parse_rate(low), parse_rate(high)
    if high < low:
        raise HunterError("bitrate range ends below its floor")
    return low, high


def replace_time_option(command, seconds):
    """Set the iperf3 -t/--time option to `seconds`."""
    pattern = re.compile(r"(?:(?<=^)|(?<=\s))(-t|--time)(?:[=\s]+)([0-9]+)(?=\s|$)")
    if pattern.search(command):
        return pattern.sub(lambda m: f"{m.group(1)} {seconds}", command, count=1)
    return command + f" -t {seconds}"


def omit_seconds(command):
    """Read the last iperf3 omit option, including passthrough overrides."""
    pattern = r"""(?<!\S)(?:--omit(?:=|\s+)|-O\s*)(["']?)([0-9]+)\1(?!\S)"""
    matches = re.findall(pattern, command)
    return int(matches[-1][1]) if matches else 0


def append_flag(command, flag):
    if re.search(r"(?<!\S)" + re.escape(flag) + r"(?!\S)", command):
        return command
    return command + " " + flag


def strip_format_option(command):
    """Drop -f/--format: iperf3 ignores it under --json and warns about it."""
    command = re.sub(r"(?<!\S)(--format|-f)\s+\S+", "", command)
    return re.sub(r"\s+", " ", command).strip()


def write_atomic(path, text):
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        handle.write(text)
    os.replace(temporary, path)


def load_json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def parse_queue_warning(stderr):
    """Detect the fan-out pacer's cannot-sustain warning.

    The pacer emits this once per stream after 10s when the bytes actually
    submitted fall below 90% of its own schedule (iperf commit 8bb46cb), along
    with the NIC-independent tx_full_events/tx_submissions counters (0c8e375).
    It is the authoritative "requested rate was not applied" signal, so the
    hunter must never call such a trial a pass.
    """
    match = QUEUE_WARNING_RE.search(stderr or "")
    if not match:
        return None
    return {
        "asked_gbps": float(match.group(1)),
        "delivered_gbps": float(match.group(2)),
        "short_percent": float(match.group(3)),
        "tx_full_events": int(match.group(4)),
        "tx_submissions": int(match.group(5)),
    }


class NetdevProbe(object):
    """Optional sender-side wire accounting from the netdev the packets use.

    iperf3 can only report what the kernel accepted.  Bytes that are dropped
    after acceptance (qdisc, driver ring, NIC) are only visible in per-interface
    counters, and the meaning of those counters is driver/device specific.  This
    probe is therefore diagnostic only: it never changes a trial's
    classification.  Standard netdev statistics are read from sysfs; with
    --ethtool-stats any numeric `ethtool -S` counter is also sampled.
    """

    def __init__(self, interface, stats_root="/sys/class/net", ethtool=False):
        self.interface = interface
        self.stats_root = stats_root
        self.ethtool = ethtool

    def _stats_dir(self):
        if not self.interface:
            return None
        path = os.path.join(self.stats_root, self.interface, "statistics")
        return path if os.path.isdir(path) else None

    def snapshot(self):
        stats_dir = self._stats_dir()
        if stats_dir is None:
            return None
        values = {}
        for name in STANDARD_NETDEV_STATS:
            try:
                with open(os.path.join(stats_dir, name)) as handle:
                    values[name] = int(handle.read().strip())
            except (OSError, ValueError):
                continue
        if self.ethtool:
            try:
                completed = subprocess.run(
                    ["ethtool", "-S", self.interface],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                completed = None
            if completed is not None and completed.returncode == 0:
                for line in completed.stdout.decode("utf-8", "replace").splitlines():
                    if ":" not in line:
                        continue
                    key, value = line.split(":", 1)
                    key = key.strip()
                    try:
                        values["ethtool:" + key] = int(value.strip())
                    except ValueError:
                        continue
        return values

    @staticmethod
    def delta(before, after):
        if not before or not after:
            return None
        return {
            key: after[key] - before[key]
            for key in after
            if key in before and after[key] >= before[key]
        }


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def extract_metrics(data):
    """Pull the fields the state machine needs out of iperf3 JSON."""
    if not isinstance(data, dict):
        return {}
    end = data.get("end") or {}
    sent = end.get("sum_sent")
    received = end.get("sum_received")
    legacy = end.get("sum") or {}
    if not isinstance(sent, dict):
        sent = {}
    if not isinstance(received, dict):
        received = {}
    tx_bps = number(sent.get("bits_per_second"))
    if tx_bps is None:
        tx_bps = number(legacy.get("bits_per_second"))
    rx_bps = number(received.get("bits_per_second"))
    lost_percent = number(received.get("lost_percent"))
    if lost_percent is None:
        lost_percent = number(legacy.get("lost_percent"))
    rx_packets = number(received.get("packets"))
    receiver_total = rx_packets if rx_packets is not None else number(legacy.get("packets"))
    lost_packets = number(received.get("lost_packets"))
    if lost_packets is None:
        lost_packets = number(legacy.get("lost_packets"))
    runtime = number(sent.get("seconds"))
    if runtime is None:
        runtime = number(received.get("seconds"))
    tx_packets = number(sent.get("packets"))
    queues = []
    for stream in (end.get("streams") or []):
        udp = stream.get("udp") if isinstance(stream, dict) else None
        if not isinstance(udp, dict):
            continue
        stream_packets = number(udp.get("packets"))
        seconds = number(udp.get("seconds"))
        if stream_packets is None or not seconds:
            continue
        queues.append(
            {
                "socket": udp.get("socket"),
                "packets": stream_packets,
                "pps": stream_packets / seconds,
                "bits_per_second": number(udp.get("bits_per_second")),
            }
        )
    return {
        "achieved_tx_bps": tx_bps,
        "achieved_rx_bps": rx_bps,
        "lost_percent": lost_percent,
        "packets": receiver_total,
        "lost_packets": lost_packets,
        "runtime": runtime,
        "tx_packets": tx_packets,
        "rx_packets": rx_packets,
        "queues": queues,
        "tx_submissions": number(sent.get("tx_submissions")),
        "tx_full_events": number(sent.get("tx_full_events")),
        "tx_short_bytes": number(sent.get("tx_short_bytes")),
        "error": data.get("error"),
    }


def render_intervals(data):
    """Render a human-compatible interval table from trial JSON.

    The post-processor still reads this text to build CDM time series.  It is
    produced from JSON, so a formatting change in iperf3 cannot break the
    hunter's decisions.
    """
    end = data.get("end") if isinstance(data, dict) else None
    intervals = data.get("intervals") if isinstance(data, dict) else None
    if not intervals:
        intervals = (end or {}).get("intervals") or []
    lines = [
        "[ ID] Interval           Transfer     Bitrate         Jitter    "
        "Lost/Total Datagrams\n"
    ]
    for interval in intervals:
        if not isinstance(interval, dict) or interval.get("omitted"):
            continue
        streams = interval.get("streams") or []
        if not streams:
            summary = interval.get("sum")
            streams = [summary] if isinstance(summary, dict) else []
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("omitted"):
                continue
            start = number(stream.get("start"))
            stop = number(stream.get("end"))
            bps = number(stream.get("bits_per_second"))
            byte_count = number(stream.get("bytes"))
            packets = number(stream.get("packets"))
            if None in (start, stop, bps):
                continue
            socket = stream.get("socket", 1)
            transferred = "%.2f MBytes" % ((byte_count or 0.0) / 1e6)
            # CDM reads these rows. Keep one unit across streams and intervals.
            bitrate = f"{bps / 1000} Kbits/sec"
            datagrams = "" if packets is None else "  %d" % int(packets)
            lines.append(
                "[%3d] %.2f-%.2f   sec  %15s  %15s%s\n"
                % (
                    int(socket),
                    start,
                    stop,
                    transferred,
                    bitrate,
                    datagrams,
                )
            )
    return "".join(lines)


class TrialRunner(object):
    def __init__(self, config, result_file):
        self.config = config
        self.result_file = result_file
        self.counter = 0
        self.omit = omit_seconds(config["base_cmd"])
        self.netdev = NetdevProbe(
            config.get("netdev"),
            stats_root=config.get("netdev_stats_root", "/sys/class/net"),
            ethtool=config.get("ethtool_stats", False),
        )

    def run(self, rate_bps, runtime, phase, attempt):
        """Execute one iperf3 trial and return a structured record."""
        self.counter += 1
        number_ = self.counter
        command = replace_time_option(self.config["base_cmd"], int(runtime))
        command = append_flag(command, "--json")
        command = strip_format_option(command)
        command += " --bitrate " + render_rate(rate_bps)
        timeout = self.omit + max(
            int(runtime) + self.config["trial_timeout_grace"], int(runtime) * 2
        )
        netdev_before = self.netdev.snapshot()
        timed_out = False
        returncode = None
        started = time.time()
        try:
            completed = subprocess.run(
                command,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as expired:
            finished = time.time()
            timed_out = True
            stdout_bytes, stderr_bytes = expired.stdout or b"", expired.stderr or b""
        else:
            finished = time.time()
            returncode = completed.returncode
            stdout_bytes, stderr_bytes = completed.stdout, completed.stderr
        elapsed = finished - started
        netdev_delta = NetdevProbe.delta(netdev_before, self.netdev.snapshot())
        stdout = stdout_bytes.decode("utf-8", "replace")
        stderr = stderr_bytes.decode("utf-8", "replace")

        json_name = f"iperf-trial-{number_}.json"
        log_name = f"iperf-trial-{number_}.log"
        parsed = load_json(stdout)
        metrics = extract_metrics(parsed)

        log_text = f"# command: {command}\n# exit: {returncode}\n"
        if timed_out:
            log_text += f"# TIMEOUT after {timeout}s\n"
        if metrics.get("error"):
            log_text += f"# iperf error: {metrics['error']}\n"
        log_text += render_intervals(parsed) if parsed else ""
        log_text += stderr
        write_atomic(log_name, log_text)
        if parsed is not None:
            write_atomic(json_name, json.dumps(parsed, indent=2) + "\n")

        # Keep the cumulative log for the post-processor / CDM periods.  The
        # trial number must equal the iperf3 server's test #N.
        block = f"BEGIN-TS-{number_} {started:.6f}\n"
        block += render_intervals(parsed) if parsed else stdout
        block += stderr
        block += f"END-TS-{number_} {finished:.6f}\n"
        with open(self.result_file, "a") as handle:
            if handle.tell() == 0:
                handle.write("HUNTING begin:\n")
            handle.write(block)

        record = {
            "number": number_,
            "phase": phase,
            "attempt": attempt,
            "requested_rate": int(rate_bps),
            "requested_runtime": int(runtime),
            "elapsed": round(elapsed, 3),
            "exit_status": returncode,
            "timed_out": timed_out,
            "achieved_tx_rate": metrics.get("achieved_tx_bps"),
            "achieved_rx_rate": metrics.get("achieved_rx_bps"),
            "runtime": metrics.get("runtime"),
            "loss_percent": metrics.get("lost_percent"),
            "packets": metrics.get("packets"),
            "lost_packets": metrics.get("lost_packets"),
            "achieved_tx_pps": (
                metrics["tx_packets"] / metrics["runtime"]
                if metrics.get("tx_packets") is not None and metrics.get("runtime")
                else None
            ),
            "achieved_rx_pps": (
                metrics["rx_packets"] / metrics["runtime"]
                if metrics.get("rx_packets") is not None and metrics.get("runtime")
                else None
            ),
            "queues": metrics.get("queues") or [],
            "tx_submissions": metrics.get("tx_submissions"),
            "tx_full_events": metrics.get("tx_full_events"),
            "tx_short_bytes": metrics.get("tx_short_bytes"),
            "json_file": json_name if parsed is not None else None,
            "log_file": log_name,
        }
        if netdev_delta is not None:
            wire_pps = None
            if "tx_packets" in netdev_delta and elapsed > 0:
                wire_pps = netdev_delta["tx_packets"] / elapsed
            record["netdev"] = {
                "interface": self.config.get("netdev"),
                "stats": netdev_delta,
                "wire_pps": wire_pps,
            }
        queue_limit = parse_queue_warning(stderr)
        if queue_limit is not None:
            queue_limit["measured_tx_pps"] = record["achieved_tx_pps"]
            queue_limit["per_queue_pps"] = [q["pps"] for q in record["queues"]]
            record["queue_limited"] = True
            record["queue_limit"] = queue_limit
        classification, reason = self.classify(record, timed_out, parsed)
        record["classification"] = classification
        record["reason"] = reason
        return record

    def classify(self, record, timed_out, parsed):
        config = self.config
        if timed_out:
            return "retry", "timeout"
        if record["exit_status"] != 0:
            return "retry", f"iperf3 exited {record['exit_status']}"
        if parsed is None:
            return "retry", "missing-statistics"
        metrics = extract_metrics(parsed)
        if metrics.get("error"):
            return "retry", "iperf3 reported an error"
        if metrics.get("achieved_tx_bps") is None:
            return "retry", "missing-statistics"
        if record.get("queue_limited"):
            limit = record["queue_limit"]
            return (
                "retry",
                "queue-limited (asked %.2f Gbit/sec, delivered %.2f Gbit/sec, "
                "%.0f%% short; %d socket-buffer-full events in %d submissions)"
                % (
                    limit["asked_gbps"],
                    limit["delivered_gbps"],
                    limit["short_percent"],
                    limit["tx_full_events"],
                    limit["tx_submissions"],
                ),
            )
        requested = record["requested_rate"]
        deviation = abs(metrics["achieved_tx_bps"] - requested) / requested * 100.0
        if deviation > config["rate_tolerance"]:
            return (
                "retry",
                "achieved-rate-out-of-tolerance (requested %s, achieved %s)"
                % (render_human_rate(requested), render_human_rate(metrics["achieved_tx_bps"])),
            )
        runtime = metrics.get("runtime")
        if runtime is None or abs(runtime - record["requested_runtime"]) / record["requested_runtime"] * 100.0 > config["runtime_tolerance"]:
            return "retry", "runtime-out-of-tolerance"
        receiver_total = record["packets"]
        if receiver_total is None or receiver_total <= 0:
            return "retry", "total-receive-failure"
        if metrics.get("lost_percent") is None:
            return "retry", "missing-statistics"
        if metrics["lost_percent"] > config["max_loss_pct"]:
            return "fail", "loss %.3f%% exceeds %.3f%%" % (
                metrics["lost_percent"],
                config["max_loss_pct"],
            )
        return "pass", "loss %.3f%% within %.3f%%" % (
            metrics["lost_percent"],
            config["max_loss_pct"],
        )


class Hunter(object):
    def __init__(self, config):
        self.config = config
        self.trials = []
        self.runner = TrialRunner(config, config["result_file"])
        self.control_failures = 0
        self.status = "running"
        self.abort_reason = None
        self.selected = None
        self.selected_trial = None
        self.selection_reason = None
        self.passes = {}
        self.pruned = []
        self.queue_limit = None

    def record(self, trial):
        self.trials.append(trial)
        log(
            "trial %d %-6s rate=%s runtime=%ss -> %s (%s)"
            % (
                trial["number"],
                trial["phase"],
                render_human_rate(trial["requested_rate"]),
                trial["requested_runtime"],
                trial["classification"],
                trial["reason"],
            )
        )
        if trial.get("queue_limited"):
            limit = trial["queue_limit"]
            if self.queue_limit is None:
                self.queue_limit = dict(limit)
                log(
                    "QUEUE-LIMIT: the sender hit its per-queue send ceiling at "
                    "%s (asked %.2f Gbit/sec, delivered %.2f Gbit/sec at %s "
                    "Mpps, %.0f%% short). The ceiling is pps-bound on this host/"
                    "device, so more --udp-fanout queues or a larger --length "
                    "are needed to hunt the network "
                    "loss knee beyond it."
                    % (
                        render_human_rate(trial["requested_rate"]),
                        limit["asked_gbps"],
                        limit["delivered_gbps"],
                        (
                            "%.2f" % (limit["measured_tx_pps"] / 1e6)
                            if limit.get("measured_tx_pps")
                            else "unknown"
                        ),
                        limit["short_percent"],
                    )
                )

    def abort(self, reason):
        self.status = "aborted"
        self.abort_reason = reason
        raise HunterError(reason)

    def trial_with_retries(self, rate, runtime, phase):
        """Run a trial, retrying transient/inconclusive results."""
        attempts = 1 if phase == "repeat-validation" else self.config["max_retries"] + 1
        for attempt in range(1, attempts + 1):
            if self.trials and self.config["trial_gap"]:
                time.sleep(self.config["trial_gap"])
            trial = self.runner.run(rate, runtime, phase, attempt)
            trial["retry_count"] = attempt - 1
            self.record(trial)
            if phase == "repeat-validation" or trial["classification"] in ("pass", "fail"):
                self.control_failures = 0
                return trial
            if trial["reason"] == "total-receive-failure":
                self.control_failures += 1
            elif trial["reason"] in ("timeout", "missing-statistics") or "exited" in trial["reason"]:
                self.control_failures += 1
            else:
                self.control_failures = 0
            if self.control_failures >= attempts:
                if phase in ("bootstrap", "warmup"):
                    self.abort(
                        "catastrophic receiver failure at the %.0f bps floor: %s"
                        % (rate, trial["reason"])
                    )
                self.abort("repeated control-plane/receiver failure: %s" % trial["reason"])
        if (
            phase not in ("bootstrap", "warmup")
            and trial["reason"].startswith("achieved-rate-out-of-tolerance")
            and self.config["rate_tolerance_failure"] == "quit"
        ):
            self.abort("retry limit reached: " + trial["reason"])
        return trial

    def warmup(self):
        if not self.config["warmup_enabled"]:
            return
        self.trial_with_retries(
            self.config["floor"], self.config["warmup_time"], "warmup"
        )

    def bootstrap(self):
        config = self.config
        floor = config["floor"]
        bootstrap = self.trial_with_retries(floor, config["search_time"], "bootstrap")
        if bootstrap["classification"] != "pass":
            if bootstrap.get("queue_limited"):
                limit = bootstrap["queue_limit"]
                self.abort(
                    "generator is queue-limited at the %.0f bps floor (asked "
                    "%.2f Gbit/sec, delivered %.2f Gbit/sec, %.0f%% short): "
                    "increase --udp-fanout or --length, or lower the range"
                    % (
                        floor,
                        limit["asked_gbps"],
                        limit["delivered_gbps"],
                        limit["short_percent"],
                    )
                )
            if "achieved-rate-out-of-tolerance" in bootstrap["reason"]:
                self.abort(
                    "generator cannot reach the %.0f bps floor (%s); raise "
                    "--bitrate-range's lower bound or use more --udp-fanout "
                    "queues" % (floor, bootstrap["reason"])
                )
            self.abort(
                "catastrophic receive failure: the nonzero floor %s did not pass "
                "after %d retries (%s)"
                % (render_human_rate(floor), config["max_retries"], bootstrap["reason"])
            )
        return bootstrap

    def prune_above(self, failed_rate):
        for rate in sorted(self.passes):
            if rate >= failed_rate:
                self.pruned.append(rate)
                del self.passes[rate]

    def lower_rate(self, rate):
        step = max(1, int(rate * self.config["granularity"] / 100))
        return max(self.config["floor"], rate - step)

    def search_trial(self, rate):
        sniff_time = self.config["sniff_time"]
        if sniff_time:
            sniff = self.trial_with_retries(rate, sniff_time, "sniff")
            if sniff["classification"] != "pass":
                return sniff
        return self.trial_with_retries(rate, self.config["search_time"], "search")

    def validate(self, rate):
        for _ in range(self.config["final_validation_passes"]):
            trial = self.trial_with_retries(rate, self.config["final_time"], "final-validation")
            if trial["classification"] != "pass":
                break
        return trial

    def search(self, bootstrap):
        config = self.config
        floor = config["floor"]
        initial_rate = config["ceiling"]
        high = initial_rate
        rate = initial_rate
        validating = False
        initial_trial = bootstrap if rate == floor and not config["sniff_time"] else None

        # Follow trafficgen: a passing initial search probe advances to
        # validation, and only a validated initial rate can expand the search.
        while True:
            if validating:
                trial = self.validate(rate)
                if trial["classification"] == "pass":
                    if (
                        rate != initial_rate
                        or rate >= config["max_rate"]
                        or config["disable_upward_search"]
                    ):
                        self.selected = rate
                        self.selected_trial = trial["number"]
                        self.selection_reason = (
                            "passed %d final-validation run(s) at %ds after search"
                            % (config["final_validation_passes"], config["final_time"])
                        )
                        if config["repeat_final_validation"]:
                            self.trial_with_retries(rate, config["final_time"], "repeat-validation")
                        return
                    initial_rate = min(config["max_rate"], rate * 2)
                    log("initial rate validated; extending search to %s" % render_human_rate(initial_rate))
                    self.passes.clear()
                    high = rate = initial_rate
                else:
                    if rate == floor:
                        self.abort("no rate passed final validation at or above the configured floor")
                    self.prune_above(rate)
                    high = rate
                    rate = self.lower_rate(rate)
                    log("final validation failed; resuming search at %s" % render_human_rate(rate))
                validating = False
                continue

            trial = initial_trial or self.search_trial(rate)
            initial_trial = None
            if trial["classification"] == "pass":
                self.passes[rate] = trial
                next_rate = (rate + high) // 2
                validating = (
                    next_rate == rate
                    or (next_rate - rate) / rate * 100 < config["granularity"]
                )
                # Trafficgen validates the next midpoint once the gap is
                # small enough. At the floor, confirm the minimum itself.
                if not validating or rate != floor:
                    rate = next_rate
            else:
                if rate == floor:
                    self.abort("search floor no longer passes: " + trial["reason"])
                self.prune_above(rate)
                high = rate
                # A new trafficgen bracket has no passing search candidate.
                # The iperf preflight only checks that the floor is viable.
                low = max(self.passes, default=0)
                next_rate = max(floor, (low + rate) // 2)
                if (rate - next_rate) / rate * 100 < config["granularity"]:
                    next_rate = self.lower_rate(rate)
                rate = next_rate

    def run(self):
        try:
            if os.path.exists(self.config["result_file"]):
                os.remove(self.config["result_file"])
            self.warmup()
            self.search(self.bootstrap())
            self.status = "success"
        except HunterError as error:
            if self.status != "aborted":
                self.status = "aborted"
                self.abort_reason = str(error)
            log("HUNTER-STATUS: aborted: %s" % self.abort_reason)
        self.write_state()
        return self.status == "success"

    def write_state(self):
        config = dict(self.config)
        config.pop("base_cmd", None)
        state = {
            "schema": SCHEMA,
            "status": self.status,
            "abort_reason": self.abort_reason,
            "config": config,
            "selected_trial_number": self.selected_trial,
            "selected_rate": self.selected,
            "selection_reason": self.selection_reason,
            "trials": self.trials,
            "false_positive_rates_pruned": self.pruned,
        }
        if self.queue_limit is not None:
            state["queue_limit"] = self.queue_limit
            state["queue_limit_advice"] = (
                "Sender per-queue ceiling reached; it is pps-bound (~8.5 Mpps), "
                "not bitrate-bound. At small --length the queue wall arrives "
                "before the network loss knee. Increase --udp-fanout (or "
                "--length) and re-hunt to find the real network ceiling."
            )
        write_atomic(self.config["state_file"], json.dumps(state, indent=2) + "\n")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-cmd", required=True,
                        help="iperf3 command without --bitrate/--json")
    parser.add_argument("--bitrate-range", required=True,
                        help="search range LOW-HIGH, e.g. 1G-10G")
    parser.add_argument("--max-loss-pct", type=float, default=0.0)
    parser.add_argument("--sniff-runtime", type=int, default=0)
    parser.add_argument("--search-runtime", "--search-time", dest="search_time", type=int, default=8)
    parser.add_argument("--validation-runtime", "--final-time", dest="final_time", type=int)
    parser.add_argument("--uniform-trial-runtime", type=int, default=0)
    parser.add_argument("--warmup-trial-runtime", "--warmup-time", dest="warmup_time", type=int, default=10)
    parser.add_argument("--warmup-trial", dest="warmup_enabled", action="store_true", default=True)
    parser.add_argument("--no-warmup", dest="warmup_enabled", action="store_false")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--trial-gap", type=float, default=1.0)
    parser.add_argument("--search-granularity", "--granularity", dest="granularity", type=float, default=1.0,
                        help="search granularity in percent")
    parser.add_argument("--min-rate", default=None)
    parser.add_argument("--max-rate", default=None)
    parser.add_argument("--disable-upward-search", action="store_true")
    parser.add_argument("--rate-tolerance", type=float, default=5.0,
                        help="achieved TX rate tolerance in percent")
    parser.add_argument("--runtime-tolerance", type=float, default=5.0,
                        help="trial runtime tolerance in percent")
    parser.add_argument("--rate-tolerance-failure", choices=("fail", "quit"), default="quit")
    parser.add_argument("--final-validation-passes", type=int, default=1)
    parser.add_argument("--repeat-final-validation", action="store_true")
    parser.add_argument("--trial-timeout-grace", type=int, default=30)
    parser.add_argument("--netdev", default=None,
                        help="sender egress interface for optional wire-side stats")
    parser.add_argument("--netdev-stats-root", default="/sys/class/net")
    parser.add_argument("--ethtool-stats", action="store_true",
                        help="also sample numeric driver counters via ethtool -S")
    parser.add_argument("--state-file", default="hunter.json")
    parser.add_argument("--result-file", default="iperf-client-result.txt")
    return parser


def main():
    args = build_parser().parse_args()
    try:
        begin, end = parse_range(args.bitrate_range)
        floor = max(begin, parse_rate(args.min_rate)) if args.min_rate not in (None, "0") else begin
        max_rate = parse_rate(args.max_rate) if args.max_rate else end
        if max_rate < floor:
            raise HunterError("max rate is below the search floor")
        if (
            min(args.search_time, args.warmup_time, args.final_validation_passes) < 1
            or args.final_time is not None and args.final_time < 1
        ):
            raise HunterError("search, validation, warmup runtimes and validation passes must be positive")
        if min(args.sniff_runtime, args.uniform_trial_runtime, args.max_retries, args.trial_timeout_grace) < 0:
            raise HunterError("sniff and uniform runtimes, retries and timeout grace must be nonnegative")
        if not 0 < args.granularity <= 100:
            raise HunterError("search granularity must be greater than 0 and at most 100 percent")
        if not math.isfinite(args.trial_gap) or args.trial_gap < 0:
            raise HunterError("trial gap must be finite and nonnegative")
        config = {
            "base_cmd": args.base_cmd,
            "range": {"begin": begin, "end": end},
            "floor": floor,
            "ceiling": max(floor, min(end, max_rate)),
            "max_rate": max_rate,
            "disable_upward_search": args.disable_upward_search,
            "max_loss_pct": args.max_loss_pct,
            "sniff_time": args.sniff_runtime,
            "search_time": args.uniform_trial_runtime or args.search_time,
            "final_time": args.uniform_trial_runtime or args.final_time or max(args.search_time, 30),
            "uniform_trial_runtime": args.uniform_trial_runtime,
            "warmup_enabled": args.warmup_enabled,
            "warmup_time": args.warmup_time,
            "max_retries": args.max_retries,
            "trial_gap": args.trial_gap,
            "granularity": args.granularity,
            "rate_tolerance": args.rate_tolerance,
            "runtime_tolerance": args.runtime_tolerance,
            "rate_tolerance_failure": args.rate_tolerance_failure,
            "final_validation_passes": args.final_validation_passes,
            "repeat_final_validation": args.repeat_final_validation,
            "trial_timeout_grace": args.trial_timeout_grace,
            "netdev": args.netdev,
            "netdev_stats_root": args.netdev_stats_root,
            "ethtool_stats": args.ethtool_stats,
            "state_file": args.state_file,
            "result_file": args.result_file,
            "defaults": {
                "sniff_time": 0,
                "search_time": 8,
                "final_time": "max(search-time, 30)",
                "uniform_trial_runtime": 0,
                "warmup_enabled": True,
                "warmup_time": 10,
                "disable_upward_search": False,
                "max_retries": 2,
                "trial_gap": 1.0,
                "granularity": 1.0,
                "rate_tolerance": 5.0,
                "rate_tolerance_failure": "quit",
                "runtime_tolerance": 5.0,
                "final_validation_passes": 1,
                "repeat_final_validation": False,
            },
        }
    except HunterError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 0 if Hunter(config).run() else 1


if __name__ == "__main__":
    sys.exit(main())
