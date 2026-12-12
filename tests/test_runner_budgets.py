"""The collection, policy and hosted timing checks share one test budget."""
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import pytest

from ci.test_budgets import (ALLOWANCE_DAYS, LAYER_PROPERTY, allow_budget_change, check_reports,
                             initial_cap, layer_for, load, tighten_budgets)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
sys.path.insert(0, str(ROOT / "ci"))
TODAY = date(2026, 11, 16)
EXPIRY = (TODAY + timedelta(days=ALLOWANCE_DAYS)).isoformat()
NODE = "tests/test_example.py::test_measured"


def sample_registry(*entries, today=TODAY):
    layers = [
        ("browser", 60, 120, ["browser"], [], []),
        ("database", 5, 60, ["postgres", "database"],
         ["database_template", "migration_url", "db_actor", "sqlite_statement_timeout"], []),
        ("component", 2, 15, [], ["client_modules"], ["tests/test_api_*.py", "tests/test_client_*.py"]),
        ("unit", 0.5, 10, [], [], []),
    ]
    fields = ("name", "cap_seconds", "timeout_seconds", "markers", "fixtures", "paths")
    return json.dumps({"schema": 1, "layers": [dict(zip(fields, row)) for row in layers],
                       "seeded_on": today.isoformat(), "slow": entries}).encode()


@pytest.mark.parametrize(("path", "markers", "fixtures", "kind"), [
    ("tests/test_example.py", set(), set(), "unit"),
    ("tests/test_api_example.py", set(), set(), "component"),
    ("tests/test_example.py", set(), {"client_modules"}, "component"),
    ("tests/test_client_example.py", {"postgres"}, set(), "database"),
    ("tests/test_example.py", set(), {"database_template"}, "database"),
    ("tests/test_example.py", set(), {"migration_url"}, "database"),
    ("tests/test_example.py", {"database"}, set(), "database"),
    ("tests/test_example.py", {"browser", "postgres"}, {"client_modules"}, "browser"),
])
def test_layer_order(path, markers, fixtures, kind):
    layers, _ = load(sample_registry(), TODAY)
    assert layer_for(layers, path, markers, fixtures)["name"] == kind


def slow_case(node, cap, *, maximum=12, expiry=EXPIRY):
    return [node, "unit", maximum, 2, cap, expiry]


def test_slow_entries_expire_and_cannot_be_extended():
    other = "tests/test_example.py::test_second"
    before = sample_registry(slow_case(NODE, 9), slow_case(other, 3, maximum=2))
    after = sample_registry(slow_case(NODE, 8))
    assert allow_budget_change(before, after, TODAY)
    assert not allow_budget_change(after, before, TODAY)
    assert not allow_budget_change(after, before, TODAY, allow_additions=True)
    assert not allow_budget_change(before, sample_registry(slow_case(NODE, 10)), TODAY)
    assert not allow_budget_change(before, json.dumps({
        **json.loads(after), "seeded_on": (TODAY + timedelta(days=1)).isoformat(),
    }).encode(), TODAY + timedelta(days=1))
    assert load(after, TODAY + timedelta(days=ALLOWANCE_DAYS - 1))[1][NODE].cap == 8
    assert load(after, TODAY + timedelta(days=ALLOWANCE_DAYS))[1] == {}


def test_new_slow_case_requires_approved_increase_and_valid_expiry():
    empty = sample_registry()
    added = sample_registry(slow_case(NODE, 10))
    assert not allow_budget_change(empty, added, TODAY)
    assert allow_budget_change(empty, added, TODAY, allow_additions=True)
    assert not allow_budget_change(empty, sample_registry(slow_case(NODE, 9)), TODAY, allow_additions=True)
    assert not allow_budget_change(None, sample_registry(slow_case(NODE, 9)), TODAY)
    expired = sample_registry(slow_case(NODE, 10, expiry=EXPIRY))
    assert not allow_budget_change(empty, expired, TODAY + timedelta(days=ALLOWANCE_DAYS), allow_additions=True)
    with pytest.raises(ValueError, match="Invalid cap or expiry"):
        allow_budget_change(empty, sample_registry(slow_case(NODE, 10.5)), TODAY, allow_additions=True)


