"""Compact, public-safe timing evidence for the weekly report."""

import json
import math

from canary_evidence import outcome
from latest_reports import artifact_shard, planned_shards, validate_selected_reports
from quarantine_registry import SAFE_NODE, canonical_node
from test_budgets import LAYER_PROPERTY, compare_timings, junit_cases, parse, receipt_reports, slowest_timings, timing_rows

ARTIFACT = "ci-weekly-test-timings-1"
SLOWEST = 10
EXECUTED = {"passed", "failed"}


def execution_evidence(receipts, node_id, trusted_collection, layers):
    rows, outcomes, crashes = [], {}, {}
    for path, hashes in receipt_reports(receipts, trusted_collection=trusted_collection):
        cases, expected = junit_cases(path, hashes)
        for case in cases:
            error = case.find("error")
            if (error is not None and case.find(f"./properties/property[@name='{LAYER_PROPERTY}']") is None
                    and "crashed while running" in (error.get("message", "") + (error.text or ""))):
                node = canonical_node(node_id(case))
                layer = (expected or {}).get(node)
                if layer not in layers:
                    raise ValueError("Worker crash has no trusted test layer: " + node)
                crashes[node] = layer
                continue
            measured = next(timing_rows((case,), node_id, expected))
            rows.append(measured)
            outcomes[measured[0]] = outcome(case)
    return rows, outcomes, crashes


def evidence(plan, directory, receipts, raw, today, node_id, run_id, trusted_collection):
    validate_selected_reports(plan, directory)
    planned = planned_shards(plan)
    observed = {artifact_shard(directory / receipt.relative_to(directory).parts[0]) for receipt in receipts}
    if observed != {("1", shard) for shard in planned} or len(receipts) != len(planned):
        raise ValueError("Complete first-attempt shard receipts are required for weekly timings")
    first_replica = [receipt for receipt in receipts if json.loads(receipt.read_bytes())["replica"] == 1]
    config, listed = parse(raw, today)
    rows, outcomes, crashes = execution_evidence(
        first_replica, node_id, trusted_collection, {row["name"] for row in config["layers"]})
    times, over = compare_timings(rows, raw, today)
    layers = {node: layer for node, layer, _ in rows}
    selected = {name for suites in plan["suites"].values() for shard in suites["shards"] for name in shard["files"]}
    # Setup or teardown errors and skips may breach a cap, but do not prove execution of the test body.
    executed = {node: seconds for node, seconds in times.items() if outcomes[node] in EXECUTED}
    public = {}
    for node, seconds in executed.items():
        # Parameter values and their fingerprints stay out of the weekly report.
        name = node.partition("[")[0]
        if SAFE_NODE.fullmatch(name) and name.partition("::")[0] in selected:
            public[name] = max(seconds, public.get(name, 0))
    breaches = []
    for line in [*over, *(f"{node} (worker crashed, {layer})" for node, layer in sorted(crashes.items()))]:
        node, _, detail = line.partition(" (")
        public_node = node if node in listed else node.partition("[")[0]
        if SAFE_NODE.fullmatch(public_node):
            breaches.append([public_node, "(" + detail])
    return {"run_id": run_id, "attempt": 1, "expected_shards": len(planned), "observed_shards": len(observed),
            "tests": [{"test": name, "seconds": seconds} for name, seconds in slowest_timings(public, SLOWEST)],
            "samples": {node: [layers[node], executed[node], outcomes[node]]
                        for node in sorted(listed.keys() & executed.keys())},
            "breaches": breaches}


def checked_timings(data, run_id):
    if (data["run_id"] != run_id or data["attempt"] != 1 or type(data["expected_shards"]) is not int
            or data["expected_shards"] <= 0 or data["expected_shards"] != data["observed_shards"]):
        raise ValueError("Full first-attempt timing evidence is incomplete")
    tests = data["tests"]
    if not isinstance(tests, list) or len(tests) > SLOWEST:
        raise ValueError("Invalid weekly test timings")
    seen = set()
    for row in tests:
        name, seconds = row["test"], row["seconds"]
        if (not isinstance(name, str) or "[" in name or not SAFE_NODE.fullmatch(name) or name in seen
                or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0):
            raise ValueError("Invalid or non-public weekly test timing")
        seen.add(name)
    return [{"test": row["test"], "seconds": row["seconds"]} for row in tests]


def checked_budget_samples(data, run_id):
    checked_timings(data, run_id)
    samples = data.get("samples", {})
    breaches = data.get("breaches", [])
    if (not isinstance(samples, dict) or not all(
            SAFE_NODE.fullmatch(node) and isinstance(value, list) and len(value) == 3
            and isinstance(value[0], str) and type(value[1]) in (int, float)
            and math.isfinite(value[1]) and value[1] >= 0
            and isinstance(value[2], str) and value[2] in EXECUTED
            for node, value in samples.items())
            or not isinstance(breaches, list) or not all(
                isinstance(row, list) and len(row) == 2 and isinstance(row[0], str) and SAFE_NODE.fullmatch(row[0])
                and isinstance(row[1], str) and row[1].startswith("(") and row[1].endswith(")")
                for row in breaches)):
        raise ValueError("Invalid weekly per-case test timings")
    return {node: [layer, seconds] for node, (layer, seconds, _) in samples.items()}, breaches
