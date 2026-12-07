import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml


REPO = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
OLDER_COMMIT = "b" * 40
RETIRED_COMMIT = "c" * 40
NEWER_COMMIT = "d" * 40
TRUSTED_VERDICT = "Trusted source/node/canary/allowance verdict"
REUSED_REPORTS = "Verify reused merge-group reports"


def analysis(category=None, *, commit=COMMIT, error="", tool="CodeQL", created_at=None, analysis_id=None):
    result = {"tool": {"name": tool}, "commit_sha": commit, "error": error,
              "created_at": created_at, "id": analysis_id}
    if category is not None:
        result["category"] = category
    return result


@pytest.fixture
def default_branch_analyses():
    return [analysis(f"/language:{lang}", commit=OLDER_COMMIT) for lang in ("actions", "javascript-typescript", "python")] + [
        analysis("retired", commit=RETIRED_COMMIT),
    ]


@pytest.fixture
def promote(tmp_path):
    workflow = yaml.load((REPO / ".github/workflows/image.yml").read_text(), Loader=yaml.BaseLoader)
    script = workflow["jobs"]["staging-handoff"]["steps"][1]["run"]
    repository, tag = "owner/repo", "v1.2.3-rc.4"
    ref = f"refs/tags/{tag}"
    env = {
        "GITHUB_REPOSITORY": repository, "GITHUB_SHA": COMMIT,
        "GITHUB_REF_NAME": tag, "GITHUB_REF": ref,
        "GITHUB_WORKFLOW_REF": f"{repository}/.github/workflows/image.yml@{ref}",
        "GITHUB_RUN_ID": "21", "GITHUB_RUN_ATTEMPT": "2", "BUILD_ATTEMPT": "2",
        "DEFAULT_BRANCH": "main", "DIGEST": "sha256:" + "c" * 64,
        "IMAGE_REPOSITORY": "ghcr.io/owner/repo-public", "RUNNER_TEMP": str(tmp_path),
    }

    def run(*, event="push", branch="main", ci_commit=COMMIT, verdict="success", reused="skipped",
            analyses=None, alerts=None, default_branch_analyses=None, steps=None):
        encoded_ref = {"main": "refs%2Fheads%2Fmain", "release/v1.2.3": "refs%2Fheads%2Frelease%2Fv1.2.3"}[branch]
        ci = {"id": 51, "event": event, "run_attempt": 3, "head_sha": ci_commit, "head_branch": branch,
              "head_repository": {"full_name": repository}, "created_at": "2026-01-01T00:00:00Z",
              "status": "completed", "conclusion": "success"}
        if steps is None:
            steps = [
                {"name": TRUSTED_VERDICT, "conclusion": verdict},
                {"name": REUSED_REPORTS, "conclusion": reused},
            ]
        gate = {"id": 61, "name": "ci-gate", "run_id": 51, "run_attempt": 3, "head_sha": COMMIT,
                "status": "completed", "conclusion": "success", "steps": steps}
        responses = {
            f"git/ref/tags/{tag}": {"object": {"type": "commit", "sha": COMMIT}},
            f"actions/workflows/ci.yml/runs?head_sha={COMMIT}&per_page=100": [{"workflow_runs": [ci]}],
            "actions/runs/51/attempts/3/jobs?per_page=100": [{"jobs": [gate]}],
            f"code-scanning/alerts?state=open&ref={encoded_ref}&per_page=100": [[]] if alerts is None else alerts,
        }
        analysis_pages = [[analysis()]] if analyses is None else analyses
        for page, rows in enumerate(analysis_pages, 1):
            responses[f"code-scanning/analyses?tool_name=CodeQL&ref={encoded_ref}&per_page=100&page={page}"] = rows
        if default_branch_analyses is not None:
            responses["code-scanning/analyses?tool_name=CodeQL&ref=refs%2Fheads%2Fmain&per_page=100&page=1"] = (
                default_branch_analyses
            )
        asset = tmp_path / "handoff.json"
        release_calls = []

        def command(args, **kwargs):
            _, tool, endpoint, *options = args
            if tool == "release":
                release_calls.append(args)
                return ""
            prefix = f"repos/{repository}/"
            assert tool == "api" and endpoint.startswith(prefix)
            path = endpoint.removeprefix(prefix)
            if path.startswith("code-scanning/analyses?"):
                assert options == []
            if path.startswith("code-scanning/alerts?"):
                assert options == ["--paginate", "--slurp"]
            response = responses[path]
            if isinstance(response, subprocess.CalledProcessError):
                raise response
            return json.dumps(response)

        def view(args, **kwargs):
            release_calls.append(args)
            return SimpleNamespace(returncode=1, stderr="release not found\n")

        with (patch.dict(os.environ, env, clear=True),
              patch.object(subprocess, "check_output", command), patch.object(subprocess, "run", view)):
            try:
                exec(script, {})
            except (SystemExit, subprocess.CalledProcessError):
                assert not release_calls
                assert not asset.exists()
                raise
        return json.loads(asset.read_text(encoding="utf-8"))

    return run


