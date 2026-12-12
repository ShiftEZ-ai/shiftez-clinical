"""Offline regression checks for the public CI planner and required aggregate."""
import base64
from datetime import date
import gzip
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import urllib.error
import xml.etree.ElementTree as ET
from fnmatch import fnmatchcase

import pytest


spec = importlib.util.spec_from_file_location(
    "hosted_ci", Path(__file__).resolve().parents[1] / ".github/scripts/hosted_ci.py")
hosted_ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted_ci)


def test_balancing_is_duration_based_complete_and_deterministic():
    seconds = {"a": 100, "b": 50, "c": 40, "d": 10}
    result = hosted_ci.balance(list(seconds), seconds, 2)
    assert result == [{"files": ["a"], "expected_seconds": 100},
                      {"files": ["b", "c", "d"], "expected_seconds": 100}]
    assert result == hosted_ci.balance(list(reversed(seconds)), seconds, 2)
    assert hosted_ci.balance(["new"], seconds, 1)[0]["expected_seconds"] == 45


@pytest.mark.parametrize("files,count", [([], 1), (["a", "a"], 1), (["a"], 0), (["a"], 2)])
def test_invalid_plan_is_refused(files, count):
    with pytest.raises(ValueError):
        hosted_ci.balance(files, {"a": 1}, count)


def test_shard_reuses_only_the_bound_checks_plan(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    import quarantine_registry

    monkeypatch.setattr(quarantine_registry, "utc_calendar_date", lambda: date(2026, 1, 2))

    base, head, tree = "a" * 40, "b" * 40, "c" * 40
    inventory = ["tests/test_example.py"]
    candidate = {"sha": head, "tree": tree, "base_sha": base, "allowance_date": "2026-01-01",
                 "inventory_sha256": hosted_ci.digest(inventory)}
    monkeypatch.setenv("CI_ALLOWANCE_DATE", candidate["allowance_date"])
    artifact = tmp_path / "shard-plan.json"
    artifact.write_text(json.dumps(candidate), encoding="utf-8")
    monkeypatch.setenv("CI_CHECKS_PLAN", str(artifact))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: f"{head}\n{tree}")
    event = {"repository": {"default_branch": "main"}, "pull_request": {"base": {"ref": "main"}}}
    monkeypatch.setattr(trusted_ci.policy, "event", lambda: event)
    monkeypatch.setattr(trusted_ci, "test_inventory", lambda: inventory)
    verified = []

    def resolve_parent(data, sha):
        verified.append((data, sha))
        return base

    monkeypatch.setattr(trusted_ci.policy, "pr_test_base", resolve_parent)
    rebuilt = object()
    monkeypatch.setattr(trusted_ci, "plan", lambda base, measurement, *, pr_unit_only=False: rebuilt)

    seal = hosted_ci.digest(candidate)
    run = trusted_ci.runner_plan
    assert run(base, False, "browser", 1, seal) == candidate
    assert verified == [(event, head)]
    assert run(base, False, "unit", 1, seal) is rebuilt
    assert run(base, True, "browser", 1, seal) is rebuilt
    with monkeypatch.context() as context:
        context.setattr(trusted_ci.policy, "pr_test_base", lambda data, sha: "d" * 40)
        with pytest.raises(ValueError, match="verified target parent"):
            run(base, False, "browser", 1, seal)

    with pytest.raises(ValueError, match="plan identity"):
        run(base, False, "browser", 1, "0" * 64)
    for field in ("sha", "tree", "base_sha", "inventory_sha256"):
        stale = dict(candidate, **{field: "x"})
        artifact.write_text(json.dumps(stale), encoding="utf-8")
        with pytest.raises(ValueError, match="Checks plan differs"):
            run(base, False, "browser", 1, hosted_ci.digest(stale))
    artifact.write_text(json.dumps(candidate), encoding="utf-8")
    with monkeypatch.context() as context:
        context.setenv("CI_ALLOWANCE_DATE", "2026-01-02")
        with pytest.raises(ValueError, match="allowance date differs from Checks"):
            run(base, False, "browser", 1, seal)
    with monkeypatch.context() as context:
        context.setattr(quarantine_registry, "utc_calendar_date", lambda: date(2026, 1, 3))
        with pytest.raises(ValueError, match="CI allowance date must be today or yesterday in UTC"):
            run(base, False, "browser", 1, seal)
    artifact.unlink()
    with pytest.raises(FileNotFoundError):
        run(base, False, "browser", 1, seal)

    with monkeypatch.context() as context:
        context.setenv("TRUSTED_BOOTSTRAP", "true")
        assert run(base, False, "browser", 1, seal) is rebuilt
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    assert run(base, False, "browser", 1, seal) is rebuilt
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    with monkeypatch.context() as context:
        context.setattr(trusted_ci.policy, "event", lambda: {
            "repository": {"default_branch": "dev"}, "pull_request": {"base": {"ref": "preview"}},
        })
        assert run(base, False, "browser", 1, seal) is rebuilt
    monkeypatch.delenv("CI_CHECKS_PLAN")
    assert run(base, False, "browser", 1, seal) is rebuilt


def test_unit_only_first_shard_reuses_only_a_sealed_unit_only_plan(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    base, head, tree = "a" * 40, "b" * 40, "c" * 40
    inventory = ["tests/test_example.py"]
    unit_only = {"sha": head, "tree": tree, "base_sha": base, "selection": trusted_ci.PR_UNIT_ONLY,
                 "inventory_sha256": hosted_ci.digest(inventory)}
    affected = dict(unit_only, selection={"reason": "affected"})
    artifact = tmp_path / "shard-plan.json"
    monkeypatch.setenv("CI_CHECKS_PLAN", str(artifact))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.delenv("CI_ALLOWANCE_DATE", raising=False)
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: f"{head}\n{tree}")
    monkeypatch.setattr(trusted_ci.policy, "event", lambda: {
        "repository": {"default_branch": "main"}, "pull_request": {"base": {"ref": "main"}}})
    monkeypatch.setattr(trusted_ci, "test_inventory", lambda: inventory)
    monkeypatch.setattr(trusted_ci.policy, "pr_test_base", lambda data, sha: base)
    rebuilt = object()
    monkeypatch.setattr(trusted_ci, "plan", lambda base, measurement, *, pr_unit_only=False: rebuilt)

    def run(sealed, **options):
        artifact.write_text(json.dumps(sealed), encoding="utf-8")
        return trusted_ci.runner_plan(base, False, "unit", 1, hosted_ci.digest(sealed), **options)

    # ci-gate re-derives a unit-only selection and its shards, so pr-unit skips the second planning pass.
    assert run(unit_only, pr_unit_only=True) == unit_only
    assert run(affected, pr_unit_only=True) is rebuilt
    assert run(unit_only) is rebuilt
    assert run(affected) is rebuilt
    with pytest.raises(ValueError, match="plan identity"):
        artifact.write_text(json.dumps(unit_only), encoding="utf-8")
        trusted_ci.runner_plan(base, False, "unit", 1, "0" * 64, pr_unit_only=True)
    with pytest.raises(ValueError, match="Checks plan differs"):
        run(dict(unit_only, tree="x"), pr_unit_only=True)
    monkeypatch.setenv("CI_CHECKS_PLAN", "")
    assert trusted_ci.runner_plan(base, False, "unit", 1, hosted_ci.digest(unit_only), pr_unit_only=True) is rebuilt
    monkeypatch.delenv("CI_CHECKS_PLAN")
    assert trusted_ci.runner_plan(base, False, "unit", 1, hosted_ci.digest(unit_only), pr_unit_only=True) is rebuilt


