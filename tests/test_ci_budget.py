"""The budget-increase gate, using synthetic Git and Actions inputs."""

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import ci_budget  # noqa: E402
from tests.test_runner_budgets import sample_registry

TODAY = date(2026, 12, 8)
START = datetime(2026, 12, 8, 9, tzinfo=timezone.utc)
EXCEPTION = "Budget reason: measured need\nBudget cost: two jobs\nBudget expires: 2026-12-30\n"


@pytest.mark.parametrize(("old", "new", "raised"), [
    ({"pool": 57}, {"pool": 58}, [58]),
    ({"pool": 57, "pr_cap_per_lane": 3}, {"pool": 57, "pr_cap_per_lane": 4}, [4]),
    ({"pool": 57}, {"pool": 40}, []),
    ({"pool": 57}, {"pool": 57, "preview": False}, []),
    ({"jobs": {"test": {"budget": 12}}}, {"jobs": {"test": {"budget": 14}}}, [14]),
])
def test_raised_limits(old, new, raised):
    assert [value for _, value in ci_budget.raised_limits(old, new)] == raised


def test_test_budgets_reorder_remove_add_and_extend():
    first = {"test": "tests/test_a.py::one", "seconds": 9, "expires": "2026-12-20"}
    second = {"test": "tests/test_b.py::two", "seconds": 4, "expires": "2026-12-21"}
    assert list(ci_budget.raised_limits([first, second], [second])) == []
    assert list(ci_budget.raised_limits([first, second], [second, first])) == []
    assert [value for _, value in ci_budget.raised_limits([second], [first, second])] == [9, "2026-12-20"]
    assert [value for _, value in ci_budget.raised_limits([first], [{**first, "expires": "2026-12-22"}])] == [
        "2026-12-22"
    ]


def exception(**fields):
    return {"what": "workflow peak", "reason": "test measurement", "measured_burst": 60,
            "expires": "2026-12-22", **fields}


@pytest.mark.parametrize(("previous", "proposed", "raised"), [
    ([], [exception()], True),
    ([exception()], [exception(), exception()], True),
    ([exception()], [exception(what="a second scope")], True),
    ([exception()], [exception(expires="2026-12-23")], True),
    ([exception()], [exception(measured_burst=61)], True),
    ([exception()], [exception(reason="corrected wording")], True),
    ([exception()], [exception(measured_burst=59, expires="2026-12-20")], True),
    ([exception(), exception(expires="2026-12-19")], [exception(expires="2026-12-19"), exception()], False),
    ([exception()], [], False),
])
def test_exception_additions_and_extensions(previous, proposed, raised):
    assert bool(list(ci_budget.added_exceptions(previous, proposed))) is raised


def pull_request(labels=(ci_budget.INCREASE_LABEL,), body=EXCEPTION):
    return {"head": "synthetic-head", "labels": [{"name": name} for name in labels], "body": body}


def record_text(row):
    return "Budget record: " + json.dumps(row)


VALID_RECORD = record_text(exception())


@pytest.mark.parametrize(("pr", "fragments"), [
    (pull_request(labels=()), ["Apply the ci-budget-increase label"]),
    (pull_request(body=VALID_RECORD), []),
    (pull_request(body=record_text(exception(expires="2027-01-07"))), ["exact Budget record"]),
    (pull_request(body=record_text(exception(reason="different reason"))), ["exact Budget record"]),
    (pull_request(body=record_text(exception(measured_burst=61))), ["exact Budget record"]),
    (pull_request(body=record_text(exception(what="different scope"))), ["exact Budget record"]),
    (pull_request(body=VALID_RECORD + "\n" + VALID_RECORD), ["exact Budget record"]),
    (pull_request(body="<!--\n" + VALID_RECORD + "\n-->"), ["exact Budget record"]),
    (pull_request(body="```\n" + VALID_RECORD + "\n```"), ["exact Budget record"]),
])
def test_label_and_visible_bounded_reason_cost_and_expiry(pr, fragments):
    problems = ci_budget.exception_problems(pr, {"workflow peak": exception()}, {})
    assert len(problems) == len(fragments)
    assert all(fragment in problem for fragment, problem in zip(fragments, problems))


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test" + "@example.invalid",
                                    "-c", "core.hooksPath=/dev/null", *args], cwd=repo, text=True,
                                   env={**os.environ, "GIT_COMMITTER_DATE": START.isoformat(),
                                        "GIT_AUTHOR_DATE": START.isoformat()}).strip()