def test_weekly_budget_tightens_with_five_samples():
    budget = sample_registry(slow_case(NODE, 10))
    assert initial_cap({"cap_seconds": 0.5}, 0.8) == 1.5
    assert tighten_budgets(budget, {NODE: [2, 3, 4, 5]}, TODAY)["slow"][0][4] == 10
    tightened = tighten_budgets(budget, {NODE: [2, 3, 4, 5, 6]}, TODAY)
    assert tightened["slow"][0][4] == 7.5
    assert allow_budget_change(budget, json.dumps(tightened).encode(), TODAY)


def test_report_uses_per_node_p95_and_only_current_exemptions(tmp_path):
    from canary_evidence import node

    for shard, (first, second) in enumerate(((0.3, 1.1), (0.6, 1.2))):
        folder = tmp_path / str(shard)
        folder.mkdir()
        layer_receipt = folder / "junit.collection.layers.json"
        layer_data = json.dumps({NODE: "unit", "tests/test_example.py::test_second": "unit"}).encode()
        layer_receipt.write_bytes(layer_data)
        (folder / "shard-receipt.json").write_text(json.dumps({
            "reports": [{"file": "junit.xml", "sha256": {layer_receipt.name: hashlib.sha256(layer_data).hexdigest()}}]
        }))
        root = ET.Element("testsuite")
        for name, seconds in (("test_measured", first), ("test_second", second)):
            case = ET.SubElement(root, "testcase", classname="tests.test_example", name=name, time=str(seconds))
            ET.SubElement(ET.SubElement(case, "properties"), "property", name=LAYER_PROPERTY, value="unit")
        ET.ElementTree(root).write(folder / "junit.xml")
    registry = sample_registry(slow_case(NODE, 0.6, maximum=0.6))
    receipts = tuple(tmp_path.rglob("shard-receipt.json"))
    summary, over = check_reports(receipts, registry, TODAY, node, count=1, trusted_collection=True)
    assert "Slowest 1 tests" in summary and "test_second" in summary and "test_measured" not in summary
    assert over == ["tests/test_example.py::test_second (1.2 s > 0.5 s, unit)"]
    _, regressed = check_reports(receipts, sample_registry(slow_case(NODE, 0.55, maximum=0.6)), TODAY, node)
    assert regressed[-1] == NODE + " (0.6 s > 0.55 s, unit)"
    _, expired = check_reports(receipts, registry, TODAY + timedelta(days=ALLOWANCE_DAYS), node)
    assert expired[-1] == NODE + " (0.6 s > 0.5 s, unit)"
    (folder / "junit.xml").write_text('<testsuite><testcase classname="tests.test_example" name="test_measured" time="1"/></testsuite>')
    with pytest.raises(ValueError, match="Missing or invalid timing evidence"):
        check_reports(receipts, registry, TODAY, node)
    layer_receipt.write_text("{}")
    with pytest.raises(ValueError, match="Changed trusted timing layers"):
        check_reports(receipts, registry, TODAY, node, trusted_collection=True)


def test_rollout_requires_a_sealed_collected_layer_for_every_seed_row(tmp_path):
    from canary_evidence import node

    receipt = tmp_path / "shard-receipt.json"
    sidecar = tmp_path / "junit.collection.layers.json"
    sidecar.write_text(json.dumps({NODE: "unit"}))
    receipt.write_text(json.dumps({"reports": [{"file": "junit.xml", "sha256": {
        sidecar.name: hashlib.sha256(sidecar.read_bytes()).hexdigest(),
    }}]}))
    (tmp_path / "junit.xml").write_text(
        '<testcase classname="tests.test_example" name="test_measured" time="0.4">'
        '<properties><property name="test_budget_layer" value="unit"/></properties></testcase>')
    seed = sample_registry(slow_case(NODE, 10))
    assert check_reports([receipt], seed, TODAY, node, trusted_collection=True, qualify_seed=True)[1] == []
    with pytest.raises(ValueError, match="requires trusted collection"):
        check_reports([receipt], seed, TODAY, node, qualify_seed=True)
    other = "tests/test_other.py::test_uncollected"
    with pytest.raises(ValueError, match="does not match trusted collection"):
        check_reports([receipt], sample_registry(slow_case(other, 10)), TODAY, node,
                      trusted_collection=True, qualify_seed=True)
    wrong_layer = sample_registry([NODE, "database", 12, 2, 18, EXPIRY])
    with pytest.raises(ValueError, match="does not match trusted collection"):
        check_reports([receipt], wrong_layer, TODAY, node, trusted_collection=True, qualify_seed=True)
