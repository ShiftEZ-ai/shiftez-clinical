"""The most jobs each workflow can run at once, checked against this project's job pool."""

from datetime import date, datetime, timezone
import math
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_settings import ROOT, load_ci_settings

WORKFLOWS = ROOT / ".github/workflows"
LOCAL_WORKFLOW = "./.github/workflows/"
LIMIT = re.compile(r"[1-9][0-9]*")
# The only expression form a limit may take: one fixed value for a named event and another for the rest.
EVENT_LIMIT = re.compile(r"\$\{\{\s*github\.event_name\s*==\s*'([a-z_]+)'\s*&&\s*([1-9][0-9]*)\s*"
                         r"\|\|\s*([1-9][0-9]*)\s*\}\}")


INCREASE_DAYS = 30


def pool(root=ROOT):
    """The jobs this project may run at once, shared by every workflow."""
    return load_ci_settings(root)["pool"]


def limit(root=ROOT, today=None):
    """The jobs this project's runs together may hold at once: the pool, raised to a measured burst only while a
    reviewed budget increase for it is unexpired. One workflow run must still fit the pool itself."""
    data = load_ci_settings(root)
    today = today or datetime.now(timezone.utc).date()  # real clock: budget increases expire on UTC dates
    for row in data["budget_increases"]:
        expires = date.fromisoformat(row["expires"])
        if expires < today:
            raise ValueError(f"The budget increase for {row['what']} expired on {expires}. Remove it, or renew it "
                             "with a reviewed ci-budget-increase PR.")
        if (expires - today).days > INCREASE_DAYS:
            raise ValueError(f"The budget increase for {row['what']} ends more than {INCREASE_DAYS} days ahead.")
    return max([data["pool"], *(row["measured_burst"] for row in data["budget_increases"])])


def parallel_limit(value, event):
    """A max-parallel value for one event; event None means any event, as for a called workflow."""
    if value is None:
        return None
    if LIMIT.fullmatch(value):
        return int(value)
    if match := EVENT_LIMIT.fullmatch(value.strip()):
        named, chosen, other = match[1], int(match[2]), int(match[3])
        return max(chosen, other) if event is None else chosen if event == named else other
    raise ValueError(f"max-parallel {value!r} has no fixed upper bound")


def matrix_rows(matrix):
    """An upper bound on a matrix's jobs, or None when a run-time expression supplies any of its values."""
    if not isinstance(matrix, dict):
        return None
    include = matrix.get("include", [])
    axes = [values for key, values in matrix.items() if key not in ("include", "exclude")]
    if not isinstance(include, list) or not all(isinstance(values, list) for values in axes):
        return None
    # Exclusions and includes that extend existing rows only lower the true count.
    return (math.prod(len(values) for values in axes) if axes else 0) + len(include)


def job_width(name, job, event, stack):
    strategy = job.get("strategy", {})
    if not isinstance(strategy, dict):
        raise ValueError(f"{name}: strategy must be written out to be bounded")
    limit = parallel_limit(strategy.get("max-parallel"), event)
    rows = matrix_rows(strategy["matrix"]) if "matrix" in strategy else 1
    if rows is None and limit is None:
        raise ValueError(f"{name}: a run-time matrix needs a fixed max-parallel")
    width = min(count for count in (rows, limit) if count is not None)
    if "uses" in job:
        if not job["uses"].startswith(LOCAL_WORKFLOW):
            raise ValueError(f"{name}: cannot bound the jobs of {job['uses']}")
        # Local calls resolve from the repository root of the calling workflow.
        width *= workflow_width(stack[-1].parents[2] / job["uses"][2:], event, stack)
    return width


def widest(widths, needs):
    """The largest total width of jobs that no chain of needs orders, so may all run at the same time."""
    before = {}

    def ancestors(job):
        if job not in before:
            before[job] = set()
            for parent in needs[job]:
                before[job] |= {parent} | ancestors(parent)
        return before[job]

    jobs = sorted(widths)
    ordered = {(a, b) for a in jobs for b in jobs if a in ancestors(b) or b in ancestors(a)}

    def grow(start, chosen):
        best = sum(widths[job] for job in chosen)
        for index in range(start, len(jobs)):
            if all((jobs[index], job) not in ordered for job in chosen):
                best = max(best, grow(index + 1, chosen + [jobs[index]]))
        return best

    return grow(0, [])


def load(path):
    import yaml  # The nightly capacity check imports this module from a bare runner Python without PyYAML.

    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def workflow_width(path, event, stack=()):
    """The most jobs a run of one workflow can hold at once for an event, counting called workflows' jobs.

    Job `if` conditions are not read, so jobs that exclude each other still both count.
    """
    if path in stack:
        raise ValueError(f"{path.name} calls itself")
    jobs = load(path)["jobs"]
    widths = {name: job_width(f"{path.name} {name}", job, event, (*stack, path)) for name, job in jobs.items()}
    needs = {name: [job["needs"]] if isinstance(job.get("needs"), str) else job.get("needs", [])
             for name, job in jobs.items()}
    return widest(widths, needs)


def events(path):
    triggers = load(path)["on"]
    return [triggers] if isinstance(triggers, str) else list(triggers)


def worst_case(path):
    """The most jobs one run can hold at once over every event that starts the workflow."""
    # A called workflow reports its caller's event, so it is bounded for any event.
    return max(workflow_width(path, None if event == "workflow_call" else event) for event in events(path))


def workflows(folder=WORKFLOWS):
    return sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")])


def main():
    allowed, size = limit(), pool()
    print(f"Pool {size}; all runs together may hold {allowed} while their budget increases last.")
    widths = {path.name: worst_case(path) for path in workflows()}
    for name, width in widths.items():
        print(f"{name}: {width} of {size} jobs at once")
    if over := sorted(name for name, width in widths.items() if width > size):
        raise SystemExit(f"Over the {size}-job pool: {', '.join(over)}")


if __name__ == "__main__":
    main()
