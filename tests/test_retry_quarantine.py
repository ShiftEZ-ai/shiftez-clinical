"""Single-attempt wrapper and reviewed quarantine contracts, without databases or browsers."""
from datetime import date, timedelta
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from xml.sax.saxutils import quoteattr

import pytest

from ci.quarantine_registry import utc_today
from scripts.system_command import LEGACY_PREFIX
from tests.quarantine import entries
import tests.quarantine as quarantine_plugin


def nested_plugin(root):
    """Install the plugin tests/conftest.py registers under its own module name; return its -p value."""
    package = root / "tests"
    package.mkdir(exist_ok=True)
    (package / "__init__.py").write_text("")
    shutil.copyfile(quarantine_plugin.__file__, package / "quarantine.py")
    return quarantine_plugin.__name__


@pytest.fixture
def classified_script(tmp_path, monkeypatch):
    root = tmp_path / "wrapper"
    script = root / ".github/scripts/pytest_ci.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parents[1] / ".github/scripts/pytest_ci.py", script)
    (root / "tests").mkdir()
    today = utc_today()
    monkeypatch.setenv("CI_ALLOWANCE_DATE", today.isoformat())
    (root / "tests/quarantine.json").write_text(json.dumps([
        {**entry("tests/test_sample.py::" + name), "added": today.isoformat(),
         "expires": (today + timedelta(days=1)).isoformat()} for name in ("test_retry", "test_flaky")]))
    return script


@pytest.fixture
def wrapper(tmp_path, monkeypatch, classified_script):
    spec = importlib.util.spec_from_file_location("l1_pytest_ci", classified_script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/dev")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"repository": {"default_branch": "dev"}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    return module


def test_browser_scratch_reads_legacy_setting_and_prefers_neutral(wrapper, monkeypatch, tmp_path):
    monkeypatch.delenv("ROTA_BROWSER_SCRATCH_ROOT", raising=False)
    monkeypatch.setenv(f"{LEGACY_PREFIX.upper()}_BROWSER_SCRATCH_ROOT", "relative")
    with pytest.raises(ValueError, match="must be an absolute directory"):
        wrapper.run([])

    monkeypatch.setenv("ROTA_BROWSER_SCRATCH_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match="requires one explicit"):
        wrapper.run([])


def junit(path, outcome="", properties=""):
    path.write_text('<testsuite><testcase classname="tests.test_sample" name="test_retry">'
                    + properties + outcome + '</testcase></testsuite>', encoding="utf-8")


# Keep existing test identities and parameter values for the CI census.
WRAPPER_EVENTS = [
    ("pull_request", "refs/pull/1/merge", True), ("push", "refs/heads/dev", True),
    ("push", "refs/heads/main", False), ("push", "refs/heads/feature", False),
    ("merge_group", "refs/heads/gh-readonly-queue/dev/group", False),
    ("schedule", "refs/heads/dev", False), ("workflow_dispatch", "refs/heads/dev", False),
    ("workflow_call", "refs/heads/dev", False)]


@pytest.mark.parametrize("event,ref,allowed", WRAPPER_EVENTS)
@pytest.mark.parametrize("partitioned", [False, True])
def test_retry_only_eligible_events_preserves_first_evidence(wrapper, monkeypatch, tmp_path, event, ref, allowed, partitioned):
    report = tmp_path / "junit-unit.xml"
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_JOB", "unit")
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    if partitioned:
        monkeypatch.setenv("CI_CASE_MANIFEST", str(tmp_path / "manifest.json"))
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        path = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("--junitxml=")))
        junit(path, "<failure/>")
        return 1

    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    args = ["tests", "--cov=packages/domain", "--basetemp=" + str(tmp_path / "first"),
            "--junitxml=" + str(report)]
    if partitioned:
        with pytest.raises(ValueError, match="Partitioned runs require the hosted test runner"):
            wrapper.run_tests(args)
        assert not calls and not report.exists()
    else:
        assert wrapper.run_tests(args) == 1
        assert len(calls) == 1, f"Formerly eligible: {allowed}"
        assert calls[0][3:3 + len(args)] == args
        assert "<failure" in report.read_text()
        assert sorted(path.name for path in tmp_path.glob("junit-unit*")) == ["junit-unit.xml"]


