import hashlib
import gzip
from email.message import Message
from io import BytesIO
import json
import os
from base64 import b64encode
from pathlib import Path
import sys
import subprocess
from unittest.mock import Mock
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl
from zipfile import BadZipFile, ZipFile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / ".github/scripts"), str(ROOT / "ci")]
import ci_artifacts
from cut_root_measurements import unpack
import latest_reports
import make_known_failures as maker
import node_census


def write_shard(reports, plan, shard, attempt, *, replica=1, red=False, error=False, retry=None):
    folder = reports / f"ci-test-{attempt}-unit-{shard}-{replica}" / "reports"
    folder.mkdir(parents=True)
    file = plan["suites"]["unit"]["shards"][shard - 1]["files"][0]
    node = file + "::test_case"
    def invocation(name, tag):
        report = folder / name
        outcome = f"<{tag}/>" if tag else ""
        report.write_text(f'<testsuite><testcase classname="{file[:-3].replace("/", ".")}" name="test_case">'
                          f'{outcome}</testcase></testsuite>', encoding="utf-8")
        report.with_suffix(".selection.json").write_text(json.dumps([node]), encoding="utf-8")
        report.with_suffix(".deselected.json").write_text("[]", encoding="utf-8")
        files = (report, report.with_suffix(".selection.json"), report.with_suffix(".deselected.json"))
        return {"file": name, "exit_code": int(bool(tag)),
                "sha256": {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}}

    report = invocation("junit.xml", "error" if error else "failure" if red else "")
    if retry is not None:
        report["retry"] = invocation("junit-retry.xml", retry)
    census = folder / "base-census.json"
    census.write_text(json.dumps({"base_sha": plan["base_sha"], "head_sha": plan["sha"], "suite": "unit",
                                  "shard": shard, "replica": replica, "run_id": "10", "run_attempt": str(attempt),
                                  "files": [file], "nodes": [node]}), encoding="utf-8")
    receipt = {"schema": 1, "sha": plan["sha"], "tree": plan["tree"], "plan_sha256": maker.digest(plan),
               "suite": "unit", "shard": shard, "replica": replica, "run_id": "10", "run_attempt": str(attempt),
               "base_census_sha256": hashlib.sha256(census.read_bytes()).hexdigest(),
               "reports": [report]}
    (folder / "shard-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    return folder


@pytest.fixture(autouse=True)
def no_ci_event(monkeypatch):
    """Tests that need first-attempt policy choose their event explicitly."""
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)


@pytest.fixture
def plan():
    return {"sha": "a" * 40, "tree": "b" * 40, "base_sha": "c" * 40, "replicas": [1],
            "suites": {"unit": {"shards": [{"files": ["tests/test_a.py"]}, {"files": ["tests/test_b.py"]}]}}}


@pytest.fixture
def current(plan):
    return {"schema": 3, "tree": plan["tree"], "classifications_sha256": "d" * 64,
            "root_evidence_sha256": "e" * 64, "root_runs": [
                {"run_id": "1", "run_attempt": "1", "replica": replica} for replica in (1, 2)],
            "fails": [], "unstable": [], "cleanup_cap": 0}


@pytest.mark.parametrize("red", [False, True])
def test_mixed_attempts_read_the_latest_shard_outcomes(tmp_path, plan, current, red):
    write_shard(tmp_path, plan, 1, 1, red=not red)
    write_shard(tmp_path, plan, 1, 2, red=red)
    write_shard(tmp_path, plan, 2, 1)
    latest_reports.keep_latest(tmp_path, plan)
    assert {p.name for p in tmp_path.iterdir()} == {"ci-test-2-unit-1-1", "ci-test-1-unit-2-1"}
    latest_reports.validate_selected_reports(plan, tmp_path)
    runs = maker.collect_reports(plan, tmp_path, "10", "2")
    expected_files = {"tests/test_a.py", "tests/test_b.py"}
    census = node_census.base_nodes(plan, tmp_path, plan["base_sha"], "10", "2",
                                    maker.canonical_node, expected_files)
    assert census == set(runs[0])
    if red:
        assert runs[0]["tests/test_a.py::test_case"] == "failed"
        with pytest.raises(ValueError, match="New failures outside"):
            maker.evaluate(current, current, runs)
    else:
        assert maker.evaluate(current, current, runs)


@pytest.mark.parametrize(("folder", "message"), [
    (None, "unit-1-1"),
    ("bad-name", "Invalid shard artifact folder"),
    ("ci-test-2-unit-1-1", "unit-2-1"),
])
def test_refuses_empty_malformed_or_incomplete_artifacts(tmp_path, plan, folder, message):
    if folder is not None:
        (tmp_path / folder).mkdir()
    with pytest.raises(ValueError, match=message):
        latest_reports.keep_latest(tmp_path, plan)


@pytest.mark.parametrize("bad_attempt", [0, 3])
def test_readers_refuse_out_of_range_producing_attempt(tmp_path, plan, bad_attempt):
    write_shard(tmp_path, plan, 1, bad_attempt)
    write_shard(tmp_path, plan, 2, 1)
    with pytest.raises(ValueError, match="artifact identity or attempt"):
        maker.collect_reports(plan, tmp_path, "10", "2")
    with pytest.raises(ValueError, match="artifact identity or attempt"):
        node_census.base_nodes(plan, tmp_path, plan["base_sha"], "10", "2", maker.canonical_node,
                               {"tests/test_a.py", "tests/test_b.py"})


def test_readers_bind_evidence_to_the_exact_artifact_attempt(tmp_path, plan):
    folder = write_shard(tmp_path, plan, 1, 1)
    folder.parent.rename(tmp_path / "ci-test-2-unit-1-1")
    write_shard(tmp_path, plan, 2, 1)
    with pytest.raises(ValueError, match="incorrectly bound"):
        maker.collect_reports(plan, tmp_path, "10", "2")
    with pytest.raises(ValueError, match="census binding"):
        node_census.base_nodes(plan, tmp_path, plan["base_sha"], "10", "2", maker.canonical_node,
                               {"tests/test_a.py", "tests/test_b.py"})


NODE = "tests/test_a.py::test_case"


@pytest.fixture
def rerun(tmp_path, monkeypatch, plan, current):
    reports, output = tmp_path / "reports", tmp_path / "output"
    output.mkdir()
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")

    def observe(attempt=2):
        write_shard(reports, plan, 2, 1)
        write_shard(reports, plan, 2, attempt)
        latest_reports.keep_latest(reports, plan)
        evidence = maker.ReportEvidence()
        runs = maker.collect_reports(plan, reports, "10", str(attempt), output,
                                     listed=maker.listed_nodes(current), evidence=evidence)
        maker.report_outside(current, runs, output, recovered=evidence.recovered,
                             reruns=evidence.reruns, unobserved=evidence.unobserved)
        return runs, evidence, json.loads((output / "outside-observations.json").read_bytes())

    return reports, output, summary, observe


