"""Fetch this workflow run's artifacts without the download action's shutdown delay."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

ARCHIVE_SECONDS = 60
ARCHIVE_BYTES_PER_SECOND = 2_000_000
ARCHIVE_MAX_SECONDS = 120
LIST_SECONDS = 30
REPORT = re.compile(r"ci-test-([1-9][0-9]*)-[a-z]+-[1-9][0-9]*-[1-9][0-9]*")
INPUT = re.compile(r"ci-(?:browser|web|plan)-[1-9][0-9]*")
HTTP_ERROR = re.compile(rb"^gh: (?:HTTP ([45][0-9]{2})|[^\r\n]* \(HTTP ([45][0-9]{2})\))\r?$", re.MULTILINE)


def api_failure(action, error, seconds):
    if isinstance(error, subprocess.TimeoutExpired):
        return SystemExit(f"{action} timed out after {seconds}s")
    # CLI diagnostics may contain signed archive URLs. Emit only the numeric status.
    match = HTTP_ERROR.search(error.stderr or b"")
    status = f", HTTP {(match[1] or match[2]).decode('ascii')}" if match else ""
    return SystemExit(f"{action} failed (GitHub CLI exit status {error.returncode}{status})")


def download(repo, run, destinations, reports, report_attempt, scratch, unpack, *, report_suite=None):
    command = ["gh", "api", "--hostname", "github.com", "--method", "GET"]
    try:
        pages = json.loads(subprocess.check_output(
            [*command, "--paginate", "--slurp", f"repos/{repo}/actions/runs/{run}/artifacts?per_page=100"],
            timeout=LIST_SECONDS, stderr=subprocess.PIPE,
        ))
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        raise api_failure("GitHub run artifact listing", error, LIST_SECONDS) from None

    prefix = f"ci-test-{report_attempt}-" if report_attempt else "ci-test-"
    if report_suite is not None:
        prefix = f"ci-test-{report_attempt or '[0-9]+'}-{report_suite}-"
    report_prefix = re.compile(prefix)
    artifacts = [row for page in pages for row in page["artifacts"]
                 if row["name"] in destinations or reports is not None and report_prefix.match(row["name"])]
    names = {row["name"] for row in artifacts}
    if (not destinations.keys() <= names or reports is not None and not names
            or len(names) != len(artifacts) or len({row["id"] for row in artifacts}) != len(artifacts)):
        raise SystemExit("Missing or duplicate run artifacts")
    for row in artifacts:
        name, artifact_id, digest = row["name"], row["id"], row.get("digest")
        size = row.get("size_in_bytes")
        if (name not in destinations and not REPORT.fullmatch(name)
                or type(artifact_id) is not int or artifact_id < 1 or row["expired"] is not False
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or type(size) is not int or size < 1):
            raise SystemExit("Invalid run artifact metadata")

    def fetch(row):
        artifact_id = row["id"]
        archive = scratch / f"{artifact_id}.zip"
        size = row["size_in_bytes"]
        rate = ARCHIVE_BYTES_PER_SECOND
        limit = min(ARCHIVE_MAX_SECONDS, max(ARCHIVE_SECONDS, (size + rate - 1) // rate))
        started = monotonic()
        try:
            with archive.open("wb") as output:
                subprocess.run([*command, f"repos/{repo}/actions/artifacts/{artifact_id}/zip"],
                               stdout=output, stderr=subprocess.PIPE, timeout=limit, check=True)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            raise api_failure(f"Run artifact {artifact_id} download", error, limit) from None
        finally:
            if archive.is_file():
                received = archive.stat().st_size
                elapsed = monotonic() - started
                label = "Browser archive" if row["name"].startswith("ci-browser-") else row["name"]
                print(f"{label} download: {received} of {size} bytes in {elapsed:.2f}s "
                      f"(limit {limit}s)", flush=True)
        digest = row["digest"]
        return {"id": artifact_id, "path": archive, "sha256": digest[7:], "github_digest": digest}

    with ThreadPoolExecutor(max_workers=8) as pool:
        captures = list(pool.map(fetch, artifacts))
    unpack({"artifacts": captures}, scratch)
    targets = {row["name"]: destinations[row["name"]] if row["name"] in destinations else reports / row["name"]
               for row in artifacts}
    for row in artifacts:
        source = scratch / str(row["id"])
        target = targets[row["name"]].absolute()
        if (not source.is_dir() or not any(path.is_file() for path in source.rglob("*"))
                or target.resolve() != target or target.exists()):
            raise SystemExit("Empty run artifact or unsafe extraction destination")
    for row in artifacts:
        target = targets[row["name"]]
        target.parent.mkdir(parents=True, exist_ok=True)
        (scratch / str(row["id"])).rename(target)
    return [row["name"] for row in artifacts]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-controls", type=Path, required=True)
    parser.add_argument("--artifact", action="append", nargs=2, default=[])
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--report-suite", choices=("browser", "unit"))
    args = parser.parse_args()
    if bool(args.artifact) == bool(args.reports):
        parser.error("Specify named inputs or a shard report directory")
    if args.report_suite is not None and args.reports is None:
        parser.error("--report-suite requires --reports")
    destinations = {name: Path(path) for name, path in args.artifact}
    if len(destinations) != len(args.artifact) or any(not INPUT.fullmatch(name) for name in destinations):
        parser.error("Invalid or duplicate named artifact")
    repo, run = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        not re.fullmatch(r"[1-9][0-9]*", value) for value in (run, attempt)
    ):
        parser.error("Invalid GitHub run identity")
    trusted = args.trusted_controls.resolve() / ".github/scripts"
    sys.path.insert(0, str(trusted))
    from cut_root_measurements import unpack

    report_attempt = None if (trusted / "latest_reports.py").is_file() else attempt
    try:
        with TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
            names = download(repo, run, destinations, args.reports, report_attempt, Path(folder), unpack,
                             report_suite=args.report_suite)
    except (KeyError, OSError, TypeError, ValueError) as error:
        raise SystemExit(f"Run artifact transfer failed ({type(error).__name__})") from None
    if args.reports:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("names=" + ",".join(names), file=output)
    print(f"Verified {len(names)} run artifact(s)")


if __name__ == "__main__":
    main()