@pytest.mark.parametrize(("path", "labels", "full"), [
    ("apps/api/services/test_owner.py", [], False),
    (".github/workflows/ci.yml", [], True),
    ("ci/bootstrap-settings.json", [], True),
    ("requirements/test.lock", [], True),
    ("package-lock.json", [], True),
    ("requirements/ci-toolchain.lock.json", [], True),
    ("tests/quarantine.json", [], True),
    ("tests/quarantine.py", [], True),
    ("pyproject.toml", [], True),
    ("package.json", [], True),
    ("tests/example_plugin.py", [], True),
    ("tests/example_hooks.py", [], True),
    ("sitecustomize.py", [], True),
    ("tsconfig.build.json", [], True),
    ("vite.config.ts", [], True),
    ("requirements/ci-runtimes.json", [], True),
    ("scripts/workflow_helper.py", [], True),
    ("tests/control_unreadable.py", [], True),
    ("apps/web/src/generated.ts", [], True),
    ("tests/conftest.py", [], True),
    ("tests/shared_fixture.py", [], True),
    ("scripts/unowned.py", [], True),
    ("apps/api/services/test_owner.py", [{"name": "full-ci"}], True),
    # Append cases to keep pytest's positional IDs for existing label lists.
    ("apps/api/services/test_large_owner.py", [], False),
    ("apps/api/services/test_heavy_owner.py", [], False),
])
def test_default_branch_pr_plan_and_verdict_bind_unit_selection(monkeypatch, tmp_path, path, labels, full):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    import trusted_verdict

    base, candidate, tree = "a" * 40, "b" * 40, "c" * 40
    doc = "docs/example.md"
    unit = "tests/test_owned_api.py"
    changed = {path, doc}
    browser = trusted_ci.PR_BROWSER_SMOKE
    required = (trusted_ci.PR_SMOKE - {browser}) | {"tests/test_organisation_isolation.py", unit}
    files = sorted(required | {browser, trusted_ci.SHARD_INVENTORY_GUARD, "tests/test_unrelated.py"})
    event = {"repository": {"default_branch": "main"},
             "pull_request": {"base": {"ref": "main"}, "labels": labels}}
    unit_inventory = set(files) - {browser}
    small = not full and path == "apps/api/services/test_owner.py"
    heavy = path == "apps/api/services/test_heavy_owner.py"
    seconds = dict.fromkeys(unit_inventory, 24 if small or heavy else 130)
    if heavy:
        seconds[unit] = 450

    def owners(paths, inventory, *, direct_only, optional_unowned):
        # One call with the whole scope; a full selection then names the path the selector could not own.
        assert set(paths) == changed or len(paths) == 1 and set(paths) <= changed
        assert inventory == set(files)
        assert direct_only and optional_unowned == {doc}
        if path in {"tests/shared_fixture.py", "scripts/unowned.py"} and path in paths:
            return None
        return {unit, browser}

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.delenv("CI_ALLOWANCE_DATE", raising=False)
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: {"HEAD": candidate, "HEAD^{tree}": tree}[args[-1]])
    monkeypatch.setattr(trusted_ci.policy, "event", lambda: event)
    monkeypatch.setattr(trusted_ci.policy, "pr_test_base", lambda *args: base)
    revisions = {
        "pyproject.toml": (b"[tool.pytest.ini_options]\naddopts = '-q'\n",
                           b"[tool.pytest.ini_options]\naddopts = '-x'\n"),
        "package.json": (b'{"scripts":{"check":"npm run lint"}}', b'{"scripts":{"check":"npm run test"}}'),
        "tests/example_plugin.py": (None, b"def pytest_configure(config): pass\n"),
        "tests/example_hooks.py": (b"pass\n", b"def pytest_configure(config): pass\n"),
        "tests/control_unreadable.py": (b"pass\n", b"[\n"),
    }

    def policy_inventory(revision):
        assert revision == base
        return {"helpers": {"scripts/workflow_helper.py"}, "product_imports": set()}

    def read_file(revision, file):
        assert revision in (base, candidate) and file in changed
        return revisions.get(file, (b"# previous\n", b"# changed\n"))[revision == candidate]

    monkeypatch.setattr(trusted_ci.policy, "control_inventory", policy_inventory)
    monkeypatch.setattr(trusted_ci.policy, "read_file", read_file)
    monkeypatch.setattr(trusted_ci.maker, "context", lambda revision: {"bootstrap": False, "replicas": [1]})
    monkeypatch.setattr(trusted_ci, "test_inventory", lambda: files)
    monkeypatch.setattr(trusted_ci, "pr_changed_files", lambda *args: changed)
    monkeypatch.setattr(trusted_ci.subprocess, "check_output", lambda *args, **kwargs: base)
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": owners})
    monkeypatch.setattr(trusted_ci.hosted, "load_durations", lambda path: {
        "suites": {"unit": {"files": seconds},
                   "browser": {"files": {browser: 240}}},
    })

    plan = trusted_ci.plan(base, False, pr_unit_only=True)
    assert plan["selection"] == trusted_ci.PR_UNIT_ONLY
    # The receipt names each full selection's rule and the changed paths that triggered it.
    causes = plan["full_unit_causes"]
    assert bool(causes) == full and all(set(cause) == {"rule", "paths"} for cause in causes)
    if labels:
        assert causes == [{"rule": "full-ci label", "paths": sorted(changed)}]
    elif full:
        assert [cause["paths"] for cause in causes] == [[path]]
    assert plan["replicas"] == [1]
    assert plan["suites"]["browser"]["shards"] == []
    shards = plan["suites"]["unit"]["shards"]
    assert len(shards) == (1 if small else 4 if full or heavy else 3)
    expected = unit_inventory if full else required
    assert {path for shard in shards for path in shard["files"]} == expected

    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CI_PR_UNIT_ONLY", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["trusted_ci.py", "plan", "--base-sha", base])
    trusted_ci.main()
    stored = (tmp_path / ".run/reports/shard-plan.json").read_bytes()
    assert json.loads(stored) == plan
    assert len(base64.b64encode(gzip.compress(stored, mtime=0))) <= 65536
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    affected = values.get("affected_unit_files", "")
    if full:
        assert affected == ""
    else:
        assert json.loads(affected) == sorted(expected)

    inventory = b"".join(f"100644 blob {tree}\t{path}\0".encode() for path in files)
    counts = {"unit": 34, "browser": 52}

    def verify(candidate_plan):
        return trusted_verdict.assert_inventory(candidate_plan, inventory, counts, changed,
                                                exact_base=True, pr_unit_only=True, trusted_sha=base,
                                                pr_labels=labels)

    assert verify(plan) == expected
    if heavy:
        assert [row["node_bucket"] for row in shards if unit in row["files"]] == [
            {"file": unit, "bucket": index, "buckets": 2} for index in range(2)]
        # The same file set and shard count are insufficient to prove the bucket assignment.
        for value in (1, False):
            shards[0]["node_bucket"]["bucket"] = value
            with pytest.raises(ValueError, match="verified balanced shards"):
                verify(plan)
        shards[0]["node_bucket"]["bucket"] = 0
    with pytest.raises(ValueError, match="Unit-only plan differs"):
        verify(dict(plan, replicas=[1, 2]))
    plan["suites"]["browser"]["shards"] = [{"files": [browser]}]
    with pytest.raises(ValueError, match="misclassifies"):
        verify(plan)
    plan["suites"]["browser"]["shards"] = []
    with pytest.raises(ValueError, match="different duration weights"):
        verify(dict(plan, duration_sha256="0" * 64))
    plan["suites"]["unit"]["shards"] = (
        [{"files": [path]} for path in sorted(expected)] if small else [{"files": sorted(expected)}]
    )
    with pytest.raises(ValueError, match="verified balanced shards"):
        verify(plan)
    plan["suites"]["unit"]["shards"] = [{"files": sorted(trusted_ci.PR_SMOKE - {browser})}]
    with pytest.raises(ValueError, match="Unit-only plan differs"):
        verify(plan)

    event["pull_request"]["base"]["ref"] = "release/v0.1.1"
    with pytest.raises(ValueError, match="default-branch pull request"):
        trusted_ci.plan(base, False, pr_unit_only=True)


def test_main_browser_sweep_plan_is_browser_only_and_bound_to_main_push(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    import trusted_verdict

    base, candidate, tree = "a" * 40, "b" * 40, "c" * 40
    unit = ["tests/test_domain.py", "tests/test_owned_api.py"]
    browser = [f"tests/test_browser_{index:02d}.py" for index in range(40)]
    files = sorted(unit + browser)
    seconds = {path: 30 + index for index, path in enumerate(browser)}
    event = {"repository": {"default_branch": "main", "full_name": "ShiftEZ-ai/shiftez-clinical"}}
    caller = "ShiftEZ-ai/shiftez-clinical/.github/workflows/main-browser-sweep.yml@refs/heads/main"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", caller)
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.delenv("CI_ALLOWANCE_DATE", raising=False)
    monkeypatch.delenv("CI_PR_UNIT_ONLY", raising=False)
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: {"HEAD": candidate, "HEAD^{tree}": tree}[args[-1]])
    monkeypatch.setattr(trusted_ci.policy, "event", lambda: event)
    monkeypatch.setattr(trusted_ci.maker, "context", lambda revision: {"bootstrap": False, "replicas": [1]})
    monkeypatch.setattr(trusted_ci, "test_inventory", lambda: files)
    monkeypatch.setattr(trusted_ci.hosted, "load_durations", lambda path: {
        "suites": {"unit": {"files": dict.fromkeys(unit, 100)}, "browser": {"files": seconds}},
    })

    plan = trusted_ci.plan(base, False)
    assert plan["selection"] == trusted_ci.MAIN_BROWSER_SWEEP
    assert plan["replicas"] == [1]
    assert plan["suites"]["unit"]["shards"] == []
    shards = plan["suites"]["browser"]["shards"]
    assert len(shards) == trusted_ci.MAIN_BROWSER_SWEEP_SHARDS == 36
    assert shards == hosted_ci.balance(browser, seconds, 36)
    assert trusted_ci.census_files(plan, files) == set(browser)

    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["trusted_ci.py", "plan", "--base-sha", base])
    trusted_ci.main()
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert (values["unit_count"], values["browser_count"], values["unit_matrix"]) == ("0", "36", "[]")
    assert json.loads(values["browser_matrix"]) == list(range(1, 37))

    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setattr(trusted_ci.subprocess, "check_output", lambda *args, **kwargs: base)
    monkeypatch.setenv("GITHUB_SHA", candidate)
    for environment, expected in (({}, "true"), ({"GITHUB_REF": "refs/heads/release/v0.1.1"}, "false"),
                                  ({"GITHUB_WORKFLOW_REF": caller.replace("main-browser-sweep", "ci")}, "false")):
        output.unlink()
        with monkeypatch.context() as context:
            for name, value in environment.items():
                context.setenv(name, value)
            trusted_ci.select()
        selected = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert (selected["browser_sweep"], selected["pr_unit_only"]) == (expected, "false")

    # Any other default-branch push caller keeps the full plan.
    narrow = trusted_ci.settings() | {"unit_shards": 2, "browser_shards": 40}
    with monkeypatch.context() as context:
        context.setenv("GITHUB_WORKFLOW_REF", caller.replace("main-browser-sweep", "ci"))
        context.setattr(trusted_ci, "settings", lambda **kwargs: narrow)
        full = trusted_ci.plan(base, False)
    assert "selection" not in full
    assert [len(full["suites"][suite]["shards"]) for suite in ("unit", "browser")] == [2, 40]
    for kind in ("schedule", "workflow_dispatch", "pull_request", "merge_group"):
        assert not trusted_ci.main_browser_sweep(event, kind)

    inventory = b"".join(f"100644 blob {tree}\t{path}\0".encode() for path in files)
    counts = {"unit": 34, "browser": 52}

    def verify(candidate_plan, **options):
        return trusted_verdict.assert_inventory(candidate_plan, inventory, counts, **({"sweep": True} | options))

    assert verify(plan) == set(browser)
    # Off the sweep route, the empty unit suite is refused.
    with pytest.raises(ValueError, match="misclassifies"):
        verify(plan, sweep=False)
    swept = "Main browser sweep must run exactly the full browser inventory"
    for refused in (dict(plan, replicas=[1, 2]), dict(plan, duration_sha256="0" * 64),
                    dict(plan, selection={"reason": "affected"})):
        with pytest.raises(ValueError, match=swept):
            verify(refused)
    rebalanced = {**plan["suites"], "browser": {**plan["suites"]["browser"],
                                                "shards": hosted_ci.balance(browser, seconds, 35)}}
    dropped = {**plan["suites"], "browser": {**plan["suites"]["browser"],
                                             "shards": [{"files": row["files"][:1]} for row in shards]}}
    for suites in (rebalanced, dropped):
        with pytest.raises(ValueError, match=swept):
            verify(dict(plan, suites=suites))
    with_unit = {**plan["suites"], "unit": {**plan["suites"]["unit"], "shards": [{"files": unit}]}}
    with pytest.raises(ValueError, match="misclassifies"):
        verify(dict(plan, suites=with_unit))


@pytest.mark.parametrize(("seconds", "cap", "smaller_count", "expected"), [
    ({"a": 100, "b": 100, "c": 100}, 2, 2, 2),
    ({"a": 360, "b": 10, "c": 10}, 4, 2, 2),
    ({"a": 240, "b": 240, "c": 240}, 4, 2, 3),
])
def test_duration_shards_respects_the_cap_and_avoids_unhelpful_runners(monkeypatch, seconds, cap, smaller_count, expected):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    from trusted_ci import duration_shards

    shards = duration_shards(list(seconds), seconds, cap, smaller_count)
    assert len(shards) == expected
    assert sorted(path for shard in shards for path in shard["files"]) == sorted(seconds)


@pytest.mark.parametrize(("seconds", "cap", "smaller_count", "workers", "expected"), [
    ({"a": 240, "b": 240, "c": 240}, 4, 2, 2, 3),
    ({"a": 240, "b": 240, "c": 240}, 4, 2, 4, 2),
    ({"a": 240, "b": 240, "c": 240}, 4, 2, 8, 1),
    ({"a": 1021, "b": 100, "c": 100, "d": 100}, 4, 1, 4, 3),
    ({"a": 500, "b": 500, "c": 500, "d": 500}, 2, 2, 4, 2),
])
def test_duration_shards_accounts_for_pytest_workers(monkeypatch, seconds, cap, smaller_count, workers, expected):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    from trusted_ci import duration_shards

    shards = duration_shards(list(seconds), seconds, cap, smaller_count, workers=workers)
    assert len(shards) == expected
    assert sorted(path for shard in shards for path in shard["files"]) == sorted(seconds)
    assert all(row["expected_seconds"] == sum(seconds[path] for path in row["files"]) for row in shards)