@pytest.mark.parametrize("classification", ["unclassified", "expired", "future", "malformed", "missing"])
def test_retry_requires_active_reviewed_classification(wrapper, monkeypatch, tmp_path, classification):
    registry = Path(wrapper.__file__).parents[2] / "tests/quarantine.json"
    rows = json.loads(registry.read_text())
    if classification == "unclassified":
        rows = []
    elif classification == "expired":
        rows[0].update(added="2000-01-01", expires="2000-01-02")
    elif classification == "future":
        rows[0].update(added="9998-01-01", expires="9999-01-01")
    elif classification == "malformed":
        rows[0]["owner"] = ""
    if classification == "missing":
        registry.unlink()
    else:
        registry.write_text(json.dumps(rows))
    report = tmp_path / "junit-unit.xml"
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    monkeypatch.setenv("GITHUB_JOB", "unit")
    calls = []
    def execute(*args, **kwargs):
        calls.append(args)
        junit(report, "<failure/>")
        return 1
    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    assert wrapper.run_tests(["tests", "--junitxml=" + str(report)]) == 1
    assert len(calls) == 1 and "<failure" in report.read_text()
    assert sorted(path.name for path in tmp_path.glob("junit-unit*")) == ["junit-unit.xml"]


@pytest.mark.parametrize("outcome,code", [("<skipped/>", 0), ("<failure/>", 1), (None, 0), ("", 2), ("", 5), ("", -2)])
def test_retry_missing_skipped_or_bad_exit_fails(wrapper, monkeypatch, tmp_path, outcome, code):
    report = tmp_path / "junit-unit.xml"
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    monkeypatch.setenv("GITHUB_JOB", "unit")
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            if outcome is not None:
                junit(report, outcome)
            return code
        raise AssertionError("Unexpected second pytest invocation")

    # An earlier successful report cannot replace a missing or failing first attempt.
    junit(report)
    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    assert wrapper.run_tests(["tests", "--junitxml=" + str(report)]) == code
    assert len(calls) == 1
    if outcome is None:
        assert not report.exists()
    else:
        assert report.exists()
        assert outcome in report.read_text()


NO_RETRY_PROPERTY = '<properties><property name="rota_no_retry" value="cpu_budget"/></properties>'


@pytest.mark.parametrize("job,properties", [
    ("cpu-budget", ""), ("solver-cap", ""),
    # Keep the existing parameter identity for the test census.
    pytest.param("unit", NO_RETRY_PROPERTY, id="unit-" + NO_RETRY_PROPERTY.replace("rota_", f"{LEGACY_PREFIX}_")),
])
def test_cpu_budgets_never_retry(wrapper, monkeypatch, tmp_path, job, properties):
    report = tmp_path / "junit-unit.xml"
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    monkeypatch.setenv("GITHUB_JOB", job)
    calls = []
    def execute(*args, **kwargs):
        calls.append(args)
        junit(report, "<failure/>", properties)
        return 1
    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    assert wrapper.run_tests(["tests", "--junitxml=" + str(report)]) == 1
    assert len(calls) == 1


def entry(node="tests/test_sample.py::test_fail"):
    return dict(nodeid=node, reason="#525: recovered on retry 3 times", owner="maintainer", added="2026-11-01", expires="2026-11-15",
                issue=525, blocker=False)


@pytest.mark.parametrize("rows,today", [([entry()], date(2026, 11, 15)), ([entry()], date(2026, 10, 31)),
    ([entry(), entry()], date(2026, 11, 1)), ([{**entry(), "owner": ""}], date(2026, 11, 1)),
    ([{**entry(), "expires": "bad-date"}], date(2026, 11, 1)), ({}, date(2026, 11, 1)),
    ([{k: v for k, v in entry().items() if k != "issue"}], date(2026, 11, 1)), ([{**entry(), "issue": True}], date(2026, 11, 1)),
    ([{**entry(), "issue": 0}], date(2026, 11, 1)), ([{**entry(), "recovered_runs": "123"}], date(2026, 11, 1)),
    ([{**entry(), "recovered_runs": []}], date(2026, 11, 1)), ([{**entry(), "blocker": "no"}], date(2026, 11, 1)),
    ([{k: v for k, v in entry().items() if k != "blocker"}], date(2026, 11, 1)), ([{**entry(), "blocker": None}], date(2026, 11, 1)),
    ([{**entry(), "milestone": ""}], date(2026, 11, 1)), ([{**entry(), "unknown": 1}], date(2026, 11, 1))])
