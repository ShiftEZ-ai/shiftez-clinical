"""Verify independent review evidence for a commit using protected policy."""

import argparse
from datetime import datetime
from functools import partial
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from working_policy import PR_FENCE, PR_FENCE_END, commit, paths, review_required, unique


VERDICT_LINE = re.compile(r"VERDICT:[ \t]+(GO|NO_GO)[ \t]+([0-9a-f]{40})[ \t]*")
DEFAULT_REVIEWERS = Path(__file__).resolve().parents[1] / "review-verdict-reviewers.json"
WORKFLOW_PATH = ".github/workflows"


def valid_numeric_id(value):
    return type(value) is int and value > 0


def validate_paths(changed_paths):
    if not isinstance(changed_paths, (list, tuple)) or any(
        not isinstance(path, str)
        or "\0" in path
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        for path in changed_paths
    ):
        raise ValueError("Changed paths must be a list of repository-relative filenames")


def changed_paths_for_range(base_sha, head_sha, cwd=None):
    commit(base_sha)
    commit(head_sha)
    # Report both sides of a rename so moving a critical path still requires review.
    output = subprocess.check_output(
        [
            "git", "--no-replace-objects", "diff", "--name-only", "-z", "--no-renames", "--no-relative",
            "--ignore-submodules=none", "--end-of-options", base_sha, head_sha, "--",
        ],
        cwd=cwd,
        stderr=subprocess.DEVNULL,
    )
    changed_paths = [path.decode("utf-8") for path in paths(output)]
    validate_paths(changed_paths)
    return changed_paths


