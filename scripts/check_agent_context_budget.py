"""Verify the tracked agent context budget or compare two committed revisions."""

import argparse
from collections import deque
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys

BUDGET = "ci/agent-context-budget.json"
INCREASE_LABEL = "context-increase"
IMPORT_DEPTH = 5
FENCED_CODE = re.compile(
    r"^ {0,3}(?:(`{3,})[^`\n]*\n.*?(?:^ {0,3}\1`*[ \t]*\r?$|\Z)"
    r"|(~{3,})[^\n]*\n.*?(?:^ {0,3}\2~*[ \t]*\r?$|\Z))",
    re.MULTILINE | re.DOTALL,
)
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
IMPORT = re.compile(r"(?<!\S)@(?!['\"])((?:\\ |[^\s\\])+)")


def git(*args, cwd=None):
    result = subprocess.run(["git", "--no-replace-objects", *args], cwd=cwd, capture_output=True)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed ({detail})")
    return result.stdout


def inventory(raw):
    """Read file modes from either ls-files --stage or ls-tree."""
    entries = {}
    for entry in filter(None, raw.split(b"\0")):
        metadata, path = entry.split(b"\t", 1)
        entries[os.fsdecode(path)] = metadata.split()[0]
    return entries


def context_sizes(entries, read):
    sizes = {}

    def measure(path):
        if entries[path] not in (b"100644", b"100755"):
            raise ValueError(f"{path!r} must be a regular tracked context file")
        raw = read(path)
        try:
            source = raw.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ValueError(f"{path!r} must contain valid UTF-8") from error
        sizes[path] = len(raw)
        return source

    pending = deque((path, 0) for path in sorted(entries) if posixpath.basename(path) == "CLAUDE.md")
    while pending:
        path, depth = pending.popleft()
        if path in sizes:
            continue
        source = measure(path)
        if depth == IMPORT_DEPTH:
            continue
        prose = INLINE_CODE.sub(" ", FENCED_CODE.sub("\n", source))
        for match in IMPORT.finditer(prose):
            imported = match[1].replace(r"\ ", " ")
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), imported))
            if imported.startswith(("/", "~")) or target in (".", "..") or target.startswith("../"):
                raise ValueError(f"{path!r} imports {imported!r}. Use a repository-relative import")
            if target not in entries:
                raise ValueError(f"{path!r} imports {target!r}, which is missing or untracked")
            pending.append((target, depth + 1))

    for path in sorted(entries.keys() - sizes.keys()):
        if posixpath.basename(path) == "AGENTS.md":
            measure(path)
    return sizes


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"Duplicate JSON key {name!r}")
        result[name] = value
    return result


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                          parse_constant=invalid_constant)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"Cannot read valid JSON from {path}: {error}") from error


def check_budget():
    root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve()

    def working_file(path):
        file = root / path
        if file.resolve() != file or not file.is_file():
            raise ValueError(f"{path!r} is missing or is not a regular working-tree file")
        return file

    budget = read_json(working_file(BUDGET))
    if not isinstance(budget, dict) or budget.keys() != {"files", "total_bytes"}:
        raise ValueError(f"{BUDGET} must contain a files object and total_bytes")
    files, total = budget["files"], budget["total_bytes"]
    if not isinstance(files, dict):
        raise ValueError(f"{BUDGET} files must map paths to UTF-8 byte counts")
    if type(total) is not int or total < 0:
        raise ValueError(f"{BUDGET} total_bytes must be a nonnegative integer")
    for path, count in files.items():
        if type(count) is not int or count < 0:
            raise ValueError(f"{BUDGET} needs a nonnegative integer byte count for {path!r}")

    entries = inventory(git("ls-files", "--stage", "-z", cwd=root))
    actual = context_sizes(entries, lambda path: working_file(path).read_bytes())
    if missing := sorted(actual.keys() - files.keys()):
        raise ValueError(f"Add the missing context paths to {BUDGET}: {missing}")
    if extra := sorted(files.keys() - actual.keys()):
        raise ValueError(f"Remove the extra context paths from {BUDGET}: {extra}")
    for path, count in sorted(actual.items()):
        if files[path] != count:
            raise ValueError(f"Update {path!r} in {BUDGET} from {files[path]} to {count} UTF-8 bytes")
    actual_total = sum(actual.values())
    if total != actual_total:
        raise ValueError(f"Update total_bytes in {BUDGET} from {total} to {actual_total}")
    print(f"Agent context budget matches {total} UTF-8 bytes.")


def revision_total(ref):
    revision = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    entries = inventory(git("ls-tree", "--full-tree", "-r", "-z", revision))
    sizes = context_sizes(entries, lambda path: git("show", "--no-textconv", f"{revision}:{path}"))
    return sum(sizes.values())


def permits_increase(event_path):
    event = read_json(event_path)
    pull_request = event.get("pull_request") if isinstance(event, dict) else None
    labels = pull_request.get("labels") if isinstance(pull_request, dict) else None
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in labels
    ):
        raise ValueError(f"{event_path} must contain pull_request.labels with a name for each label")
    return any(label["name"] == INCREASE_LABEL for label in labels)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify the working-tree budget (default)")
    parser.add_argument("--base", metavar="REF")
    parser.add_argument("--head", metavar="REF")
    parser.add_argument("--event", type=Path, help="GitHub pull request event JSON")
    args = parser.parse_args(argv)
    compare = any(value is not None for value in (args.base, args.head, args.event))
    if compare and (args.check or not args.base or not args.head):
        parser.error("Use --check or give both --base and --head with an optional --event")

    try:
        if not compare:
            check_budget()
        else:
            allowed = args.event is not None and permits_increase(args.event)
            base, head = revision_total(args.base), revision_total(args.head)
            if head > base and not allowed:
                raise ValueError(f"Agent context grew from {base} to {head} UTF-8 bytes. "
                                 f"Reduce the context size or add the {INCREASE_LABEL} PR label")
            print(f"Agent context changed from {base} to {head} UTF-8 bytes.")
    except (OSError, ValueError) as error:
        print(f"Agent context budget: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
