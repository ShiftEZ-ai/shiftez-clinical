"""Cancel only pull request runs whose own pull request head GitHub reports as conflicting with the base."""
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import conflict_cancel
from workflow_privacy import check

REPO = "example/clinical"
SAME = {"full_name": REPO}


def pull(number, sha, mergeable, base="main", ref=None, repo=REPO):
    return {"number": number, "baseRefName": base, "headRefName": ref or f"lane-{number}", "headRefOid": sha,
            "headRepository": {"nameWithOwner": repo} if repo else None, "mergeable": mergeable}


def run(run_id, number, sha, repo=SAME, listed=None, ref=None):
    return {"id": run_id, "head_branch": ref or f"lane-{number}", "head_sha": sha, "head_repository": repo,
            "pull_requests": [{"number": n} for n in (listed if listed is not None else [number])]}


def test_runs_pair_only_with_their_own_single_pull_request_into_the_base():
    pulls = [pull(1, "a1", "CONFLICTING"), pull(2, "b2", "MERGEABLE"), pull(4, "d4", "CONFLICTING"),
             pull(5, "e5", "CONFLICTING", base="release/1"), pull(6, "f6", "CONFLICTING"),
             pull(7, "g7", "CONFLICTING", ref="shared"), pull(8, "g7", "MERGEABLE", base="release/1", ref="shared"),
             pull(9, "h9", "CONFLICTING")]
    runs = [run(11, 1, "a1"), run(12, 2, "b2"), run(14, 4, "old"), run(15, 5, "e5"),
            run(16, 6, "f6", repo={"full_name": "fork/clinical"}), run(17, 7, "g7", ref="shared", listed=[8]),
            run(18, 7, "g7", ref="shared"), run(19, 9, "h9", listed=[]), run(20, 3, "z3")]
    matched = conflict_cancel.pairs(runs, pulls, "main")
    assert [(r["id"], p["number"]) for r, p in matched] == [(11, 1), (12, 2), (19, 9)]


def test_mergeability_is_reread_in_bounded_rounds_with_one_query_each(monkeypatch):
    answers = [[pull(1, "a1", "UNKNOWN")], [pull(1, "a1", "UNKNOWN")], [pull(1, "a1", "CONFLICTING")]]
    reads, waits = [], []

    def fake_open_pulls(repository, *, deadline):
        reads.append(repository)
        return answers.pop(0)

    monkeypatch.setattr(conflict_cancel, "open_pulls", fake_open_pulls)
    matched = conflict_cancel.settled_pairs(REPO, [run(11, 1, "a1")], "main", deadline=0, wait=waits.append)
    assert [p["mergeable"] for _, p in matched] == ["CONFLICTING"]
    assert len(reads) == 3 and waits == [conflict_cancel.ROUND_SECONDS] * 2

    monkeypatch.setattr(conflict_cancel, "open_pulls", lambda repository, *, deadline: [pull(1, "a1", "UNKNOWN")])
    waits.clear()
    matched = conflict_cancel.settled_pairs(REPO, [run(11, 1, "a1")], "main", deadline=0, wait=waits.append)
    assert [p["mergeable"] for _, p in matched] == ["UNKNOWN"]
    assert waits == [conflict_cancel.ROUND_SECONDS] * (conflict_cancel.MERGEABILITY_ROUNDS - 1)


def fake_gh(calls, runs, pulls, *, cancel_code=0, cancel_error=""):
    def gh(arguments, *, deadline):
        calls.append(arguments)
        if arguments[0] == "--method":
            return subprocess.CompletedProcess(arguments, cancel_code, "", cancel_error)
        if arguments[0] == "rate_limit":
            out = {"resources": {"core": {"remaining": 900}, "graphql": {"remaining": 4800}}}
        elif arguments[0] == "graphql":
            assert "--paginate" in arguments and "owner=example" in arguments and "name=clinical" in arguments
            out = [{"data": {"repository": {"pullRequests": {"nodes": pulls}}}}]
        else:
            assert arguments[:2] == ["--paginate", "--slurp"] and "event=pull_request" in arguments[2]
            out = [{"workflow_runs": runs[arguments[2].split("status=")[1].split("&")[0]]}]
        return subprocess.CompletedProcess(arguments, 0, conflict_cancel.json.dumps(out), "")
    return gh


