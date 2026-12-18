"""Review verdict coverage using synthetic repository paths and comments."""

from email.message import Message
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts import affected_tests


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ".github/scripts/review_verdict.py"
spec = importlib.util.spec_from_file_location("review_verdict", ROOT / SCRIPT)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)

BASE = "b" * 40
HEAD = "a" * 40
REVIEWER_ID = 357328695
REVIEWER = "neutral-release-publisher[bot]"
CRITICAL = "packages/domain/coverage.py"
ORDINARY = "apps/web/src/branding.ts"
POLICY = "ci/policy.txt"
WORKFLOW = ".github/workflows/checks.yml"


@pytest.mark.parametrize("path", [
    # Data loss
    "migrations/versions/new.py", "packages/contracts/audit.py", "apps/api/services/audit_log.py",
    "apps/worker/main.py", "scripts/backup_job.py", "scripts/restore_drill.py",
    # Exposure
    "apps/api/auth.py", "apps/api/services/calendar_feeds.py", "apps/api/services/notifications.py",
    "apps/api/services/feedback.py", "apps/api/services/github_integrations.py", "apps/api/services/person_record.py",
    "apps/web/src/schedule_export.ts", "packages/contracts/tenancy.py", "apps/api/data_crypto.py",
    # Approval separation
    "apps/api/services/independence.py", "apps/api/services/reviews.py", "apps/api/services/review_inputs.py",
    "apps/api/services/notification_audience.py",
    # Clinical safety
    CRITICAL, "packages/domain/solver/constraints.py", "packages/contracts/rule_catalogue.py",
    "packages/contracts/schemas.py", "apps/web/src/conditions.ts",
    # Merge gates
    SCRIPT, WORKFLOW, ".github/review-verdict-reviewers.json", ".githooks/pre-push",
    "scripts/privacy_check.py", "scripts/scan_public_image.py",
    "tests/conftest.py", "AGENTS.md", "DELIVERY.md", ".github/CODEOWNERS", ".github/actions/check/action.yml",
    ".github/ci-settings.json", ".github/privacy-identities.json", "ci/removed-tests.json",
    "scripts/check_agent_context_budget.py", "tests/public_denylist.json", "tests/test_public_denylist.py",
    "requirements/ci-runtimes.json", "requirements/ci-toolchain.lock.json", "infra/ci-toolchain.Dockerfile",
    "requirements/policy.lock", "requirements/hosted-lint.lock",
    # Production
    "infra/Dockerfile", "infra/compose.yml", "infra/database-roles.sql", ".dockerignore", "apps/api/settings.py",
])
def test_critical_paths_require_review(path):
    assert verifier.review_required([path]), path
    passed, reason = verifier.evaluate_review_verdict([ORDINARY, path], HEAD, [], {REVIEWER_ID})
    assert not passed and path in reason


def test_ordinary_paths_do_not_require_review():
    assert not verifier.review_required([ORDINARY, "apps/web/src/brand.ts", "tests/test_example.py"])


@pytest.mark.parametrize("path", [
    "DESIGN.md", "CLAUDE.md", "SECURITY.md", "NOTES.md", "docs/guide.md", ".github/pull_request_template.md",
    ".github/release.yml", ".github/ISSUE_TEMPLATE/task.yml", ".github/dependabot.yml",
    "requirements/build.lock", "requirements/test.lock", "requirements/postgres.lock",
    "requirements/runtime.lock", "requirements/audit-tool.lock", "requirements/uv-tool.lock",
    "requirements/new.txt", "package-lock.json", "scripts/install_browser.py",
])
def test_noncritical_paths_pass_without_review(path):
    paths = [ORDINARY, "apps/web/src/brand.ts", "tests/test_example.py", path]
    assert not verifier.review_required(paths)
    assert verifier.evaluate_review_verdict(paths, HEAD, [], {REVIEWER_ID})[0]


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


def comment(decision="GO", *, sha=HEAD, login=REVIEWER, user_id=REVIEWER_ID, comment_id=1, second=1):
    return {
        "body": f"VERDICT: {decision} {sha}",
        "user": {"id": user_id, "login": login},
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
    assert not verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})[0]


@pytest.mark.parametrize("closing", ["```", "~~~~", "    ````", "````text"])
def test_invalid_closing_fence_does_not_expose_verdict(closing):
    assert verifier.parse_verdict(f"````text\n{closing}\nVERDICT: GO {HEAD}") is None


def test_unfenced_no_go_overrides_approval_when_comment_quotes_go():
    quoted = {**comment("NO_GO", comment_id=2, second=2),
              "body": f"~~~text\nVERDICT: GO {HEAD}\n~~~\nVERDICT: NO_GO {HEAD}"}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), quoted], {REVIEWER_ID})
    assert not passed
    assert "NO_GO" in reason and "comment 2" in reason


