"""Shared test-layer configuration and timing rules for pytest and CI."""
from datetime import date, timedelta
from fnmatch import fnmatchcase
import hashlib
import json
import math
from typing import NamedTuple
import xml.etree.ElementTree as ET

if __package__:
    from .quarantine_registry import SAFE_NODE, canonical_node
else:
    from quarantine_registry import SAFE_NODE, canonical_node


BUDGET_PATH = ".github/test-budgets.json"
LAYER_PROPERTY = "test_budget_layer"
ALLOWANCE_DAYS = 30
INCREASE_LABEL = "ci-budget-increase"
LAYER_FIELDS = ("name", "cap_seconds", "timeout_seconds", "markers", "fixtures", "paths")
SELECTOR_FIELDS = ("markers", "fixtures", "paths")
PROTECTED_LAYERS = [
    dict(zip(LAYER_FIELDS, row)) for row in (
        ("browser", 60, 120, ["browser"], [], []),
        ("database", 5, 60, ["postgres", "database"],
         ["database_template", "migration_url", "db_actor", "sqlite_statement_timeout"], []),
        ("component", 2, 15, [], ["client_modules"], ["tests/test_api_*.py", "tests/test_client_*.py"]),
        ("unit", 0.5, 10, [], [], []),
    )
]


class SlowCase(NamedTuple):
    layer: str
    maximum: float
    samples: int
    cap: float
    expires: str


def valid_selectors(values):
    return (isinstance(values, list) and all(isinstance(value, str) and value.strip() for value in values)
            and len(set(values)) == len(values))


def parse(raw, today):
    data = json.loads(raw)
    if set(data) != {"schema", "layers", "seeded_on", "slow"} or data["schema"] != 1:
        raise ValueError("Expected test-budget schema 1")
    layers = data["layers"]
    if (not isinstance(layers, list) or not layers or any(
            not isinstance(row, dict) or set(row) != set(LAYER_FIELDS)
            or not isinstance(row["name"], str) or not row["name"].strip()
            or not all(valid_selectors(row[key]) for key in SELECTOR_FIELDS)
            or not all(type(row[key]) in (int, float) and math.isfinite(row[key])
                       for key in ("cap_seconds", "timeout_seconds"))
            or not (0 < row["cap_seconds"] < row["timeout_seconds"]) for row in layers)
            or len({row["name"] for row in layers}) != len(layers)
            or [bool(row["markers"] or row["fixtures"] or row["paths"]) for row in layers]
               != [True] * (len(layers) - 1) + [False]):
        raise ValueError("Expected distinct test layers followed by one fallback")
    seeded_on = date.fromisoformat(data["seeded_on"])
    if seeded_on > today or seeded_on.isoformat() != data["seeded_on"]:
        raise ValueError("Invalid test-budget seed date")
    by_layer = {row["name"]: row for row in layers}
    slow = {}
    for node, *values in data["slow"]:
        case = SlowCase(*values)
        if (not SAFE_NODE.fullmatch(node) or node in slow or case.layer not in by_layer
                or type(case.samples) is not int or case.samples < 1
                or not all(type(value) in (int, float) and math.isfinite(value) and value > 0
                           for value in (case.maximum, case.cap))):
            raise ValueError("Invalid or duplicate slow test entry: " + node)
        layer = by_layer[case.layer]
        expires = date.fromisoformat(case.expires)
        if (expires.isoformat() != case.expires or not seeded_on < expires <= today + timedelta(days=ALLOWANCE_DAYS)
                or not layer["cap_seconds"] <= case.cap <= min(layer["timeout_seconds"], initial_cap(layer, case.maximum))):
            raise ValueError("Invalid cap or expiry for slow test: " + node)
        slow[node] = case
    if list(slow) != sorted(slow):
        raise ValueError("Slow test entries must be sorted by node")
    return data, slow


def load(raw, today):
    data, slow = parse(raw, today)
    active = {node: case for node, case in slow.items() if case.expires > today.isoformat()}
    return data["layers"], active


def collection_layers(raw, today):
    data, _ = parse(raw, today)
    if data["layers"] != PROTECTED_LAYERS:
        raise ValueError("Test budget layers differ from protected limits or selectors")
    return PROTECTED_LAYERS


def allow_budget_change(before_raw, after_raw, today, *, allow_additions=False):
    if after_raw is None:
        return False
    after, current = parse(after_raw, today)
    layers = {layer["name"]: layer for layer in after["layers"]}

    def cap_matches(case):
        layer = layers[case.layer]
        return (case.maximum > layer["cap_seconds"]
                and case.cap == min(layer["timeout_seconds"], initial_cap(layer, case.maximum)))

    if before_raw is None:
        expiry = (date.fromisoformat(after["seeded_on"]) + timedelta(days=ALLOWANCE_DAYS)).isoformat()
        return after["layers"] == PROTECTED_LAYERS and bool(current) and expiry > today.isoformat() and all(
            case.expires == expiry and cap_matches(case) for case in current.values())
    before, previous = parse(before_raw, today)
    if {key: value for key, value in before.items() if key != "slow"} != {
            key: value for key, value in after.items() if key != "slow"}:
        return False
    for node, case in current.items():
        prior = previous.get(node)
        if prior is None:
            if not allow_additions or case.expires <= today.isoformat() or not cap_matches(case):
                return False
        elif case._replace(cap=prior.cap) != prior or case.cap > prior.cap:
            return False
    return current != previous


