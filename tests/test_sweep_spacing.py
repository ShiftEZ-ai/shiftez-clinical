"""Admission uses bounded workflow attempt history and holds no runner between sweeps."""
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

spec = importlib.util.spec_from_file_location(
    "sweep_spacing", Path(__file__).resolve().parents[1] / ".github/scripts/sweep_spacing.py")
sweep_spacing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweep_spacing)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
RUNS = "actions/workflows/main-browser-sweep.yml/runs"
SHA = "1" * 40


def stamp(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def run(run_id, number, *, attempts=1, updated=0):
    return {"id": run_id, "run_number": number, "run_attempt": attempts, "updated_at": stamp(updated)}


def jobs(minutes_ago, conclusion="success"):
    return [{"id": 1, "name": sweep_spacing.SPACING_JOB, "steps": [
        {"name": "Start the sweep", "started_at": stamp(minutes_ago), "conclusion": conclusion},
    ]}]


class Api:
    def __init__(self, runs=(), attempts=None, *, same_tree=(), fail=(), created=0):
        self.runs = list(runs)
        self.attempts = attempts or {}
        self.same_tree = list(same_tree)
        self.fail = set(fail)
        self.created = created
        self.paths = []

    def __call__(self, url):
        path = urlsplit(url).path
        self.paths.append(path)
        if path in self.fail:
            raise URLError("unavailable")
        query = parse_qs(urlsplit(url).query)
        if path == RUNS:
            rows = self.same_tree if "head_sha" in query else self.runs
            key = "workflow_runs"
        elif path.endswith("/jobs"):
            _, _, run_id, _, attempt, _ = path.split("/")
            rows = self.attempts[(int(run_id), int(attempt))]
            key = "jobs"
        else:
            return {"created_at": stamp(self.created)}
        start = (int(query.get("page", ["1"])[0]) - 1) * sweep_spacing.PAGE_SIZE
        return {key: rows[start:start + sweep_spacing.PAGE_SIZE], "total_count": len(rows)}


def decide(api, current=(10, 1), now=NOW, sha=SHA):
    return sweep_spacing.decide(api, current, now=now, sha=sha)


def test_waits_until_an_hour_after_the_previous_sweep_started():
    # The interval is enforced by the next push or timer, with no sleeping job.
    api = Api([run(9, 9)], {(9, 1): jobs(20)})
    assert not decide(api)
    assert decide(api, now=NOW + timedelta(minutes=41))


def test_runs_without_sweep_jobs_are_skipped_and_an_old_sweep_needs_no_wait():
    api = Api([run(9, 9), run(8, 8), run(7, 7)], {(9, 1): [], (8, 1): jobs(4, "skipped"), (7, 1): jobs(90)})
    assert decide(api)
    assert api.paths[2:5] == [f"actions/runs/{run_id}/attempts/1/jobs" for run_id in (9, 8, 7)]


def test_the_current_and_newer_runs_never_count_as_the_previous_sweep():
    api = Api([run(10, 10), run(11, 11)], {(11, 1): []})
    assert decide(api)
    assert "actions/runs/10/attempts/1/jobs" not in api.paths
    assert "actions/runs/11/attempts/1/jobs" in api.paths


def test_a_newer_waiting_push_sweeps_instead():
    api = Api([run(9, 9)], {(9, 1): jobs(20)})
    assert not decide(api, current=(10, 1))
    assert decide(api, current=(11, 1), now=NOW + timedelta(minutes=41))


def test_a_run_that_did_not_wait_sweeps_even_with_a_newer_push_waiting():
    assert decide(Api([run(11, 11)], {(11, 1): []}))
    assert not decide(Api(created=61))


def test_a_continuous_push_stream_still_sweeps_about_hourly():
    starts, attempts, history = [], {}, []
    for minute in range(0, 12 * 60, 5):
        now = NOW + timedelta(minutes=minute)
        # The GitHub query has a three-hour creation window.
        recent = [row for row in history if minute - (row["id"] - 1) * 5 <= 180]
        current = minute // 5 + 1
        api = Api(recent, attempts, created=-minute)
        if decide(api, current=(current, 1), now=now):
            starts.append(minute)
            attempts[current, 1] = jobs(-minute)
        else:
            attempts[current, 1] = []
        history.insert(0, run(current, current, updated=-minute))
    assert starts == list(range(0, 12 * 60, 60))


def test_unreadable_history_sweeps_now():
    # The original permissive case must now refuse admission.
    with pytest.raises(URLError):
        decide(Api(fail={RUNS}))
    with pytest.raises(URLError):
        decide(Api([run(9, 9)], fail={"actions/runs/9/attempts/1/jobs"}))


def test_recent_sweep_after_a_full_page_of_skipped_runs_refuses_admission():
    skipped = [run(run_id, run_id) for run_id in range(100, 100 + sweep_spacing.PAGE_SIZE)]
    attempts = {(row["id"], 1): [] for row in skipped}
    attempts[9, 1] = jobs(5)
    with pytest.raises(ValueError, match="workflow_runs history is incomplete"):
        decide(Api(skipped + [run(9, 9)], attempts))


def test_recent_rerun_of_a_lower_numbered_run_refuses_admission():
    newer, rerun = run(9, 9), run(8, 8, attempts=2)
    assert not decide(Api([newer, rerun], {(9, 1): jobs(70), (8, 2): jobs(5)}))


def test_old_run_attempt_still_checks_newer_runs_and_its_own_prior_attempt():
    assert not decide(Api([run(11, 11)], {(11, 1): jobs(5)}), current=(8, 2))
    assert not decide(Api([run(8, 8, attempts=2)], {(8, 1): jobs(5)}), current=(8, 2))


def test_history_bound_refuses_admission(monkeypatch):
    monkeypatch.setattr(sweep_spacing, "MAX_ATTEMPTS", 1)
    with pytest.raises(ValueError, match="attempt history reached"):
        decide(Api([run(9, 9, attempts=2)]))


def test_a_run_shifting_between_pages_refuses_admission():
    ids = range(100, 100 + sweep_spacing.PAGE_SIZE)
    skipped = [run(n, n) for n in ids]
    api = Api(skipped + [run(9, 9)], {(n, 1): [] for n in ids} | {(9, 1): jobs(5)})
    recent_queries = []

    def shifting(url):
        query = parse_qs(urlsplit(url).query)
        if "created" in query:
            recent_queries.append(query)
            if query.get("page") == ["2"]:
                # Deleting a skipped row moved the earlier sweep onto the page already read.
                api.runs.pop(0)
        return api(url)

    with pytest.raises(ValueError, match="workflow_runs history is incomplete"):
        decide(shifting)
    assert len(recent_queries) == 1


def test_repeated_run_rows_refuse_admission_even_when_the_count_matches():
    api = Api([run(9, 9), run(9, 9)], {(9, 1): []})
    with pytest.raises(ValueError, match="repeated workflow_runs history rows"):
        decide(api)


def test_repeated_job_rows_refuse_admission_even_when_the_count_matches():
    skipped = jobs(5, "skipped")
    api = Api([run(9, 9)], {(9, 1): skipped + skipped})
    with pytest.raises(ValueError, match="repeated jobs history rows"):
        decide(api)


def test_short_run_page_with_unread_results_refuses_admission():
    api = Api()

    def truncated(path):
        if urlsplit(path).path == RUNS:
            return {"workflow_runs": [], "total_count": 1}
        return api(path)

    with pytest.raises(ValueError, match="workflow_runs history is incomplete"):
        decide(truncated)


def test_short_job_page_with_unread_results_refuses_admission():
    api = Api([run(9, 9)], {(9, 1): []})

    def truncated(path):
        if "/attempts/1/jobs" in path:
            return {"jobs": [], "total_count": 1}
        return api(path)

    with pytest.raises(ValueError, match="jobs history is incomplete"):
        decide(truncated)


def test_a_tree_with_a_prior_sweep_does_not_get_a_duplicate():
    assert not decide(Api(same_tree=[run(8, 8)], attempts={(8, 1): jobs(180)}))


def test_main_reads_the_workflow_runs_with_the_run_token(monkeypatch, tmp_path):
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        reply = {"created_at": stamp(0)} if request.full_url.endswith("/runs/10") else {"workflow_runs": [], "total_count": 0}
        return io.BytesIO(json.dumps(reply).encode())

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    output = tmp_path / "output"
    monkeypatch.setattr(sweep_spacing, "datetime", Clock)
    monkeypatch.setattr(sweep_spacing.urllib.request, "urlopen", urlopen)
    for name, value in {"GITHUB_API_URL": "https://api.example.test", "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "synthetic-token", "GITHUB_RUN_ID": "10", "GITHUB_RUN_ATTEMPT": "1",
                        "GITHUB_SHA": SHA, "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(name, value)
    sweep_spacing.main()
    assert output.read_text() == "sweep=true\n"
    assert len(requests) == 3
    for request, timeout in requests:
        assert request.full_url.startswith("https://api.example.test/repos/example/repo/actions/")
        assert request.get_header("Authorization") == "Bearer synthetic-token"
        assert 0 < timeout <= 15

    output.unlink()
    def unavailable(request, timeout):
        raise URLError("unavailable")

    monkeypatch.setattr(sweep_spacing.urllib.request, "urlopen", unavailable)
    with pytest.raises(SystemExit, match="could not be verified"):
        sweep_spacing.main()
    assert not output.exists()
