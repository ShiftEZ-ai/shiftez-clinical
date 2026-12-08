"""Cancel pull request CI runs whose head no longer merges into the base after a base push.

A pull request run tests the merge of its head into the base. When the base moves into a conflict, that head can
never merge, so the lane has to push a merge and start a new run, and the old run only spends runner time.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

WORKFLOW = "ci.yml"
ACTIVE_STATUSES = ("queued", "in_progress")
# GitHub computes mergeability in the background after a base push and answers UNKNOWN until it is ready.
MERGEABILITY_ROUNDS = 4
ROUND_SECONDS = 10
READ_SECONDS = 30
DEADLINE_SECONDS = 120
OPEN_PULLS = """
query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $endCursor) {
      nodes { number baseRefName headRefName headRefOid headRepository { nameWithOwner } mergeable }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def gh(arguments, *, deadline):
    timeout = min(READ_SECONDS, deadline - monotonic())
    if timeout <= 0:
        raise TimeoutError("The conflict check exceeded its time limit")
    return subprocess.run(["gh", "api", *arguments], capture_output=True, text=True, timeout=timeout)


def read(arguments, *, deadline):
    result = gh(arguments, deadline=deadline)
    if result.returncode:
        raise RuntimeError(f"gh api {arguments[0]} failed: {result.stderr.strip()[:200]}")
    return json.loads(result.stdout)


def cancel(repository, run_id, *, deadline):
    result = gh(["--method", "POST", f"repos/{repository}/actions/runs/{run_id}/cancel"], deadline=deadline)
    if result.returncode and "HTTP 409" not in result.stderr:  # 409: the run already finished.
        raise RuntimeError(f"Cancelling run {run_id} failed: {result.stderr.strip()[:200]}")


def active_runs(repository, *, deadline):
    runs = {}
    for status in ACTIVE_STATUSES:
        path = f"repos/{repository}/actions/workflows/{WORKFLOW}/runs?event=pull_request&status={status}&per_page=100"
        for page in read(["--paginate", "--slurp", path], deadline=deadline):
            for run in page["workflow_runs"]:
                runs[run["id"]] = run
    return list(runs.values())


def open_pulls(repository, *, deadline):
    owner, name = repository.split("/", 1)
    pages = read(["graphql", "--paginate", "--slurp", "-f", "query=" + OPEN_PULLS,
                  "-F", f"owner={owner}", "-F", f"name={name}"], deadline=deadline)
    return [pull for page in pages for pull in page["data"]["repository"]["pullRequests"]["nodes"]]


def head_key(pull):
    return (pull["headRepository"] or {}).get("nameWithOwner"), pull["headRefName"], pull["headRefOid"]


def run_key(run):
    return (run.get("head_repository") or {}).get("full_name"), run["head_branch"], run["head_sha"]


def pairs(runs, pulls, base):
    """Pair each active run with the one open pull request into the base whose current head it tests.

    A head with open pull requests into more than one base is skipped: its run may belong to another base.
    """
    by_head = {}
    for pull in pulls:
        by_head.setdefault(head_key(pull), []).append(pull)
    matched = []
    for run in runs:
        owners = by_head.get(run_key(run), [])
        listed = {entry["number"] for entry in run.get("pull_requests") or []}
        if len(owners) == 1 and owners[0]["baseRefName"] == base and listed <= {owners[0]["number"]}:
            matched.append((run, owners[0]))
    return matched


def settled_pairs(repository, runs, base, *, deadline, wait=sleep):
    """Read every open pull request once per round until each paired one has a known mergeability."""
    for round_number in range(MERGEABILITY_ROUNDS):
        if round_number:
            wait(ROUND_SECONDS)
        matched = pairs(runs, open_pulls(repository, deadline=deadline), base)
        if all(pull["mergeable"] != "UNKNOWN" for _, pull in matched):
            break
    return matched


def quota(*, deadline):
    try:
        resources = read(["rate_limit"], deadline=deadline)["resources"]
    except (RuntimeError, TimeoutError, subprocess.SubprocessError, ValueError, KeyError):
        return "API quota unreadable."
    return "API quota remaining: REST {}, GraphQL {}.".format(
        resources["core"]["remaining"], resources["graphql"]["remaining"])


def main(*, wait=sleep):
    repository = os.environ["GITHUB_REPOSITORY"]
    base = os.environ["BASE_BRANCH"]
    deadline = monotonic() + DEADLINE_SECONDS
    runs = active_runs(repository, deadline=deadline)
    matched = settled_pairs(repository, runs, base, deadline=deadline, wait=wait) if runs else []
    lines = []
    for run, pull in matched:
        if pull["mergeable"] == "CONFLICTING":
            cancel(repository, run["id"], deadline=deadline)
            lines.append(f"Cancelled run {run['id']} for pull request {pull['number']}: its head conflicts with {base}.")
        elif pull["mergeable"] == "UNKNOWN":
            lines.append(f"Mergeability still unknown for pull request {pull['number']}; its run continues.")
    lines.append(f"Checked {len(runs)} active pull request runs; {len(matched)} test a single open pull request "
                 f"into {base}.")
    lines.append(quota(deadline=deadline))
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (subprocess.SubprocessError, OSError, RuntimeError, TimeoutError, ValueError, KeyError) as error:
        print(f"::error::Conflict check failed: {error}")
        sys.exit(1)