def layer_for(layers, path, markers, fixtures):
    for layer in layers:
        if (markers.intersection(layer["markers"]) or fixtures.intersection(layer["fixtures"])
                or any(fnmatchcase(path, pattern) for pattern in layer["paths"])
                or not (layer["markers"] or layer["fixtures"] or layer["paths"])):
            return layer
    raise ValueError("Test layer fallback is missing for " + path)


def p95(samples):
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def initial_cap(layer, maximum):
    return math.ceil(max(layer["cap_seconds"], maximum * 1.5) * 2) / 2


def tighten_budgets(raw, samples, today):
    """Produce shrink-only recommendations from seven days of hosted samples."""
    data, current = parse(raw, today)
    floors = {layer["name"]: layer["cap_seconds"] for layer in data["layers"]}
    for node, case in current.items():
        durations = samples.get(node, [])
        if len(durations) >= 5:
            if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in durations):
                raise ValueError("Invalid weekly timing evidence: " + node)
            cap = min(case.cap, max(floors[case.layer], p95(durations) * 1.25))
            current[node] = case._replace(cap=cap)
    return {**data, "slow": [[node, *case] for node, case in current.items()]}


def slowest_timings(rows, count):
    return sorted(rows.items(), key=lambda row: (-row[1], row[0]))[:count]


def slowest_summary(rows, count):
    ordered = slowest_timings(rows, count)
    heading = f"### Slowest {len(ordered)} tests (setup + call + teardown)"
    return (f"\n{heading}\n\n| Test | Seconds |\n| --- | ---: |\n"
            + "".join(f"| `{node.replace('|', '&#124;')}` | {seconds:.3f} |\n" for node, seconds in ordered))


def timing_rows(cases, node_id, expected_layers=None):
    for case in cases:
        node = canonical_node(node_id(case))
        kinds = case.findall(f"./properties/property[@name='{LAYER_PROPERTY}']")
        seconds = float(case.attrib["time"])
        if len(kinds) != 1 or not kinds[0].get("value") or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Missing or invalid timing evidence: " + node)
        kind = kinds[0].attrib["value"]
        if expected_layers is not None and expected_layers.get(node) != kind:
            raise ValueError("Reported test layer differs from trusted collection: " + node)
        yield node, kind, seconds


def compare_timings(rows, raw, today):
    layers, allowed = load(raw, today)
    caps = {row["name"]: row["cap_seconds"] for row in layers}
    samples, node_layers = {}, {}
    for node, kind, seconds in rows:
        if kind not in caps or node_layers.setdefault(node, kind) != kind:
            raise ValueError("Invalid or inconsistent test layer: " + node)
        samples.setdefault(node, []).append(seconds)
    elapsed = {node: p95(seconds) for node, seconds in samples.items()}
    limits = {
        node: allowed[node].cap if node in allowed and allowed[node].layer == kind else caps[kind]
        for node, kind in node_layers.items()
    }
    over = sorted((node for node, seconds in elapsed.items() if seconds > limits[node]),
                  key=lambda node: (-elapsed[node], node))
    return elapsed, [
        f"{node} ({elapsed[node]:g} s > {limits[node]:g} s, {node_layers[node]})" for node in over
    ]


def junit_cases(path, hashes=None):
    expected = None
    if hashes is not None:
        sidecar = path.with_suffix(".collection.layers.json")
        if not sidecar.is_file() or sidecar.is_symlink() or sidecar.name not in hashes:
            raise ValueError("Missing trusted timing layers")
        source = sidecar.read_bytes()
        if hashlib.sha256(source).hexdigest() != hashes[sidecar.name]:
            raise ValueError("Changed trusted timing layers")
        expected = json.loads(source)
    return ET.parse(path).iter("testcase"), expected


def junit_timings(path, node_id, hashes=None):
    cases, expected = junit_cases(path, hashes)
    return timing_rows(cases, node_id, expected)


def receipt_reports(receipts, *, trusted_collection):
    for receipt in sorted(receipts):
        for report in json.loads(receipt.read_bytes())["reports"]:
            yield receipt.parent / report["file"], report["sha256"] if trusted_collection else None


def receipt_timings(receipts, node_id, *, trusted_collection):
    return (
        row for path, hashes in receipt_reports(receipts, trusted_collection=trusted_collection)
        for row in junit_timings(path, node_id, hashes)
    )


def report_timings(receipts, raw, today, node_id, *, trusted_collection=False, qualify_seed=False):
    if qualify_seed and not trusted_collection:
        raise ValueError("The initial test budget requires trusted collection evidence")
    if qualify_seed and not allow_budget_change(None, raw, today):
        raise ValueError("Initial test budget must use the protected layer limits and selectors and measured seed caps")
    rows = list(receipt_timings(receipts, node_id, trusted_collection=trusted_collection))
    if qualify_seed:
        _, slow = parse(raw, today)
        observed = {node: kind for node, kind, _ in rows}
        mismatched = sorted(node for node, case in slow.items() if observed.get(node) != case.layer)
        if not slow or mismatched:
            raise ValueError(f"Initial seed does not match trusted collection ({len(mismatched)} rows): "
                             + ", ".join(mismatched[:10]))
    return compare_timings(rows, raw, today)


def check_reports(receipts, raw, today, node_id, *, count=0, trusted_collection=False, qualify_seed=False):
    elapsed, over = report_timings(receipts, raw, today, node_id, trusted_collection=trusted_collection,
                                   qualify_seed=qualify_seed)
    return slowest_summary(elapsed, count) if count else "", over