def test_scheduled_full_suite_at_exact_commit_qualifies(promote):
    record = promote(event="schedule")
    assert record["commit"] == COMMIT
    assert record["gate"] == {
        "job_id": 61, "run_id": 51, "run_attempt": 3,
        "code_scanning": {"ref": "refs/heads/main", "analyses": 1, "open_high_or_critical": 0},
    }


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_scheduled_full_suite_without_retired_reuse_step_qualifies(promote, event):
    record = promote(event=event, steps=[{"name": TRUSTED_VERDICT, "conclusion": "success"}])
    assert record["commit"] == COMMIT


@pytest.mark.parametrize("steps", [[], [{"name": TRUSTED_VERDICT, "conclusion": "failure"}]],
                         ids=["missing-verdict", "failed-verdict"])
def test_scheduled_full_suite_without_retired_reuse_step_requires_trusted_verdict(promote, steps):
    with pytest.raises(SystemExit, match="needs a full-suite CI run at the exact tag commit"):
        promote(event="schedule", steps=steps)


def test_scheduled_full_suite_on_another_commit_cannot_qualify(promote):
    with pytest.raises(SystemExit, match="No protected branch CI run for the peeled tag commit"):
        promote(event="schedule", ci_commit=OLDER_COMMIT)


@pytest.mark.parametrize(("verdict", "reused"), [("failure", "skipped"), ("success", "success")])
def test_scheduled_run_requires_both_full_suite_verdicts(promote, verdict, reused):
    with pytest.raises(SystemExit, match="needs a full-suite CI run at the exact tag commit"):
        promote(event="schedule", verdict=verdict, reused=reused)


@pytest.mark.parametrize("analyses", [[[]], [[analysis(commit=OLDER_COMMIT)]], [[analysis(tool="Other scanner")]]],
                         ids=["empty", "stale", "different-tool"])
def test_candidate_requires_codeql_at_exact_commit(promote, analyses):
    with pytest.raises(SystemExit, match="No CodeQL analysis at the candidate commit"):
        promote(analyses=analyses)


def test_candidate_rejects_any_codeql_error_at_exact_commit(promote):
    clean = analysis("python", created_at="2026-01-01T00:00:00Z", analysis_id=52)
    failed = analysis("python", created_at="2026-01-01T00:01:00Z", analysis_id=53, error="Analysis failed")
    with pytest.raises(SystemExit, match="CodeQL analysis reported an error at the candidate commit"):
        promote(analyses=[[failed, clean]])


def test_candidate_requires_all_branch_codeql_categories_at_exact_commit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[[analysis("python"), analysis("javascript-typescript", commit=OLDER_COMMIT)]])


def test_candidate_uses_latest_codeql_retry_per_category(promote):
    timestamp = "2026-01-01T00:00:00Z"
    failed = analysis("python", error="Analysis failed", created_at=timestamp, analysis_id=51)
    clean = analysis("python", created_at=timestamp, analysis_id=52)
    record = promote(analyses=[[clean, failed]])
    assert record["gate"]["code_scanning"]["analyses"] == 2


