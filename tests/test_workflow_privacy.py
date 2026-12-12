"""Pipeline regression: environments may disclose names, never destination URLs."""
import base64
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import yaml

HELPERS = Path(__file__).resolve().parents[1] / ".github/scripts"
if not HELPERS.is_dir():
    HELPERS = Path(__file__).resolve().parent
sys.path.insert(0, str(HELPERS))
import workflow_privacy

SHELL = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


class WorkflowPrivacyTests(unittest.TestCase):
    def test_pr1_workflows_use_read_only_guard_events(self):
        root=HELPERS if (HELPERS/'ci.yml').is_file() else HELPERS.parent/'workflows'
        for name in ('ci.yml','ci-tests.yml','working-policy.yml'):
            text=(root/name).read_text()
            self.assertNotIn('pull_request_target',text)
        guard=yaml.load((root/'working-policy.yml').read_text(),Loader=yaml.BaseLoader)
        self.assertEqual(set(guard['on']),{'pull_request'})
        self.assertEqual(guard['permissions'],{'contents':'read'})
        steps = guard['jobs']['policy']['steps']
        bootstrap = next(index for index, step in enumerate(steps) if step.get('id') == 'bootstrap')
        checkout, = [step for step in steps[:bootstrap] if step.get('uses', '').startswith('actions/checkout@')
                     and not step['with'].get('path')]
        self.assertNotIn('if', checkout)
        self.assertEqual(checkout['with']['ref'],'refs/heads/${{ github.event.repository.default_branch }}')
        self.assertEqual(checkout['with']['persist-credentials'],'false')

    def test_all_workflows_match_privacy_policy(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        for path in sorted([*root.glob("*.yml"), *root.glob("*.yaml")]):
            with self.subTest(workflow=path.name):
                workflow_privacy.check(path.read_text(encoding="utf-8"), ".github/workflows/" + path.name)

    def test_review_verdict_uses_read_only_permissions_and_protected_controls(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        jobs = workflow_privacy.load((root / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        gate = jobs["ci-gate"]
        self.assertEqual(gate["permissions"], {
            "actions": "read", "contents": "read", "pull-requests": "read", "issues": "read",
        })
        self.assertFalse(any("issues" in job.get("permissions", {}) for job in jobs.values() if job is not gate))
        review, = [s for s in gate["steps"] if s.get("name") == "Verify independent critical review verdict"]
        self.assertEqual(review["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        protected_command = (
            'python3 -I .trusted-verdict/.github/scripts/review_verdict.py '
            '--fetch-event "$GITHUB_EVENT_PATH" --repo candidate'
        )
        self.assertEqual(review["run"].splitlines()[-1], protected_command)
        mock_python = 'python3() { printf "%s\n" "$*"; }\n'
        for bootstrap, status in (("false", 0), ("true", 1)):
            with self.subTest(bootstrap=bootstrap):
                result = subprocess.run(
                    [SHELL, "-ec", mock_python + review["run"]], capture_output=True, text=True, timeout=5,
                    env={**os.environ, "TRUSTED_BOOTSTRAP": bootstrap, "GITHUB_EVENT_PATH": "pr-event.json"},
                )
                self.assertEqual(result.returncode, status, result.stderr)
                if status:
                    self.assertEqual(result.stdout.strip(), "Protected review verdict controls are required")
                else:
                    self.assertIn(".trusted-verdict/.github/scripts/review_verdict.py", result.stdout)

    def test_pr_web_build_moves_off_checks_only_when_browser_inputs_are_unused(self):
        root = HELPERS if (HELPERS / "ci.yml").is_file() else HELPERS.parent / "workflows"
        jobs = workflow_privacy.load((root / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        steps = {step.get("name") or step.get("id"): step for step in jobs["checks"]["steps"]}
        default_pr = ("github.event_name == 'pull_request' "
                      "&& github.event.pull_request.base.ref == github.event.repository.default_branch")
        ordinary_plan = "steps.affected-scope.outputs.scope == ''"
        prepare = steps["dependency-cache"]["if"]
        self.assertEqual(prepare, f"{ordinary_plan} && !({default_pr}"
                         " && steps.plan.outputs.browser_count == '0' && steps.plan.outputs.unit_count != '0')")
        for name in ("Install the committed runtime pins", "Prepare the hash-locked wheel downloads",
                     "Install hash-locked dependencies"):
            with self.subTest(step=name):
                self.assertEqual(steps[name]["if"], prepare)

        privacy = steps["Reject environment and status destination URLs"]
        self.assertEqual(privacy["if"], ordinary_plan)
        self.assertEqual(privacy["env"]["POLICY_PYTHON"], "${{ steps.policy-python.outputs.python }}")

        checks_build = steps["Build web assets and compiled client modules"]
        setup_id = steps["Install hash-locked dependencies"]["id"]
        self.assertEqual(checks_build["env"]["DEPENDENCY_SETUP"], f"${{{{ steps.{setup_id}.outcome }}}}")
        self.assertEqual(checks_build["env"]["UNIT_COUNT"], "${{ steps.plan.outputs.unit_count }}")
        script = 'python() { printf "%s\\n" "$*"; }\n' + checks_build["run"]
        for setup, browsers, units, status, commands in (
            ("skipped", "0", "1", 0, []),
            ("skipped", "0", "0", 1, []),
            ("skipped", "0", "", 1, []),
            ("skipped", "1", "1", 1, []),
            ("success", "0", "0", 0, ["scripts/build_web.py", "scripts/compiled_client.py stamp"]),
        ):
            with self.subTest(setup=setup, browser_count=browsers, unit_count=units):
                env = {**os.environ, "DEPENDENCY_SETUP": setup, "BROWSER_COUNT": browsers,
                       "UNIT_COUNT": units, "GITHUB_EVENT_NAME": "pull_request"}
                result = subprocess.run([SHELL, "-ec", script], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stdout.splitlines(), commands)

        for step in jobs["static"]["steps"]:
            self.assertNotIn("scripts/build_web.py", step.get("run", ""))
            self.assertNotIn("scripts/compiled_client.py stamp", step.get("run", ""))

    def test_only_reviewed_trigger_names_are_accepted_in_each_form(self):
        names = ["push", "pull_request", "merge_group", "schedule", "workflow_dispatch", "workflow_call"]
        for name in names:
            with self.subTest(name=name):
                workflow_privacy.check(f"on: {name}")
        workflow_privacy.check(yaml.safe_dump({"on": names}))
        workflow_privacy.check(yaml.safe_dump({"on": dict.fromkeys(names)}))
        with patch.object(workflow_privacy, "load", return_value={True: dict.fromkeys(names)}):
            workflow_privacy.check("")

    def test_other_trigger_names_are_refused_in_each_form(self):
        for name in ("issues", "discussion_comment", "repository_dispatch", "release", "future_event"):
            for text in (f"on: {name}", f"on: [push, {name}]", f'"on": {{{name}: null}}'):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, name + " is forbidden"):
                    workflow_privacy.check(text)
            with patch.object(workflow_privacy, "load", return_value={True: [name]}):
                with self.assertRaisesRegex(ValueError, name + " is forbidden"):
                    workflow_privacy.check("")

    def test_nested_trigger_list_entry_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Workflow trigger must be a name"):
            workflow_privacy.check("on: [push, [workflow_call]]")

    def test_pull_request_target_is_refused_in_each_trigger_form(self):
        for text in ("on: pull_request_target", "on: [push, pull_request_target]",
                     '"on": {pull_request_target: {types: [opened]}}'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "pull_request_target is forbidden"):
                workflow_privacy.check(text)
        workflow_privacy.check("on: [push, pull_request, merge_group]")

    def test_workflow_run_and_issue_comment_are_refused_in_each_trigger_form(self):
        for trigger in ("workflow_run", "issue_comment"):
            for text in (f"on: {trigger}", f"on: [push, {trigger}]", f'"on": {{{trigger}: null}}',
                         f"true: [{trigger}]"):
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, trigger + " is forbidden"):
                    workflow_privacy.check(text)
            with patch.object(workflow_privacy, "load", return_value={True: {trigger: None}}):
                with self.assertRaisesRegex(ValueError, trigger + " is forbidden"):
                    workflow_privacy.check("")

    def test_local_and_pinned_actions_are_allowed(self):
        for action in ("./.github/actions/check", "actions/checkout@" + "a" * 40, "actions/cache/restore@" + "b" * 40):
            with self.subTest(action=action):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        workflow_privacy.check("jobs: {test: {uses: ./.github/workflows/ci-tests.yml}}")

    def test_local_uses_cannot_escape_actions_or_call_workflows_as_steps(self):
        for action in ("./actions/check", "./.github/actions/../check", "./.github/actions//check",
                       "./.github/actions/", "./.github/workflows/ci-tests.yml"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "approved local path"):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        with self.assertRaisesRegex(ValueError, "approved local path"):
            workflow_privacy.check("jobs: {test: {uses: ./.github/workflows/unreviewed.yml}}")

    def test_only_the_main_browser_sweep_may_call_the_ci_pipeline(self):
        caller = "jobs: {sweep: {uses: ./.github/workflows/ci.yml}}"
        workflow_privacy.check(caller, workflow_privacy.PIPELINE_CALLER)
        for path in (None, ".github/workflows/main-guard.yml", "main-browser-sweep.yml",
                     ".github/workflows/main-browser-sweep.yaml"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "External/unreviewed reusable workflow"):
                workflow_privacy.check(caller, path)
        with self.assertRaisesRegex(ValueError, "approved local path"):
            workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": "./.github/workflows/ci.yml"}]
            }}}), workflow_privacy.PIPELINE_CALLER)
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
            folder = Path(directory)
            (folder / "main-browser-sweep.yml").write_text(caller, encoding="utf-8")
            with patch.object(sys, "argv", ["workflow_privacy.py", str(folder)]):
                workflow_privacy.main()
                (folder / "other.yml").write_text(caller, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "External/unreviewed reusable workflow is forbidden: sweep"):
                    workflow_privacy.main()

    def test_unpinned_or_invalid_actions_are_refused(self):
        for action in ("actions/checkout@v4", "actions/cache/restore@main", "actions/checkout@" + "a" * 39,
                       "actions/checkout@" + "z" * 40, "docker://example", "./"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "full commit SHA"):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {
                    "runs-on": "ubuntu-24.04", "steps": [workflow_privacy.HOSTED_STEP, {"uses": action}]
                }}}))
        with self.assertRaisesRegex(ValueError, "full commit SHA"):
            workflow_privacy.check("jobs: {test: {uses: owner/repo@main}}")

    def test_step_and_default_shells_are_named_shells_only(self):
        hosted = workflow_privacy.HOSTED_STEP
        for shell in ("bash", "sh", "pwsh", "python"):
            with self.subTest(shell=shell):
                workflow_privacy.check(yaml.safe_dump({"jobs": {"checks": {"runs-on": "ubuntu-24.04",
                    "steps": [hosted, {"run": "true", "shell": shell}]}}}))
        for shell in ("./tools/shell", "/usr/bin/bash", "bash {0}", "perl {0}", "${{ vars.SHELL }}"):
            for document in ({"jobs": {"checks": {"runs-on": "ubuntu-24.04", "steps": [hosted, {"run": "true", "shell": shell}]}}},
                             {"defaults": {"run": {"shell": shell}}, "jobs": {"checks": {"runs-on": "ubuntu-24.04", "steps": [hosted]}}}):
                with self.subTest(shell=shell), self.assertRaisesRegex(ValueError, "Workflow shell must be one of"):
                    workflow_privacy.check(yaml.safe_dump(document))

    def test_hosted_label_allowed(self):
        workflow_privacy.check(yaml.safe_dump({"jobs":{"checks":{"runs-on":"ubuntu-24.04","steps":[workflow_privacy.HOSTED_STEP]}}}))

    def test_quoted_or_inline_runner_keys_cannot_hide_nonhosted_label(self):
        workflow_privacy.check(yaml.safe_dump({'jobs':{'checks':{'runs-on':'ubuntu-24.04','steps':[workflow_privacy.HOSTED_STEP]}}}))
        for text in ('"runs-on": self-hosted',"'runs-on': [self-hosted, linux]",'{"runs-on":"self-hosted"}'):
            with self.subTest(text=text),self.assertRaises(ValueError):workflow_privacy.check(text)

    def test_self_hosted_or_unreviewed_runner_is_refused(self):
        for label in ('self-hosted','[self-hosted, linux]','${{ vars.RUNNER }}','{group: private}'):
            with self.subTest(label=label),self.assertRaises(ValueError):workflow_privacy.check("runs-on: "+label)
    def test_name_only_environment_allowed(self):
        workflow_privacy.check(yaml.safe_dump({"jobs":{"publish":{"runs-on":"ubuntu-24.04","environment":{"name":"production"},"steps":[workflow_privacy.HOSTED_STEP]}}}))

    def test_inline_and_block_urls_refused(self):
        for value in ("environment: {name: dev, url: ${{ inputs.address }}}", "environment:\n  name: dev\n  url: https://example.invalid",
                      'environment: {"name": dev, "url": https://example.invalid}', "env:\n  X: ${{ environment.url }}"):
            with self.subTest(value=value), self.assertRaises(ValueError): workflow_privacy.check(value)

    def test_status_url_payloads_refused(self):
        for value in ("gh api statuses -f target_url=https://example.invalid", "gh api deployments/statuses --input body.json # environment_url",
                      'body={"environment_url":"https://example.invalid"}'):
            with self.subTest(value=value), self.assertRaises(ValueError): workflow_privacy.check(value)


