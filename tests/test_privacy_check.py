"""Pipeline regression: the public-pattern privacy check finds every shape it names and never prints a value."""
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/privacy_check.py"
POLICY = ROOT / ".github/privacy-identities.json"
sys.path.insert(0, str(SCRIPT.parent))
import privacy_check  # noqa: E402

PUBLISHER = "neutral-release-publisher[bot]"
NO_REPLY = "users.noreply.github.com"
PUBLISHER_EMAIL = f"12001+{PUBLISHER}@{NO_REPLY}"
BOT_USER = {"login": PUBLISHER, "type": "Bot", "id": 12001}
HELPER_BOT = "release-helper[bot]"
HELPER_DOMAIN = "noreply.example"
HELPER_EMAIL = f"{HELPER_BOT}@{HELPER_DOMAIN}"
UTC = "2026-10-01 12:00:00 +0000"

# Every planted value is joined at run time, so no secret- or host-shaped literal sits in the tree.
A36 = "aB3dE5gH7jK9mN1pQ2rS4tU6vW8xY0zA1bC3"
PLANTED = {
    "private-key": "-----BEGIN " + "RSA PRIVATE" + " KEY-----",
    "github-token": "token: " + "gh" + "p_" + A36,
    "aws-access-key": "id = " + "AK" + "IA" + "Q3EXAMPL7NOTREAL",
    "slack-token": "xo" + "xb-" + "1234567890-abcdefABCDEF",
    "google-api-key": "key " + "AI" + "za" + "Sy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q",
    "secret-assignment": "api_" + "key = \"" + "Zq8" + "Xv2Lp9Rt4Wm7Ny3Kb6Hd1\"",
    "ipv4": "connect to " + "10." + "20.30.40",
    "wildcard-dns-host": "app.10-20-30-40." + "ss" + "lip.io",
    "private-tld": "https://db" + ".corp" + "/path",
    "env-host-port": "st" + "g-api" + ":8443",
}
EXTRA_HITS = {
    "github-token": "github" + "_pat_" + "A" * 22 + "_" + "b" * 59,
    "ipv4": "see http://" + "192." + "168.1.20/ or " + "10.1." + "2.3.",
    "wildcard-dns-host": "node.tail1234" + ".ts" + ".net",
    "private-tld": "printer.office" + ".home" + ".arpa",
    "env-host-port": "staging database at db" + ".example" + ".com:5432",
}
CLEAN = [
    "listen on 127.0.0.1:8000 or localhost:5173 or 0.0.0.0",
    "docs use 192.0.2.10, 198.51.100.7 and 203.0.113.9",
    "version 1.2.3.4 and v10.0.0.1 and pkg==2.0.0.1 and Mozilla/5.0 Chrome/130.0.0.0",
    "OID 1.2.840.113549.1 and dotted 1.2.3.4.5",
    "public 8.8.8.8 and link-local 169.254.169.254 and multicast 224.0.0.1",
    'password = "secret" and token = "short"',
    'TEST_PASSWORD = "obviously-fake-test-password-123!"',
    'SECRET_CONTEXT = "auth-configuration:oidc-client-secret:v1"',
    'token = "${{ github.token }}"',
    "threading.local() and dev server on localhost:8000 and times 10:30",
    "development notes at 12:00; product docs",
]


def ids(text):
    return [pattern_id for _, pattern_id in privacy_check.findings(text)]


def run(*args, cwd=ROOT, script=SCRIPT):
    return subprocess.run([sys.executable, "-I", str(script), *args], cwd=cwd, capture_output=True, text=True,
                          timeout=120)


def test_pre_push_hook(repo):
    remote = repo / "destination"
    git(repo, "init", "-q", "--bare", str(remote))
    git(repo, "config", "--local", "core.hooksPath", str(ROOT / ".githooks"))
    git(repo, "remote", "add", "origin", str(remote))
    checker = repo / "checker file.py"
    checker.write_text(
        "_, head, remote, old = open(0).read().split()\n"
        "assert remote == 'refs/heads/topic' and len(head) == 40 and old == '0' * len(head)\n"
        "raise SystemExit('checked ref refused')\n",
        encoding="utf-8",
    )
    command = ["git", "push", "origin", "HEAD:refs/heads/topic"]
    for path in (None, checker.name, str(repo / "missing.py"), str(checker)):
        if path is not None:
            git(repo, "config", "--local", "shiftez.privateChecker", path)
        result = subprocess.run(command, cwd=repo, text=True, capture_output=True, timeout=10)
        assert result.returncode == 1
        if path == str(checker):
            assert "checked ref refused" in result.stderr
        else:
            assert "configure shiftez.privateChecker" in result.stderr


