"""Report how long this CI run's jobs waited for a runner once GitHub queued them.

GitHub creates a matrix job when max-parallel lets it start, so `started_at - created_at` measures pickup from the
moment a job is eligible, not time spent waiting for its wave.
"""

from datetime import datetime
import json
import math
import os
from pathlib import Path
import urllib.request

PICKUP_CAP_SECONDS = 30
SUITES = ("Unit", "Browser")


def moment(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def pickups(jobs):
    """Pickup seconds per suite for every job that has started."""
    rows = {}
    for job in jobs:
        if job.get("created_at") and job.get("started_at"):
            label = job["name"].partition(" / ")[0]
            if label == "Pull request unit tests":
                suite = "Unit"
            else:
                suite = next((name for name in SUITES if label.startswith(name + " (")), "Other")
            rows.setdefault(suite, []).append((moment(job["started_at"]) - moment(job["created_at"])).total_seconds())
    return rows


def percentile(values, share):
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def report(rows):
    lines = [f"Runner pickup from job creation (cap {PICKUP_CAP_SECONDS} s)", "",
             "| Jobs | Count | p50 s | p95 s | Max s | Over cap |", "| --- | --- | --- | --- | --- | --- |"]
    for suite in sorted(rows, key=lambda name: (name == "Other", name)):
        values = rows[suite]
        over = sum(value > PICKUP_CAP_SECONDS for value in values)
        lines.append(f"| {suite} | {len(values)} | {percentile(values, 0.5):.0f} | {percentile(values, 0.95):.0f} "
                     f"| {max(values):.0f} | {over} |")
    return "\n".join(lines) + "\n"


def run_jobs(repository, run, attempt, token):
    jobs, page = [], 1
    while True:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/actions/runs/{run}/attempts/{attempt}/jobs"
            f"?per_page=100&page={page}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=20) as response:
            batch = json.load(response)["jobs"]
        jobs += batch
        if len(batch) < 100:
            return jobs
        page += 1


def main():
    jobs = run_jobs(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"],
                    os.environ["GITHUB_RUN_ATTEMPT"], os.environ["GH_TOKEN"])
    text = report(pickups(jobs))
    print(text)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write(text)


if __name__ == "__main__":
    main()