class DefaultBranchTests(unittest.TestCase):
    REPO = Path(__file__).resolve().parents[1]

    def test_no_workflow_or_trusted_script_hard_codes_the_integration_branch(self):
        paths = [*sorted((self.REPO / ".github/workflows").glob("*.y*ml")), *sorted((self.REPO / ".github/scripts").glob("*.py")),
                 *sorted((self.REPO / "ci").glob("*.py")), self.REPO / "scripts/affected_tests.py"]
        self.assertGreater(len(paths), 10)
        offenders = []
        for path in paths:
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines):
                where = path.relative_to(self.REPO).as_posix() + ":" + str(number + 1)
                if "refs/heads/dev" in line or "branch=dev" in line or "queue/dev/" in line or line.strip() == "- dev":
                    offenders.append(where)
        self.assertEqual(offenders, [])
        for name, branches in (("ci.yml", ["release/*"]), ("main-guard.yml", ["main"]),
                               ("dependency-graph.yml", ["main"]), ("image.yml", ["main"])):
            doc = yaml.load((self.REPO / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
            self.assertEqual(doc["on"]["push"]["branches"], branches)
        ci = yaml.load((self.REPO / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertNotIn("branches", ci["on"]["pull_request"])
        self.assertNotIn("merge_group", ci["on"])
        self.assertNotIn("paths", ci["on"]["pull_request"])
        self.assertNotIn("paths-ignore", ci["on"]["pull_request"])
        for suite in ("unit", "browser"):
            self.assertIn(f"needs.checks.outputs.{suite}_count != '0'", ci["jobs"][suite]["if"])
        self.assertNotIn("browser_count", ci["jobs"]["unit"]["if"])
        for job in ("unit", "browser"):
            self.assertEqual(ci["jobs"][job]["uses"], "./.github/workflows/ci-tests.yml")
            for sha in ("base_sha", "census_base_sha", "candidate_sha", "trusted_sha"):
                self.assertEqual(ci["jobs"][job]["with"][sha], "${{ needs.checks.outputs." + sha + " }}")

    def test_default_branch_image_keeps_the_dev_tag_names(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        script = next(step["run"] for step in doc["jobs"]["publish"]["steps"] if step.get("id") == "push")
        block = script[script.index("case "):script.index("esac") + 4]
        commit = "0123456789ab" + "c" * 28
        for default in ("dev", "main", ""):
            other = "main" if default == "dev" else "dev"
            for ref_type, ref_name, expected in (
                    ("branch", default, "img:dev img:dev-0123456789ab" if default else None),
                    ("tag", "v1.2.3-rc.2", "img:v1.2.3-rc.2"), ("tag", "v1.2.3", None),
                    ("branch", other, None), ("branch", "release/v1.2.3", None), ("branch", "feature", None)):
                with self.subTest(default=default, ref=ref_type + "/" + ref_name):
                    env = {**os.environ, "REF_TYPE": ref_type, "REF_NAME": ref_name, "COMMIT": commit,
                           "DEFAULT_BRANCH": default}
                    result = subprocess.run([SHELL, "-c", 'set -euo pipefail; image=img\n' + block + '\necho "${tags[@]}"'],
                                            env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.stdout.strip() if result.returncode == 0 else None, expected, result.stderr)

    def test_public_image_requires_main_and_a_passing_scan_before_push_and_attestation(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        jobs = doc["jobs"]
        self.assertEqual(set(doc["on"]), {"push"})
        self.assertEqual(doc["on"]["push"], {"branches": ["main"], "tags": ["v*"]})
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertEqual(jobs["publish"]["permissions"], {
            "contents": "read", "packages": "write", "id-token": "write", "attestations": "write",
        })
        for name, job in jobs.items():
            if name not in {"publish", "promote", "staging-handoff"}:
                permissions = job.get("permissions", {})
                self.assertTrue(permissions == "read-all" or
                                (isinstance(permissions, dict) and set(permissions.values()) <= {"read"}))

        scan, login, push, public_push, attest = jobs["publish"]["steps"][-5:]
        self.assertEqual(scan["id"], "scan")
        self.assertNotIn("if", scan)
        scripts = "\n".join(step.get("run", "") for step in jobs["publish"]["steps"])
        self.assertEqual(scripts.count("docker buildx build "), 1)
        self.assertEqual(scripts.count("scripts/scan_public_image.py "), 1)
        self.assertNotIn("continue-on-error", scan)
        self.assertTrue(scan["run"].startswith("set -euo pipefail\n"))
        self.assertIn("--provenance=false", scan["run"])
        self.assertIn('--output "type=docker,dest=$archive" --iidfile "$iid"', scan["run"])
        self.assertIn("--build-arg PUBLIC_IMAGE=1", scan["run"])
        self.assertNotIn("--push", scan["run"])
        self.assertNotIn("--tag", scan["run"])
        self.assertNotIn("docker image tag", scan["run"])
        scanner = 'python3 scripts/scan_public_image.py "$archive" "$base_config" "$image_id"'
        self.assertLess(scan["run"].index(scanner), scan["run"].index("docker image load"))
        passed = f"steps.{scan['id']}.outcome == 'success'"
        self.assertEqual(login["if"], passed)
        self.assertEqual(push["id"], "push")
        self.assertEqual(push["if"], passed)
        self.assertEqual(push["env"]["IMAGE_ID"], "${{ steps.scan.outputs.image-id }}")
        # Candidate tags publish and attest their public image too.
        self.assertEqual(public_push["if"], passed)
        self.assertEqual(scan["env"]["REF_TYPE"], "${{ github.ref_type }}")
        self.assertEqual(scan["env"]["REF_NAME"], "${{ github.ref_name }}")
        self.assertEqual(public_push["env"], {
            "IMAGE": "${{ steps.scan.outputs.public-image }}", "TAG": "${{ steps.scan.outputs.public-tag }}",
            "IMAGE_ID": "${{ steps.scan.outputs.image-id }}",
        })
        self.assertEqual(jobs["publish"]["outputs"], {
            "digest": "${{ steps.push.outputs.digest }}", "public-digest": "${{ steps.public_push.outputs.digest }}",
            "public-image": "${{ steps.scan.outputs.public-image }}", "build-attempt": "${{ github.run_attempt }}",
        })
        self.assertEqual(attest["if"], f"steps.{public_push['id']}.outcome == 'success'")
        self.assertRegex(attest["uses"], r"^actions/attest-build-provenance@[0-9a-f]{40}$")
        self.assertEqual(attest["with"], {
            "subject-name": "${{ steps.scan.outputs.public-image }}",
            "subject-digest": "${{ steps.public_push.outputs.digest }}",
            "push-to-registry": "true",
            "create-storage-record": "false",
        })

    def test_staging_handoff_scopes_release_access_to_candidate_tags(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        handoff = doc["jobs"]["staging-handoff"]
        self.assertEqual(handoff["needs"], "publish")
        self.assertEqual(handoff["if"], (
            "github.ref_type == 'tag' && startsWith(github.ref_name, 'v') && contains(github.ref_name, '-rc.')"
        ))
        self.assertEqual(handoff["permissions"], {"contents": "write", "actions": "read", "security-events": "read"})
        self.assertEqual(handoff["steps"][0], workflow_privacy.HOSTED_STEP)
        self.assertEqual(handoff["steps"][1]["env"], {
            "GH_TOKEN": "${{ github.token }}",
            "GH_REPO": "${{ github.repository }}",
            "DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
            "IMAGE_REPOSITORY": "${{ needs.publish.outputs.public-image }}",
            "DIGEST": "${{ needs.publish.outputs.public-digest }}",
            "BUILD_ATTEMPT": "${{ needs.publish.outputs.build-attempt }}",
        })
        for job in doc["jobs"].values():
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"^[\w./-]+@[0-9a-f]{40}$")

    def test_final_tags_only_run_the_promotion_job(self):
        doc = yaml.load((self.REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
        jobs = doc["jobs"]
        candidate = "contains(github.ref_name, '-rc.')"
        self.assertEqual(jobs["publish"]["if"], f"github.ref_type != 'tag' || {candidate}")
        promotion = jobs["promote"]
        self.assertEqual(promotion["if"], f"github.ref_type == 'tag' && !{candidate}")
        self.assertEqual(promotion["permissions"], {"contents": "read", "packages": "write"})
        self.assertEqual(promotion["steps"][0], workflow_privacy.HOSTED_STEP)
        self.assertIs(promotion["steps"][0], jobs["publish"]["steps"][0])
        self.assertEqual(promotion["steps"][1]["uses"], jobs["publish"]["steps"][-4]["uses"])
        self.assertEqual(promotion["steps"][2]["env"], {"GH_TOKEN": "${{ github.token }}"})

    def test_only_public_build_disables_install_time_bytecode(self):
        dockerfile = (self.REPO / "infra/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG PUBLIC_IMAGE=0", dockerfile.splitlines())
        install = dockerfile.split("RUN if [ -n \"$CI_PIP_INDEX_URL\" ]; then", 1)[1].split("\nCOPY ", 1)[0]
        stubs = 'python() { printf "%s\\n" "$@"; }; groupadd() { :; }; useradd() { :; };\n'
        for public in ("0", "1"):
            with self.subTest(public=public):
                env = {**os.environ, "PUBLIC_IMAGE": public, "CI_PIP_INDEX_URL": ""}
                result = subprocess.run([SHELL, "-ec", stubs + 'if [ -n "$CI_PIP_INDEX_URL" ]; then' + install],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0)
                self.assertIn("--require-hashes", result.stdout.splitlines())
                self.assertEqual("--no-compile" in result.stdout.splitlines(), public == "1")


def test_staging_handoff_binds_gate_attempt_and_preserves_immutable_asset(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    script = doc["jobs"]["staging-handoff"]["steps"][1]["run"]
    repository, tag, commit, annotated = "owner/repo", "v1.2.3-rc.4", "a" * 40, "b" * 40
    ref = f"refs/tags/{tag}"
    signer = f"{repository}/.github/workflows/image.yml"
    digest = "sha256:" + "c" * 64
    image = "ghcr.io/owner/repo-public"
    asset = tmp_path / "handoff.json"
    env = {
        "GITHUB_REPOSITORY": repository, "GITHUB_SHA": commit,
        "GITHUB_RUN_ID": "21", "GITHUB_RUN_ATTEMPT": "2",
        "DEFAULT_BRANCH": "main", "DIGEST": digest, "IMAGE_REPOSITORY": image, "RUNNER_TEMP": str(tmp_path),
    }
    ci = {"id": 51, "event": "push", "run_attempt": 3, "head_sha": commit, "head_branch": "release/v1.2.3",
          "head_repository": {"full_name": repository}, "created_at": "2026-01-01T00:00:00Z",
          "status": "completed", "conclusion": "success"}
    gate = {"id": 61, "name": "ci-gate", "run_id": 51, "run_attempt": 3, "head_sha": commit,
            "status": "completed", "conclusion": "success", "steps": [
                {"name": "Verify reused merge-group reports", "conclusion": "skipped"},
                {"name": "Trusted source/node/canary/allowance verdict", "conclusion": "success"},
            ]}

    def run_handoff(*, current_gate=gate, previous=None, prior_status="success", draft=False,
                    ci_runs=(ci,), build_attempt="2", tag_name=tag, view_error="release not found"):
        tag_ref = f"refs/tags/{tag_name}"
        run_env = {
            **env, "GITHUB_REF_NAME": tag_name, "GITHUB_REF": tag_ref,
            "GITHUB_WORKFLOW_REF": f"{signer}@{tag_ref}", "BUILD_ATTEMPT": build_attempt,
        }
        writes = []

        def command(args, **kwargs):
            tool, endpoint, *_ = args[1:]
            if tool == "api":
                prefix = f"repos/{repository}/"
                assert endpoint.startswith(prefix)
                analysis = {"tool": {"name": "CodeQL"}, "commit_sha": commit, "category": "python", "error": ""}
                return json.dumps({
                    f"git/ref/tags/{tag_name}": {"object": {"type": "tag", "sha": annotated}},
                    f"git/tags/{annotated}": {"object": {"type": "commit", "sha": commit}},
                    f"actions/workflows/ci.yml/runs?head_sha={commit}&per_page=100": [
                        {"workflow_runs": ci_runs}],
                    "actions/runs/51/attempts/3/jobs?per_page=100": [{"jobs": [current_gate]}],
                    "actions/runs/21/attempts/1": {"status": "completed", "conclusion": prior_status},
                    "code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Frelease%2Fv1.2.3&per_page=100&page=1": [
                        analysis, {**analysis, "commit_sha": annotated},
                    ],
                    "code-scanning/alerts?state=open&ref=refs%2Fheads%2Frelease%2Fv1.2.3&per_page=100": [[]],
                    "code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Fmain&per_page=100&page=1": [analysis],
                    "code-scanning/alerts?state=open&ref=refs%2Fheads%2Fmain&per_page=100": [[]],
                }[endpoint.removeprefix(prefix)])
            if endpoint == "download":
                assert previous is not None
                return json.dumps(previous)
            writes.append(tuple(args[1:]))
            return ""

        def view(args, **kwargs):
            assert args[:4] == ["gh", "release", "view", tag_name]
            if previous is None and not draft:
                return SimpleNamespace(returncode=1, stderr=view_error + "\n")
            assets = [] if previous is None else [{"name": asset.name}]
            release = {"assets": assets, "isDraft": draft, "isImmutable": not draft, "isPrerelease": True}
            return SimpleNamespace(returncode=0, stdout=json.dumps(release))

        with patch.dict(os.environ, run_env, clear=True), patch.object(subprocess, "check_output", command), \
                patch.object(subprocess, "run", side_effect=view) as release_view:
            try:
                exec(script, {})
            except SystemExit as error:
                return error.code, writes, release_view.call_count
        return 0, writes, release_view.call_count

    bad_gate = {**gate, "conclusion": "failure"}
    result, writes, views = run_handoff(current_gate=bad_gate)
    assert "ci-gate did not complete successfully" in result
    assert writes == [] and views == 0 and not asset.exists()

    for excluded in ({"head_branch": "feature"}, {"head_repository": {"full_name": "fork/repo"}},
                     {"event": "pull_request"}):
        assert run_handoff(ci_runs=({**ci, **excluded},)) == (
            "No protected branch CI run for the peeled tag commit", [], 0,
        )

    for status, conclusion in (("completed", "failure"), ("in_progress", None)):
        newer = {**ci, "id": 52, "created_at": "2026-01-01T00:01:00Z", "status": status, "conclusion": conclusion}
        assert run_handoff(ci_runs=(ci, newer)) == ("CI run 52 did not complete successfully", [], 0)

    main_push = {**ci, "head_branch": "main"}
    reused = {**gate, "steps": [
        {"name": "Verify reused merge-group reports", "conclusion": "success"},
        {"name": "Trusted source/node/canary/allowance verdict", "conclusion": "skipped"},
    ]}
    for incomplete_gate in (reused, {**gate, "steps": []}):
        result, writes, views = run_handoff(ci_runs=(main_push,), current_gate=incomplete_gate)
        assert "full-suite CI run at the exact tag commit" in result
        assert writes == [] and views == 0 and not asset.exists()

    assert run_handoff(build_attempt="1") == (
        "The image was attested in an earlier attempt. Rerun all jobs.", [], 0,
    )
    assert run_handoff(tag_name="v1.2.3-rc.04") == (
        "Expected a release-candidate tag and its workflow ref", [], 0,
    )
    assert run_handoff(view_error="HTTP 403: forbidden") == ("Could not read the release: HTTP 403: forbidden", [], 1)
    assert not asset.exists()

    result, writes, views = run_handoff()
    assert result == 0 and views == 1
    assert writes == [
        ("release", "create", tag, "--verify-tag", "--draft", "--prerelease", "--title", tag, "--notes", ""),
        ("release", "upload", tag, str(asset)),
        ("release", "edit", tag, "--draft=false", "--prerelease"),
    ]
    assert run_handoff(ci_runs=({**main_push, "event": "workflow_dispatch"},), draft=True)[0] == 0
    full_suite = {**gate, "steps": [step for step in gate["steps"]
                                    if step["name"] == "Trusted source/node/canary/allowance verdict"]}
    assert run_handoff(ci_runs=({**main_push, "event": "schedule"},), current_gate=full_suite, draft=True)[0] == 0
    record = json.loads(asset.read_text())
    assert record["created_at"].endswith("+00:00")
    assert {key: value for key, value in record.items() if key != "created_at"} == {
        "schema_version": 1, "tag": tag, "commit": commit, "image_repository": image, "digest": digest,
        "source_repository": repository, "workflow_path": ".github/workflows/image.yml",
        "workflow_ref": f"{signer}@{ref}", "run_id": 21, "run_attempt": 2,
        "attestation": {"signer_workflow": signer, "signer_ref": ref},
        "gate": {
            "job_id": 61, "run_id": 51, "run_attempt": 3,
            "code_scanning": {"ref": "refs/heads/main", "analyses": 1, "open_high_or_critical": 0},
        },
    }

    assert run_handoff(draft=True) == (0, [
        ("release", "upload", tag, str(asset)),
        ("release", "edit", tag, "--draft=false", "--prerelease"),
    ], 1)

    previous = {**record, "run_attempt": 1, "gate": {"job_id": 61, "run_id": 51, "run_attempt": 3}}
    assert run_handoff(previous=previous) == (0, [], 1)
    assert run_handoff(previous=previous, draft=True) == (0, [
        ("release", "upload", tag, str(asset), "--clobber"),
        ("release", "edit", tag, "--draft=false", "--prerelease"),
    ], 1)
    result, writes, views = run_handoff(previous={**previous, "digest": "sha256:" + "d" * 64})
    assert "different digest" in result and writes == [] and views == 1
    result, writes, views = run_handoff(previous=previous, prior_status="failure")
    assert "immutable" in result and writes == [] and views == 1


def test_final_tag_promotes_only_the_verified_candidate_digest(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    script = doc["jobs"]["promote"]["steps"][-1]["run"]
    repository, tag, commit = "owner/repo", "v1.2.3", "a" * 40
    signer = f"{repository}/.github/workflows/image.yml"
    digest = "sha256:" + "b" * 64
    primary = f"ghcr.io/{repository}"
    public = f"{primary}-public"
    candidate = f"{tag}-rc.10"
    later = f"{tag}-rc.11"
    other_digest = "sha256:" + "c" * 64
    tag_object = "e" * 40
    binding = f"Candidate: {candidate} {digest}"
    asset = {"name": "handoff.json"}
    env = {
        "GITHUB_REPOSITORY": repository, "GITHUB_SHA": commit, "GITHUB_REF_NAME": tag,
        "GITHUB_WORKFLOW_REF": f"{signer}@refs/tags/{tag}", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }

    def proof(certificate, predicate):
        return {"verificationResult": {
            "signature": {"certificate": {"runnerEnvironment": certificate}},
            "statement": {"predicate": {"buildDefinition": {"internalParameters": {
                "github": {"runner_environment": predicate},
            }}}},
        }}

    def run_promotion(handoffs, *, message=f"Release {tag}\n\n{binding}\n", ref_type="tag", source_commit=commit,
                      attested=True, provenance=(proof("github-hosted", "github-hosted"),), final_digest=digest):
        trace = []
        tagged = {}

        def output(args, **kwargs):
            if args[:2] == ("gh", "api"):
                assert len(args) == 3 and args[2].startswith(f"repos/{repository}/")
                path = args[2].removeprefix(f"repos/{repository}/")
                if path == f"git/ref/tags/{tag}":
                    return json.dumps({"object": {"type": ref_type, "sha": tag_object}})
                if path == f"git/tags/{tag_object}":
                    return json.dumps({"tag": tag, "message": message, "object": {"type": "commit", "sha": commit}})
                assert path.startswith("releases/tags/")
                rc = path.removeprefix("releases/tags/")
                if rc not in handoffs:
                    raise subprocess.CalledProcessError(1, args)
                return json.dumps({"tag_name": rc, "prerelease": True, "draft": False, "assets": [asset]})
            if args[:3] == ("gh", "release", "download"):
                rc = args[3]
                assert args[4:] == ("--repo", repository, "--pattern", asset["name"], "--output", "-")
                return json.dumps({"schema_version": 1, "tag": rc, "image_repository": public,
                                   "commit": source_commit, "digest": handoffs[rc]})
            if args[:3] == ("gh", "attestation", "verify"):
                trace.append(args)
                if not attested:
                    raise subprocess.CalledProcessError(1, args)
                return json.dumps(provenance)
            assert args[:6] == ("docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}")
            ref = args[6]
            trace.append(ref)
            assert tagged[ref] == digest
            return (final_digest if ref == f"{public}:{tag}" else digest) + "\n"

        def command(args, **kwargs):
            trace.append(args)
            assert args == ("docker", "buildx", "imagetools", "create", "--prefer-index=false",
                            "--tag", f"{primary}:{tag}", "--tag", f"{public}:{tag}", f"{public}@{digest}")
            tagged.update({args[6]: digest, args[8]: digest})

        with patch.dict(os.environ, env, clear=True), patch.object(subprocess, "check_output", output), \
                patch.object(subprocess, "run", command):
            try:
                exec(script, {})
            except SystemExit as error:
                return error.code, trace, tagged
        return 0, trace, tagged

    handoffs = {later: other_digest, candidate: digest}
    verify = ("gh", "attestation", "verify", f"oci://{public}@{digest}", "--bundle-from-oci", "--repo", repository,
              "--signer-workflow", signer, "--source-ref", f"refs/tags/{candidate}", "--source-digest", commit,
              "--format", "json")
    status, trace, tagged = run_promotion(handoffs)
    assert status == 0 and trace[0] == verify
    assert tagged == {f"{primary}:{tag}": digest, f"{public}:{tag}": digest}
    assert trace[2:] == [f"{primary}:{tag}", f"{public}:{tag}"]

    for available, options, error in (
        ({later: other_digest}, {}, "Could not read the published candidate handoff"),
        ({later: digest, candidate: other_digest}, {}, "handoff digest differs from the qualified digest"),
        (handoffs, {"source_commit": "f" * 40}, "handoff does not identify the candidate image"),
        (handoffs, {"ref_type": "commit"}, "Expected an annotated final tag"),
        (handoffs, {"message": f"Release {tag}"}, "Expected one 'Candidate:"),
        (handoffs, {"message": f"{binding}\nCandidate: {later} {other_digest}\n"}, "Expected one 'Candidate:"),
        (handoffs, {"message": f"Candidate: v2.0.0-rc.10 {digest}"}, "Expected one 'Candidate:"),
    ):
        status, trace, tagged = run_promotion(available, **options)
        assert error in status and trace == [] and tagged == {}

    status, trace, tagged = run_promotion(handoffs, attested=False)
    assert "attestation verification failed" in status and trace == [verify] and tagged == {}
    for provenance in ((), ({},), (proof("github-hosted", None), proof("self-hosted", "github-hosted"))):
        status, trace, tagged = run_promotion(handoffs, provenance=provenance)
        assert "No verified GitHub-hosted build provenance" in status and trace == [verify] and tagged == {}
    status, _, _ = run_promotion(handoffs, final_digest="sha256:" + "d" * 64)
    assert f"{public}:{tag} does not resolve to the candidate digest" in status


def test_public_publish_stops_on_scan_failure_or_config_mismatch(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    steps = {step.get("id"): step for step in doc["jobs"]["publish"]["steps"]}
    published = "sha256:" + "a" * 64

    def run(step, stubs, **values):
        output = tmp_path / "github-output"
        output.write_text("")
        env = {**os.environ, "GITHUB_OUTPUT": output.as_posix(), "GITHUB_STEP_SUMMARY": "/dev/null", **values}
        result = subprocess.run([SHELL, "-c", stubs + steps[step]["run"]],
                                env=env, cwd=repo, capture_output=True, text=True, timeout=30)
        return result.returncode, output.read_text().splitlines()

    scan = """
docker() {
  case "$1/$2" in
    buildx/build) printf '%s' "$IMAGE_ID" > "$RUNNER_TEMP/image-id" ;;
    image/load) return 91 ;;
  esac
}
git() { :; }
python3() { return 44; }
"""
    runtime = {"RUNNER_TEMP": tmp_path.as_posix(), "COMMIT": "0" * 40, "GITHUB_REPOSITORY": "owner/repo",
               "GITHUB_SERVER_URL": "", "IMAGE_ID": "matching"}
    assert run("scan", scan, **runtime) == (44, [])

    trace = tmp_path / "registry"
    push = """
docker() {
  case "$1/$2" in
    image/tag) [[ "$3" == "$IMAGE_ID" ]] ;;
    buildx/imagetools) [[ "$3/$4" == "inspect/--raw" && "$5" == "$PUBLISHED_IMAGE@$PUBLISHED" ]] ;;
    push/*)
      printf '%s\n' "$2" >> "$TRACE"
      printf '%s: digest: %s\n' "${2##*:}" "$PUBLISHED"
      ;;
    *) return 90 ;;
  esac
}
jq() { printf '%s\n' "$REMOTE_CONFIG"; }
"""
    primary = "ghcr.io/owner/repo"
    public = primary + "-public"
    for step, ref_type, ref_name, image, tags in (
        ("push", "branch", "main", primary, ["dev", "dev-000000000000"]),
        ("push", "tag", "v1.2.3-rc.2", primary, ["v1.2.3-rc.2"]),
        ("public_push", "branch", "main", public, ["dev-000000000000"]),
        ("public_push", "tag", "v1.2.3-rc.2", public, ["v1.2.3-rc.2"]),
    ):
        for remote in ("wrong", "matching"):
            trace.write_text("")
            result = run(step, push, **runtime, IMAGE=image, TAG=tags[0], REF_TYPE=ref_type, REF_NAME=ref_name,
                         DEFAULT_BRANCH="main", REMOTE_CONFIG=remote, PUBLISHED=published,
                         PUBLISHED_IMAGE=image, TRACE=trace.as_posix())
            expected = [f"digest={published}"] if remote == "matching" else []
            assert result == (int(remote != "matching"), expected)
            assert trace.read_text().splitlines() == [f"{image}:{tag}" for tag in tags]


def image_tar(files):
    data = BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, BytesIO(content))
    return data.getvalue()


def image_digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_image_build_step_requires_verified_layers_without_findings(tmp_path):
    repo = DefaultBranchTests.REPO
    doc = yaml.load((repo / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    scan = next(step["run"] for step in doc["jobs"]["publish"]["steps"] if step.get("id") == "scan")
    stubs = """
git() { :; }
python3() { "$TEST_PYTHON" "$@"; }
docker() {
  case "$1/$2" in
    buildx/imagetools) cat "$FIXTURE_BASE" ;;
    buildx/create) : ;;
    buildx/build)
      while (( $# )); do
        case "$1" in
          --output) cp "$FIXTURE_ARCHIVE" "${2#type=docker,dest=}"; shift ;;
          --iidfile) printf '%s' "$FIXTURE_ID" > "$2"; shift ;;
          --tag|--push) return 90 ;;
        esac
        shift
      done
      ;;
    image/load) echo 'loaded' >> "$TRACE" ;;
    *) return 90 ;;
  esac
}
"""
    base = image_tar({"base.txt": b"clean"})
    # Construct synthetic values at runtime so the source tree stays clean.
    marker = ("gh" + "p_" + "aB3d" * 9).encode()
    address = ("10." + "20.30.40").encode()
    base_config = tmp_path / "base.json"
    fixture = tmp_path / "fixture.tar"
    output = tmp_path / "output"
    trace = tmp_path / "trace"

    def config(layers):
        return json.dumps({"os": "linux", "architecture": "amd64",
                           "rootfs": {"type": "layers", "diff_ids": [image_digest(layer) for layer in layers]}}).encode()

    base_config.write_bytes(config([base]))
    for expected, ref_type, ref_name in ((0, "branch", "main"), (0, "tag", "v1.2.3-rc.2"), (1, "branch", "main"),
                                         (2, "branch", "main")):
        first = image_tar({"removed.txt": marker + b"\n" + address if expected == 1 else b"clean"})
        later = image_tar({".wh.removed.txt": b""})
        content = config([base, first, later])
        manifest = [{"Config": "config.json", "Layers": ["base.tar", "first.tar", "later.tar"]}]
        fixture.write_bytes(image_tar({"manifest.json": json.dumps(manifest).encode(), "config.json": content,
                                       "base.tar": base, "first.tar": first, "later.tar": later}))
        output.write_bytes(b"")
        trace.write_bytes(b"")
        image_id = image_digest(b"wrong config" if expected == 2 else content)
        env = {**os.environ, "GITHUB_OUTPUT": output.as_posix(), "RUNNER_TEMP": tmp_path.as_posix(),
               "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SERVER_URL": "", "COMMIT": "0" * 40,
               "REF_TYPE": ref_type, "REF_NAME": ref_name,
               "TEST_PYTHON": Path(sys.executable).as_posix(), "FIXTURE_BASE": base_config.as_posix(),
               "FIXTURE_ARCHIVE": fixture.as_posix(), "FIXTURE_ID": image_id, "TRACE": trace.as_posix()}
        result = subprocess.run([SHELL, "-c", stubs + scan], env=env, cwd=repo, capture_output=True, timeout=30)
        assert result.returncode == expected
        assert all(value not in result.stdout + result.stderr for value in (marker, address))
        if expected:
            assert output.read_bytes() == trace.read_bytes() == b""
            if expected == 1:
                assert result.stdout.splitlines()[:3] == [b"github-token: 1", b"ipv4: 1", b"Image privacy scan: 2 hits"]
            else:
                assert b"Image privacy scan could not verify or read its inputs." in result.stderr
        else:
            assert b"Image privacy scan: 0 hits" in result.stdout
            public_tag = "dev-000000000000" if ref_type == "branch" else ref_name
            assert output.read_text().splitlines() == [
                f"image-id={image_id}", "public-image=ghcr.io/owner/repo-public", f"public-tag={public_tag}",
            ]
            assert trace.read_text().splitlines() == ["loaded"]


def test_public_image_scan_verifies_upstream_content_and_scans_the_rest(tmp_path, capsys):
    from scripts import scan_public_image

    marker = "planted value"

    image = tmp_path / "image.tar"
    base_config = tmp_path / "base.json"
    exceptions = tmp_path / "exceptions.json"
    upstream = marker.encode()
    dpkg_status = "var/lib/dpkg/status"
    dpkg_line = b"Depends: " + upstream + b"\xff"
    base_status = b"Version: 1\n" + dpkg_line + b"\n"
    base_layer = image_tar({"base.txt": upstream, dpkg_status: base_status})
    upgraded_status = b"Version: 2\n" + dpkg_line + b"\n\nPackage: extra\nVersion: 1\n"
    root = "usr/local/lib/python3.13/site-packages"
    installed = f"{root}/module.py"
    record = f"{root}/module.dist-info/RECORD"
    wheel_digest = base64.urlsafe_b64encode(hashlib.sha256(upstream).digest()).decode().rstrip("=")
    wheel_record = f"module.py,sha256={wheel_digest},{len(upstream)}\n".encode()
    excepted = "generated.bin"
    exceptions.write_text(json.dumps({excepted: {hashlib.sha256(upstream).hexdigest(): ["test-pattern"]}}))

    def config(layers, value="clean"):
        return {"os": "linux", "architecture": "amd64", "rootfs": {"type": "layers", "diff_ids": layers},
                "config": {"Env": [f"VALUE={value}"]}}

    def make_image(files, later, *, value="clean", changed_base=False, missing_config=False):
        layers = [base_layer, image_tar(files), image_tar(later)]
        content = json.dumps(config([image_digest(layer) for layer in layers], value)).encode()
        manifest = [{"Config": "config.json", "Layers": ["base.tar.gz", "first.tar", "second.tar"]}]
        members = {
            "manifest.json": json.dumps(manifest).encode(),
            "base.tar.gz": gzip.compress(image_tar({"new-base.txt": upstream}) if changed_base else base_layer),
            "first.tar": layers[1],
            "second.tar": layers[2],
        }
        if not missing_config:
            members["config.json"] = content
        image.write_bytes(image_tar(members))
        return image_digest(content)

    def findings(text):
        return [(number, "test-pattern") for number, line in enumerate(text.split("\n"), 1) if marker in line]

    base_config.write_text(json.dumps(config([image_digest(base_layer)])))
    good = {installed: upstream, record: wheel_record, excepted: upstream, dpkg_status: upgraded_status}
    removed = {".wh.removed.txt": b""}
    with (patch.dict(sys.modules, {"privacy_check": SimpleNamespace(findings=findings)}),
          patch.object(scan_public_image, "EXCEPTIONS", exceptions)):
        for files, later, value, expected in (
            (good, removed, "clean", 0),
            (good, removed, marker, 1),
            ({**good, "removed.txt": upstream}, removed, "clean", 1),
            ({**good, installed: upstream + b" changed"}, removed, "clean", 1),
            ({installed: upstream}, removed, "clean", 1),
            (good, {installed: upstream}, "clean", 1),
            ({**good, excepted: upstream + b" changed"}, removed, "clean", 1),
            ({**good, "new.bin": upstream}, removed, "clean", 1),
            ({**good, dpkg_status: upgraded_status + upstream + b"\n"}, removed, "clean", 1),
            ({**good, dpkg_status: upgraded_status.replace(b"\xff", b"\xfe")}, removed, "clean", 1),
            ({**good, "var/lib/dpkg/status-old": dpkg_line}, removed, "clean", 1),
        ):
            image_id = make_image(files, later, value=value)
            assert scan_public_image.main(image, base_config, image_id) == expected
            result = capsys.readouterr()
            assert marker not in result.out + result.err
            assert f"Image privacy scan: {expected} hits" in result.out
            if not expected:
                assert f"skipped_files=3 skipped_bytes={2 * len(upstream) + len(base_status)} excepted_hits=2" in result.out
        for changes in ({"changed_base": True}, {"missing_config": True}):
            image_id = make_image(good, removed, **changes)
            assert scan_public_image.main(image, base_config, image_id) == 2
        image_id = make_image(good, removed)
        assert scan_public_image.main(image, base_config, image_digest(b"wrong cfg")) == 2
        base_config.write_text(json.dumps(config([image_digest(b"wrong base")])))
        assert scan_public_image.main(image, base_config, image_id) == 2


if __name__ == "__main__":
    unittest.main()
