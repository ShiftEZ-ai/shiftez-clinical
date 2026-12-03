"""List red, idle pull requests. Run with GitHub CLI under an App or CI token."""

import argparse
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta

RED_STATES = {"ERROR", "FAILURE"}
RED_CONCLUSIONS = RED_STATES | {"ACTION_REQUIRED", "CANCELLED", "STALE", "STARTUP_FAILURE", "TIMED_OUT"}
OPEN_PULLS = """
query($owner: String!, $repo: String!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 50, after: $endCursor) {
      nodes {
        number url createdAt headRefOid
        timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
          nodes { ... on HeadRefForcePushedEvent { createdAt } }
        }
        commits(last: 1) {
          nodes { commit { id oid statusCheckRollup { state } } }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
CHECKS = """
query($commit: ID!, $endCursor: String) {
  node(id: $commit) {
    ... on Commit {
      statusCheckRollup {
        state
        contexts(first: 100, after: $endCursor) {
          nodes {
            ... on CheckRun { conclusion completedAt }
            ... on StatusContext { state createdAt }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
  }
}
"""


def query_pages(query, **fields):
    args = ["gh", "api", "graphql", "--paginate", "--slurp", "-f", f"query={query}"]
    for name, value in fields.items():
        args.extend(("-f", f"{name}={value}"))
    result = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=60)
    if result.returncode:
        raise RuntimeError(f"GitHub query failed (exit {result.returncode})")
    return [page["data"] for page in json.loads(result.stdout)]


def unhandled_red_since(pr, contexts, now):
    failures = [
        datetime.fromisoformat(context.get("completedAt") or context["createdAt"])
        for context in contexts
        if context.get("conclusion") in RED_CONCLUSIONS or context.get("state") in RED_STATES
    ]
    if not failures:
        return None
    latest_red = max(failures)
    pushes = pr["timelineItems"]["nodes"]
    if pushes and datetime.fromisoformat(pushes[-1]["createdAt"]) >= latest_red:
        return None
    opened = datetime.fromisoformat(pr["createdAt"])
    return latest_red if now - max(opened, latest_red) > timedelta(hours=1) else None


def red_pull_requests(owner, repo, now):
    rows = []
    for page in query_pages(OPEN_PULLS, owner=owner, repo=repo):
        for pr in page["repository"]["pullRequests"]["nodes"]:
            nodes = pr["commits"]["nodes"]
            if not nodes:
                continue
            head = nodes[0]["commit"]
            rollup = head["statusCheckRollup"]
            if head["oid"] != pr["headRefOid"] or not rollup or rollup["state"] not in RED_STATES:
                continue
            rollups = [page["node"]["statusCheckRollup"] for page in query_pages(CHECKS, commit=head["id"])]
            if any(not result or result["state"] not in RED_STATES for result in rollups):
                continue
            contexts = [context for result in rollups for context in result["contexts"]["nodes"]]
            if red_since := unhandled_red_since(pr, contexts, now):
                rows.append((red_since, pr))
    return sorted(rows, key=lambda row: (row[0], row[1]["number"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", nargs="?", default=os.environ.get("GITHUB_REPOSITORY"), help="owner/repo")
    args = parser.parse_args()
    if not args.repository or args.repository.count("/") != 1 or not all(args.repository.split("/")):
        parser.error("provide owner/repo or set GITHUB_REPOSITORY")
    if "GH_TOKEN" not in os.environ and "GITHUB_TOKEN" not in os.environ:
        parser.error("run under the repository App helper or provide GITHUB_TOKEN in CI")
    try:
        rows = red_pull_requests(*args.repository.split("/"), now=datetime.now(UTC))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"PR hygiene check failed: {error}\n")
    print("| PR | Latest red result (UTC) |")
    print("| --- | --- |")
    for red_since, pr in rows:
        print(f'| [#{pr["number"]}]({pr["url"]}) | {red_since:%Y-%m-%d %H:%M:%S} |')
    if not rows:
        print("| None | |")


if __name__ == "__main__":
    main()