@pytest.mark.parametrize("body", [
    f"VERDICT: GO {HEAD}\nVERDICT: NO_GO {HEAD}",
    f"VERDICT: NO_GO {HEAD} needs a fix\nVERDICT: GO {BASE}",
    f"VERDICT: NO_GO {BASE} needs a fix\nVERDICT: GO {BASE}",
])
def test_newer_ambiguous_comment_for_head_blocks_an_older_go(body):
    ambiguous = {**comment(comment_id=2, second=2), "body": body}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), ambiguous], {REVIEWER_ID})
    assert not passed
    assert "Ambiguous" in reason and "comment 2" in reason and HEAD in reason


def test_newer_unambiguous_verdict_supersedes_ambiguous_comment():
    ambiguous = {**comment(), "body": f"VERDICT: GO {HEAD}\nVERDICT: NO_GO {HEAD}"}
    newer = comment(comment_id=2, second=2)
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [ambiguous, newer], {REVIEWER_ID})[0]


def test_reviewer_login_case_is_ignored_for_approval_and_rejection():
    go = comment(login=REVIEWER.upper())
    no_go = comment("NO_GO", comment_id=2, second=2)
    reviewers = {REVIEWER_ID: REVIEWER.title()}
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [go], reviewers)[0]
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [go, no_go], reviewers)
    assert not passed
    assert "NO_GO" in reason and "comment 2" in reason


def test_reviewer_is_matched_by_numeric_account_id():
    renamed = comment(login="renamed-reviewer[bot]")
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [renamed], {REVIEWER_ID: REVIEWER})[0]
    del renamed["user"]["login"]
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, [renamed], frozenset({REVIEWER_ID}))[0]


@pytest.mark.parametrize("user", [
    {"login": REVIEWER},
    {"id": 999999, "login": REVIEWER},
    {"id": True, "login": REVIEWER},
    {"id": str(REVIEWER_ID), "login": REVIEWER},
    {"id": float(REVIEWER_ID), "login": REVIEWER},
])
def test_matching_login_cannot_substitute_for_a_numeric_account_id(user):
    assert not verifier.evaluate_review_verdict([CRITICAL], HEAD, [{**comment(), "user": user}], {REVIEWER_ID})[0]


@pytest.mark.parametrize("body", [f"VERDICT: GO {HEAD[:-1]}", f"VERDICT: APPROVE {BASE}"])
def test_malformed_unfenced_verdict_blocks_earlier_go_until_superseded(body):
    malformed = {**comment(comment_id=2, second=2), "body": body}
    comments = [comment(), malformed]
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})
    assert not passed
    assert "Malformed" in reason and "comment 2" in reason and HEAD in reason
    comments.append(comment(comment_id=3, second=3))
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})[0]


def test_noncritical_change_passes_without_a_verdict():
    assert verifier.evaluate_review_verdict([ORDINARY], HEAD, [], {REVIEWER_ID}) == (
        True, "No critical paths changed; review verdict not required"
    )


@pytest.mark.parametrize("comments", [
    [],
    [comment(sha=BASE)],
    [comment(user_id=42, login="ci-bot")],
    [None, {}, {"user": []}, {"user": {"id": []}}, {"user": {"id": REVIEWER_ID}, "body": []}],
])
def test_critical_change_requires_an_allowed_verdict_on_the_current_head(comments):
    def different_blobs(sha, paths):
        return {path: ("100644", sha) for path in paths}

    passed, reason = verifier.evaluate_review_verdict(
        [ORDINARY, CRITICAL], HEAD, comments, {REVIEWER_ID}, blob_reader=different_blobs,
    )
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
        comment("NO_GO", comment_id=3, second=0, sha=BASE),
        comment("NO_GO", comment_id=4, second=4, user_id=42),
    ]
    result, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})
    assert result is passed
    assert latest in reason and REVIEWER in reason and "comment 2" in reason and HEAD in reason


def test_newer_no_go_on_older_sha_blocks_current_go():
    comments = [comment(), comment("NO_GO", comment_id=2, second=2, sha=BASE)]
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})
    assert not passed
    assert "NO_GO" in reason and "comment 2" in reason and BASE in reason and HEAD in reason


def test_comment_id_breaks_timestamp_ties():
    comments = [comment("NO_GO", comment_id=10), comment(comment_id=2)]
    assert not verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})[0]


@pytest.mark.parametrize(("other", "reason_text"), [
    (comment("NO_GO", sha=BASE), "NO_GO"),
    (comment(sha=BASE), "Conflicting review verdict targets"),
])
def test_conflicting_verdicts_with_same_ordering_evidence_fail_closed(other, reason_text):
    for comments in ([other, comment()], [comment(), other]):
        passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, comments, {REVIEWER_ID})
        assert not passed and reason_text in reason


def test_allowed_review_can_approve_critical_change():
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment()], {REVIEWER_ID})
    assert passed
    assert "GO" in reason and REVIEWER in reason and "comment 1" in reason and HEAD in reason