def test_failed_then_passed_is_proposed_unstable_and_group_passes(plan, current, rerun):
    """Keep the collected node ID as the gate changes to red."""
    reports, output, summary, observe = rerun
    write_shard(reports, plan, 1, 1, red=True, retry="failure")
    write_shard(reports, plan, 1, 2)
    runs, evidence, outside = observe()
    assert evidence.recovered == {NODE: "failed"}
    assert maker.classified_results(runs, set(), set(), evidence.recovered)["unstable"] == {NODE}
    proposal, = outside["proposed_list_entries"]
    assert (proposal["node"], proposal["class"], proposal["status"]) == (NODE, "unstable", "PROPOSED")
    assert runs[0][NODE] == "failed"
    assert evidence.first_receipts["unit", 1, 1].is_relative_to(latest_reports.earlier_reports(reports))
    census = node_census.base_nodes(plan, reports, plan["base_sha"], "10", "2", maker.canonical_node,
                                    {"tests/test_a.py", "tests/test_b.py"}, receipts=evidence.first_receipts.values())
    assert census == set(runs[0])
    with pytest.raises(ValueError, match="New failures outside"):
        maker.evaluate(current, current, runs, group=True, merge_group=True, recovered=evidence.recovered)
    assert json.loads((output / "recovered-tests.json").read_bytes()) == [
        {"node": NODE, "class": "unstable", "observations": ["failed", "passed"]}]
    assert "recovered on re-run (attempt 1)" in summary.read_text(encoding="utf-8")


def test_failed_then_failed_stays_red(plan, current, rerun):
    reports, _, _, observe = rerun
    for attempt in (1, 2):
        write_shard(reports, plan, 1, attempt, red=True, retry="failure")
    runs, evidence, outside = observe()
    assert not evidence.recovered and not outside["proposed_list_entries"]
    assert runs[0][NODE] == "failed"
    with pytest.raises(ValueError, match="New failures outside"):
        maker.evaluate(current, current, runs, group=True, merge_group=True, recovered=evidence.recovered)


def test_error_then_passed_is_unstable_without_a_new_error(plan, current, rerun):
    """The unstable diagnosis accompanies the original blocking error."""
    reports, _, _, observe = rerun
    write_shard(reports, plan, 1, 1, error=True, retry="error")
    write_shard(reports, plan, 1, 2)
    runs, evidence, outside = observe()
    assert evidence.recovered == {NODE: "error"}
    assert outside["proposed_list_entries"][0]["observations"] == ["error", "passed"]
    groups = maker.classified_results(runs, set(), set())
    assert not groups["unstable"] and groups["baseline-error"] == {NODE}
    assert runs[0][NODE] == "error"
    with pytest.raises(ValueError, match="New errors outside"):
        maker.evaluate(current, current, runs, group=True, merge_group=True, recovered=evidence.recovered)


def test_passed_then_passed_has_no_recovery(plan, current, rerun):
    reports, output, _, observe = rerun
    for attempt in (1, 2):
        write_shard(reports, plan, 1, attempt)
    runs, evidence, outside = observe()
    assert runs[0][NODE] == "passed"
    assert not evidence.recovered and not outside["proposed_list_entries"]
    assert not (output / "recovered-tests.json").exists()
    assert maker.evaluate(current, current, runs, group=True, merge_group=True, recovered=evidence.recovered)


def test_rerun_does_not_hide_a_latest_failure_in_another_replica(tmp_path, plan):
    plan["replicas"] = [1, 2]
    for shard in (1, 2):
        for replica in plan["replicas"]:
            write_shard(tmp_path, plan, shard, 2, replica=replica, red=(shard, replica) == (1, 2))
    write_shard(tmp_path, plan, 1, 1, red=True)
    latest_reports.keep_latest(tmp_path, plan)
    evidence = maker.ReportEvidence()
    runs = maker.collect_reports(plan, tmp_path, "10", "2", evidence=evidence)
    assert [run[NODE] for run in runs] == ["passed", "failed"]
    assert not evidence.recovered


def test_rerun_recovery_keeps_a_listed_baseline_node_from_going_stale(plan, current, rerun, monkeypatch):
    reports, output, summary, observe = rerun
    current["fails"].append({"node": NODE, "class": "baseline"})
    write_shard(reports, plan, 1, 1, red=True)
    write_shard(reports, plan, 1, 2)
    runs, evidence, outside = observe()
    remark, = outside["listed_unstable"]
    assert (remark["node"], remark["status"]) == (NODE, "PROPOSED_REMARK")
    monkeypatch.setenv("GITHUB_RUN_ID", "10")  # stale reports name their producing run and commit
    assert maker.evaluate(current, current, runs, group=True, merge_group=True,
                          recovered=evidence.recovered, stale_output=output, stale_sha=plan["sha"])
    assert json.loads((output / "stale-report.json").read_bytes()) == {"run_id": "10", "sha": plan["sha"], "nodes": []}
    assert "recovered on re-run (attempt 1)" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("has_artifact", [False, True])
def test_missing_earlier_report_is_unobserved(plan, current, rerun, has_artifact):
    reports, _, summary, observe = rerun
    if has_artifact:
        (reports / "ci-test-1-unit-1-1").mkdir(parents=True)
    write_shard(reports, plan, 1, 2)
    runs, evidence, outside = observe()
    assert outside["unobserved_attempts"] == [{"suite": "unit", "shard": 1, "replica": 1, "attempt": 1}]
    assert "unobserved attempt | unit | shard 1 | replica 1 | attempt 1" in summary.read_text(encoding="utf-8")
    assert maker.evaluate(current, current, runs, group=True, merge_group=True, recovered=evidence.recovered)


@pytest.mark.parametrize("field", ["sha", "tree", "run_id", "run_attempt"])
def test_earlier_report_refuses_foreign_binding(plan, rerun, field):
    reports, _, _, observe = rerun
    receipt = write_shard(reports, plan, 1, 1) / "shard-receipt.json"
    data = json.loads(receipt.read_bytes())
    data[field] = "0" * len(data[field])
    receipt.write_text(json.dumps(data), encoding="utf-8")
    write_shard(reports, plan, 1, 2)
    with pytest.raises(ValueError, match="incorrectly bound"):
        observe()


def test_earlier_report_from_an_older_plan_is_unobserved(plan, current, rerun):
    """Re-run all jobs replans from the moved dev tip; only the plan seal differs, so attempt 1 is unobserved."""
    reports, _, summary, observe = rerun
    receipt = write_shard(reports, plan, 1, 1, red=True) / "shard-receipt.json"
    data = json.loads(receipt.read_bytes())
    data["plan_sha256"] = "0" * len(data["plan_sha256"])
    receipt.write_text(json.dumps(data), encoding="utf-8")
    write_shard(reports, plan, 1, 2)
    runs, evidence, outside = observe()
    assert {"suite": "unit", "shard": 1, "replica": 1, "attempt": 1} in outside["unobserved_attempts"]
    assert NODE not in evidence.recovered
    assert "unobserved attempt | unit | shard 1 | replica 1 | attempt 1" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("attempt", [2, 3])
