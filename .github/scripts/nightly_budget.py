"""Check the available job budget before starting the scheduled CI matrix."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
from time import monotonic

# ponytail: measured, not documented. GitHub documents 20 to 500 concurrent standard hosted jobs by plan
# (https://docs.github.com/en/actions/reference/limits, "Job concurrency limits for GitHub-hosted runners").
# From 7 Dec 03:00 to 8 Dec 09:00 UTC (issue 3173), at most 160 jobs of this repository ran at once, and jobs below
# their matrix caps waited minutes for a runner while 151 to 160 ran. The census counts only this repository, so the
# limit is that peak less a margin for jobs in other organisation repositories. Upgrade path: when the owner's
# organisation settings or Support confirm the account limit and other repositories' use, switch to that value.
MEASURED_JOB_PEAK = 160
OTHER_REPOSITORY_MARGIN = 10
JOB_LIMIT = MEASURED_JOB_PEAK - OTHER_REPOSITORY_MARGIN
# Static checks plus one Unit and one Browser job per shard in ci/bootstrap-settings.json.
NIGHTLY_JOBS = 87
CENSUS_SECONDS = 40
CONCURRENT_READS = 8


def can_start(running):
    return JOB_LIMIT - running >= NIGHTLY_JOBS


def github_ids(repository, resource, query, *, deadline):
    timeout = min(30, deadline - monotonic())
    if timeout <= 0:
        raise TimeoutError("The nightly capacity census exceeded its time limit")
    result = subprocess.check_output(
        ["gh", "api", "--method", "GET", "--paginate", "--jq", query,
         f"repos/{repository}/actions/{resource}"],
        text=True, stderr=subprocess.PIPE, timeout=timeout,
    )
    return {int(line) for line in result.splitlines()}


def running_jobs(repository):
    # Reserve time in the hosted job for checkout and runner finalization.
    deadline = monotonic() + CENSUS_SECONDS
    runs = github_ids(repository, "runs?status=in_progress&per_page=100", ".workflow_runs[].id", deadline=deadline)
    if len(runs) >= 1000:
        raise ValueError("The workflow run query reached its result limit")

    def jobs_for_run(run):
        return github_ids(repository, f"runs/{run}/jobs?filter=latest&per_page=100",
                          '.jobs[] | select(.status == "in_progress") | .id', deadline=deadline)

    jobs = set()
    with ThreadPoolExecutor(max_workers=CONCURRENT_READS) as reads:
        for job_ids in reads.map(jobs_for_run, sorted(runs)):
            jobs.update(job_ids)
    return len(jobs)


def main():
    admitted = False
    running = None
    started = monotonic()
    try:
        running = running_jobs(os.environ["GITHUB_REPOSITORY"])
    except (subprocess.TimeoutExpired, TimeoutError):
        message = "Nightly capacity check failed: the current job budget read timed out."
    except (subprocess.SubprocessError, OSError, ValueError):
        message = "Nightly capacity check failed: could not read the current job budget."
    else:
        admitted = can_start(running)
        action = "admitted" if admitted else "skipped"
        message = f"Nightly {action}: {running} running jobs, {NIGHTLY_JOBS} free slots required."
    message += f" Census read took {monotonic() - started:.1f} seconds."
    print(message)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"admitted={str(admitted).lower()}\nreason={message}\n")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write(message + "\n")
    if running is None:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