def settings(**values):
    return {"pool": 57, "lanes": ["ci"], "pr_cap_per_lane": 3, "unit_wave": 12,
            "slow_by_nature": [], "budget_increases": [], **values}


def reviewed(*rows):
    return pull_request(body="\n".join("Budget record: " + json.dumps(row) for row in rows))


@pytest.fixture
def budget_repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "--quiet")
    (tmp_path / ".github").mkdir()
    settings_path = tmp_path / ci_budget.SETTINGS
    settings_path.write_text(json.dumps(settings()), encoding="utf-8")
    git(tmp_path, "add", "--all")
    git(tmp_path, "commit", "--quiet", "--no-gpg-sign", "-m", "Base")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"number": 7, "pull_request": {"head": {"sha": "synthetic-head"},
                                                              "labels": pull_request()["labels"]}}),
                     encoding="utf-8")

    def change(path, proposed, pr, *, base_settings=None, approved=TODAY, today=TODAY):
        if base_settings is not None:
            settings_path.write_text(json.dumps(base_settings), encoding="utf-8")
            git(tmp_path, "add", ci_budget.SETTINGS)
            git(tmp_path, "commit", "--quiet", "--amend", "--no-gpg-sign", "--no-edit")
        if path == ci_budget.SETTINGS:
            proposed = settings(**proposed)
        raw = proposed if isinstance(proposed, str) else json.dumps(proposed)
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(raw, encoding="utf-8")
        git(tmp_path, "add", path)
        git(tmp_path, "commit", "--quiet", "--no-gpg-sign", "--allow-empty", "-m", "Head")

        def live(endpoint, _jq):
            assert endpoint == "repos/owner/repo/pulls/7"
            return [pr]

        monkeypatch.setattr(ci_budget, "gh", live)
        monkeypatch.setattr(ci_budget, "approval_date", lambda *_args: approved)
        return ci_budget.check_increase("HEAD~1", "HEAD", event, today)

    return change


@pytest.mark.parametrize(("path", "data", "pr", "result"), [
    (ci_budget.SETTINGS, {"pool": 58}, pull_request(labels=()), 1),
    (ci_budget.SETTINGS, {"pool": 58}, pull_request(), 1),
    (ci_budget.SETTINGS, {"pool": 40}, pull_request(labels=()), 0),
    (ci_budget.SETTINGS, {"pool": 57, "budget_increases": [exception()]}, pull_request(labels=()), 1),
    (ci_budget.SETTINGS, {"pool": 57, "budget_increases": [exception(expires="2027-01-08")]}, pull_request(), 1),
])
def test_gate_compares_git_trees_and_checks_the_current_label(budget_repo, path, data, pr, result):
    assert budget_repo(path, data, pr) == result


def test_gate_refuses_results_for_a_different_live_pr_head(budget_repo):
    with pytest.raises(ValueError, match="head has changed"):
        budget_repo(ci_budget.SETTINGS, {"pool": 58}, {**pull_request(), "head": "changed-head"})


def test_initial_seed_binds_protected_limits_without_per_test_approvals(budget_repo):
    node = "tests/test_sample.py::test_case"
    expiry = (TODAY + timedelta(days=30)).isoformat()
    seed = json.loads(sample_registry([node, "unit", 2, 2, 3, expiry], today=TODAY))
    assert budget_repo(ci_budget.TEST_BUDGETS, seed, pull_request(labels=())) == 0


