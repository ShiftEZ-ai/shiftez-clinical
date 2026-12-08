"""A red main browser sweep files one public-safe bug per UTC day and comments on it for later failures."""
import importlib.util
import io
import json
from pathlib import Path
import urllib.error

import pytest

spec = importlib.util.spec_from_file_location(
    "red_sweep_bug", Path(__file__).resolve().parents[1] / ".github/scripts/red_sweep_bug.py")
red_sweep_bug = importlib.util.module_from_spec(spec)
spec.loader.exec_module(red_sweep_bug)

SHA = "0123456789ab" + "c" * 28
RUN = "https://github.com/example/repo/actions/runs/1"


class FakeApi:
    def __init__(self, issues):
        self.issues = issues
        self.calls = []

    def __call__(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET":
            return self.issues
        return {"number": 41}


def test_first_failure_of_the_day_opens_a_public_safe_bug():
    api = FakeApi([{"number": 7, "title": "Main browser sweep failed on 2026-12-07"},
                   {"number": 8, "title": "Main browser sweep failed on 2026-12-08", "pull_request": {}}])
    assert red_sweep_bug.file_bug(api, today="2026-12-08", sha=SHA, run_url=RUN) == ("created", 41)
    (method, path, _), (post, target, payload) = api.calls
    assert method == "GET" and path.startswith("issues?")
    assert dict(part.split("=") for part in path.removeprefix("issues?").split("&")) == {
        "state": "open", "creator": "github-actions%5Bbot%5D", "per_page": "100"}
    assert (post, target) == ("POST", "issues")
    assert payload["title"] == "Main browser sweep failed on 2026-12-08"
    assert payload["labels"] == ["kind:bug"]
    assert f"`{SHA[:12]}`" in payload["body"] and RUN in payload["body"]
    assert SHA not in payload["body"]
    assert "Revert the cause first" in payload["body"]


def test_later_failures_the_same_day_comment_on_the_open_bug():
    api = FakeApi([{"number": 9, "title": "Main browser sweep failed on 2026-12-08"}])
    assert red_sweep_bug.file_bug(api, today="2026-12-08", sha=SHA, run_url=RUN) == ("commented", 9)
    assert api.calls[1] == ("POST", "issues/9/comments", {"body": f"Failed again at `{SHA[:12]}`: {RUN}"})
    assert len(api.calls) == 2


def test_main_calls_the_repository_api_with_the_run_token(monkeypatch, capsys):
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        reply = [] if request.get_method() == "GET" else {"number": 12}
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(red_sweep_bug.urllib.request, "urlopen", urlopen)
    for name, value in {"GITHUB_API_URL": "https://api.example.test", "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "token-value", "GITHUB_SHA": SHA, "RUN_URL": RUN}.items():
        monkeypatch.setenv(name, value)
    red_sweep_bug.main()
    assert capsys.readouterr().out == "Red sweep bug created: issue 12\n"
    (listing, _), (created, timeout) = requests
    assert listing.full_url.startswith("https://api.example.test/repos/example/repo/issues?state=open")
    assert (created.get_method(), created.full_url, timeout) == (
        "POST", "https://api.example.test/repos/example/repo/issues", 30)
    assert created.get_header("Authorization") == "Bearer token-value"
    assert json.loads(created.data)["title"].startswith("Main browser sweep failed on 20")


def test_an_api_refusal_fails_the_job(monkeypatch):
    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(red_sweep_bug.urllib.request, "urlopen", urlopen)
    for name, value in {"GITHUB_API_URL": "https://api.example.test", "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "token-value", "GITHUB_SHA": SHA, "RUN_URL": RUN}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(urllib.error.HTTPError):
        red_sweep_bug.main()
