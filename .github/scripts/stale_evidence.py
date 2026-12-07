"""Read bound stale-test evidence from the protected dev CI history."""
from io import BytesIO
import re
import subprocess
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipDataError

from ci_artifacts import GitHubAPI, ID, LIST_MAX_BYTES, list_rows, pages
import working_policy as policy
from make_known_failures import SAFE_NODE

WORKFLOW = ".github/workflows/ci.yml"
REQUEST_SECONDS = 60
LOG_MAX_BYTES = 32_000_000
ARTIFACT_MAX_BYTES = 128_000_000
STALE_REPORT_MAX_BYTES = 8_000_000
RESOURCE = re.compile(rf"workflows/ci\.yml/runs|runs/{ID.pattern}(?:/artifacts|/attempts/{ID.pattern}/jobs)?"
                      rf"|artifacts/{ID.pattern}/zip|jobs/{ID.pattern}/logs")


def github_get(repository, resource, *, raw=False):
    api = GitHubAPI(repository)
    path = resource.partition("?")[0]
    if resource.startswith("https://"):
        url = resource
    elif RESOURCE.fullmatch(path):
        url = api.actions + resource
    else:
        raise ValueError("Invalid GitHub Actions API resource")
    limit = ARTIFACT_MAX_BYTES if path.endswith("/zip") else LOG_MAX_BYTES if raw else LIST_MAX_BYTES
    return api.read(url, seconds=REQUEST_SECONDS, max_bytes=limit)


def workflow_runs(repository, event, default):
    filters = {"event": event, "status": "completed"}
    if event == "schedule":
        filters["branch"] = default
    query = urlencode({**filters, "per_page": 100, "page": 1})
    for page in pages(f"workflows/ci.yml/runs?{query}", lambda url: github_get(repository, url)):
        yield list_rows(page, "workflow_runs", policy.decode)


def ancestor(git, older, newer):
    try:
        git("merge-base", "--is-ancestor", older, newer)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        return False
    return True


def dev_run(run, event, git, tip, base, default):
    branch = run["head_branch"]
    if (run["event"] != event or run["path"] != WORKFLOW or run["status"] != "completed"
            or run["repository"]["id"] != policy.REPOSITORY or run["head_repository"]["id"] != policy.REPOSITORY
            or type(run["id"]) is not int or run["id"] < 1
            or type(run["run_attempt"]) is not int or run["run_attempt"] < 1
            or not isinstance(branch, str)):
        raise ValueError("Invalid dev CI run identity")
    if event == "merge_group" and not branch.startswith("gh-readonly-queue/" + default + "/"):
        return False
    if event == "schedule" and branch != default:
        return False
    sha = policy.commit(run["head_sha"])
    return ancestor(git, sha, tip) and (base is None or ancestor(git, base, sha))


def run_artifacts(repository, run):
    run_id = run["id"]
    if type(run_id) is not int or run_id < 1:
        raise ValueError("Invalid GitHub run ID")
    for page in pages(f"runs/{run_id}/artifacts?per_page=100&page=1", lambda url: github_get(repository, url)):
        yield from list_rows(page, "artifacts", policy.decode)


def artifact_bytes(repository, run, artifact):
    source = artifact["workflow_run"]
    if (artifact["expired"] is not False or type(artifact["id"]) is not int or artifact["id"] < 1
            or source["repository_id"] != policy.REPOSITORY or source["head_repository_id"] != policy.REPOSITORY
            or source["id"] != run["id"] or source["head_sha"] != run["head_sha"]
            or source["head_branch"] != run["head_branch"]):
        raise ValueError("Missing or foreign run artifact")
    return github_get(repository, f"artifacts/{artifact['id']}/zip")


def read_stale_report(archive, run):
    name = "stale-report.json"
    matches = [member for member in archive.infolist() if member.filename == name]
    if len(matches) != 1 or matches[0].file_size > STALE_REPORT_MAX_BYTES:
        raise ValueError("Expected one stale report")
    report = policy.decode(archive.read(matches[0]))
    if (set(report) != {"run_id", "sha", "nodes"} or report["run_id"] != str(run["id"])
            or report["sha"] != run["head_sha"]):
        raise ValueError("Stale report binding differs from its dev run")
    nodes = report["nodes"]
    if (not isinstance(nodes, list) or any(not isinstance(node, str) or not SAFE_NODE.fullmatch(node) for node in nodes)
            or len(set(nodes)) != len(nodes)):
        raise ValueError("Invalid stale test inventory")
    return set(nodes)


def qualification_archive(repository, run, artifacts):
    name = f"known-failures-candidate-{run['run_attempt']}"
    matches = [row for row in artifacts if row["name"] == name]
    if len(matches) != 1:
        raise ValueError("Expected one qualification artifact for the current attempt")
    return ZipFile(BytesIO(artifact_bytes(repository, run, matches[0])))


def confirmed_nodes(repository, git, tip, base, nodes, default):
    try:
        policy.commit(tip)
        policy.commit(base)
        if not ancestor(git, base, tip):
            return {}
        runs = []
        for event in ("merge_group", "schedule"):
            # GitHub returns runs newest first. Read more pages only when the newer page has no bound evidence.
            for page in workflow_runs(repository, event, default):
                runs = [run for run in page if dev_run(run, event, git, tip, base, default)
                        and (run["conclusion"] == "success" or event == "schedule" and run["conclusion"] == "failure")]
                if runs:
                    break
            if runs:
                break
        if not runs:
            return {}
        if any(not isinstance(r["created_at"], str)
               or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", r["created_at"]) for r in runs):
            return {}
        run = max(runs, key=lambda row: (row["created_at"], row["id"]))
        with qualification_archive(repository, run, run_artifacts(repository, run)) as archive:
            return dict.fromkeys(nodes & read_stale_report(archive, run), str(run["id"]))
    except (BadZipFile, ZipDataError, KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        return {}
