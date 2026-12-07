"""Verify independent review evidence for a commit using protected policy."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from working_policy import PR_FENCE, PR_FENCE_END, commit, paths, review_required, unique


VERDICT_LINE = re.compile(r"VERDICT:[ \t]+(GO|NO_GO)[ \t]+([0-9a-f]{40})[ \t]*")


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
            "git", "diff", "--name-only", "-z", "--no-renames", "--no-relative",
            "--ignore-submodules=none", "--end-of-options", base_sha, head_sha, "--",
        ],
        cwd=cwd,
        stderr=subprocess.DEVNULL,
    )
    changed_paths = [path.decode("utf-8") for path in paths(output)]
    validate_paths(changed_paths)
    return changed_paths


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
    changed_paths, head_sha, comments, allowed_logins, *, review_required_fn=review_required
):
    """Evaluate GitHub comments in creation order, using the comment ID to break timestamp ties."""
    try:
        commit(head_sha)
        validate_paths(changed_paths)
        if not isinstance(allowed_logins, (set, frozenset)) or not allowed_logins or any(
            not isinstance(login, str) or not login or login != login.strip() for login in allowed_logins
        ):
            raise ValueError("Allowed reviewer logins must be a nonempty set of names without surrounding whitespace")
        if not isinstance(comments, (list, tuple)):
            raise ValueError("Review comments must be a JSON array")
        if not review_required_fn(changed_paths):
            return True, "No critical paths changed; review verdict not required"
    except (OSError, ValueError) as error:
        return False, str(error)

    allowed_logins = {login.lower() for login in allowed_logins}
    verdicts = []
    for comment in comments:
        user = comment.get("user") if isinstance(comment, dict) else None
        login = user.get("login") if isinstance(user, dict) else None
        if not isinstance(login, str) or login.lower() not in allowed_logins:
            continue
        lines = unfenced_verdict_lines(comment.get("body"))
        verdict = parse_verdict_lines(lines)
        if verdict and verdict[1] == head_sha:
            decision = verdict[0]
        elif len(lines) > 1 and any(head_sha in line for line in lines):
            decision = "AMBIGUOUS"
        else:
            continue
        comment_id = comment.get("id")
        try:
            created_at = datetime.strptime(comment.get("created_at"), "%Y-%m-%dT%H:%M:%SZ")
            if type(comment_id) is not int or comment_id < 1:
                raise ValueError("Invalid comment ID")
        except (TypeError, ValueError):
            return False, f"Missing or invalid ordering evidence for review verdict on {head_sha}"
        verdicts.append((created_at, comment_id, decision, login))

    if not verdicts:
        critical_paths = [path for path in changed_paths if review_required_fn([path])]
        return False, f"Missing review verdict for {head_sha} on critical paths {json.dumps(critical_paths)}"
    # A blocking verdict wins if the same comment appears twice with conflicting bodies.
    _, comment_id, decision, login = max(verdicts, key=lambda row: (row[0], row[1], row[2] != "GO"))
    if decision == "AMBIGUOUS":
        return False, f"Ambiguous review verdict by {login!r} in comment {comment_id} for {head_sha}"
    return decision == "GO", f"Review verdict {decision} by {login!r} in comment {comment_id} for {head_sha}"


def reject_json_constant(_value):
    raise ValueError("Invalid JSON constant in review evidence")


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_json_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--base", required=True, help="Base commit SHA")
    parser.add_argument("--head", required=True, help="Head commit SHA")
    parser.add_argument("--comments", type=Path, help="File containing the GitHub comments JSON array")
    parser.add_argument("--allowed-login", action="append", default=[], help="Allowed reviewer login (repeatable)")
    parser.add_argument(
        "--changed-paths", help="Trusted JSON array of changed paths or a file containing that array"
    )
    args = parser.parse_args(argv)
    try:
        commit(args.base)
        commit(args.head)
        if args.comments is None:
            raise ValueError("A review comments JSON file is required")
        comments = read_json(args.comments.read_text(encoding="utf-8"))
        if args.changed_paths is None:
            changed_paths = changed_paths_for_range(args.base, args.head)
        else:
            evidence = args.changed_paths
            if not evidence.lstrip().startswith("["):
                evidence = Path(evidence).read_text(encoding="utf-8")
            changed_paths = read_json(evidence)
        passed, reason = evaluate_review_verdict(changed_paths, args.head, comments, set(args.allowed_login))
    except subprocess.CalledProcessError:
        passed, reason = False, "Git could not read the changed paths for the requested commit range"
    except (OSError, ValueError, RecursionError) as error:
        passed, reason = False, str(error)
    print(reason, file=sys.stdout if passed else sys.stderr)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