def test_corrupt_ordering_evidence_cannot_hide_a_negative_verdict():
    negative = {**comment("NO_GO", comment_id=2), "created_at": None}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), negative], {REVIEWER_ID})
    assert not passed
    assert "ordering evidence" in reason


@pytest.mark.parametrize("invalid", [{"created_at": "yesterday"}, {"id": 0}, {"id": True}])
def test_corrupt_ordering_evidence_on_older_sha_blocks_approval(invalid):
    negative = {**comment("NO_GO", sha=BASE, comment_id=2), **invalid}
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, [comment(), negative], {REVIEWER_ID})
    assert not passed
    assert "ordering evidence" in reason


@pytest.mark.parametrize(("head", "logins"), [
    ("", {REVIEWER_ID}),
    (HEAD[:-1], {REVIEWER_ID}),
    (HEAD.upper(), {REVIEWER_ID}),
    (HEAD, set()),
    (HEAD, {""}),
    (HEAD, {f" {REVIEWER}"}),
    (HEAD, {f"{REVIEWER}\t"}),
    (HEAD, {0}),
    (HEAD, [REVIEWER]),
])
def test_invalid_head_or_allowlist_fails_before_the_noncritical_shortcut(head, logins):
    assert not verifier.evaluate_review_verdict([ORDINARY], head, [], logins)[0]


@pytest.mark.parametrize("reviewers", [
    {}, {-1}, {True}, {str(REVIEWER_ID)}, {float(REVIEWER_ID)}, {False: REVIEWER}, [REVIEWER_ID], REVIEWER_ID,
])
def test_invalid_numeric_reviewer_allowlists_fail_before_the_noncritical_shortcut(reviewers):
    assert not verifier.evaluate_review_verdict([ORDINARY], HEAD, [], reviewers)[0]


def test_default_reviewers_configuration_contains_publisher_bot():
    assert verifier.load_reviewers()[REVIEWER_ID] == REVIEWER


def reviewer_row(**overrides):
    return {"id": 42, "login": "review-bot[bot]", "role": "reviewer", **overrides}


@pytest.mark.parametrize(("raw", "message"), [
    (None, "Could not read reviewer configuration"),
    ("[", "Could not read reviewer configuration"),
    ('{"schema":1,"reviewers":[NaN]}', "Invalid JSON constant"),
    ('{"schema":1,"schema":1,"reviewers":[]}', "Duplicate JSON field"),
    ('{"schema":1,"reviewers":[{"id":1,"id":2}]}', "Duplicate JSON field"),
    ("[]", "must contain exactly schema and reviewers"),
    ('{"schema":2,"reviewers":[]}', "schema must be 1"),
    ('{"schema":"1","reviewers":[]}', "schema must be 1"),
    ('{"schema":true,"reviewers":[]}', "schema must be 1"),
    ('{"schema":1.0,"reviewers":[]}', "schema must be 1"),
    ('{"schema":1,"reviewers":[]}', "nonempty reviewers array"),
    ('{"schema":1,"reviewers":{}}', "nonempty reviewers array"),
    ('{"schema":1,"reviewers":[],"extra":0}', "must contain exactly schema and reviewers"),
])
def test_load_reviewers_rejects_invalid_configuration(tmp_path, raw, message):
    path = tmp_path / "reviewers.json"
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        verifier.load_reviewers(path)


@pytest.mark.parametrize(("row", "message"), [
    ([], "must contain exact fields"),
    ({"login": "review-bot[bot]", "role": "reviewer"}, "must contain exact fields"),
    ({"id": 14, "role": "reviewer"}, "must contain exact fields"),
    ({"id": 14, "login": "review-bot[bot]"}, "must contain exact fields"),
    (reviewer_row(extra="new"), "must contain exact fields"),
    (reviewer_row(id=0), "has invalid numeric account id"),
    (reviewer_row(id=-5), "has invalid numeric account id"),
    (reviewer_row(id=True), "has invalid numeric account id"),
    (reviewer_row(id="14"), "has invalid numeric account id"),
    (reviewer_row(id=14.0), "has invalid numeric account id"),
    (reviewer_row(login=""), "has invalid login"),
    (reviewer_row(login=" review-bot[bot]"), "has invalid login"),
    (reviewer_row(login=14), "has invalid login"),
    (reviewer_row(role=""), "has invalid role"),
    (reviewer_row(role="reviewer "), "has invalid role"),
    (reviewer_row(role=None), "has invalid role"),
    (reviewer_row(login="another-review-bot[bot]"), "duplicates numeric account id 42"),
])
def test_load_reviewers_names_invalid_row(tmp_path, row, message):
    path = tmp_path / "reviewers.json"
    path.write_text(json.dumps({"schema": 1, "reviewers": [reviewer_row(), row]}), encoding="utf-8")
    with pytest.raises(ValueError, match=f"Reviewer row 1 {message}"):
        verifier.load_reviewers(path)


