"""Run legacy pytest shards once and report timing and quarantine evidence."""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.system_command import LEGACY_PREFIX


def case_node(case):
    parts = case.get("classname", "").split(".")
    module = next((i for i, part in enumerate(parts) if part.startswith("test_")), None)
    return ("/".join(parts[:module + 1]) + ".py::" + "::".join(parts[module + 1:] + [case.get("name", "")])
            if module is not None else case.get("name", "collection error"))


def case_rows(paths):
    """Retain each JUnit case, including duplicate executions."""
    for path in paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            node = case_node(case)
            # An interrupted, unidentified row cannot establish a completed pass.
            outcome = "failed" if not case.get("name") or case.find("failure") is not None or case.find("error") is not None else (
                "skipped" if case.find("skipped") is not None else "passed")
            yield node, {"seconds": float(case.get("time", 0)), "outcome": outcome}


def cases(paths):
    rows = {}
    for node, row in case_rows(paths):
        previous = rows.get(node, {"seconds": 0, "outcome": "passed"})
        rows[node] = {"seconds": previous["seconds"] + row["seconds"],
                      "outcome": row["outcome"] if row["outcome"] == "failed" or previous["outcome"] == "passed" else previous["outcome"]}
    return rows


def case_properties(path, name):
    return {case_node(case): prop.get("value", "") for case in ET.parse(path).getroot().iter("testcase")
            for prop in case.findall("properties/property") if prop.get("name") == name}


def scratch_files(directory):
    for root, dirs, files in os.walk(directory, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            path = Path(root) / name
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                yield path, info


def scratch_snapshot(directory, phase, report):
    try:
        usage = shutil.disk_usage(directory)
        files = list(scratch_files(directory))
        data = {"phase": phase, "utc_epoch_seconds": time.time(), "path": str(directory),
                "free_bytes": usage.free, "total_bytes": usage.total,
                # Retained files at this instant, not the active test/WAL high-water mark.
                "retained_file_bytes": sum(info.st_size for _, info in files),
                "retained_regular_file_allocated_bytes": (
                    sum(info.st_blocks * 512 for _, info in files) if all(hasattr(info, "st_blocks") for _, info in files) else None)}
        try:
            mount = subprocess.run(["findmnt", "-n", "-T", str(directory), "-o", "TARGET,SOURCE,FSTYPE"],
                                   capture_output=True, text=True, timeout=5)
            data["mount"] = mount.stdout[:4096] if mount.returncode == 0 else "unavailable"
        except (OSError, subprocess.TimeoutExpired):
            data["mount"] = "unavailable"
        for metric in ("memory.max", "memory.current", "memory.peak", "memory.events", "memory.stat", "memory.swap.max", "cpu.max"):
            try:
                with (Path("/sys/fs/cgroup") / metric).open() as stream:
                    data[metric] = stream.read(4096)
            except OSError:
                data[metric] = "unavailable"
        report.parent.mkdir(parents=True, exist_ok=True)
        with report.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(data) + "\n")
    except Exception as exc:
        # Diagnostic failures must not replace pytest's exit status or original exception.
        print("Resource snapshot unavailable: " + type(exc).__name__, file=sys.stderr)


def run(args):
    parent = os.getenv("ROTA_BROWSER_SCRATCH_ROOT") or os.getenv(f"{LEGACY_PREFIX.upper()}_BROWSER_SCRATCH_ROOT")
    if not parent:
        return run_tests(args)
    if not Path(parent).is_absolute():
        raise ValueError("Browser scratch root must be an absolute directory")
    base_args = [arg for arg in args if arg.startswith("--basetemp=")]
    if len(base_args) != 1 or not base_args[0].split("=", 1)[1]:
        raise ValueError("Browser scratch requires one explicit --basetemp= evidence destination")
    destination = Path(base_args[0].split("=", 1)[1])
    report = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")))
    # This is a free-space policy guard, not a measured peak or the runner's ephemeral-storage quota.
    if shutil.disk_usage(parent).free < 2 * 1024 ** 3:
        raise RuntimeError("Browser scratch needs at least 2 GiB free (policy guard)")
    with tempfile.TemporaryDirectory(prefix="browser-", dir=parent, ignore_cleanup_errors=True) as owned:
        directory = Path(owned)
        args = ["--basetemp=" + str(directory / "pytest-tmp") if arg == base_args[0] else arg for arg in args]
        snapshot = report.parent / "browser-scratch.jsonl"
        scratch_snapshot(directory, "before", snapshot)
        status = None
        try:
            status = run_tests(args)
            return status
        finally:
            scratch_snapshot(directory, "after", snapshot)
            try:
                # Include deliberate screenshots from successful tests as well as failure evidence.
                for path, _ in scratch_files(directory):
                    if path.suffix in (".png", ".log"):
                        target = destination / directory.name / path.relative_to(directory)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, target)
            except Exception as exc:
                if status == 0:
                    raise
                print("Browser scratch evidence copy failed: " + type(exc).__name__, file=sys.stderr)