def test_quarantine_invalid_duplicate_and_expired_entries_fail(tmp_path, rows, today):
    path = tmp_path / "quarantine.json"
    path.write_text(json.dumps(rows))
    if today == date(2026, 11, 15):
        assert entries(path, today) == {rows[0]["nodeid"]: rows[0]}
    else:
        with pytest.raises(ValueError):
            entries(path, today)


def test_quarantine_accepts_the_optional_review_fields(tmp_path):
    path = tmp_path / "quarantine.json"
    path.write_text(json.dumps([{**entry(), "recovered_runs": ["123"], "milestone": "v0.2.0", "blocker": True}]))
    assert set(entries(path, date(2026, 11, 1))) == {entry()["nodeid"]}


def test_a_malformed_quarantine_stops_the_session_instead_of_emptying_it(tmp_path, monkeypatch):
    import tests.quarantine as plugin

    bad = tmp_path / "quarantine.json"
    bad.write_text(json.dumps([{**entry(), "issue": "525"}]))
    monkeypatch.setattr(plugin, "QUARANTINE_FILE", bad)
    config = type("Config", (), {})()
    with pytest.raises(pytest.UsageError, match="^Invalid quarantine.json: quarantine issue must be an integer"):
        plugin.pytest_configure(config)
    assert not hasattr(config, "_quarantine_entries")


def test_quarantine_runs_failures_and_passes_without_hiding_other_failures(tmp_path, wrapper):
    shutil.copyfile(Path(__file__).with_name("quarantine.py"), tmp_path / "quarantine.py")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_sample.py").write_text('''import pytest
@pytest.fixture
def bad_setup():
    assert False
@pytest.fixture
def bad_teardown():
    yield
    assert False
def test_fail():
    assert False
def test_pass():
    pass
def test_setup(bad_setup):
    pass
def test_teardown(bad_teardown):
    pass
def test_blocking():
    assert False