def git(repo, *args):
    return subprocess.check_output([
        "git", "-c", "user.name=ci-bot", "-c", "user.email=ci-bot",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        "-c", "diff.renames=true", *args,
    ], cwd=repo).decode("ascii").strip()


def save_commit(repo, message):
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def commit_range(tmp_path):
    git(tmp_path, "init", "--quiet", "--template=")
    git(tmp_path, "config", "diff.relative", "true")
    critical = tmp_path / POLICY
    critical.parent.mkdir()
    critical.write_text("Synthetic policy\n", encoding="utf-8")
    base = save_commit(tmp_path, "Add policy")
    critical.rename(tmp_path / "sample.txt")
    (tmp_path / "tab\tand\nnewline.txt").touch()
    return base, save_commit(tmp_path, "Move policy")


def test_git_diff_preserves_both_rename_paths_and_whitespace(tmp_path, commit_range):
    assert set(verifier.changed_paths_for_range(*commit_range, cwd=tmp_path / "ci")) == {
        "ci/policy.txt", "sample.txt", "tab\tand\nnewline.txt"
    }
    assert verifier.changed_paths_for_range(commit_range[0], commit_range[0], cwd=tmp_path) == []
    with pytest.raises(subprocess.CalledProcessError):
        verifier.changed_paths_for_range(BASE, commit_range[1], cwd=tmp_path)


@pytest.mark.parametrize("output", [b"sample.txt", b"sample.txt\0\0", b"\xff\0", b"./sample.txt\0"])
def test_git_diff_rejects_malformed_path_output(monkeypatch, output):
    monkeypatch.setattr(verifier, "merge_bases", lambda *args, **kwargs: [BASE])
    monkeypatch.setattr(verifier.subprocess, "check_output", lambda *args, **kwargs: output)
    with pytest.raises(ValueError):
        verifier.changed_paths_for_range(BASE, HEAD)


@pytest.mark.parametrize(("base", "head"), [("", HEAD), (BASE, HEAD[:-1]), (BASE.upper(), HEAD)])
def test_git_diff_refuses_invalid_commit_arguments(base, head):
    with pytest.raises(ValueError, match="Invalid commit identity"):
        verifier.changed_paths_for_range(base, head)


@pytest.fixture
def policy_repo(tmp_path):
    repo = tmp_path / "candidate"
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=")
    policy = repo / POLICY
    policy.parent.mkdir()
    policy.write_text("original", encoding="utf-8")
    return repo, save_commit(repo, "Add policy")


def verdict_for_range(repo, base, head, comments):
    changed_paths = verifier.changed_paths_for_range(base, head, cwd=repo)
    return verifier.evaluate_review_verdict(changed_paths, head, comments, {REVIEWER_ID}, cwd=repo)


