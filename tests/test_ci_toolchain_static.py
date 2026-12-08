from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = spec_from_file_location("ci_toolchain_static", ROOT / ".github/scripts/ci_toolchain_static.py")
consumer = module_from_spec(SPEC)
SPEC.loader.exec_module(consumer)
CONFIG = "sha256:" + "a" * 64
MEDIA_TYPE = "application/vnd.docker.distribution.manifest.v2+json"


def commit(checkout):
    consumer.git(checkout, "add", "--all")
    consumer.git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Fixture")
    return consumer.git(checkout, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def checkouts(monkeypatch, tmp_path):
    checkout = tmp_path / "protected"
    checkout.mkdir()
    consumer.git(checkout, "init", "-q")
    fingerprint = sha256()
    for name in consumer.INPUTS:
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = name.encode()
        path.write_bytes(body)
        fingerprint.update(f"{sha256(body).hexdigest()}  {name}\n".encode())
    source = commit(checkout)
    monkeypatch.setattr(consumer, "SOURCE", source)
    monkeypatch.setattr(consumer, "LOCK", fingerprint.hexdigest())
    return SimpleNamespace(checkout=checkout, expected=source, token="synthetic-token", temp=tmp_path)


@pytest.fixture
def services(monkeypatch):
    stages = Mock()
    stages.image_manifest.return_value = (CONFIG, MEDIA_TYPE)
    for stage in ("image_manifest", "verify_attestation", "pull_image", "install_tools"):
        monkeypatch.setattr(consumer, stage, getattr(stages, stage))
    return stages


@pytest.mark.parametrize(("path", "message"), [
    ("requirements/ci-runtimes.json", "differ from the published toolchain source"),
    ("package-lock.json", "differ from the published toolchain source"),
    (".npmrc", "does not cover tracked npm settings"),
    ("node_modules/fixture", "does not cover tracked npm settings"),
    ("requirements/policy.lock", "differ from the published toolchain source"),
])
def test_incompatible_snapshot_fails_without_registry_lookup(checkouts, services, path, message):
    root = checkouts.checkout
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text("changed", encoding="utf-8")
    checkouts.expected = commit(root)

    with pytest.raises(ValueError, match=message):
        consumer.prepare(**vars(checkouts))
    assert not services.mock_calls


def test_mismatched_checkout_fails_before_registry_lookup(checkouts, services):
    with pytest.raises(ValueError, match="Unexpected protected proof checkout"):
        consumer.prepare(**{**vars(checkouts), "expected": "b" * 40})
    assert not services.mock_calls


@pytest.mark.parametrize("state", ["tracked", "staged", "untracked", "ignored"])
def test_dirty_checkout_including_ignored_inputs_fails_before_registry_lookup(checkouts, services, state):
    root = checkouts.checkout
    if state == "ignored":
        (root / ".git/info/exclude").write_text(".npmrc\n", encoding="utf-8")
    path = ".npmrc" if state in {"untracked", "ignored"} else "requirements/test.lock"
    (root / path).write_text("dirty input", encoding="utf-8")
    if state == "staged":
        consumer.git(root, "add", path)

    with pytest.raises(ValueError, match="requires a clean checkout"):
        consumer.prepare(**vars(checkouts))
    assert not services.mock_calls


def test_worktree_bytes_are_checked_even_when_git_hides_a_lock_change(checkouts, services):
    path = "requirements/test.lock"
    consumer.git(checkouts.checkout, "update-index", "--assume-unchanged", path)
    (checkouts.checkout / path).write_text("dirty lock", encoding="utf-8")
    with pytest.raises(ValueError, match="differ from the pinned lock fingerprint"):
        consumer.prepare(**vars(checkouts))
    assert not services.mock_calls


def test_measurement_push_requires_a_change_to_the_proof_workflow(checkouts):
    root = checkouts.checkout
    (root / "fixture.txt").touch()
    other = commit(root)
    with pytest.raises(ValueError, match="did not change the proof workflow"):
        consumer.check_push(root, checkouts.expected, other)
    (root / consumer.PROOF_WORKFLOW).touch()
    consumer.check_push(root, other, commit(root))


def test_confirmed_manifest_absence_produces_no_verified_measurement(checkouts, services):
    services.image_manifest.return_value = None

    assert consumer.prepare(**vars(checkouts)) == ()
    assert [call[0] for call in services.mock_calls] == ["image_manifest"]


@pytest.mark.parametrize("failing_stage", ["image_manifest", "verify_attestation", "pull_image", "install_tools"])
def test_toolchain_failures_propagate_and_stop_the_next_stage(checkouts, services, failing_stage):
    getattr(services, failing_stage).side_effect = ValueError("verification failed")

    with pytest.raises(ValueError, match="verification failed"):
        consumer.prepare(**vars(checkouts))

    assert [call[0] for call in services.mock_calls][-1] == failing_stage
    assert not list(checkouts.temp.glob("static-toolchain-*"))


def test_compatible_snapshot_uses_tools_only_after_registry_attestation_and_image_checks(checkouts, services):
    (checkouts.checkout / "fixture.txt").touch()
    checkouts.expected = commit(checkouts.checkout)

    assert consumer.prepare(**vars(checkouts)) == services.install_tools.return_value

    assert [call[0] for call in services.mock_calls] == [
        "image_manifest", "verify_attestation", "pull_image", "install_tools",
    ]
    services.verify_attestation.assert_called_once_with(checkouts.token)
    services.pull_image.assert_called_once_with(CONFIG, MEDIA_TYPE)


def test_attestation_requires_exact_hosted_publisher_and_source(monkeypatch):
    run = Mock()
    monkeypatch.setattr(consumer, "run", run)

    consumer.verify_attestation("synthetic-token")

    args, = run.call_args.args
    assert args == ["gh", "attestation", "verify", f"oci://{consumer.IMAGE}", "--repo", consumer.REPOSITORY,
                    "--bundle-from-oci", "--signer-workflow", f"{consumer.REPOSITORY}/.github/workflows/ci-toolchain.yml",
                    "--source-ref", "refs/heads/main", "--source-digest", consumer.SOURCE, "--deny-self-hosted-runners"]
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "synthetic-token"


@pytest.mark.parametrize("mismatch", ["Architecture", "Os", "Id", "RepoDigests", "Config", None])
def test_pulled_image_matches_platform_config_digest_and_lock(monkeypatch, mismatch):
    result = {"Architecture": "amd64", "Os": "linux", "Id": CONFIG, "RepoDigests": [consumer.IMAGE],
              "Config": {"Labels": {"ci.toolchain.lock": consumer.LOCK}}}
    failures = {"Architecture": "arm64", "Os": "windows", "Id": "other", "RepoDigests": ["other"],
                "Config": {"Labels": {"ci.toolchain.lock": "other"}}}
    if mismatch:
        result[mismatch] = failures[mismatch]
    run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps([result]).encode()))
    monkeypatch.setattr(consumer, "run", run)

    if mismatch:
        with pytest.raises(ValueError, match="Pulled image does not match"):
            consumer.validate_image(CONFIG, MEDIA_TYPE)
    else:
        consumer.validate_image(CONFIG, MEDIA_TYPE)
    assert run.call_args.args[0] == ["docker", "image", "inspect", consumer.IMAGE]


