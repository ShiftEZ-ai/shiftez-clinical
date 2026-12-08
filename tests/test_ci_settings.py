"""`.github/ci-settings.json` has one reader, which refuses a missing, unknown or ill-typed key (r54 4.6)."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
from ci_settings import ROOT, load_ci_settings
import job_pool
import nightly_budget

VALID = {"pool": 57, "lanes": ["qa", "design"], "pr_cap_per_lane": 3, "unit_wave": 12, "slow_by_nature": [],
         "budget_increases": [{"what": "PR runs concurrent jobs", "measured_burst": 106,
                               "reason": "Full shard plans until result reuse lands.", "expires": "2027-01-07"}]}


def write(root, data):
    (root / ".github").mkdir(exist_ok=True)
    (root / ".github/ci-settings.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def test_the_repository_settings_are_valid_and_their_consumers_read_them():
    settings = load_ci_settings()
    assert settings == json.loads((ROOT / ".github/ci-settings.json").read_text(encoding="utf-8"))
    assert job_pool.pool() == nightly_budget.JOB_LIMIT == settings["pool"]


def test_valid_settings_load_from_any_root(tmp_path):
    assert load_ci_settings(write(tmp_path, VALID)) == VALID


@pytest.mark.parametrize("key", sorted(VALID))
def test_a_missing_key_is_refused(tmp_path, key):
    with pytest.raises(ValueError, match="must hold exactly"):
        load_ci_settings(write(tmp_path, {name: value for name, value in VALID.items() if name != key}))


def test_an_unknown_key_or_a_non_object_is_refused(tmp_path):
    for data in (VALID | {"pools": 57}, [57]):
        with pytest.raises(ValueError, match="must hold exactly"):
            load_ci_settings(write(tmp_path, data))


@pytest.mark.parametrize(("changes", "message"), [
    ({"pool": 0}, "positive whole"), ({"pool": True}, "positive whole"), ({"pool": "57"}, "positive whole"),
    ({"pr_cap_per_lane": "3"}, "positive whole"), ({"unit_wave": 0}, "positive whole"),
    ({"lanes": []}, "at least one lane"), ({"lanes": ["qa", "qa"]}, "distinct names"),
    ({"lanes": "qa"}, "distinct names"),
    ({"slow_by_nature": [""]}, "distinct names"), ({"slow_by_nature": None}, "distinct names"),
    ({"budget_increases": {}}, "budget increase"),
    ({"budget_increases": [VALID["budget_increases"][0] | {"measured_burst": 57}]}, "above the pool"),
    ({"budget_increases": [VALID["budget_increases"][0] | {"measured_burst": "106"}]}, "above the pool"),
    ({"budget_increases": [VALID["budget_increases"][0] | {"expires": "7 Jan 2027"}]}, "ISO expires"),
    ({"budget_increases": [{key: value for key, value in VALID["budget_increases"][0].items() if key != "reason"}]},
     "reason"),
])
def test_an_ill_typed_value_is_refused(tmp_path, changes, message):
    with pytest.raises(ValueError, match=message):
        load_ci_settings(write(tmp_path, VALID | changes))


@pytest.mark.parametrize("text", [
    '{"pool": false, "pool": 57}',
    '{"budget_increases": [{"expires": "2027-01-07", "expires": "2027-02-07"}]}',
])
def test_a_duplicate_key_is_refused(tmp_path, text):
    write(tmp_path, {})
    (tmp_path / ".github/ci-settings.json").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate settings key"):
        load_ci_settings(tmp_path)