@pytest.mark.parametrize("deleted", [False, True])
def test_carry_forward_accepts_unchanged_critical_paths_including_deletions(policy_repo, deleted):
    repo, base = policy_repo
    policy = repo / POLICY
    if deleted:
        policy.unlink()
    else:
        policy.write_text("reviewed", encoding="utf-8")
    reviewed = save_commit(repo, "Review policy")
    (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Add ordinary file")
    passed, reason = verdict_for_range(repo, base, head, [comment(sha=reviewed)])
    assert passed
    assert "carried forward" in reason and reviewed in reason and head in reason


@pytest.mark.parametrize(("change", "changed_path"), [
    ("content", POLICY),
    ("executable", POLICY),
    ("symlink", POLICY),
    ("add", "infra/new.yml"),
    ("delete", POLICY),
    ("restore", POLICY),
])
def test_carry_forward_refuses_changed_critical_entries(policy_repo, change, changed_path):
    repo, base = policy_repo
    policy = repo / POLICY
    if change == "restore":
        policy.unlink()
    else:
        policy.write_text("next.txt", encoding="utf-8")
    reviewed = save_commit(repo, "Review policy")

    if change in {"content", "restore"}:
        policy.write_text("updated", encoding="utf-8")
    elif change == "executable":
        policy.chmod(0o755)
    elif change == "symlink":
        policy.unlink()
        policy.symlink_to("next.txt")
    elif change == "add":
        added = repo / changed_path
        added.parent.mkdir()
        added.touch()
    else:
        policy.unlink()
    head = save_commit(repo, "Change critical entry")
    if change in {"executable", "symlink"}:
        before = verifier.blob_entries_for_paths(reviewed, [POLICY], cwd=repo)[POLICY]
        after = verifier.blob_entries_for_paths(head, [POLICY], cwd=repo)[POLICY]
        assert before[0] != after[0] and before[1] == after[1]

    passed, reason = verdict_for_range(repo, base, head, [comment(sha=reviewed)])
    assert not passed
    assert "Stale" in reason and changed_path in reason


def test_newest_stale_go_never_falls_back_to_exact_head_approval(policy_repo):
    repo, base = policy_repo
    (repo / POLICY).write_text("updated", encoding="utf-8")
    head = save_commit(repo, "Update policy")
    comments = [comment(sha=head), comment(sha=base, comment_id=2, second=2)]
    passed, reason = verdict_for_range(repo, base, head, comments)
    assert not passed
    assert "Stale" in reason and POLICY in reason


def test_carry_forward_refuses_unknown_reviewed_commit(policy_repo):
    repo, base = policy_repo
    (repo / POLICY).write_text("updated", encoding="utf-8")
    head = save_commit(repo, "Update policy")
    passed, reason = verdict_for_range(repo, base, head, [comment(sha=BASE)])
    assert not passed
    assert "Cannot carry forward" in reason and BASE in reason


def test_workflow_change_requires_go_on_exact_head_even_with_identical_blobs(policy_repo):
    repo, base = policy_repo
    workflow = repo / WORKFLOW
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: Checks\n", encoding="utf-8")
    reviewed = save_commit(repo, "Review workflow")
    (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Add ordinary file")
    assert verifier.critical_files_unchanged(reviewed, head, [WORKFLOW], cwd=repo) == (True, [])
    comments = [comment(sha=reviewed)]
    passed, reason = verdict_for_range(repo, base, head, comments)
    assert not passed
    assert "Workflow changes" in reason and head in reason and reviewed in reason
    comments.append(comment(sha=head, comment_id=2, second=2))
    assert verdict_for_range(repo, base, head, comments)[0]


def test_blob_entries_use_literal_paths_from_repository_root(policy_repo):
    repo, _ = policy_repo
    path = "ci/tab\tline\n[1].txt"
    (repo / path).touch()
    head = save_commit(repo, "Add policy with literal path")
    entries = verifier.blob_entries_for_paths(head, [path, "ci/tab\tline\n1.txt"], cwd=repo / "ci")
    assert entries == {path: ("100644", git(repo, "rev-parse", f"{head}:{path}")), "ci/tab\tline\n1.txt": None}


@pytest.mark.parametrize("object_type", ["tree", "commit"])
def test_blob_entries_refuse_nonblob_entries(policy_repo, object_type):
    repo, base = policy_repo
    path = "ci"
    head = base
    if object_type == "commit":
        path = "ci/module"
        git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},{path}")
        git(repo, "commit", "--quiet", "-m", "Add module entry")
        head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match=f"is {object_type}, not a blob"):
        verifier.blob_entries_for_paths(head, [path], cwd=repo)


