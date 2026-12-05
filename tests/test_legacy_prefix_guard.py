"""Keep the retiring prefix from spreading while existing readers transition."""
import json
import os
from pathlib import Path
import re
import subprocess

from scripts.system_command import LEGACY_PREFIX


ROOT = Path(__file__).resolve().parents[1]
HISTORICAL_MIGRATION = "migrations/versions/0109_fair_share_dials.py"


def excess_occurrences(root, baseline):
    result = subprocess.run(
        ["git", "grep", "-a", "-i", "-l", "-z", "-F", "-e", LEGACY_PREFIX,
         "--", ".", ":(exclude)" + HISTORICAL_MIGRATION],
        cwd=root, capture_output=True,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("Git could not scan tracked files for the legacy prefix")
    needle = LEGACY_PREFIX.lower().encode()
    excess = {}
    for raw in result.stdout.split(b"\0"):
        if raw:
            path = os.fsdecode(raw)
            count = (root / path).read_bytes().lower().count(needle)
            if count > baseline.get(path, 0):
                excess[path] = count
    return excess


def test_tracked_files_stay_within_legacy_prefix_baseline():
    # The baseline may only shrink and must retain just the defining module in the final step.
    baseline = json.loads(Path(__file__).with_name("legacy_prefix_baseline.json").read_text(encoding="utf-8"))
    excess = excess_occurrences(ROOT, baseline)
    details = [f"{path}: {count}" for path, count in sorted(excess.items())]
    assert not excess, re.sub(re.escape(LEGACY_PREFIX), "[legacy prefix]", ", ".join(details), flags=re.IGNORECASE)


def test_legacy_prefix_guard_rejects_new_files_and_raised_counts(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    existing = tmp_path / "existing.txt"
    existing.write_text(LEGACY_PREFIX, encoding="utf-8")
    subprocess.run(["git", "add", "existing.txt"], cwd=tmp_path, check=True, capture_output=True)
    planted = tmp_path / "planted.txt"
    planted.write_text(LEGACY_PREFIX, encoding="utf-8")
    baseline = {"existing.txt": 1}
    assert excess_occurrences(tmp_path, baseline) == {}

    subprocess.run(["git", "add", "planted.txt"], cwd=tmp_path, check=True, capture_output=True)
    existing.write_text(f"{LEGACY_PREFIX} {LEGACY_PREFIX.upper()}", encoding="utf-8")
    assert excess_occurrences(tmp_path, baseline) == {"existing.txt": 2, "planted.txt": 1}