def test_earlier_report_must_precede_the_selected_attempt(tmp_path, plan, attempt):
    write_shard(tmp_path, plan, 1, 2)
    write_shard(tmp_path, plan, 2, 2)
    write_shard(latest_reports.earlier_reports(tmp_path), plan, 1, attempt)
    with pytest.raises(ValueError, match="artifact identity or attempt"):
        maker.collect_reports(plan, tmp_path, "10", "2")


def test_duplicate_earlier_receipts_are_refused(plan, rerun):
    reports, _, _, observe = rerun
    folder = write_shard(reports, plan, 1, 1)
    duplicate = folder.parent / "duplicate"
    duplicate.mkdir()
    for path in folder.iterdir():
        (duplicate / path.name).write_bytes(path.read_bytes())
    write_shard(reports, plan, 1, 2)
    with pytest.raises(ValueError, match="Duplicate shard artifact attempt"):
        observe()


def test_keep_latest_preserves_earlier_artifact_bytes(tmp_path, plan):
    reports = tmp_path / "reports"
    original = write_shard(reports, plan, 1, 1, red=True)
    expected = {path.name: path.read_bytes() for path in original.iterdir()}
    write_shard(reports, plan, 1, 2)
    write_shard(reports, plan, 2, 1)
    latest_reports.keep_latest(reports, plan)
    latest_reports.keep_latest(reports, plan)
    archived = latest_reports.earlier_reports(reports) / original.relative_to(reports)
    assert {path.name: path.read_bytes() for path in archived.iterdir()} == expected
    latest_reports.validate_selected_reports(plan, reports)


def test_earliest_red_with_in_job_recovery_counts_once(plan, rerun):
    reports, output, summary, observe = rerun
    write_shard(reports, plan, 1, 1, error=True, retry="")
    write_shard(reports, plan, 1, 2, red=True, retry="")
    write_shard(reports, plan, 1, 3)
    _, evidence, outside = observe(attempt=3)
    assert evidence.recovered == {NODE: "error"}
    assert outside["unstable_count"] == 1 and len(json.loads((output / "recovered-tests.json").read_bytes())) == 1
    assert summary.read_text(encoding="utf-8").count("recovered on re-run (attempt 1)") == 1