@pytest.mark.parametrize("workers", [0, False, -1, "4"])
def test_duration_shards_rejects_invalid_worker_count(monkeypatch, workers):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    from trusted_ci import duration_shards

    with pytest.raises(ValueError, match="^Worker count must be a positive integer$"):
        duration_shards(["a"], {"a": 100}, 2, 2, workers=workers)


@pytest.mark.parametrize(("seconds", "expected"), [({"a": 230, "b": 230}, 2), ({"a": 120, "b": 120}, 1)])
def test_pr_unit_duration_target(monkeypatch, seconds, expected):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    from trusted_ci import duration_shards

    assert len(duration_shards(list(seconds), seconds, 8, 8, workers=4)) == 1
    shards = duration_shards(list(seconds), seconds, 8, 8, workers=4, target_seconds=60)
    assert [row["expected_seconds"] for row in shards] == [sum(seconds.values()) / expected] * expected


def test_heavy_pr_unit_files_use_only_available_shards(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    from trusted_ci import pr_unit_shards

    seconds = {"one.py": 450, "other.py": 300, "threshold.py": 280}
    full = pr_unit_shards(list(seconds), seconds, 3, 3, workers=4)
    assert len(full) == 3 and all("node_bucket" not in row for row in full)
    bounded = pr_unit_shards(list(seconds), seconds, 4, 4, workers=4)
    assert len(bounded) == 4
    assert [row["node_bucket"] for row in bounded if "node_bucket" in row] == [
        {"file": "one.py", "bucket": index, "buckets": 2} for index in range(2)]
    assert pr_unit_shards(list(reversed(seconds)), seconds, 4, 4, workers=4) == bounded
    assert sorted(path for row in bounded for path in row["files"]) == ["one.py", "one.py", "other.py", "threshold.py"]
    single_file = pr_unit_shards(["one.py"], seconds, 25, 25, workers=4)
    assert len(single_file) == 2
    assert all(row["files"] == ["one.py"] and row["expected_seconds"] == 225 for row in single_file)
    assert pr_unit_shards(["threshold.py"], seconds, 25, 25, workers=4) == [
        {"files": ["threshold.py"], "expected_seconds": 280}]


def test_golden_scenario_buckets_cover_real_collection_without_splitting_scenarios(monkeypatch, tmp_path):
    controls = Path(hosted_ci.__file__).parent
    monkeypatch.syspath_prepend(str(controls))
    from trusted_ci import partition_nodes

    path = "tests/test_golden_scenarios.py"
    census = tmp_path / "collection.json"
    subprocess.run([sys.executable, "-m", "pytest", "-p", "sentinel_plugin", "-n", "0", "--collect-only", "-q",
                    "-m", hosted_ci.execution_marker("unit"), path],
                   cwd=controls.parents[1], check=True, capture_output=True,
                   env={**os.environ, "PYTHONPATH": str(controls), "TRUSTED_COLLECTION_OUTPUT": str(census)})
    nodes = json.loads(census.read_bytes())
    first, second = partition_nodes(nodes, 2)
    assert [first, second] == partition_nodes(list(reversed(nodes)), 2)
    assert first | second == set(nodes) and not first & second
    assert 0.45 <= len(first) / len(nodes) <= 0.55
    families = ("test_golden_scenario", "test_golden_compiler_is_idempotent_by_scenario",
                "test_golden_configuration_reaches_api_generation_snapshot_by_scenario")
    groups = {}
    for node in nodes:
        function, _, case = node.split("::")[1].partition("[")
        if function in families:
            groups.setdefault(case, set()).add(node)
    triples = [group for group in groups.values() if len(group) == 3]
    assert triples and sum(len(group) for group in triples) + 1 == sum(map(len, groups.values()))
    assert all(group <= first or group <= second for group in groups.values())


@pytest.mark.parametrize(("width", "emitted"), [(140, True), (141, False), (220, False)])
def test_plan_output_bounds_affected_units_in_combined_needs_json(monkeypatch, tmp_path, width, emitted):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    files = [f"tests/test_{'x' * width}_{i}.py" for i in range(300)]
    base = "a" * 40
    plan = {"base_sha": base, "replicas": [1], "selection": trusted_ci.PR_UNIT_ONLY,
            "suites": {"unit": {"shards": [{"files": files}]}, "browser": {"shards": []}}}
    monkeypatch.setattr(trusted_ci, "plan", lambda *args, **kwargs: plan)
    monkeypatch.setattr(trusted_ci, "test_inventory", lambda: files + ["tests/test_unrelated.py"])
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["trusted_ci.py", "plan", "--base-sha", base])
    trusted_ci.main()
    assert ("affected_unit_files=" in output.read_text()) == emitted


@pytest.mark.parametrize("case", [
    "removal", "append", "browser-only", "owned-change", "unowned-change", "protected-change", "full-label",
    "no-removal", "addition", "expiry-edit", "reencoded-row", "reordered-registry", "invalid-base", "invalid-head",
    "unreadable-head", "missing-target", "ledger-only", "ledger-pruned", "ledger-unmatched", "ledger-invalid",
    "ledger-reencoded", "ledger-reordered", "missing-browser-target",
])
def test_pr_unit_scopes_only_proven_quarantine_removals(monkeypatch, case):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    from quarantine_registry import QUARANTINE, QUARANTINE_RETIRED

    unit = "tests/test_retired_unit.py"
    browser = "tests/test_browser_retired.py"
    owner = "tests/test_owner.py"
    unrelated = "tests/test_unrelated.py"
    source = "apps/web/src/example.ts"
    files = set(trusted_ci.test_inventory()) | {unit, browser, owner, unrelated}
    unit_node = unit + "::TestFixture::test_recovered[case-" + "a" * 64 + "]"
    browser_node = browser + "::test_recovered"
    survivor = "tests/test_surviving.py::test_known"
    older = ["tests/test_old.py::test_one", "tests/test_old.py::test_two"]

    def row(node):
        return {"nodeid": node, "reason": "baseline: reviewed", "owner": "maintainers", "issue": 1,
                "blocker": False, "added": "2000-01-01", "expires": "2000-01-02"}

    before = [row(node) for node in (unit_node, browser_node, survivor, *older)]
    after = before[2:]
    ledger = older
    changed = {QUARANTINE}
    labels = []
    if case in {"append", "owned-change", "unowned-change", "protected-change", "full-label", "ledger-only",
                "ledger-pruned", "ledger-unmatched", "ledger-invalid", "ledger-reencoded", "ledger-reordered"}:
        changed.add(QUARANTINE_RETIRED)
        ledger = [*older, unit_node, browser_node]
    if case in {"owned-change", "unowned-change"}:
        changed.add(source)
    if case == "protected-change":
        changed.add(".github/workflows/ci.yml")
    if case == "full-label":
        labels.append({"name": "full-ci"})
    if case == "ledger-only":
        changed.remove(QUARANTINE)
    if case == "missing-target":
        files.remove(unit)
    if case == "missing-browser-target":
        files.remove(browser)
    after = {"browser-only": before[:1] + after, "no-removal": before, "ledger-only": before,
             "addition": [*after, row("tests/test_other.py::test_new")],
             "expiry-edit": [{**after[0], "expires": "2000-01-03"}, *after[1:]],
             "reordered-registry": after[::-1], "invalid-head": [*after, after[0]]}.get(case, after)
    ledger = {"append": [*older, unit_node], "ledger-pruned": ledger[1:], "ledger-unmatched": [*older, survivor],
              "ledger-invalid": [*ledger, 0], "ledger-reordered": [*older[::-1], unit_node]}.get(case, ledger)
    registry_after = json.dumps(after, sort_keys=case == "reencoded-row").encode()
    ledger_after = json.dumps(ledger).encode()
    if case == "ledger-reencoded":
        ledger_after = ledger_after.replace(b"tests/test_old", rb"tests\/test_old")
    revisions = {
        QUARANTINE: (b"{" if case == "invalid-base" else json.dumps(before).encode(), registry_after),
        QUARANTINE_RETIRED: (json.dumps(older).encode(), ledger_after),
    }

    def read_file(revision, path):
        if case == "unreadable-head" and revision == "candidate":
            raise subprocess.CalledProcessError(1, "git")
        return revisions.get(path, (b"pass\n", b"pass\n"))[revision == "candidate"]

    def owners(paths, inventory, *, direct_only, optional_unowned):
        assert paths == [source] and inventory == files and direct_only and not optional_unowned
        return {owner} if case == "owned-change" else None

    monkeypatch.setattr(trusted_ci.policy, "read_file", read_file)
    monkeypatch.setattr(trusted_ci.policy, "control_inventory", lambda revision: {
        "helpers": set(), "product_imports": set(),
    })
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": owners})
    selected = trusted_ci.pr_unit_files(changed, files, base="base", candidate="candidate", trusted_sha="base",
                                        labels=labels)
    if case in {"removal", "append", "browser-only", "owned-change"}:
        assert unrelated not in selected
        assert {"tests/test_quarantine_validity.py", "tests/test_retry_quarantine.py",
                "tests/test_known_failures.py", "tests/test_working_policy.py"} <= selected
        expected = trusted_ci.QUARANTINE_GUARDS | (trusted_ci.PR_SMOKE - {trusted_ci.PR_BROWSER_SMOKE})
        if case != "browser-only":
            expected |= {unit}
        if case == "owned-change":
            expected |= {owner}
        assert selected == expected
    else:
        assert selected == {path for path in files if not Path(path).name.startswith("test_browser")}


@pytest.mark.parametrize(("blocker", "reason"), [(True, "baseline: reviewed"), (False, "unstable: reviewed")])
def test_quarantine_removal_falls_back_when_policy_refuses_the_retirement(monkeypatch, blocker, reason):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    from quarantine_registry import QUARANTINE, QUARANTINE_RETIRED

    test_file = "tests/test_retired_unit.py"
    node = test_file + "::test_recovered"
    entry = {"nodeid": node, "reason": reason, "owner": "maintainers", "issue": 1,
             "blocker": blocker, "added": "2000-01-01", "expires": "2000-01-02"}
    revisions = {"base": {QUARANTINE: [entry], QUARANTINE_RETIRED: []},
                 "candidate": {QUARANTINE: [], QUARANTINE_RETIRED: [node]}}
    monkeypatch.setattr(trusted_ci.policy, "read_file",
                        lambda revision, path: json.dumps(revisions[revision][path]).encode())

    assert trusted_ci.quarantine_removal_files("base", "candidate") is None
    files = trusted_ci.PR_SMOKE | trusted_ci.QUARANTINE_GUARDS | {test_file, "tests/test_unrelated.py"}
    selected = trusted_ci.pr_unit_files({QUARANTINE, QUARANTINE_RETIRED}, files,
                                        base="base", candidate="candidate", trusted_sha="base")
    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}


