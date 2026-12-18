"""Protect the main fast guard's admission, toolchain and checks."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
sys.path.insert(0, str(ROOT / ".github/scripts"))
from hosted_ci import SMOKE_FILES
from main_guard import FAST_FILES, PARTS, SPLIT_FILES
from trusted_ci import PR_BROWSER_SMOKE, PR_SMOKE
from workflow_privacy import CONTAINER_IMAGE, HOSTED_STEP, check, load


@pytest.fixture(scope="module")
def workflow():
    return check((WORKFLOWS / "main-guard.yml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def steps(workflow):
    return workflow["jobs"]["guard"]["steps"]


@pytest.fixture(scope="module")
def split_steps(workflow):
    return workflow["jobs"]["split"]["steps"]


MARKERS = "not (browser or postgres or cpu_budget or wall_benchmark)"
TEST_OPTIONS = [
    "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4",
    "--dist=worksteal", "--max-worker-restart=0", "--runxfail", "-m", MARKERS,
]
PART_OPTIONS = ["-p", "main_guard", "--main-guard-part", "$PART"]


def step_command(steps, name):
    step = next(step for step in steps if step.get("name") == name)
    assert step["env"]["ROTA_ALLOW_DISPOSABLE_TEST_DB"] == "yes"
    assert step["env"].get("TMPDIR") != "/dev/shm"
    return step, shlex.split(step["run"].replace("\\\n", ""))


def test_main_guard_coalesces_main_runs_with_read_only_hosted_execution(workflow, steps):
    assert workflow["on"] == {"push": {"branches": ["main"]}, "workflow_dispatch": {}}
    assert workflow["concurrency"] == {"group": "main-guard", "cancel-in-progress": "true"}
    for filename in ("ci.yml", "push-privacy.yml"):
        other = load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        assert other["concurrency"]["group"] != workflow["concurrency"]["group"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["defaults"]["run"] == {"shell": "bash", "working-directory": "candidate"}
    assert set(workflow["jobs"]) == {"guard", "split"}
    for job in workflow["jobs"].values():
        assert job["if"] == "vars.HOSTED_CI_ENABLED == 'true' && !github.event.repository.private"
        assert job["runs-on"] == "ubuntu-24.04"
        assert job["timeout-minutes"] == "3"
        assert {"permissions", "environment", "concurrency", "continue-on-error", "needs"}.isdisjoint(job)
        assert job["steps"][0] == HOSTED_STEP
        assert all({"if", "continue-on-error"}.isdisjoint(step) for step in job["steps"])
    assert "strategy" not in workflow["jobs"]["guard"]
    split = workflow["jobs"]["split"]
    assert split["name"] == "Main hard-limit tests (${{ matrix.part }}/" + str(PARTS) + ")"
    assert split["strategy"] == {"fail-fast": "false", "matrix": {"part": [str(part) for part in range(1, PARTS + 1)]}}


def test_main_guard_uses_the_digest_pinned_toolchain(workflow):
    container = workflow["jobs"]["guard"]["container"]
    assert set(container) == {"image"}
    assert CONTAINER_IMAGE.fullmatch(container["image"])
    assert workflow["jobs"]["split"]["container"] == container


# Keep the existing pytest node IDs across the toolchain change.
def test_main_guard_restores_the_existing_cache_with_the_reviewed_actions(steps, split_steps):
    """Use the reviewed candidate checkout with preinstalled dependencies."""
    ci = load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    ci_steps = ci["jobs"]["checks"]["steps"]
    checkout_pin = next(step["uses"] for step in ci_steps if step.get("uses", "").startswith("actions/checkout@"))
    for job_steps in (steps, split_steps):
        assert all(step.get("id") != "dependency-cache" for step in job_steps)
        candidate, = [step for step in job_steps if "uses" in step]
        assert candidate["uses"] == checkout_pin
        assert candidate["with"] == {
            "path": "candidate",
            "ref": "${{ github.event_name == 'push' && github.sha || 'refs/heads/main' }}",
            "fetch-depth": "1",
            "persist-credentials": "false",
            "submodules": "false",
            "lfs": "false",
        }


def test_main_guard_installs_pins_and_runs_static_checks_and_build(steps, split_steps):
    """Run every static check and build with the image's preinstalled tools."""
    unavailable_tool = re.compile(r"\b(?:npm|npx|pip|gh|jq|docker|zstd)\b")
    link_modules = "Link preinstalled Node modules"
    for job_steps in (split_steps, steps):
        run = {step["name"]: step["run"] for step in job_steps if "run" in step}
        assert {"Install the committed runtime pins", "Install hash-locked dependencies"}.isdisjoint(run)
        for command in run.values():
            assert not unavailable_tool.search(command), command
            assert "hosted_ci.py runtime" not in command, command
        assert run[link_modules] == "ln -sfn /opt/ci/node_modules node_modules"
    assert [step["name"] for step in split_steps] == [
        HOSTED_STEP["name"], "Check out the main candidate", link_modules, "Run this part of the hard-limit tests",
    ]
    names = [step["name"] for step in steps]
    assert names.index("Check out the main candidate") < names.index(link_modules)
    for step in ("Typecheck", "Generated contracts", "Build and stamp the web client"):
        assert names.index(link_modules) < names.index(step)
    assert run["Lint"].splitlines() == [
        "python -m ruff check --select F821,F822,F823 --output-format=concise .",
        "python scripts/check_web_permission_literals.py",
    ]
    assert run["Typecheck"] == "node ./node_modules/typescript/bin/tsc --noEmit -p apps/web/tsconfig.json"
    assert run["Generated contracts"] == "python scripts/generate_contracts.py --check"
    assert run["Check workflow privacy"] == "python -I .github/scripts/workflow_privacy.py .github/workflows"
    assert run["Build and stamp the web client"] == "python scripts/build_web.py && python scripts/compiled_client.py stamp"