def test_ci_downloads_checks_artifacts_and_selects_reports_before_verdict():
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]
    reusable = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)
    assert ci["checks"]["outputs"]["artifact_attempt"] == "${{ github.run_attempt }}"
    source = "${{ needs.checks.outputs.artifact_attempt }}"
    for job in ("unit", "pr-unit", "browser"):
        assert ci[job]["with"]["artifact_attempt"] == source
        assert ci[job]["with"]["shard_plan"] == "${{ needs.checks.outputs.shard_plan }}"
    assert ci["checks"]["outputs"]["shard_plan"] == "${{ steps.shard-plan.outputs.encoded }}"
    bundle = ci["browser-bundle"]
    assert bundle["outputs"]["artifact_attempt"] == "${{ github.run_attempt }}"
    assert bundle["outputs"]["artifact_id"] == "${{ steps.bundle.outputs.artifact-id }}"
    assert bundle["outputs"]["artifact_digest"] == "${{ steps.bundle.outputs.artifact-digest }}"
    assert bundle["outputs"]["candidate_sha"] == "${{ steps.browser-candidate.outputs.commit }}"
    assert bundle["outputs"]["plan_sha256"] == "${{ needs.checks.outputs.plan_sha256 }}"
    assert ci["browser"]["with"]["browser_bundle"] == "${{ toJSON(needs.browser-bundle.outputs) }}"
    revisions = {step["with"]["path"]: step["with"]["ref"] for step in bundle["steps"]
                 if step.get("uses", "").startswith("actions/checkout@")}
    assert revisions == {".trusted-controls": "refs/heads/${{ github.event.repository.default_branch }}"}
    binding, = (step for step in bundle["steps"] if step.get("id") == "browser-candidate")
    assert binding["env"]["TRUSTED_SHA"] == "${{ needs.checks.outputs.trusted_sha }}"
    assert binding["env"]["CANDIDATE_SHA"] == "${{ needs.checks.outputs.candidate_sha }}"
    local_web = ("github.event_name == 'pull_request' && "
                 "github.event.pull_request.base.ref == github.event.repository.default_branch")
    checks_steps = ci["checks"]["steps"]
    web_upload = next(step for step in checks_steps if step.get("with", {}).get("name") == "ci-web-${{ github.run_attempt }}")
    assert web_upload["if"] == f"steps.affected-scope.outputs.scope == '' && !({local_web})"
    assert reusable["on"]["workflow_call"]["inputs"]["artifact_attempt"] == {"type": "string", "required": "true"}
    shards = reusable["jobs"]["tests"]
    assert shards["env"]["SHARD_LOCAL_WEB"] == "${{ " + local_web + " }}"
    shard_inputs = next(step for step in shards["steps"] if step.get("id") == "shard-inputs")
    assert shard_inputs["env"]["ARTIFACT_ATTEMPT"] == "${{ inputs.artifact_attempt }}"
    assert shard_inputs["env"]["BROWSER_BUNDLE"] == "${{ inputs.browser_bundle }}"
    assert '--browser-bundle "$RUNNER_TEMP/hosted-shared"' in shard_inputs["run"]
    bundle_receipt = next(step for step in shards["steps"] if step.get("name") == "Retain the verified browser bundle identity")
    assert bundle_receipt["env"]["BROWSER_BUNDLE"] == "${{ steps.shard-inputs.outputs.browser_bundle }}"
    for name in ("ci-web-", "ci-plan-"):
        assert name + "$ARTIFACT_ATTEMPT" in shard_inputs["run"]
    shard_run = next(step for step in shards["steps"] if step.get("name") == "Run the exact planned shard once")
    assert shard_run["env"]["CI_CHECKS_PLAN"] == "${{ steps.shard-inputs.outputs.plan }}"
    assert " ".join(shard_run["env"]["UI_COVERAGE_DIR"].split()) == (
        "${{ inputs.suite == 'browser' && (github.event_name == 'pull_request' && format('{0}/ui-coverage', runner.temp) || "
        "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') && github.ref == 'refs/heads/main' "
        "&& '.run/reports/ui-coverage') || '' }}"
    )
    assert shard_run["env"]["CI_RECORD_TEST_IMPACT"] == (
        "${{ github.run_attempt == 1 && inputs.measurement == 'false' "
        "&& (github.event_name == 'push' || github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') "
        "&& github.ref == format('refs/heads/{0}', github.event.repository.default_branch) }}"
    )
    assert shards["permissions"] == {"actions": "read", "contents": "read"}
    steps = shards["steps"]
    for step_id, path, revision in (("event-candidate", "candidate", "candidate"),
                                    ("event-census", ".base-census", "census")):
        bound = next(step for step in steps if step.get("id") == step_id)
        checkout = next(step for step in steps if step.get("with", {}).get("path") == path)
        assert steps.index(bound) < steps.index(checkout)
        assert checkout["with"]["ref"] == f"${{{{ steps.{step_id}.outputs.{revision} }}}}"
    transport = next(step for step in steps if step.get("name") == "Load artifact transport from the workflow commit")
    assert transport["if"] == "env.SHARD_LOCAL_WEB != 'true' || inputs.suite == 'browser'"
    build = next(step for step in steps if step.get("name") == "Build web inputs on the shard")
    needs_web = ("inputs.suite == 'browser' || steps.shard-features.outputs.needs_web_build == 'true' "
                 "|| steps.shard-features.outputs.web_scan_version != '2'")
    assert build["if"] == f"({local_web}) && ({needs_web})"
    assert build["run"].splitlines() == ["python scripts/build_web.py", "python scripts/compiled_client.py stamp"]
    setup = next(step for step in steps if step.get("name") == "Check Postgres and retain runner/setup evidence")
    assert setup["env"]["NEEDS_WEB_BUILD"] == "${{ " + needs_web + " }}"
    assert 'if [ "$NEEDS_WEB_BUILD" = true ]; then\n  python scripts/compiled_client.py\nfi' in setup["run"]
    for job in ("unit", "browser"):
        assert ci[job]["permissions"] == shards["permissions"]
    for job in (*ci.values(), shards):
        for step in job.get("steps", []):
            assert not step.get("uses", "").startswith("actions/download-artifact@")
            assert not step.get("with", {}).get("name", "").startswith("ci-dependencies-")
    steps = ci["ci-gate"]["steps"]
    run_verdict = "steps.producers.outputs.run_verdict == 'true'"
    transport = next(step for step in steps if step.get("name") == "Load artifact transport from the workflow commit")
    plan_artifact = next(step for step in steps if step.get("name") == "Download the exact Checks plan")
    download = next(step for step in steps if step.get("id") == "reports")
    verify = next(step for step in steps if "EXPECTED_NAMES" in step.get("env", {}))
    assert transport["with"]["ref"] == "${{ github.workflow_sha }}"
    assert transport["if"] == plan_artifact["if"] == run_verdict
    assert plan_artifact["env"]["ARTIFACT_ATTEMPT"] == source
    assert download["if"] == verify["if"] == run_verdict
    assert download["env"]["BROWSER_BUNDLE"] == ci["browser"]["with"]["browser_bundle"]
    assert download["env"]["BROWSER_SELECTED"] == "${{ needs.browser.result == 'success' }}"
    assert download["env"]["ARTIFACT_ATTEMPT"] == source
    assert download["env"]["PLAN_SHA256"] == "${{ needs.checks.outputs.plan_sha256 }}"
    assert download["env"]["CANDIDATE_SHA"] == "${{ needs.checks.outputs.candidate_sha }}"
    assert 'if [ "$BROWSER_SELECTED" = true ]; then verify+=(--verify-browser-bundle); fi' in download["run"]
    assert verify["env"]["EXPECTED_NAMES"] == "${{ steps.reports.outputs.names }}"
    seal = next(step for step in steps if "Plan seal differs" in step.get("run", ""))
    verdict = next(step for step in steps if "trusted_verdict.py" in step.get("run", ""))
    assert "Verify reused merge-group reports" not in {step.get("name") for step in steps}
    assert seal["if"] == verdict["if"] == run_verdict
    assert steps.index(plan_artifact) < steps.index(seal) < steps.index(download) < steps.index(verify) < steps.index(verdict)
    verdict_run = verdict["run"]
    assert verdict_run.index("python3 -I .trusted-verdict/.github/scripts/latest_reports.py") < verdict_run.index("trusted_verdict.py")
    assert verdict_run.index("--plan .candidate-evidence/plan/shard-plan.json") < verdict_run.index("trusted_verdict.py")


@pytest.mark.parametrize(("step_id", "variable", "revision"), [
    ("event-candidate", "CHECKS_CANDIDATE", "candidate"),
    ("event-census", "CENSUS_BASE_SHA", "census"),
])
def test_shard_checkout_ref_requires_the_event_revision(tmp_path, step_id, variable, revision):
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)
    step = next(step for step in workflow["jobs"]["tests"]["steps"] if step.get("id") == step_id)
    scripts = tmp_path / ".trusted-controls/.github/scripts"
    scripts.mkdir(parents=True)
    (scripts / "trusted_ci.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "Path(os.environ['GITHUB_OUTPUT']).write_text("
        "'candidate_sha=' + 'a'*40 + '\\ntrusted_sha=' + 'b'*40 + "
        "'\\nmeasurement=false\\ncensus_base_sha=' + 'a'*40 + '\\n')\n",
        encoding="utf-8",
    )
    output = tmp_path / "outputs"
    env = {**os.environ, "GITHUB_WORKSPACE": str(tmp_path), "GITHUB_OUTPUT": str(output),
           "CHECKS_CONTROLS": "b" * 40, "MEASUREMENT": "false", variable: "a" * 40}
    command = ["bash", "-e", "-c", step["run"]]
    subprocess.run(command, cwd=tmp_path, env=env, check=True)
    assert output.read_text().splitlines() == [f"{revision}=" + "a" * 40]
    output.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run(command, cwd=tmp_path, env={**env, variable: "c" * 40}, check=True)
    assert not output.exists()


def test_default_branch_unit_shard_restores_the_plan_without_artifact_transport(tmp_path):
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)
    step = next(step for step in workflow["jobs"]["tests"]["steps"] if step.get("id") == "shard-inputs")
    plan = b'{"schema":1,"suites":{}}\n'
    output = tmp_path / "outputs"
    env = {**os.environ, "SHARD_LOCAL_WEB": "true", "INCLUDE_PLAN": "true", "SUITE": "unit",
           "ARTIFACT_ATTEMPT": "1", "SHARD_PLAN": b64encode(gzip.compress(plan)).decode(),
           "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output)}
    # There is no artifact transport checkout here, so any attempted download fails the step.
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=True)
    restored = tmp_path / "checks-plan/shard-plan.json"
    assert restored.read_bytes() == plan
    assert output.read_text().splitlines() == [f"plan={restored}"]
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env={**env, "SHARD_PLAN": ""}, check=True)