def tar_of(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    return stream.getvalue()


# reads_trusted: ownership comes from the trusted tree; a stale base reads its own verified tree instead.
@pytest.mark.parametrize(("changed", "drift", "deleted", "reads_trusted"), [
    ({"apps/api/services/example.py"}, b"A\0tests/test_browser_new.py\0", False, False),
    ({"tests/test_removed.py", "tests/test_renamed.py"}, b"", True, False),
    ({"tests/shared_fixture.py"}, b"M\0apps/api/services/example.py\0", False, True),
])
def test_pr_unit_ownership_widens_for_drift_deletion_and_shared_fixtures(
        monkeypatch, changed, drift, deleted, reads_trusted):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    base, candidate, trusted = "a" * 40, "b" * 40, "c" * 40
    files = trusted_ci.PR_SMOKE | trusted_ci.TEST_SOURCE_GUARDS | {
        "tests/test_organisation_isolation.py", "tests/test_unrelated.py", "tests/test_renamed.py",
    }

    def git(*args):
        if args[0] == "merge-base":
            assert args == ("merge-base", "--is-ancestor", base, trusted)
            return b""
        if args[0] == "archive":
            assert args == ("archive", "--format=tar", base)
            return tar_of({"tests/test_base_only.py": "base\n"})
        assert "--name-status" in args and args[-3:] == (base, trusted, "--")
        return drift

    def read_file(revision, path):
        if deleted and revision == candidate and path == "tests/test_removed.py":
            return None
        return b"pass\n"

    def control_inventory(revision):
        assert revision == base
        return {"helpers": set(), "product_imports": set()}

    roots = []

    def owners(paths, inventory, *, direct_only, optional_unowned, root=None):
        assert direct_only
        assert set(paths) == changed and inventory == files and not optional_unowned
        roots.append(root and (root / "tests/test_base_only.py").read_text())
        return None

    monkeypatch.setattr(trusted_ci.policy, "git", git)
    monkeypatch.setattr(trusted_ci.policy, "control_inventory", control_inventory)
    monkeypatch.setattr(trusted_ci.policy, "read_file", read_file)
    monkeypatch.setattr(trusted_ci.policy, "tier", lambda *args: (2, "test input"))
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": owners})
    selected = trusted_ci.pr_unit_files(changed, files, base=base, candidate=candidate,
                                        trusted_sha=trusted if drift else base)
    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}
    # The second read finds the unowned path for the receipt, from the same tree.
    assert roots == ([] if deleted else [None] * 2 if reads_trusted else ["base\n"] * 2)


def test_pr_unit_stale_base_selects_from_its_verified_tree_and_logs_each_full_cause(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    base, candidate, trusted = "a" * 40, "b" * 40, "c" * 40
    owner, unrelated = "tests/test_owner.py", "tests/test_unrelated.py"
    guard = trusted_ci.SHARD_INVENTORY_GUARD
    files = trusted_ci.PR_SMOKE | {owner, unrelated, guard, "tests/test_organisation_isolation.py"}
    changed = {"apps/api/services/example.py"}
    ancestor = True

    def git(*args):
        if args[0] == "merge-base":
            assert args == ("merge-base", "--is-ancestor", base, trusted)
            if not ancestor:
                raise subprocess.CalledProcessError(1, "git")
            return b""
        if args[0] == "archive":
            assert args == ("archive", "--format=tar", base)
            return tar_of({owner: "from apps.api.services import example\n"})
        return b"A\0tests/test_new_on_main.py\0"

    def owners(paths, inventory, *, direct_only, optional_unowned, root=None):
        # The trusted selector reads the PR base's tests, not main's newer ones.
        return {path for path in inventory if (root / path).exists()}

    monkeypatch.setattr(trusted_ci.policy, "git", git)
    monkeypatch.setattr(trusted_ci.policy, "control_inventory", lambda revision: {
        "helpers": set(), "product_imports": set()})
    monkeypatch.setattr(trusted_ci.policy, "read_file", lambda revision, path: b"pass\n")
    monkeypatch.setattr(trusted_ci.policy, "tier", lambda *args: (2, "product"))
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": owners})

    def select(paths, labels=()):
        selected, causes = trusted_ci.pr_unit_selection(paths, files, base=base, candidate=candidate,
                                                        trusted_sha=trusted, labels=labels)
        return selected, causes, capsys.readouterr().out

    selected, causes, out = select(changed)
    assert owner in selected and {guard, unrelated}.isdisjoint(selected) and causes == []
    assert trusted_ci.ownership_drift(git, base, trusted) == "A tests/test_new_on_main.py"
    assert base not in out and trusted not in out and "tests/test_new_on_main.py" not in out
    assert "reading test ownership from the verified PR base because main differs" in out
    assert "FULL" not in out

    ancestor = False
    selected, causes, out = select(changed)
    assert unrelated in selected
    assert causes == [{"rule": trusted_ci.UNRELATED_BASE, "paths": sorted(changed)}]
    assert f"FULL ({trusted_ci.UNRELATED_BASE}: {next(iter(changed))})" in out
    assert trusted not in out
    ancestor = True

    labelled = changed | {"package-lock.json", "apps/web/src/generated.ts", "tests/conftest.py"}
    selected, causes, out = select(labelled, labels=[{"name": "full-ci"}])
    assert {guard, unrelated} <= selected
    assert causes == [
        {"rule": "full-ci label", "paths": sorted(labelled)},
        {"rule": "lockfile", "paths": ["package-lock.json"]},
        {"rule": "generated contracts (generated.ts)", "paths": ["apps/web/src/generated.ts"]},
        {"rule": "pytest configuration (conftest.py)", "paths": ["tests/conftest.py"]},
    ]
    assert [line for line in out.splitlines() if "FULL (" in line] == [
        f"PR unit selection: FULL (full-ci label: {', '.join(sorted(labelled))})",
        "PR unit selection: FULL (lockfile: package-lock.json)",
        "PR unit selection: FULL (generated contracts (generated.ts): apps/web/src/generated.ts)",
        "PR unit selection: FULL (pytest configuration (conftest.py): tests/conftest.py)",
    ]

    monkeypatch.setattr(trusted_ci.policy, "tier", lambda path, *args: (1, "CI helper") if "tools" in path
                        else (2, "product"))
    selected, causes, out = select(changed | {"scripts/tools_helper.py"})
    assert causes == [{"rule": "test configuration or control (CI helper)", "paths": ["scripts/tools_helper.py"]}]
    assert "FULL (test configuration or control (CI helper): scripts/tools_helper.py)" in out
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {
        "direct_test_owners": lambda paths, *a, **kw: None if "apps/web/src/unowned.ts" in paths else {owner}})
    selected, causes, out = select(changed | {"apps/web/src/unowned.ts"})
    assert unrelated in selected
    assert causes == [{"rule": "unresolved direct test ownership", "paths": ["apps/web/src/unowned.ts"]}]
    assert "FULL (unresolved direct test ownership: apps/web/src/unowned.ts)" in out
    # A shared fixture can select every unit file without failing ownership; the receipt still names it.
    fixture, units = "tests/shared_fixture.py", files - {trusted_ci.PR_BROWSER_SMOKE}
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {
        "direct_test_owners": lambda paths, *a, **kw: units if fixture in paths else {owner}})
    selected, causes, out = select(changed | {fixture})
    assert selected == units
    assert causes == [{"rule": "owners of a changed path include every unit file", "paths": [fixture]}]


def git_repo(root, files):
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout
    git("init", "-q")
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Fixture")
    return git("rev-parse", "HEAD").decode().strip()


def test_pipeline_readers_are_unit_tests_naming_a_ci_helper(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    head = git_repo(tmp_path, {
        ".github/scripts/plan_helper.py": "WEIGHTS = 'ci/hosted-durations.json'\n",
        "ci/ledger_tool.py": "import plan_helper\n",
        "tests/test_plans.py": "import plan_helper\n",
        "tests/nested/test_ledger.py": "from ledger_tool import main\n",
        "tests/test_unrelated.py": "plan_helpers = 1\n",
        "tests/test_browser_plans.py": "import plan_helper\n",
        "tests/test_listed_later.py": "import plan_helper\n",
    })
    monkeypatch.chdir(tmp_path)
    files = {"tests/test_plans.py", "tests/nested/test_ledger.py", "tests/test_unrelated.py",
             "tests/test_browser_plans.py"}
    assert trusted_ci.pipeline_readers(head, files) == {"tests/test_plans.py", "tests/nested/test_ledger.py"}


def test_audit_tool_lock_selects_transitive_source_identity_readers(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    root = Path(hosted_ci.__file__).resolve().parents[2]
    direct = "tests/test_identity.py"
    queued = "tests/test_generation_population.py"
    alternate = "tests/test_other_identity.py"
    unrelated = "tests/test_unrelated.py"
    lock = "requirements/audit-tool.lock"
    base = git_repo(tmp_path, {
        **dict.fromkeys(trusted_ci.PR_SMOKE, "pass\n"),
        "scripts/affected_tests.py": (root / "scripts/affected_tests.py").read_text(encoding="utf-8"),
        ".github/scripts/cache_helper.py": "pass\n",
        "apps/api/services/catalogue_proof_identity.py": "def identity(root): return root.glob('*.lock')\n",
        "apps/api/services/jobs.py": "from .catalogue_proof_identity import identity\n",
        "packages/domain/build_inputs.py": "def identity(root): return root.glob('*.lock')\n",
        direct: "from apps.api.services.catalogue_proof_identity import identity\n",
        queued: "from apps.api.services.jobs import identity\n",
        alternate: "from packages.domain.build_inputs import identity\n",
        unrelated: "pass\n",
        lock: "demo==1\n",
    })
    head = git_repo(tmp_path, {lock: "demo==2\n"})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(trusted_ci, "TRUSTED", tmp_path)
    files = trusted_ci.PR_SMOKE | {direct, queued, alternate, unrelated}
    changed = trusted_ci.pr_changed_files(base, head, trusted_ci.policy.git)
    assert changed == {lock}

    selected, causes = trusted_ci.pr_unit_selection(changed, files, base=base, candidate=head, trusted_sha=base)

    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}
    assert causes == [{"rule": "lockfile", "paths": [lock]}]


@pytest.mark.parametrize("stale_base", [True, False])
def test_audit_lock_keeps_full_inventory_when_wrapper_import_changes(monkeypatch, tmp_path, stale_base):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    root = Path(hosted_ci.__file__).resolve().parents[2]
    lock = "requirements/audit-tool.lock"
    wrapper = "apps/api/services/jobs.py"
    linked = "from .catalogue_proof_identity import identity\n"
    unlinked = "def identity(root): return []\n"
    downstream_test = "tests/test_queued.py"
    base = git_repo(tmp_path, {
        **dict.fromkeys(trusted_ci.PR_SMOKE | {"tests/test_organisation_isolation.py"}, "pass\n"),
        "scripts/affected_tests.py": (root / "scripts/affected_tests.py").read_text(encoding="utf-8"),
        ".github/scripts/cache_helper.py": "pass\n",
        "apps/api/services/catalogue_proof_identity.py": "def identity(root): return root.glob('*.lock')\n",
        wrapper: linked if stale_base else unlinked,
        "apps/api/services/queued_job.py": "from .jobs import identity\n",
        "tests/test_identity.py": "from apps.api.services.catalogue_proof_identity import identity\n",
        "tests/test_wrapper.py": "from apps.api.services.jobs import identity\n",
        downstream_test: "from apps.api.services.queued_job import identity\n",
        "tests/test_unrelated.py": "pass\n",
        lock: "demo==1\n",
    })
    changes = {lock: "demo==2\n"}
    if not stale_base:
        changes[wrapper] = linked
    head = git_repo(tmp_path, changes)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(trusted_ci, "TRUSTED", tmp_path)
    trusted = base
    subprocess.run(["git", "switch", "--detach", base], check=True, capture_output=True)
    if stale_base:
        trusted = git_repo(tmp_path, {wrapper: unlinked})
        assert trusted_ci.ownership_drift(trusted_ci.policy.git, base, trusted) is None
    files = set(trusted_ci.test_inventory())
    changed = trusted_ci.pr_changed_files(base, head, trusted_ci.policy.git)
    assert changed == set(changes)

    selected, causes = trusted_ci.pr_unit_selection(changed, files, base=base, candidate=head, trusted_sha=trusted)

    assert downstream_test in selected
    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}
    assert causes == [{"rule": "lockfile", "paths": [lock]}]


