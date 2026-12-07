"""Exercise the agent context budget against committed and working-tree inputs."""

from codecs import BOM_UTF8
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import affected_tests, check_agent_context_budget

ROOT = Path(__file__).resolve().parents[1]
CHECKER = "scripts/check_agent_context_budget.py"
BUDGET = "ci/agent-context-budget.json"


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test" + "@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", *args],
        cwd=repo, capture_output=True, check=True,
    ).stdout


def commit(repo):
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--no-gpg-sign", "-m", "Update test files")
    return git(repo, "rev-parse", "HEAD").decode().strip()


def checker(repo, *args):
    return subprocess.run([sys.executable, ROOT / CHECKER, *args], cwd=repo, capture_output=True, text=True)


def write_budget(repo, paths):
    files = {path: len((repo / path).read_bytes()) for path in paths}
    (repo / BUDGET).write_text(json.dumps({"files": files, "total_bytes": sum(files.values())}), encoding="utf-8")


@pytest.fixture
def context_repo(tmp_path):
    git(tmp_path, "init", "--quiet")
    (tmp_path / "AGENTS.md").write_bytes("Café\r\n".encode("utf-8"))
    (tmp_path / "CLAUDE.md").write_bytes(b"@AGENTS.md\n")
    (tmp_path / "ci").mkdir()
    write_budget(tmp_path, ("AGENTS.md", "CLAUDE.md"))
    return tmp_path, commit(tmp_path)


def test_live_budget_matches_head():
    budget = json.loads(git(ROOT, "show", f"HEAD:{BUDGET}").decode("utf-8"))
    listing = git(ROOT, "ls-tree", "-r", "--name-only", "-z", "HEAD").decode("utf-8")
    tracked = {path for path in listing.split("\0") if path}
    instruction_paths = {path for path in tracked if Path(path).name in {"AGENTS.md", "CLAUDE.md"}}
    assert instruction_paths <= budget["files"].keys() <= tracked
    for path, expected in budget["files"].items():
        assert len(git(ROOT, "show", f"HEAD:{path}").decode("utf-8").encode("utf-8")) == expected, path
    assert budget["total_bytes"] == sum(budget["files"].values())
    result = checker(ROOT, "--check")
    assert result.returncode == 0, result.stderr


def test_affected_selector_assigns_checker_to_unit_tests(tmp_path):
    target = Path(__file__).relative_to(ROOT).as_posix()
    assert target in affected_tests.test_files(ROOT)
    assert affected_tests.suite(target) == "unit"
    for path in (CHECKER, target):
        copy = tmp_path / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes((ROOT / path).read_bytes())
    assert affected_tests.direct_test_owners([CHECKER], [target], direct_only=True, root=tmp_path) == {target}


def test_context_imports_stop_after_five_hops():
    sources = {"CLAUDE.md": BOM_UTF8 + b"@notes1.md\n"}
    sources.update({f"notes{hop}.md": f"@notes{hop + 1}.md\n".encode() for hop in range(1, 6)})
    sources["notes6.md"] = b"Beyond the import limit\n"
    entries = dict.fromkeys(sources, b"100644")
    assert check_agent_context_budget.context_sizes(entries, sources.__getitem__) == {
        path: len(source) for path, source in sources.items() if path != "notes6.md"
    }


@pytest.mark.parametrize("target", ["../outside.md", "/abs.md", "~/home.md", ".", ".."])
def test_check_rejects_imports_outside_the_repository_or_at_its_root(context_repo, target):
    repo, _ = context_repo
    (repo / "CLAUDE.md").write_text(f"@{target}\n", encoding="utf-8")
    result = checker(repo, "--check")
    assert result.returncode == 1
    assert f"'CLAUDE.md' imports {target!r}. Use a repository-relative import" in result.stderr


def test_context_rejects_nonregular_git_mode_before_reading():
    with pytest.raises(ValueError, match="'AGENTS.md' must be a regular tracked context file"):
        check_agent_context_budget.context_sizes(
            {"AGENTS.md": b"120000"}, lambda _: pytest.fail("Read a non-regular context file")
        )


def test_check_rejects_working_tree_symlink_replacement(context_repo):
    repo, _ = context_repo
    path = repo / "AGENTS.md"
    target = path.rename(repo / "instructions.md")
    path.symlink_to(target.name)
    result = checker(repo, "--check")
    assert result.returncode == 1
    assert "'AGENTS.md' is missing or is not a regular working-tree file" in result.stderr


@pytest.mark.parametrize("args", [
    ("--check", "--base", "HEAD", "--head", "HEAD"),
    ("--base", "HEAD"),
    ("--event", "event.json"),
])
def test_cli_rejects_incompatible_or_incomplete_flags(tmp_path, args):
    result = checker(tmp_path, *args)
    assert result.returncode == 2
    assert "Use --check or give both --base and --head with an optional --event" in result.stderr