def test_unit_only_first_shard_receives_the_sealed_checks_plan():
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)
    step = next(step for step in workflow["jobs"]["tests"]["steps"] if step.get("id") == "shard-inputs")
    # Other first unit shards re-plan; a unit-only shard reuses the plan that ci-gate re-derives.
    assert step["env"]["INCLUDE_PLAN"] == (
        "${{ github.event_name == 'pull_request' && inputs.bootstrap != 'true' "
        "&& (inputs.suite != 'unit' || inputs.shard != 1 || inputs.pr_unit_only) }}")


@pytest.mark.parametrize(("suite", "local_web", "include_plan", "expected"), [
    ("unit", "true", "false", []),
    ("browser", "true", "false", ["--browser-bundle"]),
    ("unit", "false", "true", ["ci-web-1", "ci-plan-1"]),
])
def test_shard_transport_downloads_only_the_requested_inputs(tmp_path, suite, local_web, include_plan, expected):
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)
    step = next(step for step in workflow["jobs"]["tests"]["steps"] if step.get("id") == "shard-inputs")
    transport = tmp_path / ".artifact-transport/.github/scripts/ci_artifacts.py"
    transport.parent.mkdir(parents=True)
    transport.write_text(
        "import sys\n"
        "args = sys.argv[3:]\n"
        "if args[0] == '--browser-bundle':\n"
        "    assert args[1].endswith('/hosted-shared')\n"
        "    print(args[0])\n"
        "else:\n"
        "    print('\\n'.join(args[1::3]))\n", encoding="utf-8",
    )
    env = {**os.environ, "SHARD_LOCAL_WEB": local_web, "INCLUDE_PLAN": include_plan,
           "SUITE": suite, "ARTIFACT_ATTEMPT": "1", "RUNNER_TEMP": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "outputs")}
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True,
                            text=True, check=True)
    assert result.stdout.splitlines() == expected


def http_response(url, data=b"", *, status=200, fields=()):
    headers = Message()
    for key, value in fields:
        headers[key] = value
    response = addinfourl(BytesIO(data), headers, url, status)
    response.msg = "synthetic response"
    return response


def http_error(status, detail="synthetic diagnostic", *, fields=None):
    return HTTPError("https://example.test/download?signature=synthetic", status, detail, fields, None)


@pytest.fixture
def github_api_env(monkeypatch):
    monkeypatch.delenv("GITHUB_API_URL", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    pause = Mock()
    monkeypatch.setattr(ci_artifacts, "sleep", pause)
    return pause


@pytest.fixture
def download_steps(tmp_path, monkeypatch, github_api_env):
    steps = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]["ci-gate"]["steps"]
    verify = next(step["run"] for step in steps if "EXPECTED_NAMES" in step.get("env", {}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ci_artifacts, "monotonic", lambda: 0)
    archives = Mock()

    def fetch(names, files=None, *, fault=None, report_attempt="1", destinations=None,
              report_suite=None, sizes=None, limits=None, api_error=None, browser_bundle=None, metadata=None):
        sizes, limits = sizes or {}, limits or {}
        payloads, artifacts = {}, []
        for artifact_id, name in enumerate(names, 1):
            data = BytesIO()
            with ZipFile(data, "w") as archive:
                for path, raw in (files or {}).get(name, {"junit.xml": b"report"}).items():
                    archive.writestr(path, raw)
            payload = b"corrupt archive" if fault == "corrupt" else data.getvalue()
            size = sizes.get(name, len(payload))
            if fault is None and type(size) is int and size > len(payload):
                # ZIP supports a prefix. Pad the fixture so the advertised size is exact.
                payload = bytes(size - len(payload)) + payload
            payloads[artifact_id] = payload
            digest = "0" * 64 if fault == "digest" else hashlib.sha256(payload).hexdigest()
            row = {"id": artifact_id, "name": name, "expired": False}
            if fault != "missing_digest":
                row["digest"] = "sha256:" + digest
            if size is not None:
                row["size_in_bytes"] = size
            artifacts.append(row | (metadata or {}).get(name, {}))

        listing = "https://api.github.com/repos/example/project/actions/runs/10/artifacts?per_page=100"
        next_page = "https://api.github.com/repositories/42/actions/runs/10/artifacts?per_page=100&page=2"

        def list_artifacts(url, timeout):
            assert timeout == ci_artifacts.LIST_SECONDS
            assert url in (listing, next_page)
            if api_error and api_error[0] == "list":
                raise api_error[1]
            rows = artifacts[:1] if url == listing else artifacts[1:]
            fields = [("Link", f'<{next_page}>; rel="next", <{next_page}>; rel="last"')] if url == listing else []
            return http_response(url, json.dumps({"artifacts": rows}).encode(), fields=fields)

        def get_archive(url, timeout):
            artifact_id = int(url.split("/")[-2])
            name = artifacts[artifact_id - 1]["name"]
            assert name in names
            expected_limit = limits.get(name, ci_artifacts.ARCHIVE_SECONDS)
            assert timeout == expected_limit
            if fault == "timeout":
                raise TimeoutError
            if fault == "request":
                raise http_error(404)
            if api_error and api_error[0] == "archive":
                raise api_error[1]
            return http_response(url, payloads[artifact_id])

        def open_request(req, *, timeout):
            url = req.full_url
            assert req.get_method() == "GET"
            if url.startswith("https://api.github.com/repos/example/project/actions/artifacts/"):
                return archives(url, timeout)
            return list_artifacts(url, timeout)

        archives.reset_mock(side_effect=True)
        archives.side_effect = get_archive
        monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        root = None if destinations else tmp_path / ".candidate-evidence/test-results"
        downloaded = ci_artifacts.download("example/project", "10", destinations or {}, root, report_attempt, scratch,
                                           unpack, report_suite=report_suite, browser_bundle=browser_bundle)
        monkeypatch.setenv("EXPECTED_NAMES", ",".join(downloaded))
        return downloaded

    return fetch, verify, archives


def test_browser_bundle_is_bound_to_the_run_plan_head_and_producing_attempt():
    bundle = {"run_id": "10", "artifact_attempt": "2", "artifact_id": "31",
              "candidate_sha": "a" * 40, "plan_sha256": "b" * 64, "artifact_digest": "c" * 64}
    context = {"run": "10", "attempt": "3", "plan_attempt": "1", "candidate": "a" * 40, "seal": "b" * 64}
    assert ci_artifacts.read_browser_bundle(json.dumps(bundle), **context) == bundle
    for change in ({"run_id": "11"}, {"candidate_sha": "d" * 40}, {"plan_sha256": "d" * 64},
                   {"artifact_attempt": "4"}, {"artifact_attempt": "0"}, {"artifact_id": ""}):
        with pytest.raises(ValueError, match="Browser bundle identity"):
            ci_artifacts.read_browser_bundle(json.dumps(bundle | change), **context)
    with pytest.raises(ValueError, match="Browser bundle identity"):
        ci_artifacts.read_browser_bundle(json.dumps(bundle), **(context | {"plan_attempt": "3"}))


def test_gate_requests_browser_bundle_evidence_only_for_a_selected_browser(tmp_path):
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]
    step = next(step for step in jobs["ci-gate"]["steps"] if step.get("id") == "reports")
    transport = tmp_path / ".artifact-transport/.github/scripts/ci_artifacts.py"
    transport.parent.mkdir(parents=True)
    transport.write_text("import sys\nprint('--verify-browser-bundle' in sys.argv)\n", encoding="utf-8")
    for selected, expected in (("true", "True"), ("false", "False")):
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]], cwd=tmp_path, env={**os.environ, "BROWSER_SELECTED": selected},
            capture_output=True, text=True, check=True,
        )
        assert result.stdout.strip() == expected