@pytest.mark.parametrize("bootstrap", [False, True])
def test_release_branch_plan_records_full_unit_lock_cause(monkeypatch, tmp_path, bootstrap):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    release = "release/v1.2.3"
    locks = {"requirements/audit-tool.lock", "requirements/build.lock"}
    units = {"tests/test_first.py", "tests/test_second.py"}
    browser = {"tests/test_browser_release.py"}
    base = git_repo(tmp_path, dict.fromkeys(units | browser, "pass\n") | dict.fromkeys(locks, "demo==1\n"))
    head = git_repo(tmp_path, dict.fromkeys(locks, "demo==2\n"))
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "update-ref", f"refs/remotes/origin/{release}", base], check=True)
    subprocess.run(["git", "switch", "--detach", base], check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "merge", "--no-ff", "--no-edit", head], check=True, capture_output=True)
    candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({
        "repository": {"id": trusted_ci.policy.REPOSITORY, "full_name": "ShiftEZ-ai/shiftez-clinical",
                       "default_branch": "main"},
        "pull_request": {"base": {"ref": release, "sha": base}, "head": {"sha": head}, "labels": []},
    }), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_SHA", candidate)
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.delenv("CI_ALLOWANCE_DATE", raising=False)
    monkeypatch.setattr(trusted_ci.maker, "context",
                        lambda revision: {"bootstrap": bootstrap, "replicas": [1, 2] if bootstrap else [1]})
    monkeypatch.setattr(trusted_ci, "settings", lambda **kwargs: {"unit_shards": 2, "browser_shards": 1})

    plan = trusted_ci.plan(base, False)

    assert plan["base_sha"] == base and plan["sha"] == candidate
    assert "selection" not in plan
    causes = [{"rule": "lockfile", "paths": sorted(locks)}]
    if bootstrap:
        causes.append({"rule": "bootstrap requires full selection", "paths": sorted(locks)})
    assert plan["full_unit_causes"] == causes
    for suite, expected in (("unit", units), ("browser", browser)):
        assert {path for shard in plan["suites"][suite]["shards"] for path in shard["files"]} == expected


