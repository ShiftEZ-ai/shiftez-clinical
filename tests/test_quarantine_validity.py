"""One visible gate for malformed reviewed quarantines."""
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from ci import quarantine_registry
from ci.quarantine_registry import decode_registry, expired_entries, utc_today

from tests.quarantine import entries

FIXTURES = Path(__file__).with_name("fixtures")
MOVED_REGISTRY = FIXTURES / "quarantine_after_migration.json"


def test_reviewed_quarantine_is_valid_and_current():
    today = utc_today()
    registry = entries(Path(__file__).with_name("quarantine.json"), today)
    for row in expired_entries(registry, today):
        print(f"Expired quarantine remains active: {row['nodeid']}, issue {row['issue']}")


def test_the_quarantine_migration_is_an_accepted_move(monkeypatch):
    root = Path(__file__).parents[1]
    monkeypatch.syspath_prepend(str(root / ".github/scripts"))
    import working_policy as policy

    # Freeze the exact inputs and outputs so the proof also works in a squash or shallow checkout.
    raw = (FIXTURES / "known_failures_before_quarantine.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == (
        "26c560ab7d6351edb6935c2e5628914f6a7506534023749aa093934488b28cb5")
    source = json.loads(raw)
    expected = {row["node"]: row["class"] for row in source["fails"] + source["unstable"]}
    new_q = MOVED_REGISTRY.read_bytes()
    new_kf = (FIXTURES / "known_failures_after_quarantine.json").read_bytes()
    assert hashlib.sha256(new_q).hexdigest() == "b4c0f560339d4cccf48d3d6e0bac59ff8cf321e746fceee34a7db6c6b3ec5431"
    assert hashlib.sha256(new_kf).hexdigest() == "21a5511dde774fa6dd9d8ca4f40cb33c7c370ef93a47765c30d72b6070b7aae7"
    import quarantine_evidence as history

    # New unstable additions now need two citations. Keep the historical inputs immutable.
    with pytest.raises(ValueError, match="at least two distinct CI run IDs"):
        policy.quarantine_change(b"[]\n", new_q, raw, new_kf)
    replay = json.loads(new_q)
    for row in replay:
        if row["reason"].startswith("unstable:"):
            row["recovered_runs"] = ["123", "124"]
    with patch.object(history, "require_recovery") as verify:
        policy.quarantine_change(b"[]\n", json.dumps(replay), raw, new_kf, repository="example/repo")
    assert {call.args[1] for call in verify.call_args_list} == {node for node, kind in expected.items() if kind == "unstable"}
    assert policy.removal_only(raw, new_kf)
    assert {row["nodeid"]: row["reason"].partition(":")[0] for row in json.loads(new_q)} == expected
    assert json.loads(new_kf) == {**source, "fails": [], "unstable": []}


def test_the_quarantine_migration_counts_each_class():
    rows = json.loads(MOVED_REGISTRY.read_bytes())
    counts = Counter(row["reason"].partition(":")[0] for row in rows)
    assert counts == {"baseline": 346, "baseline-error": 26, "unstable": 33}
    assert sum(row["blocker"] for row in rows) == 0


def registry_row(name, issue, *, expires="2000-01-02", kind="baseline", blocker=False):
    return {"nodeid": f"tests/test_example.py::test_{name}", "reason": f"{kind}: reviewed",
            "owner": "maintainers", "issue": issue, "blocker": blocker,
            "added": "2000-01-01", "expires": expires}


@pytest.mark.parametrize("value", ["", "20260101", "2026-W01-4", "2026-02-30"])
def test_allowance_date_rejects_invalid_or_noncanonical_input(monkeypatch, value):
    monkeypatch.setenv("CI_ALLOWANCE_DATE", value)
    with pytest.raises(ValueError, match="Invalid CI allowance date"):
        utc_today()


@pytest.mark.parametrize(("pinned", "accepted"), [
    ("2026-01-03", True),
    ("2026-01-02", True),
    ("2026-01-01", False),
    ("2026-01-04", False),
], ids=["today", "yesterday", "two-days-old", "future"])
def test_allowance_date_is_bounded_by_the_utc_clock(monkeypatch, pinned, accepted):
    monkeypatch.setattr(quarantine_registry, "utc_calendar_date", lambda: date(2026, 1, 3))
    monkeypatch.setenv("CI_ALLOWANCE_DATE", pinned)
    if accepted:
        assert utc_today() == date.fromisoformat(pinned)
    else:
        with pytest.raises(ValueError, match="CI allowance date must be today or yesterday in UTC"):
            utc_today()


def test_quarantine_report_groups_expiry_classes_and_blockers(tmp_path):
    registry = tmp_path / "quarantine.json"
    registry.write_text(json.dumps([
        registry_row("a", 19, blocker=True),
        registry_row("b", 2, kind="unstable"),
        registry_row("c", 19),
        registry_row("d", 2, expires="2099-01-01", kind="unstable", blocker=True),
    ]), encoding="utf-8")
    script = Path(__file__).parents[1] / "ci/quarantine_report.py"
    result = subprocess.check_output([sys.executable, str(script), str(registry)], text=True)
    assert result.splitlines() == [
        "Expired quarantine entries by issue: #2: 1 node, #19: 2 nodes",
        "Quarantine entries by class: baseline: 2, unstable: 2",
        "Release blockers in quarantine: 2",
    ]


def test_quarantine_reader_preserves_reviewed_flake_evidence():
    row = {**registry_row("flake", 2, kind="unstable"), "recovered_runs": ["123456"]}
    today = date(2000, 1, 2)
    assert decode_registry(json.dumps([row]), today) == {row["nodeid"]: row}
    for run in ("latest", "\u0661\u0662\u0663"):
        with pytest.raises(ValueError, match="numeric run IDs"):
            decode_registry(json.dumps([{**row, "recovered_runs": [run]}]), today)
