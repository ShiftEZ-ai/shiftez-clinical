"""File or update the day's bug for a red main browser sweep; later failures that day become comments."""
from datetime import datetime, timezone
import json
import os
import urllib.parse
import urllib.request

CREATOR = "github-actions[bot]"
LABEL = "kind:bug"


def title(today):
    return f"Main browser sweep failed on {today}"


def body(sha, run_url):
    return (f"The main browser sweep or its spacing job failed on main at `{sha[:12]}`.\n\n"
            f"- Run: {run_url}\n\n"
            "Revert the cause first, then fix forward with a regression test (DELIVERY.md, Broken trunk). "
            "Later failed sweeps on the same UTC day are added below as comments.\n")


def file_bug(api, *, today, sha, run_url):
    """Return ("created" | "commented", issue number)."""
    wanted = title(today)
    query = urllib.parse.urlencode({"state": "open", "creator": CREATOR, "per_page": 100})
    for issue in api("GET", "issues?" + query):
        if issue["title"] == wanted and "pull_request" not in issue:
            api("POST", f"issues/{issue['number']}/comments",
                {"body": f"Failed again at `{sha[:12]}`: {run_url}"})
            return "commented", issue["number"]
    created = api("POST", "issues", {"title": wanted, "body": body(sha, run_url), "labels": [LABEL]})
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
    action, number = file_bug(github_api, today=datetime.now(timezone.utc).date().isoformat(),
                              sha=os.environ["GITHUB_SHA"], run_url=os.environ["RUN_URL"])
    print(f"Red sweep bug {action}: issue {number}")


if __name__ == "__main__":
    main()
