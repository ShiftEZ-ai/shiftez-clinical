"""Fetch this workflow run's artifacts without the download action's shutdown delay."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import errno
from http.client import HTTPException, IncompleteRead
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
from ssl import SSLError
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from zipfile import BadZipFile
from zlib import error as ZipDataError

ARCHIVE_SECONDS = 60
ARCHIVE_BYTES_PER_SECOND = 2_000_000
ARCHIVE_MAX_SECONDS = 120
ARCHIVE_MAX_BYTES = 2_000_000_000
LIST_SECONDS = 30
LIST_MAX_BYTES = 8_000_000
MAX_PAGES = 20
ATTEMPTS = 3
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
REPORT = re.compile(r"ci-test-([1-9][0-9]*)-([a-z]+)-([1-9][0-9]*)-([1-9][0-9]*)")
INPUT = re.compile(r"ci-(?:browser|web|plan)-[1-9][0-9]*")
BROWSER_BUNDLE_FIELDS = {"run_id", "artifact_attempt", "artifact_id", "artifact_digest", "candidate_sha", "plan_sha256"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ID = re.compile(r"[1-9][0-9]*")
HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
AUTHORITY = re.compile(rf"{HOST_LABEL}(?:\.{HOST_LABEL})*(?::[0-9]+)?")
LINK = re.compile(r"<([^>]+)>([^<]*)")
LINK_REL = re.compile(r';\s*rel\s*=\s*(?:"([^"]+)"|([^\s;,]+))', re.IGNORECASE)


class GitHubRequestError(OSError):
    """A request failure safe to report without response text or signed URLs."""


class BrowserBundleError(ValueError):
    """A browser evidence failure with a fixed, public-safe diagnostic."""


def repository_ok(repo):
    return (isinstance(repo, str) and REPOSITORY.fullmatch(repo) is not None
            and not {".", ".."}.intersection(repo.split("/")))


def https_origin(url):
    if not url.startswith("https://") or re.search(r"[^!-~]|[\\#]", url):
        raise ValueError("Expected an HTTPS URL")
    try:
        parts = urlsplit(url)
        if not AUTHORITY.fullmatch(parts.netloc.lower()):
            raise ValueError
        port = parts.port
        if port == 0:
            raise ValueError
    except ValueError:
        raise ValueError("Invalid HTTPS host") from None
    return parts.hostname, port or 443


def remaining_time(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class HTTPSRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            same_origin = https_origin(newurl) == https_origin(req.full_url)
        except ValueError:
            raise GitHubRequestError("failed (unsafe redirect)") from None
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if not same_origin:
            redirected.remove_header("Authorization")
        return redirected

    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("Location") or headers.get("URI")
        if not location:
            return
        # Closing the redirect response avoids urllib's unbounded read of its body.
        with fp:
            followed = getattr(req, "redirect_count", 0)
            if followed >= self.max_redirections:
                raise GitHubRequestError("failed (too many redirects)")
            try:
                target = urljoin(req.full_url, location)
            except ValueError:
                raise GitHubRequestError("failed (unsafe redirect)") from None
            redirected = self.redirect_request(req, fp, code, msg, headers, target)
        redirected.redirect_count = followed + 1
        redirected.deadline = req.deadline
        return self.parent.open(redirected, timeout=remaining_time(req.deadline))

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def retry_delay(value, attempt):
    if value:
        try:
            if re.fullmatch(r"[0-9]+", value):
                return min(5, int(value))
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0, min(5, (date - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass
    return 0.25 * 2**attempt


def copy_body(response, output, max_bytes, deadline):
    length = response.headers.get("Content-Length")
    if length is not None:
        if not re.fullmatch(r"[0-9]+", length):
            raise ValueError("Invalid GitHub response length")
        length = int(length)
        if length > max_bytes:
            raise ValueError("GitHub response exceeds its size limit")
    received = 0
    while True:
        remaining_time(deadline)
        block = response.read1(min(64 * 1024, max_bytes - received + 1))
        remaining_time(deadline)
        if not block:
            break
        received += len(block)
        if received > max_bytes:
            raise ValueError("GitHub response exceeds its size limit")
        try:
            output.write(block)
        except OSError:
            raise GitHubRequestError("failed (could not write response)") from None
    if length is not None and received != length:
        raise IncompleteRead(b"", length - received)
    return received


class GitHubBody(bytes):
    """Response bytes with the next page URL when GitHub supplies one."""

    def __new__(cls, body, next_url):
        value = super().__new__(cls, body)
        value.next_url = next_url
        return value


class GitHubAPI:
    def __init__(self, repo):
        if not repository_ok(repo):
            raise ValueError("Invalid GitHub repository")
        base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
        self.origin = https_origin(base)
        if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", urlsplit(base).path) or "?" in base:
            raise ValueError("Invalid GitHub API base URL")
        self.repository_url = f"{base.rstrip('/')}/repos/{repo}"
        self.actions = self.repository_url + "/actions/"
        token = os.getenv("GH_TOKEN", "").strip() or os.getenv("GITHUB_TOKEN", "").strip()
        if not token or not re.fullmatch(r"[!-~]+", token):
            raise ValueError("A GitHub API token is required")
        self.headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "shiftez-ci",
        }

    def get(self, url, output, *, seconds, max_bytes, archive_size=None):
        if https_origin(url) != self.origin:
            raise ValueError("GitHub request URL is outside the API origin")
        # Each listing attempt gets its usual timeout. An archive shares its budget across retries.
        archive_deadline = monotonic() + seconds if archive_size is not None else None
        timeout_detail = f"timed out after {seconds}s"
        opener = request.build_opener(HTTPSRedirect())
        for attempt in range(ATTEMPTS):
            output.seek(0)
            output.truncate()
            req = request.Request(url, headers=self.headers, method="GET")
            req.deadline = monotonic() + seconds if archive_deadline is None else archive_deadline
            retry_after = None
            try:
                timeout = seconds if archive_deadline is None else remaining_time(archive_deadline)
                with opener.open(req, timeout=timeout) as response:
                    received = copy_body(response, output, max_bytes, req.deadline)
                    if archive_size is None or received == archive_size:
                        return response.geturl(), response.headers
                detail = f"incomplete ({received} of {archive_size} bytes)"
            except GitHubRequestError:
                raise
            except HTTPError as error:
                error.close()
                detail = f"failed (HTTP {error.code})"
                if error.code not in RETRY_STATUS:
                    raise GitHubRequestError(detail) from None
                retry_after = error.headers.get("Retry-After") if error.headers else None
            except (OSError, HTTPException) as error:
                reason = error.reason if isinstance(error, URLError) else error
                if isinstance(reason, SSLError):
                    raise GitHubRequestError("failed (TLS error)") from None
                detail = timeout_detail if isinstance(reason, TimeoutError) else "failed (transport error)"
            if archive_deadline is not None and monotonic() >= archive_deadline:
                raise GitHubRequestError(timeout_detail) from None
            if attempt + 1 == ATTEMPTS:
                raise GitHubRequestError(detail) from None
            delay = retry_delay(retry_after, attempt)
            if archive_deadline is not None and monotonic() + delay >= archive_deadline:
                raise GitHubRequestError(f"{detail}; retry would exceed the {seconds}s download budget") from None
            sleep(delay)

    def read(self, url, *, seconds, max_bytes=LIST_MAX_BYTES):
        body = BytesIO()
        response_url, headers = self.get(url, body, seconds=seconds, max_bytes=max_bytes)
        links = []
        for header in headers.get_all("Link", ()):
            for target, attrs in LINK.findall(header):
                if any("next" in (quoted or unquoted).lower().split() for quoted, unquoted in LINK_REL.findall(attrs)):
                    links.append(target)
        if len(links) > 1:
            raise ValueError("Ambiguous GitHub next page")
        next_url = urljoin(response_url, links[0]) if links else None
        if next_url is not None and https_origin(next_url) != self.origin:
            raise ValueError("GitHub next page is outside the API origin")
        return GitHubBody(body.getvalue(), next_url) if next_url is not None else body.getvalue()


def pages(first, read):
    url, seen = first, set()
    for _ in range(MAX_PAGES):
        if url in seen:
            raise ValueError("GitHub pagination repeated a page")
        seen.add(url)
        body = read(url)
        yield body
        url = getattr(body, "next_url", None)
        if url is None:
            return
    raise ValueError("GitHub pagination exceeded its page limit")


def list_rows(page, field, decode=json.loads):
    rows = decode(page)[field]
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("Invalid GitHub page")
    return rows


def read_browser_bundle(raw, *, run, attempt, plan_attempt, candidate, seal):
    bundle = json.loads(raw)
    if (not isinstance(bundle, dict) or bundle.keys() != BROWSER_BUNDLE_FIELDS
            or not all(isinstance(value, str) for value in bundle.values())
            or not all(ID.fullmatch(value) for value in (bundle["artifact_id"], bundle["artifact_attempt"], plan_attempt))
            or not int(plan_attempt) <= int(bundle["artifact_attempt"]) <= int(attempt)
            or bundle["run_id"] != run or bundle["candidate_sha"] != candidate or bundle["plan_sha256"] != seal
            or not re.fullmatch(r"[0-9a-f]{40}", candidate)
            or not all(re.fullmatch(r"[0-9a-f]{64}", value) for value in (seal, bundle["artifact_digest"]))):
        raise BrowserBundleError("Browser bundle identity differs from the selected run, attempt or plan")
    return bundle


def browser_bundle_name(bundle):
    return "ci-browser-" + bundle["artifact_attempt"]


def require_browser_bundle_artifact(rows, bundle):
    matches = [row for row in rows if row["name"] == browser_bundle_name(bundle)]
    if len(matches) != 1:
        raise BrowserBundleError("Missing or duplicate browser bundle artifact")
    row, = matches
    if (type(row.get("id")) is not int or str(row["id"]) != bundle["artifact_id"]
            or row.get("digest") != "sha256:" + bundle["artifact_digest"] or row.get("expired") is not False
            or type(row.get("size_in_bytes")) is not int or row["size_in_bytes"] < 1):
        raise BrowserBundleError("Browser bundle artifact is expired or differs from its uploaded identity")


def require_browser_bundle_reports(reports, rows, bundle):
    artifacts = {}
    for folder in reports.iterdir():
        attempt, suite, shard, replica = REPORT.fullmatch(folder.name).groups()
        if suite == "browser":
            artifacts.setdefault((shard, replica), []).append((int(attempt), folder))
    if not artifacts:
        raise BrowserBundleError("Browser bundle has no shard evidence")
    verified = {bundle["artifact_id"]: bundle}
    for attempts in artifacts.values():
        latest = max(attempts)
        for attempt, folder in attempts:
            receipts = list(folder.rglob("shard-receipt.json"))
            if (attempt, folder) != latest and not receipts:
                continue  # A previous runner may have failed before testing.
            if len(receipts) != 1:
                raise BrowserBundleError("Missing or duplicate Browser shard receipt")
            shard_receipt, = receipts
            if (attempt, folder) != latest and json.loads(shard_receipt.read_bytes())["plan_sha256"] != bundle["plan_sha256"]:
                continue  # The protected verdict also discards earlier evidence for a different plan.
            identity = shard_receipt.with_name("browser-bundle.json")
            if not identity.is_file():
                raise BrowserBundleError("Browser shard receipt lacks its bundle identity")
            observed = read_browser_bundle(
                identity.read_bytes(), run=bundle["run_id"], attempt=str(attempt), plan_attempt="1",
                candidate=bundle["candidate_sha"], seal=bundle["plan_sha256"],
            )
            if (attempt, folder) == latest and observed != bundle:
                raise BrowserBundleError("Browser shard used a different producing attempt or bundle")
            artifact_id = observed["artifact_id"]
            if artifact_id not in verified:
                require_browser_bundle_artifact(rows, observed)
                verified[artifact_id] = observed
            if verified[artifact_id] != observed:
                raise BrowserBundleError("Browser shards disagree on the bundle artifact identity")


def download(repo, run, destinations, reports, report_attempt, scratch, unpack, *, report_suite=None, browser_bundle=None):
    if not isinstance(run, str) or not ID.fullmatch(run):
        raise ValueError("Invalid GitHub run ID")
    api = GitHubAPI(repo)
    try:
        listing = pages(api.actions + f"runs/{run}/artifacts?per_page=100",
                        lambda url: api.read(url, seconds=LIST_SECONDS))
        rows = [row for page in listing for row in list_rows(page, "artifacts")]
    except GitHubRequestError as error:
        raise SystemExit(f"GitHub run artifact listing {error}") from None
    if browser_bundle is not None:
        require_browser_bundle_artifact(rows, browser_bundle)

    prefix = f"ci-test-{report_attempt}-" if report_attempt else "ci-test-"
    if report_suite is not None:
        prefix = f"ci-test-{report_attempt or '[0-9]+'}-{report_suite}-"
    report_prefix = re.compile(prefix)
    artifacts = [row for row in rows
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
                api.get(api.actions + f"artifacts/{artifact_id}/zip", output,
                        seconds=limit, max_bytes=min(size, ARCHIVE_MAX_BYTES), archive_size=size)
        except GitHubRequestError as error:
            raise SystemExit(f"Run artifact {artifact_id} download {error}") from None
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
        if target.exists():
            raise SystemExit("Empty run artifact or unsafe extraction destination")
        # Container jobs mount RUNNER_TEMP and the workspace separately, so a plain rename fails with EXDEV.
        shutil.move(scratch / str(row["id"]), target)
    if reports is not None and browser_bundle is not None:
        require_browser_bundle_reports(reports, rows, browser_bundle)
    return [row["name"] for row in artifacts]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trusted-controls", type=Path, required=True)
    parser.add_argument("--artifact", action="append", nargs=2, default=[])
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--report-suite", choices=("browser", "unit"))
    parser.add_argument("--browser-bundle", type=Path)
    parser.add_argument("--verify-browser-bundle", action="store_true")
    args = parser.parse_args()
    if bool(args.artifact or args.browser_bundle) == bool(args.reports):
        parser.error("Specify named inputs or a shard report directory")
    if (args.report_suite is not None or args.verify_browser_bundle) and args.reports is None:
        parser.error("Report validation requires --reports")
    destinations = {name: Path(path) for name, path in args.artifact}
    if len(destinations) != len(args.artifact) or any(not INPUT.fullmatch(name) for name in destinations):
        parser.error("Invalid or duplicate named artifact")
    repo, run = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if not repository_ok(repo) or any(not ID.fullmatch(value) for value in (run, attempt)):
        parser.error("Invalid GitHub run identity")
    trusted = args.trusted_controls.resolve() / ".github/scripts"
    sys.path.insert(0, str(trusted))
    from cut_root_measurements import unpack

    report_attempt = None if (trusted / "latest_reports.py").is_file() else attempt
    bundle = None
    try:
        if args.browser_bundle or args.verify_browser_bundle:
            bundle = read_browser_bundle(
                os.environ["BROWSER_BUNDLE"], run=run, attempt=attempt, plan_attempt=os.environ["ARTIFACT_ATTEMPT"],
                candidate=os.environ["CANDIDATE_SHA"], seal=os.environ["PLAN_SHA256"],
            )
        if args.browser_bundle:
            name = browser_bundle_name(bundle)
            if name in destinations:
                parser.error("Duplicate browser bundle artifact")
            destinations[name] = args.browser_bundle
        with TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as folder:
            names = download(repo, run, destinations, args.reports, report_attempt, Path(folder), unpack,
                             report_suite=args.report_suite, browser_bundle=bundle)
    except BrowserBundleError as error:
        raise SystemExit(str(error)) from None
    except (BadZipFile, ZipDataError, KeyError, OSError, TypeError, ValueError) as error:
        code = errno.errorcode.get(error.errno) if isinstance(error, OSError) and error.errno else None
        detail = f"{type(error).__name__}, {code}" if code else type(error).__name__
        raise SystemExit(f"Run artifact transfer failed ({detail})") from None
    if args.reports:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("names=" + ",".join(names), file=output)
    if args.browser_bundle:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("browser_bundle=" + json.dumps(bundle, separators=(",", ":")), file=output)
    print(f"Verified {len(names)} run artifact(s)")


if __name__ == "__main__":
    main()
