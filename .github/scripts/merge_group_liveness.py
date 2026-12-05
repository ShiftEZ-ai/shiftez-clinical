"""Stop superseded merge-group work without permission to write to Actions."""

from contextlib import suppress
import os
import re
import signal
import subprocess
import sys
import time


POLL_SECONDS = 60


class SupersededGroup(RuntimeError):
    pass


def lookup_ref(repository, ref):
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", "--refs", f"{server}/{repository}.git", ref],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("::warning::Merge-group ref lookup unavailable", flush=True)
        return None
    if result.returncode == 2:
        return b""
    match = re.fullmatch(rb"([0-9a-f]{40})\t" + re.escape(ref.encode()) + rb"\n?", result.stdout)
    if result.returncode != 0 or match is None:
        print("::warning::Merge-group ref lookup unavailable", flush=True)
        return None
    return match[1]


def require_current(repository, ref, sha):
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or not re.fullmatch(r"refs/heads/gh-readonly-queue/[A-Za-z0-9_./-]+", ref)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)):
        raise SystemExit("Invalid merge-group identity")
    observed = lookup_ref(repository, ref)
    if observed in (None, sha.encode()):
        return
    # A new queue ref can be temporarily absent from the read path.
    time.sleep(POLL_SECONDS)
    if lookup_ref(repository, ref) != observed:
        return
    if observed == b"":
        raise SupersededGroup("Merge-group ref no longer exists")
    raise SupersededGroup("Merge-group ref now points to a different commit")


def terminate(process):
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)


def run_current(command, check, *, cwd=None):
    check()
    if not command:
        return 0
    process = subprocess.Popen(command, cwd=cwd, start_new_session=True)
    try:
        while True:
            try:
                status = process.wait(timeout=POLL_SECONDS)
                return status if status >= 0 else 128 - status
            except subprocess.TimeoutExpired:
                check()
    except BaseException:
        terminate(process)
        raise


def stop(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    if os.environ["GITHUB_EVENT_NAME"] != "merge_group":
        raise SystemExit("Merge-group liveness is only valid for merge-group jobs")
    signal.signal(signal.SIGTERM, stop)
    command, cwd = [], None
    if len(sys.argv) != 1:
        cwd, script = sys.argv[1:]
        command = ["bash", "-e", script]
    try:
        return run_current(command, lambda: require_current(
            os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF"], os.environ["GITHUB_SHA"],
        ), cwd=cwd)
    except SupersededGroup as error:
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as outputs:
            print("CI_MERGE_GROUP_SUPERSEDED=true", file=outputs)
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    raise SystemExit(main())