@pytest.mark.parametrize(("field", "value"), [("cap_seconds", 1), ("timeout_seconds", 11)])
def test_initial_seed_cannot_set_its_own_layer_limits(budget_repo, field, value):
    node = "tests/test_sample.py::test_case"
    expiry = (TODAY + timedelta(days=30)).isoformat()
    seed = json.loads(sample_registry([node, "unit", 2, 2, 3, expiry], today=TODAY))
    seed["layers"][-1][field] = value
    with pytest.raises(ValueError, match="protected layer limits"):
        budget_repo(ci_budget.TEST_BUDGETS, seed, pull_request())


def test_initial_seed_cannot_reclassify_unit_tests_as_browser_tests(budget_repo):
    node = "tests/test_sample.py::test_case"
    expiry = (TODAY + timedelta(days=30)).isoformat()
    seed = json.loads(sample_registry([node, "unit", 2, 2, 3, expiry], today=TODAY))
    seed["layers"][0]["paths"] = ["tests/*"]
    with pytest.raises(ValueError, match="protected layer limits and selectors"):
        budget_repo(ci_budget.TEST_BUDGETS, seed, pull_request())


def test_layer_selectors_must_be_lists_of_distinct_nonempty_strings():
    for invalid in ("browser", [1], [""], ["browser", "browser"]):
        seed = json.loads(sample_registry(today=TODAY))
        seed["layers"][0]["markers"] = invalid
        with pytest.raises(ValueError, match="Expected distinct test layers"):
            ci_budget.parse(json.dumps(seed), TODAY)


def test_budget_increase_requires_a_fresh_review_of_the_head_and_record(tmp_path, monkeypatch):
    scope = ci_budget.SETTINGS + ":pool"
    original = exception(what=scope, measured_burst=58)
    changed = dict(original, measured_burst=100)
    maintainer = {"login": "reviewer"}
    initial_head, changed_head = "a" * 40, "b" * 40
    label = {"actor": maintainer, "createdAt": (START + timedelta(minutes=2)).isoformat(),
             "label": {"name": ci_budget.INCREASE_LABEL}}
    timeline = {"author": {"login": "author"}, "timelineItems": {"nodes": [label]}, "reviews": {"nodes": []}}
    pr_response = {"data": {"repository": {"pullRequest": timeline}}}
    event = tmp_path / "event.json"

    def review(head, row, minute=1):
        digest = hashlib.sha256(json.dumps([row], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"author": maintainer, "commit": {"oid": head}, "body": "Budget approval: " + digest,
                "submittedAt": (START + timedelta(minutes=minute)).isoformat()}

    def graph(command, **kwargs):
        assert command == ["gh", "api", "graphql", "--input", "-"]
        assert json.loads(kwargs["input"])["variables"]["number"] == 7
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(pr_response))

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(ci_budget.subprocess, "run", graph)
    monkeypatch.setattr(ci_budget, "git_file", lambda _rev, path: b"present" if path == ci_budget.SETTINGS else None)

    def gate(head, row):
        timeline["headRefOid"] = head
        event.write_text(json.dumps({"number": 7, "pull_request": {"head": {"sha": head}}}), encoding="utf-8")
        monkeypatch.setattr(ci_budget, "gh", lambda *_args: [reviewed(row) | {"head": head}])
        monkeypatch.setattr(ci_budget, "settings_at", lambda rev: settings() if rev == "base" else
                            settings(pool=row["measured_burst"], budget_increases=[row]))
        return ci_budget.check_increase("base", "head", event, TODAY)

    timeline["reviews"]["nodes"].append(review(initial_head, original))
    assert gate(initial_head, original) == 0
    with pytest.raises(ValueError, match="approval on the current head"):
        gate(changed_head, changed)
    timeline["reviews"]["nodes"].append(review(changed_head, original))
    with pytest.raises(ValueError, match="approval on the current head"):
        gate(changed_head, changed)
    timeline["reviews"]["nodes"].append(review(changed_head, changed, minute=3))
    with pytest.raises(ValueError, match="approval on the current head"):
        gate(changed_head, changed)
    timeline["timelineItems"]["nodes"].append(dict(label, createdAt=(START + timedelta(minutes=4)).isoformat()))
    assert gate(changed_head, changed) == 0