def cli(cwd, *args, base=BASE, head=HEAD):
    return subprocess.run([
        sys.executable, "-I", str(ROOT / SCRIPT), "--base", base, "--head", head,
        *args,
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


@pytest.mark.parametrize("offline_paths", [False, True])
def test_cli_carries_forward_with_default_reviewers_from_outside_candidate_repo(policy_repo, offline_paths):
    repo, base = policy_repo
    (repo / POLICY).write_text("reviewed", encoding="utf-8")
    reviewed = save_commit(repo, "Review policy")
    (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Add ordinary file")
    comments = repo.parent / "comments.json"
    comments.write_text(json.dumps([comment(sha=reviewed)]), encoding="utf-8")
    args = ["--comments", str(comments), "--repo", str(repo)]
    if offline_paths:
        args.extend(["--changed-paths", json.dumps([POLICY, "ordinary.txt"])])
    result = cli(repo.parent, *args, base=base, head=head)
    assert result.returncode == 0, result.stderr
    assert "carried forward" in result.stdout and reviewed in result.stdout and head in result.stdout


def test_cli_respects_explicit_trusted_reviewers_file(tmp_path):
    comments = tmp_path / "comments.json"
    comments.write_text(json.dumps([comment(user_id=42)]), encoding="utf-8")
    reviewers = tmp_path / "reviewers.json"
    reviewers.write_text(json.dumps({"schema": 1, "reviewers": [reviewer_row()]}), encoding="utf-8")
    args = ("--comments", str(comments), "--reviewers", str(reviewers))
    allowed = cli(tmp_path, *args, "--changed-paths", json.dumps([CRITICAL]))
    assert allowed.returncode == 0, allowed.stderr
    reviewers.unlink()
    refused = cli(tmp_path, *args, "--changed-paths", json.dumps([ORDINARY]))
    assert refused.returncode == 1 and "Could not read reviewer configuration" in refused.stderr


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


@pytest.fixture
def event_review(policy_repo, monkeypatch):
    repo, base = policy_repo
    event = repo.parent / "event.json"
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("TRUSTED_BOOTSTRAP", raising=False)
    monkeypatch.setenv("GITHUB_API_URL", "https://example.test/api/v3")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    url = "https://example.test/api/v3/repos/example/repo/issues/42/comments?per_page=100"
    request = Mock(side_effect=AssertionError("Unexpected GitHub request"))
    monkeypatch.setattr(verifier.GitHubAPI, "get", lambda api, *args, **kwargs: request(api, *args, **kwargs))

    def invoke(head, *args, **overrides):
        payload = {"number": 42, "pull_request": {"base": {"sha": base, "ref": "main"}, "head": {"sha": head}},
                   "repository": {"default_branch": "main"}, **overrides}
        event.write_text(json.dumps(payload), encoding="utf-8")
        return verifier.main(["--fetch-event", str(event), "--repo", str(repo), *args])

    return repo, invoke, url, request


def comment_pages(request, url, *payloads):
    responses = iter(payloads)

    def respond(api, actual, output, **_limits):
        index = request.call_count
        assert api.headers["Authorization"] == "Bearer synthetic-token"
        assert actual == (url if index == 1 else f"{url}&page={index}")
        payload = next(responses)
        if isinstance(payload, Exception):
            raise payload
        output.write(json.dumps(payload).encode())
        headers = Message()
        if index < len(payloads):
            headers["Link"] = f'<{url}&page={index + 1}>; rel="next"'
        return actual, headers

    request.side_effect = respond


def test_fetch_event_passes_noncritical_pr_without_requesting_comments(event_review, capsys):
    repo, invoke, _, request = event_review
    (repo / "ordinary.txt").touch()
    assert invoke(save_commit(repo, "Add ordinary file")) == 0
    assert "No critical paths changed" in capsys.readouterr().out
    request.assert_not_called()


@pytest.mark.parametrize(("path", "original", "dependency", "control"), [
    ("package.json", '{"scripts":{"test":"pytest"},"devDependencies":{"x":"1"}}',
     '{"scripts":{"test":"pytest"},"devDependencies":{"x":"2"}}',
     '{"scripts":{"test":"true"},"devDependencies":{"x":"2"}}'),
    ("pyproject.toml", '[project]\ndependencies=["x==1"]', '[project]\ndependencies=["x==2"]',
     '[project]\ndependencies=["x==2"]\n[tool.pytest.ini_options]\naddopts="-k subset"'),
], ids=["package-scripts", "pytest-settings"])
def test_manifest_dependency_edits_preserve_review_for_controls(event_review, capsys, path, original,
                                                               dependency, control):
    repo, invoke, url, request = event_review
    manifest = repo / path
    manifest.write_text(original, encoding="utf-8")
    base = save_commit(repo, "Original controls")
    manifest.write_text(dependency, encoding="utf-8")
    head = save_commit(repo, "Update dependency")
    manifest.write_text(control, encoding="utf-8")
    changed = save_commit(repo, "Change controls")

    def check(sha):
        return invoke(sha, pull_request={"base": {"sha": base}, "head": {"sha": sha}})

    assert check(head) == 0
    request.assert_not_called()
    comment_pages(request, url, [])
    assert check(changed) == 1
    assert path in capsys.readouterr().err


@pytest.mark.parametrize("number", [None, 0, "42", True])
def test_fetch_event_rejects_missing_or_invalid_pr_number(event_review, number, capsys):
    _, invoke, _, request = event_review
    assert invoke(HEAD, number=number) == 1
    assert "pull request number" in capsys.readouterr().err
    request.assert_not_called()


def test_fetch_event_rejects_missing_token(event_review, monkeypatch, capsys):
    _, invoke, _, request = event_review
    monkeypatch.delenv("GITHUB_TOKEN")
    assert invoke(HEAD) == 1
    assert "GitHub API token is required" in capsys.readouterr().err
    request.assert_not_called()


@pytest.mark.parametrize("pr", [None, {}, {"base": {"sha": "HEAD"}, "head": {"sha": HEAD}}])
def test_fetch_event_rejects_missing_or_invalid_pr_commits(event_review, pr, capsys):
    _, invoke, _, request = event_review
    assert invoke(HEAD, pull_request=pr) == 1
    assert "pull request base or head" in capsys.readouterr().err
    request.assert_not_called()


def test_fetch_event_rejects_head_outside_candidate_history(event_review, capsys):
    _, invoke, _, request = event_review
    assert invoke(HEAD) == 1
    assert "Git could not read the changed paths" in capsys.readouterr().err
    request.assert_not_called()


@pytest.mark.parametrize(("decision", "status", "reason"), [
    ("GO", 0, "Review verdict GO"),
    ("NO_GO", 1, "Review verdict NO_GO"),
    (None, 1, "Missing review verdict"),
])
def test_fetch_event_uses_newest_allowed_verdict_across_pages(event_review, decision, status, reason, capsys):
    repo, invoke, url, request = event_review
    (repo / POLICY).write_text("updated", encoding="utf-8")
    head = save_commit(repo, "Update policy")
    first = [comment("GO" if decision == "NO_GO" else "NO_GO", sha=head)] if decision else []
    last = comment(decision or "GO", sha=head, comment_id=2, second=2,
                   user_id=REVIEWER_ID if decision else REVIEWER_ID + 1)
    comment_pages(request, url, first, [last])
    assert invoke(head) == status
    out, err = capsys.readouterr()
    assert reason in (err if status else out)
    assert request.call_count == 2


@pytest.mark.parametrize(("change", "status", "reason"), [
    ("ordinary", 0, "carried forward"),
    ("critical", 1, "Stale review verdict"),
    ("unavailable", 1, "Cannot carry forward"),
])
def test_fetch_event_checks_reviewed_blobs_in_candidate_history(event_review, change, status, reason,
                                                                monkeypatch, capsys):
    repo, invoke, url, request = event_review
    (repo / POLICY).write_text("reviewed", encoding="utf-8")
    reviewed = save_commit(repo, "Review policy change")
    if change == "critical":
        (repo / POLICY).write_text("changed again", encoding="utf-8")
    else:
        (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Update candidate")
    (repo / "ci/review_required_paths.txt").write_text("other-path.txt\n", encoding="utf-8")
    reviewers = repo / ".github/review-verdict-reviewers.json"
    reviewers.parent.mkdir()
    reviewers.write_text(json.dumps({"schema": 1, "reviewers": [reviewer_row()]}), encoding="utf-8")
    monkeypatch.chdir(repo)
    comment_pages(request, url, [comment(sha=BASE if change == "unavailable" else reviewed)])
    assert invoke(head) == status
    out, err = capsys.readouterr()
    assert reason in (err if status else out)


@pytest.mark.parametrize(("invalid_page", "reason"), [
    (verifier.GitHubRequestError("failed (HTTP 403)"), "HTTP 403"),
    ({"comments": []}, "Invalid GitHub comments page"),
    ([None], "Invalid GitHub comments page"),
])
def test_fetch_event_fails_closed_on_later_api_page(event_review, invalid_page, reason, capsys):
    repo, invoke, url, request = event_review
    (repo / POLICY).write_text("updated", encoding="utf-8")
    head = save_commit(repo, "Update policy")
    comment_pages(request, url, [comment(sha=head)], invalid_page)
    assert invoke(head) == 1
    assert reason in capsys.readouterr().err
    assert request.call_count == 2


@pytest.mark.parametrize("option", ["--base", "--head", "--comments", "--changed-paths", "--reviewers"])
def test_fetch_event_rejects_overrides_of_live_evidence(event_review, option):
    _, invoke, _, request = event_review
    with pytest.raises(SystemExit) as error:
        invoke(HEAD, option, "synthetic")
    assert error.value.code == 2
    request.assert_not_called()


@pytest.mark.parametrize("loaded", [None, "bad", {"comments": []}, 42])
def test_comments_loader_returning_non_array_fails_closed(loaded):
    passed, reason = verifier.evaluate_review_verdict([CRITICAL], HEAD, lambda: loaded, {REVIEWER_ID})
    assert not passed
    assert "Review comments must be a JSON array" in reason


def test_comments_loader_errors_fail_closed_and_skip_noncritical_changes():
    loader = Mock(side_effect=ValueError("Could not read GitHub comments"))
    assert verifier.evaluate_review_verdict([CRITICAL], HEAD, loader, {REVIEWER_ID}) == (
        False, "Could not read GitHub comments"
    )
    loader.reset_mock()
    assert verifier.evaluate_review_verdict([ORDINARY], HEAD, loader, {REVIEWER_ID})[0]
    loader.assert_not_called()


@pytest.mark.parametrize("number", [None, 0, -1, True, 4.2, "42", "42/../../pulls", "../42"])
def test_fetch_review_comments_rejects_invalid_number_before_requesting(number):
    api = Mock(repository_url="https://example.test/api/v3/repos/example/repo")
    api.read.side_effect = AssertionError("Unexpected GitHub request")
    with pytest.raises(ValueError, match="Pull request number must be a positive integer"):
        verifier.fetch_review_comments(api, number)
    api.read.assert_not_called()


@pytest.fixture(params=["DELIVERY.md", ".github/workflows/ci.yml"])
def diverged_main(policy_repo, request):
    """Base branch M1 -> M2 changes a critical path after the pull request branched at M1."""
    repo, m1 = policy_repo
    main_path = repo / request.param
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text("synthetic main change\n", encoding="utf-8")
    m2 = save_commit(repo, "Change critical path on main")
    assert verifier.review_required([request.param])
    git(repo, "checkout", "--quiet", "--detach", m1)
    return repo, m1, m2, request.param


def test_diverged_main_does_not_mark_noncritical_pr_critical(diverged_main, event_review, capsys):
    repo, _, m2, main_path = diverged_main
    _, invoke, _, request = event_review
    (repo / "ordinary.txt").touch()
    h1 = save_commit(repo, "Add ordinary file")
    # A two-dot tree diff would also report the base-branch change.
    assert main_path in git(repo, "diff", "--name-only", m2, h1).splitlines()
    assert verifier.changed_paths_for_range(m2, h1, cwd=repo) == ["ordinary.txt"]
    passed, reason = verdict_for_range(repo, m2, h1, [])
    assert passed and "No critical paths changed" in reason
    assert invoke(h1, pull_request={"base": {"sha": m2}, "head": {"sha": h1}}) == 0
    assert "No critical paths changed" in capsys.readouterr().out
    request.assert_not_called()


def test_diverged_main_keeps_carry_forward_for_noncritical_follow_up(diverged_main, event_review, capsys):
    repo, _, m2, main_path = diverged_main
    _, invoke, url, request = event_review
    (repo / POLICY).write_text("reviewed", encoding="utf-8")
    h1 = save_commit(repo, "Review policy")
    (repo / "ordinary.txt").touch()
    h2 = save_commit(repo, "Add ordinary file")
    changed_paths = verifier.changed_paths_for_range(m2, h2, cwd=repo)
    assert set(changed_paths) == {POLICY, "ordinary.txt"} and main_path not in changed_paths
    passed, reason = verdict_for_range(repo, m2, h2, [comment(sha=h1)])
    assert passed, reason
    assert "carried forward" in reason and h1 in reason and h2 in reason
    comment_pages(request, url, [comment(sha=h1)])
    assert invoke(h2, pull_request={"base": {"sha": m2}, "head": {"sha": h2}}) == 0
    out = capsys.readouterr().out
    assert "carried forward" in out and "Workflow changes" not in out
    assert request.call_count == 1


def test_unrelated_history_without_common_ancestor_fails_closed(policy_repo, event_review, capsys):
    repo, base = policy_repo
    _, invoke, _, request = event_review
    git(repo, "checkout", "--quiet", "--orphan", "unrelated")
    (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Unrelated history")
    # The trees differ only by an ordinary file, so only the missing ancestor can refuse it.
    assert git(repo, "diff", "--name-only", base, head) == "ordinary.txt"
    with pytest.raises(ValueError, match="share no common ancestor"):
        verifier.changed_paths_for_range(base, head, cwd=repo)
    assert invoke(head) == 1
    assert "share no common ancestor" in capsys.readouterr().err
    request.assert_not_called()


def test_criss_cross_history_unions_every_merge_base(policy_repo):
    repo, m1 = policy_repo
    (repo / "ordinary.txt").touch()
    left = save_commit(repo, "Add ordinary file")
    git(repo, "checkout", "--quiet", "--detach", m1)
    (repo / POLICY).write_text("updated", encoding="utf-8")
    right = save_commit(repo, "Update policy")
    git(repo, "merge", "--quiet", "--no-edit", left)
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "--quiet", "--detach", left)
    git(repo, "merge", "--quiet", "--no-edit", right)
    base = git(repo, "rev-parse", "HEAD")
    assert set(verifier.merge_bases(base, head, cwd=repo)) == {left, right}
    assert set(verifier.changed_paths_for_range(base, head, cwd=repo)) == {POLICY, "ordinary.txt"}


def test_affected_selector_assigns_review_verdict_tests():
    selected, _ = affected_tests.pr_select([SCRIPT])
    assert "tests/test_review_verdict.py" in selected["unit"]


@pytest.mark.parametrize(("decision", "status"), [("GO", 0), ("NO_GO", 1), (None, 1)])
def test_fetch_event_reports_verified_merge_parent_and_protected_policy(
    event_review, monkeypatch, capsys, decision, status,
):
    repo, invoke, url, request = event_review
    event_base = git(repo, "rev-parse", "HEAD")
    protected = repo.parent / "protected"
    git(repo, "init", "--quiet", "--template=", str(protected))
    (protected / "policy.txt").touch()
    live = save_commit(protected, "Protected policy")
    monkeypatch.setattr(verifier, "TRUSTED", protected)
    (repo / POLICY).write_text("updated", encoding="utf-8")
    head = save_commit(repo, "Update policy")
    git(repo, "checkout", "--quiet", "--detach", event_base)
    (repo / "ordinary.txt").touch()
    tested = save_commit(repo, "Advance main")
    git(repo, "update-ref", "refs/remotes/origin/main", tested)
    git(repo, "merge", "--quiet", "--no-ff", "-m", "Test merge", head)
    monkeypatch.setenv("GITHUB_SHA", git(repo, "rev-parse", "HEAD"))
    comment_pages(request, url, [comment(decision, sha=head)] if decision else [])
    assert invoke(head) == status
    out, err = capsys.readouterr()
    assert [line for line in (out + err).splitlines() if "tested base" in line] == [
        f"PR #42 tested base {tested}, live policy {live}"
    ]


def test_fetch_event_does_not_attest_an_unverified_merge(event_review, monkeypatch, capsys):
    repo, invoke, _, request = event_review
    (repo / "ordinary.txt").touch()
    head = save_commit(repo, "Not a merge")
    monkeypatch.setenv("GITHUB_SHA", head)
    assert invoke(head) == 1
    out, err = capsys.readouterr()
    assert "tested base" not in out + err
    assert "two parents" in err
    request.assert_not_called()
