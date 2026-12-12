"""Failed sweep attempts use one durable issue per UTC day."""
import importlib.util
import io
import json
from pathlib import Path
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest

spec = importlib.util.spec_from_file_location(
    "red_sweep_bug", Path(__file__).resolve().parents[1] / ".github/scripts/red_sweep_bug.py")
red_sweep_bug = importlib.util.module_from_spec(spec)
spec.loader.exec_module(red_sweep_bug)

SHA = "0123456789ab" + "c" * 28
RUN = "https://github.com/example/repo/actions/runs/1"
DAY = "2026-12-08"
DAILY = f"<!-- main-browser-sweep-day:{DAY} -->"
CREATOR = "github-actions[bot]"


class FakeApi:
    def __init__(self, issues=(), comments=()):
        self.issues = list(issues)
        self.comments = list(comments)
        self.calls = []

    def __call__(self, method, url, payload=None):
        self.calls.append((method, url, payload))
        path = urlsplit(url).path
        if method == "GET":
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            start = (page - 1) * red_sweep_bug.PAGE_SIZE
            rows = self.issues if path == "issues" else self.comments
            return rows[start:start + red_sweep_bug.PAGE_SIZE]
        if path == "issues":
            self.issues.append({"number": 41, **payload})
        else:
            self.comments.append({"user": {"login": CREATOR}, **payload})
        return {"number": 41}


def record(api, run_id=1, attempt=1):
    return red_sweep_bug.file_bug(api, today=DAY, sha=SHA, run_url=RUN.rsplit("/", 1)[0] + f"/{run_id}",
                                  run_id=run_id, attempt=attempt)


def test_first_failure_of_the_day_opens_a_public_safe_bug():
    api = FakeApi([{"number": 7, "title": "Main browser sweep failed on 2026-12-07"},
                   {"number": 8, "body": DAILY, "pull_request": {}}])
    assert record(api) == ("created", 41)
    (method, path, _), (post, target, payload) = api.calls
    assert method == "GET" and urlsplit(path).path == "issues"
    assert parse_qs(urlsplit(path).query) == {
        "state": ["all"], "creator": [CREATOR], "since": [f"{DAY}T00:00:00Z"], "per_page": ["100"], "page": ["1"]}
    assert (post, target) == ("POST", "issues")
    assert payload["title"] == f"Main browser sweep failed on {DAY}"
    assert payload["labels"] == ["kind:bug"]
    assert f"`{SHA[:12]}`" in payload["body"] and RUN + "/attempts/1" in payload["body"]
    assert SHA not in payload["body"] and DAILY in payload["body"]
    assert record(api) == ("already recorded", 41)
    assert len([call for call in api.calls if call[0] == "POST"]) == 1


def test_later_failures_the_same_day_comment_on_the_open_bug():
    api = FakeApi([{"number": 9, "body": DAILY}])
    assert record(api) == ("commented", 9)
    method, target, body = api.calls[-1]
    assert (method, target) == ("POST", "issues/9/comments")
    assert "<!-- main-browser-sweep-attempt:1:1 -->" in body["body"]
    assert RUN + "/attempts/1" in body["body"]


def test_closed_daily_issue_is_reused_even_after_a_title_edit():
    rows = [{"number": n, "body": "Other issue"} for n in range(red_sweep_bug.PAGE_SIZE)]
    api = FakeApi(rows + [{"number": 101, "title": "Investigated", "state": "closed", "body": DAILY}])
    assert record(api) == ("commented", 101)
    assert record(api) == ("already recorded", 101)
    assert [url for method, url, _ in api.calls if method == "POST"] == ["issues/101/comments"]


def test_comments_deduplicate_replay_but_distinguish_run_attempts():
    comments = [{"user": {"login": CREATOR}, "body": "Other comment"}] * red_sweep_bug.PAGE_SIZE
    api = FakeApi([{"number": 9, "body": DAILY}], comments)
    assert record(api, attempt=1) == ("commented", 9)
    assert record(api, attempt=1) == ("already recorded", 9)
    assert record(api, attempt=2) == ("commented", 9)
    assert record(api, attempt=2) == ("already recorded", 9)
    assert len([call for call in api.calls if call[0] == "POST"]) == 2


def test_main_calls_the_repository_api_with_the_run_token(monkeypatch, capsys):
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        if request.full_url.endswith("/attempts/1"):
            reply = {"run_attempt": 1, "run_started_at": f"{DAY}T23:59:00Z"}
        else:
            reply = [] if request.get_method() == "GET" else {"number": 12}
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(red_sweep_bug.urllib.request, "urlopen", urlopen)
    for name, value in {"GITHUB_API_URL": "https://api.example.test", "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "synthetic-token", "GITHUB_SHA": SHA, "RUN_URL": RUN,
                        "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "2"}.items():
        monkeypatch.setenv(name, value)
    red_sweep_bug.main()
    assert capsys.readouterr().out == "Red sweep bug created: issue 12\n"
    (run, _), (listing, _), (created, timeout) = requests
    assert run.full_url.endswith("/actions/runs/1/attempts/1")
    assert listing.full_url.startswith("https://api.example.test/repos/example/repo/issues?state=all")
    assert (created.get_method(), created.full_url, timeout) == (
        "POST", "https://api.example.test/repos/example/repo/issues", 30)
    assert created.get_header("Authorization") == "Bearer synthetic-token"
    assert json.loads(created.data)["title"] == f"Main browser sweep failed on {DAY}"


def test_reporter_only_rerun_uses_the_original_failed_sweep_attempt(monkeypatch, capsys):
    storage = FakeApi()

    def api(method, path, payload=None):
        if path.startswith("actions/runs/"):
            assert path == "actions/runs/1/attempts/1"
            return {"run_attempt": 1, "run_started_at": f"{DAY}T23:59:00Z"}
        return storage(method, path, payload)

    monkeypatch.setattr(red_sweep_bug, "github_api", api)
    for name, value in {"GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1", "RUN_URL": RUN,
                        "GITHUB_SHA": SHA}.items():
        monkeypatch.setenv(name, value)
    red_sweep_bug.main()
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    red_sweep_bug.main()
    assert capsys.readouterr().out.splitlines() == ["Red sweep bug created: issue 41", "Red sweep bug already recorded: issue 41"]
    assert [path for method, path, _ in storage.calls if method == "POST"] == ["issues"]


def test_an_api_refusal_fails_the_job(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(red_sweep_bug.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    with pytest.raises(urllib.error.HTTPError):
        red_sweep_bug.main()