@pytest.mark.parametrize("fault, error", [
    ("none", None),
    ("missing", "Missing or duplicate browser bundle artifact"),
    ("other-attempt", "Missing or duplicate browser bundle artifact"),
    ("expired", "Browser bundle artifact is expired"),
    ("digest", "Browser bundle artifact is expired or differs"),
    ("artifact-id", "Browser bundle artifact is expired or differs"),
    ("missing-receipt", "Browser shard receipt lacks its bundle identity"),
    ("shard-attempt", "Browser shard used a different producing attempt or bundle"),
])
def test_browser_gate_requires_the_uploaded_bundle_and_matching_shard_evidence(download_steps, fault, error):
    fetch, _, archives = download_steps
    bundle = {"run_id": "10", "artifact_attempt": "2", "artifact_id": "1",
              "candidate_sha": "a" * 40, "plan_sha256": "b" * 64, "artifact_digest": "c" * 64}
    artifact = "ci-browser-1" if fault == "other-attempt" else "ci-browser-2"
    shard = "ci-test-3-browser-1-1"
    artifact_digest = "d" * 64 if fault == "digest" else bundle["artifact_digest"]
    metadata = {artifact: {"digest": "sha256:" + artifact_digest, "expired": fault == "expired",
                           "id": 9 if fault == "artifact-id" else 1}}
    names = [shard] if fault == "missing" else [artifact, shard]
    reports = {"reports/shard-receipt.json": json.dumps({"plan_sha256": bundle["plan_sha256"]}).encode()}
    if fault != "missing-receipt":
        receipt = bundle | {"artifact_attempt": "1"} if fault == "shard-attempt" else bundle
        reports["reports/browser-bundle.json"] = json.dumps(receipt).encode()
    options = {"browser_bundle": bundle, "metadata": metadata, "report_attempt": None}
    if error is not None:
        with pytest.raises(ValueError, match=error):
            fetch(names, {shard: reports}, **options)
    else:
        assert fetch(names, {shard: reports}, **options) == [shard]
        archives.assert_called_once()  # The verdict checks the immutable archive metadata without fetching the bundle again.


def test_browser_gate_checks_earlier_reports_against_their_own_bundle(download_steps):
    fetch, _, archives = download_steps
    bundle = {"run_id": "10", "artifact_attempt": "2", "artifact_id": "1",
              "candidate_sha": "a" * 40, "plan_sha256": "b" * 64, "artifact_digest": "c" * 64}
    earlier = bundle | {"artifact_attempt": "1", "artifact_id": "2", "artifact_digest": "d" * 64}
    latest_report, earlier_report = "ci-test-3-browser-1-1", "ci-test-1-browser-1-1"
    names = ["ci-browser-2", "ci-browser-1", latest_report, earlier_report]
    files = {
        name: {"reports/shard-receipt.json": json.dumps({"plan_sha256": identity["plan_sha256"]}).encode(),
               "reports/browser-bundle.json": json.dumps(identity).encode()}
        for name, identity in ((latest_report, bundle), (earlier_report, earlier))
    }
    metadata = {"ci-browser-2": {"digest": "sha256:" + bundle["artifact_digest"]},
                "ci-browser-1": {"digest": "sha256:" + earlier["artifact_digest"]}}
    assert fetch(names, files, report_attempt=None, browser_bundle=bundle, metadata=metadata) == [
        latest_report, earlier_report,
    ]
    assert archives.call_count == 2


@pytest.mark.parametrize("red", [False, True])
def test_single_download_retains_provider_identity_and_test_outcome(download_steps, tmp_path, plan, current, red):
    select, verify, _ = download_steps
    name = "ci-test-1-unit-1-1"
    root = Path(".candidate-evidence/test-results")
    plan["suites"]["unit"]["shards"] = plan["suites"]["unit"]["shards"][:1]
    source = write_shard(tmp_path / "upload", plan, 1, 1, red=red)
    files = {f"reports/{path.name}": path.read_bytes() for path in source.iterdir()}
    assert select(["ci-plan-1", name], {name: files}) == [name]
    exec(verify, {})
    latest_reports.keep_latest(root, plan)
    latest_reports.validate_selected_reports(plan, root)
    runs = maker.collect_reports(plan, root, "10", "1")
    assert node_census.base_nodes(plan, root, plan["base_sha"], "10", "1", maker.canonical_node,
                                  {"tests/test_a.py"}) == set(runs[0])
    if red:
        with pytest.raises(ValueError, match="New failures outside"):
            maker.evaluate(current, current, runs)
    else:
        assert maker.evaluate(current, current, runs)


@pytest.mark.parametrize("attempt", [None, "2"])
def test_browser_report_download_keeps_coverage_files_and_excludes_other_artifacts(download_steps, attempt):
    fetch, verify, _ = download_steps
    older, current = "ci-test-1-browser-1-1", "ci-test-2-browser-1-1"
    coverage = "reports/ui-coverage/sample.json"
    names = ["ci-plan-2", "ci-test-2-unit-1-1", older, current]
    files = {name: {coverage: name.encode()} for name in (older, current)}
    expected = [older, current] if attempt is None else [current]
    assert fetch(names, files, report_attempt=attempt, report_suite="browser") == expected
    exec(verify, {})
    root = Path(".candidate-evidence/test-results")
    for name in expected:
        assert (root / name / coverage).read_bytes() == name.encode()


def test_download_inventory_binds_all_attempts_and_refuses_partial_or_extra_directories(download_steps):
    select, verify, _ = download_steps
    names = ["ci-test-1-unit-1-1", "ci-test-2-unit-1-1"]
    assert select(names, report_attempt=None) == names
    root = Path(".candidate-evidence/test-results")
    exec(verify, {})
    (root / names[1]).rename("temporary-report")
    with pytest.raises(SystemExit, match="differ"):
        exec(verify, {})
    Path("temporary-report").rename(root / names[1])
    exec(verify, {})
    (root / "unexpected").touch()
    with pytest.raises(SystemExit, match="differ"):
        exec(verify, {})