@pytest.mark.parametrize("pattern_id", sorted(PLANTED))
def test_every_pattern_finds_its_planted_shape(pattern_id):
    assert set(PLANTED) == set(privacy_check.PATTERNS)
    assert pattern_id in ids(PLANTED[pattern_id])
    if pattern_id in EXTRA_HITS:
        assert pattern_id in ids(EXTRA_HITS[pattern_id])


@pytest.mark.parametrize("line", CLEAN)
def test_clean_samples_pass(line):
    assert ids(line) == []


HOST = "10." + "4.5.6"


@pytest.mark.parametrize("cidr", sorted(privacy_check.IANA_IPV4_CIDRS))
def test_exact_iana_ipv4_cidrs_pass(cidr):
    assert ids(cidr) == []
    assert ids(f"networks = [{cidr!r}]") == []


def test_iana_ipv4_exception_requires_a_complete_registry_cidr():
    private_network = ipaddress.ip_network(f"{HOST}/8", strict=False)
    unlisted_subnet = ipaddress.ip_network(f"{HOST}/24", strict=False)
    for value in (HOST, private_network.network_address, unlisted_subnet, private_network.supernet(),
                  f"https://{private_network}", f"{private_network}/path", f"{private_network}.1"):
        assert ids(str(value)) == ["ipv4"]


TOOL_WORD_HITS = ["postgres:" + HOST, "POSTGRES=" + HOST, "node: " + HOST, "python " + HOST, "release " + HOST,
                  "Upstream/" + HOST, "~" + HOST, "^" + HOST, "x-" + HOST, HOST + "-host", "backup-" + HOST + ".tar",
                  "curl -v " + HOST + ":8080", "nc -v " + HOST, 'if host == "' + HOST + '"', "assert addr == '" + HOST + "'"]


@pytest.mark.parametrize("line", TOOL_WORD_HITS)
def test_tool_and_product_words_do_not_hide_an_address(line):
    assert ids(line) == ["ipv4"]


def test_both_ends_of_an_address_range_hit():
    hits = [hit for hit in privacy_check.matches(HOST + "-" + "10." + "4.5.9") if hit[1] == "ipv4"]
    assert len(hits) == 2


def test_other_script_digits_do_not_crash_the_check():
    fullwidth = "".join(chr(0xFF10 + int(c)) if c.isdigit() else c for c in HOST)
    assert ids("host " + fullwidth) == []


def test_private_names_match_in_any_case():
    assert ids("SQL01.CO" + "RP.LO" + "CAL") == ["private-tld"]