def test_initial_bootstrap_plan_records_every_changed_lock(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    locks = {"requirements/audit-tool.lock", "requirements/build.lock"}
    units = {"tests/test_first.py", "tests/test_second.py"}
    browser = {"tests/test_browser_initial.py"}
    base = git_repo(tmp_path, dict.fromkeys(units | browser, "pass\n") | dict.fromkeys(locks, "demo==1\n"))
    head = git_repo(tmp_path, dict.fromkeys(locks, "demo==2\n") | {"packages/example.py": "pass\n"})
    repo = {"id": trusted_ci.policy.REPOSITORY, "full_name": "ShiftEZ-ai/shiftez-clinical", "default_branch": "main"}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({
        "repository": repo,
        "pull_request": {"base": {"ref": "main", "sha": base, "repo": repo},
                         "head": {"sha": head, "repo": repo}, "labels": []},
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("TRUSTED_BOOTSTRAP", "true")
    monkeypatch.delenv("CI_ALLOWANCE_DATE", raising=False)
    monkeypatch.setattr(trusted_ci, "settings", lambda **kwargs: {"unit_shards": 2, "browser_shards": 1})

    plan = trusted_ci.plan(base, False)

    assert plan["base_sha"] == base and plan["sha"] == head
    assert plan["replicas"] == [1, 2] and "selection" not in plan
    for suite, expected in (("unit", units), ("browser", browser)):
        assert {path for shard in plan["suites"][suite]["shards"] for path in shard["files"]} == expected
    assert plan["full_unit_causes"] == [
        {"rule": "lockfile", "paths": sorted(locks)},
        {"rule": "bootstrap requires full selection", "paths": sorted(locks | {"packages/example.py"})},
    ]


@pytest.mark.parametrize("combined", [False, True])
def test_full_selection_reports_required_and_combined_ownership(monkeypatch, combined):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    first, second = "scripts/first.py", "scripts/second.py"
    first_test, second_test = "tests/test_first.py", "tests/test_second.py"
    changed = {first, second} if combined else {first}
    files = trusted_ci.PR_SMOKE | ({first_test, second_test} if combined else {first_test})
    owners = {first: {first_test}, second: {second_test}}
    if combined:
        owners[first] |= trusted_ci.PR_SMOKE

    def select(paths, *args, **kwargs):
        return set().union(*(owners[path] for path in paths))

    monkeypatch.setattr(trusted_ci, "pr_test_control", lambda *args: None)
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": select})

    selected, causes = trusted_ci.pr_unit_selection(changed, files, base="base", candidate="head", trusted_sha="base")

    rule = ("owners of changed paths include every unit file" if combined
            else "selected and required tests cover every unit file")
    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}
    assert causes == [{"rule": rule, "paths": sorted(changed)}]


def test_only_ci_helpers_and_named_tests_read_the_shard_weights():
    # A weights change selects the tests naming the file and those naming a CI helper; any other code that read it
    # would hide its tests from that selection.
    root = Path(hosted_ci.__file__).resolve().parents[2]
    found = subprocess.run(["git", "-C", str(root), "grep", "-l", "-F", "hosted-durations.json", "--",
                            "*.py", "*.ts", "*.js", "*.mjs", "*.cjs", "*.sh"], capture_output=True, text=True)
    assert found.returncode == 0, found.stderr
    readers = {path for path in found.stdout.split() if not re.fullmatch(r"tests/(?:[\w-]+/)*test_[\w-]+\.py", path)}
    assert readers and all(path.startswith((".github/scripts/", "ci/")) for path in readers), readers


def test_shard_weights_change_runs_its_readers_instead_of_the_full_inventory(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    assert trusted_ci.SHARD_WEIGHTS == "ci/hosted-durations.json"
    weights, settings, helper = trusted_ci.SHARD_WEIGHTS, "ci/bootstrap-settings.json", "scripts/tools_helper.py"
    direct, reader, unrelated = "tests/test_weights_named.py", "tests/test_pipeline.py", "tests/test_unrelated.py"
    files = trusted_ci.PR_SMOKE | {direct, reader, unrelated, "tests/test_organisation_isolation.py"}
    unit_inventory = {path for path in files if not Path(path).name.startswith("test_browser")}
    candidate = "b" * 40
    readers = []

    def git(*args):
        assert args[0] in {"ls-tree", "grep"} and candidate in args
        readers.append(args[0])
        if args[0] == "ls-tree":
            return b".github/scripts/trusted_ci.py\nci/make_known_failures.py\nci/notes.md\n"
        assert args[-5:] == ("-E", "make_known_failures|trusted_ci", candidate, "--", "tests")
        return f"{candidate}:{reader}\n{candidate}:{trusted_ci.PR_BROWSER_SMOKE}\n".encode()

    def owners(paths, inventory, *, direct_only, optional_unowned):
        assert weights in paths
        return None if unowned else {direct}

    def control(path, before, after, inventory):
        assert path != weights, "shard weights are not a test control"
        return (1, "CI helper") if path == helper else (2, "test input")

    monkeypatch.setattr(trusted_ci.policy, "git", git)
    monkeypatch.setattr(trusted_ci.policy, "control_inventory", lambda revision: {
        "helpers": set(), "product_imports": set()})
    monkeypatch.setattr(trusted_ci.policy, "read_file", lambda revision, path: b"{}\n")
    monkeypatch.setattr(trusted_ci.policy, "tier", control)
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": owners})

    def select(*paths):
        selected, causes = trusted_ci.pr_unit_selection({weights, *paths}, files, base="a" * 40,
                                                        candidate=candidate, trusted_sha="a" * 40)
        return selected, causes, capsys.readouterr().out

    unowned = False
    selected, causes, out = select()
    assert causes == [] and "FULL" not in out and readers == ["ls-tree", "grep"]
    assert selected == (trusted_ci.PR_SMOKE - {trusted_ci.PR_BROWSER_SMOKE}) | {direct, reader}

    # Other protected paths, other test controls and an unowned weights file still select every unit file.
    readers.clear()
    for paths, expected in (
            ((settings,), {"rule": "CI control or protected path", "paths": [settings]}),
            ((helper,), {"rule": "test configuration or control (CI helper)", "paths": [helper]})):
        selected, causes, out = select(*paths)
        assert (selected, causes) == (unit_inventory, [expected]), paths
    unowned = True
    selected, causes, out = select()
    assert (selected, causes) == (unit_inventory, [{"rule": "unresolved direct test ownership", "paths": [weights]}])
    assert readers == []


LOCK_GLOB = r"""glob\(['"]\*\.lock['"]\)|requirements/\*\.lock"""


def assert_tool_lock_cache_keys(workflow, pattern):
    from workflow_privacy import WorkflowLoader
    from yaml import compose

    def fields(node):
        return {name.value: value for name, value in node.value}

    jobs = fields(fields(compose(workflow, Loader=WorkflowLoader))["jobs"])
    allowed = set()
    for job in jobs.values():
        steps = fields(job).get("steps")
        if steps is None:
            continue
        for step in steps.value:
            action = fields(step)
            uses = action.get("uses")
            if uses is None or uses.value.partition("@")[0] not in {"actions/cache", "actions/cache/restore",
                                                                  "actions/cache/save"}:
                continue
            key = fields(action["with"]).get("key") if "with" in action else None
            if key is None:
                continue
            start, end = key.start_mark.index, key.end_mark.index
            for expression in re.finditer(r"\$\{\{\s*hashFiles\(([^{}]*)\)\s*\}\}", workflow[start:end]):
                allowed.update(start + expression.start(1) + match.start()
                               for match in re.finditer(pattern, expression[1]))
    assert allowed and allowed == {match.start() for match in re.finditer(pattern, workflow)}


def test_tool_lock_is_installed_nowhere_and_read_only_through_the_lock_glob(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))

    root = Path(hosted_ci.__file__).resolve().parents[2]
    lock = Path("requirements/audit-tool.lock")

    def grep(*pattern):
        found = subprocess.run(["git", "-C", str(root), "grep", "-l", *pattern, "--", ".", ":!tests/", ":!*.md"],
                               capture_output=True, text=True)
        assert found.returncode in (0, 1), found.stderr
        return set(found.stdout.split())

    assert grep("-F", lock.stem) == {lock.as_posix()}
    # The CI cache key hashes every lock; that changes cache hits, never test outcomes.
    assert grep("-E", LOCK_GLOB) == {
        ".github/scripts/dependency_snapshot.py", "apps/api/services/catalogue_proof_identity.py",
        ".github/workflows/ci.yml"}
    assert_tool_lock_cache_keys((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"), LOCK_GLOB)


def test_tool_lock_cache_guard_rejects_globs_outside_hash_expressions(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))

    cache = """\
jobs:
  checks:
    steps:
      - uses: actions/cache/restore@pinned
        with:
          key: ${{ hashFiles('candidate/requirements/*.lock') }}
"""
    assert_tool_lock_cache_keys(cache, LOCK_GLOB)
    for extra in (
            "      - run: for lock in requirements/*.lock; do pip install -r \"$lock\"; done\n",
            "          restore-keys: ${{ hashFiles('candidate/requirements/*.lock') }}\n"):
        with pytest.raises(AssertionError):
            assert_tool_lock_cache_keys(cache + extra, LOCK_GLOB)


@pytest.mark.parametrize("runtime_lock", [None, "requirements/build.lock", "requirements/test.lock",
                                          "requirements/postgres.lock", "requirements/policy.lock"])
def test_tool_lock_change_runs_its_readers_and_runtime_locks_still_run_everything(monkeypatch, runtime_lock):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    lock = "requirements/audit-tool.lock"
    digest_owner, reader, unrelated = "tests/test_lock_digest.py", "tests/test_pipeline.py", "tests/test_unrelated.py"
    files = trusted_ci.PR_SMOKE | {digest_owner, reader, unrelated, "tests/test_organisation_isolation.py"}
    candidate = "b" * 40

    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: pytest.fail("unexpected ownership selection"))
    changed = {lock} | ({runtime_lock} if runtime_lock else set())
    selected, causes = trusted_ci.pr_unit_selection(changed, files, base="a" * 40, candidate=candidate,
                                                    trusted_sha="a" * 40)
    assert causes == [{"rule": "lockfile", "paths": sorted(changed)}]
    assert selected == files - {trusted_ci.PR_BROWSER_SMOKE}


@pytest.mark.parametrize("owners", [[], {"tests/test_missing.py"}])
def test_pr_unit_selection_refuses_malformed_ownership(monkeypatch, owners):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    monkeypatch.setattr(trusted_ci, "pr_test_control", lambda *args: None)
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": lambda *a, **kw: owners})
    with pytest.raises(ValueError, match="Could not verify affected test ownership"):
        trusted_ci.pr_unit_files({"scripts/example.py"}, trusted_ci.PR_SMOKE,
                                 base="base", candidate="candidate", trusted_sha="base")


@pytest.mark.parametrize("changed", ["tests/test_new_unit.py", "tests/nested/test_unit.py", "tests/shared_helpers.py"])
def test_pr_unit_selection_checks_inventory_for_test_source_changes(monkeypatch, changed):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    owner = "tests/test_owner.py"
    guard = "tests/test_shard_features.py"
    files = trusted_ci.PR_SMOKE | trusted_ci.TEST_SOURCE_GUARDS | {owner, guard, "tests/test_unrelated.py"}
    monkeypatch.setattr(trusted_ci, "pr_test_control", lambda *args: None)
    monkeypatch.setattr(trusted_ci.runpy, "run_path", lambda path: {"direct_test_owners": lambda *a, **kw: {owner}})

    selected = trusted_ci.pr_unit_files({changed}, files, base="base", candidate="candidate", trusted_sha="base")

    assert {guard, owner} <= selected
    assert "tests/test_unrelated.py" not in selected


@pytest.mark.parametrize("state", ["failure", "cancelled", "skipped", "", "unknown"])
def test_aggregate_refuses_every_non_success(state):
    needs = {name: {"result": "success"} for name in ("checks", "unit", "browser")}
    hosted_ci.require_results(needs)
    needs["unit"]["result"] = state
    with pytest.raises(ValueError):
        hosted_ci.require_results(needs)


def test_missing_producer_and_duplicate_durations_are_refused():
    with pytest.raises(ValueError):
        hosted_ci.require_results({"checks": {"result": "success"}})
    with pytest.raises(ValueError):
        json.loads('{"a":1,"a":2}', object_pairs_hook=hosted_ci.unique_object)


def test_success_requires_complete_original_execution(tmp_path, monkeypatch):
    report = tmp_path / "junit.xml"
    node = "tests/test_x.py::test_a"
    report.with_suffix(".selection.json").write_text(json.dumps([node]))
    report.with_suffix(".deselected.json").write_text("[]")
    rows = lambda paths: [(node, {"outcome": "passed"})]
    hosted_ci.require_execution(report, ["tests/test_x.py"], rows)
    with pytest.raises(ValueError):
        hosted_ci.require_execution(report, ["tests/test_missing.py"], rows)
    with pytest.raises(ValueError):
        hosted_ci.require_execution(report, ["tests/test_x.py"], lambda paths: [])

    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parents[2] / "ci"))
    import trusted_ci

    sources = tmp_path / "tests"
    sources.mkdir()
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (sources / "test_x.py").write_text(
        "from pathlib import Path\n"
        "import pytest\n"
        "def test_a():\n"
        "    marker = Path('first-attempt')\n"
        "    recovered = marker.exists()\n"
        "    marker.touch()\n"
        "    assert recovered\n"
        "def test_always_red():\n"
        "    assert False\n"
        "@pytest.mark.parametrize('value', [0, 1])\n"
        "def test_listed_red(value):\n"
        "    assert value == 1\n"
        "def test_always_green():\n"
        "    pass\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: "a" * 40)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    run = trusted_ci.invocation_receipt
    listed_node = "tests/test_x.py::test_listed_red[0]"
    evidence = run(["tests/test_x.py"], "unit", report, [], "0", None)
    original = trusted_ci.canaries.report_cases(report, evidence)
    assert evidence["exit_code"] == 1 and "retry" not in evidence
    assert trusted_ci.canaries.failed_nodes(original) == [node, "tests/test_x.py::test_always_red", listed_node]
    assert sorted(path.name for path in tmp_path.glob("*.raw.xml")) == ["junit.raw.xml"]
    listed_only = run([listed_node], "unit", tmp_path / "listed.xml", [], "0", None)
    assert listed_only["exit_code"] == 1 and "retry" not in listed_only
    assert not (tmp_path / "listed-retry.xml").exists()
    (tmp_path / "shard-receipt.json").write_text(json.dumps({
        "sha": "a" * 40, "tree": "a" * 40, "run_id": "fixture", "run_attempt": "1", "reports": [evidence],
    }))
    trusted_ci.canaries.verify_directory(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_REF", raising=False)
    single = run(["tests/test_x.py"], "unit", tmp_path / "push.xml", [], "0", None)
    assert single["exit_code"] == 1 and "retry" not in single
    assert not (tmp_path / "push-retry.xml").exists()


def test_shard_records_attributed_and_unattributed_python_coverage(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    (tmp_path / "apps/api").mkdir(parents=True)
    (tmp_path / "apps/__init__.py").touch()
    (tmp_path / "apps/api/__init__.py").touch()
    (tmp_path / "apps/api/shared.py").write_text("SETTING = 1\n", encoding="utf-8")
    (tmp_path / "apps/api/helper.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    (tmp_path / "apps/api/worker.py").write_text(
        "from apps.api.helper import run\ndef work():\n    return run()\n", encoding="utf-8",
    )
    (tmp_path / "packages/contracts").mkdir(parents=True)
    (tmp_path / "packages/__init__.py").touch()
    (tmp_path / "packages/contracts/__init__.py").touch()
    (tmp_path / "packages/contracts/sample.py").write_text("CONTRACT = 2\n", encoding="utf-8")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations/__init__.py").touch()
    (tmp_path / "migrations/sample.py").write_text("REVISION = 2\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    path = "tests/test_covered.py"
    (tmp_path / path).write_text(
        "from apps.api.shared import SETTING\n"
        "def test_worker():\n"
        "    from apps.api.worker import work\n"
        "    from packages.contracts.sample import CONTRACT\n"
        "    from migrations.sample import REVISION\n"
        "    assert work() == SETTING + 1 == CONTRACT == REVISION\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["browser", "quarantine", "cpu_budget", "wall_benchmark"]\n'
        '[tool.coverage.run]\nsource = ["apps/api"]\n', encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("CI_RECORD_TEST_IMPACT", "true")
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: "a" * 40)
    artifacts = tmp_path / "artifacts"
    shard = artifacts / "ci-test-1-unit-1-1/reports"
    shard.mkdir(parents=True)
    report = shard / "junit.xml"
    receipt = trusted_ci.invocation_receipt([path], "unit", report, [], "2", None)
    data = report.with_suffix(".impact.json")
    assert receipt["exit_code"] == 0
    assert receipt["sha256"][data.name] == trusted_ci.canaries.sha(data)
    captured = json.loads(data.read_bytes())
    assert captured["observed"] == [path]
    assert captured["owners"]["apps/api/worker.py"] == [path]
    assert captured["owners"]["apps/api/helper.py"] == [path]
    assert captured["owners"]["packages/contracts/sample.py"] == [path]
    assert captured["owners"]["migrations/sample.py"] == [path]
    assert "apps/api/shared.py" in captured["unattributed"]
    assert captured["incomplete"] == []
    assert not captured["outside_checkout"]
    (shard / "shard-receipt.json").write_text(json.dumps({"reports": [receipt]}), encoding="utf-8")
    plan = {"sha": "a" * 40, "tree": "b" * 40, "inventory_sha256": hosted_ci.digest([path]),
            "smoke": False, "replicas": [1], "suites": {"unit": {"shards": [{"files": [path]}]}}}
    impact = trusted_ci.impact_coverage.merge_observations(plan, artifacts, "fixture")
    assert impact["owners"] == captured["owners"]
    assert impact["unattributed"] == captured["unattributed"]
    assert impact["tests"] == [path]
    nightly = dict(plan, replicas=[1, 2])
    with pytest.raises(ValueError, match="Missing or unexpected shard artifacts"):
        trusted_ci.impact_coverage.merge_observations(nightly, artifacts, "fixture")
    second = artifacts / "ci-test-1-unit-1-2/reports"
    second.mkdir(parents=True)
    for source in (data, shard / "shard-receipt.json"):
        (second / source.name).write_bytes(source.read_bytes())
    assert trusted_ci.impact_coverage.merge_observations(nightly, artifacts, "fixture") == dict(impact, replicas=[1, 2])
    data.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing or changed test impact observations"):
        trusted_ci.impact_coverage.merge_observations(nightly, artifacts, "fixture")


def test_browser_impact_follows_the_requested_assets_and_their_imports(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    (tmp_path / "apps/web/src").mkdir(parents=True)
    (tmp_path / "apps/web/src/page.ts").write_text('import "./shared.js"\n', encoding="utf-8")
    (tmp_path / "apps/web/src/shared.ts").touch()
    (tmp_path / "apps/web/src/unrelated.ts").touch()
    (tmp_path / "apps/web/public/assets").mkdir(parents=True)
    (tmp_path / "apps/web/public/assets/page.css").touch()
    (tmp_path / "apps/web/public/index.html").touch()
    covered = "tests/test_browser_covered.py"
    unresolved = "tests/test_browser_without_assets.py"
    observed = {covered + "::test_covered", unresolved + "::test_unknown"}
    assets = [f"/assets/{'a' * 64}/page.js", "/assets/page.css", "/assets/../private.css"]
    (tmp_path / "browser-assets-fixture.jsonl").write_text(
        json.dumps([covered + "::test_covered", assets]) + "\n", encoding="utf-8",
    )
    impact = {"owners": {}}
    trusted_ci.impact_coverage.add_browser_observations(
        impact, tmp_path, tmp_path, observed, trusted_ci.TRUSTED / "scripts/affected_tests.py",
    )
    assert impact["owners"] == dict.fromkeys(("apps/web/src/page.ts", "apps/web/src/shared.ts",
                                             "apps/web/public/assets/page.css", "apps/web/public/index.html"), [covered])
    assert impact["frontend_incomplete"] == [unresolved]


def test_browser_retry_enables_tracing_for_failed_nodes(tmp_path, monkeypatch):
    """The first attempt now supplies the failure evidence. Keep the collected node ID."""
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    path = "tests/test_browser_example.py"
    failed_node = path + "::test_red"
    calls = []

    def execution(command, *, env):
        focused = failed_node in command
        calls.append((focused, env["PW_TRACE_MODE"]))
        report = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("--junitxml=")))
        case = ET.Element("testcase", classname="tests.test_browser_example", name="test_red")
        if not focused:
            ET.SubElement(case, "failure")
        ET.ElementTree(case).write(report)
        Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("--hosted-deselected-output="))).write_text("[]", encoding="utf-8")
        return int(not focused)

    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    monkeypatch.setenv("PW_TRACE_MODE", "off")
    monkeypatch.setattr(trusted_ci.subprocess, "call", execution)
    monkeypatch.setattr(trusted_ci.hardening, "load", lambda: {"canaries": False, "node_census": False})
    evidence = trusted_ci.invocation_receipt(
        [path], "browser", tmp_path / "junit.xml", [], "4", None,
    )

    assert evidence["exit_code"] == 1 and "retry" not in evidence
    assert calls == [(False, "off")]
    assert os.environ["PW_TRACE_MODE"] == "off"


@pytest.mark.parametrize("key", ["unit_workers", "browser_workers"])
@pytest.mark.parametrize("invalid", [None, 0, 9, True, "2", 2.0])
def test_bootstrap_settings_reject_invalid_worker_counts(tmp_path, monkeypatch, key, invalid):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    path = "ci/bootstrap-settings.json"
    data = json.loads((trusted_ci.TRUSTED / path).read_text(encoding="utf-8"))
    if invalid is None:
        del data[key]
    else:
        data[key] = invalid
    (tmp_path / "ci").mkdir()
    (tmp_path / path).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(trusted_ci, "TRUSTED", tmp_path)

    with pytest.raises(ValueError, match="Protected bootstrap configuration is invalid"):
        trusted_ci.settings()


@pytest.mark.parametrize("replicas,smoke,event,branch,default,suite,expected_workers", [
    pytest.param([1], False, "pull_request", "dev", "dev", "unit", "4", id="replicas0-False-True"),
    pytest.param([1], True, "pull_request", "dev", "dev", "unit", "4", id="replicas1-True-False"),
    pytest.param([1, 2], False, "pull_request", "dev", "dev", "unit", "4", id="replicas2-False-False"),
    pytest.param([1], False, "pull_request", "dev", "dev", "unit", "4", id="pr-retirement"),
    pytest.param([1], False, "merge_group", "dev", "dev", "unit", "4", id="group-retirement"),
    pytest.param([1], False, "merge_group", "main", "dev", "unit", "4", id="release-uses-accepted-dev"),
    pytest.param([1], False, "merge_group", "main", "main", "unit", "4", id="renamed-main-group-retirement"),
    pytest.param([1], False, "push", "main", "main", "unit", "4", id="default-branch-push"),
    pytest.param([1], False, "push", "main", "dev", "unit", "4", id="non-default-push"),
    pytest.param([1], False, "pull_request", "main", "main", "browser", "3", id="browser-workers"),
])
def test_pr_runner_retries_only_unlisted_nodes_on_an_eligible_plan(
        tmp_path, monkeypatch, replicas, smoke, event, branch, default, suite, expected_workers):
    """All previously retry-eligible cases now seal only the first attempt."""
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    path = "tests/test_browser_x.py" if suite == "browser" else "tests/test_x.py"
    red = path + "::test_red[0]"
    listed = path + "::test_listed"
    quarantined = path + "::test_quarantined"
    new_flake = path + "::test_new_flake"
    candidate = {"sha": "a" * 40, "tree": "b" * 40, "base_sha": "c" * 40, "replicas": replicas, "smoke": smoke,
                 "suites": {suite: {"shards": [{"files": [path]}]}}}
    calls = []

    def invocation(targets, suite, report, extra, workers, base_targets, *, partial, nightly_nodes, node_bucket):
        assert not nightly_nodes and node_bucket is None
        calls.append((targets, workers))
        nodes = [red, listed, quarantined, new_flake] if targets == [path] else targets
        cases = ET.Element("testsuite")
        for node in nodes:
            case = ET.SubElement(cases, "testcase", classname="tests." + Path(path).stem, name=node.split("::")[1])
            if targets == [path]:
                ET.SubElement(case, "failure")
        ET.ElementTree(cases).write(report)
        report.with_suffix(".selection.json").write_text(json.dumps(nodes), encoding="utf-8")
        report.with_suffix(".deselected.json").write_text("[]", encoding="utf-8")
        return int(targets == [path])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/" + branch)
    payload = {"repository": {"default_branch": default}}
    if event == "pull_request":
        payload[event] = {"base": {"ref": branch}}
    elif event == "merge_group":
        payload[event] = {"base_ref": "refs/heads/" + branch}
    monkeypatch.setattr(trusted_ci.policy, "event", lambda: payload)
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv(f"CI_{suite.upper()}_WORKERS", "8")
    monkeypatch.delenv("CI_CHECKS_PLAN", raising=False)
    monkeypatch.setattr(sys, "argv", ["trusted_ci.py", "run", "--base-sha", "c" * 40,
                                     "--suite", suite, "--shard", "1", "--plan-sha256", hosted_ci.digest(candidate)])
    monkeypatch.setattr(trusted_ci, "plan", lambda base, measurement, *, pr_unit_only=False: candidate)
    monkeypatch.setattr(trusted_ci, "invocation", invocation)
    monkeypatch.setattr(trusted_ci.hardening, "load", lambda: {"node_census": False})
    trusted_ci.main()
    receipt = json.loads((tmp_path / ".run/reports/shard-receipt.json").read_text(encoding="utf-8"))
    assert receipt["reports"][0]["exit_code"] == 1
    assert "retry" not in receipt["reports"][0]
    assert calls == [([path], expected_workers)]
    assert not (tmp_path / ".run/reports/junit-retry.xml").exists()
    report = tmp_path / ".run/reports/junit.xml"
    assert trusted_ci.canaries.failed_nodes(trusted_ci.canaries.report_cases(report, receipt["reports"][0])) == sorted(
        [red, listed, quarantined, new_flake])


def test_scoped_shard_accepts_only_verified_deselection(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    sources = tmp_path / "tests"
    sources.mkdir()
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\nmarkers = ["browser"]\n')
    path = "tests/test_scoped.py"
    (tmp_path / path).write_text("import pytest\n@pytest.mark.browser\ndef test_a():\n    pass\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: "a" * 40)
    report = tmp_path / "junit.xml"
    evidence = trusted_ci.invocation_receipt(
        [path], "unit", report, [], "0", None, partial=True)
    assert trusted_ci.canaries.report_cases(report, evidence, selected_scope={path}) == []
    for scope in ((), {"tests/test_other.py"}):
        with pytest.raises(ValueError, match="Incomplete execution"):
            trusted_ci.canaries.report_cases(report, evidence, selected_scope=scope)
    (tmp_path / "shard-receipt.json").write_text(json.dumps({
        "sha": "a" * 40, "tree": "a" * 40, "run_id": "fixture", "run_attempt": "1", "reports": [evidence],
    }))
    trusted_ci.canaries.verify_directory(tmp_path, partial=True)
    with pytest.raises(ValueError, match="Reported node set differs"):
        trusted_ci.canaries.verify_directory(tmp_path)


def test_nightly_selection_is_bound_to_merge_groups_and_keeps_protected_tests(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    selection = trusted_ci.nightly_selection()
    protected = set(re.findall(r"tests/[\w/-]+\.py", (trusted_ci.TRUSTED / "AGENTS.md").read_text(encoding="utf-8")))
    protected.update({
        "tests/test_approval_completeness.py",
        "tests/test_self_approval.py",
        "tests/test_scheduling_fact_approvals.py",
        "tests/test_scheduling_fact_self_approval.py",
        "tests/test_policy_transition_approvals.py",
        "tests/test_review_routes.py",
        "tests/test_review_input_lock.py",
        "tests/test_policy_approval_withdraw.py",
        "tests/test_accounts.py",
        "tests/test_security.py",
        "tests/test_browser_operator_role_coverage.py",
        "tests/test_client_role_action.py",
        "tests/test_org_settings_authority_parity.py",
        "tests/test_directory_endpoint.py",
        "tests/test_person_record.py",
        "tests/test_person_accounts.py",
        "tests/test_client_contacts.py",
        "tests/test_contact_configuration.py",
        "tests/test_audience_calendar_reads.py",
        "tests/test_publication_audience.py",
        "tests/test_rotation_attachment_access.py",
    })
    guarded = ("*independence*", "*permission*", "*privacy*", "*calendar_feed*", "*read_authority*")
    misplaced = {path for path in selection if path in protected
                 or any(fnmatchcase(Path(path).name, pattern) for pattern in guarded)}
    assert not misplaced, f"Protected tests must run in the merge queue: {sorted(misplaced)}"
    nodes = sorted(node for row in selection.values() for node in row["nodes"])
    assert nodes
    monkeypatch.chdir(trusted_ci.TRUSTED)
    monkeypatch.setattr(trusted_ci.maker, "context", lambda base: {"replicas": [1]})
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    queue = trusted_ci.plan(trusted_ci.hosted.git("rev-parse", "HEAD"), measurement=False)
    assert trusted_ci.verify_nightly_selection(queue, merge_group=True) == set(nodes)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    nightly = trusted_ci.plan(queue["base_sha"], measurement=False)
    assert "nightly_nodes" not in nightly
    assert trusted_ci.verify_nightly_selection(nightly, merge_group=False) == set()
    with pytest.raises(ValueError, match="differs from protected policy"):
        trusted_ci.verify_nightly_selection({"nightly_nodes": nodes[1:]}, merge_group=True)
    with pytest.raises(ValueError, match="differs from protected policy"):
        trusted_ci.verify_nightly_selection({"nightly_nodes": nodes}, merge_group=False)


def test_nightly_node_executes_in_the_full_suite_and_has_a_queue_representative(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci

    source = "tests/test_sample.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / source).write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', [1, 2])\n"
        "def test_a(value):\n"
        "    assert value == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: "a" * 40)
    deferred = source + "::test_a[2]"
    queued = trusted_ci.canonical_node(deferred)
    queue_report = tmp_path / "queue.xml"
    queue = trusted_ci.invocation_receipt([source], "unit", queue_report, [], "0", None, nightly_nodes=[queued])
    assert queue["exit_code"] == 0
    assert json.loads(queue_report.with_suffix(".selection.json").read_bytes()) == [source + "::test_a[1]"]
    assert json.loads(queue_report.with_suffix(".deselected.json").read_bytes()) == [deferred]
    nightly_report = tmp_path / "nightly.xml"
    nightly = trusted_ci.invocation_receipt([source], "unit", nightly_report, [], "0", None)
    assert trusted_ci.canaries.failed_nodes(trusted_ci.canaries.report_cases(nightly_report, nightly)) == [deferred]
    with pytest.raises(ValueError, match="absent from the candidate collection"):
        trusted_ci.nightly_deselections([source + "::test_a[1]"], {queued}, ())


def test_bucket_runner_and_verdict_require_exact_execution_of_each_partition(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(hosted_ci.__file__).parent))
    import trusted_ci
    import trusted_verdict

    source = "tests/test_heavy.py"
    (tmp_path / "tests").mkdir()
    (tmp_path / source).write_text(
        "import pytest\n"
        "def test_case():\n"
        "    pass\n"
        "@pytest.mark.parametrize('case', ['A-REST-01'])\n"
        "def test_case_by_scenario(case):\n"
        "    pass\n"
        "@pytest.mark.parametrize('case', ['A-REST-01'])\n"
        "def test_other_family(case):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "fixture")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setattr(trusted_ci.hosted, "git", lambda *args: "a" * 40)
    shards = trusted_ci.pr_unit_shards([source], {source: 450}, 25, 25, workers=4)
    plan = {"sha": "a" * 40, "tree": "a" * 40, "replicas": [1], "smoke": False,
            "selection": trusted_ci.PR_UNIT_ONLY, "suites": {"unit": {"shards": shards}, "browser": {"shards": []}}}
    reports = tmp_path / "artifacts"
    expected = [[f"{source}::test_case_by_scenario[A-REST-01]", f"{source}::test_other_family[A-REST-01]"],
                [f"{source}::test_case"]]
    for index, (shard, nodes) in enumerate(zip(shards, expected, strict=True), 1):
        folder = reports / f"ci-test-1-unit-{index}-1"
        folder.mkdir(parents=True)
        report = folder / "junit.xml"
        row = trusted_ci.invocation_receipt(shard["files"], "unit", report, [], "2", None,
                                            partial=True, node_bucket=shard["node_bucket"])
        assert row["exit_code"] == 0
        assert json.loads(report.with_suffix(".selection.json").read_bytes()) == nodes
        assert json.loads(report.with_suffix(".deselected.json").read_bytes()) == expected[2 - index]
        (folder / "shard-receipt.json").write_text(json.dumps({
            "schema": 1, "sha": plan["sha"], "tree": plan["tree"], "plan_sha256": hosted_ci.digest(plan),
            "suite": "unit", "shard": index, "replica": 1, "run_id": "fixture", "run_attempt": "1", "reports": [row],
        }), encoding="utf-8")

    trusted_verdict.validate_selected_reports(plan, reports)
    trusted_verdict.verify_canaries(reports, allow_product_errors=False, partial=True)
    evidence = trusted_ci.maker.ReportEvidence()
    assert trusted_ci.maker.collect_reports(plan, reports, "fixture", "1", evidence=evidence) == [
        {trusted_ci.canonical_node(node): "passed" for group in expected for node in group}]
    trusted_verdict.verify_bucket_reports(plan, reports, evidence.first_receipts)

    first = evidence.first_receipts[("unit", 1, 1)]
    selection = first.with_name("junit.selection.json")
    for changed in (expected[0][1:], expected[0] + expected[1]):
        selection.write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(ValueError, match="Reported nodes differ from bucket 0"):
            trusted_verdict.verify_bucket_reports(plan, reports, evidence.first_receipts)
    selection.write_text(json.dumps(expected[0]), encoding="utf-8")
    second = evidence.first_receipts[("unit", 2, 1)]
    census = second.with_name("junit" + trusted_ci.BUCKET_COLLECTION_SUFFIX)
    census.write_text(json.dumps(expected[1]), encoding="utf-8")
    with pytest.raises(ValueError, match="Missing or changed bucket collection"):
        trusted_verdict.verify_bucket_reports(plan, reports, evidence.first_receipts)
    receipt = json.loads(second.read_bytes())
    receipt["reports"][0]["sha256"][census.name] = trusted_ci.canaries.sha(census)
    second.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="Bucket collections disagree"):
        trusted_verdict.verify_bucket_reports(plan, reports, evidence.first_receipts)


@pytest.mark.parametrize("private,counts", [
    (False, (2, 2)),
    (None, (2, 2)),
    ("true", (2, 2)),
    (True, (34, 52)),
])
def test_smoke_requires_private_visibility_and_two_shards(private, counts):
    hosted_ci.require_smoke(True, 2, 2)
    with pytest.raises(ValueError):
        hosted_ci.require_smoke(private, *counts)


def synthetic_node_runtime(content=b"synthetic executable"):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as package:
        entry = tarfile.TarInfo("tool/bin/node")
        entry.size = len(content)
        package.addfile(entry, io.BytesIO(content))
    raw = archive.getvalue()
    return raw, {"url": "https://example.org/locked.tar", "root": "tool",
                 "sha256": hashlib.sha256(raw).hexdigest(),
                 "files": {"bin/node": hashlib.sha256(content).hexdigest()}}


@pytest.mark.parametrize("fault", [None, "archive", "binary"])
def test_runtime_hashes_are_checked_before_exporting_a_path(tmp_path, monkeypatch, fault):
    content = b"synthetic executable"
    raw, pin = synthetic_node_runtime(content)
    if fault == "archive":
        pin["sha256"] = "0" * 64
    elif fault == "binary":
        pin["files"]["bin/node"] = "0" * 64
    monkeypatch.setattr(hosted_ci.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(raw))
    if fault:
        with pytest.raises(ValueError):
            hosted_ci.install_runtime("node", pin, tmp_path)
    else:
        folder = hosted_ci.install_runtime("node", pin, tmp_path)
        assert (folder / "node").read_bytes() == content


class TruncatedBody(io.BytesIO):
    """A response that sends a few bytes, then loses the connection."""

    def read(self, size=-1):
        if self.tell():
            raise http.client.IncompleteRead(b"")
        return super().read(4)


def http_error(code):
    return urllib.error.HTTPError("https://example.org/locked.tar", code, "synthetic", None, None)


@pytest.mark.parametrize(("failures", "error", "attempts"), [
    ([urllib.error.URLError(ConnectionResetError("reset"))], None, 2),
    ([http_error(503), http_error(429)], None, 3),
    (["truncated", TimeoutError("read timed out")], None, 3),
    ([ConnectionRefusedError("refused")] * 3, ConnectionRefusedError, 3),
    ([http_error(502)] * 3, urllib.error.HTTPError, 3),
    ([http_error(404)], urllib.error.HTTPError, 1),
    ([http_error(403), http_error(503)], urllib.error.HTTPError, 1),
    (["wrong"], ValueError, 1),
])
def test_runtime_download_retries_only_transient_network_failures(
        tmp_path, monkeypatch, capsys, failures, error, attempts):
    raw, pin = synthetic_node_runtime()
    responses, calls, delays = list(failures), [], []

    def urlopen(url, timeout):
        calls.append((url, timeout))
        outcome = responses.pop(0) if responses else raw
        if isinstance(outcome, BaseException):
            raise outcome
        return {"truncated": TruncatedBody(raw), "wrong": io.BytesIO(b"other bytes")}.get(outcome, io.BytesIO(raw))

    monkeypatch.setattr(hosted_ci.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(hosted_ci.time, "sleep", delays.append)
    archive = tmp_path / "runtime-archives" / (pin["sha256"] + ".tar")
    if error:
        with pytest.raises(error):
            hosted_ci.install_runtime("node", pin, tmp_path)
        assert not list(tmp_path.glob("runtime-node-*"))
        # A failed transfer leaves no partial archive; a completed wrong one still fails its hash lock.
        assert archive.is_file() == (error is ValueError)
    else:
        assert (hosted_ci.install_runtime("node", pin, tmp_path) / "node").read_bytes() == b"synthetic executable"
        assert archive.read_bytes() == raw
    assert calls == [(pin["url"], 60)] * attempts
    assert delays == [5, 10][:attempts - 1]
    assert capsys.readouterr().err.count("::warning::Runtime download attempt") == len(delays)


@pytest.mark.parametrize("workers", ["0", "2"])
def test_collection_receipts_keep_selected_and_deselected_nodes(tmp_path, workers):
    source = tmp_path / "test_sample.py"
    source.write_text("import pytest\ndef test_selected(): pass\n@pytest.mark.omit\ndef test_omitted(): pass\n")
    report = tmp_path / "junit.xml"
    env = {**os.environ, "PYTHONPATH": str(Path(hosted_ci.__file__).parent)}
    command = [sys.executable, "-m", "pytest", "-q", "-p", "hosted_ci", "-p", "no:cacheprovider",
               "--confcutdir=" + str(tmp_path), str(source), "-n", workers, "-m", "not omit",
               "-o", "markers=omit: synthetic deselection", "--junitxml=" + str(report),
               "--hosted-selection-output=" + str(report.with_suffix(".selection.json")),
               "--hosted-deselected-output=" + str(report.with_suffix(".deselected.json"))]
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(report.with_suffix(".selection.json").read_text()) == ["test_sample.py::test_selected"]
    assert json.loads(report.with_suffix(".deselected.json").read_text()) == ["test_sample.py::test_omitted"]


def test_crashed_worker_reports_the_running_test(tmp_path):
    source = tmp_path / "test_sample.py"
    # Match pytest-timeout's hard exit without waiting for a timer.
    source.write_text("import os\ndef test_times_out():\n    os._exit(1)\n", encoding="utf-8")
    report = tmp_path / "junit.xml"
    env = {**os.environ, "PYTHONPATH": str(Path(hosted_ci.__file__).parent)}
    command = [sys.executable, "-m", "pytest", "-q", "-p", "hosted_ci", "-p", "no:cacheprovider",
               "--confcutdir=" + str(tmp_path), str(source), "-n", "1", "--dist", "worksteal",
               "--max-worker-restart=0", "--junitxml=" + str(report)]
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    output = done.stdout + done.stderr
    assert done.returncode == 1, output
    assert "test_sample.py::test_times_out" in output
    assert "INTERNALERROR" not in output
    case = ET.parse(report).find(".//testcase[@classname='test_sample'][@name='test_times_out']")
    assert case is not None and case.find("error") is not None
