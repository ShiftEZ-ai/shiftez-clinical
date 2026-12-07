"""Protect the main fast guard's admission, toolchain and checks."""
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
from trusted_ci import PR_BROWSER_SMOKE, PR_SMOKE
from workflow_privacy import CONTAINER_IMAGE, HOSTED_STEP, check, load


@pytest.fixture(scope="module")
def workflow():
    return check((WORKFLOWS / "main-guard.yml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def steps(workflow):
    return workflow["jobs"]["guard"]["steps"]


def test_main_guard_coalesces_main_runs_with_read_only_hosted_execution(workflow, steps):
    assert workflow["on"] == {"push": {"branches": ["main"]}, "workflow_dispatch": {}}
    assert workflow["concurrency"] == {"group": "main-guard", "cancel-in-progress": "true"}
    for filename in ("ci.yml", "push-privacy.yml"):
        other = load((WORKFLOWS / filename).read_text(encoding="utf-8"))
        assert other["concurrency"]["group"] != workflow["concurrency"]["group"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["defaults"]["run"] == {"shell": "bash", "working-directory": "candidate"}
    assert set(workflow["jobs"]) == {"guard"}
    job = workflow["jobs"]["guard"]
    assert job["if"] == "vars.HOSTED_CI_ENABLED == 'true' && !github.event.repository.private"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] == "10"
    assert {"permissions", "environment", "concurrency", "continue-on-error"}.isdisjoint(job)
    assert steps[0] == HOSTED_STEP
    assert all({"if", "continue-on-error"}.isdisjoint(step) for step in steps)


def test_main_guard_uses_the_digest_pinned_toolchain(workflow):
    container = workflow["jobs"]["guard"]["container"]
    assert set(container) == {"image"}
    assert CONTAINER_IMAGE.fullmatch(container["image"])


# Keep the existing pytest node IDs across the toolchain change.
def test_main_guard_restores_the_existing_cache_with_the_reviewed_actions(steps):
    """Use the reviewed candidate checkout with preinstalled dependencies."""
    ci = load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    ci_steps = ci["jobs"]["checks"]["steps"]
    checkout_pin = next(step["uses"] for step in ci_steps if step.get("uses", "").startswith("actions/checkout@"))
    assert all(step.get("id") != "dependency-cache" for step in steps)
    candidate, = [step for step in steps if "uses" in step]
    assert candidate["uses"] == checkout_pin
    assert candidate["with"] == {
        "path": "candidate",
        "ref": "${{ github.event_name == 'push' && github.sha || 'refs/heads/main' }}",
        "fetch-depth": "1",
        "persist-credentials": "false",
        "submodules": "false",
        "lfs": "false",
    }


def test_main_guard_installs_pins_and_runs_static_checks_and_build(steps):
    """Run every static check and build with the image's preinstalled tools."""
    run = {step["name"]: step["run"] for step in steps if "run" in step}
    assert {"Install the committed runtime pins", "Install hash-locked dependencies"}.isdisjoint(run)
    unavailable_tool = re.compile(r"\b(?:npm|npx|pip|gh|jq|docker|zstd)\b")
    for command in run.values():
        assert not unavailable_tool.search(command), command
        assert "hosted_ci.py runtime" not in command, command
    link_modules = "Link preinstalled Node modules"
    assert run[link_modules] == "ln -sfn /opt/ci/node_modules node_modules"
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


def test_main_guard_runs_the_fast_integration_and_hard_limit_tests(steps):
    step = next(step for step in steps if step.get("name") == "Run fast integration and hard-limit tests")
    assert step["env"]["ROTA_ALLOW_DISPOSABLE_TEST_DB"] == "yes"
    assert step["env"].get("TMPDIR") != "/dev/shm"
    command = shlex.split(step["run"].replace("\\\n", ""))
    options = [
        "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4",
        "--dist=worksteal", "--max-worker-restart=0", "--runxfail",
        "-m", "not (browser or postgres or cpu_budget or wall_benchmark)",
    ]
    required = {
        "tests/test_data_safety.py", "tests/test_mandatory_safety_rules.py",
        "tests/test_organisation_isolation.py", "tests/test_readme_empty.py",
    } | set(SMOKE_FILES["unit"]) | (PR_SMOKE - {PR_BROWSER_SMOKE})
    assert command[:len(options)] == options
    assert sorted(command[len(options):]) == sorted(required)