''')
    today = utc_today()
    rows = [{**entry("tests/test_sample.py::test_" + name), "added": today.isoformat(), "expires": (today + timedelta(days=1)).isoformat()}
            for name in ("fail", "pass", "setup", "teardown")]
    (tmp_path / "quarantine.json").write_text(json.dumps(rows))
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = cpu_budget\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CI_CASE_", "PYTEST_"))}
    env["PYTHONPATH"] = str(Path(__file__).parents[1])
    command = [sys.executable, "-m", "pytest", "-p", "quarantine", "-c", "pytest.ini", "-q", "tests", "-n", "2", "--basetemp=" + str(tmp_path / "nested")]
    result = subprocess.run([*command, "-k", "not blocking", "--junitxml=quarantined.xml"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "QUARANTINED" in result.stdout and "xpassed" in result.stdout
    properties = wrapper.case_properties(tmp_path / "quarantined.xml", "rota_quarantine")
    assert set(properties) == {row["nodeid"] for row in rows}
    result = subprocess.run([*command, "-k", "blocking"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stdout + result.stderr


def test_summary_reports_flaky_and_quarantine_for_upload(wrapper, monkeypatch, tmp_path):
    shard = tmp_path / "shard"
    shard.mkdir()
    summary = shard / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("SHARD", "2")
    monkeypatch.setenv("GITHUB_JOB", "unit")
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    row = entry()
    report = shard / "junit-unit.xml"
    junit(report, '<skipped/>',
          '<properties><property name="rota_quarantine" value=' + quoteattr(json.dumps(row)) + '/></properties>')
    previous = shard / "junit-unit-retry.xml"
    previous.write_text('<testsuite><testcase name="old attempt"/></testsuite>', encoding="utf-8")
    wrapper.summary(shard)
    content = summary.read_text()
    assert "test_sample.py::test_retry" in content
    assert "expires 2026-11-15" in content
    assert "FLAKY" not in content and "old attempt" not in content and not output.exists()
    assert json.loads((shard / "shard.json").read_text()) == {
        "attempt": "1", "shard": "2", "suite": "unit", "quarantined": [{**row, "outcome": "skipped"}],
    }
    assert sorted(path.name for path in shard.iterdir()) == [
        previous.name, report.name, "shard.json", "summary.md",
    ]
    emitted = []
    monkeypatch.setattr(wrapper, "print", emitted.append, raising=False)
    wrapper.durations(shard)
    assert emitted == [report]

    report.write_text(report.read_text(encoding="utf-8").replace(
        "rota_quarantine", f"{LEGACY_PREFIX}_quarantine"), encoding="utf-8")
    wrapper.summary(shard)
    assert json.loads((shard / "shard.json").read_text())["quarantined"] == [{**row, "outcome": "skipped"}]


def test_retry_cannot_clear_a_cpu_failure_in_a_mixed_shard(wrapper, monkeypatch, tmp_path):
    report = tmp_path / "junit-unit.xml"
    monkeypatch.setenv("GITHUB_JOB", "unit")
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        report.write_text(
            '<testsuite><testcase classname="tests.test_sample" name="test_retry"><failure/></testcase>'
            '<testcase classname="tests.test_sample" name="test_cpu"><properties>'
            '<property name="rota_budget" value="cpu_budget"/></properties><failure/></testcase></testsuite>',
            encoding="utf-8")
        return 1

    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    assert wrapper.run_tests(["tests", "--junitxml=" + str(report)]) == 1
    assert len(calls) == 1
    assert {node for node, row in wrapper.case_rows([report]) if row["outcome"] == "failed"} == {
        "tests/test_sample.py::test_retry", "tests/test_sample.py::test_cpu",
    }


@pytest.mark.parametrize("include_cpu,workers", [(False, 0), (True, 2)])
def test_real_pytest_reruns_only_classified_failed_non_budget_nodes(tmp_path, wrapper, include_cpu, workers):
    plugin = nested_plugin(tmp_path)
    (tmp_path / "tests/quarantine.json").write_text("[]")
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = cpu_budget\n")
    (tmp_path / "tests/test_sample.py").write_text('''from pathlib import Path
import pytest
def record(name):
    path = Path(name)
    count = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(count))
    return count
def test_flaky():
    assert record('flaky') == 2
def test_green():
    assert record('green') == 1
@pytest.mark.cpu_budget
def test_cpu():
    assert record('cpu') == 2
