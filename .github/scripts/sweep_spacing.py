"""Read workflow attempt history before admitting an hourly browser sweep."""
from datetime import datetime, timedelta, timezone
import json
import os
import time
import urllib.parse
import urllib.request

SPACING = timedelta(hours=1)
WORKFLOW = "main-browser-sweep.yml"
SPACING_JOB = "Check browser sweep spacing"
START_STEP = "Start the sweep"
PAGE_SIZE = 100
MAX_ATTEMPTS = 20
HISTORY_SECONDS = 120


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("GitHub sweep timestamp has no time zone")
    return parsed.astimezone(timezone.utc)


def complete_page(api, path, key, **query):
    # Offset pagination can silently miss a run if GitHub's history changes between requests.
    params = urllib.parse.urlencode(dict(query, per_page=PAGE_SIZE))
    response = api(f"{path}?{params}")
    rows, total = response[key], response["total_count"]
    if not isinstance(rows, list) or type(total) is not int or total != len(rows) or total > PAGE_SIZE:
        raise ValueError(f"GitHub {key} history is incomplete")
    identities = set()
    for row in rows:
        identity = row["id"]
        if type(identity) is not int or identity < 1:
            raise ValueError(f"Invalid GitHub {key} history row ID")
        if identity in identities:
            raise ValueError(f"GitHub returned repeated {key} history rows")
        identities.add(identity)
    return rows


def sweep_starts(api, runs, current, since):
    for run in runs:
        run_id = run["id"]
        if since is not None and timestamp(run["updated_at"]) < since:
            continue
        attempt = run["run_attempt"]
        if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
            raise ValueError("GitHub run attempt history reached the sweep read limit")
        for number in range(attempt, 0, -1):
            if (run_id, number) == current:
                continue
            path = f"actions/runs/{run_id}/attempts/{number}/jobs"
            for job in complete_page(api, path, "jobs"):
                if job["name"] == SPACING_JOB:
                    for step in job["steps"]:
                        if step["name"] == START_STEP and step["conclusion"] == "success":
                            yield timestamp(step["started_at"])


def decide(api, current, *, now, sha):
    """Refuse when any recent attempt started a sweep or this tree has already started one."""
    run = api(f"actions/runs/{current[0]}")
    if timestamp(run["created_at"]) < now - SPACING:
        return False  # A newer push or scheduled run can pick up the branch instead.
    path = f"actions/workflows/{WORKFLOW}/runs"
    since = now - SPACING
    # Admission only runs for recent events and its job is capped well below an hour. The third hour
    # includes jobs that crossed the freshness boundary between this read and the start step.
    window = f"{(now - 3 * SPACING).isoformat(timespec='seconds')}..{now.isoformat(timespec='seconds')}"
    history = complete_page(api, path, "workflow_runs", created=window)
    if any(start > since for start in sweep_starts(api, history, current, since)):
        return False
    same_tree = complete_page(api, path, "workflow_runs", head_sha=sha)
    return next(sweep_starts(api, same_tree, current, None), None) is None


def github_api(path, *, deadline):
    timeout = min(15, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("GitHub sweep history read exceeded its time limit")
    url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                                   "Accept": "application/vnd.github+json",
                                                   "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def main():
    deadline = time.monotonic() + HISTORY_SECONDS
    current = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    try:
        sweep = decide(lambda path: github_api(path, deadline=deadline), current,
                       now=datetime.now(timezone.utc), sha=os.environ["GITHUB_SHA"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"Sweep admission refused: GitHub history could not be verified ({type(error).__name__})") from None
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"sweep={str(sweep).lower()}\n")


if __name__ == "__main__":
    main()
