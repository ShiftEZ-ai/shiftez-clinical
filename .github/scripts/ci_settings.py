"""Load and validate this project's CI settings."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = Path(".github/ci-settings.json")
SETTING_KEYS = ("pool", "lanes", "pr_cap_per_lane", "unit_wave", "slow_by_nature")


def whole(value):
    return type(value) is int and value > 0


def names(value):
    return (isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)
            and len(set(value)) == len(value))


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate settings key: " + key)
        result[key] = value
    return result


def load_ci_settings(root: Path = ROOT) -> dict:
    """The settings under `root`, refused unless every key is present, known and valid."""
    path = Path(root) / SETTINGS
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict) or set(data) != set(SETTING_KEYS):
        raise ValueError(f"{path.name} must hold exactly: {', '.join(SETTING_KEYS)}")
    if not all(whole(data[key]) for key in ("pool", "pr_cap_per_lane", "unit_wave")):
        raise ValueError(f"{path.name}: pool, pr_cap_per_lane and unit_wave must be positive whole numbers")
    if not names(data["lanes"]) or not data["lanes"] or not names(data["slow_by_nature"]):
        raise ValueError(f"{path.name}: lanes and slow_by_nature must list distinct names, with at least one lane")
    return data