@pytest.mark.parametrize("names", [[], ["ci-test-1-../unit"], ["ci-test-1-unit-1-1"] * 2])
def test_download_inventory_refuses_invalid_provider_metadata(download_steps, names):
    select, _, _ = download_steps
    with pytest.raises(SystemExit):
        select(names)


@pytest.mark.parametrize("fault, error, match", [
    # Keep the existing census identity as the timeout message changes.
    pytest.param("timeout", SystemExit, "timed out after 60s", id="timeout-SystemExit-limit 60s"),
    ("missing_digest", SystemExit, "Invalid run artifact metadata"),
    ("digest", ValueError, "digest differs"),
    ("empty", SystemExit, "Empty run artifact"),
    ("corrupt", BadZipFile, "not a zip file"),
])
def test_failed_or_invalid_archives_refuse_the_transport(download_steps, fault, error, match):
    fetch, _, archives = download_steps
    name = "ci-test-1-unit-1-1"
    files = {name: {}} if fault == "empty" else None
    with pytest.raises(error, match=match):
        fetch([name], files, fault=fault)
    assert archives.call_count == {"timeout": 3, "missing_digest": 0, "digest": 1, "empty": 1, "corrupt": 1}[fault]


@pytest.mark.parametrize(("stage", "action", "seconds"), [
    ("list", "GitHub run artifact listing", 30),
    ("archive", "Run artifact 1 download", 60),
])
@pytest.mark.parametrize(("error", "message"), [
    pytest.param(TimeoutError("private diagnostic"), "timed out after {seconds}s",
                 id="error0-timed out after {seconds}s"),
    pytest.param(http_error(502, "private diagnostic"), "failed (HTTP 502)",
                 id="error1-failed (GitHub CLI exit status 1, HTTP 502)"),
    pytest.param(http_error(403, "private diagnostic"), "failed (HTTP 403)",
                 id="error2-failed (GitHub CLI exit status 1, HTTP 403)"),
    pytest.param(ConnectionResetError("private diagnostic"), "failed (transport error)",
                 id="error3-failed (GitHub CLI exit status 2)"),
])
def test_artifact_api_failures_report_only_safe_categories(download_steps, stage, action, seconds, error, message):
    fetch, _, _ = download_steps
    with pytest.raises(SystemExit) as failure:
        fetch(["ci-test-1-unit-1-1"], api_error=(stage, error))
    assert str(failure.value) == f"{action} {message.format(seconds=seconds)}"


def test_named_inputs_bind_exact_attempt_and_keep_each_destination(download_steps, tmp_path):
    fetch, _, _ = download_steps
    names = ["ci-plan-2", "ci-web-2"]
    destinations = {name: tmp_path / name for name in names}
    files = {name: {"proof.txt": name.encode()} for name in names}
    assert fetch(["ci-plan-1", *names], files, destinations=destinations) == names
    for name, target in destinations.items():
        assert (target / "proof.txt").read_bytes() == name.encode()


@pytest.mark.parametrize("size, limit", [
    pytest.param(160, 60, id="1000000-60"),
    pytest.param(421, 106, id="211079956-106"),
    pytest.param(1000, 120, id="500000000-120"),
])
def test_browser_archive_uses_size_bounded_deadline(download_steps, tmp_path, capsys, monkeypatch, size, limit):
    monkeypatch.setattr(ci_artifacts, "ARCHIVE_BYTES_PER_SECOND", 4)
    fetch, _, _ = download_steps
    names = ["ci-browser-1", "ci-web-1", "ci-plan-1"]
    destinations = {name: tmp_path / name for name in names}
    assert fetch(names, destinations=destinations, sizes={names[0]: size}, limits={names[0]: limit}) == names
    assert f"of {size} bytes in " in capsys.readouterr().out


@pytest.mark.parametrize("size", [None, -1, True, "211079956", 0, 2.5])
def test_invalid_browser_archive_size_is_refused_before_download(download_steps, tmp_path, size):
    fetch, _, archives = download_steps
    name = "ci-browser-1"
    with pytest.raises(SystemExit, match="Invalid run artifact metadata"):
        fetch([name], destinations={name: tmp_path / name}, sizes={name: size})
    archives.assert_not_called()


def test_browser_archive_timeout_is_terminal(download_steps, tmp_path, capsys):
    fetch, _, archives = download_steps
    name = "ci-browser-1"
    target = tmp_path / name
    with pytest.raises(SystemExit, match="timed out after 106s"):
        fetch([name], destinations={name: target}, fault="timeout", sizes={name: 211_079_956}, limits={name: 106})
    assert archives.call_count == 3
    assert "0 of 211079956 bytes in " in capsys.readouterr().out
    assert not target.exists()


@pytest.mark.parametrize("name", ["ci-web-1", "ci-plan-1", "ci-test-1-unit-1-1", "ci-test-1-browser-1-1"])
def test_run_artifact_deadline_scales_with_size_for_each_kind(download_steps, tmp_path, capsys, monkeypatch, name):
    monkeypatch.setattr(ci_artifacts, "ARCHIVE_BYTES_PER_SECOND", 4)
    fetch, _, _ = download_steps
    destinations = None if name.startswith("ci-test-") else {name: tmp_path / name}
    assert fetch([name], destinations=destinations, sizes={name: 241}, limits={name: 61}) == [name]
    assert f"{name} download:" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["ci-plan-1", "ci-web-1", "ci-browser-1"])
def test_fast_archive_failure_stops_without_retry(download_steps, tmp_path, capsys, name):
    fetch, _, archives = download_steps
    target = tmp_path / name
    with pytest.raises(SystemExit, match="download failed"):
        fetch([name], destinations={name: target}, fault="request")
    archives.assert_called_once()
    assert "0 of " in capsys.readouterr().out
    assert not target.exists()


@pytest.mark.parametrize(("location", "expected_auth"), [
    ("/redirected", ["Bearer synthetic-token", "Bearer synthetic-token"]),
    ("https://blob.example.test/download?signature=synthetic", ["Bearer synthetic-token", None]),
    ("https://api.github.com:8443/download", ["Bearer synthetic-token", None]),
    ("http://blob.example.test/download", ["Bearer synthetic-token"]),
], ids=["same-origin", "cross-origin", "different-port", "http-downgrade"])
def test_artifact_redirect_isolates_authorization(monkeypatch, github_api_env, location, expected_auth):
    build_opener = request.build_opener
    authorization = []

    class FakeHTTPS(request.HTTPSHandler):
        def https_open(self, req):
            authorization.append(req.get_header("Authorization"))
            if len(authorization) == 1:
                assert req.host == "api.github.com"
                assert req.get_header("Accept") == "application/vnd.github+json"
                assert req.get_header("X-github-api-version") == "2022-11-28"
                return http_response(req.full_url, status=302, fields=[("Location", location)])
            return http_response(req.full_url, b"archive")

    class RefuseHTTP(request.HTTPHandler):
        def http_open(self, req):
            pytest.fail("HTTP redirect was followed")

    monkeypatch.setattr(request, "build_opener", lambda handler: build_opener(handler, FakeHTTPS(), RefuseHTTP()))
    api = ci_artifacts.GitHubAPI("example/project")
    url = api.actions + "artifacts/1/zip"
    if location.startswith("http://"):
        with pytest.raises(ci_artifacts.GitHubRequestError, match="unsafe redirect"):
            api.read(url, seconds=ci_artifacts.ARCHIVE_SECONDS)
    else:
        assert api.read(url, seconds=ci_artifacts.ARCHIVE_SECONDS) == b"archive"
    assert authorization == expected_auth
    github_api_env.assert_not_called()