def test_check_counts_nested_relative_imports_and_deduplicates_paths(context_repo):
    repo, _ = context_repo
    import_filename = "CLAUDE.md"
    (repo / "nested").mkdir()
    (repo / "nested/AGENTS.md").write_bytes(b"Extra instructions\n")
    (repo / "nested" / import_filename).write_bytes(
        b"Use @../AGENTS.md and @./AGENTS.md\n"
        b"`@inline-example.md`\n```md\n"
        b"@fenced-example.md\n````\n"
        b'Quoted @"quoted-example.md"\n'
        b"@Guide\\ Notes.md\n"
    )
    (repo / "nested/Guide Notes.md").write_bytes(b"@more.md\n")
    (repo / "nested/more.md").write_text(f"@{import_filename}\n", encoding="utf-8", newline="\n")
    paths = ("AGENTS.md", import_filename, "nested/AGENTS.md", f"nested/{import_filename}",
             "nested/Guide Notes.md", "nested/more.md")
    result = checker(repo)
    assert result.returncode == 0, result.stderr
    git(repo, "add", "nested")

    result = checker(repo)
    assert result.returncode == 1
    for path in paths[2:]:
        assert path in result.stderr

    write_budget(repo, paths)
    result = checker(repo, "--check")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("issue", ["missing", "wrong size", "wrong total", "extra", "missing import", "invalid UTF-8"])
def test_check_reports_path_and_count_mismatches(context_repo, issue):
    repo, _ = context_repo
    path = repo / BUDGET
    budget = json.loads(path.read_text(encoding="utf-8"))
    if issue == "missing":
        (repo / "AGENTS.md").unlink()
        message = "'AGENTS.md' is missing"
    elif issue == "wrong size":
        budget["files"]["AGENTS.md"] = 6
        message = "'AGENTS.md' in ci/agent-context-budget.json from 6 to 7 UTF-8 bytes"
    elif issue == "wrong total":
        budget["total_bytes"] -= 1
        message = "total_bytes in ci/agent-context-budget.json from 17 to 18"
    elif issue == "extra":
        budget["files"]["extra.md"] = 0
        message = "extra context paths"
    elif issue == "missing import":
        (repo / "CLAUDE.md").write_bytes(b"@untracked.md\n")
        (repo / "untracked.md").touch()
        message = "'CLAUDE.md' imports 'untracked.md', which is missing or untracked"
    else:
        (repo / "AGENTS.md").write_bytes(b"\xff")
        message = "'AGENTS.md' must contain valid UTF-8"
    path.write_text(json.dumps(budget), encoding="utf-8")
    result = checker(repo)
    assert result.returncode == 1
    assert message in result.stderr
    if issue == "extra":
        assert "extra.md" in result.stderr


@pytest.mark.parametrize("content", [
    None, b"{", b"\xff", b"[]", b'{"files": [], "total_bytes": 0}',
    b'{"files": {"AGENTS.md": true}, "total_bytes": 1}',
    b'{"files": {"AGENTS.md": -1}, "total_bytes": 0}',
    b'{"files": {}, "total_bytes": 1.5}',
    b'{"files": {}, "total_bytes": 0, "total_bytes": 1}',
])
def test_check_fails_closed_on_missing_or_invalid_budget(context_repo, content):
    repo, _ = context_repo
    path = repo / BUDGET
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)
    result = checker(repo, "--check")
    assert result.returncode == 1
    assert BUDGET in result.stderr


@pytest.mark.parametrize(("instructions", "head_total"), [(b"123456\n", 18), (b"Short\n", 17)])
def test_comparison_accepts_equal_or_smaller_commits_from_git_blobs(context_repo, instructions, head_total):
    repo, base = context_repo
    (repo / "AGENTS.md").write_bytes(instructions)
    head = commit(repo)
    working_file = repo / "AGENTS.md"
    working_file.write_bytes(b"Uncommitted context edit\n")
    result = checker(repo, "--base", base, "--head", head)
    assert result.returncode == 0, result.stderr
    assert f"from 18 to {head_total} UTF-8 bytes" in result.stdout
    assert working_file.read_bytes() == b"Uncommitted context edit\n"


@pytest.mark.parametrize(("labels", "status"), [
    (None, 1), ([], 1), ([{"name": "Context-increase"}], 1),
    ([{"name": "context-increase "}], 1), ([{"name": "context-increase"}], 0),
])
def test_growth_requires_the_exact_pr_label(context_repo, labels, status):
    repo, base = context_repo
    (repo / "more.md").write_bytes(b"Extra context\n")
    (repo / "CLAUDE.md").write_bytes(b"@AGENTS.md\n" b"@more.md\n")
    head = commit(repo)
    args = ["--base", base, "--head", head]
    if labels is not None:
        event = repo / "event.json"
        event.write_text(json.dumps({"pull_request": {"labels": labels}}), encoding="utf-8")
        args.extend(["--event", event])
    result = checker(repo, *args)
    assert result.returncode == status, result.stderr
    if status:
        assert "grew from 18 to 41 UTF-8 bytes" in result.stderr
        assert "context-increase" in result.stderr


@pytest.mark.parametrize("content", [
    None, b"{", b"\xff", b"{}", b'{"labels": [{"name": "context-increase"}]}',
    b'{"pull_request": {"labels": [{}, {"name": "context-increase"}]}}',
    b'{"pull_request": {"labels": [{"name": "other", "name": "context-increase"}]}}',
])
def test_supplied_event_must_be_readable_and_valid_even_without_growth(context_repo, content):
    repo, base = context_repo
    event = repo / "event.json"
    if content is not None:
        event.write_bytes(content)
    result = checker(repo, "--base", base, "--head", base, "--event", event)
    assert result.returncode == 1
    assert event.name in result.stderr


@pytest.mark.parametrize("side", ["base", "head"])
def test_comparison_fails_closed_if_a_ref_cannot_be_read(context_repo, side):
    repo, base = context_repo
    refs = {"base": base, "head": base, side: "missing-ref"}
    result = checker(repo, "--base", refs["base"], "--head", refs["head"])
    assert result.returncode == 1
    assert "missing-ref" in result.stderr