@pytest.mark.parametrize(("head_count", "expected_status"), [(0, 1), (1, 0), (2, 1)])
def test_main_guard_requires_one_migration_head(steps, tmp_path, head_count, expected_status):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (tmp_path / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n", encoding="utf-8")
    for head in range(head_count):
        (versions / f"revision_{head}.py").write_text(f"revision = 'head{head}'\ndown_revision = None\n", encoding="utf-8")
    run = next(step["run"] for step in steps if step.get("name") == "Require exactly one migration head")
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), env.get("PATH", os.defpath)))
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", run], cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode == expected_status, result.stderr
    if expected_status:
        assert "Exactly one migration head is required" in result.stderr
    else:
        assert result.stdout.strip() == "head0"


def test_main_guard_runs_the_fast_integration_and_hard_limit_tests(steps, split_steps):
    _, command = step_command(steps, "Run fast integration and hard-limit tests")
    split, split_command = step_command(split_steps, "Run this part of the hard-limit tests")
    assert split["env"]["PART"] == "${{ matrix.part }}"
    required = {
        "tests/test_data_safety.py", "tests/test_mandatory_safety_rules.py",
        "tests/test_organisation_isolation.py", "tests/test_readme_empty.py",
    } | set(SMOKE_FILES["unit"]) | (PR_SMOKE - {PR_BROWSER_SMOKE})
    assert command[:len(TEST_OPTIONS)] == TEST_OPTIONS
    assert command[len(TEST_OPTIONS):] == list(FAST_FILES)
    plugin_path = ["PYTHONPATH=$PWD/.github/scripts"]
    assert split_command[:len(plugin_path + TEST_OPTIONS + PART_OPTIONS)] == plugin_path + TEST_OPTIONS + PART_OPTIONS
    assert split_command[len(plugin_path + TEST_OPTIONS + PART_OPTIONS):] == list(SPLIT_FILES)
    assert set(FAST_FILES).isdisjoint(SPLIT_FILES)
    assert sorted(FAST_FILES + SPLIT_FILES) == sorted(required)


def test_main_guard_parts_collect_every_selected_test_exactly_once(tmp_path):
    """The fast job and each split part together collect the single-run selection, with no test in two jobs."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / ".github/scripts"), env.get("PYTHONPATH"))))
    report = tmp_path / "selections.json"
    invocations = [
        [*FAST_FILES, *SPLIT_FILES],
        [*FAST_FILES],
        *[["-p", "main_guard", "--main-guard-part", str(part), *SPLIT_FILES] for part in range(1, PARTS + 1)],
    ]
    collector = (
        "import json, pathlib, sys, pytest\n"
        "markers, raw, out = sys.argv[1:4]\n"
        "selections = []\n"
        "class Collect:\n"
        "    def __init__(self): self.nodes = []\n"
        "    def pytest_collection_finish(self, session): self.nodes = [item.nodeid for item in session.items]\n"
        "for args in json.loads(raw):\n"
        "    plugin = Collect()\n"
        "    code = pytest.main(['--collect-only', '--assert=plain', '-qq', '-p', 'no:cacheprovider', '-p', 'no:cov', '-p', 'no:xdist', '-m', markers, *args], plugins=[plugin])\n"
        "    if code != 0: raise SystemExit(code)\n"
        "    selections.append(plugin.nodes)\n"
        "pathlib.Path(out).write_text(json.dumps(selections), encoding='utf-8')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", collector, MARKERS, json.dumps(invocations), str(report)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    selections = json.loads(report.read_text(encoding="utf-8"))
    everything, *jobs = selections
    assert all(jobs) and len(everything) == len(set(everything))
    assert sorted(node for job in jobs for node in job) == sorted(everything)