@pytest.mark.parametrize("matching", [True, False])
def test_containerd_digest_requires_the_matching_manifest_descriptor(monkeypatch, matching):
    result = {"Architecture": "amd64", "Os": "linux", "Id": consumer.DIGEST, "RepoDigests": [consumer.IMAGE],
              "Config": {"Labels": {"ci.toolchain.lock": consumer.LOCK}},
              "Descriptor": {"mediaType": MEDIA_TYPE, "digest": consumer.DIGEST if matching else CONFIG}}
    monkeypatch.setattr(consumer, "run", Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps([result]))))

    if matching:
        consumer.validate_image(CONFIG, MEDIA_TYPE)
    else:
        with pytest.raises(ValueError, match="Pulled image descriptor does not match"):
            consumer.validate_image(CONFIG, MEDIA_TYPE)


def test_cold_proof_rejects_a_warm_digest_and_bounds_the_pull(monkeypatch):
    run = Mock(return_value=SimpleNamespace(stdout=consumer.DIGEST + "\n"))
    validate = Mock()
    monkeypatch.setattr(consumer, "run", run)
    monkeypatch.setattr(consumer, "validate_image", validate)
    with pytest.raises(ValueError, match="already present"):
        consumer.pull_image(CONFIG, MEDIA_TYPE)
    assert run.call_count == 1
    validate.assert_not_called()

    run.reset_mock(return_value=True)
    run.return_value = SimpleNamespace(stdout="")
    consumer.pull_image(CONFIG, MEDIA_TYPE)
    assert run.call_args.args[0] == ["docker", "pull", "--platform", "linux/amd64", consumer.IMAGE]
    assert run.call_args.kwargs["timeout"] == 300
    validate.assert_called_once_with(CONFIG, MEDIA_TYPE)


