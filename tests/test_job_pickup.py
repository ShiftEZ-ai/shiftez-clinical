"""Runner pickup is measured from each job's creation, per suite, against the 30 s cap."""
import io
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import job_pickup


def job(name, created, started):
    return {"name": name, "created_at": f"2026-12-08T02:00:{created:02}Z",
            "started_at": started and f"2026-12-08T02:{started // 60:02}:{started % 60:02}Z"}


def test_pickup_is_started_less_created_per_suite_and_skips_unstarted_jobs():
    jobs = [job("Unit (1/34, run 1) / Tests", 0, 5), job("Unit (2/34, run 1) / Tests", 0, 45),
            job("Pull request unit tests / unit", 0, 35),
            job("Browser (1/52, run 1) / Tests", 10, 70), job("Static", 0, 2), job("ci-gate", 0, None)]
    assert job_pickup.pickups(jobs) == {"Unit": [5.0, 45.0, 35.0], "Browser": [60.0], "Other": [2.0]}


def test_report_gives_percentiles_and_jobs_over_the_cap():
    rows = {"Unit": [float(value) for value in range(1, 21)], "Other": [2.0]}
    text = job_pickup.report(rows)
    assert "| Unit | 20 | 10 | 19 | 20 | 0 |" in text
    assert "| Other | 1 | 2 | 2 | 2 | 0 |" in text
    assert text.index("| Unit") < text.index("| Other")
    assert "| Browser | 2 | 31 | 90 | 90 | 2 |" in job_pickup.report({"Browser": [31.0, 90.0]})


def test_run_jobs_reads_every_page_of_the_run_attempt():
    pages = [[job(f"Unit ({index}/150, run 1) / Tests", 0, 1) for index in range(100)], [job("Static", 0, 1)]]
    requests = []

    def urlopen(request, timeout):
        requests.append(request.full_url)
        return io.BytesIO(json.dumps({"jobs": pages[len(requests) - 1]}).encode())

    with patch.object(job_pickup.urllib.request, "urlopen", side_effect=urlopen):
        assert len(job_pickup.run_jobs("example/repo", "7", "2", "token")) == 101
    base = "https://api.github.com/repos/example/repo/actions/runs/7/attempts/2/jobs?per_page=100&page="
    assert requests == [base + "1", base + "2"]
