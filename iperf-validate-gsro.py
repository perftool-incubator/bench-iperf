#!/usr/bin/env python3
# -*- mode: python; indent-tabs-mode: nil; python-indent-level: 4 -*-
# vim: autoindent tabstop=4 shiftwidth=4 expandtab softtabstop=4 filetype=python

import argparse
import json
import lzma
from pathlib import Path
import re
import sys


RUN_CONFIG_CANDIDATES = (
    Path("config/rickshaw-run.json.xz"),
    Path("config/rickshaw-run.json"),
    Path("../config/rickshaw-run.json.xz"),
    Path("../config/rickshaw-run.json"),
    Path("rickshaw-run.json.xz"),
    Path("rickshaw-run.json"),
)


def run_config_candidates(run_dir=None):
    if run_dir is None:
        return RUN_CONFIG_CANDIDATES
    config_directory = Path(run_dir).resolve().parent / "config"
    return (
        config_directory / "rickshaw-run.json.xz",
        config_directory / "rickshaw-run.json",
    )


def open_run_config(run_config):
    if run_config.suffix == ".xz":
        return lzma.open(run_config, mode="rt", encoding="utf-8")
    return run_config.open(encoding="utf-8")


def parameter_values(parameter):
    value = parameter.get("val")
    return [] if value is None else [value]


def is_client_parameter(parameter):
    return parameter.get("role", "client") in ("client", "all")


def parameter_id_scope(parameter):
    value = parameter.get("id")
    if value is None:
        return None
    return set(str(value).split("+"))


def expand_id_ranges(ids):
    expanded = set()
    for segment in str(ids).split(","):
        for identifier in segment.split("+"):
            match = re.fullmatch(r"(\d+)-(\d+)", identifier)
            if match:
                expanded.update(
                    str(value)
                    for value in range(int(match.group(1)), int(match.group(2)) + 1)
                )
            elif identifier.isdigit():
                expanded.add(identifier)
    return expanded


def merge_id_values(ids):
    merged = set()
    for value in ids if isinstance(ids, (list, tuple, set)) else [ids]:
        merged.update(expand_id_ranges(value))
    return merged


def engine_client_ids(engine):
    if not isinstance(engine, dict) or engine.get("role") not in ("client", "all"):
        return set()
    return merge_id_values(engine.get("ids", []))


def endpoint_client_ids(endpoints):
    client_ids = set()
    if not isinstance(endpoints, list):
        return client_ids
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        engine_userenvs = endpoint.get("engine-userenvs")
        if isinstance(engine_userenvs, dict):
            endpoint_ids = set()
            for role in ("client", "all"):
                endpoint_ids.update(
                    str(engine_id) for engine_id in (engine_userenvs.get(role) or {})
                )
            if endpoint_ids:
                client_ids.update(endpoint_ids)
                continue
        for container in ("remotes", "pods"):
            for member in endpoint.get(container) or []:
                if not isinstance(member, dict):
                    continue
                for engine in member.get("engines") or []:
                    client_ids.update(engine_client_ids(engine))
    return client_ids


def iperf_bench_ids(run):
    bench_ids = set()
    for benchmark_and_ids in run.get("bench-ids", "").split(","):
        benchmark, separator, ids = benchmark_and_ids.partition(":")
        if separator and benchmark == "iperf":
            bench_ids.update(expand_id_ranges(ids))
    return bench_ids


def iperf_client_ids(run):
    bench_ids = iperf_bench_ids(run)
    endpoint_ids = endpoint_client_ids(run.get("endpoints"))
    if bench_ids:
        scoped_ids = endpoint_ids & bench_ids
        return scoped_ids or bench_ids
    if endpoint_ids and run.get("benchmark", "iperf") == "iperf":
        return endpoint_ids
    return set()


def parameter_applies_to_client(parameter, client_id):
    if parameter.get("benchmark", "iperf") != "iperf":
        return False
    parameter_ids = parameter_id_scope(parameter)
    if client_id is None:
        return parameter_ids is None
    return parameter_ids is None or str(client_id) in parameter_ids


def protocol_values_for_client(parameters, client_id):
    return [
        str(value)
        for parameter in parameters
        if parameter.get("arg") == "protocol"
        and is_client_parameter(parameter)
        and parameter_applies_to_client(parameter, client_id)
        for value in parameter_values(parameter)
    ]


def validate_parameters(parameters, client_ids=None):
    errors = []
    messages = []
    if client_ids is not None:
        client_ids = {str(client_id) for client_id in client_ids}

    for index, parameter in enumerate(parameters, 1):
        if parameter.get("arg") != "gsro":
            continue
        if parameter.get("benchmark", "iperf") != "iperf":
            continue

        role = parameter.get("role", "client")
        if role == "server":
            errors.append(f"parameter {index}: gsro has role 'server'; use client or all")
            continue
        if role not in ("client", "all"):
            errors.append(f"parameter {index}: gsro has unsupported role '{role}'")
            continue

        if role == "all":
            messages.append(
                "parameter "
                f"{index}: gsro uses role 'all'; the server ignores it and the client negotiates "
                "GSO/GRO through the control connection"
            )

        values = parameter_values(parameter)
        if not values:
            errors.append(f"parameter {index}: gsro has no value")
        for value in values:
            if value not in ("true", "false"):
                errors.append(f"parameter {index}: invalid gsro value '{value}': expected true or false")
                continue
            if value == "true":
                gsro_ids = parameter_id_scope(parameter)
                if gsro_ids is None:
                    if client_ids is not None:
                        affected_ids = client_ids
                    else:
                        affected_ids = {
                            identifier
                            for candidate in parameters
                            for identifier in (parameter_id_scope(candidate) or ())
                        }
                        affected_ids.add(None)
                else:
                    affected_ids = gsro_ids
                    if client_ids is not None:
                        affected_ids &= client_ids
                if not affected_ids:
                    continue
                for client_id in affected_ids:
                    protocols = protocol_values_for_client(parameters, client_id)
                    if not protocols or any(protocol != "udp" for protocol in protocols):
                        errors.append(f"parameter {index}: gsro=true requires protocol=udp")
                        break

    return errors, messages


def validate_run(run):
    errors = []
    messages = []
    iterations = run.get("iterations", [])
    client_ids = iperf_client_ids(run) or None
    if not isinstance(iterations, list):
        return ["run iterations must be a list"], messages

    for iteration_index, iteration in enumerate(iterations, 1):
        parameters = iteration.get("params", []) if isinstance(iteration, dict) else []
        if not isinstance(parameters, list):
            errors.append(f"iteration {iteration_index}: params must be a list")
            continue
        iteration_errors, iteration_messages = validate_parameters(parameters, client_ids)
        errors.extend(f"iteration {iteration_index}: {error}" for error in iteration_errors)
        messages.extend(f"iteration {iteration_index}: {message}" for message in iteration_messages)

    return errors, messages


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--run-dir")
    arguments, _ = parser.parse_known_args()
    candidates = run_config_candidates(arguments.run_dir)
    run_config = next((candidate for candidate in candidates if candidate.is_file()), None)
    if run_config is None:
        print(
            "WARNING: no rickshaw run configuration found (looked for "
            + ", ".join(str(candidate) for candidate in candidates)
            + "); skipping gsro pre-validation",
            file=sys.stderr,
        )
        return 0
    try:
        with open_run_config(run_config) as config_file:
            run = json.load(config_file)
    except (OSError, json.JSONDecodeError) as error:
        print(f"ERROR: could not read {run_config}: {error}", file=sys.stderr)
        return 2

    errors, messages = validate_run(run)
    for message in messages:
        print(message)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