def test_candidate_rejects_any_uncategorized_codeql_error(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis reported an error at the candidate commit"):
        promote(analyses=[[analysis(), analysis(error="Analysis failed"), analysis("python")]])


def test_candidate_stops_paging_after_the_preceding_commit(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    archived = analysis("retired", commit=RETIRED_COMMIT)
    record = promote(analyses=[
        [current] * 99 + [previous],
        [previous] + [archived] * 99,
    ])
    assert record["gate"]["code_scanning"]["analyses"] == 99


def test_candidate_ignores_retired_categories_and_stops_after_one_full_page(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    archived = analysis("retired", commit=RETIRED_COMMIT)
    record = promote(analyses=[[current, previous] + [archived] * 98])
    assert record["gate"]["code_scanning"]["analyses"] == 1


def test_candidate_checks_preceding_commit_categories_across_pages(promote):
    current = analysis("python")
    previous = analysis("python", commit=OLDER_COMMIT)
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[
            [current] * 99 + [previous],
            [analysis("javascript-typescript", commit=OLDER_COMMIT)],
        ])


def test_candidate_requires_categories_from_latest_analyzed_branch_commit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(analyses=[[
            analysis("javascript-typescript", commit=NEWER_COMMIT),
            analysis("python"),
            analysis("python", commit=OLDER_COMMIT),
        ]])


def test_candidate_rejects_incomplete_history_at_analysis_page_limit(promote):
    with pytest.raises(SystemExit, match="CodeQL analysis history exceeds the promotion lookup limit"):
        promote(analyses=[[analysis("python")] * 100] * 10)


def test_new_release_branch_rejects_partial_codeql_matrix(promote, default_branch_analyses):
    with pytest.raises(SystemExit, match="CodeQL analysis is missing categories at the candidate commit"):
        promote(branch="release/v1.2.3", analyses=[[analysis("/language:actions")]],
                default_branch_analyses=default_branch_analyses)


def test_new_release_branch_accepts_complete_codeql_matrix(promote, default_branch_analyses):
    record = promote(branch="release/v1.2.3", analyses=[[
        analysis("/language:actions"), analysis("/language:javascript-typescript"), analysis("/language:python"),
    ]], default_branch_analyses=default_branch_analyses)
    assert record["gate"]["code_scanning"]["analyses"] == 3


def test_new_release_branch_requires_default_branch_codeql_analysis(promote):
    with pytest.raises(SystemExit, match="No CodeQL analysis on the default branch"):
        promote(branch="release/v1.2.3", analyses=[[analysis("/language:actions")]], default_branch_analyses=[])


@pytest.mark.parametrize("rule", [
    {"security_severity_level": "High", "severity": "warning"},
    {"security_severity_level": "critical"},
    {"severity": "Error"},
    {"security_severity_level": "", "severity": "error"},
], ids=["high", "critical", "missing-security-severity", "empty-security-severity"])
def test_candidate_rejects_blocking_open_alerts_on_later_pages(promote, rule):
    with pytest.raises(SystemExit, match="Open high or critical code-scanning alert"):
        promote(alerts=[[{"rule": {"security_severity_level": "low"}}], [{"rule": rule}]])


def test_release_branch_ref_is_encoded_and_non_blocking_alerts_allow_handoff(promote):
    record = promote(branch="release/v1.2.3", analyses=[[
        analysis("python"), analysis("javascript-typescript"),
        analysis("python", commit=OLDER_COMMIT, error="Previous failure"),
        analysis("other", tool="Other scanner", error="Other failure"),
    ]], alerts=[
        [{"rule": {"security_severity_level": "medium", "severity": "error"}}],
        [{"rule": {"security_severity_level": "low"}}],
    ])
    assert record["gate"]["code_scanning"] == {
        "ref": "refs/heads/release/v1.2.3", "analyses": 2, "open_high_or_critical": 0,
    }


@pytest.mark.parametrize("endpoint", ["analyses", "alerts"])
def test_candidate_rejects_unreadable_code_scanning_endpoints(promote, endpoint):
    failure = subprocess.CalledProcessError(1, ["gh", "api"])
    response = [failure] if endpoint == "analyses" else failure
    with pytest.raises(subprocess.CalledProcessError) as caught:
        promote(**{endpoint: response})
    assert caught.value is failure


@pytest.mark.parametrize("alerts", [{}, [], [{}], [[None]]], ids=["object", "no-pages", "non-array-page", "non-object-alert"])
def test_candidate_rejects_malformed_alert_pages(promote, alerts):
    with pytest.raises(SystemExit, match="Invalid paginated code-scanning response"):
        promote(alerts=alerts)