@pytest.mark.parametrize("failure", [502, 503, 429, "connection-reset", "timeout"])
def test_transient_get_succeeds_on_second_attempt(monkeypatch, github_api_env, failure):
    api = ci_artifacts.GitHubAPI("example/project")
    url = api.actions + "artifacts/1/zip"
    headers = Message()
    if failure == 429:
        headers["Retry-After"] = "999"
    if isinstance(failure, int):
        error = http_error(failure, fields=headers)
    elif failure == "connection-reset":
        error = URLError(ConnectionResetError("synthetic"))
    else:
        error = TimeoutError()
    open_request = Mock(side_effect=[error, http_response(url, b"archive")])
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    assert api.read(url, seconds=ci_artifacts.ARCHIVE_SECONDS) == b"archive"
    assert [call.args[0].full_url for call in open_request.call_args_list] == [url, url]
    github_api_env.assert_called_once_with(5 if failure == 429 else 0.25)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_permanent_http_error_stops_on_first_attempt(monkeypatch, github_api_env, status):
    open_request = Mock(side_effect=http_error(status))
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    api = ci_artifacts.GitHubAPI("example/project")
    with pytest.raises(ci_artifacts.GitHubRequestError, match=f"HTTP {status}") as error:
        api.read(api.actions + "artifacts/1/zip", seconds=ci_artifacts.ARCHIVE_SECONDS)
    assert "signature" not in str(error.value)
    open_request.assert_called_once()
    github_api_env.assert_not_called()


def test_archive_retry_discards_partial_response(monkeypatch, github_api_env, tmp_path):
    api = ci_artifacts.GitHubAPI("example/project")
    url = api.actions + "artifacts/1/zip"
    partial = http_response(url)
    partial.read1 = Mock(side_effect=[b"partial download", ConnectionResetError()])
    open_request = Mock(side_effect=[partial, http_response(url, b"archive")])
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    archive = tmp_path / "artifact.zip"
    with archive.open("wb") as output:
        api.get(url, output, seconds=ci_artifacts.ARCHIVE_SECONDS, max_bytes=20)
    assert archive.read_bytes() == b"archive"
    assert open_request.call_count == 2


@pytest.mark.parametrize("fields", [[], [("Content-Length", "8")]])
def test_archive_response_size_is_bounded(monkeypatch, github_api_env, fields):
    api = ci_artifacts.GitHubAPI("example/project")
    url = api.actions + "artifacts/1/zip"
    open_request = Mock(return_value=http_response(url, b"oversize", fields=fields))
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    output = BytesIO()
    with pytest.raises(ValueError, match="size limit"):
        api.get(url, output, seconds=ci_artifacts.ARCHIVE_SECONDS, max_bytes=4)
    assert output.getvalue() == b""
    open_request.assert_called_once()


@pytest.mark.parametrize(("next_url", "reason"), [
    ("https://blob.example.test/?page=2", "outside the API origin"),
    ("http://api.github.com/?page=2", "Expected an HTTPS URL"),
    ("?page=1", "repeated a page"),
    ("?page=2", "exceeded its page limit"),
])
def test_api_pagination_refuses_unsafe_or_excess_pages(monkeypatch, github_api_env, next_url, reason):
    api = ci_artifacts.GitHubAPI("example/project")
    first = api.actions + "runs/10/artifacts?per_page=100&page=1"
    if next_url == "?page=1":
        next_url = first
    open_request = Mock(return_value=http_response(first, b"{}", fields=[("Link", f'<{next_url}>; rel="next"')]))
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    monkeypatch.setattr(ci_artifacts, "MAX_PAGES", 1 if next_url == "?page=2" else 2)
    with pytest.raises(ValueError, match=reason):
        list(ci_artifacts.pages(first, lambda url: api.read(url, seconds=ci_artifacts.LIST_SECONDS)))
    open_request.assert_called_once()


def test_github_api_requires_a_token_before_opening(monkeypatch, github_api_env):
    monkeypatch.setenv("GH_TOKEN", " ")
    build_opener = Mock()
    monkeypatch.setattr(request, "build_opener", build_opener)
    with pytest.raises(ValueError, match="GitHub API token is required"):
        ci_artifacts.GitHubAPI("example/project")
    build_opener.assert_not_called()


def test_github_api_accepts_configured_https_base_and_fallback_token(monkeypatch, github_api_env):
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "fallback-token")
    base = "https://github.example.test/api/v3"
    monkeypatch.setenv("GITHUB_API_URL", base + "/")
    url = base + "/repos/example/project/actions/runs/10"
    open_request = Mock(return_value=http_response(url, b"{}"))
    monkeypatch.setattr(request, "build_opener", lambda handler: Mock(open=open_request))
    api = ci_artifacts.GitHubAPI("example/project")
    assert api.read(api.actions + "runs/10", seconds=ci_artifacts.LIST_SECONDS) == b"{}"
    req = open_request.call_args.args[0]
    assert req.full_url == url
    assert req.get_header("Authorization") == "Bearer fallback-token"


@pytest.mark.parametrize("base", [
    "http://api.github.com", "https://api.github.com@example.test",
    "https://api.github.com:0", "https://api.github.com/../api", "https://api.github.com?other",
])
def test_github_api_refuses_invalid_base(monkeypatch, github_api_env, base):
    monkeypatch.setenv("GITHUB_API_URL", base)
    with pytest.raises(ValueError):
        ci_artifacts.GitHubAPI("example/project")


@pytest.mark.parametrize(("repo", "run"), [
    ("example/..", "10"), ("example/project?query", "10"), ("example/project", "001"),
    ("example/project", "10/artifacts"), ("example/project", "\uff11\uff10"),
])
def test_artifact_listing_refuses_invalid_identity(monkeypatch, github_api_env, tmp_path, repo, run):
    build_opener = Mock()
    monkeypatch.setattr(request, "build_opener", build_opener)
    with pytest.raises(ValueError, match="Invalid GitHub"):
        ci_artifacts.download(repo, run, {}, tmp_path / "reports", None, tmp_path, unpack)
    build_opener.assert_not_called()
