"""Trusted collection recorder. Candidate plugins still execute; this is a tripwire."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci"))
from quarantine_registry import canonical_node, utc_today
from test_budgets import BUDGET_PATH, collection_layers, layer_for


def pytest_collection_finish(session):
    target = os.environ.get("TRUSTED_COLLECTION_OUTPUT")
    if target:
        census = Path(target)
        census.write_text(json.dumps(sorted(item.nodeid for item in session.items)) + "\n", encoding="utf-8")
        budget = session.config.rootpath / BUDGET_PATH
        if budget.is_file():
            layers = collection_layers(budget.read_bytes(), utc_today())
            selected = {}
            for item in session.items:
                if not item.nodeid.startswith("tests/"):
                    continue
                path = item.path.relative_to(session.config.rootpath).as_posix()
                layer = layer_for(layers, path, {mark.name for mark in item.iter_markers()}, set(item.fixturenames))
                node = canonical_node(item.nodeid)
                timeout = item.get_closest_marker("timeout")
                if (not timeout or not timeout.args or type(timeout.args[0]) not in (int, float)
                        or not 0 < timeout.args[0] <= layer["timeout_seconds"]
                        or timeout.kwargs.get("method") != "thread" or timeout.kwargs.get("func_only") is not False):
                    raise ValueError("Missing or invalid whole-test timeout: " + node)
                selected[node] = layer["name"]
            census.with_suffix(".layers.json").write_text(json.dumps(selected, sort_keys=True) + "\n", encoding="utf-8")