def test_text_mode_reports_location_and_id_never_the_value(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("clean first line\n" + "\n".join(PLANTED.values()) + "\n", encoding="utf-8")
    result = run("--text", str(body))
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert {line.rsplit(" ", 1)[1] for line in lines} == set(PLANTED)
    assert lines[0] == f"{body}:2: private-key"
    for value in [*PLANTED.values(), *EXTRA_HITS.values()]:
        for part in value.split():
            if len(part) > 6:
                assert part not in result.stdout + result.stderr


@pytest.fixture
def run_event(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    event = tmp_path / "event.json"

    def check(payload, *revisions, script=SCRIPT):
        event.write_text(json.dumps({"repository": {"default_branch": "main"}, **payload}), encoding="utf-8")
        return run(*revisions, "--event", str(event), cwd=tmp_path, script=script)

    return check


def test_event_mode_reads_title_and_body(run_event):
    result = run_event({"pull_request": {"title": "Fix " + PLANTED["ipv4"], "body": None, "user": BOT_USER}})
    assert (result.returncode, result.stdout) == (1, "pull_request.title:1: ipv4\n")
    result = run_event({"pull_request": {"title": "Fix it", "body": "line\r\n" + PLANTED["private-tld"], "user": BOT_USER}})
    assert (result.returncode, result.stdout) == (1, "pull_request.body:2: private-tld\n")
    assert run_event({"merge_group": {}}).returncode == 0


@pytest.mark.parametrize("user", [None, "fixture-person", {}, {"type": "Bot"},
                                  {"login": "fixture-person", "type": "User"},
                                  {"login": "fixture-other[bot]", "type": "Bot"}])
def test_event_mode_rejects_unapproved_openers_without_logging_identity(run_event, user):
    pull_request = {"title": "Fix it"}
    if user is not None:
        pull_request["user"] = user
    result = run_event({"pull_request": pull_request})
    assert (result.returncode, result.stdout, result.stderr) == (
        1, "pull_request.user:1: unapproved-pr-opener\n", "privacy check: 1 hit(s)\n")


def test_named_pull_request_event_requires_opener_data(run_event, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    result = run_event({})
    assert (result.returncode, result.stdout) == (1, "pull_request.user:1: unapproved-pr-opener\n")


@pytest.fixture
def trusted_checker(tmp_path):
    trusted = tmp_path / ".trusted-controls"
    script = trusted / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    script.write_bytes(SCRIPT.read_bytes())
    policy = trusted / ".github" / "privacy-pr-openers.json"
    policy.parent.mkdir()
    return script, policy


@pytest.fixture
def checker_with_release_helper(trusted_checker):
    script, opener_policy = trusted_checker
    opener_policy.write_bytes((ROOT / ".github/privacy-pr-openers.json").read_bytes())
    identities = json.loads(POLICY.read_text(encoding="utf-8"))
    identities.append({"domain": HELPER_DOMAIN, "mailbox": HELPER_BOT, "names": [HELPER_BOT], "github_app": True})
    opener_policy.with_name(POLICY.name).write_text(json.dumps(identities), encoding="utf-8")
    return script


def test_event_mode_requires_an_allowed_bot(run_event, trusted_checker):
    script, policy = trusted_checker
    login = "fixture-publisher[bot]"
    policy.write_text(json.dumps([login]), encoding="utf-8")
    policy.with_name(POLICY.name).write_text(json.dumps([
        {"domain": "noreply.example", "mailbox": login, "names": [login], "github_app": True},
    ]), encoding="utf-8")
    user = {"login": login, "type": "Bot", "id": 12002}
    assert run_event({"pull_request": {"user": user}}, script=script).returncode == 0
    user["type"] = "User"
    result = run_event({"pull_request": {"user": user}}, script=script)
    assert (result.returncode, result.stdout) == (1, "pull_request.user:1: unapproved-pr-opener\n")


@pytest.mark.parametrize("contents", [None, "{", "null", "[]", '["fixture-publisher[bot]", "fixture-person"]',
                                      '["fixture-publisher[bot]", 1]'])
def test_pr_event_refuses_missing_or_invalid_trusted_allowlist(
    tmp_path, run_event, trusted_checker, monkeypatch, contents,
):
    script, policy = trusted_checker
    if contents is not None:
        policy.write_text(contents, encoding="utf-8")
    login = "fixture-publisher[bot]"
    candidate_policy = tmp_path / ".github" / policy.name
    candidate_policy.parent.mkdir()
    candidate_policy.write_text(json.dumps([login]), encoding="utf-8")
    user = {"login": login, "type": "Bot"}
    result = run_event({"pull_request": {"user": user}}, script=script)
    assert (result.returncode, result.stdout, result.stderr) == (
        1, "pull_request.user.login:1: invalid-pr-opener-allowlist\n", "privacy check: 1 hit(s)\n")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "merge_group")
    assert run_event({"merge_group": {}}, script=script).returncode == 0


def git(repo, *args, data=None, **git_env):
    env = {**os.environ, "GIT_AUTHOR_DATE": UTC, "GIT_COMMITTER_DATE": UTC, **git_env}
    return subprocess.run(["git", "-c", "user.name=" + PUBLISHER, "-c", "user.email=" + PUBLISHER_EMAIL,
                           "-c", "commit.gpgsign=false", *args],
                          cwd=repo, check=True, capture_output=True, input=data, env=env).stdout


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "old.txt").write_text("keep " + PLANTED["ipv4"] + "\n", encoding="utf-8")
    (tmp_path / "moved.txt").write_text("moved content\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_diff_mode_scans_only_added_lines_and_new_names(repo):
    (repo / "old.txt").write_text("keep " + PLANTED["ipv4"] + "\nclean\n" + PLANTED["env-host-port"] + "\n",
                                  encoding="utf-8")
    (repo / "moved").mkdir()
    git(repo, "mv", "moved.txt", "moved/" + PLANTED["ipv4"].split()[-1] + ".txt")
    # Raw blobs are scanned whatever they hold: a NUL byte no longer makes a file "binary" and unscanned.
    (repo / "binary.bin").write_bytes(b"\0" + PLANTED["ipv4"].encode())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "head")
    result = run("HEAD~1", "HEAD", cwd=repo)
    assert result.returncode == 1
    head = git(repo, "rev-parse", "HEAD").decode()[:12]
    assert sorted(result.stdout.splitlines()) == [
        f"{head}:binary.bin:1: ipv4", f"{head}:moved/***.txt:0: ipv4", f"{head}:old.txt:3: env-host-port"]
    assert "20.30.40" not in result.stdout
    assert run("HEAD", "HEAD", cwd=repo).returncode == 0


IP = "10." + "20.30.40"
ENV_HOST = "produc" + "tion-db" + ":5432"
# Each case hides a host from a patch-text parser in a different way; the tree comparison must still see it.
BYPASSES = {
    "added line starting with ++": ({}, {"a.txt": b"++ note\n" + IP.encode() + b"\n"}, "", r"a\.txt:2: ipv4"),
    "file name with a tab and a quote": ({}, {'a\tb".cfg': IP.encode()}, "", r'a\tb"\.cfg:1: ipv4'),
    "form feed before the value": ({}, {"a.txt": b"ok\fleak " + IP.encode()}, "", r"a\.txt:1: ipv4"),
    "gitattributes -diff mark": ({}, {".gitattributes": b"h/*.cfg -diff\n", "h/x.cfg": ENV_HOST.encode()}, "",
                                 r"h/x\.cfg:1: env-host-port"),
    "symlink turned into a file": ({"link": ("120000", b"target")}, {"link": IP.encode()}, "", r"link:1: ipv4"),
    "user at address": ({}, {"a.sh": b"ssh user@" + IP.encode()}, "", r"a\.sh:1: ipv4"),
    "address in a database URL": ({}, {"a.env": b"postgresql://u:pw@" + IP.encode() + b":5432/db"}, "",
                                  r"a\.env:1: ipv4"),
    "scp target": ({}, {"a.sh": b"scp f deploy@" + IP.encode() + b":/srv"}, "", r"a\.sh:1: ipv4"),
    "production host and port": ({"a.txt": b"one\n"}, {"a.txt": b"one\n" + ENV_HOST.encode()}, "",
                                 r"a\.txt:2: env-host-port"),
    "commit message": ({}, {"a.txt": b"clean"}, "Point at " + IP, r"commit [0-9a-f]{12}:1: ipv4"),
}


def commit(repo, files, message):
    for path, value in files.items():
        mode, data = value if isinstance(value, tuple) else ("100644", value)
        sha = git(repo, "hash-object", "-w", "--stdin", data=data).decode().strip()
        # Index plumbing needs no checkout, so names a Windows file system refuses still work.
        git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
    git(repo, "commit", "-q", "--allow-empty", "-m", message or "change")


@pytest.mark.parametrize("case", sorted(BYPASSES))
def test_diff_mode_sees_what_a_patch_parser_misses(tmp_path, case):
    base, head, message, expected = BYPASSES[case]
    git(tmp_path, "init", "-q")
    commit(tmp_path, base, "base")
    commit(tmp_path, head, message)
    result = run("HEAD~1", "HEAD", cwd=tmp_path)
    assert result.returncode == 1
    assert [line for line in result.stdout.splitlines() if re.fullmatch(r"(?:[0-9a-f]{12}:)?" + expected, line)], result.stdout
    assert "20.30.40" not in result.stdout + result.stderr


def test_every_commit_is_scanned_not_only_the_net_diff(tmp_path):
    git(tmp_path, "init", "-q")
    commit(tmp_path, {"a.txt": b"clean\n"}, "base")
    commit(tmp_path, {"a.txt": b"clean\n" + IP.encode() + b"\n"}, "add")
    added = git(tmp_path, "rev-parse", "HEAD").decode()[:12]
    commit(tmp_path, {"a.txt": b"clean\n"}, "remove")
    assert git(tmp_path, "diff", "HEAD~2", "HEAD") == b""  # the net diff is empty
    result = run("HEAD~2", "HEAD", cwd=tmp_path)
    assert (result.returncode, result.stdout) == (1, f"{added}:a.txt:2: ipv4\n")
    assert "20.30.40" not in result.stdout + result.stderr


def test_a_merge_adds_only_what_no_parent_holds(tmp_path):
    git(tmp_path, "init", "-q", "-b", "trunk")
    commit(tmp_path, {"a.txt": b"clean\n"}, "base")
    git(tmp_path, "checkout", "-q", "-b", "side")
    commit(tmp_path, {"side.txt": IP.encode() + b"\n"}, "side")
    side = git(tmp_path, "rev-parse", "HEAD").decode()[:12]
    git(tmp_path, "checkout", "-q", "trunk")
    commit(tmp_path, {"b.txt": b"other\n"}, "trunk")
    git(tmp_path, "merge", "-q", "--no-ff", "--no-commit", "side")
    commit(tmp_path, {"merge.txt": ENV_HOST.encode() + b"\n"}, "merge")
    merge = git(tmp_path, "rev-parse", "HEAD").decode()[:12]
    lines = run("HEAD~1~1", "HEAD", cwd=tmp_path).stdout.splitlines()
    # The side value hits at its own commit, not again at the merge; a value the merge itself adds hits there.
    assert sorted(lines) == sorted([f"{side}:side.txt:1: ipv4", f"{merge}:merge.txt:1: env-host-port"])


def test_author_and_committer_are_scanned(tmp_path):
    git(tmp_path, "init", "-q")
    commit(tmp_path, {"a.txt": b"clean"}, "base")
    host = "build" + ".co" + "rp"
    git(tmp_path, "-c", "user.email=ops@" + host, "commit", "-q", "--allow-empty", "-m", "change")
    lines = run("HEAD~1", "HEAD", cwd=tmp_path).stdout.splitlines()
    assert [line.split(" ", 2)[2] for line in lines] == [
        "author:1: unapproved-commit-identity", "author:1: private-tld",
        "committer:1: unapproved-commit-identity", "committer:1: private-tld",
    ]


def test_neutral_commit_and_bot_trailers_pass(repo, checker_with_release_helper):
    message = (f"Change\n\nCo-authored-by: {PUBLISHER} <{PUBLISHER_EMAIL}>\n"
               f"co-authored-by: {HELPER_BOT}\n <12003+{HELPER_EMAIL}>\n"
               f"Reviewed-by: {HELPER_BOT} <{HELPER_EMAIL}>\n"
               f"Signed-off-by: {PUBLISHER} <{PUBLISHER_EMAIL}>")
    git(repo, "commit", "-qm", message, "--allow-empty", GIT_COMMITTER_NAME="GitHub",
        GIT_COMMITTER_EMAIL="noreply@github.com")
    result = run("HEAD~1", "HEAD", cwd=repo, script=checker_with_release_helper)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(("field", "value", "role", "finding"), [
    ("GIT_AUTHOR_EMAIL", "fixture@example.invalid", "author", "unapproved-commit-identity"),
    ("GIT_COMMITTER_EMAIL", "fixture@example.invalid", "committer", "unapproved-commit-identity"),
    ("GIT_AUTHOR_NAME", "Fixture Person", "author", "unapproved-commit-identity"),
    ("GIT_COMMITTER_NAME", "Fixture Person", "committer", "unapproved-commit-identity"),
    ("GIT_AUTHOR_EMAIL", f"12001+fixture@{NO_REPLY}", "author", "unapproved-commit-identity"),
    ("GIT_AUTHOR_EMAIL", f"{PUBLISHER_EMAIL}.example", "author", "unapproved-commit-identity"),
    ("GIT_COMMITTER_EMAIL", "fixture@github.com", "committer", "unapproved-commit-identity"),
    ("GIT_AUTHOR_DATE", UTC.replace("+0000", "+0200"), "author", "non-utc-commit-offset"),
    ("GIT_COMMITTER_DATE", UTC.replace("+0000", "-0500"), "committer", "non-utc-commit-offset"),
])
def test_unapproved_commit_identity_or_offset_fails(repo, field, value, role, finding):
    git(repo, "commit", "-qm", "change", "--allow-empty", **{field: value})
    head = git(repo, "rev-parse", "--short=12", "HEAD").decode().strip()
    result = run("HEAD~1", "HEAD", cwd=repo)
    assert (result.returncode, result.stdout) == (1, f"commit {head} {role}:1: {finding}\n")
    assert value not in result.stdout + result.stderr


def test_negative_zero_offset_is_rejected_even_if_git_normalizes_it(repo):
    git(repo, "commit", "-qm", "change", "--allow-empty")
    raw = git(repo, "cat-file", "commit", "HEAD").replace(b" +0000\n", b" -0000\n", 1)
    sha = git(repo, "hash-object", "-w", "-t", "commit", "--stdin", data=raw).decode().strip()
    result = run("HEAD~1", sha, cwd=repo)
    assert (result.returncode, result.stdout) == (1, f"commit {sha[:12]} author:1: non-utc-commit-offset\n")


def test_new_range_does_not_recheck_the_offset_of_its_published_base(repo):
    git(repo, "commit", "-qm", "published change", "--allow-empty",
        GIT_COMMITTER_DATE=UTC.replace("+0000", "+0200"))
    git(repo, "commit", "-qm", "new change", "--allow-empty")
    assert (result := run("HEAD~1", "HEAD", cwd=repo)).returncode == 0, result.stdout
    result = run("HEAD~2", "HEAD", cwd=repo)
    assert result.returncode == 1
    assert result.stdout.endswith("committer:1: non-utc-commit-offset\n")


@pytest.mark.parametrize("trailer", ["Co-authored-by", "Signed-off-by", "Reviewed_by"])
def test_identity_trailers_reject_personal_email_and_scan_intermediate_commits(repo, trailer):
    address = "fixture@example.invalid"
    git(repo, "commit", "-qm", f"change\n\n{trailer}: {PUBLISHER} <{address}>", "--allow-empty")
    previous = git(repo, "rev-parse", "--short=12", "HEAD").decode().strip()
    git(repo, "commit", "-qm", "another change", "--allow-empty")
    result = run("HEAD~2", "HEAD", cwd=repo)
    assert (result.returncode, result.stdout) == (1, f"commit {previous}:3: unapproved-trailer-identity\n")
    assert address not in result.stdout + result.stderr


@pytest.mark.parametrize("contents", [None, "{", "null", "[]"])
def test_diff_rejects_missing_or_invalid_trusted_identity_policy(repo, trusted_checker, contents):
    script, opener_policy = trusted_checker
    policy = opener_policy.with_name(POLICY.name)
    if contents is not None:
        policy.write_text(contents, encoding="utf-8")
    candidate_policy = repo / ".github" / POLICY.name
    candidate_policy.parent.mkdir()
    candidate_policy.write_bytes(POLICY.read_bytes())
    git(repo, "add", ".github")
    git(repo, "commit", "-qm", "change")
    result = run("HEAD~1", "HEAD", cwd=repo, script=script)
    assert (result.returncode, result.stdout) == (
        1, ".github/privacy-identities.json:1: missing-or-invalid-commit-identity-policy\n")


@pytest.mark.parametrize("changes", [
    {"domain": "*.example"}, {"mailbox": "fixture@example.invalid"}, {"names": [1]},
    {"github_app": "true"}, {"github_app": True}, {"unexpected": False},
])
def test_invalid_policy_error_locates_the_row(repo, trusted_checker, changes):
    script, opener_policy = trusted_checker
    rows = json.loads(POLICY.read_text(encoding="utf-8"))
    rows[1].update(changes)
    opener_policy.with_name(POLICY.name).write_text(json.dumps(rows), encoding="utf-8")
    result = run("HEAD", "HEAD", cwd=repo, script=script)
    assert (result.returncode, result.stdout) == (
        1, ".github/privacy-identities.json:1: invalid-commit-identity-row (row 2)\n")


def pr_payload(repo):
    return {"pull_request": {
        "user": BOT_USER.copy(),
        "base": {"sha": git(repo, "rev-parse", "HEAD~1").decode().strip()},
        "head": {"sha": git(repo, "rev-parse", "HEAD").decode().strip()},
    }}


def test_pr_validates_squash_identities_from_the_actual_pr_range(repo, run_event, monkeypatch, checker_with_release_helper):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    git(repo, "commit", "-qm", f"change\n\nCo-authored-by: {HELPER_BOT} <{HELPER_EMAIL}>", "--allow-empty")
    event = pr_payload(repo)
    base = event["pull_request"]["base"]["sha"]
    # CI can scan the PR's synthetic merge commit or the source head.
    merged = git(repo, "commit-tree", "HEAD^{tree}", "-p", base, "-p", "HEAD",
                 data=b"Synthetic test merge\n").decode().strip()
    result = run_event(event, base, merged, script=checker_with_release_helper)
    assert result.returncode == 0, result.stdout

    result = run_event(event, base, base, script=checker_with_release_helper)
    assert (result.returncode, result.stdout) == (1, "pull_request.head:1: unverified-squash-commit-range\n")
    result = run_event(event, "HEAD", merged, script=checker_with_release_helper)
    assert (result.returncode, result.stdout) == (1, "pull_request.head:1: unverified-squash-commit-range\n")


def test_pr_opener_allowlist_alone_cannot_qualify_squash_identity(repo, run_event, trusted_checker):
    script, policy = trusted_checker
    login = "fixture-publisher[bot]"
    policy.write_text(json.dumps([login]), encoding="utf-8")
    policy.with_name(POLICY.name).write_bytes(POLICY.read_bytes())
    git(repo, "commit", "-qm", "change", "--allow-empty")
    event = pr_payload(repo)
    event["pull_request"]["user"]["login"] = login
    result = run_event(event, "HEAD~1", "HEAD", script=script)
    assert (result.returncode, result.stdout) == (1, "pull_request.user:1: unapproved-squash-opener-identity\n")


def test_pr_rejects_an_unapproved_prospective_author_and_coauthor(repo, run_event, checker_with_release_helper):
    message = f"change\n\nCo-authored-by: Fixture Person <{HELPER_EMAIL}>"
    git(repo, "commit", "-qm", message, "--allow-empty", GIT_AUTHOR_EMAIL="fixture@example.invalid")
    event = pr_payload(repo)
    result = run_event(event, "HEAD~1", "HEAD", script=checker_with_release_helper)
    sha = event["pull_request"]["head"]["sha"][:12]
    assert (result.returncode, result.stdout.splitlines()) == (1, [
        f"commit {sha} author:1: unapproved-commit-identity",
        f"commit {sha}:3: unapproved-trailer-identity",
    ])


def test_pr_rejects_an_unapproved_coauthor_in_the_squash_description(run_event):
    result = run_event({"pull_request": {
        "user": BOT_USER, "body": "Description\n\nCo-authored-by: Fixture Person <fixture@example.invalid>",
    }})
    assert (result.returncode, result.stdout) == (1, "pull_request.body:3: unapproved-trailer-identity\n")


@pytest.fixture
def long_clean_line():
    return ("-" * 10 + "QUJD" * 10) * 4000


def test_a_long_line_has_no_hits(long_clean_line):
    assert ids(long_clean_line) == []


@pytest.mark.wall_benchmark
def test_a_long_line_scans_in_linear_time(long_clean_line):
    started = time.perf_counter()
    ids(long_clean_line)
    elapsed = time.perf_counter() - started
    assert elapsed < 1


def test_all_mode_scans_every_tracked_file_at_head(repo):
    (repo / "untracked.txt").write_text(PLANTED["private-key"] + "\n", encoding="utf-8")
    result = run("--all", cwd=repo)
    assert (result.returncode, result.stdout) == (1, "old.txt:1: ipv4\n")


def test_usage_errors_exit_two():
    assert run().returncode == 2
    assert run("HEAD").returncode == 2
    assert run("--all", "HEAD~1", "HEAD").returncode == 2


def test_a_bad_revision_fails(repo):
    assert run("no-such-revision", "HEAD", cwd=repo).returncode != 0


def test_the_checker_and_its_tests_pass_their_own_check():
    for path in (SCRIPT, Path(__file__)):
        source = path.read_text(encoding="utf-8")
        assert ids(source) == [], path.name
        assert all(value not in source for value in [*PLANTED.values(), *EXTRA_HITS.values()])