def run_tests(args):
    if os.getenv("CI_CASE_MANIFEST"):
        raise ValueError("Partitioned runs require the hosted test runner")
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    report = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")))
    report.parent.mkdir(parents=True, exist_ok=True)
    report.unlink(missing_ok=True)
    # Each invocation owns its pytest cache.
    with tempfile.TemporaryDirectory(prefix="pytest-ci-") as cache:
        command = [sys.executable, "-m", "pytest", *args, "-o", "cache_dir=" + cache]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (str(root), os.getenv("PYTHONPATH"))))}
        return subprocess.call(command, env=env)


def nonblocking(report):
    """Quarantine and wall-benchmark reports are executed and reported, never a gating or blamed outcome."""
    return "quarantine" in report.stem or "wall-benchmark" in report.stem


def summary(directory):
    directory.mkdir(parents=True, exist_ok=True)
    # Reused report directories can contain artifacts from older wrapper versions.
    reports = sorted(p for p in directory.glob("junit-*.xml") if not p.stem.endswith("-retry"))
    slowest = sorted(cases(p for p in reports if not nonblocking(p)).items(),
                     key=lambda row: (-row[1]["seconds"], row[0]))[:30]
    text = "\n### Slowest 30 tests in this shard (setup + call + teardown)\n\n| Test | Seconds |\n| --- | ---: |\n"
    text += "".join(f"| `{node.replace('|', '&#124;')}` | {row['seconds']:.3f} |\n" for node, row in slowest)
    quarantined = []
    for report in reports:
        properties = case_properties(report, f"{LEGACY_PREFIX}_quarantine") | case_properties(report, "rota_quarantine")
        if properties:
            outcomes = cases([report])
            quarantined.extend({**json.loads(entry), "outcome": outcomes[node]["outcome"]}
                               for node, entry in sorted(properties.items()))
    text += "\n### Reviewed quarantine (tests executed)\n\n" + ("".join(
        f"- `{entry['nodeid']}`: {entry['outcome']}; owner {entry['owner']}; expires {entry['expires']}\n"
        for entry in quarantined) or "None.\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(text)
    (directory / "shard.json").write_text(json.dumps({
        "attempt": os.getenv("GITHUB_RUN_ATTEMPT"), "shard": os.getenv("SHARD"),
        "suite": os.getenv("GITHUB_JOB", "tests"), "quarantined": quarantined,
    }, indent=2) + "\n", encoding="utf-8")


def durations(directory):
    latest = {}
    for path in directory.rglob("shard.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        attempt = int(report["attempt"])
        shard = (report["suite"], int(report["shard"]))
        if shard[0] in ('cpu-budget', 'solver-cap'):
            continue  # separate qualification invocations must not replace ordinary shard duration weights
        if shard not in latest or attempt > latest[shard][0]:
            latest[shard] = (attempt, path.parent)
    for shard in sorted(latest):
        for report in sorted(latest[shard][1].glob("junit-*.xml")):
            if not report.stem.endswith("-retry") and not nonblocking(report):
                print(report)


def default_ref():
    """The repository default branch from the trusted event payload, or None when it is missing."""
    try:
        return "refs/heads/" + json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())["repository"]["default_branch"]
    except (KeyError, OSError, TypeError, ValueError):
        return None


def main(argv):
    if argv[:1] == ["run"]:
        return run(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("summary", "durations"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    return {"summary": summary, "durations": durations}[args.mode](args.directory)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
