"""Review verdict coverage using synthetic repository paths and comments."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import affected_tests


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ".github/scripts/review_verdict.py"
spec = importlib.util.spec_from_file_location("review_verdict", ROOT / SCRIPT)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)

BASE = "b" * 40
HEAD = "a" * 40
REVIEWER = "release-reviewer[bot]"
CRITICAL = "packages/domain/coverage.py"
ORDINARY = "apps/web/src/branding.ts"


@pytest.mark.parametrize("path", [
    # Data loss
    "migrations/versions/new.py", "packages/contracts/audit.py", "apps/api/services/audit_log.py",
    "apps/worker/main.py", "scripts/backup_job.py", "scripts/restore_drill.py",
    # Exposure
    "apps/api/auth.py", "apps/api/services/calendar_feeds.py", "apps/api/services/notifications.py",
    "apps/api/services/feedback.py", "apps/api/services/github_integrations.py", "apps/api/services/person_record.py",
    "apps/web/src/schedule_export.ts", "requirements/build.lock", "requirements/new.txt", "package-lock.json",
    # Approval separation
    "apps/api/services/independence.py", "apps/api/services/reviews.py",
    # Clinical safety
    CRITICAL, "packages/domain/solver/constraints.py", "packages/contracts/rule_catalogue.py",
    "packages/contracts/schemas.py", "apps/web/src/conditions.ts",
    # Merge gates
    SCRIPT, ".githooks/pre-push", "scripts/privacy_check.py", "scripts/scan_public_image.py",
    "tests/conftest.py", "DESIGN.md",
    # Production
    "infra/Dockerfile", ".dockerignore", "apps/api/settings.py",
])
def test_critical_paths_require_review(path):
    assert verifier.review_required([path]), path


def test_ordinary_paths_do_not_require_review():
    assert not verifier.review_required([ORDINARY, "apps/web/src/brand.ts", "tests/test_example.py"])


@pytest.mark.parametrize(("body", "decision"), [
    (f"VERDICT: GO {HEAD}", "GO"),
    (f"VERDICT: NO_GO {HEAD}", "NO_GO"),
    (f"Review complete.\r\n\r\nVERDICT:\tGO {HEAD} \r\n", "GO"),
    (f"   ```text\r\nVERDICT: GO {HEAD}\r\n   ````\t\r\nVERDICT: NO_GO {HEAD}", "NO_GO"),
])
def test_parse_verdict(body, decision):
    assert verifier.parse_verdict(body) == (decision, HEAD)


@pytest.mark.parametrize("body", [
    None,
    f"verdict: GO {HEAD}",
    f"VERDICT: GO {HEAD[:-1]}",
    f"VERDICT: GO {HEAD.upper()}",
    f"VERDICT: GO {HEAD} approved",
    f" VERDICT: GO {HEAD}",
    f"Review complete.\vVERDICT: GO {HEAD}",
    f"VERDICT:\vGO {HEAD}",
    f"VERDICT: GO\f{HEAD}",
    f"VERDICT: GO\r{HEAD}",
    f"VERDICT:\u2028GO {HEAD}",
    f"VERDICT: GO {HEAD}\r\r",
    f"VERDICT: GO\n{HEAD}",
    f"VERDICT: GO {HEAD}\nVERDICT: NO_GO {HEAD}",
    f"VERDICT: GO {HEAD}\nVERDICT: GO {HEAD}",
])
def test_parse_rejects_nonstandalone_or_ambiguous_verdicts(body):
    assert verifier.parse_verdict(body) is None


def comment(decision="GO", *, sha=HEAD, login=REVIEWER, comment_id=1, second=1):
    return {
        "body": f"VERDICT: {decision} {sha}",
        "user": {"login": login},
        "id": comment_id,
        "created_at": f"2026-01-01T00:00:{second:02d}Z",
    }


@pytest.mark.parametrize(("opening", "closing"), [
    ("```text", "```"),
    ("   ~~~~text", "   ~~~~~"),
    ("```", ""),
])
def test_fenced_go_cannot_approve(opening, closing):
    body = f"{opening}\n{comment()['body']}\n{closing}"
    assert verifier.parse_verdict(body) is None
    comments = [{**comment(), "body": body}]
    assert not verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER})[0]


@pytest.mark.parametrize("closing", ["```", "~~~~", "    ````", "````text"])
def test_invalid_closing_fence_does_not_expose_verdict(closing):
    assert verifier.parse_verdict(f"````text\n{closing}\nVERDICT: GO {HEAD}") is None


def test_unfenced_no_go_overrides_approval_when_comment_quotes_go():
    quoted = {**comment("NO_GO", comment_id=2, second=2),
              "body": f"~~~text\nVERDICT: GO {HEAD}\n~~~\nVERDICT: NO_GO {HEAD}"}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), quoted], {REVIEWER})
    assert not passed
    assert "NO_GO" in reason and "comment 2" in reason


@pytest.mark.parametrize("body", [
    f"VERDICT: GO {HEAD}\nVERDICT: NO_GO {HEAD}",
    f"VERDICT: NO_GO {HEAD} needs a fix\nVERDICT: GO {BASE}",
])
def test_newer_ambiguous_comment_for_head_blocks_an_older_go(body):
    ambiguous = {**comment(comment_id=2, second=2), "body": body}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), ambiguous], {REVIEWER})
    assert not passed
    assert "Ambiguous" in reason and "comment 2" in reason and HEAD in reason


def test_newer_unambiguous_verdict_supersedes_ambiguous_comment():
    ambiguous = {**comment(), "body": f"VERDICT: GO {HEAD}\nVERDICT: NO_GO {HEAD}"}
    newer = comment(comment_id=2, second=2)
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [ambiguous, newer], {REVIEWER})[0]


def test_reviewer_login_case_is_ignored_for_approval_and_rejection():
    go = comment(login=REVIEWER.upper())
    no_go = comment("NO_GO", login=REVIEWER, comment_id=2, second=2)
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [go], {REVIEWER.title()})[0]
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [go, no_go], {REVIEWER.upper()})
    assert not passed
    assert "NO_GO" in reason and "comment 2" in reason


def test_noncritical_change_passes_without_a_verdict():
    assert verifier.evaluate_review_verdict([ORDINARY], HEAD, [], {REVIEWER}) == (
        True, "No critical paths changed; review verdict not required"
    )


@pytest.mark.parametrize("comments", [
    [],
    [comment(sha=BASE)],
    [comment(login="ci-bot")],
    [None, {}, {"user": []}, {"user": {"login": []}}, {"user": {"login": REVIEWER}, "body": []}],
])
def test_critical_change_requires_an_allowed_verdict_on_the_current_head(comments):
    passed, reason = verifier.evaluate_review_verdict([ORDINARY, CRITICAL], HEAD, comments, {REVIEWER})
    assert not passed
    assert HEAD in reason and CRITICAL in reason and ORDINARY not in reason


@pytest.mark.parametrize(("earlier", "latest", "passed"), [
    ("GO", "NO_GO", False),
    ("NO_GO", "GO", True),
])
def test_latest_verdict_wins_even_when_comments_are_out_of_order(earlier, latest, passed):
    comments = [
        comment(latest, comment_id=2, second=2),
        comment(earlier),
        comment("NO_GO", comment_id=3, second=3, sha=BASE),
        comment("NO_GO", comment_id=4, second=4, login="ci-bot"),
    ]
    result, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER})
    assert result is passed
    assert latest in reason and REVIEWER in reason and "comment 2" in reason and HEAD in reason


def test_comment_id_breaks_timestamp_ties():
    comments = [comment("NO_GO", comment_id=10), comment(comment_id=2)]
    assert not verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER})[0]


def test_allowed_review_can_approve_critical_change():
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment()], {REVIEWER})
    assert passed
    assert "GO" in reason and REVIEWER in reason and "comment 1" in reason and HEAD in reason


def test_corrupt_ordering_evidence_cannot_hide_a_negative_verdict():
    negative = {**comment("NO_GO", comment_id=2), "created_at": None}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), negative], {REVIEWER})
    assert not passed
    assert "ordering evidence" in reason


@pytest.mark.parametrize(("head", "logins"), [
    ("", {REVIEWER}),
    (HEAD[:-1], {REVIEWER}),
    (HEAD.upper(), {REVIEWER}),
    (HEAD, set()),
    (HEAD, {""}),
    (HEAD, {f" {REVIEWER}"}),
    (HEAD, {f"{REVIEWER}\t"}),
    (HEAD, {123}),
    (HEAD, [REVIEWER]),
])
def test_invalid_head_or_allowlist_fails_before_the_noncritical_shortcut(head, logins):
    assert not verifier.evaluate_review_verdict([ORDINARY], head, [], logins)[0]


def git(repo, *args):
    return subprocess.check_output([
        "git", "-c", "user.name=ci-bot", "-c", "user.email=ci-bot",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        "-c", "diff.renames=true", *args,
    ], cwd=repo).decode("ascii").strip()


@pytest.fixture
def commit_range(tmp_path):
    git(tmp_path, "init", "--quiet", "--template=")
    git(tmp_path, "config", "diff.relative", "true")
    critical = tmp_path / "ci/policy.txt"
    critical.parent.mkdir()
    critical.write_text("Synthetic policy\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "--quiet", "-m", "Add policy")
    base = git(tmp_path, "rev-parse", "HEAD")
    critical.rename(tmp_path / "sample.txt")
    (tmp_path / "tab\tand\nnewline.txt").touch()
    git(tmp_path, "add", "--all")
    git(tmp_path, "commit", "--quiet", "-m", "Move policy")
    return base, git(tmp_path, "rev-parse", "HEAD")


def test_git_diff_preserves_both_rename_paths_and_whitespace(tmp_path, commit_range):
    assert set(verifier.changed_paths_for_range(*commit_range, cwd=tmp_path / "ci")) == {
        "ci/policy.txt", "sample.txt", "tab\tand\nnewline.txt"
    }
    assert verifier.changed_paths_for_range(commit_range[0], commit_range[0], cwd=tmp_path) == []
    with pytest.raises(subprocess.CalledProcessError):
        verifier.changed_paths_for_range(BASE, commit_range[1], cwd=tmp_path)


@pytest.mark.parametrize("output", [b"sample.txt", b"sample.txt\0\0", b"\xff\0", b"./sample.txt\0"])
def test_git_diff_rejects_malformed_path_output(monkeypatch, output):
    monkeypatch.setattr(verifier.subprocess, "check_output", lambda *args, **kwargs: output)
    with pytest.raises(ValueError):
        verifier.changed_paths_for_range(BASE, HEAD)


@pytest.mark.parametrize(("base", "head"), [("", HEAD), (BASE, HEAD[:-1]), (BASE.upper(), HEAD)])
def test_git_diff_refuses_invalid_commit_arguments(base, head):
    with pytest.raises(ValueError, match="Invalid commit identity"):
        verifier.changed_paths_for_range(base, head)


def cli(cwd, *args, base=BASE, head=HEAD):
    return subprocess.run([
        sys.executable, "-I", str(ROOT / SCRIPT), "--base", base, "--head", head,
        "--allowed-login", "ci-bot", "--allowed-login", REVIEWER, *args,
    ], cwd=cwd, capture_output=True, text=True, check=False)


def test_cli_checks_real_git_diff(tmp_path, commit_range):
    base, head = commit_range
    comments = tmp_path / "comments.json"
    comments.write_text("[]", encoding="utf-8")
    refused = cli(tmp_path, "--comments", str(comments), base=base, head=head)
    assert refused.returncode == 1 and "ci/policy.txt" in refused.stderr
    comments.write_text(json.dumps([comment(sha=head)]), encoding="utf-8")
    allowed = cli(tmp_path, "--comments", str(comments), base=base, head=head)
    assert allowed.returncode == 0, allowed.stderr
    assert head in allowed.stdout and "comment 1" in allowed.stdout
    unreadable = cli(tmp_path, "--comments", str(comments), base=base)
    assert unreadable.returncode == 1 and "Git could not read" in unreadable.stderr


@pytest.mark.parametrize("raw", [None, "[", "{}", "[NaN]", '[{"user":{},"user":{}}]'])
def test_cli_refuses_missing_or_malformed_comments_even_for_ordinary_paths(tmp_path, raw):
    comments = tmp_path / "comments.json"
    if raw is not None:
        comments.write_text(raw, encoding="utf-8")
    result = cli(tmp_path, "--comments", str(comments), "--changed-paths", json.dumps([ORDINARY]))
    assert result.returncode == 1, result.stdout
    assert result.stderr


def test_cli_refuses_missing_comments_argument(tmp_path):
    result = cli(tmp_path, "--changed-paths", "[]")
    assert result.returncode == 1 and "comments JSON file is required" in result.stderr


@pytest.mark.parametrize("from_file", [False, True])
def test_cli_accepts_trusted_offline_paths(tmp_path, from_file):
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([comment()]), encoding="utf-8")
    evidence = json.dumps([CRITICAL])
    if from_file:
        evidence_file = tmp_path / "paths.json"
        evidence_file.write_text(evidence, encoding="utf-8")
        evidence = str(evidence_file)
    result = cli(tmp_path, "--comments", str(comments), "--changed-paths", evidence)
    assert result.returncode == 0, result.stderr
    assert HEAD in result.stdout


@pytest.mark.parametrize("path", ["./ci/policy.txt", "ci\\policy.txt"])
def test_cli_rejects_invalid_offline_paths(tmp_path, path):
    comments = tmp_path / "comments.json"
    comments.write_text("[]", encoding="utf-8")
    result = cli(tmp_path, "--comments", str(comments), "--changed-paths", json.dumps([path]))
    assert result.returncode == 1 and "repository-relative filenames" in result.stderr


def test_affected_selector_assigns_review_verdict_tests():
    selected, _ = affected_tests.pr_select([SCRIPT])
    assert "tests/test_review_verdict.py" in selected["unit"]