''')
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CI_CASE_", "PYTEST_"))}
    env.update(GITHUB_JOB="unit", GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/1/merge",
               TMP=str(tmp_path), TEMP=str(tmp_path), PYTHONPATH=str(Path(__file__).parents[1]))
    script = wrapper.__file__
    result = subprocess.run([sys.executable, str(script), "run", "-c", "pytest.ini", "-p", plugin, "tests/test_sample.py",
        "-n", str(workers), "-m", "" if include_cpu else "not cpu_budget", "--basetemp=" + str(tmp_path / "nested"), "--junitxml=junit-unit.xml"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stdout + result.stderr
    assert (tmp_path / "flaky").read_text() == "1" and (tmp_path / "green").read_text() == "1"
    report = tmp_path / "junit-unit.xml"
    assert sorted(path.name for path in tmp_path.glob("junit-unit*")) == ["junit-unit.xml"]
    failures = {node for node, row in wrapper.case_rows([report]) if row["outcome"] == "failed"}
    expected = {"tests/test_sample.py::test_flaky"}
    if include_cpu:
        expected.add("tests/test_sample.py::test_cpu")
    assert failures == expected
    if include_cpu:
        assert (tmp_path / "cpu").read_text() == "1"
        assert wrapper.case_properties(report, "rota_budget") == {"tests/test_sample.py::test_cpu": "cpu_budget"}


def test_expired_quarantine_does_not_abort_unrelated_pytest_sessions(tmp_path):
    shutil.copyfile(Path(__file__).with_name('quarantine.py'), tmp_path / 'quarantine.py')
    tests = tmp_path / 'tests'
    tests.mkdir()
    stale = {**entry(), 'added': '2000-01-01', 'expires': '2000-01-02'}
    (tmp_path / 'quarantine.json').write_text(json.dumps([stale]))
    (tmp_path / 'conftest.py').write_text('pytest_plugins = ["quarantine"]')
    (tests / 'test_sample.py').write_text('def test_unrelated(): pass\ndef test_fail(): assert False\n')
    validity = tests / 'test_validity.py'
    validity.write_text("from pathlib import Path\nfrom datetime import date\nfrom quarantine import entries\ndef test_validity():\n    registry = entries(Path(__file__).parents[1] / 'quarantine.json', date(2026, 10, 3))\n    assert 'tests/test_sample.py::test_fail' in registry\n")
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(tmp_path), str(Path(__file__).parents[1])))}
    result = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', str(tests)], cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and '2 passed, 1 xfailed' in result.stdout
    assert 'Expired quarantine (still active)' in result.stdout and 'UsageError' not in result.stdout
    assert "tests/test_sample.py::test_fail: expired 2000-01-02, issue 525" in result.stdout


def test_repeated_wrapper_runs_do_not_duplicate_repo_path(wrapper, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.delenv("CI_CASE_MANIFEST", raising=False)
    report = tmp_path / "junit-unit.xml"
    def execute(*args, **kwargs):
        junit(report)
        return 0
    monkeypatch.setattr(wrapper.subprocess, "call", execute)
    root = str(Path(wrapper.__file__).resolve().parents[2])
    for _ in range(2):
        assert wrapper.run_tests(["--junitxml=" + str(report)]) == 0
        assert sys.path.count(root) == 1


def test_real_quarantine_plugin_registered_failure_is_xfail_without_retry(wrapper):
    script = Path(wrapper.__file__)
    root = script.parents[2]
    registry = root / "tests/quarantine.json"
    reviewed = [row for row in json.loads(registry.read_text()) if row["nodeid"].endswith("::test_flaky")]
    registry.write_text(json.dumps(reviewed))
    plugin = nested_plugin(root)
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "tests/test_sample.py").write_text('''from pathlib import Path
def test_flaky():
    count = Path('attempts.count')
    count.write_text(str(int(count.read_text()) + 1 if count.exists() else 1))
    assert False, 'registered ordinary failure'
''')
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CI_CASE_", "PYTEST_"))}
    env.update(GITHUB_JOB="unit", GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/1/merge",
               TMP=str(root), TEMP=str(root), PYTHONPATH=str(Path(__file__).parents[1]),
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    result = subprocess.run([sys.executable, str(script), "run", "-c", "pytest.ini", "-p", plugin,
                             "-q", "tests/test_sample.py", "--junitxml=junit-unit.xml", "--basetemp=nested"],
                            cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 xfailed" in result.stdout and (root / "attempts.count").read_text() == "1"
    report = root / "junit-unit.xml"
    node = reviewed[0]["nodeid"]
    assert wrapper.cases([report])[node]["outcome"] == "skipped"
    assert json.loads(wrapper.case_properties(report, "rota_quarantine")[node]) == reviewed[0]
    assert sorted(path.name for path in root.glob("junit-unit*")) == ["junit-unit.xml"]


@pytest.mark.parametrize("default", ["main", None])
@pytest.mark.parametrize("event,ref,allowed", WRAPPER_EVENTS)
def test_retry_push_eligibility_follows_the_default_branch(wrapper, monkeypatch, tmp_path, default, event, ref, allowed):
    if default is None:
        monkeypatch.delenv("GITHUB_EVENT_PATH")
    else:  # the same table with the branch names swapped
        ref = {"refs/heads/dev": "refs/heads/main", "refs/heads/main": "refs/heads/dev"}.get(
            ref, ref.replace("queue/dev/", "queue/main/"))
        (tmp_path / "event.json").write_text(json.dumps({"repository": {"default_branch": default}}), encoding="utf-8")
    test_retry_only_eligible_events_preserves_first_evidence(wrapper, monkeypatch, tmp_path, event, ref, allowed, False)
