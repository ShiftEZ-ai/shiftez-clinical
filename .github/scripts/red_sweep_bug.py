"""Record each failed sweep attempt on its UTC day's issue."""
from datetime import datetime, timezone
import json
import os
import urllib.parse
import urllib.request

CREATOR = "github-actions[bot]"
LABEL = "kind:bug"
PAGE_SIZE = 100
MAX_PAGES = 10


def pages(api, path, **query):
    for page in range(1, MAX_PAGES + 1):
        params = urllib.parse.urlencode(dict(query, per_page=PAGE_SIZE, page=page))
        rows = api("GET", f"{path}?{params}")
        if not isinstance(rows, list):
            raise ValueError("Invalid GitHub issue history page")
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
    raise ValueError("GitHub issue history reached the red sweep read limit")


def file_bug(api, *, today, sha, run_url, run_id, attempt):
    daily = f"<!-- main-browser-sweep-day:{today} -->"
    marker = f"<!-- main-browser-sweep-attempt:{run_id}:{attempt} -->"
    run = f"{run_url}/attempts/{attempt}"
    for issue in pages(api, "issues", state="all", creator=CREATOR, since=f"{today}T00:00:00Z"):
        if "pull_request" in issue or daily not in (issue.get("body") or ""):
            continue
        number = issue["number"]
        path = f"issues/{number}/comments"
        if marker in issue["body"] or any(
                comment["user"]["login"] == CREATOR and marker in (comment.get("body") or "")
                for comment in pages(api, path)):
            return "already recorded", number
        api("POST", path, {"body": f"Failed again at `{sha[:12]}`. [Run attempt]({run})\n\n{marker}"})
        return "commented", number
    body = (f"The main browser sweep or its admission job failed on main at `{sha[:12]}`.\n\n"
            f"[Run attempt]({run})\n\n"
            "See the broken-trunk steps in DELIVERY.md. Investigate the selected tree and the preceding range.\n\n"
            f"{daily}\n{marker}\n")
    created = api("POST", "issues", {"title": f"Main browser sweep failed on {today}", "body": body, "labels": [LABEL]})
    return "created", created["number"]


def github_api(method, path, payload=None):
    url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = urllib.request.Request(url, method=method, data=None if payload is None else json.dumps(payload).encode(),
                                     headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main():
    run_id = int(os.environ["GITHUB_RUN_ID"])
    # The calling workflow permits the sweep producer only on attempt 1. Rerunning only this
    # reporter can increment GITHUB_RUN_ATTEMPT while keeping that producer's failure.
    data = github_api("GET", f"actions/runs/{run_id}/attempts/1")
    attempt = data["run_attempt"]
    if attempt != 1:
        raise ValueError("GitHub response did not identify the original sweep attempt")
    today = datetime.fromisoformat(data["run_started_at"]).astimezone(timezone.utc).date().isoformat()
    action, number = file_bug(github_api, today=today, sha=os.environ["GITHUB_SHA"], run_url=os.environ["RUN_URL"],
                              run_id=run_id, attempt=attempt)
    print(f"Red sweep bug {action}: issue {number}")


if __name__ == "__main__":
    main()