def test_main_cancels_the_conflicting_run_and_reports_each_decision(monkeypatch, tmp_path):
    runs = {"queued": [run(21, 1, "a1")], "in_progress": [run(22, 2, "b2"), run(23, 3, "c3"), run(24, 4, "d4")]}
    pulls = [pull(1, "a1", "CONFLICTING"), pull(2, "b2", "MERGEABLE"), pull(3, "c3", "UNKNOWN"),
             pull(4, "d4", "CONFLICTING", base="release/1")]
    calls = []
    summary = tmp_path / "summary.md"
    monkeypatch.setattr(conflict_cancel, "gh", fake_gh(calls, runs, pulls))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("BASE_BRANCH", "main")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    conflict_cancel.main(wait=lambda _: None)
    assert [a for a in calls if a[0] == "--method"] == [["--method", "POST", f"repos/{REPO}/actions/runs/21/cancel"]]
    assert sum(a[0] == "graphql" for a in calls) == conflict_cancel.MERGEABILITY_ROUNDS
    text = summary.read_text(encoding="utf-8")
    assert "Cancelled run 21 for pull request 1" in text
    assert "Mergeability still unknown for pull request 3" in text
    assert "Checked 4 active pull request runs; 3 test a single open pull request into main." in text
    assert "API quota remaining: REST 900, GraphQL 4800." in text


def test_no_active_runs_reads_no_pull_requests(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(conflict_cancel, "gh", fake_gh(calls, {"queued": [], "in_progress": []}, []))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("BASE_BRANCH", "main")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    conflict_cancel.main(wait=lambda _: None)
    assert [a[0] for a in calls] == ["--paginate", "--paginate", "rate_limit"]


@pytest.mark.parametrize(("code", "error", "fails"), [
    (0, "", False), (1, "HTTP 409: Cannot cancel a workflow run that is completed.", False), (1, "HTTP 403", True),
])
def test_cancel_of_a_finished_run_is_not_an_error(monkeypatch, code, error, fails):
    monkeypatch.setattr(conflict_cancel, "gh", fake_gh([], {}, [], cancel_code=code, cancel_error=error))
    if fails:
        with pytest.raises(RuntimeError):
            conflict_cancel.cancel(REPO, 1, deadline=0)
    else:
        conflict_cancel.cancel(REPO, 1, deadline=0)


def test_read_failures_and_the_deadline_stop_the_check(monkeypatch):
    monkeypatch.setattr(conflict_cancel.subprocess, "run",
                        lambda command, **_: subprocess.CompletedProcess(command, 1, "", "HTTP 502"))
    with pytest.raises(RuntimeError):
        conflict_cancel.read(["rate_limit"], deadline=conflict_cancel.monotonic() + 60)
    with pytest.raises(TimeoutError):
        conflict_cancel.read(["rate_limit"], deadline=conflict_cancel.monotonic() - 1)
    assert conflict_cancel.quota(deadline=conflict_cancel.monotonic() + 60) == "API quota unreadable."


def test_workflow_runs_after_main_pushes_with_least_privilege():
    workflow = check((ROOT / ".github/workflows/conflict-cancel.yml").read_text(encoding="utf-8"),
                     ".github/workflows/conflict-cancel.yml")
    assert workflow["on"] == {"push": {"branches": ["main"]}}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {"group": "${{ github.workflow }}-${{ github.run_id }}",
                                       "cancel-in-progress": "false"}
    job, = workflow["jobs"].values()
    assert job["permissions"] == {"actions": "write", "contents": "read", "pull-requests": "read"}
    assert job["timeout-minutes"] == "10" and conflict_cancel.DEADLINE_SECONDS < 600
    assert "environment" not in job
    checkout = job["steps"][1]
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] == "false"
    assert checkout["with"]["sparse-checkout"] == ".github/scripts/conflict_cancel.py"
    step = job["steps"][-1]
    assert step["run"] == "python3 -I .github/scripts/conflict_cancel.py"
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}", "BASE_BRANCH": "${{ github.ref_name }}"}
    assert conflict_cancel.WORKFLOW == "ci.yml" and (ROOT / ".github/workflows/ci.yml").is_file()