@pytest.fixture
def extraction(monkeypatch, tmp_path):
    checkout = tmp_path / "protected"
    temp = tmp_path / "static-toolchain-fixture"
    (checkout / "requirements").mkdir(parents=True)
    temp.mkdir()
    files = {"python/bin/python3.13": b"python", "python/lib/libpython3.13.so.1.0": b"python library",
             "node/bin/node": b"node"}
    pins = {tool: {"files": {path.split("/", 1)[1]: sha256(body).hexdigest()
                             for path, body in files.items() if path.startswith(tool + "/")}}
            for tool in ("python", "node")}
    pins["python"]["version"] = "3.13.5"
    (checkout / "requirements/ci-runtimes.json").write_text(json.dumps(pins), encoding="utf-8")
    fixture = SimpleNamespace(checkout=checkout, temp=temp, calls=[], fail=None, files=files)

    def run(args, *, timeout, **kwargs):
        fixture.calls.append(tuple(args))
        assert timeout == 30
        if args[1:2] == ["create"] and fixture.fail == "create":
            raise subprocess.TimeoutExpired(args, timeout)
        if args[1:2] == ["rm"] and fixture.fail == "cleanup":
            raise subprocess.TimeoutExpired(args, timeout)
        if args[1:3] == ["container", "ls"]:
            return SimpleNamespace(stdout=b"f" * 64)
        if args[1:2] == ["cp"]:
            source = args[2].split(":", 1)[1]
            if source in {"/opt/ci/python", "/opt/ci/node/bin"}:
                for name, body in files.items():
                    if source.startswith("/opt/ci/" + name.split("/", 1)[0]):
                        path = temp / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(body)
            elif source == "/opt/ci/node_modules":
                (Path(args[3]) / "node_modules").mkdir()
                if fixture.fail == "node_modules":
                    raise subprocess.TimeoutExpired(args, timeout)
            else:
                assert Path(args[3]).is_dir()
        if args[0] == temp / "python/bin/python3":
            (temp / "venv/bin").mkdir(parents=True)
            (temp / "venv/lib/python3.13/site-packages").mkdir(parents=True)
        return SimpleNamespace(stdout=b"")

    monkeypatch.setattr(consumer, "run", run)
    return fixture


def test_extracts_from_stopped_isolated_container_and_recreates_host_venv(extraction):
    checkout, temp = extraction.checkout, extraction.temp
    assert consumer.install_tools(checkout, temp) == (temp / "venv/bin", temp / "node/bin")

    assert extraction.calls[0] == ("docker", "create", "--name", temp.name, "--pull=never", "--platform", "linux/amd64",
                                   "--network", "none", consumer.IMAGE, "/bin/false")
    assert extraction.calls[3] == (temp / "python/bin/python3", "-I", "-m", "venv", "--without-pip", temp / "venv")
    assert [call[1] for call in extraction.calls if call[0] == "docker"] == [
        "create", "cp", "cp", "cp", "cp", "cp", "rm",
    ]
    assert extraction.calls[-1] == ("docker", "rm", temp.name)
    assert (checkout / "node_modules").is_dir()
    assert not list(checkout.glob(".toolchain-copy-*"))


@pytest.mark.parametrize("path", ["python/bin/python3.13", "python/lib/libpython3.13.so.1.0", "node/bin/node"])
def test_rejects_a_changed_runtime_before_running_any_extracted_binary(extraction, path):
    extraction.files[path] = b"changed runtime"
    with pytest.raises(ValueError, match="runtime differs from its hash lock"):
        consumer.install_tools(extraction.checkout, extraction.temp)
    assert [call[1] for call in extraction.calls] == ["create", "cp", "cp", "rm"]
    assert not (extraction.checkout / "node_modules").exists()


def test_copy_timeout_identifies_stage_and_removes_partial_modules_and_container(extraction):
    extraction.fail = "node_modules"
    with pytest.raises(RuntimeError, match="Copy Node packages exceeded its 30s limit"):
        consumer.install_tools(extraction.checkout, extraction.temp)
    assert extraction.calls[-1] == ("docker", "rm", extraction.temp.name)
    assert not list(extraction.checkout.glob(".toolchain-copy-*"))
    assert not (extraction.checkout / "node_modules").exists()