def blob_entries_for_paths(sha, target_paths, *, cwd=None):
    """Read the exact tree entries without consulting the working tree."""
    commit(sha)
    validate_paths(target_paths)
    try:
        resolved = subprocess.check_output(
            ["git", "--no-replace-objects", "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
        ).decode("ascii").strip()
        if resolved != sha:
            raise ValueError(f"{sha} is not a commit object")
        if not target_paths:
            return {}
        output = subprocess.check_output(
            [
                "git", "--no-replace-objects", "--literal-pathspecs", "ls-tree", "--full-tree", "-z",
                "--end-of-options", sha, "--", *target_paths,
            ],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Git could not read commit or tree {sha}") from error

    entries = dict.fromkeys(target_paths)
    for entry in paths(output):
        metadata, path = entry.decode("utf-8").split("\t", 1)
        mode, object_type, blob_id = metadata.split(" ")
        if path not in entries or entries[path] is not None:
            raise ValueError(f"Unexpected or repeated tree entry {path!r} at {sha}")
        if object_type != "blob":
            raise ValueError(f"Critical path {path!r} at {sha} is {object_type}, not a blob")
        entries[path] = (mode, blob_id)
    return entries


def critical_files_unchanged(reviewed_sha, head_sha, critical_paths, *, cwd=None, blob_reader=None):
    if blob_reader is None:
        blob_reader = partial(blob_entries_for_paths, cwd=cwd)

    before = blob_reader(reviewed_sha, critical_paths)
    after = blob_reader(head_sha, critical_paths)
    drifted = [path for path in critical_paths if before[path] != after[path]]
    return not drifted, drifted


def unfenced_verdict_lines(body):
    if not isinstance(body, str):
        return []
    fence = ""
    lines = []
    for line in body.split("\n"):
        line = line.removesuffix("\r")
        if fence:
            closing = PR_FENCE_END.fullmatch(line)
            if closing and closing[1].startswith(fence):
                fence = ""
        elif opener := PR_FENCE.fullmatch(line):
            fence = opener[1] or opener[2]
        elif line.startswith("VERDICT:"):
            lines.append(line)
    return lines


def parse_verdict_lines(lines):
    if len(lines) == 1 and (match := VERDICT_LINE.fullmatch(lines[0])):
        return match.groups()
    return None


def parse_verdict(body):
    return parse_verdict_lines(unfenced_verdict_lines(body))


def evaluate_review_verdict(
    changed_paths, head_sha, comments, allowed_reviewer_ids, *,
    review_required_fn=review_required, blob_reader=None, cwd=None,
):
    """Evaluate GitHub comments in creation order, using the comment ID to break timestamp ties."""
    try:
        commit(head_sha)
        validate_paths(changed_paths)
        if not isinstance(allowed_reviewer_ids, (dict, set, frozenset)) or not allowed_reviewer_ids or any(
            not valid_numeric_id(account_id) for account_id in allowed_reviewer_ids
        ):
            raise ValueError("Allowed reviewers must have positive integer account IDs")
        if not isinstance(comments, (list, tuple)):
            raise ValueError("Review comments must be a JSON array")
        critical_paths = [path for path in changed_paths if review_required_fn([path])]
        workflow_changed = any(
            path == WORKFLOW_PATH or path.startswith(f"{WORKFLOW_PATH}/") for path in changed_paths
        )
        if not critical_paths and not workflow_changed and not review_required_fn(changed_paths):
            return True, "No critical paths changed; review verdict not required"
    except (OSError, ValueError) as error:
        return False, str(error)

    verdicts = []
    for comment in comments:
        user = comment.get("user") if isinstance(comment, dict) else None
        account_id = user.get("id") if isinstance(user, dict) else None
        if not valid_numeric_id(account_id) or account_id not in allowed_reviewer_ids:
            continue
        lines = unfenced_verdict_lines(comment.get("body"))
        if not lines:
            continue
        verdict = parse_verdict_lines(lines)
        if verdict is None:
            verdict = ("AMBIGUOUS" if len(lines) > 1 else "MALFORMED", None)
        decision, target_sha = verdict
        comment_id = comment.get("id")
        try:
            created_at = datetime.strptime(comment.get("created_at"), "%Y-%m-%dT%H:%M:%SZ")
            if not valid_numeric_id(comment_id):
                raise ValueError("Invalid comment ID")
        except (TypeError, ValueError):
            return False, f"Missing or invalid ordering evidence for review verdict on {head_sha}"
        login = user.get("login")
        reviewer = f"{login!r} (id={account_id})" if isinstance(login, str) and login else f"id={account_id}"
        verdicts.append((created_at, comment_id, decision, target_sha, reviewer))

    if not verdicts:
        return False, f"Missing review verdict for {head_sha} on critical paths {json.dumps(critical_paths)}"
    # A blocking verdict wins if the same comment appears twice with conflicting bodies.
    created_at, comment_id, decision, target_sha, reviewer = max(
        verdicts, key=lambda row: (row[0], row[1], row[2] != "GO")
    )
    source = f"by {reviewer} in comment {comment_id}"
    if decision in {"AMBIGUOUS", "MALFORMED"}:
        return False, f"{decision.capitalize()} review verdict {source} for {head_sha}"
    if decision == "NO_GO":
        return False, f"Review verdict NO_GO {source} for {target_sha} (head {head_sha})"
    if any(row[:2] == (created_at, comment_id) and row[3] != target_sha for row in verdicts):
        return False, f"Conflicting review verdict targets in comment {comment_id} for {head_sha}"
    if target_sha == head_sha:
        return True, f"Review verdict GO {source} for {head_sha}"
    if workflow_changed:
        return False, f"Workflow changes require a GO for exact head {head_sha}; newest GO names {target_sha}"
    if not critical_paths:
        return False, f"Cannot carry forward GO for {target_sha} without identifying the critical paths"

    try:
        unchanged, drifted = critical_files_unchanged(
            target_sha, head_sha, critical_paths, cwd=cwd, blob_reader=blob_reader,
        )
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        return False, f"Cannot carry forward GO for {target_sha} to {head_sha}: {error}"
    if unchanged:
        return True, (
            f"Review verdict GO {source} for {target_sha} carried forward to {head_sha} "
            f"({len(critical_paths)} critical path(s) unchanged)"
        )
    return False, (
        f"Stale review verdict GO for {target_sha}; critical paths changed at {head_sha}: {json.dumps(drifted)}"
    )


def reject_json_constant(_value):
    raise ValueError("Invalid JSON constant in review evidence")


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_json_constant)


def load_reviewers(path=DEFAULT_REVIEWERS):
    try:
        config = read_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"Could not read reviewer configuration: {error}") from error
    if not isinstance(config, dict) or config.keys() != {"schema", "reviewers"}:
        raise ValueError("Reviewer configuration must contain exactly schema and reviewers")
    if type(config["schema"]) is not int or config["schema"] != 1:
        raise ValueError("Reviewer configuration schema must be 1")
    rows = config["reviewers"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Reviewer configuration must contain a nonempty reviewers array")

    reviewers = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != {"id", "login", "role"}:
            raise ValueError(f"Reviewer row {index} must contain exact fields id, login, role")
        account_id = row["id"]
        if not valid_numeric_id(account_id):
            raise ValueError(f"Reviewer row {index} has invalid numeric account id")
        for field in ("login", "role"):
            value = row[field]
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"Reviewer row {index} has invalid {field}")
        if account_id in reviewers:
            raise ValueError(f"Reviewer row {index} duplicates numeric account id {account_id}")
        reviewers[account_id] = row["login"]
    return reviewers


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--base", required=True, help="Base commit SHA")
    parser.add_argument("--head", required=True, help="Head commit SHA")
    parser.add_argument("--comments", type=Path, help="File containing the GitHub comments JSON array")
    parser.add_argument("--reviewers", type=Path, default=DEFAULT_REVIEWERS, help="Trusted reviewers JSON file")
    parser.add_argument(
        "--changed-paths", help="Trusted JSON array of changed paths or a file containing that array"
    )
    parser.add_argument("--repo", type=Path, help="Git repository holding the base, head and reviewed commits")
    args = parser.parse_args(argv)
    try:
        commit(args.base)
        commit(args.head)
        if args.comments is None:
            raise ValueError("A review comments JSON file is required")
        comments = read_json(args.comments.read_text(encoding="utf-8"))
        reviewers = load_reviewers(args.reviewers)
        if args.changed_paths is None:
            changed_paths = changed_paths_for_range(args.base, args.head, cwd=args.repo)
        else:
            evidence = args.changed_paths
            if not evidence.lstrip().startswith("["):
                evidence = Path(evidence).read_text(encoding="utf-8")
            changed_paths = read_json(evidence)
        passed, reason = evaluate_review_verdict(changed_paths, args.head, comments, reviewers, cwd=args.repo)
    except subprocess.CalledProcessError:
        passed, reason = False, "Git could not read the changed paths for the requested commit range"
    except (OSError, ValueError, RecursionError) as error:
        passed, reason = False, str(error)
    print(reason, file=sys.stdout if passed else sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
