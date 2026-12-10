"""This project's CI settings (CI standard r54, section 4.6), the one reader of `.github/ci-settings.json`."""

from datetime import date, timedelta
import json
import math
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = Path(".github/ci-settings.json")
SETTING_KEYS = ("pool", "lanes", "pr_cap_per_lane", "unit_wave", "slow_by_nature", "budget_increases")
INCREASE_KEYS = ("what", "measured_burst", "reason", "expires")
PR_PEAK_SCOPE = "PR runs concurrent jobs"
INCREASE_DAYS = 30
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def whole(value):
    return type(value) is int and value > 0


def names(value):
    return (isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
            and len(set(value)) == len(value))


def load_ci_settings(root: Path = ROOT) -> dict:
    """The settings under `root`, refused unless every key is present, known and valid."""
    path = Path(root) / SETTINGS
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != set(SETTING_KEYS):
        raise ValueError(f"{path.name} must hold exactly: {', '.join(SETTING_KEYS)}")
    if not all(whole(data[key]) for key in ("pool", "pr_cap_per_lane", "unit_wave")):
        raise ValueError(f"{path.name}: pool, pr_cap_per_lane and unit_wave must be positive whole numbers")
    if not names(data["lanes"]) or not data["lanes"] or not names(data["slow_by_nature"]):
        raise ValueError(f"{path.name}: lanes and slow_by_nature must list distinct names, with at least one lane")
    rows = data["budget_increases"]
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and set(row) == set(INCREASE_KEYS)
            and all(isinstance(row[key], str) and row[key].strip() for key in ("what", "reason", "expires"))
            and ISO_DATE.fullmatch(row["expires"])
            and type(row["measured_burst"]) in (int, float) and math.isfinite(row["measured_burst"])
            and row["measured_burst"] > 0
            and (row["what"] != PR_PEAK_SCOPE or whole(row["measured_burst"])
                 and row["measured_burst"] > data["pool"]) for row in rows):
        raise ValueError(f"{path.name}: each budget increase needs what, a measured_burst above the pool "
                         "for PR concurrency or a positive limit for another scope, a reason and an ISO expires date")
    if len({row["what"] for row in rows}) != len(rows):
        raise ValueError(f"{path.name}: budget increase scopes must be distinct")
    for row in rows:
        date.fromisoformat(row["expires"])
    return data


def expiry_problem(expires, approved, today):
    end = date.fromisoformat(expires)
    if end < today:
        return f"expired on {expires}"
    if approved > today or end > approved + timedelta(days=INCREASE_DAYS):
        return f"ends more than {INCREASE_DAYS} days ahead of its approval"
    return None