def test_create_timeout_removes_a_container_created_before_the_client_timed_out(extraction):
    extraction.fail = "create"
    with pytest.raises(RuntimeError, match="Create stopped container exceeded its 30s limit"):
        consumer.install_tools(extraction.checkout, extraction.temp)
    assert extraction.calls[1] == ("docker", "container", "ls", "--all", "--quiet", "--filter",
                                   f"name=^/{extraction.temp.name}$")
    assert extraction.calls[-1] == ("docker", "rm", extraction.temp.name)


def test_cleanup_error_prevents_publishing_copied_modules(extraction):
    extraction.fail = "cleanup"
    with pytest.raises(RuntimeError, match="Remove stopped container exceeded its 30s limit"):
        consumer.install_tools(extraction.checkout, extraction.temp)
    assert not list(extraction.checkout.glob(".toolchain-copy-*"))
    assert not (extraction.checkout / "node_modules").exists()


def test_consumer_covers_the_build_fingerprint_in_publisher_order():
    build = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8").splitlines()
    arrays = {name: next(line.split("(", 1)[1].removesuffix(")").split() for line in build if line.startswith(name + "=("))
              for name in ("build_files", "context_files", "locks")}
    assert consumer.INPUTS == ("infra/ci-toolchain.Dockerfile", *arrays["build_files"], *arrays["context_files"],
                               *(f"requirements/{name}" for name in arrays["locks"]))


