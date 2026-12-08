"""Start a main browser sweep no sooner than SPACING after the previous sweep started, on the newest push only.

Writes sweep=true or sweep=false to GITHUB_OUTPUT. If the earlier runs cannot be read, it sweeps now.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import time
import urllib.request

# ponytail: one sweep per hour keeps the 39-job sweep from adding to the PR runner queue, at the cost of up to
# about 2 h from a push to its sweep verdict. Shorten it when runner pickup allows; the job timeout must exceed it.
SPACING = timedelta(minutes=60)
WORKFLOW = "main-browser-sweep.yml"
SWEEP_JOBS = "Main browser sweep / "
WAITING = {"queued", "pending", "waiting", "requested"}
READ_ERRORS = (OSError, ValueError, KeyError, TypeError)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def recent_runs(api):
    return api(f"actions/workflows/{WORKFLOW}/runs?branch=main&event=push&per_page=50")["workflow_runs"]


def last_sweep_start(api, runs, current):
    """When the newest earlier run's sweep jobs started, or None if no earlier run swept."""
    for run in runs:
        if run["run_number"] >= current:
            continue
        jobs = api(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        starts = [timestamp(job["started_at"]) for job in jobs
                  if job["name"].startswith(SWEEP_JOBS) and job.get("conclusion") != "skipped" and job.get("started_at")]
        if starts:
            return min(starts)
    return None


def decide(api, current, *, now, sleep):
    """Return True to sweep this run's commit, False to hand a full wait over to a newer waiting push.

    Only a run that waited hands over, so a continuous push stream hands over at most once between sweeps.
    """
    try:
        started = last_sweep_start(api, recent_runs(api), current)
    except READ_ERRORS as error:
        print(f"::warning::Previous sweep unreadable ({type(error).__name__}); sweeping now")
        return True
    wait = 0 if started is None else (started + SPACING - now()).total_seconds()
    if wait > 0:
        print(f"Previous sweep started {started.isoformat()}; waiting {round(wait)} s")
        sleep(wait)
    else:
        return True
    try:
        newer = any(run["run_number"] > current and run["status"] in WAITING for run in recent_runs(api))
    except READ_ERRORS as error:
        print(f"::warning::Pending sweeps unreadable ({type(error).__name__}); sweeping now")
        return True
    if newer:
        print("A newer push is waiting; it sweeps the newest commit instead")
    return not newer


def github_api(path):
    url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                                   "Accept": "application/vnd.github+json",
                                                   "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main():
    sweep = decide(github_api, int(os.environ["GITHUB_RUN_NUMBER"]),
                   now=lambda: datetime.now(timezone.utc), sleep=time.sleep)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"sweep={str(sweep).lower()}\n")


if __name__ == "__main__":
    main()
