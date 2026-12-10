"""Check pull-request budget changes against protected limits and approval records."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "ci")]
from ci_settings import PR_PEAK_SCOPE, SETTINGS as SETTINGS_PATH, expiry_problem, load_ci_settings
from test_budgets import BUDGET_PATH as TEST_BUDGETS, INCREASE_LABEL, allow_budget_change, parse

SETTINGS = SETTINGS_PATH.as_posix()
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
WORKFLOW = ".github/workflows/ci.yml"
REUSE_WORKFLOW = re.compile(rb"(?m)^\s*uses:\s+\S+/result-reuse\.ya?ml@[0-9a-f]{40}\s*$")


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], timeout=30)


def budget_json(raw):
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("Duplicate keys in a CI budget file")
        return result

    def invalid_number(_value):
        raise ValueError("Non-finite number in a CI budget file")

    result = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_number)
    if not isinstance(result, (dict, list)):
        raise ValueError("A CI budget file must contain a JSON object or list")
    return result


def git_file(revision, path):
    entry = git("ls-tree", "-z", revision, "--", path)
    if not entry:
        return None
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"{path} must be a regular file")
    return git("show", f"{revision}:{path}")


def settings_at(revision):
    raw = git_file(revision, SETTINGS)
    if raw is None:
        raise ValueError("The protected CI settings file is required")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / SETTINGS
        path.parent.mkdir()
        path.write_bytes(raw)
        return load_ci_settings(root)


def record_approvals(revision, rows):
    """Date each unchanged record from its first appearance on the protected branch."""
    pending = {row["what"]: row for row in rows}
    if not pending:
        return {}
    approvals = {}
    revisions = git("log", "--first-parent", "-n", "101", "--format=%H %cI", revision, "--",
                    SETTINGS).decode().splitlines()
    for line in revisions[:100]:
        if not pending:
            break
        commit, stamp = line.split()
        existing = {row["what"]: row for row in settings_at(commit)["budget_increases"]}
        for scope, row in pending.copy().items():
            if existing.get(scope) != row:
                pending.pop(scope)
            else:
                approvals[scope] = instant(stamp).date()
    if len(revisions) > 100:
        for scope in pending:
            approvals.pop(scope, None)
    return approvals


def date_limit(value):
    return isinstance(value, str) and DATE.fullmatch(value) is not None


def numeric_limit(value):
    return type(value) in (int, float)


def limit_value(value):
    return numeric_limit(value) or date_limit(value)


def identity(value):
    """A test-budget row keeps its identity when one of its limits changes."""
    if isinstance(value, dict):
        return {key: identity(item) for key, item in value.items() if not limit_value(item)}
    if isinstance(value, list):
        return [identity(item) for item in value if not limit_value(item)]
    return None if limit_value(value) else value


def limits(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from limits(item, (*path, key))
    elif isinstance(value, list):
        seen = defaultdict(int)
        for item in value:
            key = json.dumps(identity(item), sort_keys=True)
            seen[key] += 1
            yield from limits(item, (*path, f"{key}#{seen[key]}"))
    elif limit_value(value):
        yield path, value


def raised_limits(base, head):
    before = dict(limits(base))
    for path, value in limits(head):
        old = before.get(path)
        if old is None or date_limit(old) != date_limit(value) or value > old:
            yield path, value


def added_exceptions(base, head):
    """Every new or changed record requires evidence for its exact contents."""
    remaining = list(base)
    for row in head:
        if row in remaining:
            remaining.remove(row)
        else:
            yield row


def reviewed_records(pr):
    from working_policy import visible_pr_lines

    prefix = "Budget record: "
    return [budget_json(line.removeprefix(prefix)) for line in visible_pr_lines(pr["body"] or "")
            if line.startswith(prefix)]


def exception_problems(pr, additions, required):
    if INCREASE_LABEL not in {label["name"] for label in pr["labels"]}:
        return [f"Apply the {INCREASE_LABEL} label."]
    annotated = reviewed_records(pr)
    if any(not isinstance(row, dict) or not isinstance(row.get("what"), str) for row in annotated):
        raise ValueError("Each Budget record must be a JSON object with a scope")
    if (sorted(annotated, key=lambda row: row["what"]) != sorted(additions.values(), key=lambda row: row["what"])
            or not additions or any(additions.get(scope, {}).get("measured_burst") != value
                                    for scope, value in required.items())):
        return ["Give one exact Budget record line for each changed exception and raised limit."]
    return []


def approval_line(records):
    ordered = sorted(records.values(), key=lambda row: row["what"])
    digest = hashlib.sha256(json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return "Budget approval: " + digest


def approval_date(repository, number, head, records):
    # Applying the label after the actor's review starts Checks with both pieces of evidence.
    owner, repo = repository.split("/")
    query = """
    query($owner:String!, $repo:String!, $number:Int!){
      repository(owner:$owner,name:$repo){pullRequest(number:$number){
        author{login}
        headRefOid
        timelineItems(last:100,itemTypes:[LABELED_EVENT]){
          nodes{... on LabeledEvent{createdAt actor{login} label{name}}}
        }
        reviews(last:100,states:[APPROVED]){
          nodes{author{login} body commit{oid} submittedAt}
        }
      }}
    }
    """
    payload = json.dumps({"query": query, "variables": {"owner": owner, "repo": repo, "number": number}})
    response = json.loads(subprocess.run(["gh", "api", "graphql", "--input", "-"], check=True, input=payload,
                                         capture_output=True, text=True, timeout=20).stdout)
    if response.get("errors"):
        raise ValueError("The budget label approval timeline is unavailable")
    pr = response["data"]["repository"]["pullRequest"]
    if pr["headRefOid"] != head:
        raise ValueError("This PR head has changed. Check the new head.")
    events = [row for row in pr["timelineItems"]["nodes"] if row["label"]["name"] == INCREASE_LABEL]
    label = max(events, key=lambda row: instant(row["createdAt"]), default=None)
    line = approval_line(records)
    if label is not None and label["actor"] and label["actor"] != pr["author"]:
        labeled_at = instant(label["createdAt"])
        for review in pr["reviews"]["nodes"]:
            if (review["author"] == label["actor"] and review["commit"] == {"oid": head}
                    and review["body"].strip() == line and instant(review["submittedAt"]) <= labeled_at):
                return labeled_at.date()
    raise ValueError(f"A budget increase needs an approval on the current head with {line}, "
                     f"then the same reviewer must apply {INCREASE_LABEL}")


def changed_budget_scopes(base, head, old, new, today):
    additions = {row["what"]: row for row in added_exceptions(old["budget_increases"], new["budget_increases"])}
    settings = ({key: value for key, value in item.items() if key != "budget_increases"} for item in (old, new))
    required = {f"{SETTINGS}:{'/'.join(key)}": value for key, value in raised_limits(*settings)}
    before, after = (git_file(revision, TEST_BUDGETS) for revision in (base, head))
    if before != after and after is not None:
        if before is None:
            # The protected verdict qualifies this seed against all first-attempt receipts.
            if not allow_budget_change(None, after, today):
                raise ValueError("Initial test budget must use the protected layer limits and selectors and measured seed caps")
            return additions, required
        current, slow = parse(after, today)
        previous, prior_slow = parse(before, today)
        old_layers = {layer["name"]: layer for layer in previous["layers"]}
        for layer in current["layers"]:
            for key in ("cap_seconds", "timeout_seconds"):
                if layer[key] > old_layers.get(layer["name"], {}).get(key, 0):
                    required[f"test-layer/{layer['name']}/{key}"] = layer[key]
        for node, case in slow.items():
            previous_case = prior_slow.get(node)
            if previous_case is None or case.cap > previous_case.cap or case.expires > previous_case.expires:
                scope = "test-budget/" + node
                required[scope] = case.cap
                if scope in additions and additions[scope]["expires"] != case.expires:
                    raise ValueError("A test budget and its reviewed record must have the same expiry")
    return additions, required


def active_records(rows, approvals, today, reuse=False):
    problems = []
    for row in rows:
        scope = row["what"]
        if reuse and scope == PR_PEAK_SCOPE:
            problems.append("Retire the PR concurrency exception when shared result reuse is enabled.")
        elif scope not in approvals or expiry_problem(row["expires"], approvals[scope], today):
            problems.append("A CI budget increase lacks a current approval within its expiry window.")
    return problems


def check_increase(base, head, event_path, today):
    if git_file(base, SETTINGS) is None and git_file(head, SETTINGS) is None:
        if git_file(base, TEST_BUDGETS) != git_file(head, TEST_BUDGETS):
            raise ValueError("Test budget changes require the protected CI settings")
        print("This branch predates the CI budget settings.")
        return 0
    old, new = settings_at(base), settings_at(head)
    additions, required = changed_budget_scopes(base, head, old, new, today)
    rows = new["budget_increases"]
    unchanged = [row for row in rows if row["what"] not in additions]
    approvals = record_approvals(base, unchanged)
    problems = []
    if additions or required:
        event = json.loads(event_path.read_text(encoding="utf-8"))
        repository, number = os.environ["GITHUB_REPOSITORY"], int(event["number"])
        pr, = gh(f"repos/{repository}/pulls/{number}", "{head: .head.sha, labels, body}")
        if pr["head"] != event["pull_request"]["head"]["sha"]:
            raise ValueError("This PR head has changed. Check the new head.")
        problems = exception_problems(pr, additions, required)
        if not problems:
            approved = approval_date(repository, number, pr["head"], additions)
            approvals.update(dict.fromkeys(additions, approved))
    reuse = bool(REUSE_WORKFLOW.search(git_file(head, WORKFLOW) or b""))
    problems += active_records(rows, approvals, today, reuse)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print("CI budget settings and reviewed increases verified.")
    return 0


def gh(path, jq):
    """Read one GitHub page."""
    result = subprocess.run(["gh", "api", "--method", "GET", path, "--jq", jq],
                            capture_output=True, text=True, timeout=30, check=True)
    return [json.loads(line) for line in result.stdout.splitlines()]


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    check = modes.add_parser("gate")
    check.add_argument("--base", required=True)
    check.add_argument("--head", required=True)
    check.add_argument("--event", required=True, type=Path)
    args = parser.parse_args(argv)
    return check_increase(args.base, args.head, args.event, datetime.now(timezone.utc).date())


if __name__ == "__main__":
    sys.exit(main())