def test_new_test_cap_requires_the_reviewed_amount_reason_and_expiry(monkeypatch):
    node = "tests/test_sample.py::test_case"
    scope = "test-budget/" + node
    base = {"schema": 1, "seeded_on": TODAY.isoformat(), "slow": [], "layers": [
        {"name": "unit", "cap_seconds": 0.5, "timeout_seconds": 10, "markers": [], "fixtures": [], "paths": []},
    ]}
    row = exception(what=scope, measured_burst=3)
    head = {**base, "slow": [[node, "unit", 2, 2, 3, row["expires"]]]}
    monkeypatch.setattr(ci_budget, "git_file", lambda rev, _: json.dumps(base if rev == "base" else head).encode())
    previous = settings()
    additions, required = ci_budget.changed_budget_scopes("base", "head", previous, settings(budget_increases=[row]), TODAY)
    assert ci_budget.exception_problems(reviewed(row), additions, required) == []
    assert ci_budget.exception_problems(reviewed(row), additions, {scope: 3.5})
    assert ci_budget.exception_problems(reviewed({**row, "reason": "different reason"}), additions, required)
    with pytest.raises(ValueError, match="same expiry"):
        ci_budget.changed_budget_scopes(
            "base", "head", previous, settings(budget_increases=[{**row, "expires": "2026-12-23"}]), TODAY)


def test_changed_record_must_match_the_reviewed_scope_cost_reason_and_expiry(budget_repo):
    row = exception(what=ci_budget.SETTINGS + ":pool", measured_burst=58)
    assert budget_repo(ci_budget.SETTINGS, {"pool": 58, "budget_increases": [row]}, reviewed(row)) == 0


def test_budget_rejects_an_unreviewed_measurement_in_the_same_scope(budget_repo):
    row = exception(what=ci_budget.PR_PEAK_SCOPE, measured_burst=100)
    assert budget_repo(ci_budget.SETTINGS, {"budget_increases": [row]},
                       reviewed(row | {"measured_burst": 60})) == 1


def test_budget_gate_uses_the_canonical_loader_even_without_a_limit_raise(budget_repo):
    incomplete = {key: val for key, val in exception().items() if key != "reason"}
    with pytest.raises(ValueError, match="reason"):
        budget_repo(ci_budget.SETTINGS, {"budget_increases": [incomplete]}, pull_request())


def test_budget_gate_refuses_an_unchanged_expired_record(budget_repo):
    row = exception(what=ci_budget.PR_PEAK_SCOPE, expires="2026-12-09")
    assert budget_repo("unrelated.txt", "", pull_request(labels=()),
                       base_settings=settings(budget_increases=[row]), today=date(2026, 12, 10)) == 1


def test_budget_gate_does_not_recalculate_the_approval_window_on_rerun(budget_repo):
    row = exception(what=ci_budget.PR_PEAK_SCOPE, expires="2027-01-08")
    assert budget_repo(ci_budget.SETTINGS, {"budget_increases": [row]}, reviewed(row),
                       approved=TODAY, today=date(2026, 12, 9)) == 1


def test_result_reuse_retires_the_pr_concurrency_exception(budget_repo):
    row = exception(what=ci_budget.PR_PEAK_SCOPE)
    workflow = "jobs:\n  replay:\n    uses: owner/example/.github/workflows/result-reuse.yml@" + "a" * 40 + "\n"
    assert budget_repo(ci_budget.WORKFLOW, workflow, pull_request(labels=()),
                       base_settings=settings(budget_increases=[row])) == 1
