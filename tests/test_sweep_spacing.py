"""Main browser sweeps start at most once per SPACING and sweep only the newest push."""
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import urllib.error

spec = importlib.util.spec_from_file_location(
    "sweep_spacing", Path(__file__).resolve().parents[1] / ".github/scripts/sweep_spacing.py")
sweep_spacing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweep_spacing)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
RUNS = "actions/workflows/main-browser-sweep.yml/runs?branch=main&event=push&per_page=50"


def stamp(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")


def sweep_jobs(minutes_ago, conclusion="success"):
    return [{"name": "Space main browser sweeps", "started_at": stamp(minutes_ago + 30), "conclusion": "success"},
            {"name": "Main browser sweep / Checks", "started_at": stamp(minutes_ago), "conclusion": conclusion},
            {"name": "Main browser sweep / Browser (1/36, run 1) / browser", "started_at": stamp(minutes_ago - 2),
             "conclusion": conclusion}]


class Api:
    def __init__(self, runs, jobs, fail=()):
        self.runs, self.jobs, self.fail, self.paths = runs, jobs, set(fail), []

    def __call__(self, path):
        self.paths.append(path)
        if path in self.fail:
            raise urllib.error.URLError("unavailable")
        if path == RUNS:
            return {"workflow_runs": self.runs}
        return {"jobs": self.jobs[int(path.split("/")[2])]}


def decide(api, current=10):
    waits = []
    result = sweep_spacing.decide(api, current, now=lambda: NOW, sleep=waits.append)
    return result, waits


def test_waits_until_an_hour_after_the_previous_sweep_started():
    runs = [{"id": 10, "run_number": 10, "status": "in_progress"}, {"id": 9, "run_number": 9, "status": "completed"}]
    result, waits = decide(Api(runs, {9: sweep_jobs(20)}))
    assert (result, waits) == (True, [40 * 60])


def test_runs_without_sweep_jobs_are_skipped_and_an_old_sweep_needs_no_wait():
    runs = [{"id": 9, "run_number": 9, "status": "completed"}, {"id": 8, "run_number": 8, "status": "completed"},
            {"id": 7, "run_number": 7, "status": "completed"}]
    skipped = [{"name": "Space main browser sweeps", "started_at": stamp(5), "conclusion": "success"},
               {"name": "Main browser sweep / Checks", "started_at": stamp(4), "conclusion": "skipped"}]
    api = Api(runs, {9: [], 8: skipped, 7: sweep_jobs(90)})
    assert decide(api) == (True, [])
    assert api.paths[1:4] == ["actions/runs/9/jobs?per_page=100", "actions/runs/8/jobs?per_page=100",
                              "actions/runs/7/jobs?per_page=100"]


def test_the_current_and_newer_runs_never_count_as_the_previous_sweep():
    runs = [{"id": 11, "run_number": 11, "status": "completed"}, {"id": 10, "run_number": 10, "status": "in_progress"}]
    api = Api(runs, {11: sweep_jobs(5), 10: sweep_jobs(1)})
    assert decide(api) == (True, [])
    assert not any("/jobs" in path for path in api.paths)


def test_a_newer_waiting_push_sweeps_instead():
    for status in sorted(sweep_spacing.WAITING):
        runs = [{"id": 11, "run_number": 11, "status": status}, {"id": 9, "run_number": 9, "status": "completed"}]
        assert decide(Api(runs, {9: sweep_jobs(20)})) == (False, [40 * 60])


def test_a_run_that_did_not_wait_sweeps_even_with_a_newer_push_waiting():
    runs = [{"id": 11, "run_number": 11, "status": "pending"}, {"id": 9, "run_number": 9, "status": "completed"}]
    assert decide(Api(runs, {9: sweep_jobs(70)})) == (True, [])
    assert decide(Api(runs, {9: []})) == (True, [])


def test_a_continuous_push_stream_still_sweeps_about_hourly():
    """A push every 5 min keeps a newer run pending; one hand-over at most still sweeps each hour."""
    push, sweep_minutes, end = timedelta(minutes=5), timedelta(minutes=35), NOW + timedelta(hours=12)
    clock, swept, finished, current = {"now": NOW}, {}, set(), 1

    def pushed():
        return int((clock["now"] - NOW) / push) + 1

    def api(path):
        if path == RUNS:
            newest = pushed()
            return {"workflow_runs": [
                {"id": n, "run_number": n,
                 "status": "pending" if n == newest and n > current else "in_progress" if n == current
                 else "completed"} for n in range(newest, 0, -1)]}
        run = int(path.split("/")[2])
        started = swept[run].isoformat().replace("+00:00", "Z") if run in swept else None
        return {"jobs": [{"name": "Main browser sweep / Checks", "started_at": started, "conclusion": "success"}]
                if started else []}

    def advance(seconds):
        clock["now"] += timedelta(seconds=seconds)

    while clock["now"] < end:
        if sweep_spacing.decide(api, current, now=lambda: clock["now"], sleep=advance):
            swept[current] = clock["now"]
            clock["now"] += sweep_minutes
        finished.add(current)
        current = max(pushed(), current + 1)
        clock["now"] = max(clock["now"], NOW + push * (current - 1))
    starts = sorted(swept.values())
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert len(starts) >= 11
    assert all(sweep_spacing.SPACING <= gap <= 2 * sweep_spacing.SPACING for gap in gaps)
    assert len(finished) > len(starts)


def test_unreadable_history_sweeps_now():
    assert decide(Api([], {}, fail={RUNS})) == (True, [])
    runs = [{"id": 9, "run_number": 9, "status": "completed"}]
    assert decide(Api(runs, {}, fail={"actions/runs/9/jobs?per_page=100"})) == (True, [])
    assert decide(Api([{"id": 9, "run_number": 9}], {9: sweep_jobs(10)})) == (True, [50 * 60])


def test_main_reads_the_workflow_runs_with_the_run_token(monkeypatch, tmp_path):
    requests = []

    def urlopen(request, timeout):
        requests.append((request, timeout))
        return io.BytesIO(json.dumps({"workflow_runs": []}).encode())

    output = tmp_path / "output"
    monkeypatch.setattr(sweep_spacing.urllib.request, "urlopen", urlopen)
    for name, value in {"GITHUB_API_URL": "https://api.example.test", "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "token-value", "GITHUB_RUN_NUMBER": "10", "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(name, value)
    sweep_spacing.main()
    assert output.read_text() == "sweep=true\n"
    request, timeout = requests[0]
    assert (request.full_url, timeout) == ("https://api.example.test/repos/example/repo/" + RUNS, 30)
    assert request.get_header("Authorization") == "Bearer token-value"