def workflow(path):
    return yaml.load((ROOT / path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_required_static_installs_and_has_no_dependency_on_proof_workflow():
    jobs = workflow(".github/workflows/ci.yml")["jobs"]
    static = jobs["static"]
    steps = {step.get("name"): step for step in static["steps"]}
    assert static["needs"] == "checks"
    assert static["runs-on"] == "ubuntu-24.04" and static["timeout-minutes"] == "10"
    assert "static" in jobs["ci-gate"]["needs"]
    assert re.fullmatch(r"ghcr\.io/shiftez-ai/shiftez-clinical-public@sha256:[0-9a-f]{64}",
                        static["container"]["image"])
    assert jobs["ci-gate"]["container"] == static["container"]
    assert jobs["ci-gate"]["defaults"]["run"]["shell"] == static["defaults"]["run"]["shell"] == "bash"
    assert not any("ci-toolchain-proof" in str(step) or "pip install" in step.get("run", "")
                   for job in (static, jobs["ci-gate"]) for step in job["steps"])
    assert "Install the committed runtime pins" not in steps
    assert "Install hash-locked dependencies" not in steps
    assert steps["Link preinstalled Node modules"]["run"] == "ln -sfnT /opt/ci/node_modules node_modules"
    assert steps["Typecheck"]["run"] == (
        'node ./node_modules/typescript/bin/tsc --noEmit -p apps/web/tsconfig.json '
        '--incremental --tsBuildInfoFile "$RUNNER_TEMP/tsbuildinfo/web.tsbuildinfo"'
    )


def run_static_context_budget(tmp_path, event, *, label="", bootstrap="false", budget_tracked=True,
                              base_ref="main", target_ref="refs/heads/main", default_branch="main"):
    jobs = workflow(".github/workflows/ci.yml")["jobs"]
    budget, = [s for s in jobs["static"]["steps"] if s.get("name") == "Check agent context budget"]
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    consumer.git(candidate, "init", "-q")
    agents = candidate / "AGENTS.md"
    agents.write_bytes(b"Base\n")
    base = commit(candidate)
    agents.write_bytes(b"Candidate with more context\n")
    if budget_tracked:
        budget_file = candidate / "ci/agent-context-budget.json"
        budget_file.parent.mkdir()
        size = agents.stat().st_size
        budget_file.write_text(json.dumps({"files": {"AGENTS.md": size}, "total_bytes": size}), encoding="utf-8")
    checker = "scripts/check_agent_context_budget.py"
    trusted_checker = tmp_path / ".trusted-controls" / checker
    trusted_checker.parent.mkdir(parents=True)
    trusted_checker.write_bytes((ROOT / checker).read_bytes())
    (candidate / checker).parent.mkdir()
    (candidate / checker).write_text("raise AssertionError('candidate checker executed')\n", encoding="utf-8")
    commit(candidate)
    payload = tmp_path / "event.json"
    payload.write_text(json.dumps({"pull_request": {"labels": [{"name": label}] if label else []},
                                   "repository": {"default_branch": "main"}}), encoding="utf-8")
    calls = tmp_path / "checker-calls"
    env = {**os.environ, "GITHUB_WORKSPACE": str(tmp_path), "PR_BASE": base, "EVENT_NAME": event,
           "GITHUB_EVENT_PATH": str(payload), "TRUSTED_BOOTSTRAP": bootstrap,
           "BASE_REF": base_ref, "TARGET_REF": target_ref, "DEFAULT_BRANCH": default_branch,
           "PINNED_TEST_PYTHON": sys.executable, "CHECKER_CALLS": str(calls)}
    run = 'python() { printf "%s\\n" "${3:-}" >> "$CHECKER_CALLS"; "$PINNED_TEST_PYTHON" "$@"; }\n' + budget["run"]
    result = subprocess.run(["bash", "-ec", run], cwd=candidate, env=env, capture_output=True, text=True, timeout=10)
    modes = calls.read_text(encoding="utf-8").split() if calls.exists() else []
    return result, modes


@pytest.mark.parametrize(("event", "label", "bootstrap", "status", "evidence"), [
    ("schedule", "", "false", 0, "budget matches"),
    ("pull_request", "", "false", 1, "context-increase"),
    ("pull_request", "context-increase", "false", 0, "Agent context changed"),
    ("pull_request", "context-increase", "true", 1, "Protected agent context budget controls are required"),
])
def test_static_context_budget_runs_with_the_preinstalled_python(tmp_path, event, label, bootstrap, status, evidence):
    result, _ = run_static_context_budget(tmp_path, event, label=label, bootstrap=bootstrap)
    assert result.returncode == status, result.stderr
    assert evidence in result.stdout + result.stderr
    assert "candidate checker executed" not in result.stderr


@pytest.mark.parametrize(("case", "event", "base_ref", "target_ref", "budget_tracked", "status", "modes"), [
    ("default-branch PR", "pull_request", "main", "refs/pull/1/merge", True, 0, ["--check", "--base"]),
    ("default-branch schedule", "schedule", "", "refs/heads/main", True, 0, ["--check"]),
    ("default-branch dispatch", "workflow_dispatch", "", "refs/heads/main", True, 0, ["--check"]),
    ("release PR", "pull_request", "release/v0.1.1", "refs/pull/2/merge", False, 0, ["--base"]),
    ("release push", "push", "", "refs/heads/release/v0.1.1", False, 0, []),
    ("default-branch PR deleting the budget", "pull_request", "main", "refs/pull/3/merge", False, 1, ["--check"]),
    ("PR head named like the default branch", "pull_request", "release/v0.1.1", "refs/heads/main", False, 0,
     ["--base"]),
])
def test_static_context_budget_checks_the_tracked_file_only_for_the_default_branch(
        tmp_path, case, event, base_ref, target_ref, budget_tracked, status, modes):
    result, actual = run_static_context_budget(
        tmp_path, event, label="context-increase", budget_tracked=budget_tracked,
        base_ref=base_ref, target_ref=target_ref,
    )
    assert result.returncode == status, (case, result.stderr)
    assert actual == modes, case
    if not budget_tracked and "--check" in modes:
        assert "ci/agent-context-budget.json" in result.stderr


def test_static_context_budget_fails_closed_without_the_default_branch(tmp_path):
    result, modes = run_static_context_budget(tmp_path, "pull_request", default_branch="")
    assert result.returncode == 1
    assert "The default branch is required for the agent context budget" in result.stdout
    assert modes == []


def test_proof_is_first_attempt_only_on_a_protected_main_push_and_scopes_the_token():
    proof = workflow(consumer.PROOF_WORKFLOW)
    assert proof["on"] == {"push": {"branches": ["main"], "paths": [consumer.PROOF_WORKFLOW]}}
    assert proof["permissions"] == {"contents": "read"}
    measure = proof["jobs"]["measure"]
    for guard in ("github.event_name == 'push'", "github.ref == 'refs/heads/main'", "github.ref_protected",
                  "github.sha == github.workflow_sha", "github.run_attempt == '1'", "!github.event.forced",
                  "github.event.repository.default_branch == 'main'"):
        assert guard in measure["if"]
    assert measure["runs-on"] == "ubuntu-24.04" and measure["timeout-minutes"] == "10"
    assert measure["strategy"] == {"fail-fast": "false", "matrix": {"setup": ["normal", "verified"]}}
    steps = measure["steps"]
    assert steps[1]["with"]["ref"] == "${{ github.sha }}"
    assert steps[1]["with"]["persist-credentials"] == "false"
    assert steps[2]["run"].endswith("check-push")
    assert [step["id"] for step in steps if "GH_TOKEN" in step.get("env", {})] == ["image"]
    assert steps[-1]["if"] == "matrix.setup == 'normal' || steps.image.outputs.available == 'true'"
